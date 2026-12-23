import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI

from common_utils.conf_loader import ConfigLoader
from common_utils.logger import Logger
from common_utils.pool_overrides import read_pools
from common_utils.model_pool import ModelScheduler
from common_utils.model_pool_api import install_pool_handlers, route_registry
from src.service_admin import PerformanceMonitor, RequestMetrics, register_admin
from src.service_admin.cgroup import read_cgroup_memory
from src.service_admin.model_config import ModelPoolStore


def create_model_app(router, factories, *, on_restart=None, config_path=None):
    """Mount a business router on one managed scheduler, with optional admin UI."""
    path = Path(config_path or os.getenv("SERVICE_CONFIG") or ConfigLoader.DEFAULT_PATH)
    _, settings, _ = read_pools(path)
    scheduler = ModelScheduler(settings["model_pools"], factories)
    admin = settings.get("admin", {})
    if type(admin.get("enabled", False)) is not bool:
        raise ValueError("admin.enabled must be a boolean")
    metrics = RequestMetrics()

    def stats():
        pools = scheduler.status().values()
        return {
            "queued": sum(p["waiting"] for p in pools),
            "running": sum(p["busy"] for p in pools),
        }

    monitor = PerformanceMonitor(stats, metrics, started_at=time.time())

    @asynccontextmanager
    async def lifespan(app):
        logger = Logger(
            settings.get("logging", {}).get("log_name", "some_proj_api"),
            config=settings.get("logging"),
        ).get_logger()
        routes = route_registry(app, scheduler)
        for route, entry in routes.items():
            if entry["operation"] and not entry["pool"]:
                raise ValueError(f"{route}: missing pool for {entry['operation']}")
        async with scheduler:
            app.state.scheduler = scheduler
            app.state.routes = routes
            logger.info("Model pools ready: %s", scheduler.status())
            try:
                if admin.get("enabled"):
                    await monitor.start()
                yield
            finally:
                if admin.get("enabled"):
                    await monitor.stop()
                del app.state.scheduler

    app = FastAPI(title=settings.get("title", "Something API"), lifespan=lifespan)
    install_pool_handlers(app)

    app.include_router(router)

    @app.get("/health")
    async def health():
        return {
            "status": "ok",
            "pools": scheduler.status(),
            "routes": app.state.routes,
            "cgroup_memory": read_cgroup_memory(),
        }

    if admin.get("enabled"):
        token = os.getenv("SERVICE_ADMIN_TOKEN", "").strip()
        register_admin(
            app,
            store=ModelPoolStore(path, settings, factories),
            pool=scheduler,
            metrics=metrics,
            monitor=monitor,
            on_restart=on_restart,
            admin_token=token,
            labels={
                "title": admin.get("title", "模型服务管理台"),
                "subtitle": "资源监控与推理调度",
                "pool_title": "模型池配置",
                "pool_description": "每个副本独占一个推理线程。排队超时仅限制等待时间，保存后重启生效。",
            },
        )

        @app.middleware("http")
        async def measure(request, call_next):
            if request.url.path.startswith("/admin") or request.url.path == "/health":
                return await call_next(request)
            metrics.begin()
            start = time.perf_counter()
            ok = False
            try:
                response = await call_next(request)
                ok = response.status_code < 400
                return response
            finally:
                metrics.end(start, ok)

    return app
