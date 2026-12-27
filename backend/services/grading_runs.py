"""Grading-run lifecycle: creation, lease/heartbeat, result persistence,
teacher review, release, and recovery.

This service orchestrates ``grading_repository`` and ``grading_adapter``. The
adapter runs the unchanged LLM algorithm; this service owns the run state
machine and the durable lease. A worker claims a queued run, heartbeats its
lease while grading, and writes terminal state only while it still owns the
lease. Expired leases can be reclaimed; a late worker whose lease lapsed is
rejected by predicate.

AI-original result columns are immutable once written; teacher review is a
separate row. Hard failures block release; scored soft-review rows remain
publishable while retaining their review signal.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Optional

from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from backend.config import settings
from backend.db import (
    assignment_repository,
    grading_repository,
    submission_repository,
)
from backend.db.models import AssignmentRecord, GradingRunRecord, UserRecord
from backend.db.session import session_scope
from backend.domain import education
from backend.domain.errors import (
    DomainError,
    LeaseLost,
    NotFound,
    ValidationError,
    VersionConflict,
)
from backend.llm.registry import _build_scoped_registry
from backend.models import TaskGradingSetup, User
from backend.progress.tracker import get_or_create_reporter, remove_reporter
from backend.services import grading_adapter
from backend.services.background_errors import classify_background_error
from backend.services.stage_provider_routing import assert_grading_routes_supported

logger = logging.getLogger(__name__)


def _questions_for_run(
    *, assignment_id: str, frozen_setup,
) -> list[education.QuestionDTO]:
    """Return immutable question inputs for a façade grading run.

    New runs persist full QuestionDTO payloads in ``input_manifest``.  Older
    manifests containing only ids/versions remain readable only while the
    current rows still match those versions; a later edit fails closed instead
    of grading silently changed questions.
    """
    current = assignment_repository.get_questions_by_assignment(
        assignment_id=assignment_id
    )
    if frozen_setup is None:
        return current
    items = list((frozen_setup.input_manifest or {}).get("questions", []))
    if not items:
        raise ValidationError(
            "grading_question_snapshot_missing",
            code="grading_question_snapshot_missing",
        )
    if all(
        isinstance(item, dict)
        and {
            "id", "assignment_id", "q_id", "order_index", "type",
            "created_at", "updated_at", "version",
        }.issubset(item)
        for item in items
    ):
        try:
            frozen = [education.QuestionDTO.model_validate(item) for item in items]
        except Exception as exc:
            raise ValidationError(
                "grading_question_snapshot_invalid",
                code="grading_question_snapshot_invalid",
            ) from exc
        if any(question.assignment_id != assignment_id for question in frozen):
            raise ValidationError(
                "grading_question_snapshot_invalid",
                code="grading_question_snapshot_invalid",
            )
        return frozen

    expected = [
        (str(item.get("id")), int(item.get("version", -1)))
        for item in items
        if isinstance(item, dict)
    ]
    actual = [(question.id, question.version) for question in current]
    if expected != actual:
        raise VersionConflict("grading_inputs_changed", code="grading_inputs_changed")
    return current


def _registry_for(teacher_id: str):
    """Build the run owner's BYOK/shared-pool registry.

    Never fall back to another process-global registry: doing so can reuse the
    first teacher's decrypted credentials for a later teacher.
    """
    with session_scope() as session:
        record = session.get(UserRecord, teacher_id)
        if record is None or not record.is_active or record.role != "teacher":
            raise NotFound("grading_run_teacher")
        user = User(id=record.id, username=record.username, email=record.email or "",
                    role=record.role, password_hash=record.password_hash,
                    created_at=record.created_at, is_active=record.is_active)
    return _build_scoped_registry(user)


def poll_queued_runs() -> list[str]:
    """Return queued runs and running runs whose lease expired.

    Including expired running rows is what lets another worker reclaim a run
    after a process crash; the claim predicate remains the concurrency gate.
    """
    with session_scope() as session:
        from backend.db.execution_admission import grading_past_deadline, owner_running_predicate
        now = time.time()
        rows = session.scalars(
            select(GradingRunRecord.id)
            .join(
                AssignmentRecord,
                (AssignmentRecord.id == GradingRunRecord.assignment_id)
                & (AssignmentRecord.teacher_id == GradingRunRecord.teacher_id),
            )
            .where(
                AssignmentRecord.deletion_requested_at.is_(None),
                ~owner_running_predicate(GradingRunRecord.teacher_id),
                (GradingRunRecord.status == education.GradingRunStatus.QUEUED.value)
                | (
                    (GradingRunRecord.status == education.GradingRunStatus.RUNNING.value)
                    & (GradingRunRecord.lease_expiry < now)
                    & grading_past_deadline(GradingRunRecord, now).is_not(True)
                )
            )
            .order_by(GradingRunRecord.created_at)
        ).all()
        return list(rows)


async def worker_loop(*, worker_id: str, poll_seconds: int | None = None,
                      registry=None) -> None:
    """Claim and grade queued runs until cancelled. One loop per process; DB
    lease predicates keep multiple processes safe. Shutdown cancels the loop,
    which stops claiming new work and releases no unexpired lease."""
    interval = poll_seconds if poll_seconds is not None else settings.grading_poll_seconds
    running: dict[str, asyncio.Task] = {}
    limit = settings.workload_max_in_flight

    async def dispatch(run_id):
        from backend.services.demo_logging import demo_log_context
        try:
            with session_scope() as session:
                owner_id = session.scalar(select(GradingRunRecord.teacher_id).where(GradingRunRecord.id == run_id))
            with demo_log_context(owner_id or ""):
                # A restart may reuse a PID or configured worker name. Each
                # claim must still fence late heartbeats and result writes.
                claim_id = f"{worker_id[:95]}-{uuid.uuid4().hex}"
                await process_run(run_id=run_id, worker_id=claim_id, registry=registry)
        except LeaseLost:
            pass  # Another worker, a busy owner, or server capacity won admission.
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("grading run failed; run_id=%s", run_id)
        finally:
            from backend.llm.concurrency import workload_finished
            workload_finished()

    try:
        while True:
            running = {key: task for key, task in running.items() if not task.done()}
            try:
                await run_in_threadpool(grading_repository.expire_overdue_runs)
                for run_id in await run_in_threadpool(poll_queued_runs):
                    if len(running) >= limit:
                        break
                    if run_id not in running:
                        running[run_id] = asyncio.create_task(dispatch(run_id))
            except Exception:
                logger.exception("grading worker tick failed")
            await asyncio.sleep(interval)
    finally:
        for task in running.values():
            task.cancel()
        await asyncio.gather(*running.values(), return_exceptions=True)


def start_run(
    *,
    assignment_id: str,
    teacher_id: str,
    grading_setup: dict | None = None,
    setup_fingerprint: str | None = None,
    input_manifest: dict | None = None,
    workflow_expected_revision: int | None = None,
) -> education.GradingRunDTO:
    """Create a run and freeze the current revisions to grade.

    Freezing at creation means a regrade of a later revision cannot retroactively
    change what a prior run graded. One active run per assignment is enforced by
    the partial unique index; a second start raises DuplicateActiveRun.
    """
    assignment = assignment_repository.get_assignment(
        assignment_id=assignment_id, actor_id=teacher_id
    )
    if assignment.status not in (education.AssignmentStatus.PUBLISHED.value,
                                 education.AssignmentStatus.CLOSED.value):
        from backend.domain.errors import InvalidTransition
        raise InvalidTransition("assignment_not_gradable")
    questions = assignment_repository.get_questions_by_assignment(assignment_id=assignment_id)
    if not questions:
        from backend.domain.errors import ValidationError
        raise ValidationError("Assignment has no questions")
    # Collect each enrolled student's current revision to freeze.
    submissions = submission_repository.list_submissions(
        assignment_id=assignment_id, actor_id=teacher_id
    )
    frozen_revision_ids: list[str] = []
    for sub in submissions:
        if sub.current_revision_id is None:
            continue
        frozen_revision_ids.append(sub.current_revision_id)
    if input_manifest is not None:
        expected_question_ids = [str(item.get("id")) for item in input_manifest.get("questions", [])]
        if expected_question_ids != [question.id for question in questions]:
            raise VersionConflict("grading_inputs_changed", code="grading_inputs_changed")
        expected_question_versions = [
            int(item.get("version", -1))
            for item in input_manifest.get("questions", [])
        ]
        if expected_question_versions != [question.version for question in questions]:
            raise VersionConflict("grading_inputs_changed", code="grading_inputs_changed")
        expected_revisions = list(input_manifest.get("submission_revision_ids", []))
        if any(revision_id not in frozen_revision_ids for revision_id in expected_revisions):
            raise VersionConflict("grading_inputs_changed", code="grading_inputs_changed")
        frozen_revision_ids = expected_revisions
    # Recognition review is advisory. Freeze the current revision unchanged;
    # starting grading must not confirm or clear its review flags.
    run = grading_repository.create_run_bundle(
        assignment_id=assignment_id,
        teacher_id=teacher_id,
        revision_ids=frozen_revision_ids,
        setup=grading_setup,
        setup_fingerprint=setup_fingerprint,
        input_manifest=input_manifest,
        workflow_expected_revision=workflow_expected_revision,
    )
    return run


def get_run(*, run_id: str, actor_id: str, role: str) -> dict:
    run = grading_repository.get_run(run_id=run_id) if role == "admin" else grading_repository.get_run(run_id=run_id, actor_id=actor_id)
    events = grading_repository.list_events(run_id=run_id, actor_id=None if role == "admin" else actor_id)
    return {"run": _serialize_run(run), "events": events}


def list_runs(*, assignment_id: str, actor_id: str, role: str) -> list[dict]:
    runs = grading_repository.list_runs_for_assignment(assignment_id=assignment_id, actor_id=actor_id)
    return [_serialize_run(r) for r in runs]


async def process_run(*, run_id: str, worker_id: str, registry=None, language: str = "en") -> None:
    """Claim and grade one queued run. Idempotent: if the lease cannot be claimed
    (already taken by another worker, or terminal), this is a no-op.

    Raises on a batch-level failure so the caller can mark the run failed; per-
    question failures land as explicit ``failed`` results via the adapter.
    """
    from backend.db.workflow_repository import get_run_setup
    from backend.services.execution_control import cancel_replaced_local, local_claim_id

    frozen_setup = get_run_setup(run_id)
    manual_recovery = bool(
        frozen_setup and (frozen_setup.input_manifest or {}).get(
            "grading_recovery_policy", "manual_retry"
        ) == "manual_retry"
    )
    previous = local_claim_id(run_id)
    try:
        await run_in_threadpool(grading_repository.claim_lease,
            run_id=run_id, worker_id=worker_id, lease_seconds=settings.grading_lease_seconds,
            allow_owned=False, queued_only=manual_recovery,
        )
    except DomainError:
        # A failed duplicate claim does not own the existing live reporter.
        if manual_recovery:
            try:
                # This second claim can only reclaim expired work. It never
                # calls a provider: an interrupted paid call is not reversible.
                reclaimed = await run_in_threadpool(grading_repository.claim_lease,
                    run_id=run_id, worker_id=worker_id,
                    lease_seconds=settings.grading_lease_seconds, allow_owned=False,
                )
                cancel_replaced_local(run_id, previous)
                from backend.services.workflow_deadlines import policy
                reason = grading_repository.GRADING_INTERRUPTED
                if reclaimed.started_at is not None and time.time() >= reclaimed.started_at + policy("grading")[0]:
                    reason = "grading_wall_time_limit_reached"
                await run_in_threadpool(grading_repository.mark_failed, run_id=run_id, worker_id=worker_id, error_message=reason)
                await run_in_threadpool(grading_repository.record_event,
                    run_id=run_id, level="error", message="run_interrupted",
                    payload={"code": reason},
                )
            except DomainError:
                pass
        return
    cancel_replaced_local(run_id, previous)
    run = grading_repository.get_run(run_id=run_id)
    heartbeat_task: Optional[asyncio.Task] = None
    reporter = None
    grading_task: Optional[asyncio.Task] = None

    budget = None

    async def _heartbeat():
        while True:
            await asyncio.sleep(settings.grading_heartbeat_seconds)
            await run_in_threadpool(grading_repository.heartbeat,
                run_id=run_id, worker_id=worker_id,
                lease_seconds=settings.grading_lease_seconds,
                **({"active_seconds": budget.elapsed} if budget else {}),
            )

    try:
        from backend.services.workflow_deadlines import MAX_EXECUTION_ATTEMPTS, policy
        if run.started_at is not None and time.time() >= run.started_at + policy("grading")[0]:
            raise DomainError("grading_wall_time_limit_reached", code="grading_wall_time_limit_reached")
        if run.execution_attempts > MAX_EXECUTION_ATTEMPTS:
            raise DomainError(grading_repository.GRADING_INTERRUPTED, code=grading_repository.GRADING_INTERRUPTED)
        heartbeat_task = asyncio.create_task(_heartbeat())
        manifest = (frozen_setup.input_manifest or {}) if frozen_setup else {}
        model_owner = manifest.get("model_owner", run.teacher_id)
        if model_owner != run.teacher_id:
            from backend.services.task_facade import _registry_for_owner
            with session_scope() as session:
                user = session.get(UserRecord, model_owner)
                if not user or not user.is_active or user.role != "student" or model_owner != manifest.get("collection_student"):
                    raise NotFound("student")
            run_registry = _registry_for_owner(model_owner)
        else:
            run_registry = registry or _registry_for(run.teacher_id)
        grading_setup = None

        # A normalized caller that does not use the Figma façade has no setup
        # row and retains the main default behavior. Database/read failures are
        # deliberately not swallowed: silently widening the provider selection
        # would violate the teacher-approved cost and privacy boundary.
        if frozen_setup is not None:
            try:
                grading_setup = TaskGradingSetup.model_validate(frozen_setup.setup)
            except PydanticValidationError as exc:
                raise ValidationError(
                    "grading_setup_invalid", code="grading_setup_invalid"
                ) from exc
            assert_grading_routes_supported(grading_setup)
            from backend.services.grading_input_security import (
                provider_configuration_fingerprint,
            )
            frozen_provider_fingerprint = (
                frozen_setup.input_manifest or {}
            ).get("provider_configuration_fingerprint")
            if not frozen_provider_fingerprint or (
                provider_configuration_fingerprint(
                    owner_id=model_owner,
                    selected_provider_ids=grading_setup.selected_provider_ids,
                )
                != frozen_provider_fingerprint
            ):
                raise ValidationError(
                    "Provider configuration changed after run confirmation.",
                    code="grading_provider_configuration_changed",
                )
            try:
                run_registry = run_registry.select(
                    grading_setup.selected_provider_ids,
                    primary_provider_id=grading_setup.primary_provider_id,
                )
            except ValueError as exc:
                raise ValidationError(
                    "grading_provider_selection_invalid",
                    code="grading_provider_selection_invalid",
                ) from exc
            language = grading_setup.feedback_language
        # The explicitly enabled E2E provider is injected inside the adapter,
        # so it does not appear in a teacher-scoped production registry.
        if run_registry.count() == 0 and not settings.e2e_fake_provider:
            raise ValidationError(
                "no_provider_configured", code="no_provider_configured"
            )
        questions = _questions_for_run(
            assignment_id=run.assignment_id, frozen_setup=frozen_setup,
        )
        from backend.services.math_grading_context import ensure_run_math_version
        ensure_run_math_version(
            run_id=run_id, worker_id=worker_id, questions=questions, frozen_setup=frozen_setup,
        )
        frozen_rows = grading_repository.list_frozen_submissions(run_id=run_id)
        frozen_revisions: list[tuple[education.SubmissionRevisionDTO, str]] = []
        for fr in frozen_rows:
            revision = submission_repository.get_revision(revision_id=fr.id, actor_id=run.teacher_id)
            if revision is not None:
                frozen_revisions.append((revision, fr.student_id))
        await run_in_threadpool(grading_repository.record_event,
            run_id=run_id, worker_id=worker_id, level="info", message="grading_started",
            payload={"students": len(frozen_revisions), "questions": len(questions)},
        )
        # A reclaimed/re-run pass must start from a clean counter. The reporter
        # is a process-local singleton keyed by run_id; without this reset a
        # second pass over the same run would keep accumulating completed_units
        # past total_students*total_questions (progress bar overshoots 100%).
        remove_reporter(run_id)
        reporter = get_or_create_reporter(
            run_id,
            lease_id=worker_id,
            total_students=len(frozen_revisions),
            total_questions=len(questions),
        )

        def _persist_progress(event, payload):
            grading_repository.record_event(
                run_id=run_id,
                worker_id=worker_id,
                level=event.level,
                message="grading_progress",
                payload=payload,
            )

        reporter.set_event_sink(_persist_progress)
        reused_pairs = {(row.submission_revision_id, row.q_id)
                        for row in grading_repository.list_results_for_run(run_id)}
        for snapshot in (frozen_setup.input_manifest if frozen_setup else {}).get("reused_results", []):
            preserved = education.GradeResultDTO.model_validate(snapshot)
            preserved.grading_run_id = run_id
            if (preserved.submission_revision_id, preserved.q_id) not in reused_pairs:
                await run_in_threadpool(grading_repository.upsert_result, run_id=run_id, worker_id=worker_id,
                    grade_result=preserved, inherited_review=preserved.teacher_review)
            reused_pairs.add((preserved.submission_revision_id, preserved.q_id))
        for _ in reused_pairs:
            await reporter.increment_completed()
        retry_options = {"reused_pairs": reused_pairs} if reused_pairs else {}
        from backend.services.execution_control import run_controlled
        from backend.services.grading_checkpoints import GradingCheckpoints
        checkpoints = GradingCheckpoints(run_id=run_id, worker_id=worker_id,
            questions=questions, frozen_revisions=frozen_revisions, prepared_questions_only=True)

        def is_cancelled():
            try:
                current = grading_repository.get_run(run_id=run_id)
                return (current.status != "running" or current.lease_owner != worker_id
                        or (current.lease_expiry or 0) <= time.time())
            except NotFound:
                return True

        from backend.services.workflow_deadlines import processing_budget, run_owned_work
        async def grade_with_budget():
            nonlocal budget
            async with processing_budget(run_id, kind="grading", started_at=run.started_at, active_seconds=run.active_seconds) as budget:
                return await run_owned_work(run_controlled(run_id, is_cancelled, checkpoints.run(grading_adapter.run_grading(
                    **retry_options,
                    run_id=run_id,
                    assignment_id=run.assignment_id,
                    teacher_id=run.teacher_id,
                    questions=questions,
                    frozen_revisions=frozen_revisions,
                    registry=run_registry,
                    language=language,
                    reporter=reporter,
                    grading_setup=grading_setup,
                )), response_timeout_seconds=settings.llm_timeout, operation_type="grading", lease_id=worker_id))
        if heartbeat_task.done():
            await heartbeat_task  # Setup can yield while a different worker fences this run.
        grading_task = asyncio.create_task(grade_with_budget())
        done, _pending = await asyncio.wait(
            (grading_task, heartbeat_task),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if heartbeat_task in done:
            # Losing the durable lease (including a task tombstone) must stop
            # provider work immediately. Merely ending the heartbeat coroutine
            # would let an expensive grading call continue and attempt writes.
            heartbeat_error = heartbeat_task.exception()
            grading_task.cancel()
            try:
                await grading_task
            except asyncio.CancelledError:
                pass
            if heartbeat_error is not None:
                raise heartbeat_error
            raise LeaseLost("grading_heartbeat_stopped")
        if grading_task.cancelled():
            if is_cancelled():
                return  # A teacher stop must not terminate the shared poller.
            raise asyncio.CancelledError()
        outcomes = grading_task.result()
        for outcome in outcomes:
            for res in outcome.results:
                try:
                    await run_in_threadpool(grading_repository.upsert_result,
                        run_id=run_id, worker_id=worker_id, grade_result=res,
                        inherited_review=checkpoints.teacher_review_for(res),
                    )
                except VersionConflict:
                    pass
        completed, failed = grading_repository.persisted_result_counters(run_id)
        # Final database publication is part of this run's total time too.
        # Keep already persisted results, but never publish a late success.
        from backend.services.workflow_deadlines import policy
        if budget.elapsed + asyncio.get_running_loop().time() - budget.finished_at >= policy("grading")[0]:
            raise DomainError("grading_wall_time_limit_reached", code="grading_wall_time_limit_reached")
        await run_in_threadpool(grading_repository.mark_completed,
            run_id=run_id, worker_id=worker_id, completed=completed, failed=failed
        )
        await run_in_threadpool(grading_repository.record_event,
            run_id=run_id, level="info", message="run_completed",
            payload={"completed": completed, "failed": failed},
        )
    except LeaseLost:
        # Lease loss is an expected fencing outcome (including task deletion),
        # not a grading failure to persist onto a run we no longer own.
        raise
    except Exception as exc:
        if heartbeat_task is not None and heartbeat_task.done() and not heartbeat_task.cancelled():
            lost = heartbeat_task.exception()
            if isinstance(lost, LeaseLost):
                raise lost from exc
        error_code = classify_background_error(
            exc,
            "grading_failed",
            persistence_code="grading_persistence_failed",
        )
        logger.error(
            "Grading run %s failed; error_code=%s exception_type=%s",
            run_id,
            error_code,
            type(exc).__name__,
        )
        try:
            await run_in_threadpool(grading_repository.mark_failed,
                run_id=run_id,
                worker_id=worker_id,
                error_message=error_code,
            )
            await run_in_threadpool(grading_repository.record_event,
                run_id=run_id, level="error", message="run_failed",
                payload={"code": error_code},
            )
        except DomainError:
            pass  # lease already lost; another worker will reclaim
        raise
    finally:
        for background_task in (grading_task, heartbeat_task):
            if background_task is None:
                continue
            if not background_task.done():
                background_task.cancel()
            try:
                await background_task
            except (asyncio.CancelledError, Exception):
                pass
        # Release only this worker's reporter; a reclaimed run may already
        # have a replacement reporter while this stale worker is exiting.
        if reporter is not None:
            remove_reporter(run_id, expected=reporter)


def list_review_queue(*, assignment_id: str, teacher_id: str) -> list[education.GradeResultDTO]:
    # Ownership is implied: the teacher queries their own assignment's review queue.
    assignment_repository.get_assignment(assignment_id=assignment_id, actor_id=teacher_id)
    return grading_repository.list_results_for_review(assignment_id=assignment_id)


def add_teacher_review(
    *, grade_result_id: str, teacher_id: str, new_score: float,
    new_comment: str = "", confirm: bool = True,
) -> education.TeacherReviewDTO:
    return grading_repository.add_teacher_review(
        grade_result_id=grade_result_id, teacher_id=teacher_id,
        new_score=new_score, new_comment=new_comment, confirm=confirm,
    )


def release_run(*, run_id: str, teacher_id: str) -> education.GradingRunDTO:
    return grading_repository.release(run_id=run_id, teacher_id=teacher_id)


# Compatibility aliases used by tests/direct callers. Keep one implementation
# per use case so worker and read contracts cannot drift.
def create_run(*, teacher_id: str, assignment_id: str) -> education.GradingRunDTO:
    return start_run(assignment_id=assignment_id, teacher_id=teacher_id)


def release(*, teacher_id: str, run_id: str) -> education.GradingRunDTO:
    return grading_repository.release(run_id=run_id, teacher_id=teacher_id)


def persist_results(*, run_id: str, worker_id: str,
                    results: list[education.GradeResultDTO]) -> int:
    """Persist a batch of GradeResult DTOs for a run. Returns the count written.

    Already-written (run, revision, question) triples raise VersionConflict
    inside the repository; we skip those so a retry is idempotent.
    """
    # Direct deterministic callers may hand us a queued run; claim it before
    # writing. Running runs are never re-claimed, so another worker remains
    # protected by the repository predicate.
    current = grading_repository.get_run(run_id=run_id)
    if current.status == education.GradingRunStatus.QUEUED.value:
        grading_repository.claim_lease(
            run_id=run_id, worker_id=worker_id,
            lease_seconds=settings.grading_lease_seconds,
        )
    written = 0
    for res in results:
        try:
            grading_repository.upsert_result(
                run_id=run_id, worker_id=worker_id, grade_result=res
            )
            written += 1
        except VersionConflict:
            continue
    return written


def resolve_review(*, grade_result_id: str, teacher_id: str) -> education.GradeResultDTO:
    """Compatibility read after ``add_teacher_review`` resolved the result."""
    from backend.db.models import AssignmentRecord, GradeResultRecord, GradingRunRecord
    from backend.db.session import session_scope

    with session_scope() as session:
        result = session.get(GradeResultRecord, grade_result_id)
        if result is None:
            raise NotFound("grade_result")
        run = session.scalar(
            select(GradingRunRecord)
            .join(
                AssignmentRecord,
                (AssignmentRecord.id == GradingRunRecord.assignment_id)
                & (AssignmentRecord.teacher_id == GradingRunRecord.teacher_id),
            )
            .where(
                GradingRunRecord.id == result.grading_run_id,
                GradingRunRecord.teacher_id == teacher_id,
                AssignmentRecord.deletion_requested_at.is_(None),
            )
        )
        if run is None:
            raise NotFound("grade_result")
        review = grading_repository._latest_reviews_by_result(session, [result.id]).get(result.id)
        return grading_repository._result_to_dto(result, review)


def _serialize_run(run: education.GradingRunDTO) -> dict:
    return {
        "id": run.id,
        "assignment_id": run.assignment_id,
        "teacher_id": run.teacher_id,
        "status": run.status,
        "lease_owner": run.lease_owner,
        "lease_expiry": run.lease_expiry,
        "last_heartbeat_at": run.last_heartbeat_at,
        "total_submissions": run.total_submissions,
        "completed_submissions": run.completed_submissions,
        "failed_submissions": run.failed_submissions,
        "error_message": run.error_message,
        "created_at": run.created_at,
        "started_at": run.started_at,
        "completed_at": run.completed_at,
        "released_at": run.released_at,
    }


# ─── Compatibility wrappers (named to match the lifecycle test contract) ──────


def student_results(*, student_id: str, assignment_id: str) -> list[education.GradeResultDTO]:
    """Released, student-visible results for one (assignment, student).

    Only results from a *released* run are returned, so draft grades and
    provider traces never reach students. Scored soft-review rows are visible
    with their effective AI default; hard failures cannot reach this point
    because they block release.

    A later submission revision must not make an already-published result
    disappear: release freezes the visible result set, while the new revision
    belongs to a future grading run.
    """
    from sqlalchemy import select as _select
    from backend.db.models import AssignmentRecord, GradeResultRecord, GradingRunRecord
    from backend.db.session import session_scope

    with session_scope() as session:
        latest_run_id = session.scalar(
            _select(GradingRunRecord.id)
            .join(
                AssignmentRecord,
                (AssignmentRecord.id == GradingRunRecord.assignment_id)
                & (AssignmentRecord.teacher_id == GradingRunRecord.teacher_id),
            )
            .where(
                GradingRunRecord.assignment_id == assignment_id,
                GradingRunRecord.released_at.is_not(None),
                AssignmentRecord.deletion_requested_at.is_(None),
            )
            .order_by(GradingRunRecord.released_at.desc())
            .limit(1)
        )
        if latest_run_id is None:
            return []
        rows = session.scalars(
            _select(GradeResultRecord)
            .where(
                GradeResultRecord.student_id == student_id,
                GradeResultRecord.grading_run_id == latest_run_id,
                GradeResultRecord.result_status.not_in(
                    education.NON_SCOREABLE_RESULT_STATUSES
                ),
            )
            .order_by(GradeResultRecord.q_id)
        ).all()
        reviews = grading_repository._latest_reviews_by_result(session, [r.id for r in rows])
        return [grading_repository._result_to_dto(r, reviews.get(r.id)) for r in rows]
