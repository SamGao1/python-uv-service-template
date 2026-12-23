"""In-process async scheduler for capacity-limited model workers.

The scheduler owns queues, capacity reservations, run state, and result
correlation. It knows nothing about HTTP, GPU APIs, or model implementations:
a worker is an async handler receiving a WorkItem and returning an opaque
result. One instance must be used from a single event loop thread.
"""

from __future__ import annotations

import asyncio
import math
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any, TypeVar
from uuid import uuid4

T = TypeVar("T")
R = TypeVar("R")


class RunState(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


_TERMINAL_STATES = frozenset(
    {
        RunState.SUCCEEDED,
        RunState.FAILED,
        RunState.CANCELLED,
        RunState.TIMED_OUT,
    }
)


class SchedulerError(Exception):
    """Base class for errors produced by the scheduler itself."""


class QueueFullError(SchedulerError):
    """The bounded queue cannot accept another run."""


class SchedulerClosedError(SchedulerError):
    """The scheduler has been shut down."""


class RunCancelledError(SchedulerError):
    """The run was cancelled by its caller or by scheduler shutdown."""


class RunTimeoutError(SchedulerError):
    """The run's queue-plus-execution deadline expired."""


@dataclass(frozen=True, slots=True)
class WorkItem[T]:
    """Opaque job handed to a worker handler."""

    run_id: str
    payload: T
    attempt: int


WorkerHandler = Callable[[WorkItem[T]], Awaitable[R]]


@dataclass(frozen=True, slots=True)
class SchedulerStats:
    queued: int
    running: int
    workers: int
    capacity: int
    reserved: int


@dataclass(slots=True, eq=False)
class _Worker[T, R]:
    worker_id: str
    capacity: int
    handler: WorkerHandler[T, R]
    model_version: str | None
    reserved: int = 0
    last_assigned: int = 0


@dataclass(slots=True, eq=False)
class _Run[T, R]:
    run_id: str
    payload: T
    cost: int
    required_model_version: str | None
    timeout: float | None
    max_attempts: int
    state: RunState = RunState.QUEUED
    attempts_started: int = 0
    worker: _Worker[T, R] | None = None
    task: asyncio.Task[None] | None = None
    timer: asyncio.TimerHandle | None = None
    done: asyncio.Future[R] | None = None


class RunHandle[T, R]:
    """Caller-facing handle; the same result is delivered to every waiter."""

    def __init__(self, scheduler: Scheduler[T, R], run: _Run[T, R]) -> None:
        self._scheduler = scheduler
        self._run = run

    @property
    def run_id(self) -> str:
        return self._run.run_id

    @property
    def state(self) -> RunState:
        return self._run.state

    @property
    def attempts(self) -> int:
        return self._run.attempts_started

    def done(self) -> bool:
        return self._run.done.done() if self._run.done is not None else False

    def cancel(self) -> bool:
        """Request cancellation; returns False if the run already finished."""
        return self._scheduler._cancel_run(self._run)

    async def wait(self) -> R:
        """Wait for the result without coupling caller cancellation to the run.

        Cancelling the task awaiting wait() leaves the run owned by the
        scheduler; call cancel() explicitly to stop it.
        """
        assert self._run.done is not None
        return await asyncio.shield(self._run.done)

    def __await__(self):
        return self.wait().__await__()


class Scheduler[T, R]:
    """Async dispatcher for workers with integer slot capacity.

    A run reserves `cost` slots on one worker per attempt. A retry is a new
    attempt on whichever eligible worker has capacity. Dispatch is driven by
    submit, registration, completion, and cancellation; no polling loop runs.
    """

    def __init__(self, *, max_queue_size: int | None = None) -> None:
        if max_queue_size is not None and max_queue_size < 1:
            raise ValueError("max_queue_size must be at least 1 or None")
        self._max_queue_size = max_queue_size
        self._workers: dict[str, _Worker[T, R]] = {}
        self._queued: deque[_Run[T, R]] = deque()
        self._active: dict[str, _Run[T, R]] = {}
        self._assignment_seq = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._closed = False

    def register_worker(
        self,
        worker_id: str,
        *,
        capacity: int,
        handler: WorkerHandler[T, R],
        model_version: str | None = None,
    ) -> None:
        """Register a ready worker.

        `handler` must be an async callable. Blocking work belongs in the
        worker (for example asyncio.to_thread or a model-worker RPC client).
        Raising from the handler fails the run unless attempts remain.
        """
        self._check_open()
        if not worker_id:
            raise ValueError("worker_id must not be empty")
        if worker_id in self._workers:
            raise ValueError(f"worker {worker_id!r} is already registered")
        if capacity < 1:
            raise ValueError("capacity must be at least 1")
        if not callable(handler):
            raise TypeError("handler must be callable")
        self._workers[worker_id] = _Worker(
            worker_id=worker_id,
            capacity=capacity,
            handler=handler,
            model_version=model_version,
        )
        self._dispatch()

    def unregister_worker(self, worker_id: str) -> None:
        """Stop routing new runs to a worker; in-flight runs still finish."""
        if worker_id not in self._workers:
            raise KeyError(f"unknown worker {worker_id!r}")
        del self._workers[worker_id]

    def update_worker_capacity(self, worker_id: str, capacity: int) -> None:
        """Set a worker's total slots; cannot drop below currently reserved."""
        self._check_open()
        worker = self._workers.get(worker_id)
        if worker is None:
            raise KeyError(f"unknown worker {worker_id!r}")
        if capacity < 1 or capacity < worker.reserved:
            raise ValueError("capacity must be >= 1 and >= currently reserved slots")
        worker.capacity = capacity
        self._dispatch()

    def submit(
        self,
        payload: T,
        *,
        run_id: str | None = None,
        model_version: str | None = None,
        cost: int = 1,
        timeout: float | None = None,
        max_attempts: int = 1,
    ) -> RunHandle[T, R]:
        """Queue a run and return its handle.

        timeout is a single wall-clock budget from submit through the final
        attempt, including queue wait. `cost` is slot units (default 1), and
        `max_attempts` includes the first attempt. Retries are off by default;
        only enable them for handlers whose work is idempotent.
        """
        self._check_open()
        if cost < 1:
            raise ValueError("cost must be at least 1")
        if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("timeout must be a finite positive number or None")
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        if run_id is None:
            run_id = uuid4().hex
        if run_id in self._active:
            raise ValueError(f"run_id {run_id!r} is already active")
        if self._max_queue_size is not None and len(self._queued) >= self._max_queue_size:
            raise QueueFullError(f"queue is full ({self._max_queue_size} queued runs)")
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
        elif self._loop is not loop:
            raise RuntimeError("scheduler cannot be used from a different event loop")

        run = _Run(
            run_id=run_id,
            payload=payload,
            cost=cost,
            required_model_version=model_version,
            timeout=timeout,
            max_attempts=max_attempts,
            done=loop.create_future(),
        )
        self._active[run_id] = run
        self._queued.append(run)
        if timeout is not None:
            run.timer = loop.call_later(timeout, self._on_timeout, run)
        self._dispatch()
        return RunHandle(self, run)

    async def run(
        self,
        payload: T,
        *,
        run_id: str | None = None,
        model_version: str | None = None,
        cost: int = 1,
        timeout: float | None = None,
        max_attempts: int = 1,
    ) -> R:
        """Submit and await a run; cancelling the caller cancels the run."""
        handle = self.submit(
            payload,
            run_id=run_id,
            model_version=model_version,
            cost=cost,
            timeout=timeout,
            max_attempts=max_attempts,
        )
        try:
            return await handle.wait()
        except asyncio.CancelledError:
            handle.cancel()
            raise

    def stats(self) -> SchedulerStats:
        """Return a cheap snapshot for health checks and metrics adapters."""
        return SchedulerStats(
            queued=sum(1 for run in self._active.values() if run.state is RunState.QUEUED),
            running=sum(1 for run in self._active.values() if run.state is RunState.RUNNING),
            workers=len(self._workers),
            capacity=sum(worker.capacity for worker in self._workers.values()),
            reserved=sum(worker.reserved for worker in self._workers.values()),
        )

    async def shutdown(self) -> None:
        """Stop accepting work, cancel pending runs, and wait for workers to end."""
        if self._closed:
            return
        self._closed = True
        self._queued.clear()
        running_tasks: list[asyncio.Task[None]] = []
        for run in list(self._active.values()):
            if run.state is RunState.RUNNING and run.task is not None:
                running_tasks.append(run.task)
            self._finalize(
                run,
                RunState.CANCELLED,
                error=RunCancelledError("scheduler shut down"),
            )
        for task in running_tasks:
            task.cancel()
        if running_tasks:
            await asyncio.gather(*running_tasks, return_exceptions=True)
        self._workers.clear()

    async def __aenter__(self) -> Scheduler[T, R]:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.shutdown()

    def _check_open(self) -> None:
        if self._closed:
            raise SchedulerClosedError("scheduler is shut down")

    def _select_worker(self, run: _Run[T, R]) -> _Worker[T, R] | None:
        best: _Worker[T, R] | None = None
        best_key: tuple[float, int] | None = None
        for worker in self._workers.values():
            if (
                run.required_model_version is not None
                and worker.model_version != run.required_model_version
            ):
                continue
            if worker.capacity - worker.reserved < run.cost:
                continue
            key = (worker.reserved / worker.capacity, worker.last_assigned)
            if best_key is None or key < best_key:
                best = worker
                best_key = key
        return best

    def _dispatch(self) -> None:
        if self._closed or not self._queued or self._loop is None:
            return
        for run in list(self._queued):
            if run.state is not RunState.QUEUED:
                continue
            worker = self._select_worker(run)
            if worker is None:
                continue
            self._queued.remove(run)
            worker.reserved += run.cost
            self._assignment_seq += 1
            worker.last_assigned = self._assignment_seq
            run.attempts_started += 1
            run.worker = worker
            run.state = RunState.RUNNING
            item = WorkItem(
                run_id=run.run_id,
                payload=run.payload,
                attempt=run.attempts_started,
            )
            run.task = self._loop.create_task(self._execute(run, worker, item))
            run.task.add_done_callback(
                lambda task, current=run, owner=worker: self._ensure_release(task, current, owner)
            )

    def _ensure_release(self, task, run, worker):
        # Cancellation before the first coroutine step skips _execute entirely.
        if task.cancelled() and run.task is task and run.worker is worker:
            self._release(run, worker)
            self._dispatch()

    async def _execute(
        self,
        run: _Run[T, R],
        worker: _Worker[T, R],
        item: WorkItem[T],
    ) -> None:
        result: R | None = None
        error: Exception | None = None
        released = False
        try:
            result = await worker.handler(item)
        except asyncio.CancelledError:
            self._release(run, worker)
            released = True
            if run.state in _TERMINAL_STATES:
                self._dispatch()
                raise
            error = RuntimeError("worker handler was cancelled unexpectedly")
        except Exception as exc:  # noqa: BLE001 - propagate arbitrary worker failures to the caller
            error = exc
        if not released:
            self._release(run, worker)

        # A timed-out/cancelled run's late result is discarded. The slot was
        # released above only after the handler actually stopped running.
        if run.state in _TERMINAL_STATES:
            self._dispatch()
            return
        if error is None:
            self._finalize(run, RunState.SUCCEEDED, result=result)
        elif run.attempts_started < run.max_attempts:
            run.state = RunState.QUEUED
            self._queued.append(run)
        else:
            self._finalize(run, RunState.FAILED, error=error)
        self._dispatch()

    def _release(self, run: _Run[T, R], worker: _Worker[T, R]) -> None:
        worker.reserved -= run.cost
        run.worker = None
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        if run.task is current:
            run.task = None

    def _finalize(
        self,
        run: _Run[T, R],
        state: RunState,
        *,
        result: Any = None,
        error: Exception | None = None,
    ) -> None:
        if run.state in _TERMINAL_STATES:
            return
        run.state = state
        if run.timer is not None:
            run.timer.cancel()
            run.timer = None
        self._active.pop(run.run_id, None)
        done = run.done
        assert done is not None
        if error is not None:
            done.set_exception(error)
            # Mark the exception retrieved so abandoned handles do not warn.
            done.exception()
        else:
            done.set_result(result)

    def _cancel_run(self, run: _Run[T, R]) -> bool:
        if run.state in _TERMINAL_STATES:
            return False
        if run.state is RunState.QUEUED:
            self._queued.remove(run)
        self._finalize(
            run,
            RunState.CANCELLED,
            error=RunCancelledError(f"run {run.run_id} was cancelled"),
        )
        if run.task is not None:
            run.task.cancel()
        return True

    def _on_timeout(self, run: _Run[T, R]) -> None:
        run.timer = None
        if run.state in _TERMINAL_STATES:
            return
        if run.state is RunState.QUEUED:
            self._queued.remove(run)
        self._finalize(
            run,
            RunState.TIMED_OUT,
            error=RunTimeoutError(f"run {run.run_id} timed out after {run.timeout}s"),
        )
        if run.task is not None:
            run.task.cancel()
