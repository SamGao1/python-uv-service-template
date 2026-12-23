"""管理台后端：挂载 /admin/ 静态页，提供状态/配置/重启接口。

接入方只需要提供：
  - store: ModelPoolStore（业务 YAML）或 PoolConfigStore（兼容 JSON）
  - monitor: PerformanceMonitor（或任何有 system/history/devices 方法的对象）
  - metrics: RequestMetrics（可选）
  - pool: 可选工作池对象，约定 stats()/workers_snapshot()/model_info/ready_count/config_snapshot()
  - on_restart: 可选回调（通常由 service_admin.runner.run_service 注入）
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import os
import time
from pathlib import Path
from uuid import uuid4

import yaml
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict

from .cgroup import read_cgroup_memory
from .model_config import ModelPoolStore, RevisionConflict
from .pool_config import PoolConfig, PoolConfigStore

logger = logging.getLogger("service_admin")
STATIC_DIR = Path(__file__).resolve().parent / "static"


def _require_admin(request: Request, expected_token: str) -> None:
    origin = request.headers.get("origin")
    if origin and origin != str(request.base_url).rstrip("/"):
        raise HTTPException(403, "禁止跨站管理操作")
    if not expected_token:
        return
    supplied = request.headers.get("x-admin-token") or ""
    if not supplied:
        authorization = request.headers.get("authorization") or ""
        if authorization.lower().startswith("bearer "):
            supplied = authorization[7:].strip()
    if not supplied or not hmac.compare_digest(supplied.encode("utf-8"), expected_token.encode("utf-8")):
        raise HTTPException(status_code=401, detail="需要管理员令牌",
                            headers={"WWW-Authenticate": "Bearer"})


def _running_config(pool, store: PoolConfigStore, saved: PoolConfig | None) -> PoolConfig:
    if pool is not None:
        if hasattr(pool, "config_snapshot"):
            return PoolConfig.model_validate(pool.config_snapshot())
        running = getattr(pool, "running_config", None)
        if running is not None:
            return PoolConfig.model_validate(running)
    if saved is not None:
        return saved.model_copy(deep=True)
    return store.defaults.model_copy(deep=True)


class PoolUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: str
    pools: dict[str, dict]


def register_admin(app: FastAPI, *, store: PoolConfigStore | ModelPoolStore, monitor, metrics=None, pool=None,
                   on_restart=None, admin_token: str = "", dependency_provider=None,
                   labels: dict | None = None, version: str = "0.1.0",
                   boot_id: str | None = None, started_at: float | None = None,
                   static_dir: Path | None = None) -> dict:
    """注册管理台路由与静态资源，返回本次启动的 boot_id/started_at。"""
    token = str(admin_token or "")
    if token and not token.isascii():
        raise ValueError("管理令牌只能使用 ASCII 字符（建议随机字母数字）")
    boot_id = boot_id or uuid4().hex[:12]
    started_at = started_at or time.time()
    labels = dict(labels or {})

    def authorize_write(request):
        _require_admin(request, token)
        local = request.client and request.client.host in ("127.0.0.1", "::1")
        if isinstance(store, ModelPoolStore) and not token and not local:
            raise HTTPException(403, "远程修改模型池或重启前请设置 SERVICE_ADMIN_TOKEN")

    def _saved_and_running():
        saved_error = None
        try:
            saved = store.load()
        except Exception as exc:  # noqa: BLE001 - 坏配置要能通过管理页重新保存修复
            saved = None
            saved_error = str(exc)
        running = _running_config(pool, store, saved)
        if saved is None:
            saved = running.model_copy(deep=True)
        return saved, running, saved_error

    def _pool_payload() -> dict:
        if isinstance(store, ModelPoolStore):
            try:
                return {**store.snapshot(), "admin_auth_required": bool(token)}
            except (ValueError, TypeError, OSError, KeyError, yaml.YAMLError) as exc:
                raise HTTPException(503, "配置文件不可用，请检查 YAML 和模型池定义") from exc
        saved, running, saved_error = _saved_and_running()
        devices = monitor.devices() if monitor is not None and hasattr(monitor, "devices") else [
            {"value": "cuda:0", "label": "cuda:0"}, {"value": "cpu", "label": "CPU"}]
        return {
            "saved": saved.model_dump(mode="json"),
            "running": running.model_dump(mode="json"),
            "defaults": store.defaults.model_dump(mode="json"),
            "saved_hash": saved.config_hash(),
            "running_hash": running.config_hash(),
            "restart_required": saved.config_hash() != running.config_hash(),
            "saved_error": saved_error,
            "devices": devices,
            "admin_auth_required": bool(token),
            "config_path": str(store.path),
        }

    def _pool_runtime() -> dict:
        if isinstance(store, ModelPoolStore):
            pools = pool.status()
            return {
                "active": True, "pools": pools,
                "ready_count": sum(p["ready"] for p in pools.values()),
                "stats": {"queued": sum(p["waiting"] for p in pools.values()),
                          "running": sum(p["busy"] for p in pools.values())},
                "model": {"run": " / ".join(pools)},
            }
        if pool is None:
            return {
                "active": False,
                "stats": {"queued": 0, "running": 0, "workers": 0, "capacity": 0, "reserved": 0},
                "workers": [],
                "model": None,
                "ready_count": 0,
            }
        stats = pool.stats() if hasattr(pool, "stats") else {}
        workers = pool.workers_snapshot() if hasattr(pool, "workers_snapshot") else []
        model = pool.model_info if hasattr(pool, "model_info") else None
        ready = pool.ready_count if hasattr(pool, "ready_count") else 0
        return {"active": True, "stats": stats, "workers": workers, "model": model, "ready_count": ready}

    def _service_status(pool_data: dict) -> str:
        if not pool_data.get("active"):
            return "ok"
        if pool_data.get("ready_count", 0) > 0:
            return "ok"
        workers = pool_data.get("workers") or []
        if any(worker.get("enabled") and worker.get("status") == "starting" for worker in workers):
            return "starting"
        return "degraded"

    def _dependency() -> dict:
        if callable(dependency_provider):
            try:
                value = dependency_provider()
                if isinstance(value, dict):
                    return value
            except Exception as exc:  # noqa: BLE001
                return {"enabled": True, "ok": False, "detail": f"{type(exc).__name__}: {exc}"}
        elif isinstance(dependency_provider, dict):
            return dependency_provider
        return {"enabled": False}

    @app.get("/admin/api/status")
    async def admin_status(request: Request):
        pool_data = _pool_runtime()
        system = monitor.system() if monitor is not None else {}
        history = monitor.history() if monitor is not None and hasattr(monitor, "history") else []
        devices = monitor.devices() if monitor is not None and hasattr(monitor, "devices") else []
        pool_payload = await asyncio.to_thread(_pool_payload)
        return {
            "service": {
                "name": "service",
                "version": version,
                "boot_id": boot_id,
                "started_at": started_at,
                "uptime_s": round(time.time() - started_at, 1),
                "pid": os.getpid(),
                "restart_supported": on_restart is not None,
                "status": _service_status(pool_data),
                "labels": labels,
            },
            "pool_config": pool_payload,
            "cgroup_memory": read_cgroup_memory(),
            "devices": devices,
            "admin_auth_required": bool(token),
            "pool": pool_data,
            "metrics": metrics.snapshot() if metrics is not None else {},
            "system": system,
            "history": history,
            "dependency": _dependency(),
        }

    @app.get("/admin/api/pool")
    def admin_pool(request: Request):
        return _pool_payload()

    if isinstance(store, ModelPoolStore):
        @app.put("/admin/api/pool")
        def update_pools(body: PoolUpdate, request: Request):
            authorize_write(request)
            try:
                return store.save(body.revision, body.pools)
            except RevisionConflict as exc:
                raise HTTPException(409, str(exc)) from exc
            except (TypeError, ValueError, yaml.YAMLError) as exc:
                raise HTTPException(422, str(exc)) from exc
            except OSError as exc:
                raise HTTPException(500, "配置文件写入失败") from exc
    else:
        @app.put("/admin/api/pool")
        def admin_pool_put(body: PoolConfig, request: Request):
            authorize_write(request)
            try:
                store.save(body)
            except OSError as exc:
                raise HTTPException(status_code=500, detail=f"配置保存失败：{exc}") from exc
            logger.info("worker pool config saved: workers=%s queue=%s timeout=%s",
                        [f"{worker.id}:{worker.device}:{'on' if worker.enabled else 'off'}" for worker in body.workers],
                        body.max_queue_size, body.request_timeout_s)
            return _pool_payload()

    @app.post("/admin/api/restart")
    async def admin_restart(request: Request):
        authorize_write(request)
        if on_restart is None:
            raise HTTPException(status_code=503, detail="当前启动方式不支持服务内重启，请手动重启服务")
        on_restart()
        logger.info("restart requested via admin API: boot_id=%s", boot_id)
        return JSONResponse(status_code=202, content={
            "accepted": True, "boot_id": boot_id, "message": "服务正在重启",
        })

    frontend = static_dir or STATIC_DIR
    if frontend.is_dir():
        @app.get("/scheduler", include_in_schema=False)
        async def scheduler_page():
            return FileResponse(frontend / "index.html", headers={"Cache-Control": "no-store"})

        @app.get("/admin", include_in_schema=False)
        def admin_root():
            return RedirectResponse("/admin/")

        app.mount("/admin", StaticFiles(directory=str(frontend), html=True), name="service-admin")

    return {"boot_id": boot_id, "started_at": started_at}
