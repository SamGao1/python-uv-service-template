"""管理台后端：挂载 /admin/ 静态页，提供状态/配置/重启接口。

接入方只需要提供：
  - store: PoolConfigStore（worker_pool.json 落盘）
  - monitor: PerformanceMonitor（或任何有 system/history/devices 方法的对象）
  - metrics: RequestMetrics（可选）
  - pool: 可选工作池对象，约定 stats()/workers_snapshot()/model_info/ready_count/config_snapshot()
  - on_restart: 可选回调（通常由 service_admin.runner.run_service 注入）
"""
from __future__ import annotations

import hmac
import logging
import os
import time
from pathlib import Path
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from .pool_config import PoolConfig, PoolConfigStore

logger = logging.getLogger("service_admin")
STATIC_DIR = Path(__file__).resolve().parent / "static"


def _require_admin(request: Request, expected_token: str) -> None:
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


def register_admin(app: FastAPI, *, store: PoolConfigStore, monitor, metrics=None, pool=None,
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
    def admin_status(request: Request):
        pool_data = _pool_runtime()
        system = monitor.system() if monitor is not None else {}
        history = monitor.history() if monitor is not None and hasattr(monitor, "history") else []
        devices = monitor.devices() if monitor is not None and hasattr(monitor, "devices") else []
        pool_payload = _pool_payload()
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
            "pool_config": {
                "saved": pool_payload["saved"],
                "running": pool_payload["running"],
                "saved_hash": pool_payload["saved_hash"],
                "running_hash": pool_payload["running_hash"],
                "restart_required": pool_payload["restart_required"],
                "saved_error": pool_payload["saved_error"],
                "config_path": pool_payload["config_path"],
                "defaults": pool_payload["defaults"],
            },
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

    @app.put("/admin/api/pool")
    def admin_pool_put(body: PoolConfig, request: Request):
        _require_admin(request, token)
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
        _require_admin(request, token)
        if on_restart is None:
            raise HTTPException(status_code=503, detail="当前启动方式不支持服务内重启，请手动重启服务")
        on_restart()
        logger.info("restart requested via admin API: boot_id=%s", boot_id)
        return JSONResponse(status_code=202, content={
            "accepted": True, "boot_id": boot_id, "message": "服务正在重启",
        })

    frontend = static_dir or STATIC_DIR
    if frontend.is_dir():
        @app.get("/admin", include_in_schema=False)
        def admin_root():
            return RedirectResponse("/admin/")

        app.mount("/admin", StaticFiles(directory=str(frontend), html=True), name="service-admin")

    return {"boot_id": boot_id, "started_at": started_at}
