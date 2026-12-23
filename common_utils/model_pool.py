"""Event-loop-local scheduling for synchronous, thread-affine model replicas."""

import asyncio
import math
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from inspect import iscoroutinefunction

from src.scheduler import QueueFullError, RunCancelledError, RunState, Scheduler

Factory = Callable[[], Mapping[str, Callable]]


class PoolBusy(RuntimeError):
    """No admission capacity or the deadline for an idle worker expired."""


class PoolUnavailable(RuntimeError):
    """The operation is disabled or the scheduler is outside its lifespan."""


class _Pool:
    def __init__(self, name, config, factories):
        keys = {"model", "operations", "workers", "max_queue", "queue_timeout"}
        if not isinstance(config, dict) or config.keys() - keys:
            raise ValueError(f"{name}: invalid pool configuration")
        model = config.get("model")
        if not isinstance(model, str):
            raise TypeError(f"{name}: expected a model key")
        if not callable(factories.get(model)) or iscoroutinefunction(factories[model]):
            raise ValueError(f"{name}: unknown model {model!r}")
        self.name = name
        self.factory = factories[model]
        self.operations = config.get("operations")
        self.workers = config.get("workers", 1)
        self.max_queue = config.get("max_queue", 32)
        self.timeout = config.get("queue_timeout", 30)
        if (
            not isinstance(self.operations, list)
            or not self.operations
            or not all(isinstance(op, str) and op.strip() for op in self.operations)
        ):
            raise ValueError(f"{name}: expected a non-empty list of operations")
        if type(self.workers) is not int or self.workers < 1:
            raise ValueError(f"{name}: workers must be a positive integer")
        if type(self.max_queue) is not int or self.max_queue < 0:
            raise ValueError(f"{name}: max_queue must be a non-negative integer")
        if (
            type(self.timeout) not in (int, float)
            or not math.isfinite(self.timeout)
            or self.timeout <= 0
        ):
            raise ValueError(f"{name}: queue_timeout must be positive and finite")
        self.executors = []
        self.engine = Scheduler()
        self.ready = False

    @staticmethod
    def _bind(executor, handlers):
        async def handle(item):
            operation, args, kwargs = item.payload
            future = asyncio.get_running_loop().run_in_executor(
                executor, lambda: handlers[operation](*args, **kwargs)
            )
            try:
                return await asyncio.shield(future)
            except asyncio.CancelledError:
                # Native inference cannot be interrupted. Keep the slot reserved.
                await future
                raise

        return handle

    async def start(self):
        self.engine = Scheduler(max_queue_size=self.max_queue or None)
        # Sequential loading bounds the peak during e.g. FP32 -> FP16 conversion.
        for index in range(self.workers):
            executor = ThreadPoolExecutor(1, thread_name_prefix=f"{self.name}-{index}")
            self.executors.append(executor)
            handlers = await asyncio.get_running_loop().run_in_executor(
                executor, self.factory
            )
            if not isinstance(handlers, Mapping):
                raise TypeError(f"{self.name}: expected a mapping of operations")
            for op in self.operations:
                if not callable(handlers.get(op)) or iscoroutinefunction(handlers[op]):
                    raise ValueError(f"{self.name}: expected synchronous {op!r}")
            self.engine.register_worker(
                f"{self.name}-{index + 1}",
                capacity=1,
                handler=self._bind(executor, handlers),
            )
        self.ready = True

    def status(self):
        stats = self.engine.stats()
        return {
            "workers": self.workers,
            "ready": self.workers if self.ready else 0,
            "busy": stats.reserved,
            "waiting": stats.queued,
            "operations": list(self.operations),
        }

    async def run(self, operation, *args, **kwargs):
        if not self.ready:
            raise PoolUnavailable(self.name)
        if self.max_queue == 0 and self.engine.stats().reserved >= self.workers:
            raise PoolBusy(self.name)
        try:
            handle = self.engine.submit((operation, args, kwargs))
        except QueueFullError as exc:
            raise PoolBusy(self.name) from exc

        # Queue deadline only. Scheduler.timeout covers execution as well.
        expired = False

        def expire():
            nonlocal expired
            if handle.state is RunState.QUEUED:
                expired = handle.cancel()

        timer = asyncio.get_running_loop().call_later(self.timeout, expire)
        try:
            return await handle.wait()
        except asyncio.CancelledError:
            handle.cancel()
            raise
        except RunCancelledError as exc:
            if expired:
                raise PoolBusy(self.name) from exc
            raise PoolUnavailable(self.name) from exc
        finally:
            timer.cancel()

    async def close(self):
        self.ready = False
        await self.engine.shutdown()
        for executor in self.executors:
            await asyncio.to_thread(executor.shutdown)
        self.executors.clear()


class ModelScheduler:
    """Create one scheduler per application lifespan. Only pooled factories run."""

    def __init__(self, pools: dict, factories: Mapping[str, Factory]):
        if not isinstance(pools, dict):
            raise TypeError("model_pools must be a mapping")
        self._pools = {}
        self._operations = {}
        for name, config in pools.items():
            if not isinstance(name, str) or not name.strip():
                raise ValueError("Expected a non-empty pool name")
            pool = self._pools[name] = _Pool(name, config, factories)
            for op in pool.operations:
                if op in self._operations:
                    raise ValueError(f"Duplicate operation {op!r}")
                self._operations[op] = pool

    def pool_for(self, operation: str) -> str | None:
        pool = self._operations.get(operation)
        return pool.name if pool else None

    def is_ready(self, operation: str) -> bool:
        pool = self._operations.get(operation)
        return pool is not None and pool.ready

    def status(self) -> dict:
        return {name: pool.status() for name, pool in self._pools.items()}

    async def run(self, operation: str, *args, **kwargs):
        pool = self._operations.get(operation)
        if pool is None:
            raise PoolUnavailable(operation)
        return await pool.run(operation, *args, **kwargs)

    async def __aenter__(self):
        if any(pool.executors for pool in self._pools.values()):
            raise RuntimeError("Scheduler already started")
        try:
            for pool in self._pools.values():
                await pool.start()
            return self
        except BaseException:
            await self.__aexit__(None, None, None)
            raise

    async def __aexit__(self, *exc):
        await asyncio.gather(*(pool.close() for pool in self._pools.values()))
