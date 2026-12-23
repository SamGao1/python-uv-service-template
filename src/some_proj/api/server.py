import os

from fastapi import APIRouter, Request
from pydantic import BaseModel

from common_utils.model_pool_api import inference
from common_utils.model_service import create_model_app
from src.service_admin import run_service
from src.some_proj.some_file import build_example

router = APIRouter()


class RequestItem(BaseModel):
    something: str


class ResponseItem(BaseModel):
    something: str


@router.post("/some_call", openapi_extra=inference("example"))
async def some_function(body: RequestItem, request: Request) -> ResponseItem:
    result = await request.app.state.scheduler.run("example", body.something)
    return ResponseItem(something=result)


def create_app(*, on_restart=None, config_path=None):
    return create_model_app(
        router,
        {"example": build_example},
        on_restart=on_restart,
        config_path=config_path,
    )


if __name__ == "__main__":
    run_service(
        create_app,
        module="src.some_proj.api.server",
        host=os.getenv("SERVICE_HOST", "127.0.0.1"),
        port=int(os.getenv("SERVICE_PORT", "8080")),
    )
else:
    app = create_app()
