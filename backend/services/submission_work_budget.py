"""Track one continuous first-claim deadline and close child admission on expiry."""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
from contextlib import AsyncExitStack, asynccontextmanager
from functools import wraps

from backend.domain.errors import RecognitionError

CODE = "submission_wall_time_limit_reached"
_current = ContextVar("submission_work_budget", default=None)


class SubmissionWorkBudget:
    def __init__(self, job_id, *, code=CODE, operation_type=None):
        self.job_id = job_id
        self.operation_type = operation_type
        self.page_window = None
        self.code = code
        self.active = 0
        self.waiters = set()
        self.blocked = False
        self.cancelled_with_pending_read = False
        self.exhausted = asyncio.Event()
        self._spent = 0.0
        self._since = None
        self.limit = None

    def start_clock(self, limit, spent):
        self.limit, self._spent = limit, spent
        self._loop = asyncio.get_running_loop()
        self._since = self._loop.time()

    def finish_clock(self):
        self._spent = self.elapsed
        self._since = None
        self.finished_at = asyncio.get_running_loop().time()

    @property
    def elapsed(self):
        if self._since is None:
            return self._spent
        return self._spent + self._loop.time() - self._since

    def check(self):
        if self.exhausted.is_set() or (self.limit is not None and self.elapsed >= self.limit):
            self.blocked = True
            raise RecognitionError(self.code)

    def start(self):
        self.check()
        self.active += 1

    def finish(self):
        self.active -= 1

    def expire(self):
        if self.exhausted.is_set():
            return
        self.exhausted.set()
        if self.waiters:
            now = asyncio.get_running_loop().time()
            for deadline in self.waiters:
                deadline.reschedule(now)

    async def wait(self, awaitable, *, queued=True):
        """Interrupt pre-dispatch work when the job closes admission."""
        deadline = asyncio.timeout(None)
        try:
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


# Existing callers own and drain their children; local joins share the parent deadline.
async def join_work(awaitable):
    return await awaitable


create_work_task = asyncio.create_task
gather_work = asyncio.gather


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
            work = function(*args, **kwargs)
            del args, kwargs
            return await work
        operation = kwargs.get("leased_operation")
        from backend.services.workflow_deadlines import processing_budget, CHECKPOINT_KEY as WALL_KEY
        checkpoint = operation.checkpoint_data if operation is not None else {}
        async with processing_budget(kwargs["job_id"], kind="submission_recognition",
            started_at=(checkpoint.get(WALL_KEY) or {}).get("started_at"),
            deadline_at=(checkpoint.get(WALL_KEY) or {}).get("deadline_at"),
            active_seconds=(checkpoint.get(WALL_KEY) or {}).get("active_seconds"), raise_on_blocked=False):
            work = function(*args, **kwargs)
            # A decorator's kwargs otherwise pin the entire original archive
            # past unpacking, including all model waits and result writes.
            del args, kwargs
            return await work
    return run
