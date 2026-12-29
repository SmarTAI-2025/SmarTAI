"""Persistent presentation-workflow metadata over the normalized domain.

The Figma application speaks in terms of a teacher-facing ``Task``.  The
normalized backend deliberately has no Task aggregate: an assignment,
questions, submissions, grading runs, results, and reviews are their own rows.
This module stores only the small amount of presentation state that cannot be
derived from those rows (semester, active operation, review/display metadata,
and immutable grading-setup snapshots).

Core education data must never be copied into these JSON columns.  Temporary
operation payloads are bounded staging data and may be discarded after their
TTL; they are not a source of truth for confirmed questions or submissions.
"""
from __future__ import annotations

import json
import time
import uuid
from typing import Any, Callable, Iterable

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    and_,
    case,
    delete,
    func,
    or_,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, aliased, mapped_column

from backend.db.base import Base
from backend.db.execution_admission import BULK_WORKLOAD_TYPES, QUESTION_STEM_SAVE_OPERATION, WORKLOAD_TYPES
# Import the normalized records before configuring string-based foreign keys.
from backend.db.models import (  # noqa: F401
    AssignmentRecord,
    GradeResultRecord,
    GradingRunRecord,
    StoredFileRecord,
    SubmissionAnswerRecord,
    SubmissionRecord,
    SubmissionRevisionRecord,
)
from backend.db.session import DeadlineLockBusy, deadline_sweep_session, session_scope
from backend.domain import education
from backend.domain.errors import (
    SUBMISSION_RESULT_SAVE_ERRORS,
    InvalidTransition,
    LeaseLost,
    NotFound,
    ResultNotReleasable,
    ValidationError,
    VersionConflict,
)
from backend.domain.source_storage import (
    DELAYED_SOURCE_OPERATION_TYPES,
    SOURCE_RESERVATION_CLEANUP_OPERATION,
    TASK_DELETE_OPERATION,
)


MAX_OPERATION_PAYLOAD_BYTES = 4 * 1024 * 1024
MAX_OPERATION_PROGRESS_BYTES = 64 * 1024
MAX_OPERATION_CHECKPOINT_BYTES = 512 * 1024
MAX_OPERATION_TERMINAL_SUMMARY_BYTES = 16 * 1024
MAX_OPERATION_ARTIFACT_REFS = 2048
MAX_OPERATION_ARTIFACT_REF_LENGTH = 64
MAX_OPERATION_ARTIFACT_REFS_BYTES = 128 * 1024
MAX_OPERATION_CLAIM_BATCH = 100
MAX_LEASE_OWNER_LENGTH = 128
MAX_LEASE_TOKEN_LENGTH = 64

_OPERATIONS_ALLOWED_DURING_TASK_DELETION = (
    TASK_DELETE_OPERATION,
    SOURCE_RESERVATION_CLEANUP_OPERATION,
)


def _validate_json_object(
    value: Any,
    *,
    field: str,
    max_bytes: int,
) -> dict:
    if not isinstance(value, dict):
        raise ValidationError(
            f"Operation {field} must be a JSON object.",
            code=f"invalid_operation_{field}",
        )
    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValidationError(
            f"Operation {field} must contain finite JSON values.",
            code=f"invalid_operation_{field}",
        ) from exc
    if len(encoded) > max_bytes:
        raise ValidationError(
            f"Operation {field} exceeds its storage limit.",
            code=f"operation_{field}_too_large",
        )
    return value


def _validate_checkpoint_stage(value: Any) -> str | None:
    if value is not None and (not isinstance(value, str) or len(value) > 64):
        raise ValidationError(
            "Checkpoint stage must be null or a string of at most 64 characters.",
            code="invalid_checkpoint_stage",
        )
    return value


def _validate_artifact_refs(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise ValidationError(
            "Operation artifact references must be a list.",
            code="invalid_operation_artifact_refs",
        )
    if len(value) > MAX_OPERATION_ARTIFACT_REFS:
        raise ValidationError(
            "Operation artifact references exceed their storage limit.",
            code="operation_artifact_refs_too_large",
        )
    refs: list[str] = []
    seen: set[str] = set()
    for item in value:
        if (
            not isinstance(item, str)
            or not item
            or len(item) > MAX_OPERATION_ARTIFACT_REF_LENGTH
        ):
            raise ValidationError(
                "Operation artifact references must contain stable file IDs.",
                code="invalid_operation_artifact_refs",
            )
        if item not in seen:
            refs.append(item)
            seen.add(item)
    encoded = json.dumps(refs, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_OPERATION_ARTIFACT_REFS_BYTES:
        raise ValidationError(
            "Operation artifact references exceed their storage limit.",
            code="operation_artifact_refs_too_large",
        )
    return refs


class AssignmentWorkflowRecord(Base):
    __tablename__ = "assignment_workflows"
    __table_args__ = (
        CheckConstraint(
            "source_lifecycle_epoch >= 0",
            name="ck_assignment_workflows_source_lifecycle_epoch_nonnegative",
        ),
    )

    assignment_id: Mapped[str] = mapped_column(
        ForeignKey("assignments.id", ondelete="CASCADE"), primary_key=True
    )
    owner_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    semester_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    presentation_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="draft", index=True
    )
    workflow_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    active_operation: Mapped[str | None] = mapped_column(String(64), nullable=True)
    active_job_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    extract_job_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    parse_job_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    grading_job_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_failed_job_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    question_group_id: Mapped[str | None] = mapped_column(String(64), index=True)
    problem_file_name: Mapped[str | None] = mapped_column(String(512), nullable=True)
    submission_file_name: Mapped[str | None] = mapped_column(String(512), nullable=True)
    pending_submission_file_name: Mapped[str | None] = mapped_column(String(512), nullable=True)
    submission_identity_mode: Mapped[str] = mapped_column(
        String(32), nullable=False, default="filename"
    )
    submission_roster_name: Mapped[str | None] = mapped_column(String(512), nullable=True)
    question_recognition_provider_id: Mapped[str | None] = mapped_column(
        String(240), nullable=True
    )
    submission_recognition_provider_id: Mapped[str | None] = mapped_column(
        String(240), nullable=True
    )
    reference_file_name: Mapped[str | None] = mapped_column(String(512), nullable=True)
    test_cases_file_name: Mapped[str | None] = mapped_column(String(512), nullable=True)
    grading_setup: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Captured once on first question-upload entry (or simple Demo start).
    initial_content_language: Mapped[str | None] = mapped_column(String(2), nullable=True)
    grading_setup_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    grading_setup_updated_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    final_result_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    final_result_updated_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Monotonic fence shared by raw-source reservations/publication and final
    # result cleanup. Finalization advances it before taking its source
    # snapshot, so a pre-finalization upload cannot publish late and escape the
    # cleanup manifest.
    source_lifecycle_epoch: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    analysis_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="not_generated"
    )
    # Last generated report version; retain across edits/deletion so numbers
    # are never reused after a report has actually been generated.
    analysis_result_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    analysis_generated_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    analysis_error_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    updated_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)


class PreparedQuestionGroup(Base):
    __tablename__ = "prepared_question_groups"
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    locked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class QuestionOriginalLink(Base):
    """Per-task authorization for a specific prepared original. Bytes stay in stored_files."""

    __tablename__ = "question_original_links"
    assignment_id: Mapped[str] = mapped_column(ForeignKey("assignments.id", ondelete="CASCADE"), primary_key=True)
    position: Mapped[int] = mapped_column(Integer, primary_key=True)
    library_material_id: Mapped[str | None] = mapped_column(String(64))
    role: Mapped[str] = mapped_column(String(32))
    file_id: Mapped[str | None] = mapped_column(ForeignKey("stored_files.id", ondelete="SET NULL"), index=True)
    source_id: Mapped[str | None] = mapped_column(String(64))
    display_name: Mapped[str] = mapped_column(String(512))
    unavailable_reason: Mapped[str | None] = mapped_column(String(64))


class TaskCreateIdempotencyRecord(Base):
    """Maps a caller key to the normalized assignment created for it."""

    __tablename__ = "task_create_idempotency"
    __table_args__ = (
        UniqueConstraint(
            "owner_id", "idempotency_key",
            name="uq_task_create_idempotency_owner_key",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    idempotency_key: Mapped[str] = mapped_column(String(160), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    assignment_id: Mapped[str] = mapped_column(
        ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)


class GradingRequestRecord(Base):
    """One explicit grading intent, including requests joining an active run."""

    __tablename__ = "grading_requests"
    assignment_id: Mapped[str] = mapped_column(
        ForeignKey("assignments.id", ondelete="CASCADE"), primary_key=True
    )
    owner_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    request_id: Mapped[str] = mapped_column(String(160), primary_key=True)
    workflow_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    run_id: Mapped[str] = mapped_column(
        ForeignKey("grading_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)


class WorkflowOperationRecord(Base):
    """Durable, bounded state for extraction/import/generation operations."""

    __tablename__ = "workflow_operations"
    __table_args__ = (
        UniqueConstraint(
            "assignment_id", "operation_type", "input_hash",
            name="uq_workflow_operations_assignment_type_hash",
        ),
        Index("ix_workflow_operations_assignment_status", "assignment_id", "status"),
        Index("ix_workflow_operations_claimable", "status", "lease_expires_at"),
        CheckConstraint(
            "checkpoint_revision >= 0",
            name="ck_workflow_operations_checkpoint_revision_nonnegative",
        ),
        CheckConstraint(
            "(lease_owner IS NULL AND lease_token IS NULL"
            " AND lease_expires_at IS NULL AND lease_heartbeat_at IS NULL)"
            " OR (lease_owner IS NOT NULL AND lease_token IS NOT NULL"
            " AND lease_expires_at IS NOT NULL AND lease_heartbeat_at IS NOT NULL)",
            name="ck_workflow_operations_lease_consistency",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    assignment_id: Mapped[str] = mapped_column(
        ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    owner_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    operation_type: Mapped[str] = mapped_column(String(64), nullable=False)
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    progress: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # Temporary source descriptors/candidates only. Confirmed data is written
    # to assignment_questions/submission_* and then removed from this payload.
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    checkpoint_revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0
    )
    checkpoint_stage: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )
    checkpoint: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    artifact_refs: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list
    )
    terminal_summary: Mapped[dict | None] = mapped_column(
        JSON(none_as_null=True), nullable=True
    )
    error_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    updated_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    completed_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    expires_at: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    # Operation lease fencing. Only the worker holding the current
    # (lease_owner, lease_token) with a live lease_expires_at may heartbeat,
    # checkpoint, write terminal state, or release. lease_token is random and
    # rotates on every claim/reclaim, so a fenced worker's old token is
    # rejected by predicate. owner/token are null together; an active lease
    # always has an expiry.
    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_expires_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    lease_heartbeat_at: Mapped[float | None] = mapped_column(Float, nullable=True)


class AssignmentStudentPresentationRecord(Base):
    __tablename__ = "assignment_student_presentations"
    __table_args__ = (
        UniqueConstraint(
            "assignment_id", "student_id",
            name="uq_assignment_student_presentations_assignment_student",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    assignment_id: Mapped[str] = mapped_column(
        ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Task-local identity; legacy online submissions may still use a user ID.
    # Ownership/lifecycle are enforced by the assignment and revision FKs.
    student_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    source_id: Mapped[str | None] = mapped_column(
        ForeignKey("workflow_source_items.id", ondelete="SET NULL"),
        nullable=True,
        unique=True,
        index=True,
    )
    display_student_id: Mapped[str] = mapped_column(String(160), nullable=False)
    display_name: Mapped[str] = mapped_column(String(160), nullable=False)
    source_filename: Mapped[str | None] = mapped_column(String(512), nullable=True)
    identity_match_method: Mapped[str | None] = mapped_column(String(32), nullable=True)
    identity_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="needs_review"
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True
    )
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    updated_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)


class SubmissionAnswerPresentationRecord(Base):
    __tablename__ = "submission_answer_presentations"

    answer_id: Mapped[str] = mapped_column(
        ForeignKey("submission_answers.id", ondelete="CASCADE"), primary_key=True
    )
    review_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="pending"
    )
    updated_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)


class GradingRunSetupRecord(Base):
    """Immutable teacher-approved setup frozen when a run is created."""

    __tablename__ = "grading_run_setups"

    grading_run_id: Mapped[str] = mapped_column(
        ForeignKey("grading_runs.id", ondelete="CASCADE"), primary_key=True
    )
    assignment_id: Mapped[str] = mapped_column(
        ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    owner_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    setup: Mapped[dict] = mapped_column(JSON, nullable=False)
    input_manifest: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)


class ResultArtifactManifestRecord(Base):
    """Metadata for deterministic artifacts; bytes are rebuilt from results."""

    __tablename__ = "result_artifact_manifests"
    __table_args__ = (
        UniqueConstraint(
            "assignment_id", "result_version",
            name="uq_result_artifact_manifests_assignment_version",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    assignment_id: Mapped[str] = mapped_column(
        ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    grading_run_id: Mapped[str] = mapped_column(
        ForeignKey("grading_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    owner_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    result_version: Mapped[int] = mapped_column(Integer, nullable=False)
    result_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    manifest: Mapped[dict] = mapped_column(JSON, nullable=False)
    generated_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _new_lease_token() -> str:
    return uuid.uuid4().hex


def _validate_worker_id(worker_id: str) -> str:
    if (
        not isinstance(worker_id, str)
        or not worker_id
        or len(worker_id) > MAX_LEASE_OWNER_LENGTH
    ):
        raise ValidationError(
            "Worker ID must be a non-empty string of at most "
            f"{MAX_LEASE_OWNER_LENGTH} characters.",
            code="invalid_worker_id",
        )
    return worker_id


def _validate_lease_token(lease_token: str | None) -> str | None:
    if lease_token is None:
        return None
    if (
        not isinstance(lease_token, str)
        or not lease_token
        or len(lease_token) > MAX_LEASE_TOKEN_LENGTH
    ):
        raise ValidationError(
            "Lease token must be a non-empty string of at most "
            f"{MAX_LEASE_TOKEN_LENGTH} characters.",
            code="invalid_lease_token",
        )
    return lease_token


def _lease_write_predicate(expected_lease_token: str | None, now: float):
    if expected_lease_token is None:
        # Legacy non-worker writes are allowed only on rows with no active
        # lease; a live lease fences any writer that cannot present its token.
        return WorkflowOperationRecord.lease_owner.is_(None)
    return and_(
        WorkflowOperationRecord.lease_token == expected_lease_token,
        WorkflowOperationRecord.lease_expires_at >= now,
    )


def _lease_allows_write(
    record: WorkflowOperationRecord,
    expected_lease_token: str | None,
    now: float,
) -> bool:
    if expected_lease_token is None:
        return record.lease_owner is None
    return (
        record.lease_token == expected_lease_token
        and record.lease_expires_at is not None
        and record.lease_expires_at >= now
    )


def get_create_idempotency(
    *, owner_id: str, idempotency_key: str
) -> TaskCreateIdempotencyRecord | None:
    with session_scope() as session:
        row = session.scalar(
            select(TaskCreateIdempotencyRecord).where(
                TaskCreateIdempotencyRecord.owner_id == owner_id,
                TaskCreateIdempotencyRecord.idempotency_key == idempotency_key,
            )
        )
        return _copy_record(row, TaskCreateIdempotencyRecord) if row is not None else None


def save_create_idempotency(
    *, owner_id: str, idempotency_key: str, request_hash: str,
    assignment_id: str,
) -> TaskCreateIdempotencyRecord:
    with session_scope() as session:
        existing = session.scalar(
            select(TaskCreateIdempotencyRecord).where(
                TaskCreateIdempotencyRecord.owner_id == owner_id,
                TaskCreateIdempotencyRecord.idempotency_key == idempotency_key,
            )
        )
        if existing is not None:
            if existing.request_hash != request_hash:
                raise VersionConflict("idempotency_key_reused")
            return _copy_record(existing, TaskCreateIdempotencyRecord)
        row = TaskCreateIdempotencyRecord(
            id=_new_id("idem"), owner_id=owner_id,
            idempotency_key=idempotency_key, request_hash=request_hash,
            assignment_id=assignment_id, created_at=time.time(),
        )
        session.add(row)
        session.flush()
        return _copy_record(row, TaskCreateIdempotencyRecord)


def ensure_workflow(
    *, assignment_id: str, owner_id: str, semester_id: str | None = None
) -> AssignmentWorkflowRecord:
    now = time.time()
    with session_scope() as session:
        row = session.get(AssignmentWorkflowRecord, assignment_id)
        if row is None:
            row = AssignmentWorkflowRecord(
                assignment_id=assignment_id,
                owner_id=owner_id,
                semester_id=semester_id,
                presentation_status="draft",
                workflow_revision=0,
                created_at=now,
                updated_at=now,
            )
            session.add(row)
            session.flush()
        elif row.owner_id != owner_id:
            raise NotFound("workflow")
        return _detach_workflow(row)


def get_workflow(
    assignment_id: str, *, owner_id: str
) -> AssignmentWorkflowRecord:
    with session_scope() as session:
        row = session.scalar(
            select(AssignmentWorkflowRecord).where(
                AssignmentWorkflowRecord.assignment_id == assignment_id,
                AssignmentWorkflowRecord.owner_id == owner_id,
            )
        )
        if row is None:
            raise NotFound("workflow")
        return _detach_workflow(row)


def get_live_workflow(
    assignment_id: str, *, owner_id: str
) -> AssignmentWorkflowRecord:
    """Owner-scoped workflow read that hides a task deletion tombstone."""
    with session_scope() as session:
        row = session.scalar(
            select(AssignmentWorkflowRecord)
            .join(
                AssignmentRecord,
                AssignmentRecord.id == AssignmentWorkflowRecord.assignment_id,
            )
            .where(
                AssignmentWorkflowRecord.assignment_id == assignment_id,
                AssignmentWorkflowRecord.owner_id == owner_id,
                AssignmentRecord.teacher_id == owner_id,
                AssignmentRecord.deletion_requested_at.is_(None),
            )
        )
        if row is None:
            raise NotFound("workflow")
        return _detach_workflow(row)


def lock_workflow_revision(
    session, *, assignment_id: str, owner_id: str, expected_revision: int | None,
) -> AssignmentWorkflowRecord:
    """Fence a mutation in its existing transaction on both SQLite and PostgreSQL."""
    # FOR UPDATE is ignored by SQLite. A revision-matched no-op UPDATE takes
    # its write lock before reading mutable state or writing any child rows.
    # The caller advances the revision on success; rollback releases the
    # claim without consuming a revision if later validation fails.
    claim = update(AssignmentWorkflowRecord).where(
        AssignmentWorkflowRecord.assignment_id == assignment_id,
        AssignmentWorkflowRecord.owner_id == owner_id,
    )
    # Legacy detail requests may omit the version, but still must acquire the
    # same lock before reading a row that another request can edit or retire.
    if expected_revision is not None:
        claim = claim.where(AssignmentWorkflowRecord.workflow_revision == expected_revision)
    claimed = session.execute(claim.values(workflow_revision=AssignmentWorkflowRecord.workflow_revision))
    workflow = session.scalar(select(AssignmentWorkflowRecord).where(
        AssignmentWorkflowRecord.assignment_id == assignment_id,
        AssignmentWorkflowRecord.owner_id == owner_id,
    ))
    if workflow is None:
        raise NotFound("workflow")
    if claimed.rowcount != 1:
        raise VersionConflict("The task changed before editing review rows.", code="stale_revision")
    return workflow


def _lock_live_assignment(
    session, *, assignment_id: str, owner_id: str
) -> AssignmentRecord:
    row = session.scalar(
        select(AssignmentRecord)
        .where(
            AssignmentRecord.id == assignment_id,
            AssignmentRecord.teacher_id == owner_id,
            AssignmentRecord.deletion_requested_at.is_(None),
        )
        .with_for_update()
    )
    if row is None:
        raise NotFound("assignment")
    return row


def list_workflows(owner_id: str) -> list[AssignmentWorkflowRecord]:
    with session_scope() as session:
        rows = session.scalars(
            select(AssignmentWorkflowRecord)
            .where(AssignmentWorkflowRecord.owner_id == owner_id)
            .order_by(AssignmentWorkflowRecord.updated_at.desc())
        ).all()
        return [_detach_workflow(row) for row in rows]


def initialize_content_language(assignment_id: str, *, owner_id: str, language: str) -> str:
    """First writer wins; this default does not mutate inputs or saved grading setup."""
    if language not in {"zh", "en"}:
        raise ValidationError("Invalid content language.", code="invalid_content_language")
    with session_scope() as session:
        # Lock W before A, including repeated initializations and task deletion.
        session.execute(update(AssignmentWorkflowRecord).where(
            AssignmentWorkflowRecord.assignment_id == assignment_id,
            AssignmentWorkflowRecord.owner_id == owner_id,
        ).values(updated_at=AssignmentWorkflowRecord.updated_at))
        _lock_live_assignment(session, assignment_id=assignment_id, owner_id=owner_id)
        row = session.scalar(select(AssignmentWorkflowRecord).where(
            AssignmentWorkflowRecord.assignment_id == assignment_id,
            AssignmentWorkflowRecord.owner_id == owner_id,
        ))
        if row is None:
            raise NotFound("workflow")
        if row.initial_content_language is None:
            row.initial_content_language = language
        return row.initial_content_language


def update_workflow(
    assignment_id: str,
    *,
    owner_id: str,
    expected_revision: int | None = None,
    bump_revision: bool = True,
    **changes: Any,
) -> AssignmentWorkflowRecord:
    allowed = {
        column.name
        for column in AssignmentWorkflowRecord.__table__.columns
        if column.name not in {"assignment_id", "owner_id", "created_at", "workflow_revision"}
    }
    values = {key: value for key, value in changes.items() if key in allowed}
    now = time.time()
    with session_scope() as session:
        if expected_revision is not None:
            atomic_values: dict[str, Any] = {**values, "updated_at": now}
            if bump_revision:
                atomic_values["workflow_revision"] = (
                    AssignmentWorkflowRecord.workflow_revision + 1
                )
            result = session.execute(
                update(AssignmentWorkflowRecord)
                .where(
                    AssignmentWorkflowRecord.assignment_id == assignment_id,
                    AssignmentWorkflowRecord.owner_id == owner_id,
                    AssignmentWorkflowRecord.workflow_revision == expected_revision,
                )
                .values(**atomic_values)
            )
            if result.rowcount != 1:
                exists = session.scalar(
                    select(AssignmentWorkflowRecord.assignment_id).where(
                        AssignmentWorkflowRecord.assignment_id == assignment_id,
                        AssignmentWorkflowRecord.owner_id == owner_id,
                    )
                )
                if exists is None:
                    raise NotFound("workflow")
                raise VersionConflict("workflow_revision_conflict")
            # The UPDATE above owns W. Take live A before commit so every
            # public workflow mutation serializes with task deletion as W -> A.
            _lock_live_assignment(
                session, assignment_id=assignment_id, owner_id=owner_id
            )
            row = session.get(AssignmentWorkflowRecord, assignment_id)
            assert row is not None
            return _detach_workflow(row)

        atomic_values = {**values, "updated_at": now}
        if bump_revision:
            atomic_values["workflow_revision"] = (
                AssignmentWorkflowRecord.workflow_revision + 1
            )
        result = session.execute(
            update(AssignmentWorkflowRecord)
            .where(
                AssignmentWorkflowRecord.assignment_id == assignment_id,
                AssignmentWorkflowRecord.owner_id == owner_id,
            )
            .values(**atomic_values)
        )
        if result.rowcount != 1:
            raise NotFound("workflow")
        _lock_live_assignment(
            session, assignment_id=assignment_id, owner_id=owner_id
        )
        row = session.get(AssignmentWorkflowRecord, assignment_id)
        assert row is not None
        return _detach_workflow(row)


def update_workflow_if_active_job(
    assignment_id: str,
    *,
    owner_id: str,
    active_job_id: str,
    **changes: Any,
) -> AssignmentWorkflowRecord | None:
    """Update a workflow only while it still points at ``active_job_id``.

    Recovery paths use this compare-and-set helper so a late terminal worker
    can never clear a newer operation that was claimed for the same task.
    Recovery metadata does not change the teacher-authored workflow revision.
    """
    allowed = {
        column.name
        for column in AssignmentWorkflowRecord.__table__.columns
        if column.name not in {
            "assignment_id", "owner_id", "created_at", "workflow_revision",
            "active_job_id",
        }
    }
    values = {key: value for key, value in changes.items() if key in allowed}
    now = time.time()
    with session_scope() as session:
        result = session.execute(
            update(AssignmentWorkflowRecord)
            .where(
                AssignmentWorkflowRecord.assignment_id == assignment_id,
                AssignmentWorkflowRecord.owner_id == owner_id,
                AssignmentWorkflowRecord.active_job_id == active_job_id,
            )
            .values(**values, active_job_id=None, updated_at=now)
        )
        if result.rowcount != 1:
            return None
        row = session.get(AssignmentWorkflowRecord, assignment_id)
        assert row is not None
        return _detach_workflow(row)


def bind_existing_active_grading_run(
    assignment_id: str,
    *,
    owner_id: str,
    run_id: str,
) -> AssignmentWorkflowRecord:
    """Repair a legacy active run that committed before its workflow pointer.

    New grading starts bind the run in the creation transaction.  This helper
    exists for rows produced by older code or a deployment interrupted in the
    former two-transaction window.  It never overwrites a different operation.
    """
    now = time.time()
    with session_scope() as session:
        # Grading mutations use G -> W -> A everywhere.  Acquiring W first
        # here could deadlock a grading heartbeat that already owns G.
        run = session.scalar(
            select(GradingRunRecord)
            .where(
                GradingRunRecord.id == run_id,
                GradingRunRecord.assignment_id == assignment_id,
                GradingRunRecord.teacher_id == owner_id,
                GradingRunRecord.status.in_(
                    tuple(education.ACTIVE_GRADING_RUN_STATUSES)
                ),
            )
            .with_for_update()
        )
        if run is None:
            raise NotFound("grading_run")
        workflow = session.scalar(
            select(AssignmentWorkflowRecord)
            .where(
                AssignmentWorkflowRecord.assignment_id == assignment_id,
                AssignmentWorkflowRecord.owner_id == owner_id,
            )
            .with_for_update()
        )
        if workflow is None:
            raise NotFound("workflow")
        _lock_live_assignment(
            session, assignment_id=assignment_id, owner_id=owner_id
        )
        if workflow.grading_job_id not in {None, run_id}:
            raise InvalidTransition(
                "The grading run is not the task's current result generation.",
                code="grading_run_not_current",
            )
        if (
            workflow.active_operation == "grading"
            and workflow.active_job_id == run_id
            and workflow.grading_job_id == run_id
        ):
            return _detach_workflow(workflow)
        claim_id = workflow.active_job_id or ""
        repairable_claim = claim_id.startswith("grading_claim_")
        if (
            workflow.active_operation not in {None, "grading"}
            or (
                workflow.active_job_id not in {None, run_id}
                and not repairable_claim
            )
            or workflow.grading_job_id not in {None, run_id}
        ):
            raise InvalidTransition("workflow_busy", code="workflow_busy")
        workflow.presentation_status = "grading"
        workflow.grading_job_id = run_id
        workflow.active_operation = "grading"
        workflow.active_job_id = run_id
        workflow.last_failed_job_id = None
        workflow.error_code = None
        workflow.updated_at = now
        session.flush()
        return _detach_workflow(workflow)


def supersede_workflow_operation(
    assignment_id: str,
    *,
    owner_id: str,
    operation_id: str,
    expected_attempt: int,
) -> AssignmentWorkflowRecord | None:
    """Stop one active OCR/import operation and release its workflow claim.

    The operation transition and marker cleanup share a transaction.  A late
    worker still holding the old attempt can no longer commit its staged data.
    """
    now = time.time()
    with session_scope() as session:
        stopped = session.execute(
            update(WorkflowOperationRecord)
            .where(
                WorkflowOperationRecord.id == operation_id,
                WorkflowOperationRecord.assignment_id == assignment_id,
                WorkflowOperationRecord.owner_id == owner_id,
                WorkflowOperationRecord.attempt == expected_attempt,
                WorkflowOperationRecord.status.in_(("pending", "running")),
            )
            .values(
                status="error",
                error_code="superseded",
                completed_at=now,
                lease_owner=None,
                lease_token=None,
                lease_expires_at=None,
                lease_heartbeat_at=None,
                updated_at=now,
            )
        )
        if stopped.rowcount != 1:
            return None
        released = session.execute(
            update(AssignmentWorkflowRecord)
            .where(
                AssignmentWorkflowRecord.assignment_id == assignment_id,
                AssignmentWorkflowRecord.owner_id == owner_id,
                AssignmentWorkflowRecord.active_job_id == operation_id,
            )
            .values(
                active_operation=None,
                active_job_id=None,
                error_code=None,
                updated_at=now,
            )
        )
        if released.rowcount != 1:
            return None
        row = session.get(AssignmentWorkflowRecord, assignment_id)
        assert row is not None
        return _detach_workflow(row)


def expire_overdue_operations(operation_types):
    """Expire claimed work, queued continuations and abandoned source preflights."""
    from backend.db.execution_admission import workflow_past_deadline
    from backend.services.workflow_deadlines import BUDGET_TYPES, policy
    op = WorkflowOperationRecord
    now = time.time()
    expired = ((op.operation_type.in_(BUDGET_TYPES.intersection(operation_types)))
               & (op.status.in_(("running", "pending")))
               & workflow_past_deadline(op, now))
    if "question_preparation" in operation_types:
        expired = or_(expired, (op.operation_type.in_(("problem_source", "material_source")))
                      & (op.status == "preparing") & (op.expires_at <= now))
    with session_scope() as session:
        rows = session.execute(select(op.id, op.owner_id, op.attempt, op.operation_type, op.status).join(
            AssignmentRecord, AssignmentRecord.id == op.assignment_id).where(
                expired, AssignmentRecord.deletion_requested_at.is_(None),
            ).order_by(op.created_at).limit(20).with_for_update(of=op, skip_locked=True)).all()
    for row in rows:
        preflight = row.status == "preparing"
        kind = "question_preparation" if preflight else row.operation_type
        try:
            fail_timed_out_operation(row.id, owner_id=row.owner_id, expected_attempt=row.attempt,
                expected_lease_token=None, overdue_only=not preflight, expired_preflight=preflight,
                code=policy(kind)[1] + "_wall_time_limit_reached")
        except (DeadlineLockBusy, NotFound):
            continue  # Retry a busy row next poll; deletion can also win the race.


def fail_timed_out_operation(operation_id: str, *, owner_id: str, expected_attempt: int,
                             expected_lease_token: str | None, code: str = "question_preparation_wall_time_limit_reached",
                             pending_recognition_submit: bool = False, overdue_only: bool = False,
                             expired_preflight: bool = False) -> bool:
    """Atomically fence a timed-out recognition run and release its task marker.

    Keep checkpoints/artifacts and provider-submit uncertainty intact. Only the
    current live lease can stop its attempt; a stale timer cannot stop a retry.
    """
    from backend.services.workflow_deadlines import BUDGET_TYPES
    now = time.time()
    preparing = expected_lease_token is None and not overdue_only
    if overdue_only:
        fence = [WorkflowOperationRecord.status.in_(("pending", "running")),
                 WorkflowOperationRecord.checkpoint["execution_deadline"]["attempt"].as_integer() == expected_attempt,
                 WorkflowOperationRecord.checkpoint["execution_deadline"]["deadline_at"].as_float() <= now]
    else:
        fence = [WorkflowOperationRecord.status == ("preparing" if preparing else "running"),
                 _lease_write_predicate(expected_lease_token, now)]
    if expired_preflight:
        fence.append(WorkflowOperationRecord.expires_at <= now)
    kinds = {"problem_source", "material_source"} if preparing else BUDGET_TYPES
    with (deadline_sweep_session() if overdue_only or expired_preflight else session_scope()) as session:
        stopped = session.execute(update(WorkflowOperationRecord).where(
            WorkflowOperationRecord.id == operation_id,
            WorkflowOperationRecord.owner_id == owner_id,
            WorkflowOperationRecord.attempt == expected_attempt,
            WorkflowOperationRecord.operation_type.in_(kinds),
            *fence,
        ).values(status="error", error_code=code, completed_at=now, updated_at=now,
                 terminal_summary={"status": "error", "error_code": code} if preparing else None,
                 lease_owner=None, lease_token=None, lease_expires_at=None, lease_heartbeat_at=None))
        if stopped.rowcount != 1:
            return False
        operation = session.get(WorkflowOperationRecord, operation_id)
        progress = dict(operation.progress or {})
        checkpoint = operation.checkpoint or {}
        pending_read = pending_recognition_submit or (overdue_only and any(checkpoint.get(key) for key in (
            "incremental_inflight_units", "base_provider_inflight_stage", "provider_inflight_question_ids")))
        if (operation.operation_type == "question_preparation" and pending_read
                and code == "question_preparation_wall_time_limit_reached"):
            # Keep the deadline as the stop reason, and surface the decision the
            # teacher must make before an in-flight read can be submitted again.
            progress["deadline_error_code"] = code
            code = operation.error_code = "provider_submit_uncertain"
        operation.progress = {**progress, "phase": "error", "error_detail": code, "model_waits": []}
        workflow = session.scalar(select(AssignmentWorkflowRecord).where(
            AssignmentWorkflowRecord.assignment_id == operation.assignment_id,
            AssignmentWorkflowRecord.owner_id == owner_id,
        ).with_for_update())
        _lock_live_assignment(session, assignment_id=operation.assignment_id, owner_id=owner_id)
        if workflow is not None and workflow.active_job_id == operation_id:
            workflow.active_job_id = workflow.active_operation = None
            workflow.last_failed_job_id = operation_id
            workflow.error_code = code
            # Auxiliary operations do not own the already prepared questions.
            workflow.presentation_status = (
                "problems_ready" if operation.operation_type in {"material_import", "ai_completion"} else "error"
            )
            workflow.updated_at = now
        return True

def save_report(session, workflow, grading_run_id, version, manifest, released_at):
    """Persist one deterministic report under the caller's workflow lock."""
    artifact = ResultArtifactManifestRecord(
        id=_new_id("artifact"), assignment_id=workflow.assignment_id,
        grading_run_id=grading_run_id, owner_id=workflow.owner_id,
        result_version=version,
        result_fingerprint=manifest["result_fingerprint"],
        manifest=manifest, generated_at=manifest["generated_at"],
    )
    session.add(artifact)
    workflow.final_result_version = version
    workflow.final_result_updated_at = released_at
    workflow.analysis_status = "ready"
    workflow.analysis_result_version = version
    workflow.analysis_generated_at = artifact.generated_at
    workflow.analysis_error_code = None
    workflow.workflow_revision += 1
    workflow.updated_at = artifact.generated_at
    return artifact


def generate_result_artifacts_atomic(
    *,
    assignment_id: str,
    owner_id: str,
    grading_run_id: str,
    expected_revision: int,
    render_manifest: Callable[[int, float, str], dict],
    artifact_schema_version: int,
) -> tuple[AssignmentWorkflowRecord, ResultArtifactManifestRecord, bool]:
    """Render and commit a report and its frozen run in one transaction.

    The workflow row is the optimistic concurrency gate and the grading-run
    row serializes this operation against teacher review.  Returning ``False``
    is an idempotent replay: a lost HTTP response can be retried with the old
    workflow revision without rendering or incrementing the version twice.
    Rendering is local and deterministic; it runs under the same locks as
    teacher review, before any snapshot or report metadata is persisted.
    """
    now = time.time()
    terminal_statuses = {"completed", "partial_failed"}
    with session_scope() as session:
        # Canonical grading lock order: G -> W -> A.
        if session.bind.dialect.name == "sqlite":
            # SQLite ignores FOR UPDATE; acquire its writer gate before reads.
            session.execute(update(GradingRunRecord).where(
                GradingRunRecord.id == grading_run_id,
                GradingRunRecord.assignment_id == assignment_id,
                GradingRunRecord.teacher_id == owner_id,
            ).values(created_at=GradingRunRecord.created_at))
        run = session.scalar(
            select(GradingRunRecord)
            .where(
                GradingRunRecord.id == grading_run_id,
                GradingRunRecord.assignment_id == assignment_id,
                GradingRunRecord.teacher_id == owner_id,
            )
            .with_for_update()
        )
        if run is None:
            raise NotFound("grading_run")
        workflow = session.scalar(
            select(AssignmentWorkflowRecord)
            .where(
                AssignmentWorkflowRecord.assignment_id == assignment_id,
                AssignmentWorkflowRecord.owner_id == owner_id,
            )
            .with_for_update()
        )
        if workflow is None:
            raise NotFound("workflow")
        assignment = _lock_live_assignment(
            session, assignment_id=assignment_id, owner_id=owner_id
        )
        if workflow.grading_job_id not in {None, grading_run_id}:
            raise InvalidTransition(
                "The grading run is not the workflow's current run.",
                code="grading_run_not_current",
            )

        # The complete state is checked before the client revision so a retry
        # after a lost response remains genuinely idempotent.
        existing = session.scalar(select(ResultArtifactManifestRecord).where(
            ResultArtifactManifestRecord.assignment_id == assignment_id,
            ResultArtifactManifestRecord.owner_id == owner_id,
            ResultArtifactManifestRecord.grading_run_id == grading_run_id,
            ResultArtifactManifestRecord.result_version == workflow.final_result_version,
        ))
        if (existing is not None and run.released_at is not None
                and existing.manifest.get("schema_version") == artifact_schema_version):
            # Compatibility callers created before atomic run/workflow binding
            # can still have a null pointer.  Bind only this exact released run
            # while both rows are locked; never overwrite another generation.
            if workflow.grading_job_id is None:
                workflow.grading_job_id = grading_run_id
                workflow.updated_at = now
            if workflow.analysis_status != "ready":
                workflow.analysis_status = "ready"
                workflow.analysis_result_version = existing.result_version
                workflow.analysis_generated_at = existing.generated_at
                workflow.analysis_error_code = None
            # F-B was added after some formal results already existed. An exact
            # replay repairs the missing cleanup enqueue inside this same row
            # lock without publishing a new result version.
            from backend.db.source_storage_repository import (
                enqueue_finalized_source_cleanup_in_session,
                grading_run_source_file_ids_in_session,
            )

            enqueue_finalized_source_cleanup_in_session(
                session,
                assignment_id=assignment_id,
                owner_id=owner_id,
                grading_run_id=grading_run_id,
                final_result_version=workflow.final_result_version,
                finalized_at=float(run.released_at),
                source_file_ids=grading_run_source_file_ids_in_session(
                    session, grading_run_id
                ),
            )
            return _detach_workflow(workflow), _detach_artifact(existing), False

        if workflow.workflow_revision != expected_revision:
            raise VersionConflict("workflow_revision_conflict")
        if run.status not in terminal_statuses:
            raise InvalidTransition("run_not_complete")
        from backend.db.grading_repository import _ensure_releasable_scores, _result_matrix_axes

        _ensure_releasable_scores(session, grading_run_id)
        revision_ids, question_ids = _result_matrix_axes(session, run)
        actual_pairs = set(session.execute(
            select(
                GradeResultRecord.submission_revision_id,
                GradeResultRecord.question_id,
            ).where(GradeResultRecord.grading_run_id == grading_run_id)
        ).all())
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

        # Old, unexported snapshots do not consume a report number. Retain an
        # existing release timestamp, but only persist new snapshots with files.
        released_at = float(run.released_at) if run.released_at is not None else now
        last_report_version = session.scalar(
            select(ResultArtifactManifestRecord.result_version).where(
                ResultArtifactManifestRecord.assignment_id == assignment_id,
                ResultArtifactManifestRecord.owner_id == owner_id,
            ).order_by(ResultArtifactManifestRecord.result_version.desc()).limit(1)
        ) or 0
        version = max(
            last_report_version, workflow.analysis_result_version or 0,
        ) + 1
        manifest = render_manifest(version, released_at, assignment.name)
        if (not manifest.get("files") or manifest.get("result_version") != version
                or manifest.get("schema_version") != artifact_schema_version):
            raise ValidationError("A report must contain generated files.")
        artifact = save_report(session, workflow, grading_run_id, version, manifest, released_at)
        run.released_at = released_at
        workflow.presentation_status = "finalized"
        workflow.grading_job_id = grading_run_id
        workflow.active_operation = None
        workflow.active_job_id = None
        workflow.error_code = None
        # Grading completion normally enqueues the run's immutable source
        # manifest as soon as the visual result becomes available. Report
        # generation repeats that exact manifest transactionally as an
        # idempotent repair. Legacy runs without a manifest retain the broader
        # compatibility snapshot below. Optional CSV/Markdown/LaTeX/ZIP
        # generation is never a prerequisite.
        from backend.db.source_storage_repository import (
            enqueue_finalized_source_cleanup_in_session,
            grading_run_source_file_ids_in_session,
        )

        frozen_source_file_ids = grading_run_source_file_ids_in_session(
            session, grading_run_id
        )
        from backend.db.source_storage_repository import RETAIN_TASK_ORIGINALS
        if frozen_source_file_ids is None and not RETAIN_TASK_ORIGINALS:
            # Legacy runs have no immutable source manifest, so their fallback
            # cleanup snapshots every current task original.  Only that broad
            # compatibility path advances the global epoch to fence an object
            # that was reserved before the snapshot but publishes afterwards.
            workflow.source_lifecycle_epoch += 1

        enqueue_finalized_source_cleanup_in_session(
            session,
            assignment_id=assignment_id,
            owner_id=owner_id,
            grading_run_id=grading_run_id,
            final_result_version=workflow.final_result_version,
            finalized_at=released_at,
            source_file_ids=frozen_source_file_ids,
        )
        session.flush()
        return _detach_workflow(workflow), _detach_artifact(artifact), True


def delete_workflow(assignment_id: str, *, owner_id: str) -> None:
    with session_scope() as session:
        result = session.execute(
            delete(AssignmentWorkflowRecord).where(
                AssignmentWorkflowRecord.assignment_id == assignment_id,
                AssignmentWorkflowRecord.owner_id == owner_id,
            )
        )
        if result.rowcount != 1:
            raise NotFound("workflow")


def create_operation(
    *,
    assignment_id: str,
    owner_id: str,
    operation_type: str,
    input_hash: str,
    payload: dict | None = None,
    progress: dict | None = None,
    expires_at: float | None = None,
    initial_status: str = "pending",
    retry_existing: bool = True,
) -> tuple[WorkflowOperationRecord, bool]:
    if type(retry_existing) is not bool:
        raise ValidationError("Invalid retry policy.", code="invalid_operation_retry_policy")
    if initial_status not in {"pending", "preparing"}:
        raise ValidationError(
            "Invalid initial workflow operation status.",
            code="invalid_operation_status",
        )
    payload = _validate_json_object(
        payload if payload is not None else {},
        field="payload",
        max_bytes=MAX_OPERATION_PAYLOAD_BYTES,
    )
    progress = _validate_json_object(
        progress if progress is not None else {},
        field="progress",
        max_bytes=MAX_OPERATION_PROGRESS_BYTES,
    )
    now = time.time()
    selector = (
        WorkflowOperationRecord.assignment_id == assignment_id,
        WorkflowOperationRecord.owner_id == owner_id,
        WorkflowOperationRecord.operation_type == operation_type,
        WorkflowOperationRecord.input_hash == input_hash,
    )

    def lock_task_write_gate(session) -> None:
        # Callers lock an existing operation first, then use the shared
        # operation -> workflow -> assignment order. For a genuinely new row
        # there is no operation to contend with yet, so workflow -> assignment
        # remains the safe insertion gate.
        session.scalar(
            select(AssignmentWorkflowRecord)
            .where(
                AssignmentWorkflowRecord.assignment_id == assignment_id,
                AssignmentWorkflowRecord.owner_id == owner_id,
            )
            .with_for_update()
        )
        assignment = session.scalar(
            select(AssignmentRecord)
            .where(
                AssignmentRecord.id == assignment_id,
                AssignmentRecord.teacher_id == owner_id,
                AssignmentRecord.deletion_requested_at.is_(None),
            )
            .with_for_update()
        )
        if assignment is None:
            raise NotFound("assignment")

    def existing_result(session, existing: WorkflowOperationRecord):
        if not retry_existing:
            return _detach_operation(existing), False
        # Published workloads are reclaimed by lease. A historical expiry
        # must not let a duplicate submit reset their attempt or checkpoints.
        expirable_statuses = (
            ("preparing",) if operation_type in WORKLOAD_TYPES else ("preparing", "pending", "running")
        )
        retryable = or_(
            WorkflowOperationRecord.status == "error",
            and_(
                WorkflowOperationRecord.status.in_(expirable_statuses),
                WorkflowOperationRecord.expires_at.is_not(None),
                WorkflowOperationRecord.expires_at <= now,
            ),
        )
        claimed = session.execute(
            update(WorkflowOperationRecord)
            .where(
                WorkflowOperationRecord.id == existing.id,
                WorkflowOperationRecord.owner_id == owner_id,
                WorkflowOperationRecord.attempt == existing.attempt,
                retryable,
            )
            .values(
                attempt=WorkflowOperationRecord.attempt + 1,
                status=initial_status, progress=progress, payload=payload,
                checkpoint_revision=0, checkpoint_stage=None, checkpoint={},
                artifact_refs=[], terminal_summary=None,
                error_code=None, updated_at=now, completed_at=None,
                expires_at=expires_at,
                # A new retry generation is unleased; the worker that claims
                # it receives a fresh token.
                lease_owner=None, lease_token=None,
                lease_expires_at=None, lease_heartbeat_at=None,
            )
        )
        if claimed.rowcount == 1:
            refreshed = session.scalar(
                select(WorkflowOperationRecord).where(
                    WorkflowOperationRecord.id == existing.id
                )
            )
            assert refreshed is not None
            return _detach_operation(refreshed), True
        session.expire_all()
        current = session.scalar(select(WorkflowOperationRecord).where(*selector))
        assert current is not None
        return _detach_operation(current), False

    try:
        with session_scope() as session:
            existing = session.scalar(
                select(WorkflowOperationRecord)
                .where(*selector)
                .with_for_update()
            )
            if existing is not None:
                lock_task_write_gate(session)
                return existing_result(session, existing)
            lock_task_write_gate(session)
            row = WorkflowOperationRecord(
                id=_new_id("op"), assignment_id=assignment_id,
                owner_id=owner_id, operation_type=operation_type,
                input_hash=input_hash, attempt=1, status=initial_status,
                payload=payload, progress=progress,
                created_at=now, updated_at=now, expires_at=expires_at,
            )
            session.add(row)
            session.flush()
            return _detach_operation(row), True
    except IntegrityError:
        # A concurrent first request may win the unique-key insert after our
        # initial SELECT.  Re-read its committed row and replay it instead of
        # leaking a raw database exception to the API.
        with session_scope() as session:
            existing = session.scalar(
                select(WorkflowOperationRecord)
                .where(*selector)
                .with_for_update()
            )
            if existing is None:
                raise
            lock_task_write_gate(session)
            return existing_result(session, existing)


def operation_claim_active(
    operation_id: str, *, owner_id: str, attempt: int, lease_token: str,
) -> bool:
    """Check cancellation without materializing source, progress or checkpoint JSON."""
    op = WorkflowOperationRecord
    with session_scope() as session:
        row = session.execute(select(op.lease_token, op.lease_expires_at, op.error_code).where(
            op.id == operation_id, op.owner_id == owner_id,
            op.attempt == attempt, op.status == "running",
        )).one_or_none()
    # A slow database read can itself span the expiry boundary.
    return (
        row is not None and lease_token is not None and row.lease_token == lease_token
        and (row.lease_expires_at or 0) > time.time()
        and row.error_code not in {"operation_cancelled", "superseded"}
    )


def get_operation(operation_id: str, *, owner_id: str) -> WorkflowOperationRecord:
    with session_scope() as session:
        row = session.scalar(
            select(WorkflowOperationRecord).where(
                WorkflowOperationRecord.id == operation_id,
                WorkflowOperationRecord.owner_id == owner_id,
            )
        )
        if row is None:
            raise NotFound("workflow_operation")
        return _detach_operation(row)


STUDENT_RECOGNITION_FAILURES = frozenset({"error", "failed", "cancelled"})
STUDENT_RECOGNITION_TERMINAL = STUDENT_RECOGNITION_FAILURES | {"completed"}


def student_recognition_in_progress(session, student_id, *, file_id=None):
    """Check under the user lock shared by upload, cleanup and account closure."""
    from backend.db.models import CollectionMember

    query = select(WorkflowOperationRecord.id).join(
        CollectionMember, CollectionMember.recognition_id == WorkflowOperationRecord.id
    ).where(CollectionMember.student_id == student_id,
            WorkflowOperationRecord.status.not_in(STUDENT_RECOGNITION_TERMINAL))
    if file_id is not None:
        query = query.where(CollectionMember.original_id == file_id)
    return session.scalar(query.limit(1)) is not None


def completed_recognition_for_input(*, assignment_id, owner_id, operation_type, identity_key):
    """Successful preflight children have distinct input hashes. Match the full OCR identity."""
    with session_scope() as session:
        row = session.scalar(select(WorkflowOperationRecord).where(
            WorkflowOperationRecord.assignment_id == assignment_id,
            WorkflowOperationRecord.owner_id == owner_id,
            WorkflowOperationRecord.operation_type == operation_type,
            WorkflowOperationRecord.status == "completed",
            WorkflowOperationRecord.payload["identity_key"].as_string() == identity_key,
        ).order_by(WorkflowOperationRecord.completed_at.desc()).limit(1))
        return _detach_operation(row) if row else None


def find_operations_by_hashes(*, assignment_id: str, owner_id: str,
                              operation_type: str, input_hashes: list[str]):
    """Read a bounded group of source operations without creating or claiming it."""
    if len(input_hashes) > 24:
        raise ValueError("operation lookup exceeds one source window")
    with session_scope() as session:
        rows = session.scalars(select(WorkflowOperationRecord).where(
            WorkflowOperationRecord.assignment_id == assignment_id,
            WorkflowOperationRecord.owner_id == owner_id,
            WorkflowOperationRecord.operation_type == operation_type,
            WorkflowOperationRecord.input_hash.in_(input_hashes),
        ))
        return {row.input_hash: _detach_operation(row) for row in rows}


def update_operation(
    operation_id: str, *, owner_id: str, expected_attempt: int,
    expected_lease_token: str | None = None,
    **changes: Any,
) -> WorkflowOperationRecord:
    allowed = {"status", "progress", "payload", "error_code", "completed_at", "expires_at"}
    values = {key: value for key, value in changes.items() if key in allowed}
    if "payload" in values:
        values["payload"] = _validate_json_object(
            values["payload"],
            field="payload",
            max_bytes=MAX_OPERATION_PAYLOAD_BYTES,
        )
    if "progress" in values:
        values["progress"] = _validate_json_object(
            values["progress"],
            field="progress",
            max_bytes=MAX_OPERATION_PROGRESS_BYTES,
        )
    _validate_lease_token(expected_lease_token)
    now = time.time()
    with session_scope() as session:
        if values.get("status") == "ready" and expected_lease_token is None:
            op = WorkflowOperationRecord
            expiry = session.scalar(select(op.expires_at).where(
                op.id == operation_id, op.owner_id == owner_id, op.attempt == expected_attempt,
                op.status == "preparing", op.operation_type.in_(("problem_source", "material_source"))))
            if expiry is not None:
                from backend.services.workflow_deadlines import guard_publication
                guard_publication(session, {"deadline_at": expiry}, "question_preparation")
        result = session.execute(
            update(WorkflowOperationRecord).where(
                WorkflowOperationRecord.id == operation_id,
                WorkflowOperationRecord.owner_id == owner_id,
                WorkflowOperationRecord.attempt == expected_attempt,
                WorkflowOperationRecord.terminal_summary.is_(None),
                _lease_write_predicate(expected_lease_token, now),
            ).values(**values, updated_at=now)
        )
        if result.rowcount != 1:
            current = session.scalar(select(WorkflowOperationRecord).where(
                WorkflowOperationRecord.id == operation_id,
                WorkflowOperationRecord.owner_id == owner_id,
            ))
            if current is None:
                raise NotFound("workflow_operation")
            if current.attempt == expected_attempt and current.terminal_summary is not None:
                raise InvalidTransition(
                    "The workflow operation already has a terminal summary.",
                    code="operation_already_terminal",
                )
            if not _lease_allows_write(current, expected_lease_token, now):
                raise LeaseLost(
                    "The operation lease is held by another worker or expired.",
                    code="lease_lost",
                )
            raise VersionConflict(
                "A newer workflow operation attempt is active.",
                code="stale_operation_attempt",
            )
        row = session.scalar(select(WorkflowOperationRecord).where(
            WorkflowOperationRecord.id == operation_id,
            WorkflowOperationRecord.owner_id == owner_id,
            WorkflowOperationRecord.attempt == expected_attempt,
        ))
        assert row is not None
        if (
            row.operation_type not in {
                TASK_DELETE_OPERATION,
                SOURCE_RESERVATION_CLEANUP_OPERATION,
            }
            and values.get("status") != "error"
        ):
            session.scalar(
                select(AssignmentWorkflowRecord)
                .where(
                    AssignmentWorkflowRecord.assignment_id == row.assignment_id,
                    AssignmentWorkflowRecord.owner_id == owner_id,
                )
                .with_for_update()
            )
            _lock_live_assignment(
                session,
                assignment_id=row.assignment_id,
                owner_id=owner_id,
            )
        return _detach_operation(row)


def save_operation_checkpoint(
    operation_id: str,
    *,
    owner_id: str,
    expected_attempt: int,
    expected_checkpoint_revision: int,
    stage: str | None,
    checkpoint: dict,
    artifact_refs: list[str] | None = None,
    terminal_summary: dict | None = None,
    terminal_status: str | None = None,
    active_seconds: float | None = None,
    expected_lease_token: str | None = None,
) -> WorkflowOperationRecord:
    stage = _validate_checkpoint_stage(stage)
    checkpoint = _validate_json_object(
        checkpoint,
        field="checkpoint",
        max_bytes=MAX_OPERATION_CHECKPOINT_BYTES,
    )
    if terminal_summary is not None:
        terminal_summary = _validate_json_object(
            terminal_summary,
            field="terminal_summary",
            max_bytes=MAX_OPERATION_TERMINAL_SUMMARY_BYTES,
        )
    if (terminal_summary is None) != (terminal_status is None):
        raise ValidationError(
            "Terminal summary and status must be supplied together.",
            code="invalid_operation_terminal_state",
        )
    if terminal_status is not None and (
        not isinstance(terminal_status, str)
        or not terminal_status
        or len(terminal_status) > 32
        or terminal_status in {"pending", "running"}
    ):
        raise ValidationError(
            "Invalid terminal operation status.",
            code="invalid_operation_terminal_status",
        )
    refs = _validate_artifact_refs(
        artifact_refs if artifact_refs is not None else []
    )
    _validate_lease_token(expected_lease_token)
    with session_scope() as session:
        # Acquire the producer lock before any artifact row. The exact no-op
        # UPDATE is both a PostgreSQL row lock and SQLite's write/CAS gate;
        # SELECT FOR UPDATE alone would not serialize SQLite writers.
        now = time.time()
        fence_conditions = [
            WorkflowOperationRecord.id == operation_id,
            WorkflowOperationRecord.owner_id == owner_id,
            WorkflowOperationRecord.attempt == expected_attempt,
            WorkflowOperationRecord.checkpoint_revision
            == expected_checkpoint_revision,
            WorkflowOperationRecord.terminal_summary.is_(None),
            WorkflowOperationRecord.status.in_((
                "preparing", "pending", "ready", "running",
            )),
            _lease_write_predicate(expected_lease_token, now),
        ]
        if expected_lease_token is not None:
            fence_conditions.append(WorkflowOperationRecord.status == "running")
        fenced = session.execute(
            update(WorkflowOperationRecord)
            .where(*fence_conditions)
            .values(updated_at=WorkflowOperationRecord.updated_at)
        )
        if fenced.rowcount != 1:
            session.expire_all()
            current = session.scalar(select(WorkflowOperationRecord).where(
                WorkflowOperationRecord.id == operation_id,
                WorkflowOperationRecord.owner_id == owner_id,
            ))
            if current is None:
                raise NotFound("workflow_operation")
            if current.attempt != expected_attempt:
                raise VersionConflict(
                    "A newer workflow operation attempt is active.",
                    code="stale_operation_attempt",
                )
            if current.checkpoint_revision != expected_checkpoint_revision:
                raise VersionConflict(
                    "The workflow operation checkpoint changed.",
                    code="stale_checkpoint_revision",
                )
            if current.terminal_summary is not None:
                raise InvalidTransition(
                    "The workflow operation already has a terminal summary.",
                    code="operation_already_terminal",
                )
            if current.status not in {
                "preparing", "pending", "ready", "running",
            } or (
                expected_lease_token is not None
                and current.status != "running"
            ):
                raise LeaseLost(
                    "The workflow operation no longer accepts checkpoint writes.",
                    code="lease_lost",
                )
            if not _lease_allows_write(current, expected_lease_token, time.time()):
                raise LeaseLost(
                    "The operation lease is held by another worker or expired.",
                    code="lease_lost",
                )
            raise VersionConflict(
                "The workflow operation checkpoint changed.",
                code="stale_checkpoint_revision",
            )
        current = session.scalar(select(WorkflowOperationRecord).where(
            WorkflowOperationRecord.id == operation_id,
            WorkflowOperationRecord.owner_id == owner_id,
        ))
        assert current is not None
        now = time.time()
        if not _lease_allows_write(current, expected_lease_token, now):
            raise LeaseLost(
                "The operation lease is held by another worker or expired.",
                code="lease_lost",
            )
        if refs:
            matched_refs = set(session.scalars(
                select(StoredFileRecord.id).where(
                    StoredFileRecord.id.in_(refs),
                    StoredFileRecord.owner_id == owner_id,
                    or_(
                        StoredFileRecord.assignment_id == current.assignment_id,
                        StoredFileRecord.submission_revision_id.in_(
                            select(SubmissionRevisionRecord.id)
                            .join(SubmissionRecord, SubmissionRecord.id == SubmissionRevisionRecord.submission_id)
                            .where(SubmissionRecord.assignment_id == current.assignment_id)
                        ),
                    ),
                ).with_for_update()
            ))
            if matched_refs != set(refs):
                raise NotFound("stored_file")

        from backend.services.workflow_deadlines import CHECKPOINT_KEY
        # Only an explicit new attempt may reset the first-claim deadline.
        if CHECKPOINT_KEY in (current.checkpoint or {}):
            clock = current.checkpoint[CHECKPOINT_KEY]
            if active_seconds is not None:
                clock = {**clock, "active_seconds": max(active_seconds, clock.get("active_seconds", 0))}
            checkpoint = {**checkpoint, CHECKPOINT_KEY: clock}
        checkpoint = _validate_json_object(checkpoint, field="checkpoint", max_bytes=MAX_OPERATION_CHECKPOINT_BYTES)

        checkpoint_values = {
            "checkpoint_revision": current.checkpoint_revision + 1,
            "checkpoint_stage": stage,
            "checkpoint": checkpoint,
            "artifact_refs": refs,
            "terminal_summary": terminal_summary,
            "updated_at": now,
        }
        if terminal_status is not None:
            if terminal_status not in {"error", "failed", "cancelled"}:
                from backend.services.workflow_deadlines import guard_publication
                guard_publication(session, checkpoint.get(CHECKPOINT_KEY), current.operation_type)
            checkpoint_values.update(
                status=terminal_status,
                completed_at=now,
                # A terminal transition releases only its own matching lease;
                # a fenced or stale worker never reaches this branch.
                lease_owner=None,
                lease_token=None,
                lease_expires_at=None,
                lease_heartbeat_at=None,
            )
        for key, value in checkpoint_values.items():
            setattr(current, key, value)
        session.flush()
        return _detach_operation(current)


def _review_save_has_turn(now):
    """Edits publish one assignment revision. Don't generate competing versions concurrently."""
    op = WorkflowOperationRecord
    other = aliased(op)
    ahead = (other.created_at < op.created_at) | ((other.created_at == op.created_at) & (other.id < op.id))
    live = (other.status == "running") & (other.lease_owner.is_not(None)) & (other.lease_expires_at > now)
    return ~select(other.id).where(
        other.assignment_id == op.assignment_id, other.id != op.id,
        other.operation_type == QUESTION_STEM_SAVE_OPERATION, other.status.in_(("pending", "running")),
        ahead | live,
    ).correlate(op).exists()


def claim_operation(
    operation_id: str,
    *,
    owner_id: str,
    worker_id: str,
    lease_seconds: int,
) -> WorkflowOperationRecord:
    """Atomically claim or reclaim an operation's lease with a fresh token.

    The conditional UPDATE matches a row that is pending or running and is
    either never leased or whose lease has expired. Any live lease — including
    one held by this same ``worker_id`` — rejects a second claim, so two
    concurrent coroutines in one process cannot both win. rowcount 0 means a
    live worker holds the lease → ``LeaseLost``. The token rotates on every
    claim, so a worker that lost the race can no longer write with its old
    token.
    """
    _validate_worker_id(worker_id)
    if lease_seconds <= 0:
        raise ValidationError(
            "Lease duration must be positive.",
            code="invalid_lease_duration",
        )
    now = time.time()
    with session_scope() as session:
        from backend.db.execution_admission import admit_owner
        operation_type = session.scalar(select(WorkflowOperationRecord.operation_type).where(
            WorkflowOperationRecord.id == operation_id, WorkflowOperationRecord.owner_id == owner_id,
        ))
        if operation_type in BULK_WORKLOAD_TYPES:
            admit_owner(session, owner_id, exclude_id=operation_id)
        edit_turn = (_review_save_has_turn(now),) if operation_type == QUESTION_STEM_SAVE_OPERATION else ()
        result = session.execute(
            update(WorkflowOperationRecord)
            .where(
                WorkflowOperationRecord.id == operation_id,
                WorkflowOperationRecord.owner_id == owner_id,
                WorkflowOperationRecord.status.in_(("pending", "running")),
                *edit_turn,
                or_(
                    WorkflowOperationRecord.operation_type.not_in(
                        tuple(DELAYED_SOURCE_OPERATION_TYPES)
                    ),
                    WorkflowOperationRecord.expires_at.is_(None),
                    WorkflowOperationRecord.expires_at <= now,
                ),
                or_(
                    WorkflowOperationRecord.lease_owner.is_(None),
                    WorkflowOperationRecord.lease_expires_at < now,
                ),
            )
            .values(
                status="running",
                lease_owner=worker_id,
                lease_token=_new_lease_token(),
                lease_expires_at=now + lease_seconds,
                lease_heartbeat_at=now,
                updated_at=now,
            )
        )
        if result.rowcount != 1:
            session.expire_all()
            current = session.scalar(
                select(WorkflowOperationRecord).where(
                    WorkflowOperationRecord.id == operation_id,
                    WorkflowOperationRecord.owner_id == owner_id,
                )
            )
            if current is None:
                raise NotFound("workflow_operation")
            raise LeaseLost(
                "The workflow operation is not claimable.",
                code="operation_not_claimable",
            )
        row = session.scalar(
            select(WorkflowOperationRecord).where(
                WorkflowOperationRecord.id == operation_id,
                WorkflowOperationRecord.owner_id == owner_id,
            )
        )
        assert row is not None
        if row.operation_type not in _OPERATIONS_ALLOWED_DURING_TASK_DELETION:
            session.scalar(
                select(AssignmentWorkflowRecord)
                .where(
                    AssignmentWorkflowRecord.assignment_id == row.assignment_id,
                    AssignmentWorkflowRecord.owner_id == row.owner_id,
                )
                .with_for_update()
            )
            assignment = session.scalar(
                select(AssignmentRecord)
                .where(
                    AssignmentRecord.id == row.assignment_id,
                    AssignmentRecord.teacher_id == row.owner_id,
                )
                .with_for_update()
            )
            if assignment is None or assignment.deletion_requested_at is not None:
                raise LeaseLost(
                    "The task is being deleted.", code="task_deleted"
                )
        from backend.services.workflow_deadlines import BUDGET_TYPES, CHECKPOINT_KEY, policy
        if row.operation_type in BUDGET_TYPES:
            clock = (row.checkpoint or {}).get(CHECKPOINT_KEY) or {}
            if clock.get("attempt") != row.attempt:
                started_at = now
                spent = 0.0
                if row.operation_type == "material_import" and row.attempt == 1:
                    # Synchronous source OCR already began this same user action.
                    payload = row.payload or {}
                    started_at = min(now, payload.get("preparation_started_at") or now)
                    saved = payload.get("preparation_active_seconds")
                    spent = max(0.0, now - started_at if saved is None else saved)
                row.checkpoint = {**(row.checkpoint or {}), CHECKPOINT_KEY: {
                    "attempt": row.attempt, "started_at": started_at,
                    "active_seconds": spent,
                    "deadline_at": started_at + policy(row.operation_type)[0],
                }}
            clock = row.checkpoint[CHECKPOINT_KEY]
            row.checkpoint = {**row.checkpoint, CHECKPOINT_KEY: {
                **clock, "execution_attempts": clock.get("execution_attempts", 0) + 1}}
        return _detach_operation(row)


def heartbeat_operation(
    operation_id: str,
    *,
    owner_id: str,
    worker_id: str,
    lease_token: str,
    lease_seconds: int,
    active_seconds: float | None = None,
) -> bool:
    """Extend the lease. Only the current owner with the live matching token
    may heartbeat; a fenced or expired lease raises ``LeaseLost`` so the worker
    loop stops rather than silently extending a lease it no longer holds."""
    _validate_worker_id(worker_id)
    _validate_lease_token(lease_token)
    if lease_seconds <= 0:
        raise ValidationError(
            "Lease duration must be positive.",
            code="invalid_lease_duration",
        )
    now = time.time()
    with session_scope() as session:
        result = session.execute(
            update(WorkflowOperationRecord)
            .where(
                WorkflowOperationRecord.id == operation_id,
                WorkflowOperationRecord.owner_id == owner_id,
                WorkflowOperationRecord.lease_owner == worker_id,
                WorkflowOperationRecord.lease_token == lease_token,
                WorkflowOperationRecord.lease_expires_at >= now,
                WorkflowOperationRecord.status == "running",
            )
            .values(
                lease_expires_at=now + lease_seconds,
                lease_heartbeat_at=now,
                updated_at=now,
            )
        )
        if result.rowcount != 1:
            session.expire_all()
            current = session.scalar(
                select(WorkflowOperationRecord).where(
                    WorkflowOperationRecord.id == operation_id,
                    WorkflowOperationRecord.owner_id == owner_id,
                )
            )
            if current is None:
                raise NotFound("workflow_operation")
            raise LeaseLost("lease_lost", code="lease_lost")
        operation = session.scalar(select(WorkflowOperationRecord).where(
            WorkflowOperationRecord.id == operation_id,
            WorkflowOperationRecord.owner_id == owner_id,
        ))
        assert operation is not None
        if active_seconds is not None:
            from backend.services.workflow_deadlines import CHECKPOINT_KEY
            clock = (operation.checkpoint or {}).get(CHECKPOINT_KEY)
            if clock:
                operation.checkpoint = {**operation.checkpoint, CHECKPOINT_KEY: {
                    **clock, "active_seconds": max(active_seconds, clock.get("active_seconds", 0)),
                }}
        if operation.operation_type not in {
            TASK_DELETE_OPERATION,
            SOURCE_RESERVATION_CLEANUP_OPERATION,
        }:
            session.scalar(
                select(AssignmentWorkflowRecord)
                .where(
                    AssignmentWorkflowRecord.assignment_id
                    == operation.assignment_id,
                    AssignmentWorkflowRecord.owner_id == owner_id,
                )
                .with_for_update()
            )
            assignment = session.scalar(
                select(AssignmentRecord)
                .where(
                    AssignmentRecord.id == operation.assignment_id,
                    AssignmentRecord.teacher_id == owner_id,
                )
                .with_for_update()
            )
            if assignment is None or assignment.deletion_requested_at is not None:
                raise LeaseLost("lease_lost", code="task_deleted")
        return True


def release_operation(
    operation_id: str,
    *,
    owner_id: str,
    worker_id: str,
    lease_token: str,
) -> WorkflowOperationRecord:
    """Clear the lease only when this worker's live token still matches.

    A fenced or expired worker cannot release (and thereby hand the row back)
    after its token was rotated or its lease lapsed.
    """
    _validate_worker_id(worker_id)
    _validate_lease_token(lease_token)
    now = time.time()
    with session_scope() as session:
        result = session.execute(
            update(WorkflowOperationRecord)
            .where(
                WorkflowOperationRecord.id == operation_id,
                WorkflowOperationRecord.owner_id == owner_id,
                WorkflowOperationRecord.lease_owner == worker_id,
                WorkflowOperationRecord.lease_token == lease_token,
                WorkflowOperationRecord.lease_expires_at >= now,
            )
            .values(
                lease_owner=None,
                lease_token=None,
                lease_expires_at=None,
                lease_heartbeat_at=None,
                updated_at=now,
            )
        )
        if result.rowcount != 1:
            session.expire_all()
            current = session.scalar(
                select(WorkflowOperationRecord).where(
                    WorkflowOperationRecord.id == operation_id,
                    WorkflowOperationRecord.owner_id == owner_id,
                )
            )
            if current is None:
                raise NotFound("workflow_operation")
            raise LeaseLost("lease_lost", code="lease_lost")
        row = session.scalar(
            select(WorkflowOperationRecord).where(
                WorkflowOperationRecord.id == operation_id,
                WorkflowOperationRecord.owner_id == owner_id,
            )
        )
        assert row is not None
        return _detach_operation(row)


def reschedule_operation(
    operation_id: str,
    *,
    owner_id: str,
    worker_id: str,
    lease_token: str,
    expected_attempt: int,
    retry_at: float,
    progress: dict,
    error_code: str,
) -> WorkflowOperationRecord:
    """Persist a delayed automatic retry and release the current lease."""
    _validate_worker_id(worker_id)
    _validate_lease_token(lease_token)
    progress = _validate_json_object(
        progress, field="progress", max_bytes=MAX_OPERATION_PROGRESS_BYTES
    )
    if not isinstance(retry_at, (int, float)) or retry_at <= time.time():
        raise ValidationError(
            "The retry time must be in the future.",
            code="invalid_operation_retry_time",
        )
    now = time.time()
    with session_scope() as session:
        result = session.execute(
            update(WorkflowOperationRecord)
            .where(
                WorkflowOperationRecord.id == operation_id,
                WorkflowOperationRecord.owner_id == owner_id,
                WorkflowOperationRecord.operation_type.in_(
                    tuple(DELAYED_SOURCE_OPERATION_TYPES)
                ),
                WorkflowOperationRecord.attempt == expected_attempt,
                WorkflowOperationRecord.status == "running",
                WorkflowOperationRecord.terminal_summary.is_(None),
                WorkflowOperationRecord.lease_owner == worker_id,
                WorkflowOperationRecord.lease_token == lease_token,
                WorkflowOperationRecord.lease_expires_at >= now,
            )
            .values(
                status="pending",
                progress=progress,
                error_code=error_code,
                expires_at=float(retry_at),
                updated_at=now,
                lease_owner=None,
                lease_token=None,
                lease_expires_at=None,
                lease_heartbeat_at=None,
            )
        )
        if result.rowcount != 1:
            raise LeaseLost("The operation lease was lost before retry scheduling.")
        row = session.scalar(select(WorkflowOperationRecord).where(
            WorkflowOperationRecord.id == operation_id,
            WorkflowOperationRecord.owner_id == owner_id,
        ))
        assert row is not None
        return _detach_operation(row)


def pending_provider_recoveries(operation_types, limit):
    """Only the latest failed input of a live, inactive assignment may resume."""
    op, wf = WorkflowOperationRecord, AssignmentWorkflowRecord
    with session_scope() as session:
        return session.execute(select(op.id, op.assignment_id, op.owner_id, op.operation_type,
                                      op.attempt, wf.workflow_revision, op.payload)
            .join(wf, wf.last_failed_job_id == op.id)
            .join(AssignmentRecord, AssignmentRecord.id == op.assignment_id)
            .where(op.status == "error", op.error_code.in_({"provider_submit_uncertain", "submission_batch_incomplete"} | SUBMISSION_RESULT_SAVE_ERRORS),
                   op.operation_type.in_(operation_types), op.owner_id == wf.owner_id,
                   wf.assignment_id == op.assignment_id, wf.active_job_id.is_(None),
                   AssignmentRecord.deletion_requested_at.is_(None),
                   op.progress["automatic_recovery"].as_string() == "pending")
            .order_by(op.updated_at).limit(limit)).all()


def admit_provider_recovery(operation_id, owner_id, attempt):
    from backend.services.workflow_deadlines import CHECKPOINT_KEY, MAX_EXECUTION_ATTEMPTS
    with session_scope() as session:
        op = WorkflowOperationRecord
        locked = session.execute(update(op).where(
            op.id == operation_id, op.owner_id == owner_id, op.status == "error", op.attempt == attempt,
            op.progress["automatic_recovery"].as_string() == "pending",
        ).values(updated_at=op.updated_at))
        if locked.rowcount != 1:
            return False
        row = session.get(op, operation_id)
        if not row or row.progress.get("automatic_recovery") != "pending":
            return False
        clock = (row.checkpoint or {}).get(CHECKPOINT_KEY) or {}
        tries = row.progress.get("recovery_launch_attempts", 0)
        if clock.get("deadline_at", 0) <= time.time():
            state = "time_limit_reached"
        elif tries >= MAX_EXECUTION_ATTEMPTS - clock.get("execution_attempts", 1):
            state = "attempts_exhausted"
        else:
            row.progress = {**row.progress, "recovery_launch_attempts": tries + 1}
            return True
        row.progress = {**row.progress, "automatic_recovery": state}
        return False


def finish_provider_recovery(operation_id, owner_id, attempt, state):
    with session_scope() as session:
        op = session.scalar(select(WorkflowOperationRecord).where(
            WorkflowOperationRecord.id == operation_id, WorkflowOperationRecord.owner_id == owner_id,
            WorkflowOperationRecord.attempt == attempt, WorkflowOperationRecord.status == "error").with_for_update())
        if op and (op.progress or {}).get("automatic_recovery") == "pending":
            op.progress = {**op.progress, "automatic_recovery": state}


def list_claimable_operations(
    operation_types: Iterable[str],
    *,
    limit: int = 10,
    exclude_large_class_zip: bool = False,
) -> list[WorkflowOperationRecord]:
    """Return a bounded set of rows a worker may claim.

    Only rows for the supported operation types that are pending, or running
    with no live lease (never leased or expired), are returned. Rows already
    held by a live worker are excluded; each returned row is then claimed with
    the polling worker's identity, so the conditional claim does the real
    fencing and owner predicates are preserved.
    """
    types = list(operation_types)
    if not types or limit <= 0:
        return []
    if limit > MAX_OPERATION_CLAIM_BATCH:
        raise ValidationError(
            "Claim batch exceeds its storage limit.",
            code="operation_claim_batch_too_large",
        )
    now = time.time()
    with session_scope() as session:
        from backend.db.execution_admission import needs_class_zip_slot, owner_running_predicate, workflow_past_deadline
        filters = []
        if QUESTION_STEM_SAVE_OPERATION in types:
            filters.append(or_(WorkflowOperationRecord.operation_type != QUESTION_STEM_SAVE_OPERATION,
                               _review_save_has_turn(now)))
        if exclude_large_class_zip:
            filters.append(~needs_class_zip_slot(WorkflowOperationRecord))
        rows = session.scalars(
            select(WorkflowOperationRecord)
            .where(
                WorkflowOperationRecord.operation_type.in_(types),
                # Already-expired generations belong to the sweep, including
                # rows it deferred because another transaction is ending them.
                workflow_past_deadline(WorkflowOperationRecord, now).is_not(True),
                # Filter before the batch limit so a deleted task cannot
                # crowd out the cleanup that would retire its expired work.
                or_(
                    WorkflowOperationRecord.operation_type.in_(
                        _OPERATIONS_ALLOWED_DURING_TASK_DELETION
                    ),
                    select(AssignmentRecord.id).where(
                        AssignmentRecord.id == WorkflowOperationRecord.assignment_id,
                        AssignmentRecord.teacher_id == WorkflowOperationRecord.owner_id,
                        AssignmentRecord.deletion_requested_at.is_(None),
                    ).exists(),
                ),
                *filters,
                or_(WorkflowOperationRecord.operation_type.not_in(BULK_WORKLOAD_TYPES),
                    ~owner_running_predicate(WorkflowOperationRecord.owner_id)),
                WorkflowOperationRecord.status.in_(("pending", "running")),
                or_(
                    WorkflowOperationRecord.operation_type.not_in(
                        tuple(DELAYED_SOURCE_OPERATION_TYPES)
                    ),
                    WorkflowOperationRecord.expires_at.is_(None),
                    WorkflowOperationRecord.expires_at <= now,
                ),
                or_(
                    WorkflowOperationRecord.lease_owner.is_(None),
                    WorkflowOperationRecord.lease_expires_at < now,
                ),
            )
            .order_by(WorkflowOperationRecord.updated_at.asc())
            .limit(limit)
        ).all()
        return [_detach_operation(row) for row in rows]


def upsert_student_presentation(
    *, assignment_id: str, student_id: str, display_student_id: str,
    display_name: str, source_filename: str | None = None,
    identity_match_method: str | None = None, identity_status: str = "needs_review",
    is_active: bool = True,
) -> AssignmentStudentPresentationRecord:
    now = time.time()
    with session_scope() as session:
        assignment = session.scalar(
            select(AssignmentRecord)
            .where(
                AssignmentRecord.id == assignment_id,
                AssignmentRecord.deletion_requested_at.is_(None),
            )
            .with_for_update()
        )
        if assignment is None:
            raise NotFound("assignment")
        row = session.scalar(
            select(AssignmentStudentPresentationRecord).where(
                AssignmentStudentPresentationRecord.assignment_id == assignment_id,
                AssignmentStudentPresentationRecord.student_id == student_id,
            )
        )
        if row is None:
            row = AssignmentStudentPresentationRecord(
                id=_new_id("sp"), assignment_id=assignment_id, student_id=student_id,
                display_student_id=display_student_id, display_name=display_name,
                source_filename=source_filename,
                identity_match_method=identity_match_method,
                identity_status=identity_status, is_active=is_active,
                created_at=now, updated_at=now,
            )
            session.add(row)
        else:
            row.display_student_id = display_student_id
            row.display_name = display_name
            row.source_filename = source_filename
            row.identity_match_method = identity_match_method
            row.identity_status = identity_status
            row.is_active = is_active
            row.updated_at = now
        session.flush()
        return _detach_student(row)


def list_student_presentations(
    assignment_id: str,
) -> dict[str, AssignmentStudentPresentationRecord]:
    with session_scope() as session:
        rows = session.scalars(
            select(AssignmentStudentPresentationRecord)
            .join(
                AssignmentRecord,
                AssignmentRecord.id
                == AssignmentStudentPresentationRecord.assignment_id,
            )
            .where(
                AssignmentStudentPresentationRecord.assignment_id == assignment_id,
                AssignmentRecord.deletion_requested_at.is_(None),
            )
        ).all()
        return {row.student_id: _detach_student(row) for row in rows}


def set_answer_review_status(answer_id: str, review_status: str) -> None:
    now = time.time()
    with session_scope() as session:
        row = session.get(SubmissionAnswerPresentationRecord, answer_id)
        if row is None:
            session.add(SubmissionAnswerPresentationRecord(
                answer_id=answer_id, review_status=review_status, updated_at=now
            ))
        else:
            row.review_status = review_status
            row.updated_at = now


def answer_review_statuses(answer_ids: Iterable[str]) -> dict[str, str]:
    ids = list(answer_ids)
    if not ids:
        return {}
    with session_scope() as session:
        rows = session.scalars(
            select(SubmissionAnswerPresentationRecord).where(
                SubmissionAnswerPresentationRecord.answer_id.in_(ids)
            )
        ).all()
        return {row.answer_id: row.review_status for row in rows}


def current_source_answer_review_fields(
    assignment_id: str, *, owner_id: str, source_ids: Iterable[str],
    manual_container_source_id: str | None = None,
) -> list:
    """Batch current review facts without transferring answer bodies to Python.

    Keep blank detection identical to Python str.strip(), including Unicode
    whitespace. SQLite calls the two-argument function trim; PostgreSQL btrim.
    The outer join retains empty revisions so missing questions remain visible.
    Manual count handoff may associate several students with a container source.
    """
    ids = list(source_ids)
    if not ids:
        return []
    whitespace = " \t\n\r\v\f\x1c\x1d\x1e\x1f\x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"
    with session_scope() as session:
        trim = func.btrim if session.get_bind().dialect.name == "postgresql" else func.trim
        source_id = AssignmentStudentPresentationRecord.source_id
        if manual_container_source_id:
            source_id = case((AssignmentStudentPresentationRecord.identity_match_method == "manual_review",
                              func.coalesce(source_id, manual_container_source_id)), else_=source_id)
        return list(session.execute(
            select(
                source_id.label("source_id"),
                SubmissionRecord.student_id,
                SubmissionAnswerRecord.id,
                SubmissionAnswerRecord.answer_key,
                SubmissionAnswerRecord.q_id,
                SubmissionAnswerRecord.number,
                SubmissionAnswerRecord.type,
                SubmissionAnswerRecord.flag,
                (func.length(trim(SubmissionAnswerRecord.content, whitespace)) > 0).label("has_content"),
                SubmissionAnswerPresentationRecord.review_status,
            )
            .select_from(SubmissionRecord)
            .join(AssignmentRecord, AssignmentRecord.id == SubmissionRecord.assignment_id)
            .join(AssignmentStudentPresentationRecord, and_(
                AssignmentStudentPresentationRecord.assignment_id == SubmissionRecord.assignment_id,
                AssignmentStudentPresentationRecord.student_id == SubmissionRecord.student_id,
            ))
            .outerjoin(SubmissionAnswerRecord, SubmissionAnswerRecord.revision_id == SubmissionRecord.current_revision_id)
            .outerjoin(SubmissionAnswerPresentationRecord, SubmissionAnswerPresentationRecord.answer_id == SubmissionAnswerRecord.id)
            .where(
                SubmissionRecord.assignment_id == assignment_id,
                SubmissionRecord.current_revision_id.is_not(None),
                AssignmentRecord.teacher_id == owner_id,
                AssignmentRecord.deletion_requested_at.is_(None),
                AssignmentStudentPresentationRecord.is_active.is_(True),
                source_id.in_(ids),
            )
            .order_by(SubmissionAnswerRecord.id)
        ))


def save_run_setup(
    *, grading_run_id: str, assignment_id: str, owner_id: str,
    setup: dict, fingerprint: str, input_manifest: dict | None = None,
) -> GradingRunSetupRecord:
    with session_scope() as session:
        row = session.get(GradingRunSetupRecord, grading_run_id)
        if row is None:
            row = GradingRunSetupRecord(
                grading_run_id=grading_run_id, assignment_id=assignment_id,
                owner_id=owner_id, setup=setup,
                input_manifest=input_manifest or {}, fingerprint=fingerprint,
                created_at=time.time(),
            )
            session.add(row)
            session.flush()
        return _detach_run_setup(row)


def get_run_setup(grading_run_id: str) -> GradingRunSetupRecord | None:
    with session_scope() as session:
        row = session.get(GradingRunSetupRecord, grading_run_id)
        return _detach_run_setup(row) if row is not None else None


def delete_artifact_manifest_atomic(
    *, assignment_id: str, owner_id: str, result_version: int, expected_revision: int,
) -> None:
    """Remove report download metadata, preserving grading runs and reviews."""
    with session_scope() as session:
        workflow = session.scalar(
            select(AssignmentWorkflowRecord).where(
                AssignmentWorkflowRecord.assignment_id == assignment_id,
                AssignmentWorkflowRecord.owner_id == owner_id,
            ).with_for_update()
        )
        if workflow is None:
            raise NotFound("workflow")
        _lock_live_assignment(session, assignment_id=assignment_id, owner_id=owner_id)
        # Fence the facade's historical-status check against concurrent edits
        # or generation, which use this same workflow lock and revision.
        if workflow.workflow_revision != expected_revision:
            raise VersionConflict("workflow_revision_conflict")
        row = session.scalar(select(ResultArtifactManifestRecord).where(
            ResultArtifactManifestRecord.assignment_id == assignment_id,
            ResultArtifactManifestRecord.owner_id == owner_id,
            ResultArtifactManifestRecord.result_version == result_version,
        ))
        if row is None:
            raise NotFound("artifact_manifest")
        session.delete(row)


def list_artifact_manifests(
    assignment_id: str, *, owner_id: str
) -> list[ResultArtifactManifestRecord]:
    with session_scope() as session:
        rows = session.scalars(
            select(ResultArtifactManifestRecord)
            .where(
                ResultArtifactManifestRecord.assignment_id == assignment_id,
                ResultArtifactManifestRecord.owner_id == owner_id,
            )
            .order_by(ResultArtifactManifestRecord.result_version.desc())
        ).all()
        return [_detach_artifact(row) for row in rows]


def get_artifact_manifest(
    assignment_id: str, result_version: int, *, owner_id: str
) -> ResultArtifactManifestRecord:
    with session_scope() as session:
        row = session.scalar(
            select(ResultArtifactManifestRecord).where(
                ResultArtifactManifestRecord.assignment_id == assignment_id,
                ResultArtifactManifestRecord.result_version == result_version,
                ResultArtifactManifestRecord.owner_id == owner_id,
            )
        )
        if row is None:
            raise NotFound("artifact_manifest")
        return _detach_artifact(row)


def _copy_record(row, cls):
    return cls(**{column.name: getattr(row, column.name) for column in cls.__table__.columns})


def _detach_workflow(row: AssignmentWorkflowRecord) -> AssignmentWorkflowRecord:
    return _copy_record(row, AssignmentWorkflowRecord)


def _detach_operation(row: WorkflowOperationRecord) -> WorkflowOperationRecord:
    return _copy_record(row, WorkflowOperationRecord)


def _detach_student(row: AssignmentStudentPresentationRecord) -> AssignmentStudentPresentationRecord:
    return _copy_record(row, AssignmentStudentPresentationRecord)


def _detach_run_setup(row: GradingRunSetupRecord) -> GradingRunSetupRecord:
    return _copy_record(row, GradingRunSetupRecord)


def _detach_artifact(row: ResultArtifactManifestRecord) -> ResultArtifactManifestRecord:
    return _copy_record(row, ResultArtifactManifestRecord)
