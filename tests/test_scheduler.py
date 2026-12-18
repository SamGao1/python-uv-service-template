import asyncio
import unittest

from src.scheduler import (
    QueueFullError,
    RunCancelledError,
    RunState,
    RunTimeoutError,
    Scheduler,
    SchedulerClosedError,
    WorkItem,
)


async def wait_until(predicate, timeout=1.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met before timeout")
        await asyncio.sleep(0)


class SchedulerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        scheduler = getattr(self, "scheduler", None)
        if scheduler is not None:
            await scheduler.shutdown()

    async def test_runs_worker_and_returns_result(self):
        self.scheduler = Scheduler()
        seen = []

        async def handler(item: WorkItem):
            seen.append(item)
            return {"echo": item.payload}

        self.scheduler.register_worker(
            "gpu-0", capacity=1, handler=handler, model_version="v2"
        )
        handle = self.scheduler.submit(
            {"text": "hello"}, run_id="r1", model_version="v2"
        )
        self.assertEqual(await handle.wait(), {"echo": {"text": "hello"}})
        self.assertEqual(handle.run_id, "r1")
        self.assertEqual(handle.state, RunState.SUCCEEDED)
        self.assertTrue(handle.done())
        self.assertEqual(seen[0].attempt, 1)
        self.assertEqual(self.scheduler.stats().reserved, 0)

    async def test_capacity_limits_concurrency_and_queues_fifo(self):
        self.scheduler = Scheduler()
        gate = asyncio.Event()
        started = []
        active = 0
        peak = 0

        async def handler(item):
            nonlocal active, peak
            started.append(item.payload)
            active += 1
            peak = max(peak, active)
            try:
                await gate.wait()
            finally:
                active -= 1
            return item.payload

        self.scheduler.register_worker("gpu-0", capacity=2, handler=handler)
        handles = [self.scheduler.submit(i) for i in range(3)]
        await wait_until(lambda: len(started) == 2)
        self.assertEqual(started, [0, 1])
        self.assertEqual(self.scheduler.stats().queued, 1)
        self.assertEqual(self.scheduler.stats().running, 2)
        self.assertEqual(self.scheduler.stats().reserved, 2)
        gate.set()
        self.assertEqual(
            await asyncio.gather(*(handle.wait() for handle in handles)),
            [0, 1, 2],
        )
        self.assertEqual(peak, 2)
        self.assertEqual(self.scheduler.stats().reserved, 0)

    async def test_spreads_runs_across_idle_workers(self):
        self.scheduler = Scheduler()
        gate = asyncio.Event()
        placed = []

        def make_handler(worker_id):
            async def handler(item):
                placed.append((item.payload, worker_id))
                await gate.wait()
                return worker_id

            return handler

        self.scheduler.register_worker("w1", capacity=1, handler=make_handler("w1"))
        self.scheduler.register_worker("w2", capacity=1, handler=make_handler("w2"))
        first = self.scheduler.submit("a")
        second = self.scheduler.submit("b")
        await wait_until(lambda: len(placed) == 2)
        self.assertEqual(dict(placed), {"a": "w1", "b": "w2"})
        gate.set()
        self.assertEqual(await first.wait(), "w1")
        self.assertEqual(await second.wait(), "w2")

    async def test_model_version_filter_skips_ineligible_run(self):
        self.scheduler = Scheduler()
        ran = []

        async def handler(item):
            ran.append((item.payload, item.attempt))
            return item.payload

        self.scheduler.register_worker(
            "v1", capacity=1, handler=handler, model_version="v1"
        )
        needs_v2 = self.scheduler.submit("needs-v2", model_version="v2")
        needs_v1 = self.scheduler.submit("needs-v1", model_version="v1")
        await wait_until(lambda: ran == [("needs-v1", 1)])
        self.assertEqual(needs_v2.state, RunState.QUEUED)
        self.assertEqual(await needs_v1.wait(), "needs-v1")
        self.scheduler.register_worker(
            "v2", capacity=1, handler=handler, model_version="v2"
        )
        self.assertEqual(await needs_v2.wait(), "needs-v2")
        self.assertEqual(ran, [("needs-v1", 1), ("needs-v2", 1)])

    async def test_bounded_queue_rejects_then_recovers(self):
        self.scheduler = Scheduler(max_queue_size=1)
        gate = asyncio.Event()
        started = asyncio.Event()

        async def handler(item):
            started.set()
            await gate.wait()
            return item.payload

        self.scheduler.register_worker("w", capacity=1, handler=handler)
        first = self.scheduler.submit("first")
        await started.wait()
        second = self.scheduler.submit("second")
        with self.assertRaises(QueueFullError):
            self.scheduler.submit("overflow")
        self.assertTrue(second.cancel())
        with self.assertRaises(RunCancelledError):
            await second.wait()
        third = self.scheduler.submit("third")
        gate.set()
        self.assertEqual(await first.wait(), "first")
        self.assertEqual(await third.wait(), "third")
        self.assertEqual(self.scheduler.stats().reserved, 0)

    async def test_timeout_covers_queue_wait(self):
        self.scheduler = Scheduler()
        called = False

        async def handler(item):
            nonlocal called
            called = True
            return item.payload

        handle = self.scheduler.submit("x", timeout=0.02)
        with self.assertRaises(RunTimeoutError):
            await handle.wait()
        self.assertEqual(handle.state, RunState.TIMED_OUT)
        self.assertFalse(handle.cancel())
        self.scheduler.register_worker("w", capacity=1, handler=handler)
        await asyncio.sleep(0)
        self.assertFalse(called)
        self.assertEqual(self.scheduler.stats().queued, 0)

    async def test_timeout_releases_slot_only_after_handler_exits(self):
        self.scheduler = Scheduler()
        started = asyncio.Event()
        release = asyncio.Event()

        async def handler(item):
            if item.payload == "slow":
                started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    # Simulate a worker that swallows cancellation during
                    # cleanup and returns a late result.
                    await release.wait()
                    return "late"
            return item.payload

        self.scheduler.register_worker("w", capacity=1, handler=handler)
        slow = self.scheduler.submit("slow", timeout=0.02)
        await started.wait()
        nxt = self.scheduler.submit("next")
        with self.assertRaises(RunTimeoutError):
            await slow.wait()
        await asyncio.sleep(0)
        self.assertEqual(nxt.state, RunState.QUEUED)
        self.assertEqual(self.scheduler.stats().reserved, 1)
        release.set()
        self.assertEqual(await asyncio.wait_for(nxt.wait(), 1.0), "next")
        with self.assertRaises(RunTimeoutError):
            await slow.wait()
        self.assertEqual(self.scheduler.stats().reserved, 0)

    async def test_cancel_queued_and_running(self):
        self.scheduler = Scheduler()
        gate = asyncio.Event()
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def handler(item):
            started.set()
            try:
                await gate.wait()
            finally:
                cancelled.set()
            return item.payload

        self.scheduler.register_worker("w", capacity=1, handler=handler)
        running = self.scheduler.submit("running")
        await started.wait()
        queued = self.scheduler.submit("queued")
        self.assertEqual(queued.state, RunState.QUEUED)
        self.assertTrue(queued.cancel())
        self.assertFalse(queued.cancel())
        with self.assertRaises(RunCancelledError):
            await queued.wait()
        self.assertTrue(running.cancel())
        with self.assertRaises(RunCancelledError):
            await running.wait()
        await asyncio.wait_for(cancelled.wait(), 1.0)
        await wait_until(lambda: self.scheduler.stats().reserved == 0)
        self.assertEqual(self.scheduler.stats().queued, 0)

    async def test_retry_and_default_failure_propagation(self):
        self.scheduler = Scheduler()
        attempts = []

        async def flaky(item):
            attempts.append((item.payload, item.attempt))
            if item.payload == "retry" and item.attempt == 1:
                raise ValueError("first attempt fails")
            return "ok"

        async def broken(item):
            raise ValueError("always fails")

        self.scheduler.register_worker("w1", capacity=1, handler=flaky)
        handle = self.scheduler.submit("retry", max_attempts=2)
        self.assertEqual(await handle.wait(), "ok")
        self.assertEqual(handle.attempts, 2)
        self.assertEqual(attempts, [("retry", 1), ("retry", 2)])

        self.scheduler.unregister_worker("w1")
        self.scheduler.register_worker("w2", capacity=1, handler=broken)
        failed = self.scheduler.submit("fail")
        with self.assertRaises(ValueError):
            await failed.wait()
        self.assertEqual(failed.state, RunState.FAILED)
        self.assertEqual(self.scheduler.stats().reserved, 0)

        self.scheduler.unregister_worker("w2")
        self.scheduler.register_worker("w1", capacity=1, handler=flaky)
        self.assertEqual(await self.scheduler.run("z"), "ok")

    async def test_cost_reserves_multiple_slots(self):
        self.scheduler = Scheduler()
        gate = asyncio.Event()
        started = []

        async def handler(item):
            started.append(item.payload)
            await gate.wait()
            return item.payload

        self.scheduler.register_worker("w", capacity=2, handler=handler)
        big = self.scheduler.submit("big", cost=2)
        await wait_until(lambda: started == ["big"])
        little = self.scheduler.submit("little", cost=1)
        await asyncio.sleep(0)
        self.assertEqual(little.state, RunState.QUEUED)
        self.assertEqual(self.scheduler.stats().reserved, 2)
        gate.set()
        self.assertEqual(await big.wait(), "big")
        self.assertEqual(await little.wait(), "little")
        self.assertEqual(started, ["big", "little"])

    async def test_unregister_leaves_inflight_run_alone(self):
        self.scheduler = Scheduler()
        gate = asyncio.Event()
        started = asyncio.Event()

        async def handler(item):
            started.set()
            await gate.wait()
            return f"old:{item.payload}"

        async def replacement(item):
            return f"new:{item.payload}"

        self.scheduler.register_worker("w", capacity=1, handler=handler)
        inflight = self.scheduler.submit("a")
        await started.wait()
        self.scheduler.unregister_worker("w")
        self.assertEqual(self.scheduler.stats().workers, 0)
        self.scheduler.register_worker("w", capacity=1, handler=replacement)
        fresh = self.scheduler.submit("b")
        self.assertEqual(await fresh.wait(), "new:b")
        gate.set()
        self.assertEqual(await inflight.wait(), "old:a")
        self.assertEqual(self.scheduler.stats().reserved, 0)

    async def test_update_capacity_allows_more_concurrency(self):
        self.scheduler = Scheduler()
        gate = asyncio.Event()
        started = []

        async def handler(item):
            started.append(item.payload)
            await gate.wait()
            return item.payload

        self.scheduler.register_worker("w", capacity=1, handler=handler)
        first = self.scheduler.submit("a")
        await wait_until(lambda: started == ["a"])
        with self.assertRaises(ValueError):
            self.scheduler.update_worker_capacity("w", 0)
        self.scheduler.update_worker_capacity("w", 2)
        second = self.scheduler.submit("b")
        await wait_until(lambda: started == ["a", "b"])
        gate.set()
        self.assertEqual(await asyncio.gather(first.wait(), second.wait()), ["a", "b"])

    async def test_cancelling_run_caller_cancels_underlying_run(self):
        self.scheduler = Scheduler()
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def handler(item):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        self.scheduler.register_worker("w", capacity=1, handler=handler)
        caller = asyncio.create_task(self.scheduler.run("x"))
        await started.wait()
        caller.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await caller
        await asyncio.wait_for(stopped.wait(), 1.0)
        await wait_until(lambda: self.scheduler.stats().reserved == 0)

    async def test_shutdown_cancels_pending_and_rejects_new_work(self):
        self.scheduler = Scheduler()
        started = asyncio.Event()

        async def blocking(item):
            started.set()
            await asyncio.Event().wait()

        self.scheduler.register_worker("w", capacity=1, handler=blocking)
        running = self.scheduler.submit("running")
        await started.wait()
        queued = self.scheduler.submit("queued")
        await self.scheduler.shutdown()
        with self.assertRaises(RunCancelledError):
            await running.wait()
        with self.assertRaises(RunCancelledError):
            await queued.wait()
        with self.assertRaises(SchedulerClosedError):
            self.scheduler.submit("late")
        self.assertEqual(self.scheduler.stats().workers, 0)

    async def test_input_validation(self):
        self.scheduler = Scheduler()
        with self.assertRaises(ValueError):
            self.scheduler.submit("x", cost=0)
        with self.assertRaises(ValueError):
            self.scheduler.submit("x", timeout=0)
        with self.assertRaises(ValueError):
            self.scheduler.submit("x", max_attempts=0)
        self.scheduler.register_worker("w", capacity=1, handler=lambda item: None)
        with self.assertRaises(ValueError):
            self.scheduler.register_worker("w", capacity=1, handler=lambda item: None)
        with self.assertRaises(ValueError):
            self.scheduler.register_worker("x", capacity=0, handler=lambda item: None)
        with self.assertRaises(KeyError):
            self.scheduler.unregister_worker("missing")


if __name__ == "__main__":
    unittest.main()
