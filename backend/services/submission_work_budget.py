"""Account for overlapping work once; suspend only while all units queue locally."""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager, nullcontext
import inspect
from functools import wraps

from backend.domain.errors import RecognitionError

CODE = "submission_wall_time_limit_reached"
_current = ContextVar("submission_work_budget", default=None)


class SubmissionWorkBudget:
    def __init__(self, job_id, *, code=CODE, operation_type=None):
        self.job_id = job_id
        self.operation_type = operation_type
        self.code = code
        self.active = 0
        self.waiters = set()
        self.blocked = False
        self.cancelled_with_pending_read = False
        self.exhausted = asyncio.Event()
        self._working = {}
        self._spent = 0.0
        self._since = None
        self._timer = None
        self.limit = None

    def attach_timer(self, timer, limit, spent):
        self._timer, self.limit, self._spent = timer, limit, spent

    def detach_timer(self):
        self._spent = self.elapsed
        self._since = None
        self._timer = None
        self._working.clear()
        self.finished_at = asyncio.get_running_loop().time()

    @property
    def elapsed(self):
        if self._since is None:
            return self._spent
        return self._spent + asyncio.get_running_loop().time() - self._since

    def _set_depth(self, task, depth):
        if self._timer is None:
            return
        loop = asyncio.get_running_loop()
        if depth:
            first = not self._working
            self._working[task] = depth
            if first and not self._timer.expired():
                self._since = loop.time()
                self._timer.reschedule(self._since + max(0, self.limit - self._spent))
        elif self._working.pop(task, None) is not None and not self._working:
            self._spent = self.elapsed
            self._since = None
            if not self._timer.expired():
                self._timer.reschedule(None)

    @contextmanager
    def unit(self):
        # Nested work in one task and simultaneous units charge the same
        # elapsed interval only once. A coordinator yields its place at joins.
        task = asyncio.current_task()
        previous = self._working.get(task, 0)
        self._set_depth(task, previous + 1)
        try:
            yield
        finally:
            self._set_depth(task, previous)

    def check(self):
        if self.exhausted.is_set() or (self.limit is not None and self.elapsed >= self.limit):
            self.blocked = True
            raise RecognitionError(self.code)

    def start(self):
        self.check()
        self.active += 1
        task = asyncio.current_task()
        self._set_depth(task, self._working.get(task, 0) + 1)

    def finish(self):
        self.active -= 1
        task = asyncio.current_task()
        self._set_depth(task, max(0, self._working.get(task, 0) - 1))

    def expire(self):
        if self.exhausted.is_set():
            return
        self.exhausted.set()
        if self.waiters:
            now = asyncio.get_running_loop().time()
            for deadline in self.waiters:
                deadline.reschedule(now)

    @contextmanager
    def parked(self):
        task = asyncio.current_task()
        depth = self._working.get(task, 0)
        self._set_depth(task, 0)
        try:
            yield
        finally:
            self._set_depth(task, depth)

    async def wait(self, awaitable, *, queued=True):
        """Interrupt pre-dispatch work when the job closes admission."""
        deadline = asyncio.timeout(None)
        try:
            with self.parked() if queued else nullcontext():
                async with deadline:
                    self.waiters.add(deadline)
                    if self.exhausted.is_set():
                        deadline.reschedule(asyncio.get_running_loop().time())
                    return await awaitable
        except TimeoutError:
            if not deadline.expired():
                raise
            self.blocked = True
            raise RecognitionError(self.code)
        finally:
            self.waiters.discard(deadline)


def current_budget():
    return _current.get()


async def wait_for_admission(awaitable, *, queued=True):
    budget = current_budget()
    return await budget.wait(awaitable, queued=queued) if budget is not None else await awaitable


async def join_work(awaitable):
    # The children own their clocks. Closing admission must still let an
    # already-sent child finish and persist its response.
    budget = current_budget()
    with budget.parked() if budget is not None else nullcontext():
        return await awaitable


async def run_work_unit(awaitable):
    budget = current_budget()
    if budget is None:
        return await awaitable
    with budget.unit():
        return await awaitable


def create_work_task(awaitable):
    if current_budget() is None:
        return asyncio.create_task(awaitable)
    # Schedule the unit itself so cancelling before its first step does not
    # leave an unawaited nested coroutine.
    task = asyncio.create_task(run_work_unit(awaitable))
    if inspect.iscoroutine(awaitable):
        def close_unstarted(done):
            if done.cancelled() and inspect.getcoroutinestate(awaitable) == inspect.CORO_CREATED:
                awaitable.close()
        task.add_done_callback(close_unstarted)
    return task


async def gather_work(*awaitables, return_exceptions=False):
    if current_budget() is None:
        return await asyncio.gather(*awaitables, return_exceptions=return_exceptions)
    tasks = [create_work_task(item) if inspect.iscoroutine(item) else item for item in awaitables]
    return await join_work(asyncio.gather(*tasks, return_exceptions=return_exceptions))


@asynccontextmanager
async def local_slot(manager):
    async with AsyncExitStack() as stack:
        result = await wait_for_admission(stack.enter_async_context(manager))
        yield result


@asynccontextmanager
async def active_work():
    """Refuse new computation after the workflow stops, retaining ownership."""
    budget = current_budget()
    if budget is not None:
        budget.start()
    try:
        yield
    finally:
        if budget is not None:
            budget.finish()


def submission_work_budget(function):
    @wraps(function)
    async def run(*args, **kwargs):
        if current_budget() is not None:
            return await function(*args, **kwargs)
        operation = kwargs.get("leased_operation")
        from backend.services.workflow_deadlines import processing_budget, CHECKPOINT_KEY as WALL_KEY
        checkpoint = operation.checkpoint_data if operation is not None else {}
        async with processing_budget(kwargs["job_id"], kind="submission_recognition",
            started_at=(checkpoint.get(WALL_KEY) or {}).get("started_at"),
            deadline_at=(checkpoint.get(WALL_KEY) or {}).get("deadline_at"),
            active_seconds=(checkpoint.get(WALL_KEY) or {}).get("active_seconds"), raise_on_blocked=False):
            return await function(*args, **kwargs)
    return run
