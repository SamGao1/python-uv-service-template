"""FastAPI integration. Route declarations are the source of the HTTP inventory."""

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from .model_pool import ModelScheduler, PoolBusy, PoolUnavailable


def inference(operation: str) -> dict:
    """Use as openapi_extra on routes that may invoke a pooled operation."""
    return {"x-inference-operation": operation}


def route_registry(app: FastAPI, scheduler: ModelScheduler) -> dict:
    routes = {}
    for path, methods in app.openapi()["paths"].items():
        for method, spec in methods.items():
            operation = spec.get("x-inference-operation")
            routes[f"{method.upper()} {path}"] = {
                "operation": operation,
                "pool": scheduler.pool_for(operation) if operation else None,
            }
    return routes


def install_pool_handlers(app: FastAPI):
    @app.exception_handler(PoolBusy)
    @app.exception_handler(PoolUnavailable)
    async def unavailable(request, exc):
        detail = (
            "Inference queue busy" if isinstance(exc, PoolBusy) else "Model unavailable"
        )
        return JSONResponse({"detail": detail}, status_code=503)
