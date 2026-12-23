"""带原地重启能力的服务启动器。

create_app(on_restart=...) 必须返回 FastAPI 应用；收到管理页重启请求后先优雅退出
uvicorn，再用 os.execv 以同一命令行/环境重新启动本模块，从而重新读取配置、重建 Worker。
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys

import uvicorn

logger = logging.getLogger("service_admin.runner")


def run_service(create_app, *, module: str, host: str = "0.0.0.0", port: int = 8080,
                argv: list[str] | None = None) -> int:
    forwarded = list(sys.argv[1:] if argv is None else argv)
    state: dict = {"requested": False, "server": None}

    def trigger_shutdown() -> None:
        server = state.get("server")
        if server is not None:
            server.should_exit = True

    def on_restart() -> None:
        state["requested"] = True
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            trigger_shutdown()
            return
        loop.call_later(0.3, trigger_shutdown)

    app = create_app(on_restart=on_restart)
    config = uvicorn.Config(app, host=host, port=port, log_level="info", access_log=False,
                            timeout_graceful_shutdown=10)
    server = uvicorn.Server(config)
    state["server"] = server
    logger.info("starting service on %s:%s", host, port)
    server.run()

    if not server.started:
        raise RuntimeError("Service startup failed")

    if state["requested"]:
        logger.info("restarting service in place (re-exec)")
        for handler in logging.getLogger().handlers:
            try:
                handler.flush()
            except Exception:
                logger.warning("Could not flush log handler", exc_info=True)
        os.execv(sys.executable, [sys.executable, "-m", module, *forwarded])
    return 0
