"""Whole-workflow time limits with cancellation-safe admission and cleanup.

Only the initial queue is excluded. All subsequent work, waits and automatic
continuations share the first claim deadline. An explicit retry starts a fresh attempt.
"""
import asyncio
from contextlib import asynccontextmanager
import logging
import time

from backend.config import settings
from backend.db.execution_admission import QUESTION_STEM_SAVE_OPERATION
from backend.domain.errors import DomainError, RecognitionError
from backend.services import submission_work_budget as clocks

logger = logging.getLogger(__name__)
TASK_CLEANUP_SECONDS = 30.0
_quarantined_tasks = set()


async def cancel_and_drain(task, *, deadline=None):
    """Bound cooperative shutdown; never abandon ownership of stuck children.

    Provider/process gates remain owned by the child until its cleanup finishes.
    Durable writes are independently lease fenced before another attempt runs.
    """
    if task is None:
        return True
    if task in _quarantined_tasks:
        return False
    if not task.done():
        task.cancel()
    loop = asyncio.get_running_loop()
    end = loop.time() + TASK_CLEANUP_SECONDS if deadline is None else deadline
    cancelled = False
    while not task.done() and loop.time() < end:
        try:
            await asyncio.wait({task}, timeout=max(0, end - loop.time()))
        except asyncio.CancelledError:
            # Repeated stop signals must not restart the cleanup allowance.
            cancelled = True
    if task.done():
        if not task.cancelled():
            task.exception()
        if cancelled:
            raise asyncio.CancelledError
        return True
    _quarantined_tasks.add(task)
    def finished(done):
        _quarantined_tasks.discard(done)
        if not done.cancelled():
            done.exception()
    task.add_done_callback(finished)
    logger.error("Execution cleanup exceeded its bound; child resources remain quarantined")
    if cancelled:
        raise asyncio.CancelledError
    return False

QUESTION_WALL_SECONDS = settings.question_preparation_timeout_minutes * 60
SUBMISSION_WALL_SECONDS = settings.submission_recognition_timeout_minutes * 60
GRADING_WALL_SECONDS = settings.grading_timeout_minutes * 60
KNOWLEDGE_WALL_SECONDS = settings.knowledge_ingestion_timeout_minutes * 60
QUESTION_TYPES = frozenset({"question_preparation", "problem_extraction", "material_import", "ai_completion",
                            QUESTION_STEM_SAVE_OPERATION})
BUDGET_TYPES = QUESTION_TYPES | {"submission_recognition"}
CHECKPOINT_KEY = "execution_deadline"
MAX_EXECUTION_ATTEMPTS = 4


def guard_publication(session, clock, kind):
    """Recheck after the flush so a late result cannot commit a successful phase."""
    if clock and "deadline_at" in clock:
        from backend.db.session import bound_database_wait
        deadline = clock["deadline_at"]
        prefix = policy(kind)[1]
        remaining = deadline - time.time()
        if remaining <= 0:
            code = f"{prefix}_wall_time_limit_reached"
            raise DomainError(code, code=code, status_code=504)
        session.info["workflow_publication_deadline"] = (deadline, prefix)
        bound_database_wait(session, remaining)

LIMIT_CODES = frozenset(f"{kind}_wall_time_limit_reached"
    for kind in ("question_preparation", "submission", "grading", "knowledge"))


def policy(kind):
    if kind in QUESTION_TYPES:
        return QUESTION_WALL_SECONDS, "question_preparation"
    if kind == "submission_recognition":
        return SUBMISSION_WALL_SECONDS, "submission"
    if kind == "grading":
        return GRADING_WALL_SECONDS, "grading"
    if kind == "knowledge_ingestion":
        return KNOWLEDGE_WALL_SECONDS, "knowledge"
    raise ValueError("Unsupported timed workflow")


def continuation_checkpoint(origin):
    """Seed a new automatic operation from its frozen parent's first-claim deadline."""
    clock = (origin.checkpoint or {}).get(CHECKPOINT_KEY)
    if not clock or clock.get("attempt") != origin.attempt:
        raise DomainError("Automatic recovery has no valid processing clock.", code="workflow_failed")
    return {CHECKPOINT_KEY: {**clock, "attempt": 1}}


@asynccontextmanager
async def execution_deadline(deadline_at, code, *, budget=None, limit_seconds=None, spent=0.0):
    remaining = deadline_at - time.time() if budget is None else limit_seconds - spent
    if remaining <= 0:
        raise DomainError(code, code=code, status_code=504)
    deadline = asyncio.timeout(remaining)
    try:
        async with deadline:
            if budget is not None:
                budget.start_clock(limit_seconds, spent)
            yield
            if budget is not None and budget.elapsed >= limit_seconds:
                budget.expire()
                raise DomainError(code, code=code, status_code=504)
    except (Exception, asyncio.CancelledError):
        if not deadline.expired():
            raise
        raise DomainError(code, code=code, status_code=504) from None
    finally:
        if budget is not None:
            budget.finish_clock()
            if deadline.expired():
                budget.expire()
    if deadline.expired():
        raise DomainError(code, code=code, status_code=504)


@asynccontextmanager
async def processing_budget(job_id, *, kind, started_at=None, deadline_at=None, raise_on_blocked=True, active_seconds=None):
    wall_seconds, prefix = policy(kind)
    budget = clocks.SubmissionWorkBudget(job_id, code=f"{prefix}_wall_time_limit_reached", operation_type=kind)
    token = clocks._current.set(budget)
    now = time.time()
    # Older in-flight attempts have only a start and deadline. Preserve the
    # previously charged interval until the first active-time sample is saved.
    started_at = now if started_at is None else started_at
    limit = wall_seconds if deadline_at is None else min(wall_seconds, deadline_at - started_at)
    spent = max(0.0, now - started_at, active_seconds or 0.0)
    completed = False
    try:
        async with execution_deadline(deadline_at, budget.code, budget=budget, limit_seconds=limit, spent=spent):
            yield budget
            if budget.blocked and raise_on_blocked:
                raise RecognitionError(budget.code)
            completed = True
    except DomainError as exc:
        if kind == "question_preparation" and exc.code == budget.code and budget.cancelled_with_pending_read:
            exc.details = {**(exc.details or {}), "pending_recognition_submit": True}
        raise
    finally:
        if not completed:
            budget.expire()  # Cancelled children cannot admit replacement work.
        clocks._current.reset(token)


@asynccontextmanager
async def operation_budget(ctx):
    if ctx.operation_type not in BUDGET_TYPES:
        yield
        return
    clock = ctx.checkpoint_data[CHECKPOINT_KEY]
    async with processing_budget(ctx.operation_id, kind=ctx.operation_type,
        started_at=clock["started_at"], deadline_at=clock["deadline_at"], active_seconds=clock.get("active_seconds")) as budget:
        if clock.get("execution_attempts", 1) > MAX_EXECUTION_ATTEMPTS:
            raise DomainError("Workflow attempts exhausted.", code="workflow_failed")
        ctx.work_clock = budget
        try:
            yield
        finally:
            ctx.work_clock = None


async def run_owned_work(awaitable):
    """Bound only coordinator shutdown, retaining ownership of undrained work."""
    child = clocks.create_work_task(awaitable)
    try:
        return await clocks.join_work(asyncio.shield(child))
    finally:
        budget = clocks.current_budget()
        if not child.done() and budget is not None:
            budget.expire()
            budget.cleanup_deadline = asyncio.get_running_loop().time() + TASK_CLEANUP_SECONDS
        await cancel_and_drain(child, deadline=getattr(budget, "cleanup_deadline", None))
