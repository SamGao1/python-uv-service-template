import asyncio

import pytest
import yaml
from fastapi import APIRouter, Request
from fastapi.testclient import TestClient

from common_utils.model_pool_api import inference
from common_utils.model_service import create_model_app
from src.scheduler import RunCancelledError, Scheduler
from src.service_admin.cgroup import read_cgroup_memory


def test_early_cancel_returns_capacity():
    async def run():
        scheduler = Scheduler()

        async def echo(item):
            return item.payload

        scheduler.register_worker("only", capacity=1, handler=echo)
        handle = scheduler.submit("first")
        handle.cancel()
        with pytest.raises(RunCancelledError):
            await handle.wait()
        assert await scheduler.run("next", timeout=1) == "next"
        await scheduler.shutdown()

    asyncio.run(run())


def test_two_real_pools_and_yaml_restart(tmp_path, monkeypatch):
    path = tmp_path / "settings.yaml"
    path.write_text(
        """# keep this comment
admin: {enabled: true}
model_pools:
  words: {model: text, operations: [normalize]}
  length: {model: count, operations: [size], workers: 2}
other: {abc: 123}
""",
        encoding="utf-8",
    )
    factories = {
        "text": lambda: {"normalize": str.upper},
        "count": lambda: {"size": len},
    }
    router = APIRouter()

    @router.get("/probe", openapi_extra=inference("normalize"))
    async def probe(request: Request):
        scheduler = request.app.state.scheduler
        value = await scheduler.run("normalize", "ok")
        return [value, await scheduler.run("size", value)]

    monkeypatch.setenv("SERVICE_ADMIN_TOKEN", "test-token")

    def connect():
        return TestClient(create_model_app(router, factories, config_path=path))

    url = "/admin/api/pool"
    with connect() as client:
        assert client.get("/probe").json() == ["OK", 2]
        status = client.get("/admin/api/status").json()
        assert status["pool"]["ready_count"] == 3
        assert status["metrics"]["total"] == 1
        assert client.get("/health").json()["routes"]["GET /probe"]["pool"] == "words"
        revision = status["pool_config"]["saved"]["revision"]
        updates = {
            key: {"workers": 2, "max_queue": 0, "queue_timeout": 0.5}
            for key in ["words", "length"]
        }
        body = {"revision": revision, "pools": updates}
        assert client.put(url, json=body).status_code == 401
        client.headers["X-Admin-Token"] = "test-token"
        assert (
            client.put(
                url, json=body, headers={"Origin": "https://elsewhere.invalid"}
            ).status_code
            == 403
        )
        updates["words"]["workers"] = False
        assert client.put(url, json=body).status_code == 422
        updates["words"]["workers"] = 2
        saved = client.put(url, json=body).json()
        assert saved["restart_required"]
        assert saved["running"]["pools"]["words"]["workers"] == 1
        assert client.put(url, json=body).status_code == 409
        assert client.post("/admin/api/restart").status_code == 503
        assert client.get("/health").json()["pools"]["words"]["workers"] == 1

    text = path.read_text(encoding="utf-8")
    assert text.startswith("# keep this comment")
    assert yaml.safe_load(text)["other"] == {"abc": 123}
    with connect() as client:
        assert not client.get(url).json()["restart_required"]
        assert client.get("/admin/api/status").json()["pool"]["ready_count"] == 4
        assert client.get("/probe").json() == ["OK", 2]


def test_cgroup_limit_and_events(tmp_path):
    proc = tmp_path / "proc"
    proc.write_text("0::/service", encoding="utf-8")
    (tmp_path / "cgroup.controllers").touch()
    service = tmp_path / "service"
    service.mkdir()
    for key, value in {
        "max": "10485760",
        "current": "8388608",
        "events": "oom_kill 1",
    }.items():
        (service / ("memory." + key)).write_text(value, encoding="utf-8")
    memory = read_cgroup_memory(tmp_path, proc)
    assert memory["usage_percent"] == 80
    assert memory["oom_kills"] == 1


def test_optional_admin_and_missing_operation(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    router = APIRouter()
    monkeypatch.delenv("SERVICE_ADMIN_TOKEN", raising=False)
    factories = {"text": lambda: {"convert": str.upper}}

    @router.get("/convert", openapi_extra=inference("convert"))
    async def convert(request: Request):
        return await request.app.state.scheduler.run("convert", "a")

    calls = []

    def make(enabled, operation="convert"):
        path.write_text(
            yaml.safe_dump(
                {
                    "admin": {"enabled": enabled},
                    "model_pools": {
                        "pool": {"model": "text", "operations": [operation]}
                    },
                }
            ),
            encoding="utf-8",
        )
        return create_model_app(router, factories, config_path=path, on_restart=lambda: calls.append(True))

    with TestClient(make(False)) as client:
        assert client.get("/admin/").status_code == 404
        assert client.get("/admin/api/status").status_code == 404
        assert client.get("/convert").json() == "A"
    with TestClient(make(True), base_url="http://10.0.0.1:8080") as client:
        url = "/admin/api/pool"
        revision = client.get(url).json()["saved"]["revision"]
        body = {"revision": revision, "pools": {"pool": {"workers": 2, "max_queue": 1, "queue_timeout": 5}}}
        assert client.put(url, json=body).status_code == 200
        assert client.post("/admin/api/restart", headers={"Origin": str(client.base_url).rstrip("/")}).status_code == 202
        assert calls == [True]
    with (
        pytest.raises(ValueError, match="missing pool for convert"),
        TestClient(make(False, "wrong")),
    ):
        pytest.fail("unexpected startup")
