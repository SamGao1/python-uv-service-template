"""Exercise real worker threads without loading model weights."""

import asyncio
import threading
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock

from common_utils.model_pool import ModelScheduler, PoolBusy, PoolUnavailable


def pool(operation="embed", workers=1, **options):
    return {
        "model": operation,
        "operations": [operation],
        "workers": workers,
        "max_queue": 1,
        "queue_timeout": 5,
        **options,
    }


async def wait_until(condition):
    async with asyncio.timeout(3):
        while not condition():
            await asyncio.sleep(0.001)


class ModelPoolTests(IsolatedAsyncioTestCase):
    async def test_parallel_pools_reuse_the_first_available_replica(self):
        def factory(operation):
            def load():
                owner = threading.get_ident()

                def infer(started, *, release):
                    self.assertEqual(threading.get_ident(), owner)
                    started.set()
                    self.assertTrue(release.wait(10))
                    return operation, owner

                return {operation: infer}

            return load

        unused = Mock(side_effect=AssertionError("CPU tokenizer must stay local"))
        scheduler = ModelScheduler(
            {"bge-m3": pool(workers=3), "reranker": pool("rerank", workers=2)},
            {"embed": factory("embed"), "rerank": factory("rerank"), "cpu": unused},
        )
        self.assertEqual(scheduler.pool_for("embed"), "bge-m3")
        async with scheduler:
            operations = ["embed"] * 3 + ["rerank"] * 2 + ["embed"]
            started = [threading.Event() for _ in operations]
            release = [threading.Event() for _ in operations]
            tasks = []
            try:
                for i, operation in enumerate(operations):
                    if i == 5:
                        await wait_until(lambda: all(e.is_set() for e in started[:5]))
                    call = scheduler.run(operation, started[i], release=release[i])
                    tasks.append(asyncio.create_task(call))
                await wait_until(lambda: scheduler.status()["bge-m3"]["waiting"] == 1)
                self.assertEqual(scheduler.status()["reranker"]["busy"], 2)
                self.assertFalse(started[5].is_set())
                release[1].set()
                await wait_until(started[5].is_set)
            finally:
                for event in release:
                    event.set()
                results = await asyncio.gather(*tasks)
            self.assertEqual([op for op, _ in results], operations)
            self.assertEqual(len({ident for _, ident in results[:5]}), 5)
            self.assertEqual(results[5], results[1])
        unused.assert_not_called()
        self.assertFalse(scheduler.is_ready("embed"))

    async def test_cancellation_does_not_free_worker_or_leak_queue_slot(self):
        started, release = threading.Event(), threading.Event()
        calls = []

        def infer(value):
            calls.append(value)
            started.set()
            self.assertTrue(release.wait(10))
            return value

        async with ModelScheduler(
            {"bge": pool(queue_timeout=0.5)}, {"embed": lambda: {"embed": infer}}
        ) as scheduler:
            running = asyncio.create_task(scheduler.run("embed", 1))
            try:
                await wait_until(started.is_set)
                running.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await running
                self.assertEqual(scheduler.status()["bge"]["busy"], 1)
                queued = asyncio.create_task(scheduler.run("embed", 2))
                await wait_until(lambda: scheduler.status()["bge"]["waiting"] == 1)
                with self.assertRaises(PoolBusy):
                    await scheduler.run("embed", 3)
                queued.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await queued
                with self.assertRaises(PoolBusy):
                    await scheduler.run("embed", 4)
                self.assertEqual(scheduler.status()["bge"]["waiting"], 0)
            finally:
                release.set()
            self.assertEqual(await scheduler.run("embed", 5), 5)
            self.assertEqual(calls, [1, 5])

    async def test_failure_releases_worker_and_shutdown_rejects_work(self):
        scheduler = ModelScheduler({"bge": pool()}, {"embed": lambda: {"embed": int}})
        with self.assertRaises(PoolUnavailable):
            await scheduler.run("embed", "1")
        async with scheduler:
            with self.assertRaises(PoolUnavailable):
                await scheduler.run("unknown")
            with self.assertRaises(ValueError):
                await scheduler.run("embed", "invalid")
            self.assertEqual(await scheduler.run("embed", "2"), 2)
        with self.assertRaises(PoolUnavailable):
            await scheduler.run("embed", "3")

    async def test_partial_startup_failure_releases_loaded_replica(self):
        def load():
            if threads:
                raise RuntimeError("load failed")
            threads.append(threading.current_thread())
            return {"embed": str}

        threads = []
        scheduler = ModelScheduler({"bge": pool(workers=2)}, {"embed": load})
        with self.assertRaises(RuntimeError):
            async with scheduler:
                self.fail("incomplete pool accepted work")
        self.assertFalse(threads[0].is_alive())
        self.assertFalse(scheduler.is_ready("embed"))

    async def test_rejects_invalid_or_ambiguous_configuration(self):
        for config in (
            {"bge": pool(workers=0)},
            {"bge": pool(max_queue=-1)},
            {"bge": pool(queue_timeout=0)},
            {"bge": pool("unknown")},
            {"a": pool(), "b": pool()},
        ):
            with self.subTest(config=config), self.assertRaises(ValueError):
                async with ModelScheduler(config, {"embed": lambda: {"embed": str}}):
                    self.fail("invalid pool configuration accepted")
