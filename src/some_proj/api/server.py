from contextlib import asynccontextmanager

from fastapi import FastAPI
from pydantic import BaseModel

from common_utils.conf_loader import ConfigLoader
from common_utils.logger import Logger
from common_utils.model_pool import ModelScheduler
from common_utils.model_pool_api import inference, install_pool_handlers, route_registry
from src.some_proj.some_file import build_example


class RequestItem(BaseModel):
    something: str


class ResponseItem(BaseModel):
    something: str


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger = Logger("some_proj_api").get_logger()
    scheduler = ModelScheduler(
        ConfigLoader.load_module("model_pools"), {"example": build_example}
    )
    if not scheduler.pool_for("example"):
        raise ValueError("Missing pool for example")
    async with scheduler:
        app.state.scheduler = scheduler
        app.state.routes = route_registry(app, scheduler)
        logger.info("Model pools ready: %s", scheduler.status())
        try:
            yield
        finally:
            del app.state.scheduler
    logger.info("Model pools stopped")


app = FastAPI(title="Something API", lifespan=lifespan)
install_pool_handlers(app)


@app.post("/some_call", openapi_extra=inference("example"))
async def some_function(request: RequestItem) -> ResponseItem:
    result = await app.state.scheduler.run("example", request.something)
    return ResponseItem(something=result)


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "pools": app.state.scheduler.status(),
        "routes": app.state.routes,
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8080, workers=1)
