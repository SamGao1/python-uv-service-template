"""管理台独立演示：进程内 DemoPool + FastAPI + 管理页。

运行：uv run python -m src.service_admin.demo --port 8090

真实项目接入时替换 DemoPool 为自己的工作池（独立模型进程/线程均可），
并调用 register_admin / run_service；约定见 admin.py 顶部说明。
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from pydantic import BaseModel

from src.scheduler import Scheduler

from .admin import register_admin
from .monitor import PerformanceMonitor, RequestMetrics
from .pool_config import PoolConfig, PoolConfigStore
from .runner import run_service

PROJECT_ROOT = Path(__file__).resolve().parents[2]
LOG = logging.getLogger("service_admin.demo")
MODEL_INFO = {
    "model": "demo-worker",
    "run": "service-admin-demo",
    "loaded": True,
    "device": "cpu",
    "device_name": "",
    "max_seq_len": None,
    "thresholds": {},
}
DEFAULT_POOL = {
    "workers": [{"id": "worker-1", "device": "cuda:0", "enabled": True}],
    "max_queue_size": 256,
    "request_timeout_s": 120,
}


class DemoPool:
    """用 src.scheduler 调度进程内异步 Demo Worker，仅用于演示管理台。"""

    def __init__(self, config: PoolConfig):
        self.config = config
        self.scheduler = Scheduler(max_queue_size=config.max_queue_size)
        self._runtimes: dict[str, dict] = {}
        for spec in config.workers:
            self._runtimes[spec.id] = {
                "spec": spec,
                "status": "starting" if spec.enabled else "disabled",
                "ready": False,
                "busy": 0,
                "processed": 0,
                "served_items": 0,
                "errors": 0,
                "started_at": None,
                "ready_at": None,
                "last_latency_ms": None,
                "last_error": None,
            }
        self._started = False

    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        now = time.time()
        for spec in self.config.workers:
            if not spec.enabled:
                continue
            runtime = self._runtimes[spec.id]
            self.scheduler.register_worker(spec.id, capacity=1, handler=self._make_handler(spec.id))
            runtime.update(status="idle", ready=True, started_at=now, ready_at=now)

    def _make_handler(self, worker_id: str):
        async def handler(item):
            runtime = self._runtimes[worker_id]
            runtime["busy"] += 1
            runtime["status"] = "busy"
            started = time.perf_counter()
            try:
                await asyncio.sleep(0.01)
                runtime["processed"] += 1
                runtime["served_items"] += 1
                return {"worker_id": worker_id, "echo": item.payload, "attempt": item.attempt}
            except Exception as exc:  # noqa: BLE001
                runtime["errors"] += 1
                runtime["last_error"] = f"{type(exc).__name__}: {exc}"
                raise
            finally:
                runtime["busy"] = max(0, runtime["busy"] - 1)
                runtime["last_latency_ms"] = round((time.perf_counter() - started) * 1000, 2)
                if runtime["ready"]:
                    runtime["status"] = "idle" if runtime["busy"] == 0 else "busy"

        return handler

    async def infer(self, payload: dict) -> dict:
        return await self.scheduler.run(payload, timeout=self.config.request_timeout_s)

    def stats(self) -> dict:
        stats = self.scheduler.stats()
        return {
            "queued": stats.queued,
            "running": stats.running,
            "workers": stats.workers,
            "capacity": stats.capacity,
            "reserved": stats.reserved,
        }

    def workers_snapshot(self) -> list[dict]:
        workers = []
        for worker_id, runtime in self._runtimes.items():
            spec = runtime["spec"]
            status = runtime["status"]
            if runtime["ready"] and status not in {"failed", "stopped", "disabled"}:
                status = "busy" if runtime["busy"] > 0 else "idle"
            workers.append({
                "id": worker_id,
                "device": spec.device,
                "enabled": spec.enabled,
                "status": status,
                "ready": runtime["ready"],
                "busy": runtime["busy"],
                "capacity": 1,
                "pid": os.getpid(),
                "port": None,
                "processed": runtime["processed"],
                "served_items": runtime["served_items"],
                "errors": runtime["errors"],
                "restarts": 0,
                "started_at": runtime["started_at"],
                "ready_at": runtime["ready_at"],
                "last_latency_ms": runtime["last_latency_ms"],
                "last_error": runtime["last_error"],
                "model": MODEL_INFO["run"],
                "device_name": MODEL_INFO["device_name"],
            })
        return workers

    @property
    def model_info(self) -> dict | None:
        return copy.deepcopy(MODEL_INFO) if self._started else None

    @property
    def ready_count(self) -> int:
        return sum(1 for runtime in self._runtimes.values() if runtime["ready"])

    def config_snapshot(self) -> dict:
        return self.config.model_dump(mode="json")

    async def stop(self) -> None:
        await self.scheduler.shutdown()
        self._started = False
        for runtime in self._runtimes.values():
            runtime.update(status="stopped", ready=False, busy=0)


class DemoRequest(BaseModel):
    something: str


class DemoResponse(BaseModel):
    something: str


def create_app(*, store: PoolConfigStore | None = None, on_restart=None,
               admin_token: str | None = None, labels: dict | None = None) -> FastAPI:
    store = store or PoolConfigStore(PROJECT_ROOT / "data" / "worker_pool.json", DEFAULT_POOL)
    started_at = time.time()
    metrics = RequestMetrics()
    try:
        pool_config = store.load()
    except Exception as exc:  # noqa: BLE001 - 坏配置回退默认，可在管理页重新保存修复
        LOG.error("Worker 池配置无效，回退默认配置：%s", exc)
        pool_config = store.defaults.model_copy(deep=True)
    pool = DemoPool(pool_config)
    monitor = PerformanceMonitor(pool.stats, metrics, started_at=started_at)
    token = (os.getenv("SERVICE_ADMIN_TOKEN") or "").strip() if admin_token is None else str(admin_token)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            await pool.start()
            await monitor.start()
            app.state.ready = True
            LOG.info("service_admin demo ready (workers=%s)", pool.ready_count)
        except Exception:  # noqa: BLE001
            LOG.exception("service_admin demo startup failed")
            raise
        try:
            yield
        finally:
            try:
                await monitor.stop()
            except Exception:  # noqa: BLE001
                LOG.exception("停止性能采样失败")
            try:
                await pool.stop()
            except Exception:  # noqa: BLE001
                LOG.exception("停止 DemoPool 失败")
            app.state.ready = False

    app = FastAPI(title="Service Admin Demo", version="0.1.0", lifespan=lifespan)
    app.state.ready = False
    app.state.pool = pool
    app.state.monitor = monitor
    register_admin(app, store=store, monitor=monitor, metrics=metrics, pool=pool,
                   on_restart=on_restart, admin_token=token, labels=labels or {},
                   version="0.1.0", started_at=started_at)

    @app.post("/some_call", response_model=DemoResponse)
    async def some_call(request: DemoRequest):
        result = await pool.infer({"something": request.something})
        return DemoResponse(something=str(result["echo"]["something"]))

    return app


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="service_admin demo")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args(argv)
    try:
        from common_utils.logger import Logger

        Logger("service_admin_demo")
    except Exception:  # noqa: BLE001
        logging.basicConfig(level=logging.INFO,
                            format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    host = args.host or os.getenv("SERVICE_HOST") or "0.0.0.0"
    try:
        port = args.port or int(os.getenv("SERVICE_PORT") or 8090)
    except ValueError:
        port = 8090
    return run_service(create_app, module=__spec__.name, host=host, port=port, argv=argv)


if __name__ == "__main__":
    raise SystemExit(main())
