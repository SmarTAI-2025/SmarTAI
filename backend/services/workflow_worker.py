"""Durable workflow-operation worker core (DB-W2-2A).

The worker polls only operation types it has a registered handler for, claims
each listed row through the repository's conditional update (so another worker
winning the race between listing and claiming is tolerated), runs one async
handler per claim with an immutable, lease-fenced operation context, and
heartbeats the claim's lease while the handler runs. A handler whose lease is
lost (token rotated or lease expired) is fenced and cancelled so it can no
longer mutate the row. Shutdown stops claiming new work, cancels and awaits the
worker's own handler/heartbeat tasks, and never bulk-clears database leases.

No production operation type is registered here. Durable handlers arrive in
DB-W2-3/W2-4; until then the worker runs with whatever explicit mapping a later
FastAPI lifespan wrapper provides.
"""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import ExitStack
from types import MappingProxyType
from typing import Awaitable, Callable, Mapping

from starlette.concurrency import run_in_threadpool

from backend.config import settings
from backend.db import workflow_repository
from backend.db.execution_admission import QUESTION_STEM_SAVE_OPERATION
from backend.domain.errors import (
    DomainError,
    InvalidTransition,
    LeaseLost,
    NotFound,
    ValidationError,
    VersionConflict,
)
from backend.domain.source_storage import DELAYED_SOURCE_OPERATION_TYPES

logger = logging.getLogger(__name__)

_UNEXPECTED_HANDLER_ERROR_CODE = "workflow_failed"


def _stable_error_code(exc: BaseException) -> str:
    if isinstance(exc, DomainError) and exc.code != "domain_error":
        return exc.code
    return _UNEXPECTED_HANDLER_ERROR_CODE


class LeasedOperation:
    """Immutable, lease-fenced handle to one claimed workflow operation.

    The worker hands this to a registered handler. The handler sees a stable
    snapshot of the operation row and advances durable state only through the
    fenced methods below; every write carries the matching lease token, so a
    worker that has been fenced (token rotated or lease expired) is rejected by
    the repository instead of mutating another worker's claim.
    """

    __slots__ = (
        "_operation",
        "_worker_id",
        "_lease_seconds",
        "_on_lease_lost",
        "_lease_lost",
        "_lease_deadline",
        "work_clock",
        "zip_reservation",
    )

    def __init__(
        self,
        operation,
        *,
        worker_id: str,
        lease_seconds: int,
        on_lease_lost: Callable[[], None] | None = None,
    ) -> None:
        self._operation = operation
        self._worker_id = worker_id
        self._lease_seconds = lease_seconds
        self._on_lease_lost = on_lease_lost
        self._lease_lost = False
        self.work_clock = None
        self.zip_reservation = None
        self._lease_deadline = float(operation.lease_expires_at or 0)

    # ─── Read-only operation snapshot ────────────────────────────────────

    @property
    def operation_id(self) -> str:
        return self._operation.id

    @property
    def owner_id(self) -> str:
        return self._operation.owner_id

    @property
    def assignment_id(self) -> str:
        return self._operation.assignment_id

    @property
    def operation_type(self) -> str:
        return self._operation.operation_type

    @property
    def attempt(self) -> int:
        return self._operation.attempt

    @property
    def input_hash(self) -> str:
        return self._operation.input_hash

    @property
    def status(self) -> str:
        return self._operation.status

    @property
    def payload(self) -> dict:
        return self._operation.payload

    @property
    def progress(self) -> dict:
        return self._operation.progress

    @property
    def checkpoint_data(self) -> dict:
        return self._operation.checkpoint

    @property
    def checkpoint_revision(self) -> int:
        return self._operation.checkpoint_revision

    @property
    def checkpoint_stage(self) -> str | None:
        return self._operation.checkpoint_stage

    @property
    def artifact_refs(self) -> list[str]:
        return self._operation.artifact_refs

    @property
    def lease_token(self) -> str | None:
        return self._operation.lease_token

    @property
    def lease_expires_at(self) -> float | None:
        return self._operation.lease_expires_at

    @property
    def worker_id(self) -> str:
        return self._worker_id

    # ─── Lease fencing ───────────────────────────────────────────────────

    def _check_lease(self) -> None:
        if self._lease_lost:
            raise LeaseLost(
                "The workflow operation lease was lost.",
                code="lease_lost",
            )

    def lose_lease(self) -> None:
        """Fence the context and cancel the running handler.

        Called by the background heartbeat when the lease expires or the token
        rotates. Subsequent context writes fail fast with ``LeaseLost`` and the
        handler task is cancelled so it cannot keep mutating the row. Safe to
        call repeatedly.
        """
        self._lease_lost = True
        if self._on_lease_lost is not None:
            self._on_lease_lost()

    # ─── Fenced durable writes ───────────────────────────────────────────

    async def heartbeat(self) -> None:
        self._check_lease()
        try:
            await run_in_threadpool(workflow_repository.heartbeat_operation,
                self._operation.id,
                owner_id=self._operation.owner_id,
                worker_id=self._worker_id,
                lease_token=self._operation.lease_token,
                lease_seconds=self._lease_seconds,
                **({"active_seconds": self.work_clock.elapsed} if self.work_clock else {}),
            )
        except LeaseLost:
            self._lease_lost = True
            raise
        self._lease_deadline = time.time() + self._lease_seconds

    async def update_progress(self, progress: dict) -> None:
        self._check_lease()
        try:
            saved = workflow_repository.update_operation(
                self._operation.id,
                owner_id=self._operation.owner_id,
                expected_attempt=self._operation.attempt,
                expected_lease_token=self._operation.lease_token,
                progress=progress,
            )
        except LeaseLost:
            self._lease_lost = True
            raise
        self._operation = saved

    async def checkpoint(
        self,
        *,
        stage: str | None,
        checkpoint: dict,
        artifact_refs: list[str] | None = None,
    ) -> int:
        self._check_lease()
        try:
            saved = workflow_repository.save_operation_checkpoint(
                self._operation.id,
                owner_id=self._operation.owner_id,
                expected_attempt=self._operation.attempt,
                expected_checkpoint_revision=self._operation.checkpoint_revision,
                stage=stage,
                checkpoint=checkpoint,
                **({"active_seconds": self.work_clock.elapsed} if self.work_clock else {}),
                artifact_refs=artifact_refs,
                expected_lease_token=self._operation.lease_token,
            )
        except LeaseLost:
            self._lease_lost = True
            raise
        self._operation = saved
        return saved.checkpoint_revision

    async def complete(
        self,
        *,
        status: str,
        summary: dict,
        stage: str = "completed",
        checkpoint: dict | None = None,
        artifact_refs: list[str] | None = None,
    ) -> None:
        self._check_lease()
        try:
            saved = workflow_repository.save_operation_checkpoint(
                self._operation.id,
                owner_id=self._operation.owner_id,
                expected_attempt=self._operation.attempt,
                expected_checkpoint_revision=self._operation.checkpoint_revision,
                stage=stage,
                checkpoint=(
                    checkpoint if checkpoint is not None else self._operation.checkpoint
                ),
                artifact_refs=artifact_refs,
                terminal_summary=summary,
                terminal_status=status,
                expected_lease_token=self._operation.lease_token,
            )
        except LeaseLost:
            self._lease_lost = True
            raise
        self._operation = saved

    async def retry_later(
        self,
        *,
        retry_at: float,
        progress: dict,
        error_code: str,
    ) -> None:
        """Release this lease into a persisted, not-before automatic retry."""
        self._check_lease()
        try:
            saved = workflow_repository.reschedule_operation(
                self._operation.id,
                owner_id=self._operation.owner_id,
                worker_id=self._worker_id,
                lease_token=self._operation.lease_token,
                expected_attempt=self._operation.attempt,
                retry_at=retry_at,
                progress=progress,
                error_code=error_code,
            )
        except LeaseLost:
            self._lease_lost = True
            raise
        self._operation = saved


OperationHandler = Callable[[LeasedOperation], Awaitable[None]]


async def _recover_missing_responses(operation_types, limit):
    """Publish a new fenced attempt from the frozen input, also after restart."""
    pending = await run_in_threadpool(workflow_repository.pending_provider_recoveries, operation_types, limit)
    if not pending:
        return
    from backend.api import task_preparation, tasks
    from backend.llm.registry import get_scoped_expert_registry
    from backend.state import get_user_store

    for op in pending:
        if not await run_in_threadpool(workflow_repository.admit_provider_recovery, op.id, op.owner_id, op.attempt):
            continue
        try:
            user = get_user_store().get(op.owner_id)
            state = "source_unavailable"
            if user and user.is_active and not user.is_read_only:
                registry = get_scoped_expert_registry(user)
                values = dict(expected_workflow_revision=op.workflow_revision,
                              recognition_provider_id=(op.payload or {}).get("recognition_provider_id"))
                if op.operation_type == "question_preparation":
                    recover = task_preparation._retry_question_preparation
                    request = task_preparation.RetryQuestionPreparationRequest(**values)
                else:
                    recover = tasks._retry_submission_recognition
                    request = tasks.RetrySubmissionRecognitionRequest(**values)
                response = await recover(op.assignment_id, op.id, request, None, user, registry, automatic=True)
                state = "requeued" if isinstance(response, dict) and response.get("job_id") else "input_changed"
        except Exception as exc:
            logger.warning("Could not publish automatic recovery; operation=%s type=%s",
                           op.id, type(exc).__name__)
            continue
        await run_in_threadpool(workflow_repository.finish_provider_recovery, op.id, op.owner_id, op.attempt, state)


class WorkflowWorker:
    """Polls registered operation types and dispatches one handler per claim.

    One instance owns one process's claiming identity. The handler mapping is
    frozen at construction, so a registered type is either always handled or
    never claimed.
    """

    def __init__(
        self,
        *,
        handlers: Mapping[str, OperationHandler],
        worker_id: str | None = None,
        lease_seconds: int | None = None,
        heartbeat_seconds: float | None = None,
        poll_seconds: float | None = None,
        claim_batch_size: int | None = None,
        max_in_flight: int | None = None,
        shutdown_seconds: float | None = None,
    ) -> None:
        worker_id = worker_id if worker_id is not None else settings.workflow_worker_id
        if (
            not isinstance(worker_id, str)
            or not worker_id
            or len(worker_id) > workflow_repository.MAX_LEASE_OWNER_LENGTH
        ):
            raise ValueError(
                "worker_id must be a non-empty string of at most "
                f"{workflow_repository.MAX_LEASE_OWNER_LENGTH} characters."
            )
        self._worker_id = worker_id

        if not isinstance(handlers, Mapping):
            raise ValueError(
                "handlers must be a mapping of operation type to async handler."
            )
        frozen: dict[str, OperationHandler] = {}
        for operation_type, handler in handlers.items():
            if not isinstance(operation_type, str) or not operation_type:
                raise ValueError(
                    "handler operation types must be non-empty strings."
                )
            if not callable(handler):
                raise ValueError(
                    f"handler for {operation_type!r} must be callable."
                )
            frozen[operation_type] = handler
        self._handlers: Mapping[str, OperationHandler] = MappingProxyType(frozen)

        self._lease_seconds = (
            lease_seconds if lease_seconds is not None else settings.workflow_lease_seconds
        )
        self._heartbeat_seconds = (
            heartbeat_seconds
            if heartbeat_seconds is not None
            else settings.workflow_heartbeat_seconds
        )
        self._poll_seconds = (
            poll_seconds if poll_seconds is not None else settings.workflow_poll_seconds
        )
        self._claim_batch_size = (
            claim_batch_size
            if claim_batch_size is not None
            else settings.workflow_claim_batch_size
        )
        self._max_in_flight = (
            max_in_flight if max_in_flight is not None else settings.workload_max_in_flight
        )
        self._shutdown_seconds = (
            shutdown_seconds
            if shutdown_seconds is not None
            else settings.workflow_shutdown_seconds
        )
        for name, value in (
            ("lease_seconds", self._lease_seconds),
            ("heartbeat_seconds", self._heartbeat_seconds),
            ("poll_seconds", self._poll_seconds),
            ("claim_batch_size", self._claim_batch_size),
            ("max_in_flight", self._max_in_flight),
            ("shutdown_seconds", self._shutdown_seconds),
        ):
            if value <= 0:
                raise ValueError(f"{name} must be positive.")

        self._stopping = False
        self._wake_event = asyncio.Event()
        self._in_flight: dict[asyncio.Task, str] = {}
        self._heartbeats: set[asyncio.Task] = set()

    # ─── Read-only surface ───────────────────────────────────────────────

    @property
    def worker_id(self) -> str:
        return self._worker_id

    @property
    def handlers(self) -> Mapping[str, OperationHandler]:
        return self._handlers

    @property
    def in_flight_count(self) -> int:
        return len(self._in_flight)

    @property
    def is_stopping(self) -> bool:
        return self._stopping

    # ─── Poll / run / shutdown ───────────────────────────────────────────

    def stop(self) -> None:
        """Request a graceful stop: no new claims after the current tick."""
        self._stopping = True
        self.wake()

    def wake(self) -> None:
        self._wake_event.set()

    async def poll_once(self) -> int:
        """Claim and dispatch one bounded batch; returns rows dispatched.

        Lists only registered operation types, then claims each listed row with
        the worker identity. A row claimed by another worker between listing and
        claiming raises ``LeaseLost`` inside the conditional update and is
        skipped, so a race is tolerated rather than fatal.
        """
        if self._stopping:
            return 0
        await run_in_threadpool(workflow_repository.expire_overdue_operations, self._handlers)
        # A teacher edit can enqueue its model work even when all batch workers
        # are occupied. It still uses the usual model/host admission permits.
        dispatched = 0
        if QUESTION_STEM_SAVE_OPERATION in self._handlers:
            dispatched = await self._dispatch_claimable((QUESTION_STEM_SAVE_OPERATION,), self._claim_batch_size)
        regular_types = self._handlers.keys() - {QUESTION_STEM_SAVE_OPERATION}
        regular_active = sum(kind != QUESTION_STEM_SAVE_OPERATION for kind in self._in_flight.values())
        capacity = self._max_in_flight - regular_active
        if capacity <= 0 or not regular_types:
            return dispatched
        limit = min(self._claim_batch_size, capacity)
        recoverable = self._handlers.keys() & {"question_preparation", "submission_recognition"}
        if recoverable:
            try:
                await _recover_missing_responses(recoverable, limit)
            except Exception:
                logger.exception("Could not reconcile unfinished provider requests")
        return dispatched + await self._dispatch_claimable(tuple(regular_types), limit)

    async def _dispatch_claimable(self, types, limit) -> int:
        limit = min(limit, workflow_repository.MAX_OPERATION_CLAIM_BATCH)
        rows = await run_in_threadpool(workflow_repository.list_claimable_operations, types, limit=limit)
        # Do not start the first-claim clock or occupy a worker while waiting
        # for the shared ZIP slot. Filter before LIMIT so ordinary work can pass.
        def needs_slot(row):
            return row.operation_type == "submission_recognition" and (row.payload or {}).get("large_class_zip")

        large = next(filter(needs_slot, rows), None)
        if large is None:
            return await self._dispatch_rows(rows)
        from backend.services.class_zip_capacity import try_zip_permit
        try:
            permit = try_zip_permit()
        except DomainError:
            # Let the handler publish the normal resource error under its lease.
            return await self._dispatch_rows(rows)
        if permit is None:
            rows = await run_in_threadpool(workflow_repository.list_claimable_operations,
                                           types, limit=limit, exclude_large_class_zip=True)
            return await self._dispatch_rows(rows)
        with ExitStack() as reservation:
            reservation.enter_context(permit)
            rows = [row for row in rows if row is large or not needs_slot(row)]
            return await self._dispatch_rows(rows, large, reservation)

    async def _dispatch_rows(self, rows, large=None, reservation=None) -> int:
        dispatched = 0
        for row in rows:
            if self._stopping:
                break
            try:
                claimed = await run_in_threadpool(workflow_repository.claim_operation,
                    row.id,
                    owner_id=row.owner_id,
                    worker_id=self._worker_id,
                    lease_seconds=self._lease_seconds,
                )
            except (LeaseLost, NotFound):
                # Another worker won the row, or it was removed, since listing.
                continue
            if self._stopping:
                break  # Shutdown leaves an acquired lease to expire, as on cancellation.
            held = reservation.pop_all() if row is large else None
            task = asyncio.create_task(self._run_claim(claimed, held))
            if held is not None:
                # Includes cancellation before the coroutine starts. The handler
                # takes ownership once it begins reading the original.
                task.add_done_callback(lambda _, slot=held: slot.close())
            self._in_flight[task] = claimed.operation_type
            task.add_done_callback(self._claim_finished)
            dispatched += 1
        return dispatched

    def _claim_finished(self, task):
        if self._in_flight.pop(task) == QUESTION_STEM_SAVE_OPERATION:
            self.wake()  # The next edit of this assignment may now be eligible.

    async def run_forever(self) -> None:
        """Poll until :meth:`stop` or cancellation. One loop per process."""
        while not self._stopping:
            self._wake_event.clear()
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("workflow worker tick failed")
            try:
                await asyncio.wait_for(
                    self._wake_event.wait(), timeout=self._poll_seconds
                )
            except asyncio.TimeoutError:
                pass

    async def shutdown(self) -> None:
        """Stop claiming, then cancel and await every worker-owned task.

        Leases are never bulk-cleared: a cancelled handler's lease is left to
        expire so another worker reclaims the row after ``lease_seconds``.
        """
        self.stop()
        tasks = set(self._in_flight) | set(self._heartbeats)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=self._shutdown_seconds)

    # ─── Per-claim lifecycle ─────────────────────────────────────────────

    async def _run_claim(self, operation, zip_reservation=None) -> None:
        from backend.services.demo_logging import demo_log_context
        with demo_log_context(operation.owner_id):
            await self._run_claim_with_logging(operation, zip_reservation)

    async def _run_claim_with_logging(self, operation, zip_reservation=None) -> None:
        """Run one handler for a claimed row under a heartbeat lifecycle."""
        ctx = LeasedOperation(
            operation,
            worker_id=self._worker_id,
            lease_seconds=self._lease_seconds,
            on_lease_lost=asyncio.current_task().cancel,
        )
        ctx.zip_reservation = zip_reservation
        heartbeat_task = asyncio.create_task(self._heartbeat(ctx))
        self._heartbeats.add(heartbeat_task)
        heartbeat_task.add_done_callback(self._heartbeats.discard)
        try:
            try:
                from backend.services.execution_control import run_controlled

                def is_cancelled():
                    try:
                        row = workflow_repository.get_operation(operation.id, owner_id=operation.owner_id)
                    except NotFound:
                        return True
                    # Reclaiming an expired lease does not change the attempt.
                    # Reuse the existing cancellation read before model admission.
                    return (
                        row.error_code in {"operation_cancelled", "superseded"}
                        or row.attempt != operation.attempt
                        or row.status != "running"
                        or row.lease_token != operation.lease_token
                        or (row.lease_expires_at or 0) <= time.time()
                    )

                from backend.progress.recognition_activity import observe_recognition
                from backend.services.workflow_deadlines import BUDGET_TYPES, operation_budget, run_owned_work
                async with operation_budget(ctx), observe_recognition(ctx):
                    work = run_controlled(operation.id, is_cancelled, self._handlers[operation.operation_type](ctx),
                                          lease_id=operation.lease_token,
                                          persist_progress=ctx.update_progress, operation_type=operation.operation_type)
                    if operation.operation_type in BUDGET_TYPES:
                        await run_owned_work(work)
                    else:
                        await work
            except asyncio.CancelledError:
                raise
            except LeaseLost:
                pass  # fenced; the context blocks further mutation
            except Exception as exc:
                await self._record_failure(ctx, exc)
        finally:
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except (asyncio.CancelledError, Exception):
                pass

    async def _heartbeat(self, ctx: LeasedOperation) -> None:
        while True:
            await asyncio.sleep(self._heartbeat_seconds)
            try:
                await ctx.heartbeat()
            except asyncio.CancelledError:
                raise
            except LeaseLost:
                ctx.lose_lease()
                return
            except Exception:
                logger.warning(
                    "workflow worker heartbeat failed for operation %s",
                    ctx.operation_id,
                    exc_info=True,
                )
                if time.time() >= ctx._lease_deadline:
                    ctx.lose_lease()
                    return

    async def _record_failure(
        self, ctx: LeasedOperation, exc: BaseException
    ) -> None:
        code = _stable_error_code(exc)
        # Only the operation id and the stable code are logged; the exception
        # and any payload the handler carried are never written to logs.
        logger.warning(
            "workflow operation %s failed (%s)", ctx.operation_id, code
        )
        from backend.services.workflow_deadlines import BUDGET_TYPES
        if ctx.operation_type in BUDGET_TYPES:
            try:
                await run_in_threadpool(workflow_repository.fail_timed_out_operation, ctx.operation_id, owner_id=ctx.owner_id,
                    expected_attempt=ctx.attempt, expected_lease_token=ctx.lease_token, code=code,
                    pending_recognition_submit=(getattr(exc, "details", None) or {}).get("pending_recognition_submit") is True)
            except (LeaseLost, VersionConflict, InvalidTransition, NotFound):
                pass
            return
        if (
            ctx.operation_type in DELAYED_SOURCE_OPERATION_TYPES
            and not isinstance(exc, ValidationError)
        ):
            retry_count = int(ctx.progress.get("retry_count") or 0) + 1
            base = max(1, int(settings.source_cleanup_retry_base_seconds))
            maximum = max(base, int(settings.source_cleanup_retry_max_seconds))
            retry_at = time.time() + min(
                maximum, base * (2 ** min(retry_count, 16))
            )
            try:
                await ctx.retry_later(
                    retry_at=retry_at,
                    error_code=code,
                    progress={
                        **ctx.progress,
                        "state": "retrying",
                        "retry_count": retry_count,
                        "retry_at": retry_at,
                    },
                )
            except (LeaseLost, VersionConflict, InvalidTransition, NotFound):
                pass
            return
        try:
            workflow_repository.update_operation(
                ctx.operation_id,
                owner_id=ctx.owner_id,
                expected_attempt=ctx.attempt,
                expected_lease_token=ctx.lease_token,
                status="error",
                error_code=code,
                completed_at=time.time(),
            )
        except (LeaseLost, VersionConflict, InvalidTransition, NotFound):
            # Fenced or superseded: a newer attempt, a terminal write, or
            # another worker already owns the durable state.
            pass
