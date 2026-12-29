"""Grading run, lease, result, review, release, and progress access.

A run is the unit of batch grading for one assignment. The design enforces two
invariants in SQL plus conditional UPDATEs:

* at most one *active* (queued/running) run per assignment — a partial unique
  index whose active-status set mirrors ``ACTIVE_GRADING_RUN_STATUSES``;
* a durable lease — only the worker that claimed the run may write terminal
  state, and only while its lease has not expired. ``claim_lease`` is a single
  conditional UPDATE that either flips a free/expired run to running (rowcount 1)
  or loses (rowcount 0 → ``LeaseLost``). Heartbeats and terminal writes carry
  the ``lease_owner`` predicate so a late worker cannot overwrite another.

AI-original ``grade_results`` columns are immutable once written; a teacher
review is a separate ``teacher_reviews`` row. Release requires a valid score
and a teacher decision for provisional programming grades.
"""
from __future__ import annotations

import logging
import math
import time
import uuid

from sqlalchemy import JSON, case, exists, func, literal, select, update

from backend.db.models import (
    AssignmentRecord,
    AssignmentQuestionRecord,
    GradeResultRecord,
    GradingRunEventRecord,
    GradingRunRecord,
    GradingRunSubmissionRecord,
    SubmissionAnswerRecord,
    SubmissionRecord,
    SubmissionRevisionRecord,
    TeacherReviewRecord,
)
from backend.db.session import DeadlineLockBusy, deadline_sweep_session, session_scope
from backend.domain import education
from backend.domain.grading_review import result_score_review_reason, teacher_resolved_review
from backend.domain.errors import (
    DuplicateActiveRun,
    InvalidTransition,
    LeaseLost,
    NotFound,
    ResultNotReleasable,
    ValidationError,
    VersionConflict,
)


GRADING_INTERRUPTED = "grading_execution_interrupted"
logger = logging.getLogger(__name__)


def _new_run_id() -> str:
    return f"run_{uuid.uuid4().hex[:12]}"


def _new_result_id() -> str:
    return f"gr_{uuid.uuid4().hex[:12]}"


def _new_review_id() -> str:
    return f"rev_{uuid.uuid4().hex[:12]}"


def _new_event_id() -> str:
    return f"evt_{uuid.uuid4().hex[:12]}"


def _active_assignment_for_run(
    session,
    run_id: str,
    *,
    actor_id: str | None = None,
    lock: bool = False,
) -> AssignmentRecord | None:
    """Return the live parent assignment for one grading run.

    Grading rows deliberately outlive the public task while automatic storage
    cleanup is pending.  Every direct grading path must therefore join back to
    the assignment tombstone instead of treating the child row's presence as
    proof that the task is still usable.  Mutations lock the run first and then
    this assignment, matching the task-deletion worker's G -> W -> A order.
    """
    statement = (
        select(AssignmentRecord)
        .join(
            GradingRunRecord,
            (GradingRunRecord.assignment_id == AssignmentRecord.id)
            & (GradingRunRecord.teacher_id == AssignmentRecord.teacher_id),
        )
        .where(
            GradingRunRecord.id == run_id,
            AssignmentRecord.deletion_requested_at.is_(None),
        )
    )
    if actor_id is not None:
        statement = statement.where(AssignmentRecord.teacher_id == actor_id)
    if lock:
        statement = statement.with_for_update(of=AssignmentRecord)
    return session.scalar(statement)


def _active_assignment_for_result(
    session,
    grade_result_id: str,
    *,
    actor_id: str | None = None,
    lock: bool = False,
) -> AssignmentRecord | None:
    statement = (
        select(AssignmentRecord)
        .join(
            GradingRunRecord,
            (GradingRunRecord.assignment_id == AssignmentRecord.id)
            & (GradingRunRecord.teacher_id == AssignmentRecord.teacher_id),
        )
        .join(
            GradeResultRecord,
            GradeResultRecord.grading_run_id == GradingRunRecord.id,
        )
        .where(
            GradeResultRecord.id == grade_result_id,
            AssignmentRecord.deletion_requested_at.is_(None),
        )
    )
    if actor_id is not None:
        statement = statement.where(AssignmentRecord.teacher_id == actor_id)
    if lock:
        statement = statement.with_for_update(of=AssignmentRecord)
    return session.scalar(statement)


def _run_to_dto(record: GradingRunRecord) -> education.GradingRunDTO:
    return education.GradingRunDTO(
        id=record.id,
        assignment_id=record.assignment_id,
        teacher_id=record.teacher_id,
        status=record.status,
        lease_owner=record.lease_owner,
        lease_expiry=record.lease_expiry,
        last_heartbeat_at=record.last_heartbeat_at,
        total_submissions=record.total_submissions,
        completed_submissions=record.completed_submissions,
        failed_submissions=record.failed_submissions,
        error_message=record.error_message,
        created_at=record.created_at,
        started_at=record.started_at,
        active_seconds=record.active_seconds,
        execution_attempts=record.execution_attempts,
        completed_at=record.completed_at,
        released_at=record.released_at,
    )


def create_run(assignment_id: str, *, teacher_id: str, total_submissions: int) -> education.GradingRunDTO:
    run_id = _new_run_id()
    now = time.time()
    with session_scope() as session:
        assignment = session.scalar(
            select(AssignmentRecord).where(
                AssignmentRecord.id == assignment_id,
                AssignmentRecord.teacher_id == teacher_id,
                AssignmentRecord.deletion_requested_at.is_(None),
            ).with_for_update()
        )
        if assignment is None:
            raise NotFound("assignment")
        # At most one active run per assignment is enforced by the partial unique
        # index; an IntegrityError here means a concurrent active run exists.
        from sqlalchemy.exc import IntegrityError

        record = GradingRunRecord(
            id=run_id,
            assignment_id=assignment_id,
            teacher_id=teacher_id,
            status=education.GradingRunStatus.QUEUED.value,
            lease_owner=None,
            lease_expiry=None,
            last_heartbeat_at=None,
            total_submissions=total_submissions,
            completed_submissions=0,
            failed_submissions=0,
            error_message=None,
            created_at=now,
            started_at=None,
            completed_at=None,
        )
        session.add(record)
        try:
            session.flush()
        except IntegrityError as exc:  # pragma: no cover - depends on dialect
            raise DuplicateActiveRun("active_run_exists") from exc
        return _run_to_dto(record)


def create_run_bundle(
    assignment_id: str,
    *,
    teacher_id: str,
    revision_ids: list[str],
    setup: dict | None = None,
    setup_fingerprint: str | None = None,
    input_manifest: dict | None = None,
    workflow_expected_revision: int | None = None,
) -> education.GradingRunDTO:
    """Atomically create a run bundle and optionally bind its task workflow.

    A worker polls committed queued rows.  Keeping every prerequisite in the
    same transaction prevents it from observing a run before the frozen input
    set, teacher-approved provider selection, or task-facing run pointer exists.
    """
    if (setup is None) != (setup_fingerprint is None):
        raise ValidationError("grading_setup_bundle_incomplete")
    if input_manifest is not None and not isinstance(input_manifest, dict):
        raise ValidationError(
            "The grading input manifest is invalid.",
            code="grading_input_manifest_invalid",
        )
    raw_knowledge_ids = (input_manifest or {}).get(
        "knowledge_document_ids", []
    )
    if not isinstance(raw_knowledge_ids, list) or any(
        not isinstance(document_id, str) for document_id in raw_knowledge_ids
    ):
        raise ValidationError(
            "The grading knowledge manifest is invalid.",
            code="knowledge_storage_manifest_invalid",
        )
    if raw_knowledge_ids and workflow_expected_revision is None:
        # Knowledge-frozen grading is a task-facing transition and must bind the
        # same workflow revision that orders source admission. Do not silently
        # create an unfenced normalized bundle whose manifest cannot be proven
        # current against the presentation workflow.
        raise ValidationError(
            "A workflow revision is required to freeze knowledge inputs.",
            code="knowledge_storage_workflow_fence_required",
        )

    # Imported lazily to keep the normalized repository usable independently
    # while still sharing this transaction with façade-only presentation data.
    from backend.db.workflow_repository import (
        AssignmentWorkflowRecord,
        GradingRunSetupRecord,
    )
    from sqlalchemy.exc import IntegrityError

    student_id = (input_manifest or {}).get("collection_student")
    run_id = _new_run_id()
    now = time.time()
    with session_scope() as session:
        workflow = None
        if workflow_expected_revision is not None:
            workflow = session.scalar(
                select(AssignmentWorkflowRecord)
                .where(
                    AssignmentWorkflowRecord.assignment_id == assignment_id,
                    AssignmentWorkflowRecord.owner_id == teacher_id,
                )
                .with_for_update()
            )
            replay = _run_for_request_in_session(
                session, assignment_id=assignment_id, teacher_id=teacher_id,
                request_id=(input_manifest or {}).get("grading_request_id"),
                request_revision=workflow_expected_revision,
            )
            if replay is not None:
                return _run_to_dto(replay)
        if raw_knowledge_ids:
            from backend.db.knowledge_storage_repository import (
                fence_grading_knowledge_in_session,
            )

            # Source admission takes Workflow -> User -> Assignment.
            # The workflow row above is therefore the first lock. Cleanup does
            # not wait on W, so holding W -> User -> sorted knowledge ledger
            # through setup commit still closes cleanup/run TOCTOU safely.
            fence_grading_knowledge_in_session(
                session,
                owner_id=teacher_id,
                document_ids=raw_knowledge_ids,
            )
            from backend.knowledge.snapshots import freeze_in_session
            versions = freeze_in_session(session, teacher_id, raw_knowledge_ids,
                                         expected=(input_manifest or {}).get("knowledge_content_versions"))
            input_manifest = dict(input_manifest or {}, knowledge_content_versions=versions)
        assignment = session.scalar(
            select(AssignmentRecord).where(
                AssignmentRecord.id == assignment_id,
                AssignmentRecord.teacher_id == teacher_id,
                AssignmentRecord.deletion_requested_at.is_(None),
            ).with_for_update()
        )
        if assignment is None:
            raise NotFound("assignment")
        from backend.db.models import CollectionMember, TaskCollection
        collection = session.get(TaskCollection, assignment_id)
        if collection or student_id:
            if not collection or not student_id or len(revision_ids) != 1 or not workflow:
                raise InvalidTransition(code="collection_inputs_locked")
            member = session.scalar(select(CollectionMember).where(
                CollectionMember.assignment_id == assignment_id,
                CollectionMember.student_id == student_id).with_for_update())
            parent_id = input_manifest.get("retry_from_run_id")
            if not member or member.revision != input_manifest["member_revision"] or member.run_id != parent_id:
                raise VersionConflict(code="stale_revision")
            # A review saved while building the retry must be included in the next snapshot.
            if parent_id and workflow.workflow_revision != workflow_expected_revision:
                raise VersionConflict(code="stale_revision")
            from backend.db.workflow_repository import WorkflowOperationRecord
            if not member.submitted_at or not member.recognition_id or session.get(
                    WorkflowOperationRecord, member.recognition_id).status != "completed":
                raise InvalidTransition(code="submission_not_ready")
            current = session.scalar(select(SubmissionRecord.current_revision_id).where(
                SubmissionRecord.assignment_id == assignment_id, SubmissionRecord.student_id == student_id))
            if current != revision_ids[0] or workflow.grading_setup != setup:
                raise VersionConflict(code="grading_inputs_changed")
        elif workflow_expected_revision is not None:
            if workflow is None:
                raise NotFound("workflow")
            if workflow.workflow_revision != workflow_expected_revision:
                raise VersionConflict(
                    "workflow_revision_conflict",
                    code="workflow_revision_conflict",
                )
            if workflow.active_operation is not None or workflow.active_job_id is not None:
                raise InvalidTransition("workflow_busy", code="workflow_busy")
            # A conditional write also fences SQLite, where SELECT FOR UPDATE
            # is ignored. A very fast terminal run must not let a stale request
            # create a second execution after the active-run index is freed.
            reserved = session.execute(
                update(AssignmentWorkflowRecord).where(
                    AssignmentWorkflowRecord.assignment_id == assignment_id,
                    AssignmentWorkflowRecord.owner_id == teacher_id,
                    AssignmentWorkflowRecord.workflow_revision == workflow_expected_revision,
                    AssignmentWorkflowRecord.active_operation.is_(None),
                    AssignmentWorkflowRecord.active_job_id.is_(None),
                ).values(
                    presentation_status="grading", grading_job_id=run_id,
                    active_operation="grading", active_job_id=run_id,
                    last_failed_job_id=None, error_code=None,
                    workflow_revision=AssignmentWorkflowRecord.workflow_revision + 1,
                    updated_at=now,
                )
            )
            if reserved.rowcount != 1:
                raise VersionConflict("workflow_revision_conflict", code="workflow_revision_conflict")

        record = GradingRunRecord(
            id=run_id, collection_student=student_id or "",
            assignment_id=assignment_id,
            teacher_id=teacher_id,
            status=education.GradingRunStatus.QUEUED.value,
            lease_owner=None,
            lease_expiry=None,
            last_heartbeat_at=None,
            total_submissions=len(revision_ids),
            completed_submissions=0,
            failed_submissions=0,
            error_message=None,
            created_at=now,
            started_at=None,
            completed_at=None,
        )
        session.add(record)
        try:
            session.flush()
        except IntegrityError as exc:  # pragma: no cover - dialect-specific
            raise DuplicateActiveRun("active_run_exists") from exc

        if student_id:
            claimed = session.execute(update(CollectionMember).where(
                CollectionMember.assignment_id == assignment_id, CollectionMember.student_id == student_id,
                CollectionMember.run_id == parent_id, CollectionMember.revision == input_manifest["member_revision"],
            ).values(run_id=run_id, revision=CollectionMember.revision + 1))
            if claimed.rowcount != 1:
                raise VersionConflict(code="stale_revision")
            workflow.updated_at = now

        for revision_id in revision_ids:
            revision = session.get(SubmissionRevisionRecord, revision_id)
            if revision is None:
                raise ValidationError("frozen_submission_revision_missing")
            submission = session.get(SubmissionRecord, revision.submission_id)
            if submission is None or submission.assignment_id != assignment_id:
                raise ValidationError("frozen_submission_assignment_mismatch")
            duplicate = session.scalar(select(SubmissionAnswerRecord.q_id).where(
                SubmissionAnswerRecord.revision_id == revision_id
            ).group_by(SubmissionAnswerRecord.q_id).having(func.count() > 1).limit(1))
            if duplicate is not None:
                raise ValidationError("Resolve duplicate answer assignments before grading.", code="answer_assignment_conflict")
            session.add(
                GradingRunSubmissionRecord(
                    id=f"rs_{uuid.uuid4().hex[:12]}",
                    grading_run_id=run_id,
                    submission_revision_id=revision_id,
                    student_id=submission.student_id,
                    created_at=now,
                )
            )

        if setup is not None:
            session.add(
                GradingRunSetupRecord(
                    grading_run_id=run_id,
                    assignment_id=assignment_id,
                    owner_id=teacher_id,
                    setup=dict(setup),
                    input_manifest=dict(input_manifest or {}),
                    fingerprint=setup_fingerprint,
                    created_at=now,
                )
            )

        session.add(
            GradingRunEventRecord(
                id=_new_event_id(),
                grading_run_id=run_id,
                sequence=1,
                level="info",
                message="run_created",
                payload={
                    "frozen_revisions": len(revision_ids),
                    "setup_frozen": setup is not None,
                },
                created_at=now,
            )
        )
        session.flush()
        if workflow is not None:
            _record_request_in_session(
                session, assignment_id=assignment_id, teacher_id=teacher_id,
                request_id=(input_manifest or {}).get("grading_request_id"),
                request_revision=workflow_expected_revision, run_id=run_id,
            )
        return _run_to_dto(record)


def _run_for_request_in_session(session, *, assignment_id: str, teacher_id: str,
                                request_id: str | None, request_revision: int):
    from backend.db.workflow_repository import GradingRequestRecord

    if request_id is None:
        return None
    row = session.execute(
        select(GradingRunRecord, GradingRequestRecord).join(
            GradingRequestRecord, GradingRequestRecord.run_id == GradingRunRecord.id,
        ).join(AssignmentRecord, AssignmentRecord.id == GradingRunRecord.assignment_id).where(
            GradingRunRecord.assignment_id == assignment_id,
            GradingRunRecord.teacher_id == teacher_id,
            AssignmentRecord.teacher_id == teacher_id,
            AssignmentRecord.deletion_requested_at.is_(None),
            GradingRequestRecord.owner_id == teacher_id,
            GradingRequestRecord.assignment_id == assignment_id,
            GradingRequestRecord.request_id == request_id,
        )
    ).first()
    if row is None:
        return None
    run, request = row
    if request.workflow_revision != request_revision:
        raise VersionConflict("grading_request_conflict", code="grading_request_conflict")
    return run


def _record_request_in_session(session, *, assignment_id, teacher_id,
                               request_id, request_revision, run_id):
    from backend.db.workflow_repository import GradingRequestRecord

    if request_id is not None:
        session.add(GradingRequestRecord(
            assignment_id=assignment_id, owner_id=teacher_id,
            request_id=request_id, workflow_revision=request_revision,
            run_id=run_id,
        ))
        session.flush()


class _BindingChanged(Exception):
    pass


def bind_grading_request(*, assignment_id: str, teacher_id: str, request_id: str,
                        request_revision: int, run_id: str | None = None) -> education.GradingRunDTO | None:
    """Atomically remember joining active/cached work, including late replays.

    Lock an existing run before workflow/assignment (G -> W -> A), matching
    terminal writes and publication. Recheck after the SQLite write fence;
    if a different run appeared, roll back and acquire that run first.
    """
    from backend.db.workflow_repository import AssignmentWorkflowRecord

    def candidate(session):
        existing = _run_for_request_in_session(
            session, assignment_id=assignment_id, teacher_id=teacher_id,
            request_id=request_id, request_revision=request_revision,
        )
        active = session.scalar(select(GradingRunRecord).where(
            GradingRunRecord.collection_student == "",
            GradingRunRecord.assignment_id == assignment_id,
            GradingRunRecord.teacher_id == teacher_id,
            GradingRunRecord.status.in_(["queued", "running"]),
        ))
        cached = session.get(GradingRunRecord, run_id) if run_id else None
        return active or existing or cached, existing

    for _attempt in range(5):
        try:
            with session_scope() as session:
                observed, _ = candidate(session)
                if observed is not None:
                    session.scalar(select(GradingRunRecord).where(
                        GradingRunRecord.id == observed.id,
                    ).with_for_update())
                locked = session.execute(update(AssignmentWorkflowRecord).where(
                    AssignmentWorkflowRecord.assignment_id == assignment_id,
                    AssignmentWorkflowRecord.owner_id == teacher_id,
                ).values(updated_at=AssignmentWorkflowRecord.updated_at))
                if locked.rowcount != 1:
                    raise NotFound("task")
                parent = session.scalar(select(AssignmentRecord).where(
                    AssignmentRecord.id == assignment_id,
                    AssignmentRecord.teacher_id == teacher_id,
                    AssignmentRecord.deletion_requested_at.is_(None),
                ).with_for_update())
                if parent is None:
                    raise NotFound("task")
                session.expire_all()
                run, existing = candidate(session)
                if (observed.id if observed else None) != (run.id if run else None):
                    raise _BindingChanged()
                if run is None:
                    return None
                if run.assignment_id != assignment_id or run.teacher_id != teacher_id:
                    raise NotFound("task")
                if existing is None:
                    _record_request_in_session(
                        session, assignment_id=assignment_id, teacher_id=teacher_id,
                        request_id=request_id, request_revision=request_revision, run_id=run.id,
                    )
                return _run_to_dto(run)
        except _BindingChanged:
            continue
    raise VersionConflict("workflow_revision_conflict", code="workflow_revision_conflict")


def _clone_released_run_for_review_in_session(session, source) -> GradingRunRecord:
    """Copy published facts within the locked, validated review transaction."""
    from backend.db.workflow_repository import GradingRunSetupRecord

    now = time.time()
    new_run_id = _new_run_id()
    run_id = source.id
    teacher_id = source.teacher_id
    clone = GradingRunRecord(
        id=new_run_id,
        assignment_id=source.assignment_id,
        teacher_id=teacher_id,
        status=education.GradingRunStatus.COMPLETED.value,
        lease_owner=None,
        lease_expiry=None,
        last_heartbeat_at=None,
        total_submissions=source.total_submissions,
        completed_submissions=source.completed_submissions,
        failed_submissions=0,
        error_message=None,
        created_at=now,
        started_at=source.started_at,
        completed_at=now,
        released_at=None,
    )
    session.add(clone)
    session.flush()

    frozen_rows = session.scalars(
        select(GradingRunSubmissionRecord).where(
            GradingRunSubmissionRecord.grading_run_id == run_id
        )
    ).all()
    for frozen in frozen_rows:
        session.add(
            GradingRunSubmissionRecord(
                id=f"rs_{uuid.uuid4().hex[:12]}",
                grading_run_id=new_run_id,
                submission_revision_id=frozen.submission_revision_id,
                student_id=frozen.student_id,
                created_at=now,
            )
        )

    source_results = session.scalars(
        select(GradeResultRecord).where(
            GradeResultRecord.grading_run_id == run_id
        )
    ).all()
    source_reviews = _latest_reviews_by_result(
        session, [result.id for result in source_results]
    )
    for source_result in source_results:
        result_id = _new_result_id()
        cloned_result = GradeResultRecord(
            id=result_id,
            grading_run_id=new_run_id,
            submission_revision_id=source_result.submission_revision_id,
            question_id=source_result.question_id,
            student_id=source_result.student_id,
            q_id=source_result.q_id,
            ai_score=source_result.ai_score,
            ai_max_score=source_result.ai_max_score,
            ai_comment=source_result.ai_comment,
            ai_steps=list(source_result.ai_steps or []),
            ai_confidence=source_result.ai_confidence,
            ai_expert_results=list(source_result.ai_expert_results or []),
            ai_synthesis_method=source_result.ai_synthesis_method,
            requires_review=False,
            review_reasons=[],
            initial_requires_review=source_result.initial_requires_review,
            initial_review_reasons=list(
                source_result.initial_review_reasons or []
            ),
            result_status=education.GradeResultStatus.GRADED.value,
            created_at=now,
            updated_at=now,
        )
        session.add(cloned_result)
        review = source_reviews.get(source_result.id)
        if review is not None:
            session.add(
                TeacherReviewRecord(
                    id=_new_review_id(),
                    grade_result_id=result_id,
                    teacher_id=teacher_id,
                    previous_score=review.new_score,
                    previous_comment=review.new_comment,
                    new_score=review.new_score,
                    new_comment=review.new_comment,
                    comment=review.new_comment,
                    confirmed=review.confirmed,
                    review_sequence=1,
                    created_at=now,
                )
            )

    source_setup = session.get(GradingRunSetupRecord, run_id)
    if source_setup is not None:
        session.add(
            GradingRunSetupRecord(
                grading_run_id=new_run_id,
                assignment_id=source_setup.assignment_id,
                owner_id=source_setup.owner_id,
                setup=dict(source_setup.setup or {}),
                input_manifest=dict(source_setup.input_manifest or {}),
                fingerprint=source_setup.fingerprint,
                created_at=now,
            )
        )
    session.add(
        GradingRunEventRecord(
            id=_new_event_id(),
            grading_run_id=new_run_id,
            sequence=1,
            level="info",
            message="review_revision_created",
            payload={"source_run_id": run_id},
            created_at=now,
        )
    )
    session.flush()
    return clone


def failed_collection_run(assignment_id, teacher_id, student_id, revision):
    """Only the failed personal run seen by the teacher may be retried."""
    from backend.db.models import CollectionMember
    with session_scope() as session:
        run = session.scalar(select(GradingRunRecord)
            .join(CollectionMember, CollectionMember.run_id == GradingRunRecord.id)
            .where(CollectionMember.assignment_id == assignment_id, CollectionMember.student_id == student_id,
                   CollectionMember.revision == revision, GradingRunRecord.assignment_id == assignment_id,
                   GradingRunRecord.teacher_id == teacher_id, GradingRunRecord.collection_student == student_id,
                   GradingRunRecord.status.in_(("failed", "partial_failed"))))
        if not run:
            raise VersionConflict(code="stale_revision")
        return _run_to_dto(run)


def get_run(run_id: str, *, actor_id: str | None = None) -> education.GradingRunDTO:
    with session_scope() as session:
        statement = (
            select(GradingRunRecord)
            .join(
                AssignmentRecord,
                (AssignmentRecord.id == GradingRunRecord.assignment_id)
                & (AssignmentRecord.teacher_id == GradingRunRecord.teacher_id),
            )
            .where(
                GradingRunRecord.id == run_id,
                AssignmentRecord.deletion_requested_at.is_(None),
            )
        )
        if actor_id is not None:
            statement = statement.where(GradingRunRecord.teacher_id == actor_id)
        record = session.scalar(statement)
        if record is None:
            # Scope by live parent and teacher; no tombstone or ownership leak.
            raise NotFound("grading_run")
        return _run_to_dto(record)


def list_runs_for_assignment(assignment_id: str, *, actor_id: str) -> list[education.GradingRunDTO]:
    with session_scope() as session:
        records = session.scalars(
            select(GradingRunRecord)
            .join(
                AssignmentRecord,
                (AssignmentRecord.id == GradingRunRecord.assignment_id)
                & (AssignmentRecord.teacher_id == GradingRunRecord.teacher_id),
            )
            .where(
                GradingRunRecord.assignment_id == assignment_id,
                GradingRunRecord.teacher_id == actor_id,
                AssignmentRecord.deletion_requested_at.is_(None),
            )
            .order_by(GradingRunRecord.created_at)
        ).all()
        return [_run_to_dto(r) for r in records]


def claim_lease(run_id: str, *, worker_id: str, lease_seconds: int,
                allow_owned: bool = True, queued_only: bool = False,
                expired_only: bool = False) -> education.GradingRunDTO:
    """Atomically claim or reclaim a run's lease.

    The conditional UPDATE matches a run that is either never-leased, or whose
    lease has expired. Direct persistence callers may renew their own lease;
    execution callers disable this to fence duplicate process_run calls.
    """
    now = time.time()
    new_expiry = now + lease_seconds
    with session_scope() as session:
        from backend.db.execution_admission import admit_owner
        teacher_id = session.scalar(select(GradingRunRecord.teacher_id).where(GradingRunRecord.id == run_id))
        if teacher_id is not None:
            admit_owner(session, teacher_id, exclude_id=run_id)
        result = session.execute(
            update(GradingRunRecord)
            .where(
                GradingRunRecord.id == run_id,
                GradingRunRecord.status.in_([education.GradingRunStatus.QUEUED.value] if queued_only else [
                    education.GradingRunStatus.QUEUED.value,
                    education.GradingRunStatus.RUNNING.value,
                ]),
                # Admission can open between the initial claim and recovery.
                # Never report a queued first attempt as interrupted.
                ((GradingRunRecord.status == education.GradingRunStatus.RUNNING.value)
                 & (GradingRunRecord.lease_expiry < now)) if expired_only else True,
                # Execution cannot renew a live lease, even with the same id.
                (
                    (GradingRunRecord.lease_owner.is_(None))
                    | ((GradingRunRecord.lease_owner == worker_id) if allow_owned else False)
                    | (GradingRunRecord.lease_expiry < now)
                ),
            )
            .values(
                lease_owner=worker_id,
                lease_expiry=new_expiry,
                last_heartbeat_at=now,
                status=education.GradingRunStatus.RUNNING.value,
                execution_attempts=case(
                    (GradingRunRecord.lease_owner.is_(None), GradingRunRecord.execution_attempts + 1),
                    (GradingRunRecord.lease_expiry < now, func.coalesce(
                        func.nullif(GradingRunRecord.execution_attempts, 0), 1) + 1),
                    else_=GradingRunRecord.execution_attempts),
                active_seconds=case((GradingRunRecord.started_at.is_(None), 0.0), else_=GradingRunRecord.active_seconds),
                started_at=func.coalesce(GradingRunRecord.started_at, now),
            )
        )
        if result.rowcount != 1:
            raise LeaseLost("run_not_claimable")
        record = session.get(GradingRunRecord, run_id)
        assert record is not None
        from backend.db.workflow_repository import AssignmentWorkflowRecord

        session.scalar(
            select(AssignmentWorkflowRecord)
            .where(
                AssignmentWorkflowRecord.assignment_id == record.assignment_id,
                AssignmentWorkflowRecord.owner_id == record.teacher_id,
            )
            .with_for_update()
        )
        assignment = session.scalar(
            select(AssignmentRecord)
            .where(
                AssignmentRecord.id == record.assignment_id,
                AssignmentRecord.teacher_id == record.teacher_id,
            )
            .with_for_update()
        )
        if assignment is None or assignment.deletion_requested_at is not None:
            raise LeaseLost("task_deleted")
        return _run_to_dto(record)


def heartbeat(run_id: str, *, worker_id: str, lease_seconds: int, active_seconds: float | None = None) -> bool:
    """Extend the lease. Only the current owner may heartbeat; any other worker
    (or a worker whose lease already lapsed) raises ``LeaseLost`` so the worker
    loop stops rather than silently extending a lease it no longer holds."""
    now = time.time()
    with session_scope() as session:
        result = session.execute(
            update(GradingRunRecord)
            .where(
                GradingRunRecord.id == run_id,
                GradingRunRecord.lease_owner == worker_id,
                GradingRunRecord.lease_expiry >= now,
                GradingRunRecord.status == education.GradingRunStatus.RUNNING.value,
            )
            .values(lease_expiry=now + lease_seconds, last_heartbeat_at=now,
                    **({"active_seconds": active_seconds} if active_seconds is not None else {}))
        )
        if result.rowcount != 1:
            raise LeaseLost("lease_lost")
        record = session.get(GradingRunRecord, run_id)
        assert record is not None
        from backend.db.workflow_repository import AssignmentWorkflowRecord

        workflow = session.scalar(
            select(AssignmentWorkflowRecord)
            .where(
                AssignmentWorkflowRecord.assignment_id == record.assignment_id,
                AssignmentWorkflowRecord.owner_id == record.teacher_id,
            )
            .with_for_update()
        )
        assignment = session.scalar(
            select(AssignmentRecord)
            .where(
                AssignmentRecord.id == record.assignment_id,
                AssignmentRecord.teacher_id == record.teacher_id,
            )
            .with_for_update()
        )
        if assignment is None or assignment.deletion_requested_at is not None:
            raise LeaseLost("task_deleted")
        return True


def _guard_grading_publication(session, run_id):
    from backend.services.workflow_deadlines import guard_publication, policy
    started = session.scalar(select(GradingRunRecord.started_at).where(GradingRunRecord.id == run_id))
    if started is not None:
        guard_publication(session, {"deadline_at": started + policy("grading")[0]}, "grading")


def _terminal_update(run_id: str, *, worker_id: str, status: str,
                     completed: int, failed: int, error_message: str | None = None,
                     overdue_only: bool = False) -> education.GradingRunDTO:
    from backend.services.workflow_deadlines import MAX_EXECUTION_ATTEMPTS, policy
    now = time.time()
    fence = ([GradingRunRecord.started_at <= now - policy("grading")[0]] if overdue_only
             else [GradingRunRecord.lease_owner == worker_id, GradingRunRecord.lease_expiry >= now])
    with (deadline_sweep_session() if overdue_only else session_scope()) as session:
        if status in {"completed", "partial_failed"}:
            _guard_grading_publication(session, run_id)
        result = session.execute(
            update(GradingRunRecord)
            .where(
                GradingRunRecord.id == run_id,
                *fence,
                GradingRunRecord.status == education.GradingRunStatus.RUNNING.value,
            )
            .values(
                status=status,
                completed_submissions=completed,
                failed_submissions=failed,
                error_message=error_message,
                completed_at=now,
                lease_owner=None,
                lease_expiry=None,
            )
        )
        if result.rowcount != 1:
            raise LeaseLost("lease_lost")
        record = session.get(GradingRunRecord, run_id)
        assert record is not None
        # A grading run and the task-facing active marker are one lifecycle.
        # Keep their terminal transition in this transaction; otherwise a
        # failed run can leave the task permanently reporting ``workflow_busy``.
        from backend.db.workflow_repository import AssignmentWorkflowRecord

        workflow = session.scalar(
            select(AssignmentWorkflowRecord)
            .where(
                AssignmentWorkflowRecord.assignment_id == record.assignment_id,
                AssignmentWorkflowRecord.owner_id == record.teacher_id,
            )
            .with_for_update()
        )
        if _active_assignment_for_run(session, run_id, lock=True) is None:
            # Raising rolls back the terminal run update above.  A tombstoned
            # task cannot acquire new result state while deletion is draining.
            raise LeaseLost("task_deleted")

        deadline_at = (record.started_at or now) + policy("grading")[0]
        if (status == education.GradingRunStatus.FAILED.value and not overdue_only
                and record.execution_attempts <= MAX_EXECUTION_ATTEMPTS and time.time() < deadline_at):
            from backend.services.grading_checkpoints import persist_paused_results

            try:
                with session.begin_nested():
                    persist_paused_results(session, record, only_saved=error_message != GRADING_INTERRUPTED,
                                           deadline_at=deadline_at)
            except Exception as exc:
                # Incompatible evidence must not keep a failed run active.
                logger.warning("Could not recover saved grading results; run=%s type=%s",
                               run_id, type(exc).__name__)

        workflow_values = {
            "presentation_status": (
                "error"
                if status == education.GradingRunStatus.FAILED.value
                else "graded"
            ),
            "active_operation": None,
            "active_job_id": None,
            # The classified failure is persisted on the run itself. Task
            # projections read and sanitize that value, so this atomic marker
            # cleanup never duplicates or replaces it with a generic code.
            "error_code": None,
            "updated_at": now,
        }
        if status == education.GradingRunStatus.FAILED.value:
            record.completed_submissions, record.failed_submissions = _stored_result_counters(session, record)
            workflow_values["last_failed_job_id"] = run_id
        else:
            workflow_values["last_failed_job_id"] = None
        transitioned = session.execute(
            update(AssignmentWorkflowRecord)
            .where(
                AssignmentWorkflowRecord.assignment_id == record.assignment_id,
                AssignmentWorkflowRecord.owner_id == record.teacher_id,
                AssignmentWorkflowRecord.active_job_id == run_id,
            )
            .values(**workflow_values)
        )
        if (
            transitioned.rowcount == 1
            and workflow is not None
            and status in {
                education.GradingRunStatus.COMPLETED.value,
                education.GradingRunStatus.PARTIAL_FAILED.value,
            }
            and record.completed_at is not None
        ):
            # A terminal grading run immediately powers the teacher's result
            # overview and visual analytics. That is the product completion
            # boundary for task originals; optional formal confirmation and
            # report exports must not delay automatic physical cleanup.
            from backend.db.source_storage_repository import (
                enqueue_finalized_source_cleanup_in_session,
                grading_run_source_file_ids_in_session,
            )

            frozen_source_file_ids = grading_run_source_file_ids_in_session(
                session, record.id
            )
            if frozen_source_file_ids is not None:
                # This cleanup is bounded to the immutable source IDs captured
                # when the run started.  Do not advance the task-wide source
                # epoch: a newer revision may already have reserved/written an
                # object and must remain publishable for a later run.
                enqueue_finalized_source_cleanup_in_session(
                    session,
                    assignment_id=record.assignment_id,
                    owner_id=record.teacher_id,
                    grading_run_id=record.id,
                    final_result_version=max(1, workflow.final_result_version),
                    finalized_at=float(record.completed_at),
                    source_file_ids=frozen_source_file_ids,
                )
        return _run_to_dto(record)


def expire_overdue_runs():
    """Fence overdue work even if no grading slot or live lease is available."""
    from backend.services.workflow_deadlines import policy
    with session_scope() as session:
        ids = list(session.scalars(select(GradingRunRecord.id).join(AssignmentRecord).where(
            GradingRunRecord.status == "running",
            GradingRunRecord.started_at <= time.time() - policy("grading")[0],
            AssignmentRecord.deletion_requested_at.is_(None),
        ).order_by(GradingRunRecord.started_at).limit(20)
            .with_for_update(of=GradingRunRecord, skip_locked=True)))
    for run_id in ids:
        try:
            _terminal_update(run_id, worker_id="", status="failed", completed=0, failed=0,
                             error_message="grading_wall_time_limit_reached", overdue_only=True)
        except (LeaseLost, DeadlineLockBusy):
            continue  # Another finalizer won or still holds a required row.


def mark_completed(run_id: str, *, worker_id: str, completed: int, failed: int) -> education.GradingRunDTO:
    status = (
        education.GradingRunStatus.PARTIAL_FAILED.value
        if failed > 0
        else education.GradingRunStatus.COMPLETED.value
    )
    return _terminal_update(run_id=run_id, worker_id=worker_id, status=status, completed=completed, failed=failed)


def mark_failed(run_id: str, *, worker_id: str, error_message: str) -> education.GradingRunDTO:
    return _terminal_update(
        run_id=run_id, worker_id=worker_id,
        status=education.GradingRunStatus.FAILED.value, completed=0, failed=0,
        error_message=error_message,
    )


def cancel(run_id: str, *, teacher_id: str) -> education.GradingRunDTO:
    """Teacher-initiated cancel of an active run (drops the lease)."""
    now = time.time()
    with session_scope() as session:
        result = session.execute(
            update(GradingRunRecord)
            .where(
                GradingRunRecord.id == run_id,
                GradingRunRecord.teacher_id == teacher_id,
                GradingRunRecord.status.in_([
                    education.GradingRunStatus.QUEUED.value,
                    education.GradingRunStatus.RUNNING.value,
                ]),
            )
            .values(
                status=education.GradingRunStatus.CANCELLED.value,
                completed_at=now,
                lease_owner=None,
                lease_expiry=None,
            )
        )
        if result.rowcount != 1:
            existing = session.get(GradingRunRecord, run_id)
            if existing is None or existing.teacher_id != teacher_id:
                raise NotFound("grading_run")
            raise InvalidTransition("run_not_active")
        record = session.get(GradingRunRecord, run_id)
        assert record is not None
        # Preserve the deletion worker's G -> W -> A lock order.
        from backend.db.workflow_repository import AssignmentWorkflowRecord

        session.scalar(
            select(AssignmentWorkflowRecord)
            .where(
                AssignmentWorkflowRecord.assignment_id == record.assignment_id,
                AssignmentWorkflowRecord.owner_id == teacher_id,
            )
            .with_for_update()
        )
        if (
            _active_assignment_for_run(
                session, run_id, actor_id=teacher_id, lock=True
            )
            is None
        ):
            # The conditional run update is part of this transaction and is
            # rolled back together with this hidden-parent failure.
            raise NotFound("grading_run")
        # A cancelled run is no longer the current workflow generation.  Keep
        # this cleanup atomic with cancellation so an upstream replacement can
        # claim the task immediately and a late grading worker loses its lease.
        session.execute(
            update(AssignmentWorkflowRecord)
            .where(
                AssignmentWorkflowRecord.assignment_id == record.assignment_id,
                AssignmentWorkflowRecord.owner_id == teacher_id,
                AssignmentWorkflowRecord.active_job_id == run_id,
            )
            .values(
                active_operation=None,
                active_job_id=None,
                grading_job_id=None,
                error_code=None,
                updated_at=now,
            )
        )
        return _run_to_dto(record)


def add_frozen_submissions(run_id: str, *, revision_ids: list[str]) -> None:
    """Record the (run, revision) pairs graded by this run, frozen at creation."""
    now = time.time()
    with session_scope() as session:
        run = session.scalar(
            select(GradingRunRecord)
            .where(GradingRunRecord.id == run_id)
            .with_for_update()
        )
        if run is None or _active_assignment_for_run(
            session, run_id, actor_id=run.teacher_id, lock=True
        ) is None:
            raise NotFound("grading_run")
        for revision_id in revision_ids:
            revision = session.get(SubmissionRevisionRecord, revision_id)
            assert revision is not None
            submission = session.get(SubmissionRecord, revision.submission_id)
            assert submission is not None
            session.add(
                GradingRunSubmissionRecord(
                    id=f"rs_{uuid.uuid4().hex[:12]}",
                    grading_run_id=run_id,
                    submission_revision_id=revision_id,
                    student_id=submission.student_id,
                    created_at=now,
                )
            )


def list_frozen_submissions(run_id: str) -> list["FrozenSubmission"]:
    """Frozen (revision, student) pairs for a run, in creation order.

    student_id is denormalized onto the frozen row at run creation so the grader
    need not re-join submissions to know who owns each revision. ``id`` is the
    revision id (the value results point at).
    """
    with session_scope() as session:
        if _active_assignment_for_run(session, run_id) is None:
            raise NotFound("grading_run")
        rows = session.scalars(
            select(GradingRunSubmissionRecord)
            .where(GradingRunSubmissionRecord.grading_run_id == run_id)
            .order_by(GradingRunSubmissionRecord.created_at)
        ).all()
        out: list[FrozenSubmission] = []
        for r in rows:
            revision = session.get(SubmissionRevisionRecord, r.submission_revision_id)
            out.append(FrozenSubmission(
                id=r.submission_revision_id, submission_id=revision.submission_id if revision else "",
                student_id=r.student_id, revision_number=revision.revision_number if revision else 0,
            ))
        return out


from dataclasses import dataclass


@dataclass(frozen=True)
class FrozenSubmission:
    id: str  # submission_revision_id
    submission_id: str
    student_id: str
    revision_number: int


def record_event(run_id: str, *, level: str, message: str, payload: dict | None = None,
                 worker_id: str | None = None) -> None:
    now = time.time()
    with session_scope() as session:
        run = session.scalar(
            select(GradingRunRecord)
            .where(GradingRunRecord.id == run_id)
            .with_for_update()
        )
        if run is None or _active_assignment_for_run(
            session, run_id, actor_id=run.teacher_id, lock=True
        ) is None:
            raise NotFound("grading_run")
        if worker_id is not None and (
            run.status != "running" or run.lease_owner != worker_id
            or (run.lease_expiry or 0) <= now or run.released_at is not None
        ):
            raise LeaseLost("checkpoint_write_lease_lost")
        next_seq = (session.scalar(
            select(func.max(GradingRunEventRecord.sequence)).where(
                GradingRunEventRecord.grading_run_id == run_id
            )
        ) or 0) + 1
        session.add(
            GradingRunEventRecord(
                id=_new_event_id(),
                grading_run_id=run_id,
                sequence=next_seq,
                level=level,
                message=message,
                payload=payload or {},
                created_at=now,
            )
        )


PROGRAMMING_AUXILIARY_CHECK = "programming_auxiliary_check"
QUESTION_OUTPUT_OBSERVED = "question_output_observed"
PROGRAMMING_CASES_PREPARED = "programming_cases_prepared"
PROGRAMMING_PREPARATION_STARTED = "programming_preparation_started"
PROGRAMMING_EXECUTION_PARTIAL = "programming_execution_partial"
PROGRAMMING_EXECUTION_COMPLETED = "programming_execution_completed"


def programming_receipt(run_ids, kind, *, assignment_id, owner_id, key=None, evidence_id=None):
    """Read one receipt for the selected result; the run index bounds the JSON lookup."""
    event = GradingRunEventRecord
    identity = event.payload[("value", "evidence_id")] if evidence_id else event.payload["key"]
    with session_scope() as session:
        rows = session.execute(
            select(event.grading_run_id, event.payload)
            .join(GradingRunRecord, GradingRunRecord.id == event.grading_run_id)
            .join(AssignmentRecord, AssignmentRecord.id == GradingRunRecord.assignment_id)
            .where(event.grading_run_id.in_(run_ids), event.message == kind,
                   identity.as_string() == (evidence_id or key),
                   GradingRunRecord.assignment_id == assignment_id, GradingRunRecord.teacher_id == owner_id,
                   AssignmentRecord.teacher_id == owner_id, AssignmentRecord.deletion_requested_at.is_(None))
            .order_by(event.sequence.desc()).limit(2)
        ).all()
    return rows


def programming_receipt_refs(run_id):
    from backend.db.workflow_repository import GradingRunSetupRecord

    with session_scope() as session:
        return session.scalar(select(GradingRunSetupRecord.input_manifest["programming_artifacts"])
                              .where(GradingRunSetupRecord.grading_run_id == run_id)) or {}


def programming_retry_parent(run_id, assignment_id, owner_id):
    """Follow only the frozen retry chain within this teacher's assignment."""
    from backend.db.workflow_repository import GradingRunSetupRecord as Setup

    with session_scope() as session:
        return session.scalar(
            select(Setup.input_manifest["retry_from_run_id"].as_string())
            .join(GradingRunRecord, GradingRunRecord.id == Setup.grading_run_id)
            .where(Setup.grading_run_id == run_id, GradingRunRecord.assignment_id == assignment_id,
                   GradingRunRecord.teacher_id == owner_id)
        )


def frozen_programming_question(run_id, question_id):
    """Legacy prepared plans predate source ordinals; only the frozen question is authoritative."""
    from backend.db.workflow_repository import GradingRunSetupRecord

    with session_scope() as session:
        questions = session.scalar(select(GradingRunSetupRecord.input_manifest["questions"])
                                   .where(GradingRunSetupRecord.grading_run_id == run_id)) or []
    matches = [q for q in questions if isinstance(q, dict) and q.get("q_id") == question_id]
    return matches[0] if len(matches) == 1 else None


def result_for_programming_judge(run_id, result_id):
    with session_scope() as session:
        row = session.execute(
            select(GradeResultRecord.student_id, GradeResultRecord.submission_revision_id,
                   GradeResultRecord.q_id, GradeResultRecord.ai_expert_results)
            .where(GradeResultRecord.id == result_id, GradeResultRecord.grading_run_id == run_id)
        ).one_or_none()
        if row is None:
            raise NotFound("grade_result")
        return row


def list_events(run_id: str, *, actor_id: str | None = None,
                after_sequence: int = 0, limit: int | None = None,
                messages: tuple[str, ...] | None = None,
                omit_payloads: tuple[str, ...] = ()) -> list[dict]:
    with session_scope() as session:
        if _active_assignment_for_run(
            session, run_id, actor_id=actor_id
        ) is None:
            raise NotFound("grading_run")
        payload = GradingRunEventRecord.payload
        if omit_payloads:
            payload = case((GradingRunEventRecord.message.in_(omit_payloads), literal({}, type_=JSON)),
                           else_=payload)
        query = (
            select(GradingRunEventRecord.sequence, GradingRunEventRecord.level,
                   GradingRunEventRecord.message, payload.label("payload"), GradingRunEventRecord.created_at)
            .where(GradingRunEventRecord.grading_run_id == run_id,
                   GradingRunEventRecord.sequence > after_sequence)
            .order_by(GradingRunEventRecord.sequence)
        )
        if messages is not None:
            query = query.where(GradingRunEventRecord.message.in_(messages))
        else:
            # Only the evidence consumer needs the frozen inputs and full output.
            # Exclude those rows before pagination or progress polling loads a class of results.
            query = query.where(GradingRunEventRecord.message.not_in((
                QUESTION_OUTPUT_OBSERVED, PROGRAMMING_CASES_PREPARED, PROGRAMMING_PREPARATION_STARTED,
                PROGRAMMING_EXECUTION_PARTIAL, PROGRAMMING_EXECUTION_COMPLETED, PROGRAMMING_AUXILIARY_CHECK,
            )))
        if limit is not None:
            query = query.limit(limit)
        rows = session.execute(query).all()
        return [
            {"sequence": r.sequence, "level": r.level, "message": r.message,
             "payload": dict(r.payload or {}), "created_at": r.created_at}
            for r in rows
        ]


# ─── grade results (immutable AI outputs) ─────────────────────────────────────


def _result_matrix_axes(
    session, run: GradingRunRecord,
) -> tuple[set[str], set[str]]:
    """Return the immutable revision/question axes expected for ``run``.

    Facade runs freeze question ids in their setup manifest. Normalized callers
    without a setup row use the assignment's questions, which are immutable
    after publication. Worker recovery and release therefore share one matrix
    definition instead of deriving counters from only the latest attempt.
    """
    from backend.db.workflow_repository import GradingRunSetupRecord

    revision_ids = set(session.scalars(
        select(GradingRunSubmissionRecord.submission_revision_id).where(
            GradingRunSubmissionRecord.grading_run_id == run.id
        )
    ).all())
    setup = session.get(GradingRunSetupRecord, run.id)
    if setup is not None:
        raw_questions = setup.input_manifest.get("questions") if isinstance(setup.input_manifest, dict) else None
        if not isinstance(raw_questions, list):
            return revision_ids, set()
        question_ids = {
            str(item.get("id"))
            for item in raw_questions
            if isinstance(item, dict) and item.get("id")
        }
    else:
        question_ids = set(session.scalars(
            select(AssignmentQuestionRecord.id).where(
                AssignmentQuestionRecord.assignment_id == run.assignment_id
            )
        ).all())
    return revision_ids, question_ids


def persisted_result_counters(run_id: str) -> tuple[int, int]:
    """Recompute terminal counters from durable results, including retries.

    ``completed`` counts frozen revisions with every expected question result.
    ``failed`` counts incomplete revisions or complete revisions containing a
    non-scoreable hard failure. A complete revision containing only scored soft
    reviews is completed, not failed. Thus an expired-lease retry that encounters
    only duplicate rows still reports work committed by the previous worker.
    """
    with session_scope() as session:
        run = session.get(GradingRunRecord, run_id)
        if run is None or _active_assignment_for_run(session, run_id) is None:
            raise NotFound("grading_run")
        return _stored_result_counters(session, run)


def _stored_result_counters(session, run):
    revision_ids, question_ids = _result_matrix_axes(session, run)
    rows = session.execute(
        select(
            GradeResultRecord.submission_revision_id,
            GradeResultRecord.question_id,
            GradeResultRecord.result_status,
        ).where(GradeResultRecord.grading_run_id == run.id)
    ).all()
    statuses_by_revision: dict[str, dict[str, str]] = {
        revision_id: {} for revision_id in revision_ids
    }
    for revision_id, question_id, result_status in rows:
        if revision_id in revision_ids and question_id in question_ids:
            statuses_by_revision[revision_id][question_id] = result_status

    completed = 0
    failed = 0
    for statuses in statuses_by_revision.values():
        complete = bool(question_ids) and question_ids.issubset(statuses)
        if complete:
            completed += 1
        if not complete or any(
            status in education.NON_SCOREABLE_RESULT_STATUSES
            for status in statuses.values()
        ):
            failed += 1
    return completed, failed


def _apply_teacher_review_state(result, score, confirmed) -> None:
    """Apply the same current state for a fresh or inherited human judgment."""
    reason = result_score_review_reason(result)
    if reason and not teacher_resolved_review(reason, result.ai_score, score, result.ai_max_score, confirmed, result.ai_steps, saved=True):
        result.result_status = education.GradeResultStatus.NEEDS_REVIEW.value
        result.requires_review = True
        result.review_reasons = [reason]
        return
    result.result_status = education.GradeResultStatus.GRADED.value
    result.requires_review = False
    result.review_reasons = []


def upsert_result(run_id: str, *, worker_id: str,
                  grade_result: education.GradeResultDTO, inherited_review: dict | None = None,
                  checkpoint_event: tuple[str, dict] | None = None) -> education.GradeResultDTO:
    """Persist one graded (run, revision, question) result. AI columns are immutable
    once written; re-grading the same triple is rejected rather than overwritten.

    The live lease and frozen membership checks share this transaction with the
    insert. A stale worker therefore cannot add a row after cancellation,
    completion, release, or lease takeover. Optional final evidence is committed
    with the result, so stop/retry cannot observe a reviewed trace without its
    corresponding score and reconstruct an older expert vote.
    """
    now = time.time()
    with session_scope() as session:
        _guard_grading_publication(session, run_id)
        run = session.scalar(
            select(GradingRunRecord).where(
                GradingRunRecord.id == run_id,
                GradingRunRecord.status == education.GradingRunStatus.RUNNING.value,
                GradingRunRecord.lease_owner == worker_id,
                GradingRunRecord.lease_expiry > now,
                GradingRunRecord.released_at.is_(None),
            ).with_for_update()
        )
        if run is None:
            raise LeaseLost("result_write_lease_lost")
        if _active_assignment_for_run(
            session, run_id, actor_id=run.teacher_id, lock=True
        ) is None:
            raise LeaseLost("task_deleted")
        if grade_result.grading_run_id != run_id:
            raise ValidationError("result_run_mismatch")
        frozen = session.scalar(
            select(GradingRunSubmissionRecord).where(
                GradingRunSubmissionRecord.grading_run_id == run_id,
                GradingRunSubmissionRecord.submission_revision_id
                == grade_result.submission_revision_id,
                GradingRunSubmissionRecord.student_id == grade_result.student_id,
            )
        )
        if frozen is None:
            raise ValidationError("result_not_in_frozen_submissions")
        question = session.scalar(
            select(AssignmentQuestionRecord).where(
                AssignmentQuestionRecord.id == grade_result.question_id,
                AssignmentQuestionRecord.assignment_id == run.assignment_id,
                AssignmentQuestionRecord.q_id == grade_result.q_id,
            )
        )
        if question is None:
            raise ValidationError("result_question_not_in_assignment")
        if (
            not math.isfinite(grade_result.ai_max_score)
            or grade_result.ai_max_score <= 0
            or not math.isclose(
                grade_result.ai_max_score,
                question.max_score,
                rel_tol=1e-9,
                abs_tol=1e-9,
            )
        ):
            raise ValidationError("result_max_score_mismatch")
        if grade_result.ai_score is not None and (
            not math.isfinite(grade_result.ai_score)
            or grade_result.ai_score < 0
            or grade_result.ai_score > question.max_score
        ):
            raise ValidationError("result_score_out_of_range")
        if (
            grade_result.result_status == education.GradeResultStatus.FAILED.value
            and grade_result.ai_score is not None
        ):
            raise ValidationError("failed_result_must_not_have_score")
        if (
            grade_result.result_status == education.GradeResultStatus.GRADED.value
            and grade_result.ai_score is None and inherited_review is None
        ):
            raise ValidationError("graded_result_requires_score")
        if (
            grade_result.result_status == education.GradeResultStatus.NEEDS_REVIEW.value
            and grade_result.ai_score is None and inherited_review is None
        ):
            raise ValidationError("soft_review_result_requires_score")
        existing = session.scalar(
            select(GradeResultRecord).where(
                GradeResultRecord.grading_run_id == run_id,
                GradeResultRecord.submission_revision_id == grade_result.submission_revision_id,
                GradeResultRecord.question_id == grade_result.question_id,
            )
        )
        if existing is not None:
            raise VersionConflict("result_already_written")
        record = GradeResultRecord(
            id=_new_result_id(),
            grading_run_id=run_id,
            submission_revision_id=grade_result.submission_revision_id,
            question_id=grade_result.question_id,
            student_id=grade_result.student_id,
            q_id=grade_result.q_id,
            ai_score=grade_result.ai_score,
            ai_max_score=grade_result.ai_max_score,
            ai_comment=grade_result.ai_comment,
            ai_steps=list(grade_result.ai_steps or []),
            ai_confidence=grade_result.ai_confidence,
            ai_expert_results=list(grade_result.ai_expert_results or []),
            ai_synthesis_method=grade_result.ai_synthesis_method,
            requires_review=grade_result.requires_review,
            review_reasons=list(grade_result.review_reasons or []),
            initial_requires_review=grade_result.initial_requires_review,
            initial_review_reasons=list(
                grade_result.initial_review_reasons or []
            ),
            result_status=grade_result.result_status,
            created_at=now,
            updated_at=now,
        )
        session.add(record)
        session.flush()
        if inherited_review is not None:
            score = inherited_review["new_score"]
            if not math.isfinite(score) or not 0 <= score <= record.ai_max_score:
                raise ValidationError("review_score_out_of_range")
            _apply_teacher_review_state(record, score, inherited_review.get("confirmed"))
            session.add(TeacherReviewRecord(
                id=_new_review_id(), grade_result_id=record.id, teacher_id=run.teacher_id,
                previous_score=record.ai_score, previous_comment=record.ai_comment,
                new_score=score, new_comment=inherited_review.get("new_comment", ""),
                comment=inherited_review.get("new_comment", ""),
                confirmed=bool(inherited_review.get("confirmed")), review_sequence=1, created_at=now,
            ))
            session.flush()
        if checkpoint_event is not None:
            message, payload = checkpoint_event
            next_seq = (session.scalar(
                select(func.max(GradingRunEventRecord.sequence)).where(
                    GradingRunEventRecord.grading_run_id == run_id
                )
            ) or 0) + 1
            session.add(GradingRunEventRecord(
                id=_new_event_id(), grading_run_id=run_id, sequence=next_seq,
                level="info", message=message, payload=payload, created_at=now,
            ))
            session.flush()
        return _result_to_dto(record)


def _missing_result_records(session, run, records):
    """Project only holes in the run's frozen matrix; reads do not persist them."""
    revision_ids, question_ids = _result_matrix_axes(session, run)
    present = {(row.submission_revision_id, row.question_id) for row in records}
    frozen = session.scalars(select(GradingRunSubmissionRecord).where(
        GradingRunSubmissionRecord.grading_run_id == run.id)).all()
    questions = session.scalars(select(AssignmentQuestionRecord).where(
        AssignmentQuestionRecord.id.in_(question_ids))).all()
    from backend.db.workflow_repository import GradingRunSetupRecord
    setup = session.get(GradingRunSetupRecord, run.id)
    maxima = {item["id"]: item.get("max_score", 10) for item in (setup.input_manifest or {}).get("questions", [])
              if isinstance(item, dict) and item.get("id")} if setup else {}
    return [GradeResultRecord(id="", grading_run_id=run.id, submission_revision_id=revision.submission_revision_id,
        question_id=question.id, student_id=revision.student_id, q_id=question.q_id,
        ai_score=None, ai_max_score=maxima.get(question.id, question.max_score), ai_synthesis_method="all_failed",
        requires_review=True, review_reasons=["missing_correction"], initial_requires_review=True,
        initial_review_reasons=["missing_correction"], result_status="failed",
        created_at=run.created_at, updated_at=run.completed_at or run.created_at)
        for revision in frozen if revision.submission_revision_id in revision_ids
        for question in questions if (revision.submission_revision_id, question.id) not in present]


def list_results_for_run(run_id: str, *, include_missing: bool = False) -> list[education.GradeResultDTO]:
    with session_scope() as session:
        if _active_assignment_for_run(session, run_id) is None:
            raise NotFound("grading_run")
        records = session.scalars(
            select(GradeResultRecord)
            .where(GradeResultRecord.grading_run_id == run_id)
            .order_by(GradeResultRecord.student_id, GradeResultRecord.q_id)
        ).all()
        reviews = _latest_reviews_by_result(session, [r.id for r in records])
        if include_missing:
            records = [*records, *_missing_result_records(session, session.get(GradingRunRecord, run_id), records)]
        return [_result_to_dto(r, reviews.get(r.id)) for r in records]


def assignment_result_run_id(assignment_id: str, *, teacher_id: str | None = None,
                             released_only: bool = False) -> str | None:
    """Use the selected generation. Only legacy assignments can fall back to history."""
    from backend.db.workflow_repository import AssignmentWorkflowRecord as Workflow

    run = GradingRunRecord
    query = (
        select(run.id)
        .join(AssignmentRecord, AssignmentRecord.id == run.assignment_id)
        .outerjoin(Workflow, Workflow.assignment_id == run.assignment_id)
        .where(
            run.assignment_id == assignment_id,
            run.teacher_id == AssignmentRecord.teacher_id,
            AssignmentRecord.deletion_requested_at.is_(None),
            Workflow.assignment_id.is_(None) | (Workflow.owner_id == run.teacher_id),
            Workflow.assignment_id.is_(None) | (Workflow.grading_job_id == run.id)
            | (Workflow.grading_job_id.is_(None) & Workflow.presentation_status.in_(
                education.LEGACY_GRADING_RESULT_STATUSES)),
        )
    )
    if teacher_id is not None:
        query = query.where(run.teacher_id == teacher_id)
    if released_only:
        query = query.where(run.released_at.is_not(None)).order_by(run.released_at.desc())
    with session_scope() as session:
        return session.scalar(query.order_by(run.created_at.desc(), run.id.desc()).limit(1))


def collection_results(session, runs, question_ids, *, review_ids=None):
    """Project authorized personal runs in one pass, preserving missing-score reviews."""
    grouped = {run.id: [] for run in runs}
    if not grouped:
        return grouped
    records = session.scalars(select(GradeResultRecord)
        .where(GradeResultRecord.grading_run_id.in_(grouped.keys()))
        .order_by(GradeResultRecord.q_id)).all()
    for row in records:
        grouped[row.grading_run_id].append(row)
    if review_ids is None:
        reviews = _latest_reviews_by_result(session, [row.id for row in records])
    else:
        # A downloaded report must use the decisions that existed when it was generated.
        reviews = {r.grade_result_id: r for r in session.scalars(
            select(TeacherReviewRecord).where(TeacherReviewRecord.id.in_(review_ids)))}
    for run in runs:
        rows = grouped[run.id]
        if question_ids.difference(row.question_id for row in rows):
            rows.extend(_missing_result_records(session, run, rows))
        grouped[run.id] = [_result_to_dto(row, reviews.get(row.id)) for row in rows
                           if row.student_id == run.collection_student]
    return grouped


def list_results_for_review(assignment_id: str) -> list[education.GradeResultDTO]:
    """Only the current generation contributes to the review queue."""
    run_id = assignment_result_run_id(assignment_id)
    if run_id is None:
        return []
    with session_scope() as session:
        records = session.scalars(
            select(GradeResultRecord)
            .join(GradingRunRecord, GradingRunRecord.id == GradeResultRecord.grading_run_id)
            .join(
                AssignmentRecord,
                (AssignmentRecord.id == GradingRunRecord.assignment_id)
                & (AssignmentRecord.teacher_id == GradingRunRecord.teacher_id),
            )
            .where(
                GradingRunRecord.assignment_id == assignment_id,
                GradingRunRecord.id == run_id,
                AssignmentRecord.deletion_requested_at.is_(None),
                GradeResultRecord.result_status.in_(
                    education.REVIEW_QUEUE_RESULT_STATUSES
                ),
            )
            .order_by(GradeResultRecord.created_at)
        ).all()
        reviews = _latest_reviews_by_result(session, [r.id for r in records])
        results = [_result_to_dto(r, reviews.get(r.id)) for r in records]
        return [result for result in results if result.result_status in education.REVIEW_QUEUE_RESULT_STATUSES]


def _review_to_dto(record: TeacherReviewRecord) -> education.TeacherReviewDTO:
    return education.TeacherReviewDTO(
        id=record.id,
        grade_result_id=record.grade_result_id,
        teacher_id=record.teacher_id,
        previous_score=record.previous_score,
        previous_comment=record.previous_comment,
        new_score=record.new_score,
        new_comment=record.new_comment,
        comment=record.comment,
        confirmed=record.confirmed,
        created_at=record.created_at,
    )


def _latest_reviews_by_result(session, result_ids: list[str]) -> dict[str, TeacherReviewRecord]:
    if not result_ids:
        return {}
    records = session.scalars(
        select(TeacherReviewRecord)
        .where(TeacherReviewRecord.grade_result_id.in_(result_ids))
        .order_by(
            TeacherReviewRecord.review_sequence,
            TeacherReviewRecord.created_at,
            TeacherReviewRecord.id,
        )
    ).all()
    return {record.grade_result_id: record for record in records}


def _result_to_dto(record: GradeResultRecord,
                   review: TeacherReviewRecord | None = None) -> education.GradeResultDTO:
    from backend.services.grading_scores import round_ai_score

    ai_score = round_ai_score(record.ai_score, record.ai_max_score, record.ai_steps)
    review_dto = _review_to_dto(review) if review is not None else None
    # Keep stored votes intact. The obsolete source-only flag no longer
    # makes a valid result pending in the current review policy.
    retired = "programming_ai_only"
    reasons = [reason for reason in record.review_reasons or [] if reason != retired]
    initial_reasons = [reason for reason in record.initial_review_reasons or [] if reason != retired]
    retired_only = (ai_score is not None and retired in (record.review_reasons or [])
                    and not reasons and record.result_status == education.GradeResultStatus.NEEDS_REVIEW.value)
    retired_initial = retired in (record.initial_review_reasons or []) and not initial_reasons
    return education.GradeResultDTO(
        id=record.id,
        grading_run_id=record.grading_run_id,
        submission_revision_id=record.submission_revision_id,
        question_id=record.question_id,
        student_id=record.student_id,
        q_id=record.q_id,
        ai_score=ai_score,
        ai_max_score=record.ai_max_score,
        ai_comment=record.ai_comment or "",
        ai_steps=list(record.ai_steps or []),
        ai_confidence=record.ai_confidence,
        ai_expert_results=list(record.ai_expert_results or []),
        ai_synthesis_method=record.ai_synthesis_method,
        requires_review=record.requires_review and not retired_only,
        review_reasons=reasons,
        initial_requires_review=record.initial_requires_review and not retired_initial,
        initial_review_reasons=initial_reasons,
        result_status=education.GradeResultStatus.GRADED.value if retired_only else record.result_status,
        effective_score=review.new_score if review is not None else ai_score,
        effective_comment=review.new_comment if review is not None else (record.ai_comment or ""),
        teacher_review=review_dto.model_dump() if review_dto is not None else None,
        created_at=record.created_at,
        updated_at=record.updated_at,
    )


# ─── teacher review + release ─────────────────────────────────────────────────


def add_teacher_review(
    grade_result_id: str,
    *,
    teacher_id: str,
    new_score: float,
    new_comment: str = "",
    confirm: bool = True,
) -> education.TeacherReviewDTO:
    """Record a teacher adjustment without changing the immutable AI original."""
    with session_scope() as session:
        return _add_teacher_review_in_session(
            session, grade_result_id, teacher_id=teacher_id,
            new_score=new_score, new_comment=new_comment, confirm=confirm,
        )


def _validate_review_score(score: float, maximum: float) -> None:
    if not math.isfinite(score) or not 0 <= score <= maximum:
        raise ValidationError("review_score_out_of_range")


def _add_teacher_review_in_session(
    session,
    grade_result_id: str,
    *,
    teacher_id: str,
    new_score: float,
    new_comment: str = "",
    confirm: bool = True,
) -> education.TeacherReviewDTO:
    result = session.get(GradeResultRecord, grade_result_id)
    if result is None:
        raise NotFound("grade_result")
    run = session.scalar(
        select(GradingRunRecord)
        .where(GradingRunRecord.id == result.grading_run_id)
        .with_for_update()
    )
    if run is None or run.teacher_id != teacher_id:
        raise NotFound("grade_result")
    if (
        _active_assignment_for_result(
            session, grade_result_id, actor_id=teacher_id, lock=True
        )
        is None
    ):
        raise NotFound("grade_result")
    if run.status not in (
        education.GradingRunStatus.COMPLETED.value,
        education.GradingRunStatus.PARTIAL_FAILED.value,
    ):
        raise InvalidTransition("run_not_reviewable")
    if run.released_at is not None:
        raise InvalidTransition("released_run_is_immutable")
    _validate_review_score(new_score, result.ai_max_score)
    # The run-row lock serializes reviews for every result in this run and
    # release. Capture wall-clock metadata only after acquiring that lock;
    # the per-result sequence below, not the clock, determines recency.
    now = time.time()
    previous_review = session.scalar(
        select(TeacherReviewRecord)
        .where(TeacherReviewRecord.grade_result_id == grade_result_id)
        .order_by(
            TeacherReviewRecord.review_sequence.desc(),
            TeacherReviewRecord.created_at.desc(),
            TeacherReviewRecord.id.desc(),
        )
        .limit(1)
    )
    review_sequence = session.scalar(
        select(func.coalesce(func.max(TeacherReviewRecord.review_sequence), 0) + 1)
        .where(TeacherReviewRecord.grade_result_id == grade_result_id)
    )
    assert review_sequence is not None
    previous_score = previous_review.new_score if previous_review else result.ai_score
    previous_comment = previous_review.new_comment if previous_review else result.ai_comment
    review = TeacherReviewRecord(
        id=_new_review_id(),
        grade_result_id=grade_result_id,
        teacher_id=teacher_id,
        previous_score=previous_score,
        previous_comment=previous_comment,
        new_score=new_score,
        new_comment=new_comment,
        comment=new_comment,
        confirmed=confirm,
        review_sequence=review_sequence,
        created_at=now,
    )
    session.add(review)
    _apply_teacher_review_state(result, new_score, confirm)
    result.updated_at = now
    session.flush()
    return _review_to_dto(review)


def latest_teacher_review(grade_result_id: str) -> education.TeacherReviewDTO | None:
    with session_scope() as session:
        if _active_assignment_for_result(session, grade_result_id) is None:
            return None
        record = session.scalar(
            select(TeacherReviewRecord)
            .where(TeacherReviewRecord.grade_result_id == grade_result_id)
            .order_by(
                TeacherReviewRecord.review_sequence.desc(),
                TeacherReviewRecord.created_at.desc(),
                TeacherReviewRecord.id.desc(),
            )
            .limit(1)
        )
        if record is None:
            return None
        return _review_to_dto(record)


def has_review_queue_items(run_id: str) -> bool:
    """Return whether this run still has hard failures or soft review signals."""
    with session_scope() as session:
        if _active_assignment_for_run(session, run_id) is None:
            return False
        return session.scalar(
            select(func.count()).select_from(GradeResultRecord).where(
                GradeResultRecord.grading_run_id == run_id,
                GradeResultRecord.result_status.in_(
                    education.REVIEW_QUEUE_RESULT_STATUSES
                ),
            )
        ) > 0


def has_unresolved_failures(run_id: str) -> bool:
    """Return whether this run contains a release-blocking hard failure."""
    with session_scope() as session:
        if _active_assignment_for_run(session, run_id) is None:
            return False
        return session.scalar(
            select(func.count()).select_from(GradeResultRecord).where(
                GradeResultRecord.grading_run_id == run_id,
                GradeResultRecord.result_status.in_(
                    education.NON_SCOREABLE_RESULT_STATUSES
                ),
            )
        ) > 0


def _ensure_releasable_scores(session, run_id: str) -> None:
    """Check the latest teacher decisions under the same run lock as publication."""
    rows = session.scalars(select(GradeResultRecord).where(GradeResultRecord.grading_run_id == run_id)).all()
    reviews = _latest_reviews_by_result(session, [row.id for row in rows])
    for row in rows:
        if row.result_status in education.NON_SCOREABLE_RESULT_STATUSES:
            raise ResultNotReleasable("unresolved_failures")
        review = reviews.get(row.id)
        effective = review.new_score if review else row.ai_score
        if effective is None or not math.isfinite(effective) or not 0 <= effective <= row.ai_max_score:
            raise ResultNotReleasable("missing_or_invalid_score")
        reason = result_score_review_reason(row)
        if reason and (review is None or not teacher_resolved_review(
            reason, row.ai_score, review.new_score, row.ai_max_score, review.confirmed, row.ai_steps, saved=True,
        )):
            raise ResultNotReleasable("math_review_required" if reason == "math_method_review_incomplete"
                                     else "programming_review_required")


def release(run_id: str, *, teacher_id: str) -> education.GradingRunDTO:
    """Mark a completed run released so students see results.

    Invalid scores and unresolved required score reviews block release.
    Other scored advisories keep their AI default. The release is a single
    conditional UPDATE that requires a terminal status AND no prior release; it
    stamps ``released_at`` so the student read model can gate visibility on it.
    """
    now = time.time()
    with session_scope() as session:
        if session.bind.dialect.name == "sqlite":
            # SQLite ignores FOR UPDATE. Take the same writer gate as report generation
            # before deciding whether the teacher has resolved provisional scores.
            session.execute(update(GradingRunRecord).where(
                GradingRunRecord.id == run_id, GradingRunRecord.teacher_id == teacher_id,
            ).values(created_at=GradingRunRecord.created_at))
        # Serialize release against teacher-review inserts.  Without this row
        # lock, PostgreSQL could let a review transaction pass the
        # ``released_at`` check and commit immediately after release.
        run = session.scalar(
            select(GradingRunRecord)
            .where(GradingRunRecord.id == run_id)
            .with_for_update()
        )
        if run is None or run.teacher_id != teacher_id:
            raise NotFound("grading_run")
        if (
            _active_assignment_for_run(
                session, run_id, actor_id=teacher_id, lock=True
            )
            is None
        ):
            raise NotFound("grading_run")
        if run.status not in (education.GradingRunStatus.COMPLETED.value,
                              education.GradingRunStatus.PARTIAL_FAILED.value):
            raise InvalidTransition("run_not_complete")
        _ensure_releasable_scores(session, run_id)
        revision_ids, question_ids = _result_matrix_axes(session, run)
        actual_pairs = {
            (revision_id, question_id)
            for revision_id, question_id in session.execute(
                select(
                    GradeResultRecord.submission_revision_id,
                    GradeResultRecord.question_id,
                ).where(GradeResultRecord.grading_run_id == run_id)
            ).all()
        }
        expected_pairs = {
            (revision_id, question_id)
            for revision_id in revision_ids
            for question_id in question_ids
        }
        if not question_ids or actual_pairs != expected_pairs:
            raise ResultNotReleasable(
                "The grading result matrix is incomplete.",
                code="incomplete_result_matrix",
            )
        unresolved = exists(select(GradeResultRecord.id).where(
            GradeResultRecord.grading_run_id == run_id,
            GradeResultRecord.result_status.in_(education.NON_SCOREABLE_RESULT_STATUSES),
        ))
        result = session.execute(
            update(GradingRunRecord)
            .where(
                GradingRunRecord.id == run_id,
                GradingRunRecord.teacher_id == teacher_id,
                GradingRunRecord.status.in_([
                    education.GradingRunStatus.COMPLETED.value,
                    education.GradingRunStatus.PARTIAL_FAILED.value,
                ]),
                GradingRunRecord.released_at.is_(None),
                ~unresolved,
            )
            .values(released_at=now)
        )
        if result.rowcount != 1:
            existing = session.get(GradingRunRecord, run_id)
            assert existing is not None
            if existing.released_at is not None:
                # Idempotent re-release: no error, just return current state.
                return _run_to_dto(existing)
            if session.scalar(select(unresolved)):
                raise ResultNotReleasable("unresolved_failures")
            raise InvalidTransition("run_not_releasable")
        record = session.get(GradingRunRecord, run_id)
        assert record is not None
        return _run_to_dto(record)


def is_released(run_id: str) -> bool:
    with session_scope() as session:
        record = session.scalar(
            select(GradingRunRecord)
            .join(
                AssignmentRecord,
                (AssignmentRecord.id == GradingRunRecord.assignment_id)
                & (AssignmentRecord.teacher_id == GradingRunRecord.teacher_id),
            )
            .where(
                GradingRunRecord.id == run_id,
                AssignmentRecord.deletion_requested_at.is_(None),
            )
        )
        return record is not None and record.released_at is not None
