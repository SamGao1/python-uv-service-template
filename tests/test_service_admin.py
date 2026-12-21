"""service_admin：配置存储、指标、管理 API 与 DemoPool 调度。"""
from __future__ import annotations

import asyncio
import json
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import uvicorn
from fastapi import FastAPI
from pydantic import ValidationError

from src.service_admin import (
    PerformanceMonitor,
    PoolConfig,
    PoolConfigStore,
    RequestMetrics,
    register_admin,
)
from src.service_admin.demo import DemoPool

DEFAULTS = {
    "workers": [{"id": "worker-1", "device": "cuda:0", "enabled": True}],
    "max_queue_size": 256,
    "request_timeout_s": 120,
}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class LiveServer:
    def __init__(self, app):
        self.port = _free_port()
        self.server = uvicorn.Server(uvicorn.Config(
            app, host="127.0.0.1", port=self.port, log_level="warning", access_log=False))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self):
        self.thread.start()
        deadline = time.time() + 15
        while time.time() < deadline and not self.server.started and self.thread.is_alive():
            time.sleep(0.05)
        if not self.server.started:
            raise RuntimeError("test server did not start")
        return self

    def __exit__(self, *exc_info):
        self.server.should_exit = True
        self.thread.join(15)
        if self.thread.is_alive():
            raise RuntimeError("test server did not stop")

    def request(self, method, path, body=None, headers=None, timeout=10):
        url = f"http://127.0.0.1:{self.port}{path}"
        request_headers = dict(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json")
        request = urllib.request.Request(url, data=data, headers=request_headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8")
                try:
                    parsed = json.loads(raw)
                except ValueError:
                    parsed = raw
                return response.status, parsed
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = raw
            return exc.code, parsed


class FakeMonitor:
    def system(self):
        return {
            "ts": time.time(), "cpu_percent": 12.5,
            "memory": {"used_mb": 1024, "total_mb": 4096, "percent": 25.0},
            "gpus": [{"index": 0, "name": "Fake GPU", "utilization": 30.0,
                      "memory_used_mb": 1024, "memory_total_mb": 8192, "memory_percent": 12.5,
                      "temperature_c": 50.0, "power_w": 60.0}],
            "host": {"hostname": "test-host", "platform": "test", "cpu_count": 4},
            "process": {"pid": 1, "rss_mb": 100.0},
        }

    def history(self):
        return [{"ts": time.time(), "cpu_percent": 12.5, "memory_percent": 25.0,
                 "gpu_percent": 30.0, "vram_percent": 12.5, "rps": 0.0, "queued": 0, "running": 0}]

    def devices(self):
        return [{"value": "cuda:0", "label": "GPU 0 · Fake GPU · 8 GB"}, {"value": "cpu", "label": "CPU"}]


class PoolConfigTests(unittest.TestCase):
    def test_validation_and_store_roundtrip(self):
        config = PoolConfig.model_validate(DEFAULTS)
        self.assertEqual(len(config.config_hash()), 16)
        for payload in (
            {"workers": []},
            {"workers": [{"id": "worker-1"}, {"id": "worker-1"}]},
            {"workers": [{"id": "worker-1", "enabled": False}]},
            {"workers": [{"id": "worker-1", "device": "gpu:0"}]},
            {"workers": [{"id": "worker-1"}], "max_queue_size": 0},
            {"workers": [{"id": "worker-1"}], "extra": 1},
        ):
            with self.subTest(payload=payload), self.assertRaises(ValidationError):
                PoolConfig.model_validate(payload)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "worker_pool.json"
            store = PoolConfigStore(path, DEFAULTS)
            self.assertEqual(store.load().model_dump(mode="json"), config.model_dump(mode="json"))
            updated = config.model_copy(deep=True)
            updated.workers.append(updated.workers[0].model_copy(update={"id": "worker-2"}))
            updated.max_queue_size = 32
            store.save(updated)
            self.assertEqual(store.load().model_dump(mode="json"), updated.model_dump(mode="json"))
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["max_queue_size"], 32)
            path.write_text("{bad", encoding="utf-8")
            with self.assertRaises(ValueError):
                store.load()


class MetricsTests(unittest.TestCase):
    def test_request_metrics_snapshot(self):
        metrics = RequestMetrics(window_s=30)
        for index in range(4):
            metrics.begin()
            metrics.end(time.perf_counter(), ok=index != 1, items=2)
        snapshot = metrics.snapshot()
        self.assertEqual(snapshot["total"], 4)
        self.assertEqual(snapshot["errors"], 1)
        self.assertEqual(snapshot["items"], 8)
        self.assertEqual(snapshot["in_flight"], 0)
        self.assertEqual(snapshot["latency_ms"]["samples"], 4)
        self.assertGreaterEqual(snapshot["latency_ms"]["p95"], snapshot["latency_ms"]["p50"])


class DemoPoolTests(unittest.IsolatedAsyncioTestCase):
    async def test_demo_pool_dispatches_and_reports_workers(self):
        config = PoolConfig.model_validate({
            "workers": [
                {"id": "worker-1", "device": "cpu", "enabled": True},
                {"id": "worker-2", "device": "cpu", "enabled": True},
                {"id": "worker-3", "device": "cpu", "enabled": False},
            ],
            "max_queue_size": 8, "request_timeout_s": 10,
        })
        pool = DemoPool(config)
        await pool.start()
        try:
            self.assertEqual(pool.ready_count, 2)
            first, second = await asyncio.gather(pool.infer({"something": "a"}), pool.infer({"something": "b"}))
            self.assertEqual(first["echo"], {"something": "a"})
            self.assertEqual(second["echo"], {"something": "b"})
            self.assertEqual({first["worker_id"], second["worker_id"]}, {"worker-1", "worker-2"})
            workers = {worker["id"]: worker for worker in pool.workers_snapshot()}
            self.assertEqual(workers["worker-1"]["processed"] + workers["worker-2"]["processed"], 2)
            self.assertEqual(workers["worker-3"]["status"], "disabled")
            self.assertEqual(pool.stats()["workers"], 2)
            self.assertEqual(pool.stats()["capacity"], 2)
        finally:
            await pool.stop()
        self.assertEqual(pool.ready_count, 0)
        self.assertTrue(all(worker["status"] == "stopped" for worker in pool.workers_snapshot()))


class AdminApiTests(unittest.TestCase):
    def make_app(self, *, admin_token="", pool=None, on_restart=None):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.store_path = Path(self.tempdir.name) / "worker_pool.json"
        self.store = PoolConfigStore(self.store_path, DEFAULTS)
        app = FastAPI()
        self.metrics = RequestMetrics()
        self.boot = register_admin(
            app, store=self.store, monitor=FakeMonitor(), metrics=self.metrics,
            pool=pool, on_restart=on_restart, admin_token=admin_token,
            labels={"title": "测试管理台", "pool_title": "测试 Worker 池"},
        )
        return app

    def test_admin_routes_auth_save_and_restart(self):
        pool = DemoPool(PoolConfig.model_validate(DEFAULTS))
        restarts = []
        app = self.make_app(admin_token="secret", pool=pool, on_restart=lambda: restarts.append(1))
        with LiveServer(app) as live:
            status, html = live.request("GET", "/admin/")
            self.assertEqual(status, 200)
            self.assertIn("Worker 池配置", html)

            status, body = live.request("GET", "/admin/api/status")
            self.assertEqual(status, 200)
            self.assertEqual(body["service"]["version"], "0.1.0")
            self.assertTrue(body["service"]["restart_supported"])
            self.assertTrue(body["pool"]["active"])
            self.assertEqual(body["pool"]["ready_count"], 0)
            self.assertEqual(body["service"]["status"], "starting")
            self.assertEqual(body["service"]["labels"]["title"], "测试管理台")
            self.assertEqual(body["metrics"]["total"], 0)
            self.assertEqual(body["system"]["cpu_percent"], 12.5)
            self.assertEqual(body["history"][0]["cpu_percent"], 12.5)
            self.assertTrue(body["admin_auth_required"])
            self.assertFalse(body["dependency"]["enabled"])

            status, body = live.request("GET", "/admin/api/pool")
            self.assertEqual(status, 200)
            self.assertEqual(body["saved"], body["running"])
            self.assertFalse(body["restart_required"])
            self.assertIn({"value": "cpu", "label": "CPU"}, body["devices"])

            new_config = {
                "workers": [
                    {"id": "worker-1", "device": "cpu", "enabled": True},
                    {"id": "worker-2", "device": "cpu", "enabled": True},
                ],
                "max_queue_size": 64, "request_timeout_s": 30,
            }
            self.assertEqual(live.request("PUT", "/admin/api/pool", new_config)[0], 401)
            self.assertEqual(live.request("PUT", "/admin/api/pool", new_config,
                                          headers={"X-Admin-Token": "wrong"})[0], 401)
            status, body = live.request("PUT", "/admin/api/pool", new_config,
                                        headers={"X-Admin-Token": "secret"})
            self.assertEqual(status, 200)
            self.assertEqual(len(body["saved"]["workers"]), 2)
            self.assertEqual(len(body["running"]["workers"]), 1)
            self.assertTrue(body["restart_required"])
            self.assertEqual(json.loads(self.store_path.read_text(encoding="utf-8")), new_config)

            invalid = {"workers": [{"id": "worker-1", "enabled": False}],
                       "max_queue_size": 8, "request_timeout_s": 5}
            self.assertEqual(live.request("PUT", "/admin/api/pool", invalid,
                                          headers={"X-Admin-Token": "secret"})[0], 422)

            self.assertEqual(live.request("POST", "/admin/api/restart")[0], 401)
            status, body = live.request("POST", "/admin/api/restart", headers={"X-Admin-Token": "secret"})
            self.assertEqual(status, 202)
            self.assertTrue(body["accepted"])
            self.assertEqual(restarts, [1])

    def test_no_pool_mode_and_restart_unsupported(self):
        app = self.make_app(admin_token="")
        with LiveServer(app) as live:
            status, body = live.request("GET", "/admin/api/status")
            self.assertEqual(status, 200)
            self.assertFalse(body["pool"]["active"])
            self.assertEqual(body["service"]["status"], "ok")
            self.assertFalse(body["service"]["restart_supported"])
            self.assertEqual(live.request("POST", "/admin/api/restart")[0], 503)


if __name__ == "__main__":
    unittest.main()
