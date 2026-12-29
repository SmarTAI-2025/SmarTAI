"""Normalized implementation of the Figma task presentation contract.

``task_id`` is the normalized assignment id.  This service translates between
the presentation DTO expected by the React app and the existing
course/assignment/submission/grading repositories.  It intentionally does not
recreate the removed TaskStore or JobStore.
"""
from __future__ import annotations
from backend.services.submission_work_budget import local_slot, create_work_task, gather_work
from backend.config import settings
from backend.llm.concurrency import review_save_priority
from backend.llm.image_capability import can_attempt_images

import asyncio
import hashlib
import json
import logging
import math
import re
import time
import uuid
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from backend.agents.ingest_agent import (
    SubmissionSourceParseResult,
    normalize_submission_source_identities,
    native_submission_result,
    recover_native_submission_result,
    extract_problems,
    parse_student_answer_sources,
    parse_student_answer_sources_from_ocr_markdown,
)
from backend.db import (
    assignment_repository,
    course_repository,
    file_repository,
    grading_repository,
    source_outcome_repository,
    source_storage_repository,
    submission_repository,
    workflow_repository,
)
from backend.db.models import (
    AssignmentQuestionRecord,
    AssignmentRecord,
    AssignmentTagRecord,
    CourseRecord,
    GradeResultRecord,
    GradingRunRecord,
    SubmissionAnswerRecord,
    SubmissionRecord,
    SubmissionRevisionRecord,
    UserRecord,
    TagRecord,
)
from backend.db.execution_admission import WORKLOAD_TYPES
from backend.db.file_repository import get_file
from backend.db.session import session_scope
from backend.domain import education
from backend.domain.grading_review import result_score_review_reason, teacher_resolved_review
from backend.domain.confidence_policy import confidence_needs_attention, confidence_value, question_issue_blocks_progress
from backend.domain.question_types import normalize_question_type, require_question_type
from backend.services.question_preparation_diagnostics import (
    current_programming_test_issues,
    retire_default_max_score_review,
)
from backend.services.question_matching import QUESTION_IDENTIFIER_CONFLICT_FLAGS, transcribed_answer_match
from backend.services.review_diagnostics import public_answer_diagnostics
from backend.recognition.quality import has_unreadable_marker
from backend.services.question_preparation_diagnostics import effective_question_issues as _effective_question_issues
from backend.domain.errors import (
    SUBMISSION_RESULT_SAVE_ERRORS,
    DomainError,
    DuplicateActiveRun,
    InvalidTransition,
    LeaseLost,
    NotFound,
    SourceStorageIntegrityFailed,
    SourceStorageWriteFailed,
    ValidationError,
    VersionConflict,
)
from backend.domain.source_outcomes import (
    safe_source_diagnostic, source_requires_reupload, submission_failure_code, unresolved_source_code,
)
from backend.domain.source_storage import (
    DELAYED_SOURCE_OPERATION_TYPES,
    TASK_DELETE_OPERATION,
)
from backend.models import ProblemInfo, TaskGradingSetup, is_programming_question_type
from backend.models import User
from backend.llm.registry import (
    resolve_owner_default_provider,
    resolve_owner_default_provider_id,
)
from backend.progress.tracker import get_or_create_reporter, get_reporter, matches_claim, remove_reporter
from backend.services import grading_runs
from backend.services.programming_submission_mapping import SOURCE_LANGUAGE_FLAGS, NATIVE_SOURCE_MAPPING_VERSION, filename_question_id, is_source_file, may_contain_source
from backend.services.question_sources import read_question_source
from backend.services.recognition_timeouts import SOURCE_TIMEOUT_PROFILE
from backend.services.submission_archive_ownership import MULTIPLE_SOURCE_FILES, document_question_scopes, reconcile_archive_results
from backend.services.submission_work_budget import submission_work_budget, current_budget
from backend.services.background_errors import (
    SAFE_BACKGROUND_ERROR_CODES,
    classify_background_error,
    is_retryable_background_error,
    safe_background_error_code,
)
from backend.services.programming_test_contract import ProgrammingCaseError, adapt_programming_cases
from backend.services.result_artifacts import (
    ARTIFACT_SCHEMA_VERSION,
    artifact_download_filename,
    artifact_fingerprint,
    build_artifact_bundle,
    build_artifact_files,
    build_artifact_manifest,
    is_artifact_enabled,
    is_current_artifact_manifest,
)
from backend.services.question_structure import (
    MajorQuestionStructureV1,
    QuestionRubricValidationError,
    RubricPointSummaryV1,
    build_major_question_structure,
    printed_part_score,
    scoring_stem,
    summarize_rubric_points,
    validate_rubric_points,
)
from backend.services.submission_source_pipeline import (
    BOUNDARY_REVIEW_FLAG,
    ClassZipPaused,
    PreparedSubmissionSource,
    attach_submission_recognition,
    failed_pdf_without_identity,
    failure_phase_for_code,
    prepare_submission_sources,
)
from backend.services.stage_provider_routing import (
    baidu_ocr_credential_id,
    assert_grading_routes_supported,
    build_owner_baidu_ocr_skill,
    resolve_stage_provider_route,
    stage_provider_configuration_fingerprint,
)
from backend.skills.ocr_ingest import LLMVisionOCRSkill
from backend.storage import get_storage
from backend.tools.file_processing import (
    ARCHIVE_EXTENSIONS,
    SUBMISSION_UPLOAD_MAX_BYTES,
    extract_text_from_upload,
    infer_upload_content_type,
)


SYSTEM_COURSE_CODE = "__SMARTAI_UNASSIGNED__"
SYSTEM_COURSE_NAME = "SmarTAI Workspace"
_SAFE_ERROR_CODES = SAFE_BACKGROUND_ERROR_CODES
_AUXILIARY_QUESTION_OPERATION_TYPES = {"material_import", "ai_completion"}
_OPERATION_PUBLICATION_TTL_SECONDS = 60
_MATERIAL_PLAN_REVIEW_TTL_SECONDS = 2 * 60 * 60
logger = logging.getLogger(__name__)

_QUESTION_PREPARATION_RETRY_FROZEN_FIELDS = (
    "contract_version",
    "owner_id",
    "task_id",
    "operation_type",
    "input_hash",
    "source_tokens",
    "source_refs",
    "source_content_hashes",
    "source_text_hashes",
    "requested_workflow_revision",
    "replace_confirmed",
    "generation_policy",
    "score_policy",
    "recognition_provider_id",
    "provider_configuration_fingerprint",
    "provider_capability",
    "prepared_source_provider_ids",
    "model_retry_origin",
)


def _hash_json(value: Any) -> str:
    body = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _registry_provider(registry, provider_id: str, owner_id: str):
    getter = getattr(registry, "get", None)
    if callable(getter):
        return getter(provider_id)
    default_id = resolve_owner_default_provider_id(owner_id, registry)
    return (
        resolve_owner_default_provider(owner_id, registry)
        if default_id == provider_id
        else None
    )


def _ensure_system_course(owner_id: str) -> str:
    with session_scope() as session:
        existing = session.scalar(
            select(CourseRecord).where(
                CourseRecord.teacher_id == owner_id,
                CourseRecord.code == SYSTEM_COURSE_CODE,
            )
        )
        if existing is not None:
            return existing.id
        now = time.time()
        course_id = f"course_system_{uuid.uuid4().hex[:10]}"
        session.add(CourseRecord(
            id=course_id,
            name=SYSTEM_COURSE_NAME,
            code=SYSTEM_COURSE_CODE,
            description="Internal course for tasks without a selected course.",
            teacher_id=owner_id,
            created_at=now,
            updated_at=now,
        ))
        return course_id


def create_task(
    *, owner_id: str, name: str, semester_id: str | None, course_id: str | None,
    idempotency_key: str, tag_ids: list[str] | None = None, question_source_task_id: str | None = None,
) -> dict:
    normalized_name = name.strip()
    if not normalized_name:
        raise ValidationError("task_name_required")
    if not idempotency_key or len(idempotency_key) > 160:
        raise ValidationError("idempotency_key_required")
    request_hash = _hash_json({
        "name": normalized_name,
        "semester_id": semester_id,
        "course_id": course_id,
        "tag_ids": sorted(set(tag_ids or [])),
        **({"question_source_task_id": question_source_task_id} if question_source_task_id else {}),
    })
    from backend.services.task_creation import create_task_bundle

    assignment_id, _created = create_task_bundle(
        owner_id=owner_id,
        name=normalized_name,
        semester_id=semester_id,
        course_id=course_id,
        tag_ids=tag_ids or [],
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        system_course_code=SYSTEM_COURSE_CODE,
        system_course_name=SYSTEM_COURSE_NAME,
        question_source_task_id=question_source_task_id,
    )
    return get_task(task_id=assignment_id, owner_id=owner_id, full=False)


def update_task(
    *, task_id: str, owner_id: str, name: str | None = None,
    semester_id: str | None | object = ..., course_id: str | None | object = ...,
    tag_ids: list[str] | None = None,
    expected_metadata: dict | None = None,
) -> dict:
    assignment_repository.get_assignment(task_id, actor_id=owner_id)
    changes: dict[str, Any] = {}
    if name is not None:
        normalized_name = name.strip()
        if not normalized_name:
            raise ValidationError("task_name_required")
        changes["name"] = normalized_name
    if course_id is not ...:
        resolved_course = course_id or _ensure_system_course(owner_id)
        course_repository.get_course(resolved_course, actor_id=owner_id)
        changes["course_id"] = resolved_course
    with session_scope() as session:
        # SQLite has no SELECT FOR UPDATE. Serialize this small metadata write
        # before reading the baseline, as the row lock does on PostgreSQL.
        if session.get_bind().dialect.name == "sqlite":
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        # Match deletion/report generation's workflow -> assignment lock order.
        workflow = session.scalar(select(workflow_repository.AssignmentWorkflowRecord).where(
            workflow_repository.AssignmentWorkflowRecord.assignment_id == task_id,
            workflow_repository.AssignmentWorkflowRecord.owner_id == owner_id,
        ).with_for_update())
        if workflow is None:
            raise NotFound("workflow")
        row = session.scalar(select(AssignmentRecord).where(
            AssignmentRecord.id == task_id,
            AssignmentRecord.teacher_id == owner_id,
            AssignmentRecord.deletion_requested_at.is_(None),
        ).with_for_update())
        if row is None:
            raise NotFound("assignment")
        current_tags = sorted(session.scalars(select(AssignmentTagRecord.tag_id).where(
            AssignmentTagRecord.assignment_id == task_id,
        )))
        course = session.get(CourseRecord, row.course_id)
        current = dict(name=row.name, semester_id=workflow.semester_id,
                       course_id=None if course.code == SYSTEM_COURSE_CODE else row.course_id,
                       tag_ids=current_tags)
        touched = set(changes)
        if semester_id is not ...:
            touched.add("semester_id")
        if tag_ids is not None:
            touched.add("tag_ids")
        if expected_metadata is not None:
            expected = {**expected_metadata, "tag_ids": sorted(set(expected_metadata["tag_ids"]))}
            if any(expected.get(key) != current[key] for key in touched):
                raise VersionConflict("Task details changed. Review the latest values before saving.", code="task_metadata_conflict")
        if tag_ids is not None:
            unique_tags = sorted(set(tag_ids))
            valid = set(session.scalars(select(TagRecord.id).where(
                TagRecord.owner_id == owner_id, TagRecord.id.in_(unique_tags),
            )))
            if valid != set(unique_tags):
                raise ValidationError("tags_unavailable")
            session.execute(delete(AssignmentTagRecord).where(AssignmentTagRecord.assignment_id == task_id))
            session.add_all([AssignmentTagRecord(assignment_id=task_id, tag_id=tag_id, assigned_at=time.time()) for tag_id in unique_tags])
        for key, value in changes.items():
            setattr(row, key, value)
        if semester_id is not ...:
            workflow.semester_id = semester_id
            workflow.updated_at = time.time()
        # Metadata must not invalidate running recognition or grading work.
        row.version += 1
        row.updated_at = time.time()
    return get_task(task_id=task_id, owner_id=owner_id, full=False)


def delete_task(*, task_id: str, owner_id: str) -> dict[str, Any]:
    """Logically remove a task and enqueue restart-safe physical cleanup.

    The request is idempotent and is accepted for every workflow state.  The
    parent assignment remains only as an internal tombstone until task-owned
    files and outstanding upload reservations are confirmed absent; its final
    database cascade then removes questions, submissions, answers, grading
    results, reviews, workflow state, and report manifests.
    """
    now = time.time()
    reporter_ids: set[str] = set()
    with session_scope() as session:
        workflow = session.scalar(
            select(workflow_repository.AssignmentWorkflowRecord)
            .where(
                workflow_repository.AssignmentWorkflowRecord.assignment_id
                == task_id,
                workflow_repository.AssignmentWorkflowRecord.owner_id == owner_id,
            )
            .with_for_update()
        )
        assignment = session.scalar(
            select(AssignmentRecord)
            .where(
                AssignmentRecord.id == task_id,
                AssignmentRecord.teacher_id == owner_id,
            )
            .with_for_update()
        )
        if assignment is None:
            raise NotFound("assignment")
        reporter_ids.update(str(operation_id) for operation_id in session.scalars(
            select(workflow_repository.WorkflowOperationRecord.id).where(
                workflow_repository.WorkflowOperationRecord.assignment_id
                == task_id,
                workflow_repository.WorkflowOperationRecord.owner_id == owner_id,
            )
        ))
        reporter_ids.update(str(run_id) for run_id in session.scalars(
            select(GradingRunRecord.id).where(
                GradingRunRecord.assignment_id == task_id,
                GradingRunRecord.teacher_id == owner_id,
            )
        ))
        existing = session.scalar(
            select(workflow_repository.WorkflowOperationRecord)
            .where(
                workflow_repository.WorkflowOperationRecord.assignment_id
                == task_id,
                workflow_repository.WorkflowOperationRecord.owner_id == owner_id,
                workflow_repository.WorkflowOperationRecord.operation_type
                == TASK_DELETE_OPERATION,
            )
            .limit(1)
        )
        if assignment.deletion_requested_at is None:
            assignment.deletion_requested_at = now
            assignment.updated_at = now
            assignment.version += 1
            if workflow is not None:
                # Fence any raw upload reserved against the previous epoch.
                workflow.source_lifecycle_epoch += 1
                workflow.updated_at = now
        if existing is None:
            operation_id = f"op_{uuid.uuid4().hex}"
            existing = workflow_repository.WorkflowOperationRecord(
                id=operation_id,
                assignment_id=task_id,
                owner_id=owner_id,
                operation_type=TASK_DELETE_OPERATION,
                input_hash=hashlib.sha256(
                    f"task-delete:{task_id}".encode("utf-8")
                ).hexdigest(),
                attempt=1,
                status="pending",
                payload={"schema": 1},
                progress={"state": "pending", "retry_count": 0},
                expires_at=now,
                created_at=now,
                updated_at=now,
            )
            session.add(existing)
            session.flush()
        reporter_ids.add(existing.id)
        response = {
            "status": "deletion_pending",
            "task_id": task_id,
            "cleanup_operation_id": existing.id,
        }
    # Reporters are rebuildable views over durable operation/run rows and may
    # contain student ids or question ids. Purge every known task reporter only
    # after the tombstone commits, so an accepted delete leaves no local RAM
    # copy even while physical object cleanup continues in the background.
    for reporter_id in reporter_ids:
        remove_reporter(reporter_id)
    return response


def collection_fields(record):
    return {"code": record.code, "soft_due": record.soft_due, "hard_due": record.hard_due,
            "allow_student_grading": record.allow_student_grading,
            "late_factor": record.late_factor, "has_roster": record.has_roster,
            "show_prepared_rubric": record.show_prepared_rubric, "show_rubric": record.show_rubric}


def list_tasks(*, owner_id: str) -> dict[str, dict]:
    with session_scope() as session:
        assignments = session.scalars(
            select(AssignmentRecord)
            .where(
                AssignmentRecord.teacher_id == owner_id,
                AssignmentRecord.deletion_requested_at.is_(None),
            )
            .order_by(AssignmentRecord.updated_at.desc())
        ).all()
        ids = [row.id for row in assignments]
    output: dict[str, dict] = {}
    for task_id in ids:
        try:
            output[task_id] = get_task(task_id=task_id, owner_id=owner_id, full=False)
        except NotFound:
            continue
    return output


def get_task(*, task_id: str, owner_id: str, full: bool = True, _include_source_rows: bool = False,
             _include_code_output: bool = False) -> dict:
    assignment = assignment_repository.get_assignment(task_id, actor_id=owner_id)
    try:
        workflow = workflow_repository.get_live_workflow(
            task_id, owner_id=owner_id
        )
    except NotFound:
        workflow = workflow_repository.ensure_workflow(
            assignment_id=task_id, owner_id=owner_id
        )
    workflow = _reconcile_terminal_active_operation(
        task_id=task_id, owner_id=owner_id, workflow=workflow
    )
    questions = assignment_repository.list_questions(task_id, teacher_id=owner_id)
    submissions = _active_submissions(task_id, owner_id)
    runs = grading_repository.list_runs_for_assignment(task_id, actor_id=owner_id)
    # Until replacement questions commit, the old grading pointer is retained
    # for history. Its errors and review queue do not own the new preparation.
    latest_run = _current_grading_run(workflow, runs)
    if workflow.presentation_status == "extracting_problems" and latest_run and latest_run.status in {
        "failed", "partial_failed", "cancelled",
    }:
        latest_run = None
    paused_status = _manual_pause_status(workflow)
    grading_error_code = _workflow_grading_failure_code(workflow, latest_run)
    status = paused_status or ("error" if grading_error_code else _presentation_status(workflow, questions, submissions, latest_run))
    from backend.services.linked_questions import question_lock_state
    selected_docs = _selected_knowledge(task_id, owner_id)
    tag_ids = _get_task_tags(task_id, owner_id)
    student_data = _serialize_student_data(task_id, owner_id, submissions, questions) if full else None
    source_summary, source_rows = _submission_source_projection(workflow, owner_id, current_students=student_data, questions=questions)
    incomplete_submissions = status in {"submissions_ready", "grading_setup"} and bool(source_summary["failed"] or source_summary["pending"])
    submission_error_code = None
    if incomplete_submissions or (status == "error" and workflow.parse_job_id
            and workflow.last_failed_job_id == workflow.parse_job_id and source_summary["failed"]):
        causes = {row["reason_code"] for row in source_rows if row["status"] == "failed"}
        # Correct older snapshots that promoted a member error. Retain independent
        # operation-level errors such as a deadline or an interrupted commit.
        # An active file may also hit the memory limit. Unread members
        # make the memory stop a job-level reason even in a mixed batch.
        memory_stop = workflow.error_code == "submission_memory_busy" and source_summary["pending"]
        if incomplete_submissions or (workflow.error_code in causes and not memory_stop):
            submission_error_code = submission_failure_code(causes)
    if incomplete_submissions:
        status = "error"
    attention = not paused_status and bool(
        workflow.error_code
        or source_summary["failed"]
        or source_summary["identity_needs_review"]
        or any(row["unknown_question_ids"] for row in source_rows)
        or (latest_run and latest_run.status in {"failed", "partial_failed"})
        or (latest_run and grading_repository.has_review_queue_items(latest_run.id))
    )
    final_version = max(
        workflow.final_result_version,
        1 if latest_run and latest_run.released_at is not None else 0,
    )
    final_result_dirty = _final_result_is_dirty(runs, latest_run)
    from backend.services.shared_connections import public_id_for_saved_selection

    payload: dict[str, Any] = {
        "task_id": assignment.id,
        "name": assignment.name,
        "owner_id": assignment.teacher_id,
        **question_lock_state(workflow),
        "status": status,
        "workflow_revision": workflow.workflow_revision,
        "semester_id": workflow.semester_id,
        "course_id": None if _is_system_course(assignment.course_id) else assignment.course_id,
        "tag_ids": tag_ids,
        "needs_attention": attention,
        "extract_job_id": workflow.extract_job_id,
        "parse_job_id": workflow.parse_job_id,
        "grading_job_id": latest_run.id if latest_run else workflow.grading_job_id,
        "last_failed_job_id": (
            latest_run.id if grading_error_code and latest_run else workflow.parse_job_id if incomplete_submissions else workflow.last_failed_job_id
        ),
        "problem_file_name": workflow.problem_file_name,
        "submission_file_name": workflow.submission_file_name,
        "pending_submission_file_name": workflow.pending_submission_file_name,
        "submission_identity_mode": workflow.submission_identity_mode,
        "submission_roster_name": workflow.submission_roster_name,
        "question_recognition_provider_id": public_id_for_saved_selection(workflow.question_recognition_provider_id),
        "submission_recognition_provider_id": public_id_for_saved_selection(workflow.submission_recognition_provider_id),
        "reference_file_name": workflow.reference_file_name,
        "test_cases_file_name": workflow.test_cases_file_name,
        "reference_parse_job_id": None,
        "test_cases_parse_job_id": None,
        "ai_completion_job_id": None,
        "last_ai_completion_job_id": None,
        "ai_completion_error": None,
        "grading_setup_configured": workflow.grading_setup is not None,
        "final_result_version": final_version,
        "final_result_updated_at": workflow.final_result_updated_at or (
            latest_run.released_at if latest_run else None
        ),
        "final_result_dirty": final_result_dirty,
        "analysis_status": workflow.analysis_status,
        "analysis_result_version": workflow.analysis_result_version,
        "analysis_generated_at": workflow.analysis_generated_at,
        "analysis_error": workflow.analysis_error_code,
        "problem_count": len(questions),
        "student_count": len(submissions),
        "manual_question_count_required": not questions and _manual_count_required(workflow, "question"),
        "manual_student_count_required": not submissions and _manual_count_required(workflow, "student"),
        "submission_source_summary": source_summary,
        "kb_docs": selected_docs,
        "kb_doc_count": len(selected_docs),
        "error": None if paused_status else grading_error_code or submission_error_code or workflow.error_code,
        "created_at": assignment.created_at,
        "updated_at": max(assignment.updated_at, workflow.updated_at),
    }
    from backend.db.models import TaskCollection
    with session_scope() as session:
        collection = session.get(TaskCollection, task_id)
        if collection:
            payload["collection"] = collection_fields(collection)
    if full:
        math_plans = _math_plans_for_projection(
            latest_run.id if latest_run else None, questions,
            grading_setup=workflow.grading_setup or {},
        )
        payload["problem_data"] = {
            question.q_id: _serialize_problem(
                question, math_plan=math_plans.get(question.q_id),
                feedback_language=(workflow.grading_setup or {}).get("feedback_language", "zh"),
            ) for question in questions
        }
        if _include_code_output:
            from backend.domain.code_output import code_output_data
            for question in questions:
                if descriptor := code_output_data(question):
                    row = payload["problem_data"][question.q_id]
                    row["code_output"] = descriptor
                    if draft := question.source["presentation"].get("rubric_draft"):
                        row["rubric_draft"] = draft
        payload["student_data"] = {} if incomplete_submissions else student_data
    if full or _include_source_rows:
        payload["submission_sources"] = source_rows
    return payload


def _submission_source_projection(workflow, owner_id: str, *, current_students=None, questions=None) -> tuple[dict[str, int], list[dict]]:
    empty = {
        "uploaded": 0,
        "parsed": 0,
        "failed": 0,
        "identity_needs_review": 0,
        "pending": 0,
    }
    if not workflow.parse_job_id:
        return empty, []
    try:
        operation = workflow_repository.get_operation(
            workflow.parse_job_id, owner_id=owner_id
        )
        results = source_outcome_repository.list_source_results(
            operation_id=operation.id,
            owner_id=owner_id,
            attempt=operation.attempt,
        )
    except NotFound:
        return empty, []

    presentations = workflow_repository.list_student_presentations(workflow.assignment_id)
    inactive_sources = {item.source_id for item in presentations.values() if not item.is_active and item.source_id}
    inactive_sources -= {item.source_id for item in presentations.values() if item.is_active and item.source_id}
    resolved_identity_sources = {
        presentation.source_id
        for presentation in presentations.values()
        if presentation.source_id and presentation.identity_status == "matched"
    }
    manual_review = operation.operation_type == "submission_manual_review"
    from backend.services.submission_source_state import load_source_states
    source_states = load_source_states(operation)
    question_sources = (operation.checkpoint or {}).get("question_attachment_sources", {})
    attachment_owners = {member: anchor for anchor, bindings in question_sources.items() for member in bindings.values()}
    inactive_sources.update(member for member, anchor in attachment_owners.items() if anchor in inactive_sources)
    resolved_identity_sources.update(member for member, anchor in attachment_owners.items() if anchor in resolved_identity_sources)
    manual_container = (operation.checkpoint or {}).get("manual_student_container_source_id") if manual_review else None
    def current_source_id(presentation):
        return presentation.source_id or (manual_container if presentation.identity_match_method == "manual_review" else None)
    # Recognition checkpoints are immutable history. Once attached, review
    # edits and confirmations on the current submission are authoritative.
    current_diagnostics = {}
    diagnostic_sources = {result.source.id for result in results}
    if diagnostic_sources and operation.status not in {"pending", "running"}:
        answers_by_source = defaultdict(list)
        if current_students is None:
            # Manual count handoff can put several students in one container.
            # Detect duplicate assignments within each student before grouping by source.
            fields_by_student = defaultdict(list)
            for answer in workflow_repository.current_source_answer_review_fields(
                workflow.assignment_id, owner_id=owner_id, source_ids=diagnostic_sources,
                manual_container_source_id=manual_container,
            ):
                fields = fields_by_student[(answer.source_id, answer.student_id)]
                if answer.id is not None:
                    fields.append(answer)
            if questions is None:
                questions = assignment_repository.list_questions(workflow.assignment_id, teacher_id=owner_id)
            for (source_id, _student_id), answers in fields_by_student.items():
                answers_by_source[source_id].extend(_serialize_review_answers(
                    answers, {answer.id: answer.review_status or "pending" for answer in answers},
                    questions, diagnostics_only=True,
                ))
        else:
            for presentation in presentations.values():
                student = current_students.get(presentation.display_student_id)
                source_id = current_source_id(presentation)
                if presentation.is_active and source_id in diagnostic_sources and student is not None:
                    answers_by_source[source_id].extend(student["stu_ans"])
        for anchor, bindings in question_sources.items():
            if anchor in answers_by_source:
                answers = answers_by_source.pop(anchor)
                for member in {anchor, *bindings.values()}:
                    answers_by_source[member] = []
                for answer in answers:
                    answers_by_source[bindings.get(answer["q_id"], anchor)].append(answer)
        current_diagnostics = {source_id: public_answer_diagnostics(answers, limit=None)
                               for source_id, answers in answers_by_source.items()}
    manually_resolved_sources = set()
    if manual_review:
        identities_by_source = defaultdict(list)
        for presentation in presentations.values():
            if presentation.is_active:
                identities_by_source[current_source_id(presentation)].append(presentation.identity_status == "matched")
        manually_resolved_sources = {
            source_id for source_id, diagnostics in current_diagnostics.items()
            if all(identities_by_source.get(attachment_owners.get(source_id, source_id), [False]))
            and not public_answer_diagnostics(diagnostics, limit=None, required_only=True)
        }
    rows: list[dict] = []
    summary = dict(empty)
    manifest = (operation.payload or {}).get("class_zip") or {}
    member_sizes = manifest.get("sizes") or []
    same_questions = questions and (operation.payload or {}).get("question_snapshot") == [
        [q.id, q.version] for q in questions]
    question_ids = {q.q_id for q in questions} if same_questions else set()
    for result in results:
        if result.source.id in inactive_sources:
            continue
        outcome = result.outcome
        terminal_without_outcome = (
            outcome is None and operation.status not in {"pending", "running"}
        )
        safe_reason, safe_phase = (
            safe_source_diagnostic(
                outcome.status,
                outcome.stable_error_code,
                outcome.failure_phase,
            )
            if outcome is not None
            else safe_source_diagnostic(
                "parse_failed",
                unresolved_source_code(operation.error_code),
                failure_phase_for_code(unresolved_source_code(operation.error_code)),
            )
            if terminal_without_outcome
            else (None, None)
        )
        if manual_review and outcome is not None and result.source.id not in manually_resolved_sources:
            internal_status = outcome.status
            external_status = "manual_review"
            summary["manual_review"] = summary.get("manual_review", 0) + 1
        elif manual_review and outcome is not None:
            external_status = "parsed"
            internal_status = outcome.status
            summary["parsed"] += 1
        elif terminal_without_outcome:
            external_status = "failed"
            internal_status = "parse_failed"
            summary["failed"] += 1
        elif outcome is None:
            external_status = "processing"
            internal_status = "pending"
            summary["pending"] += 1
        elif outcome.status == "parsed":
            external_status = "parsed"
            internal_status = outcome.status
            summary["parsed"] += 1
        elif (
            outcome.status == "identity_conflict"
            and result.source.id in resolved_identity_sources
        ):
            external_status = "parsed"
            internal_status = outcome.status
            summary["parsed"] += 1
        elif outcome.status == "identity_conflict":
            external_status = "identity_needs_review"
            internal_status = outcome.status
            summary["identity_needs_review"] += 1
        else:
            external_status = "failed"
            internal_status = outcome.status
            summary["failed"] += 1
        summary["uploaded"] += 1
        diagnostic_state = {} if manual_review else source_states.get(result.source.stored_file_id, {})
        if result.source.id in current_diagnostics:
            diagnostics = current_diagnostics[result.source.id]
            diagnostic_state = {**diagnostic_state, "answer_diagnostics": diagnostics[:20],
                "answer_diagnostic_count": len(diagnostics),
                "answer_required_diagnostic_count": len(public_answer_diagnostics(diagnostics, limit=None, required_only=True))}
        diagnostics = public_answer_diagnostics(diagnostic_state.get("answer_diagnostics", []))
        matched = outcome.matched_answer_count if outcome else 0
        if (matched and question_ids and external_status == "failed" and safe_reason == "submission_parse_invalid"
                and result.source.id not in current_diagnostics):
            # Older workers counted generated slots. Bound the saved count only
            # by proven gaps in this exact snapshot, never by all review flags.
            gaps = {d["q_id"] for d in diagnostics if d["q_id"] in question_ids
                    and not d["has_content"] and not d["number"] and "recognition_manual_pending" in d["flag"]}
            if gaps:
                matched = min(matched, len(question_ids) - len(gaps))
        size = result.source.size_bytes
        if result.source.is_reference:
            # The stored object holds a pointer. Only the original ZIP directory
            # can supply a member length, and legacy archives may lack one.
            index = result.source.order_index
            size = (member_sizes[index] if isinstance(member_sizes, list) and 0 <= index < len(member_sizes)
                    and type(member_sizes[index]) is int and member_sizes[index] >= 0
                    and result.source.stored_file_id in manifest.get("pointers", ()) else None)
        rows.append({
            "source_id": result.source.id,
            "file_id": result.source.stored_file_id,
            "file_name": result.source.original_name,
            "content_type": result.source.content_type,
            "size_bytes": size,
            "status": external_status,
            "internal_status": internal_status,
            "requires_identity_review": failed_pdf_without_identity(result),
            "reason_code": (
                None
                if outcome
                and outcome.status == "identity_conflict"
                and result.source.id in resolved_identity_sources
                else safe_reason
            ),
            "recognition_reason_code": safe_reason,
            "page_diagnostics": source_states.get(result.source.stored_file_id, {}).get("page_diagnostics"),
            "answer_diagnostics": diagnostics,
            "answer_diagnostic_count": diagnostic_state.get("answer_diagnostic_count", 0),
            "answer_required_diagnostic_count": diagnostic_state.get("answer_required_diagnostic_count", 0 if manual_review else None),
            "resolution_status": (
                "identity_resolved"
                if outcome
                and outcome.status == "identity_conflict"
                and result.source.id in resolved_identity_sources
                else ("manual_resolved" if result.source.id in manually_resolved_sources else "manual_review") if manual_review
                else None
            ),
            "failure_phase": safe_phase,
            "requires_reupload": (
                outcome is not None and (external_status == "failed" or
                    (external_status == "manual_review" and outcome.stable_error_code in {
                        MULTIPLE_SOURCE_FILES, "submission_source_empty"}))
                and source_requires_reupload(outcome.stable_error_code, outcome.retryable)
            ),
            "retryable": (
                outcome.retryable
                if outcome
                else is_retryable_background_error(safe_reason or "")
            ),
            "student_candidate": outcome.student_candidate if outcome else None,
            "matched_answer_count": matched,
            "unknown_question_ids": list(outcome.unknown_question_ids) if outcome else [],
            "job_id": operation.id,
            "attempt": operation.attempt,
            "trace_id": f"{operation.id}:{operation.attempt}:{result.source.id}",
            "created_at": outcome.created_at if outcome else result.source.created_at,
        })
    if operation.operation_type == "submission_recognition" and (
        operation.status == "running" or _zip_waiting_for_memory(operation)
    ):
        # Archive expansion knows the batch size before individual workers register every member.
        total = ((operation.progress or {}).get("stage_metrics") or {}).get("files_total")
        if type(total) is int and total > len(results):
            waiting = total - len(results)
            summary["uploaded"] += waiting
            summary["pending"] += waiting
    return summary, rows


def _manual_pause_status(workflow) -> str | None:
    """Keep durable cancellation/retry records, but present a manual stop as paused."""
    if workflow.active_job_id or workflow.error_code != "operation_cancelled":
        return None
    job_id = workflow.last_failed_job_id
    if not job_id:
        return None
    if job_id == workflow.extract_job_id:
        return "problems_paused"
    if job_id == workflow.parse_job_id:
        return "submissions_paused"
    if job_id == workflow.grading_job_id:
        return "grading_paused"
    return None


def _manual_count_required(workflow, stage: str) -> bool:
    """Only an explicit current handoff can keep an empty review matrix open."""
    question = stage == "question"
    if (workflow.active_job_id or workflow.last_failed_job_id
            or workflow.presentation_status != ("problems_ready" if question else "submissions_ready")):
        return False
    job_id = workflow.extract_job_id if question else workflow.parse_job_id
    if not job_id:
        return False
    try:
        operation = workflow_repository.get_operation(job_id, owner_id=workflow.owner_id)
    except NotFound:
        return False
    return (operation.assignment_id == workflow.assignment_id
        and operation.operation_type == ("question_preparation" if question else "submission_manual_review")
        and (operation.checkpoint or {}).get(f"manual_{stage}_count_required") is True)


def _presentation_status(workflow, questions, submissions, latest_run) -> str:
    if workflow.presentation_status in {
        "extracting_problems", "parsing_submissions", "error"
    }:
        return workflow.presentation_status
    if latest_run is not None:
        if latest_run.status in {"queued", "running"}:
            return "grading"
        if latest_run.status == "failed":
            return "error"
        if latest_run.released_at is not None:
            return "finalized"
        if latest_run.status in {"completed", "partial_failed"}:
            return "graded"
    if not submissions and workflow.presentation_status in {"submissions_ready", "grading_setup"}:
        return "submissions_ready"
    if submissions:
        return "grading_setup" if workflow.grading_setup is not None else "submissions_ready"
    if questions or workflow.presentation_status == "problems_ready":
        return "problems_ready"
    return "draft"


def _current_grading_run(workflow, runs):
    """Return the run selected by the workflow, not an obsolete history row."""
    if workflow.grading_job_id:
        return next(
            (run for run in reversed(runs) if run.id == workflow.grading_job_id),
            None,
        )
    # Older façade rows may predate the pointer.  Only status values that
    # explicitly describe a result allow a one-time legacy fallback.  A rewind
    # sets an earlier status and a null pointer, so historical runs stay hidden.
    if workflow.presentation_status in education.LEGACY_GRADING_RESULT_STATUSES:
        return runs[-1] if runs else None
    return None


def _final_result_is_dirty(runs, current_run) -> bool:
    """Return whether a released result was detached by a newer generation."""
    return bool(
        any(run.released_at is not None for run in runs)
        and (current_run is None or current_run.released_at is None)
    )


def _reconcile_terminal_active_operation(*, task_id: str, owner_id: str, workflow):
    """Repair durable active markers left behind by a terminated worker.

    Grading jobs live in ``grading_runs`` while OCR/import jobs live in
    ``workflow_operations``.  Treating both ids as workflow-operation ids is
    what caused failed grading tasks to remain permanently busy.
    """
    job_id = workflow.active_job_id
    if not job_id or workflow.active_operation != "grading":
        return workflow
    try:
        run = grading_repository.get_run(job_id, actor_id=owner_id)
    except NotFound:
        repaired = workflow_repository.update_workflow_if_active_job(
            task_id,
            owner_id=owner_id,
            active_job_id=job_id,
            active_operation=None,
            presentation_status="error",
            grading_job_id=None,
            last_failed_job_id=job_id,
            error_code="grading_persistence_failed",
        )
        return repaired or workflow_repository.get_live_workflow(
            task_id, owner_id=owner_id
        )
    if run.status in education.ACTIVE_GRADING_RUN_STATUSES:
        return workflow
    failed = run.status == education.GradingRunStatus.FAILED.value
    grading_error_code = _grading_failure_code(run) if failed else None
    repaired = workflow_repository.update_workflow_if_active_job(
        task_id,
        owner_id=owner_id,
        active_job_id=job_id,
        active_operation=None,
        presentation_status=("error" if failed else "graded"),
        last_failed_job_id=(job_id if failed else None),
        error_code=grading_error_code,
    )
    return repaired or workflow_repository.get_live_workflow(
        task_id, owner_id=owner_id
    )


def _grading_failure_code(run) -> str | None:
    if run is None or run.status not in {"failed", "partial_failed", "cancelled"}:
        return None
    if run.error_message:
        return safe_background_error_code(run.error_message, "grading_failed")
    missing = [result for result in grading_repository.list_results_for_run(run.id)
               if result.effective_score is None or not math.isfinite(result.effective_score)]
    if run.status == "partial_failed" and not missing:
        return None
    from backend.llm.provider_limits import SHARED_WEEKLY_FAILURES
    reasons = {
        **{code: code for code in SHARED_WEEKLY_FAILURES},
        "zero_quota": "provider_zero_quota",
        "daily_quota_exhausted": "provider_daily_quota_exceeded",
        "quota_exhausted": "provider_rate_limited",
        "parse_failed": "provider_response_invalid",
        "transient_llm": "grading_provider_transient",
        "programming_return_value_unavailable": "programming_return_value_unavailable",
        **dict.fromkeys((
            "programming_execution_unavailable", "native_runner_unavailable",
            "toolchain_unavailable", "native_header_unavailable",
        ), "programming_execution_unavailable"),
        **dict.fromkeys((
            "programming_case_configuration_invalid", "programming_conflicting_expectations",
            "programming_cases_unavailable", "programming_reference_conflict", "programming_no_cases",
            "programming_input_domain_unverified",
        ), "programming_test_material_needs_review"),
    }

    def reason(expert):
        if not isinstance(expert, dict):
            return "grading_failed"
        kind = expert.get("error_kind")
        # Compatibility for persisted runs from before the stable execution code.
        if kind == "general" and expert.get("comment") == (
            "该题未执行：生产环境禁止宿主代码执行。隔离执行尚未接通，请人工复核。"
        ):
            return "programming_execution_unavailable"
        return reasons.get(kind, "grading_failed") if isinstance(kind, str) else "grading_failed"

    # Missing evidence cannot inherit a neighbouring item's diagnosis.
    codes = {reason(expert) for result in missing for expert in (result.ai_expert_results or [None])}
    return codes.pop() if len(codes) == 1 else "grading_failed"


def _workflow_grading_failure_code(workflow, run) -> str | None:
    """Project a grading failure only while that run owns the task failure.

    A confirmed upstream restart can fail after an older grading run failed.
    The historical run remains queryable for audit, but it must not replace the
    newer OCR/import reason shown on the task and submission progress pages.
    """
    if run is None:
        return None
    # Failed execution remains in the run for audit, but an explicit handoff
    # makes its missing scores review work. Never infer this from "graded":
    # ordinary partial failures also have that status and a null failure marker.
    if (workflow.presentation_status == "grading_manual_review"
            and workflow.grading_job_id == run.id and run.status == "partial_failed"
            and not workflow.active_job_id and not workflow.last_failed_job_id
            and not workflow.error_code):
        return None
    # Normalized/legacy callers can create a grading run without a façade
    # pointer, so a null failure marker still allows the selected run's error.
    # A non-null marker naming another job is authoritative and must win.
    if (
        workflow.last_failed_job_id is not None
        and workflow.last_failed_job_id != run.id
    ):
        return None
    return _grading_failure_code(run)


def _math_plans_for_projection(run_id, questions, *, grading_setup=None) -> dict:
    """Only the selected run's unchanged inputs may explain current questions."""
    from backend.db.models import GradingRunEventRecord
    from backend.services.math_grading_context import ENGINE_EVENT, PLAN_EVENT, matching_math_plans, plans_from_snapshots

    if run_id is None:
        return {}
    frozen = workflow_repository.get_run_setup(run_id)
    if frozen is None or (grading_setup is not None and frozen.setup != grading_setup):
        return {}
    # A question read must not fetch every student's private evidence trace.
    with session_scope() as session:
        events = [{"message": row.message, "payload": row.payload} for row in session.scalars(
            select(GradingRunEventRecord).where(
                GradingRunEventRecord.grading_run_id == run_id,
                GradingRunEventRecord.message.in_([ENGINE_EVENT, PLAN_EVENT]),
            ).order_by(GradingRunEventRecord.sequence)
        )]
    return matching_math_plans(questions, plans_from_snapshots(frozen.input_manifest or {}, events))


def _math_rubric_advisory(question, plan, language: str) -> list[dict]:
    """One question-level suggestion; the existing rubric holds the full rules."""
    if plan is None:
        if not ((question.source or {}).get("presentation") or {}).get("rubric_draft"):
            return []
        from backend.services.math_grading_context import problem_from_question
        from backend.services.rubric_drafts import saved_draft
        draft = saved_draft(problem_from_question(question))
        plan = draft.plan if draft else None
    from backend.services.teacher_point_allocations import teacher_award_splits
    rubric = plan.part_rubric if plan else None
    # Previously saved drafts can lack the flag. Keep their scores and review state intact.
    splits = list(teacher_award_splits(rubric.parts)) if rubric and rubric.teacher_rubric else []
    supplemented = bool(rubric and rubric.teacher_rubric and (
        splits or rubric.supplemented_primary or any(p.origin_overrides.get("criterion") == "ai" for p in rubric.parts)))
    if plan is None or not (supplemented or any(text.strip() for text in plan.advisories)):
        return []
    presentation = (question.source or {}).get("presentation") or {}
    if presentation.get("reviewed_rubric_advisory_fingerprint") == plan.input_fingerprint:
        return []
    from backend.services.math_rubric_plan import _FALLBACK_ADVISORY

    zh = language == "zh"
    advice = list(dict.fromkeys(
        ("评分项未能完整拆分，本轮按原评分标准整体判断；建议核对本题评分标准。" if zh else
         "Scoring items could not be fully separated. This run uses the original rubric as a whole; review the rubric.")
        if text == _FALLBACK_ADVISORY else text.strip()
        for text in plan.advisories if text.strip()
    ))
    details = {}
    if supplemented:
        details["reason"] = "supplemented_primary"
        if splits:
            if not advice:
                for label, award, values in splits:
                    scope = f"{label} " if label else ""
                    points = " + ".join(f"{value.normalize():f}" for value in values)
                    advice.append(f"{scope}{award.normalize():f} → {points}")
            advice.insert(0, "AI 细分了本题配分，请核对并确认。" if zh else
                          "Review and confirm the points split by AI.")
        else:
            advice.insert(0, "AI 补充了本题评分标准，请核对并确认是否采用。" if zh else
                          "AI added scoring rules for this question. Review them and confirm whether to use them.")
    elif plan.part_rubric and plan.part_rubric.teacher_rubric:
        details["reason"] = "teacher_rule_interpretation"
    elif plan.part_rubric and plan.part_rubric.low_confidence:
        details["reason"] = "rubric_low_confidence"
    return [{
        "issue_id": f"math-rubric:{question.q_id}:{plan.input_fingerprint}",
        "q_id": question.q_id, "field": "rubric", "code": "math_rubric_advisory",
        "severity": "warning", "status": "open",
        "details": {**details, "message": "\n".join(advice)},
    }]


def _validated_test_cases(stem, question_type, cases, *, edited=False):
    if cases is None or not is_programming_question_type(question_type):
        return cases
    try:
        return [case.model_dump(mode="json", exclude_unset=True) for case in
                adapt_programming_cases(stem or "", cases, edited=edited)]
    except ProgrammingCaseError as exc:
        raise ValidationError(str(exc), code="invalid_programming_test_cases",
                              details={"case_number": exc.case_number, "issue": exc.issue}) from exc


def _attribute_edited_test_cases(cases, previous, source):
    """Attribute saved inputs/expectations, never a client-supplied source label."""
    def identity(case):
        # Function text is a display of the parsed argument vector. Reformatting
        # it, or changing labels/visibility/comparison options, is not authorship.
        fields = ([case.get("function_args", case.get("input", "")),
                   case.get("function_kwargs") or {}, case.get("expected_return")]
                  if case.get("io_mode") == "function" else
                  [case.get("input", ""), case.get("expected_output", "")])
        return json.dumps(fields, sort_keys=True, ensure_ascii=False)

    originals = list(source.get("programming_original_ai_cases") or [])
    known_ai = {identity(case) for case in originals}
    for case in previous or []:
        if case.get("source") == "llm_generated" and identity(case) not in known_ai:
            originals.append(deepcopy(case))
            known_ai.add(identity(case))
    if originals:
        # Private server-side provenance survives edits, deletion and restoration;
        # the public presentation/provenance patch cannot replace this audit.
        source["programming_original_ai_cases"] = originals
    previous_sources = {}
    for case in previous or []:
        key = identity(case)
        if previous_sources.get(key) != "teacher":
            previous_sources[key] = case.get("source", "teacher")
    attributed = []
    for case in cases or []:
        key = identity(case)
        if key in previous_sources:
            origin = previous_sources[key]
        elif key in known_ai:
            origin = "llm_generated"
        elif previous or originals:
            origin = "teacher"
        else:
            # Initial imports may carry generated cases. The absence of any
            # prior material is not evidence that those inputs were corrected.
            origin = case.get("source", "teacher")
        attributed.append({**case, "source": origin} if case.get("source", "teacher") != origin else case)
    return attributed if cases is not None else None


def _serialize_problem(question, *, math_plan=None, feedback_language="zh") -> dict:
    presentation = dict((question.source or {}).get("presentation") or {})
    retire_default_max_score_review(presentation)
    # Older manually entered drafts used a value outside the public contract.
    # Normalize on read so their details remain usable without rewriting data.
    if presentation.get("max_score_source") == "teacher_input":
        presentation["max_score_source"] = "teacher_edited"
    max_score = float(question.max_score)
    structure = presentation.get("question_structure")
    if structure:
        structure = MajorQuestionStructureV1.model_validate(structure).model_dump()
    else:
        structure = build_major_question_structure(
            {"number": question.number, "stem": question.stem},
            major_order=question.order_index,
            structure_source="legacy_single_question",
            review_status="needs_review",
        ).model_dump()
    from backend.services.part_rubric import alternative_text
    from backend.services.rubric_display import rubric_display, alternative_display, show_alternative, alternative_cap_issue
    from backend.services.math_grading_context import problem_from_question, uses_math_grading
    from backend.services.rubric_drafts import saved_draft
    programming = is_programming_question_type(question.type)
    math_question = uses_math_grading(question.type)
    verified = grading_draft = None
    if presentation.get("rubric_draft") and (math_question or programming or math_plan is None):
        problem = problem_from_question(question)
        grading_draft = saved_draft(problem) if math_question else None
        verified = grading_draft or saved_draft(problem, allow_incomplete_alternative=True)
        if math_plan is None and verified:
            math_plan = verified.plan
    rubric_draft = presentation.get("rubric_draft")
    if programming and verified is None:
        rubric_draft = None  # A stale or invalid contract is projected as a review issue below.
    rubric_summary = summarize_rubric_points(
        question.criterion or "", max_score, structure, rubric_draft=rubric_draft, review_maximum=math_question,
    ).model_dump()
    alternatives = []
    display_plan = (presentation.get("rubric_draft") or {}).get("display_plan")
    cap_issues = alternative_cap_issue(question.q_id, math_plan.part_rubric) if math_plan and math_plan.part_rubric else []
    current_cap_ids = {issue["issue_id"] for issue in cap_issues}
    existing_issue_ids = {issue.get("issue_id") for issue in presentation.get("preparation_issues", [])}
    effective_issues = [issue for issue in _effective_question_issues(presentation, question.type)
        if (issue.get("details") or {}).get("reason") != "alternative_cap_review"
        or issue.get("issue_id") in current_cap_ids]
    effective_issues = current_programming_test_issues(
        effective_issues, {"rubric_draft": rubric_draft, "type": question.type, "test_cases": question.test_cases}, question.q_id,
    )
    if math_plan and math_plan.part_rubric:
        alternatives = [{"id": part.id, "label": part.label,
                         "text": alternative_text(part, zh=feedback_language == "zh"),
                         "display_text": alternative_display(part, feedback_language),
                         "show_in_review": show_alternative(math_plan.part_rubric, part, display_plan, math_plan.expected_truth_by_part),
                         **({"cap_from_required_method": True} if part.alternative.inferred_method_cap else {})}
                        for part in math_plan.part_rubric.parts]
    elif presentation.get("alternative_rules"):
        from backend.services.rubric_drafts import pending_alternatives
        alternatives = [{"id": key, "label": rule["label"], "text": rule.get("binding_text", rule["text"])}
                        for key, rule in pending_alternatives(presentation["alternative_rules"], structure).items()]
    if (math_question and rubric_summary["is_valid"] and rubric_summary["items"]
            and presentation.get("review_status") != "confirmed"
            and not (math_plan and presentation.get("reviewed_rubric_advisory_fingerprint") == math_plan.input_fingerprint)):
        awarded = {item["label"]: item["points"] for item in rubric_summary["items"]}
        differences = []
        for part in structure["subparts"]:
            label = part["label"]
            match = printed_part_score(part["stem"])
            if match and label in awarded and float(match["points"]) != float(awarded[label]):
                differences.append({"label": label, "printed": match["points"], "rubric": awarded[label]})
        if differences:
            effective_issues.append({
                "issue_id": f"subpart-points:{question.q_id}", "q_id": question.q_id, "field": "rubric",
                "code": "math_rubric_advisory", "severity": "warning", "status": "open",
                "details": {"reason": "subpart_points_conflict", "differences": differences},
            })
    programming_fields = {}
    programming_criterion = None
    if programming:
        from backend.services.programming_rubric import programming_scoring_for_review, test_award_review_issue
        if "programming_reference_binding" in presentation:
            programming_fields["programming_reference_binding"] = presentation["programming_reference_binding"]

        programming_fields["programming_scoring"] = programming_scoring_for_review(question, verified)
        if issue := test_award_review_issue(question, verified, effective_issues):
            effective_issues.append(issue)
        if verified and verified.programming_scoring is not None:
            points = verified.programming_scoring.test_points
            programming_criterion = question.criterion
            if points:
                test_rule = (f"测试占 {points:g} 分，按有效样例的通过比例计分。" if feedback_language == "zh"
                             else f"Tests are worth {points:g} points, scored in proportion to valid cases passed.")
                programming_criterion = f"{test_rule}\n\n{question.criterion}"
    # Give the editor valid old function-only rows in its existing text fields.
    # Invalid legacy data must remain visible so the teacher can correct it.
    cases = question.test_cases
    try:
        cases = _validated_test_cases(question.stem, question.type, cases)
    except ValidationError:
        pass
    return {
        "q_id": question.q_id,
        "number": question.number,
        "type": normalize_question_type(question.type),
        "stem": question.stem,
        "criterion": question.criterion,
        "recognition_confidence": confidence_value(presentation.get("recognition_confidence")),
        **({"rubric_generation_preferences": presentation["rubric_generation_preferences"]}
           if presentation.get("rubric_generation_preferences") else {}),
        "max_score": max_score,
        "max_score_source": presentation.get("max_score_source") or (
            "default_10" if max_score == 10 else "legacy"
        ),
        "max_score_review_status": presentation.get(
            "max_score_review_status", "needs_review"
        ),
        "question_structure": structure,
        "alternative_rules": alternatives,
        **programming_fields,
        **({"effective_criterion": programming_criterion if programming_criterion is not None else rubric_display(
                                                 math_plan.part_rubric, question.stem, feedback_language,
                                                 display_plan=display_plan, expected_truth=math_plan.expected_truth_by_part,
                                                 include_source_fallback=False,
                                                 semantic_policy_checks=(presentation.get("rubric_draft") or {}).get("semantic_policy_checks", ())),
            "rubric_version": math_plan.part_rubric.rubric_version}
           if math_plan and math_plan.part_rubric else {}),
        "rubric_point_summary": rubric_summary,
        "rubric_confirmation_required": math_question and rubric_summary["is_valid"] and grading_draft is None,
        "review_status": presentation.get("review_status", "needs_review"),
        "reference_answer": question.reference_answer,
        "solution_code": presentation.get("solution_code"),
        "test_cases": cases,
        "material_provenance": presentation.get("material_provenance", {}),
        "ai_completion_provenance": presentation.get("ai_completion_provenance", {}),
        "preparation_issues": [
            *effective_issues,
            *_math_rubric_advisory(question, math_plan, feedback_language),
            *(issue for issue in cap_issues if issue["issue_id"] not in existing_issue_ids
              and issue["issue_id"] != presentation.get("reviewed_alternative_cap_id")
              and presentation.get("review_status") != "confirmed"),
        ],
    }


def _answer_match_problems(questions):
    return {question.q_id: {"number": question.number, "stem": question.stem} for question in questions}


def _answer_review_state(status):
    # Older edited rows acknowledged the whole answer. New edits may have
    # checked only the transcription or only its question assignment.
    if status in {"edited_content", "edited_assignment"}:
        return {"review_status": "edited", "reviewed_field": status.removeprefix("edited_")}
    return {"review_status": status or "pending"}


def _answer_source_language(flags):
    languages = SOURCE_LANGUAGE_FLAGS.intersection(flags or ())
    if len(languages) == 1:
        return {"source_language": next(iter(languages)).removeprefix("programming_source_language:")}
    return {}


def _serialize_review_answers(answers, statuses, questions=(), *, diagnostics_only=False, match_problems=None):
    if match_problems is None and not diagnostics_only:
        match_problems = _answer_match_problems(questions)
    counts = Counter(answer.q_id for answer in answers)
    duplicates = {q_id for q_id, count in counts.items() if count > 1}
    return [{
        "answer_id": answer.answer_key or answer.id,
        **_answer_source_language(answer.flag),
        "q_id": answer.q_id, "number": answer.number, "type": normalize_question_type(answer.type),
        **({"has_content": bool(answer.has_content)} if diagnostics_only else {"content": answer.content}),
        "flag": _public_answer_flags(answer.flag, content=None if diagnostics_only else answer.content,
                                    has_content=bool(answer.has_content) if diagnostics_only else None,
                                    answer_type=answer.type, review_status=statuses.get(answer.id),
                                    q_id=answer.q_id, number=answer.number, match_problems=match_problems)
                + (["answer_assignment_conflict"] if answer.q_id in duplicates else []),
        "recognition_confidence": _answer_recognition_confidence(answer.flag),
        **_answer_review_state(statuses.get(answer.id)),
    } for answer in answers] + [{
        "q_id": question.q_id, "number": question.number, "type": normalize_question_type(question.type),
        "content": "", "flag": ["recognition_manual_pending", "recognition_failed"],
        "recognition_confidence": None, "review_status": "pending",
    } for question in questions if not duplicates and question.q_id not in counts]


def _answer_review_questions(session, task_id):
    question = AssignmentQuestionRecord
    return session.execute(select(question.q_id, question.number, question.type, question.stem).where(
        assignment_repository.active_question_clause(), question.assignment_id == task_id,
    ).order_by(question.order_index, question.created_at)).all()


def _serialize_student_data(task_id: str, owner_id: str, submissions, questions) -> dict[str, dict]:
    match_problems = _answer_match_problems(questions)
    presentations = workflow_repository.list_student_presentations(task_id)
    container_source = None
    attachment_choices = {}
    workflow = workflow_repository.get_live_workflow(task_id, owner_id=owner_id)
    if workflow.parse_job_id:
        try:
            operation = workflow_repository.get_operation(workflow.parse_job_id, owner_id=owner_id)
            bindings = (operation.checkpoint or {}).get("question_attachment_sources", {})
            if bindings and operation.assignment_id == task_id:
                files = {s.id: s.original_name for s in source_outcome_repository.list_sources(
                    operation_id=operation.id, owner_id=owner_id, attempt=operation.attempt)}
                for anchor, answers in bindings.items():
                    if anchor in files:
                        members = sorted(set(answers.values()).intersection(files) - {anchor}, key=files.get)
                        attachment_choices[anchor] = [{"source_id": sid, "filename": files[sid]} for sid in [anchor, *members]]
            if operation.operation_type == "submission_manual_review":
                container_source = (operation.checkpoint or {}).get("manual_student_container_source_id")
        except NotFound:
            pass
    revision_sources = defaultdict(list)
    for stored in file_repository.list_current_submission_originals(assignment_id=task_id, teacher_id=owner_id):
        if not stored.original_name.lower().endswith(ARCHIVE_EXTENSIONS):
            revision_sources[stored.submission_revision_id].append({
                "source_id": f"revision-{stored.submission_revision_id}-{stored.id}", "filename": stored.original_name})
    revisions = []
    for submission in submissions:
        if submission.current_revision_id:
            revisions.append((submission, submission_repository.get_revision(
                revision_id=submission.current_revision_id, actor_id=owner_id
            )))
    answer_ids = [answer.id for _, revision in revisions for answer in revision.answers]
    review_statuses = workflow_repository.answer_review_statuses(answer_ids)
    output: dict[str, dict] = {}
    for submission, revision in revisions:
        presentation = presentations.get(submission.student_id)
        display_id = presentation.display_student_id if presentation else submission.student_id
        anchor = presentation.source_id if presentation else None
        if not anchor and presentation and presentation.identity_match_method == "manual_review":
            anchor = container_source
        choices = revision_sources[revision.id] or attachment_choices.get(anchor, [])
        output[display_id] = {
            "stu_id": display_id,
            "stu_name": presentation.display_name if presentation else submission.student_id,
            "stu_ans": _serialize_review_answers(revision.answers, review_statuses, questions,
                                                   match_problems=match_problems),
            "source_filename": (
                presentation.source_filename if presentation else revision.file_name
            ),
            "identity_match_method": (
                presentation.identity_match_method if presentation else "filename"
            ),
            "identity_status": presentation.identity_status if presentation else "matched",
            "source_id": choices[0]["source_id"] if choices else anchor,
            "source_choices": choices,
        }
    return output


def _active_submissions(task_id: str, owner_id: str, *, collection_student: str | None = None):
    if collection_student:
        own = submission_repository.get_submission_for_student(task_id, student_id=collection_student)
        submissions = [own] if own else []
    else:
        submissions = submission_repository.list_submissions(task_id, actor_id=owner_id)
    presentations = workflow_repository.list_student_presentations(task_id)
    inactive_ids = {
        student_id
        for student_id, presentation in presentations.items()
        if not presentation.is_active
    }
    return [
        submission for submission in submissions
        if submission.student_id not in inactive_ids
    ]


def _selected_knowledge(task_id: str, owner_id: str) -> dict[str, dict]:
    from backend.db import course_library_repository
    from backend.db.knowledge_repository import (
        list_selected_documents,
        selected_document_metadata,
    )

    metadata = selected_document_metadata(task_id, owner_id)
    output: dict[str, dict] = {}
    for document in list_selected_documents(task_id, owner_id, include_pending=True):
        attachment = metadata.get(document.id, {})
        material_id = attachment.get("library_material_id")
        if material_id is None:
            material = course_library_repository.get_material_by_document(
                document.id, owner_id
            )
            material_id = material.material_id if material is not None else None
        output[document.id] = {
            "doc_id": document.id,
            "filename": document.original_name,
            "chunk_count": document.chunk_count,
            "status": document.status,
            "ingestion": document.ingestion_summary or {},
            "content_version": document.active_version or "legacy",
            "uploaded_at": document.created_at,
            "source_kind": attachment.get("source_kind") or "upload",
            "library_material_id": material_id,
            "saved_to_library": material_id is not None,
        }
    return output


def _is_system_course(course_id: str) -> bool:
    with session_scope() as session:
        code = session.scalar(select(CourseRecord.code).where(CourseRecord.id == course_id))
        return code == SYSTEM_COURSE_CODE


def _operation_state(operation) -> str:
    if operation.status == "error":
        # Exact HTTP replay must not resubmit an uncertain call or report success.
        raise InvalidTransition("The operation failed.", code=operation.error_code or "provider_submit_uncertain")
    return (
        "already_running"
        if operation.status in {"preparing", "pending", "running"}
        else "already_done"
    )


def _operation_is_retryable(operation, *, now: float | None = None) -> bool:
    if operation.status == "error":
        checkpoint = dict(getattr(operation, "checkpoint", None) or {})
        if (
            operation.operation_type == "submission_recognition"
            and checkpoint.get("ocr_inflight_source_id")
        ):
            # A provider task may already exist. Exact replay must never
            # create a second potentially billable OCR submission.
            return False
        if (
            operation.operation_type == "question_preparation"
            and (
                checkpoint.get("base_provider_inflight_stage")
                or checkpoint.get("provider_inflight_question_ids")
            )
        ):
            # At least one per-major-question request may have reached the
            # provider without a verified result artifact. Reusing the same
            # input hash must not create another potentially billable call.
            return False
        if operation.error_code == "provider_submit_uncertain":
            return False
        return True
    if (
        operation.operation_type in WORKLOAD_TYPES
        and operation.status in {"pending", "running"}
    ):
        # Published work is reclaimed by the durable worker through its lease,
        # so an HTTP replay can never erase its checkpoint or uncertain-submit
        # proof. An expired pre-publication ``preparing`` row remains safe to
        # retry because no worker or provider call can observe that status.
        return False
    current_time = time.time() if now is None else now
    return bool(
        operation.status in {"preparing", "pending", "running"}
        and operation.expires_at is not None
        and operation.expires_at <= current_time
    )


def retryable_operation_claim_revision(
    *, workflow, replay, requested_revision: int,
) -> int:
    """Resolve the CAS base for an exact retry without hiding real edits.

    Claiming an operation is itself a workflow mutation, so a failed/expired
    attempt leaves the task exactly one revision ahead of the base stored in
    that attempt.  An identical retry may consume that internal claim bump;
    any additional revision means some other task mutation occurred and the
    original client request must remain stale.
    """
    current_revision = workflow.workflow_revision
    if current_revision == requested_revision:
        return requested_revision
    if replay is None or not _operation_is_retryable(replay):
        _raise_stale_revision()
    payload = dict(replay.payload or {})
    previous_claim_base = payload.get("base_workflow_revision")
    if isinstance(previous_claim_base, bool) or not isinstance(previous_claim_base, int):
        _raise_stale_revision()
    same_operation_owns_delta = (
        workflow.last_failed_job_id == replay.id
        or workflow.active_job_id == replay.id
    )
    if (
        not same_operation_owns_delta
        or current_revision != previous_claim_base + 1
    ):
        _raise_stale_revision()
    return current_revision


def find_task_operation(
    *, task_id: str, owner_id: str, operation_type: str, input_hash: str,
):
    with session_scope() as session:
        row = session.scalar(select(workflow_repository.WorkflowOperationRecord).where(
            workflow_repository.WorkflowOperationRecord.assignment_id == task_id,
            workflow_repository.WorkflowOperationRecord.owner_id == owner_id,
            workflow_repository.WorkflowOperationRecord.operation_type == operation_type,
            workflow_repository.WorkflowOperationRecord.input_hash == input_hash,
        ))
        if row is not None:
            session.expunge(row)
        return row


def _cas_operation_attempt_for_write(
    session, *, task_id: str, owner_id: str, operation_id: str,
    expected_operation_attempt: int, expected_statuses: tuple[str, ...],
    expected_lease_token: str | None = None,
    expected_checkpoint_revision: int | None = None,
    changes: dict[str, Any] | None = None,
):
    """Lock one operation generation through an attempt-and-status CAS.

    The first write deliberately happens before related workflow/domain writes.
    A retry that increments ``attempt`` therefore cannot race an already
    validated worker and then be overwritten by that worker's ORM flush.
    """
    now = time.time()
    predicates = [
        workflow_repository.WorkflowOperationRecord.id == operation_id,
        workflow_repository.WorkflowOperationRecord.assignment_id == task_id,
        workflow_repository.WorkflowOperationRecord.owner_id == owner_id,
        workflow_repository.WorkflowOperationRecord.attempt
        == expected_operation_attempt,
        workflow_repository.WorkflowOperationRecord.status.in_(expected_statuses),
        workflow_repository._lease_write_predicate(expected_lease_token, now),
    ]
    if expected_checkpoint_revision is not None:
        predicates.append(
            workflow_repository.WorkflowOperationRecord.checkpoint_revision
            == expected_checkpoint_revision
        )
    claimed = session.execute(
        update(workflow_repository.WorkflowOperationRecord)
        .where(*predicates)
        .values(**(changes or {}), updated_at=now)
    )
    if claimed.rowcount != 1:
        current = session.scalar(select(
            workflow_repository.WorkflowOperationRecord
        ).where(
            workflow_repository.WorkflowOperationRecord.id == operation_id,
            workflow_repository.WorkflowOperationRecord.owner_id == owner_id,
        ))
        if current is None or current.assignment_id != task_id:
            raise NotFound("workflow_operation")
        if current.attempt != expected_operation_attempt:
            raise VersionConflict(
                "A newer workflow operation attempt is active.",
                code="stale_operation_attempt",
            )
        if not workflow_repository._lease_allows_write(
            current, expected_lease_token, now
        ):
            from backend.domain.errors import LeaseLost

            raise LeaseLost(
                "The operation lease is held by another worker or expired.",
                code="lease_lost",
            )
        if (
            expected_checkpoint_revision is not None
            and current.checkpoint_revision != expected_checkpoint_revision
        ):
            raise VersionConflict(
                "The workflow operation checkpoint changed.",
                code="stale_checkpoint_revision",
            )
        raise InvalidTransition(
            "The workflow job is not in the expected state.", code="workflow_busy"
        )
    operation = session.scalar(select(
        workflow_repository.WorkflowOperationRecord
    ).where(
        workflow_repository.WorkflowOperationRecord.id == operation_id,
        workflow_repository.WorkflowOperationRecord.owner_id == owner_id,
        workflow_repository.WorkflowOperationRecord.attempt
        == expected_operation_attempt,
    ))
    assert operation is not None
    return operation


def claim_workflow_operation_atomic(
    *, task_id: str, owner_id: str, operation_id: str,
    expected_operation_attempt: int, expected_workflow_revision: int,
    workflow_changes: dict[str, Any],
) -> int:
    """CAS the task revision and transition its durable job to running together."""
    now = time.time()
    allowed = {
        column.name
        for column in workflow_repository.AssignmentWorkflowRecord.__table__.columns
        if column.name not in {
            "assignment_id", "owner_id", "created_at", "updated_at",
            "workflow_revision",
        }
    }
    values = {
        key: value for key, value in workflow_changes.items() if key in allowed
    }
    with session_scope() as session:
        operation = _cas_operation_attempt_for_write(
            session, task_id=task_id, owner_id=owner_id,
            operation_id=operation_id,
            expected_operation_attempt=expected_operation_attempt,
            expected_statuses=("pending",),
            changes={"status": "running", "error_code": None},
        )
        if operation.operation_type in _AUXILIARY_QUESTION_OPERATION_TYPES:
            values["presentation_status"] = "problems_ready"
            values["error_code"] = None
            values["last_failed_job_id"] = None
        claimed = session.execute(
            update(workflow_repository.AssignmentWorkflowRecord)
            .where(
                workflow_repository.AssignmentWorkflowRecord.assignment_id == task_id,
                workflow_repository.AssignmentWorkflowRecord.owner_id == owner_id,
                workflow_repository.AssignmentWorkflowRecord.workflow_revision
                == expected_workflow_revision,
            )
            .values(
                **values,
                workflow_revision=(
                    workflow_repository.AssignmentWorkflowRecord.workflow_revision + 1
                ),
                updated_at=now,
            )
        )
        if claimed.rowcount != 1:
            _raise_stale_revision()
        workflow_repository._lock_live_assignment(
            session, assignment_id=task_id, owner_id=owner_id
        )
        session.flush()
        return expected_workflow_revision + 1


def activate_workflow_operation_atomic(
    *, task_id: str, owner_id: str, operation_id: str,
    expected_operation_attempt: int, expected_workflow_revision: int,
    operation_payload: dict[str, Any], workflow_changes: dict[str, Any],
    replacement_file_ids: tuple[str, ...] = (),
    replacement_keep_file_ids: tuple[str, ...] = (),
    staged_zip_id: str | None = None,
    superseded_zip: tuple[str, int] | None = None,
) -> int:
    """Publish a persisted operation. The first worker claim sets its deadline."""
    validated_payload = workflow_repository._validate_json_object(
        operation_payload,
        field="payload",
        max_bytes=workflow_repository.MAX_OPERATION_PAYLOAD_BYTES,
    )
    now = time.time()
    allowed = {
        column.name
        for column in workflow_repository.AssignmentWorkflowRecord.__table__.columns
        if column.name not in {
            "assignment_id", "owner_id", "created_at", "updated_at",
            "workflow_revision",
        }
    }
    values = {
        key: value for key, value in workflow_changes.items() if key in allowed
    }
    if values.get("active_job_id") == operation_id and values.get("error_code") is None:
        values["last_failed_job_id"] = None
    with session_scope() as session:
        producer = _cas_operation_attempt_for_write(
            session, task_id=task_id, owner_id=owner_id,
            operation_id=operation_id,
            expected_operation_attempt=expected_operation_attempt,
            expected_statuses=("preparing",),
            changes={
                "status": "pending", "payload": validated_payload,
                "error_code": None,
                "expires_at": None,
            },
        )
        if superseded_zip:
            from backend.db.class_zip_repository import supersede_in_session
            supersede_in_session(session, task_id, owner_id, superseded_zip, replacement_file_ids)
        if "extract_job_id" in values or "parse_job_id" in values:
            from backend.services.linked_questions import before_input_publication
            stage = "questions" if "extract_job_id" in values else "answers"
            shared_ids = before_input_publication(session, task_id, owner_id, stage, replacement_keep_file_ids)
            replacement_file_ids = tuple(sorted(set(replacement_file_ids) | shared_ids))
        claimed = session.execute(
            update(workflow_repository.AssignmentWorkflowRecord)
            .where(
                workflow_repository.AssignmentWorkflowRecord.assignment_id == task_id,
                workflow_repository.AssignmentWorkflowRecord.owner_id == owner_id,
                workflow_repository.AssignmentWorkflowRecord.workflow_revision
                == expected_workflow_revision,
                (workflow_repository.AssignmentWorkflowRecord.active_job_id == superseded_zip[0]
                 if superseded_zip else True),
            )
            .values(
                **values,
                workflow_revision=(
                    workflow_repository.AssignmentWorkflowRecord.workflow_revision + 1
                ),
                updated_at=now,
            )
        )
        if claimed.rowcount != 1:
            _raise_stale_revision()
        if staged_zip_id:
            published = source_storage_repository.publish_source_reservation(
                reservation_id=staged_zip_id, assignment_id=task_id, submission_revision_id=None,
                knowledge_document_id=None, publication_session=session)
            if published.owner_id != owner_id or published.id != validated_payload.get("input_file_id"):
                raise NotFound("stored_file")
            producer.artifact_refs = [published.id]
        workflow_repository._lock_live_assignment(
            session, assignment_id=task_id, owner_id=owner_id
        )
        source_storage_repository.enqueue_replaced_source_cleanup_in_session(
            session,
            assignment_id=task_id,
            owner_id=owner_id,
            producer_operation_id=operation_id,
            producer_operation_attempt=expected_operation_attempt,
            source_file_ids=replacement_file_ids,
            keep_file_ids=replacement_keep_file_ids,
        )
        return expected_workflow_revision + 1


def _question_preparation_retry_checkpoint(
    operation,
    *,
    next_attempt: int,
    next_payload: dict[str, Any],
) -> tuple[str, dict[str, Any], list[str]]:
    """Carry only verified-success checkpoint references into a new attempt.

    The artifacts remain immutable records of the attempts that created them.
    ``artifact_attempts`` is explicit lineage: the next worker must validate
    every inherited envelope against that exact prior attempt before it may
    skip provider work. Failed and in-flight units are deliberately reset.
    """

    previous_payload = dict(operation.payload or {})
    checkpoint = workflow_repository._validate_json_object(
        dict(operation.checkpoint or {}),
        field="checkpoint",
        max_bytes=workflow_repository.MAX_OPERATION_CHECKPOINT_BYTES,
    )
    if any(
        previous_payload.get(field) != next_payload.get(field)
        for field in _QUESTION_PREPARATION_RETRY_FROZEN_FIELDS
    ):
        raise ValidationError(
            "The question-preparation retry changed its frozen input contract.",
            code="question_preparation_contract_invalid",
        )
    if (
        checkpoint.get("operation_id") != operation.id
        or checkpoint.get("attempt") != operation.attempt
        or checkpoint.get("provider_record_id")
        != previous_payload.get("recognition_provider_id")
        or checkpoint.get("source_content_hashes")
        != previous_payload.get("source_content_hashes")
        or checkpoint.get("source_text_hashes")
        != previous_payload.get("source_text_hashes")
        or checkpoint.get("base_workflow_revision")
        != previous_payload.get("base_workflow_revision")
        or checkpoint.get("claimed_workflow_revision")
        != previous_payload.get("claimed_workflow_revision")
    ):
        raise ValidationError(
            "The question-preparation retry checkpoint is not frozen to its operation.",
            code="question_preparation_contract_invalid",
        )
    previous_retry_contract = checkpoint.get("retry_frozen_contract")
    if operation.attempt > 1:
        expected_retry_contract = {
            "contract_version": 1,
            "operation_id": operation.id,
            "from_attempt": operation.attempt - 1,
            "to_attempt": operation.attempt,
            "input_hash": operation.input_hash,
            "provider_record_id": previous_payload.get(
                "recognition_provider_id"
            ),
            "source_content_hashes": previous_payload.get(
                "source_content_hashes"
            ),
            "source_text_hashes": previous_payload.get(
                "source_text_hashes"
            ),
        }
        if previous_retry_contract != expected_retry_contract:
            raise ValidationError(
                "The question-preparation retry lineage changed.",
                code="question_preparation_contract_invalid",
            )
    elif previous_retry_contract is not None:
        raise ValidationError(
            "The first question-preparation attempt cannot inherit retry lineage.",
            code="question_preparation_contract_invalid",
        )
    if (
        checkpoint.get("base_provider_inflight_stage")
        or checkpoint.get("incremental_inflight_units")
        or list(checkpoint.get("provider_inflight_question_ids") or [])
        or operation.error_code == "provider_submit_uncertain"
    ):
        raise InvalidTransition(
            "The provider submission state must be verified before retry.",
            code="provider_submit_uncertain",
        )

    def question_ids(field: str) -> list[str]:
        value = checkpoint.get(field) or []
        if (
            not isinstance(value, list)
            or len(value) > 200
            or any(
                not isinstance(q_id, str)
                or re.fullmatch(r"q[1-9][0-9]{0,2}", q_id) is None
                for q_id in value
            )
            or len(value) != len(set(value))
        ):
            raise ValidationError(
                "The question-preparation retry question set is invalid.",
                code="question_preparation_contract_invalid",
            )
        return list(value)

    all_question_ids = question_ids("question_ids")
    generation_question_ids = question_ids("generation_question_ids")
    completed_question_ids = question_ids("completed_question_ids")
    failed_question_ids = question_ids("failed_question_ids")
    if (
        not set(generation_question_ids) <= set(all_question_ids)
        or not set(completed_question_ids) <= set(generation_question_ids)
        or not set(failed_question_ids) <= set(generation_question_ids)
    ):
        raise ValidationError(
            "The question-preparation retry progress is inconsistent.",
            code="question_preparation_contract_invalid",
        )

    question_artifact_ids = checkpoint.get("question_artifact_ids") or {}
    if (
        not isinstance(question_artifact_ids, dict)
        or any(
            not isinstance(q_id, str)
            or not isinstance(artifact_id, str)
            or not artifact_id
            for q_id, artifact_id in question_artifact_ids.items()
        )
        or set(question_artifact_ids) != set(completed_question_ids)
    ):
        raise ValidationError(
            "A completed retry question has no exact artifact.",
            code="question_preparation_contract_invalid",
        )

    artifact_fields = {
        field: checkpoint.get(field)
        for field in (
            "questions_extracted_artifact_id",
            "aligned_base_artifact_id",
            "final_artifact_id",
        )
    }
    if any(
        artifact_id is not None
        and (not isinstance(artifact_id, str) or not artifact_id)
        for artifact_id in artifact_fields.values()
    ):
        raise ValidationError(
            "A question-preparation retry artifact reference is invalid.",
            code="question_preparation_contract_invalid",
        )
    if question_artifact_ids and artifact_fields["aligned_base_artifact_id"] is None:
        raise ValidationError(
            "Question artifacts require a verified aligned base.",
            code="question_preparation_contract_invalid",
        )

    previous_refs = workflow_repository._validate_artifact_refs(
        list(operation.artifact_refs or [])
    )
    incremental_refs = checkpoint.get("incremental_unit_artifacts") or {}
    empty_units = checkpoint.get("incremental_empty_units") or []
    if (not isinstance(incremental_refs, dict) or not isinstance(empty_units, list)
            or any(not isinstance(key, str) or not key or not isinstance(value, str) or not value
                   for key, value in incremental_refs.items())
            or any(not isinstance(key, str) or not key for key in empty_units)):
        raise ValidationError("Invalid incremental preparation references.", code="question_preparation_contract_invalid")
    inherited_ids = {
        artifact_id
        for artifact_id in artifact_fields.values()
        if isinstance(artifact_id, str)
    } | set(question_artifact_ids.values()) | set(incremental_refs.values())
    if not inherited_ids <= set(previous_refs):
        raise ValidationError(
            "A retry artifact is outside the previous operation manifest.",
            code="question_preparation_contract_invalid",
        )

    raw_attempts = checkpoint.get("artifact_attempts") or {}
    if not isinstance(raw_attempts, dict):
        raise ValidationError(
            "Question-preparation artifact lineage is invalid.",
            code="question_preparation_contract_invalid",
        )
    artifact_attempts: dict[str, int] = {}
    for artifact_id, attempt in raw_attempts.items():
        if (
            not isinstance(artifact_id, str)
            or artifact_id not in previous_refs
            or isinstance(attempt, bool)
            or not isinstance(attempt, int)
            or not 1 <= attempt <= operation.attempt
        ):
            raise ValidationError(
                "Question-preparation artifact lineage is invalid.",
                code="question_preparation_contract_invalid",
            )
        artifact_attempts[artifact_id] = attempt
    for artifact_id in inherited_ids:
        artifact_attempts.setdefault(artifact_id, operation.attempt)

    frozen_contract = {
        "contract_version": 1,
        "operation_id": operation.id,
        "from_attempt": operation.attempt,
        "to_attempt": next_attempt,
        "input_hash": operation.input_hash,
        "provider_record_id": previous_payload.get("recognition_provider_id"),
        "source_content_hashes": previous_payload.get("source_content_hashes"),
        "source_text_hashes": previous_payload.get("source_text_hashes"),
    }
    updates: dict[str, Any] = {
        "stage": "sources_validated",
        "retry_frozen_contract": frozen_contract,
        "artifact_attempts": artifact_attempts,
        "question_ids": all_question_ids,
        "generation_question_ids": generation_question_ids,
        "completed_question_ids": completed_question_ids,
        "failed_question_ids": [],
        "provider_inflight_question_ids": [],
        "question_error_codes": {},
        "base_provider_inflight_stage": None,
        "base_error_code": None,
        "question_artifact_ids": dict(question_artifact_ids),
    }
    updates.update(artifact_fields)
    if checkpoint.get("incremental_version") == 1:
        updates.update(incremental_version=1, incremental_unit_artifacts=dict(incremental_refs),
                       incremental_empty_units=list(empty_units), incremental_inflight_units=[],
                       incremental_incomplete_units=list(checkpoint.get("incremental_incomplete_units") or []),
                       material_repair_feedback=dict(checkpoint.get("material_repair_feedback") or {}),
                       incremental_saving_units=dict(checkpoint.get("incremental_saving_units") or {}),
                       incremental_source_invalidations=dict(checkpoint.get("incremental_source_invalidations") or {}),
                       incremental_completed_sources=list(checkpoint.get("incremental_completed_sources") or []),
                       retry_origin_copied=checkpoint.get("retry_origin_copied"),
                       incremental_view_from_units=bool(checkpoint.get("incremental_view_from_units")),
                       incremental_source_plans=dict(checkpoint.get("incremental_source_plans") or {}),
                       incremental_errors={}, preparation_counts=dict(checkpoint.get("preparation_counts") or {}))
    if artifact_fields["final_artifact_id"] is not None:
        updates["stage"] = "question_packages_prepared"
    elif completed_question_ids:
        updates["stage"] = "solution_units_generated"
    elif artifact_fields["aligned_base_artifact_id"] is not None:
        updates["stage"] = "uploaded_materials_aligned"
    elif artifact_fields["questions_extracted_artifact_id"] is not None:
        updates["stage"] = "questions_extracted"
    return str(updates["stage"]), updates, previous_refs


def publish_checkpointed_operation_atomic(
    *,
    task_id: str,
    owner_id: str,
    operation_type: str,
    input_hash: str,
    expected_workflow_revision: int,
    operation_payload: dict[str, Any],
    initial_checkpoint_stage: str,
    initial_checkpoint: dict[str, Any],
    artifact_refs: list[str],
    workflow_changes: dict[str, Any],
    workflow_job_id_fields: tuple[str, ...] = (),
    retry_observed_operation_id: str | None = None,
    retry_observed_attempt: int | None = None,
    replacement_file_ids: tuple[str, ...] = (),
) -> tuple[Any, bool, int]:
    """Atomically publish a complete durable operation and workflow claim.

    A retry may advance an existing generation only when the caller supplies
    the exact id and attempt it already reviewed as safe. A row discovered
    inside this transaction is always treated as an idempotent replay; this
    prevents a concurrent uncertain provider failure from being reset.
    """

    validated_payload = workflow_repository._validate_json_object(
        operation_payload,
        field="payload",
        max_bytes=workflow_repository.MAX_OPERATION_PAYLOAD_BYTES,
    )
    initial_checkpoint_stage = workflow_repository._validate_checkpoint_stage(
        initial_checkpoint_stage
    )
    assert initial_checkpoint_stage is not None
    validated_refs = workflow_repository._validate_artifact_refs(artifact_refs)
    now = time.time()
    allowed_workflow_fields = {
        column.name
        for column in workflow_repository.AssignmentWorkflowRecord.__table__.columns
        if column.name not in {
            "assignment_id",
            "owner_id",
            "created_at",
            "updated_at",
            "workflow_revision",
        }
    }
    workflow_values = {
        key: value
        for key, value in workflow_changes.items()
        if key in allowed_workflow_fields
    }
    if any(
        field not in {"active_job_id", "extract_job_id", "parse_job_id"}
        for field in workflow_job_id_fields
    ):
        raise ValidationError(
            "Unsupported workflow operation pointer.",
            code="invalid_operation_pointer",
        )
    selector = (
        workflow_repository.WorkflowOperationRecord.assignment_id == task_id,
        workflow_repository.WorkflowOperationRecord.owner_id == owner_id,
        workflow_repository.WorkflowOperationRecord.operation_type
        == operation_type,
        workflow_repository.WorkflowOperationRecord.input_hash == input_hash,
    )

    creating_new = False
    try:
        with session_scope() as session:
            # Existing producers are always locked before their workflow row,
            # matching supersede/failure/publication paths. The no-op UPDATE
            # also establishes SQLite's write gate, where FOR UPDATE is ignored.
            session.execute(
                update(workflow_repository.WorkflowOperationRecord)
                .where(*selector)
                .values(
                    updated_at=(
                        workflow_repository.WorkflowOperationRecord.updated_at
                    )
                )
            )
            operation = session.scalar(
                select(workflow_repository.WorkflowOperationRecord)
                .where(*selector)
                .with_for_update()
            )
            from backend.services.linked_questions import lock_question_group
            workflow, _ = lock_question_group(session, task_id, owner_id)
            workflow_repository._lock_live_assignment(
                session, assignment_id=task_id, owner_id=owner_id
            )
            retry_checkpoint_updates: dict[str, Any] = {}
            inherited_refs: list[str] = []
            if operation is not None:
                authorized_retry = (
                    retry_observed_operation_id == operation.id
                    and retry_observed_attempt == operation.attempt
                    and _operation_is_retryable(operation, now=now)
                )
                if not authorized_retry:
                    return (
                        workflow_repository._detach_operation(operation),
                        False,
                        workflow.workflow_revision,
                    )
                next_attempt = operation.attempt + 1
                if operation_type == "question_preparation":
                    (
                        initial_checkpoint_stage,
                        retry_checkpoint_updates,
                        inherited_refs,
                    ) = _question_preparation_retry_checkpoint(
                        operation,
                        next_attempt=next_attempt,
                        next_payload=validated_payload,
                    )
            else:
                creating_new = True
                next_attempt = 1
                operation = workflow_repository.WorkflowOperationRecord(
                    id=workflow_repository._new_id("op"),
                    assignment_id=task_id,
                    owner_id=owner_id,
                    operation_type=operation_type,
                    input_hash=input_hash,
                    created_at=now,
                )
                session.add(operation)

            combined_refs = workflow_repository._validate_artifact_refs(
                list(dict.fromkeys([*validated_refs, *inherited_refs]))
            )
            if combined_refs:
                matched_refs = set(session.scalars(
                    select(file_repository.StoredFileRecord.id)
                    .where(
                        file_repository.StoredFileRecord.id.in_(combined_refs),
                        file_repository.StoredFileRecord.owner_id == owner_id,
                        file_repository.StoredFileRecord.assignment_id == task_id,
                    )
                    .with_for_update()
                ))
                if matched_refs != set(combined_refs):
                    raise NotFound("stored_file")

            checkpoint = {
                **initial_checkpoint,
                **retry_checkpoint_updates,
                "operation_id": operation.id,
                "attempt": next_attempt,
            }
            validated_checkpoint = workflow_repository._validate_json_object(
                checkpoint,
                field="checkpoint",
                max_bytes=workflow_repository.MAX_OPERATION_CHECKPOINT_BYTES,
            )
            operation.attempt = next_attempt
            operation.status = "pending"
            operation.payload = validated_payload
            operation.progress = ({"workflow": "question_preparation", "stage_sequence": [],
                "preparation_counts": dict(checkpoint.get("preparation_counts") or {})}
                if operation_type == "question_preparation" and validated_payload.get("question_preparation_version") == 2 else {})
            operation.checkpoint_revision = 1
            operation.checkpoint_stage = initial_checkpoint_stage
            operation.checkpoint = validated_checkpoint
            operation.artifact_refs = combined_refs
            operation.terminal_summary = None
            operation.error_code = None
            operation.completed_at = None
            operation.expires_at = None
            operation.lease_owner = None
            operation.lease_token = None
            operation.lease_expires_at = None
            operation.lease_heartbeat_at = None
            operation.updated_at = now

            if operation_type == "question_preparation":
                from backend.services.linked_questions import before_input_publication
                shared_ids = before_input_publication(session, task_id, owner_id, "questions", combined_refs, workflow=workflow)
                replacement_file_ids = tuple(sorted(set(replacement_file_ids) | shared_ids))
            atomic_workflow_values = dict(workflow_values)
            for field in workflow_job_id_fields:
                atomic_workflow_values[field] = operation.id
            claimed = session.execute(
                update(workflow_repository.AssignmentWorkflowRecord)
                .where(
                    workflow_repository.AssignmentWorkflowRecord.assignment_id
                    == task_id,
                    workflow_repository.AssignmentWorkflowRecord.owner_id
                    == owner_id,
                    workflow_repository.AssignmentWorkflowRecord.workflow_revision
                    == expected_workflow_revision,
                    workflow_repository.AssignmentWorkflowRecord.active_operation
                    .is_(None),
                    workflow_repository.AssignmentWorkflowRecord.active_job_id
                    .is_(None),
                )
                .values(
                    **atomic_workflow_values,
                    workflow_revision=(
                        workflow_repository.AssignmentWorkflowRecord.workflow_revision
                        + 1
                    ),
                    updated_at=now,
                )
            )
            if claimed.rowcount != 1:
                session.expire_all()
                current_workflow = session.scalar(
                    select(workflow_repository.AssignmentWorkflowRecord).where(
                        workflow_repository.AssignmentWorkflowRecord.assignment_id
                        == task_id,
                        workflow_repository.AssignmentWorkflowRecord.owner_id
                        == owner_id,
                    )
                )
                if current_workflow is None:
                    raise NotFound("workflow")
                if (
                    current_workflow.active_operation is not None
                    or current_workflow.active_job_id is not None
                ):
                    raise InvalidTransition(
                        "Another workflow operation is active.",
                        code="workflow_busy",
                    )
                _raise_stale_revision()
            source_storage_repository.enqueue_replaced_source_cleanup_in_session(
                session,
                assignment_id=task_id,
                owner_id=owner_id,
                producer_operation_id=operation.id,
                producer_operation_attempt=next_attempt,
                source_file_ids=replacement_file_ids,
                keep_file_ids=tuple(combined_refs),
            )
            session.flush()
            return (
                workflow_repository._detach_operation(operation),
                True,
                expected_workflow_revision + 1,
            )
    except IntegrityError:
        # A concurrent same-input publisher may win the unique insert. It was
        # not part of the caller's reviewed retry snapshot, so replay it
        # without ever advancing its attempt.
        if not creating_new:
            raise
        operation = find_task_operation(
            task_id=task_id,
            owner_id=owner_id,
            operation_type=operation_type,
            input_hash=input_hash,
        )
        if operation is None:
            raise
        workflow = workflow_repository.get_live_workflow(
            task_id, owner_id=owner_id
        )
        return operation, False, workflow.workflow_revision


def _detail_error(error: DomainError, fallback: str) -> str:
    for candidate in (error.code, error.message):
        if candidate in _SAFE_ERROR_CODES:
            return candidate
    return fallback


def _raise_stale_revision() -> None:
    raise VersionConflict("The task changed while this operation was running.", code="stale_revision")


def _raise_replacement_confirmation_required() -> None:
    raise InvalidTransition(
        "Existing confirmed data can only be replaced after explicit confirmation.",
        code="replacement_confirmation_required",
    )


def _ensure_no_other_active_operation(
    *, task_id: str, owner_id: str, operation_type: str, input_hash: str,
    allow_supersede: bool = False,
    expected_revision: int | None = None,
):
    workflow = workflow_repository.get_live_workflow(
        task_id, owner_id=owner_id
    )
    workflow = _reconcile_terminal_active_operation(
        task_id=task_id, owner_id=owner_id, workflow=workflow
    )
    if expected_revision is not None and workflow.workflow_revision != expected_revision:
        _raise_stale_revision()
    if operation_type in {"question_preparation", "problem_extraction"}:
        from backend.services.linked_questions import require_replaceable
        require_replaceable(workflow)
    if not workflow.active_job_id:
        return workflow, None
    if workflow.active_operation == "grading":
        # Reconciliation above leaves only a genuinely queued/running grading
        # run active.  It is not a workflow-operation row and must never be
        # looked up in ``workflow_operations``.
        if allow_supersede:
            grading_repository.cancel(
                workflow.active_job_id, teacher_id=owner_id
            )
            return workflow_repository.get_live_workflow(
                task_id, owner_id=owner_id
            ), None
        raise InvalidTransition("The task is busy.", code="workflow_busy")
    try:
        active = workflow_repository.get_operation(
            workflow.active_job_id, owner_id=owner_id
        )
    except NotFound:
        raise InvalidTransition("The task is busy.", code="workflow_busy")
    if active.status not in {"pending", "running"} or _operation_is_retryable(active):
        return workflow, None
    if active.operation_type == operation_type and active.input_hash == input_hash:
        return workflow, active
    if allow_supersede:
        released = workflow_repository.supersede_workflow_operation(
            task_id,
            owner_id=owner_id,
            operation_id=active.id,
            expected_attempt=active.attempt,
        )
        if released is not None:
            return released, None
    raise InvalidTransition("The task is busy.", code="workflow_busy")


def _has_draft_questions(task_id: str) -> bool:
    with session_scope() as session:
        return bool(session.scalar(
            select(AssignmentQuestionRecord.id)
            .where(assignment_repository.active_question_clause(), AssignmentQuestionRecord.assignment_id == task_id)
            .limit(1)
        ))


def queue_task_problem_extraction(
    *, task_id: str, owner_id: str, filename: str, content: bytes,
    content_type: str | None, registry, input_hash: str | None = None,
    expected_workflow_revision: int | None = None,
    replace_confirmed: bool = False,
    extraction_options: dict[str, Any] | None = None,
) -> dict:
    """Persist and claim a problem-extraction job without doing OCR/LLM work."""
    assignment = assignment_repository.get_assignment(task_id, actor_id=owner_id)
    from backend.services.upload_contract import UploadContractError, validate_upload
    try:
        validated = validate_upload("legacy_problem", filename, content, content_type=content_type)
        if validated.extension == "docx":
            content_type = validated.media_type
    except UploadContractError as exc:
        raise ValidationError("The source upload is not allowed.", code=exc.code, details=exc.details) from None
    if assignment.status not in education.EDITABLE_ASSIGNMENT_STATUSES:
        raise InvalidTransition("assignment_not_editable")
    has_draft_questions = _has_draft_questions(task_id)
    workflow = workflow_repository.get_live_workflow(
        task_id, owner_id=owner_id
    )
    replacement_file_ids = (
        source_storage_repository.replacement_source_file_ids(
            assignment_id=task_id,
            owner_id=owner_id,
            operation_id=workflow.extract_job_id,
            family="problem",
        )
        if replace_confirmed or not has_draft_questions
        else ()
    )
    base_revision = (
        workflow.workflow_revision
        if expected_workflow_revision is None
        else expected_workflow_revision
    )
    recognition_provider_id = resolve_owner_default_provider_id(owner_id, registry)
    if recognition_provider_id is None or resolve_owner_default_provider(
        owner_id,
        registry,
    ) is None:
        raise ValidationError(
            "No enabled provider is available.", code="no_provider_configured"
        )
    digest = _hash_json({
        "source": input_hash or hashlib.sha256(content).hexdigest(),
        "replace_confirmed": replace_confirmed,
        "extraction_options": extraction_options or {},
        "recognition_provider_id": recognition_provider_id,
    })
    replacement_group_id = source_storage_repository.replacement_claim_group_id(
        assignment_id=task_id,
        family="problem",
        replacement_file_ids=replacement_file_ids,
    )
    replay = find_task_operation(
        task_id=task_id, owner_id=owner_id,
        operation_type="problem_extraction", input_hash=digest,
    )
    if replay is not None and not _operation_is_retryable(replay):
        return {
            "status": _operation_state(replay), "task_id": task_id,
            "job_id": replay.id, "workflow_revision": workflow.workflow_revision,
        }
    claim_base_revision = retryable_operation_claim_revision(
        workflow=workflow, replay=replay, requested_revision=base_revision,
    )
    if has_draft_questions and not replace_confirmed:
        _raise_replacement_confirmation_required()
    workflow, active = _ensure_no_other_active_operation(
        task_id=task_id, owner_id=owner_id,
        operation_type="problem_extraction", input_hash=digest,
        allow_supersede=replace_confirmed,
    )
    if active is not None:
        return {
            "status": "already_running", "task_id": task_id,
            "job_id": active.id, "workflow_revision": workflow.workflow_revision,
        }
    operation, created = workflow_repository.create_operation(
        assignment_id=task_id,
        owner_id=owner_id,
        operation_type="problem_extraction",
        input_hash=digest,
        payload={},
        expires_at=time.time() + _OPERATION_PUBLICATION_TTL_SECONDS,
        initial_status="preparing",
    )
    if not created:
        return {
            "status": _operation_state(operation), "task_id": task_id,
            "job_id": operation.id, "workflow_revision": workflow.workflow_revision,
        }
    remove_reporter(operation.id)
    try:
        source_sha256 = hashlib.sha256(content).hexdigest()
        stored = next((
            item for item in file_repository.list_files(
                owner_id=owner_id, assignment_id=task_id
            )
            if item.kind == "problem_source"
            and (validated.extension != "docx" or (item.original_name == filename and item.content_type == content_type))
            and item.sha256 == source_sha256
            and item.availability_status == "available"
        ), None)
        if stored is not None:
            source_storage_repository.renew_replacement_claim_for_staged_file(
                owner_id=owner_id,
                assignment_id=task_id,
                staged_file_id=stored.id,
                replacement_file_ids=replacement_file_ids,
                replacement_group_id=replacement_group_id,
            )
        if stored is None:
            stored = file_repository.save_file(
                storage=get_storage(), owner_id=owner_id,
                kind="problem_source", original_name=filename, content=content,
                content_type=content_type or "application/octet-stream",
                assignment_id=task_id,
                replacement_file_ids=replacement_file_ids,
                replacement_group_id=replacement_group_id,
            )
        source, _ = source_outcome_repository.register_source(
            owner_id=owner_id, assignment_id=task_id,
            operation_id=operation.id, expected_attempt=operation.attempt,
            order_index=0, stored_file_id=stored.id,
        )
        claimed_revision = activate_workflow_operation_atomic(
            task_id=task_id, owner_id=owner_id, operation_id=operation.id,
            expected_operation_attempt=operation.attempt,
            expected_workflow_revision=claim_base_revision,
            operation_payload={
                "source_id": source.id,
                "base_workflow_revision": claim_base_revision,
                "replace_confirmed": replace_confirmed,
                "extraction_options": extraction_options or {},
                "recognition_provider_id": recognition_provider_id,
            },
            workflow_changes={
                "presentation_status": "extracting_problems",
                "active_operation": "problem_extraction",
                "active_job_id": operation.id, "extract_job_id": operation.id,
                "problem_file_name": filename, "error_code": None,
                "question_recognition_provider_id": recognition_provider_id,
            },
            replacement_file_ids=replacement_file_ids,
            replacement_keep_file_ids=(stored.id,),
        )
    except VersionConflict:
        workflow_repository.update_operation(
            operation.id, owner_id=owner_id,
            expected_attempt=operation.attempt, status="error",
            error_code="stale_revision", completed_at=time.time(),
        )
        _raise_stale_revision()
    except Exception:
        workflow_repository.update_operation(
            operation.id, owner_id=owner_id,
            expected_attempt=operation.attempt, status="error",
            error_code="problem_extraction_failed", completed_at=time.time(),
        )
        raise
    return {
        "status": "started", "task_id": task_id, "job_id": operation.id,
        "workflow_revision": claimed_revision,
        "_job_attempt": operation.attempt,
        "_recognition_provider_id": recognition_provider_id,
    }


async def run_task_problem_extraction(
    *, task_id: str, owner_id: str, job_id: str, filename: str,
    content: bytes, registry, job_attempt: int,
    claimed_workflow_revision: int,
    replace_confirmed: bool, extraction_options: dict[str, Any] | None = None,
    recognition_provider_id: str | None = None,
) -> None:
    """Run a previously claimed extraction job and durably record its outcome."""
    try:
        provider = (
            _registry_provider(registry, recognition_provider_id, owner_id)
            if recognition_provider_id
            else None
        )
        if provider is None:
            raise ValidationError(
                "No enabled provider is available.", code="no_provider_configured"
            )
        reporter = get_or_create_reporter(job_id)
        await reporter.configure_workflow(
            "problem_recognition",
            ("reading_source", "recognizing_structure", "validating_questions", "completed"),
        )
        await reporter.set_phase("extracting")
        await reporter.set_stage_progress(
            "reading_source", total_steps=4, completed_steps=0,
            message="Reading problem source.",
        )
        from backend.services.question_sources import read_question_source, attach_recognition_review
        from backend.services.stage_provider_routing import StageProviderRoute
        read = await read_question_source(
            owner_id=owner_id, task_id=task_id, content=content, filename=filename,
            route=StageProviderRoute(route_id=recognition_provider_id, kind="llm", provider=provider),
            registry=registry, extraction_hint=str((extraction_options or {}).get("extraction_hint") or ""),
            options=(extraction_options or {}).get("recognition_options"), reporter=reporter,
            text_reader=extract_text_from_upload,
            retry_key=f"{job_id}:{job_attempt}" if job_attempt > 1 else None,
            fresh_failed_retry=job_attempt > 1,
            media_slot_timeout_seconds=None,
        )
        text = read.text
        problem_data: dict[str, dict] = {}
        await extract_problems(
            text, provider, problem_data, reporter=reporter,
            structure_mode=str((extraction_options or {}).get("structure_mode") or "organized"),
            extraction_hint=str((extraction_options or {}).get("extraction_hint") or ""),
            confirmed_candidates=list((extraction_options or {}).get("confirmed_candidates") or []),
            manage_progress_lifecycle=False,
        )
        attach_recognition_review(problem_data, [{"recognition": read.recognition}])
        await reporter.set_stage_progress(
            "validating_questions", total_steps=4, completed_steps=3,
            message="Validating recognized questions.",
        )
        await reporter.set_stage_progress(
            "completed", total_steps=4, completed_steps=4,
            message="Problem recognition completed.",
        )
        await reporter.set_phase("done")
        snapshot = (await reporter.snapshot()).model_dump(mode="json")
        _replace_draft_questions(
            task_id, owner_id, problem_data, filename,
            expected_workflow_revision=claimed_workflow_revision,
            replace_confirmed=replace_confirmed,
            operation_id=job_id,
            expected_operation_attempt=job_attempt,
            operation_progress=snapshot,
            recognition_provider_id=recognition_provider_id,
        )
    except Exception as exc:
        code = classify_background_error(exc, "problem_extraction_failed")
        logger.warning(
            "Background problem extraction failed; job_id=%s code=%s exception_type=%s",
            job_id,
            code,
            type(exc).__name__,
        )
        _fail_operation(
            task_id, owner_id, job_id, job_attempt, code
        )
    finally:
        # The operation row stores the terminal snapshot. Do not retain a
        # second in-memory copy of task/question progress after the worker.
        remove_reporter(job_id)


def _registry_for_owner(owner_id: str):
    from backend.llm.registry import _build_scoped_registry

    with session_scope() as session:
        record = session.get(UserRecord, owner_id)
        if record is None:
            raise NotFound("workflow_operation_owner")
        user = User(
            id=record.id,
            username=record.username,
            email=record.email or "",
            role=record.role,
            password_hash=record.password_hash,
            created_at=record.created_at,
            is_active=record.is_active,
        )
    return _build_scoped_registry(user)


async def run_durable_problem_extraction(operation) -> None:
    from backend.services.problem_extraction import run_problem_extraction

    try:
        await run_problem_extraction(
            operation,
            registry_factory=_registry_for_owner,
            extract_text=extract_text_from_upload,
            extract_questions=extract_problems,
            commit=_replace_draft_questions,
        )
    except Exception as exc:
        from backend.domain.errors import LeaseLost

        if isinstance(exc, LeaseLost):
            raise
        code = (
            _detail_error(exc, "problem_extraction_failed")
            if isinstance(exc, DomainError)
            else classify_background_error(exc, "problem_extraction_failed")
        )
        _fail_operation(
            operation.assignment_id,
            operation.owner_id,
            operation.operation_id,
            operation.attempt,
            code,
            expected_lease_token=operation.lease_token,
        )


def _replace_draft_questions(
    task_id: str, owner_id: str, problem_data: dict[str, dict], filename: str,
    *, expected_workflow_revision: int | None = None,
    replace_confirmed: bool = False, operation_id: str | None = None,
    expected_operation_attempt: int | None = None,
    expected_lease_token: str | None = None,
    expected_checkpoint_revision: int | None = None,
    expected_active_operation: str | None = None,
    operation_progress: dict | None = None,
    operation_checkpoint: dict | None = None,
    operation_artifact_refs: list[str] | None = None,
    operation_checkpoint_stage: str = "completed",
    recognition_provider_id: str | None = None,
    manual_recovery: bool = False,
) -> int:
    """Atomically CAS the workflow and replace the complete draft question set."""
    now = time.time()
    validated_progress = workflow_repository._validate_json_object(
        operation_progress or {},
        field="progress",
        max_bytes=workflow_repository.MAX_OPERATION_PROGRESS_BYTES,
    )
    validated_checkpoint = workflow_repository._validate_json_object(
        operation_checkpoint or {},
        field="checkpoint",
        max_bytes=workflow_repository.MAX_OPERATION_CHECKPOINT_BYTES,
    )
    validated_refs = workflow_repository._validate_artifact_refs(
        operation_artifact_refs or []
    )
    terminal_summary = workflow_repository._validate_json_object(
        {"problem_count": len(problem_data)},
        field="terminal_summary",
        max_bytes=workflow_repository.MAX_OPERATION_TERMINAL_SUMMARY_BYTES,
    )
    with session_scope() as session:
        operation = None
        if operation_id is not None:
            if expected_operation_attempt is None:
                raise ValidationError("operation_attempt_required")
            operation = _cas_operation_attempt_for_write(
                session, task_id=task_id, owner_id=owner_id,
                operation_id=operation_id,
                expected_operation_attempt=expected_operation_attempt,
                expected_statuses=("error",) if manual_recovery else ("running",),
                expected_lease_token=expected_lease_token,
                expected_checkpoint_revision=expected_checkpoint_revision,
            )
            if validated_refs:
                matched_refs = set(session.scalars(select(
                    file_repository.StoredFileRecord.id
                ).where(
                    file_repository.StoredFileRecord.id.in_(validated_refs),
                    file_repository.StoredFileRecord.owner_id == owner_id,
                    file_repository.StoredFileRecord.assignment_id == task_id,
                )))
                if matched_refs != set(validated_refs):
                    raise NotFound("stored_file")
        workflow = session.scalar(
            select(workflow_repository.AssignmentWorkflowRecord)
            .where(
                workflow_repository.AssignmentWorkflowRecord.assignment_id
                == task_id,
                workflow_repository.AssignmentWorkflowRecord.owner_id == owner_id,
            )
            .with_for_update()
        )
        if workflow is None:
            raise NotFound("workflow")
        assignment = workflow_repository._lock_live_assignment(
            session, assignment_id=task_id, owner_id=owner_id
        )
        allowed_statuses = list(education.EDITABLE_ASSIGNMENT_STATUSES)
        if replace_confirmed:
            allowed_statuses.append(education.AssignmentStatus.PUBLISHED.value)
        if assignment.status not in allowed_statuses:
            raise InvalidTransition("assignment_not_editable")
        retained_versions = dict(session.execute(select(
            AssignmentQuestionRecord.q_id, func.max(AssignmentQuestionRecord.version)
        ).where(AssignmentQuestionRecord.assignment_id == task_id,
            AssignmentQuestionRecord.source["removed_from_review"].as_boolean().is_(True)
        ).group_by(AssignmentQuestionRecord.q_id)).all())
        existing = session.scalars(select(AssignmentQuestionRecord).where(
            assignment_repository.active_question_clause(),
            AssignmentQuestionRecord.assignment_id == task_id
        )).all()
        if existing and not replace_confirmed:
            _raise_replacement_confirmation_required()
        expected = (
            workflow.workflow_revision
            if expected_workflow_revision is None
            else expected_workflow_revision
        )
        if workflow.workflow_revision != expected:
            _raise_stale_revision()
        if expected_active_operation is not None and (
            workflow.active_operation != expected_active_operation
            or workflow.active_job_id != operation_id
        ):
            _raise_stale_revision()
        if manual_recovery:
            awaiting_count = (operation is not None
                and (operation.checkpoint or {}).get("manual_question_count_required") is True
                and workflow.presentation_status == "problems_ready"
                and workflow.extract_job_id == operation_id
                and workflow.last_failed_job_id is None and not existing)
            if operation is None or workflow.active_job_id or (
                workflow.last_failed_job_id != operation_id and not awaiting_count
            ):
                _raise_stale_revision()
        workflow.workflow_revision += 1
        workflow.presentation_status = "problems_ready"
        workflow.active_operation = None
        workflow.active_job_id = None
        workflow.problem_file_name = filename
        workflow.question_recognition_provider_id = recognition_provider_id
        workflow.parse_job_id = None
        workflow.grading_job_id = None
        workflow.last_failed_job_id = None
        workflow.submission_file_name = None
        workflow.pending_submission_file_name = None
        workflow.submission_roster_name = None
        workflow.submission_recognition_provider_id = None
        workflow.reference_file_name = None
        workflow.test_cases_file_name = None
        workflow.analysis_status = "not_generated"
        workflow.analysis_generated_at = None
        workflow.analysis_error_code = None
        workflow.error_code = None
        workflow.updated_at = now
        session.execute(delete(AssignmentQuestionRecord).where(
            assignment_repository.active_question_clause(),
            AssignmentQuestionRecord.assignment_id == task_id
        ))
        # A new question set invalidates every recognized submission and every
        # result derived from it.  Deactivate the old student presentation so
        # no stale submission can remain in the current task generation.
        session.execute(
            update(workflow_repository.AssignmentStudentPresentationRecord)
            .where(
                workflow_repository.AssignmentStudentPresentationRecord.assignment_id
                == task_id
            )
            .values(is_active=False, updated_at=now)
        )
        for index, (q_id, raw) in enumerate(problem_data.items()):
            structure = MajorQuestionStructureV1.model_validate(
                raw.get("question_structure")
                or build_major_question_structure(
                    raw,
                    major_order=index,
                    structure_source="deterministic",
                    review_status="needs_review",
                ).model_dump()
            )
            try:
                rubric_summary = validate_rubric_points(
                    str(raw.get("criterion") or ""),
                    float(raw.get("max_score") or 10),
                    structure, rubric_draft=raw.get("rubric_draft"),
                )
            except QuestionRubricValidationError as exc:
                if manual_recovery:
                    # An incomplete saved rubric is an editable draft. Keep its
                    # literal content; existing review gates still reject it.
                    rubric_summary = exc.summary
                else:
                    raise ValidationError(
                        "Explicit subpart rubric points must add up to the major-question maximum.",
                        code=exc.summary.issue_code or "rubric_subpart_points_mismatch",
                    ) from exc
            source = {
                "origin": "figma_task_facade",
                "filename": filename,
                "presentation": {
                    "review_status": raw.get("review_status", "needs_review"),
                    "max_score_source": raw.get("max_score_source") or (
                        "default_10"
                        if float(raw.get("max_score") or 10) == 10
                        else "legacy"
                    ),
                    "max_score_review_status": raw.get(
                        "max_score_review_status", "needs_review"
                    ),
                    "question_structure": structure.model_dump(),
                    "rubric_point_summary": rubric_summary.model_dump(),
                    **({"code_output": raw["code_output"]} if raw.get("code_output") else {}),
                    "solution_code": raw.get("solution_code"),
                    "recognition_confidence": raw.get("recognition_confidence"),
                    "material_provenance": raw.get("material_provenance", {}),
                    "ai_completion_provenance": raw.get("ai_completion_provenance", {}),
                    "rubric_draft": raw.get("rubric_draft"),
                    "rubric_generation_preferences": raw.get("rubric_generation_preferences", {}),
                    "rubric_schema_version": 2,
                    "preparation_issues": raw.get("preparation_issues", []),
                },
            }
            retire_default_max_score_review(source["presentation"])
            session.add(AssignmentQuestionRecord(
                id=f"q_{uuid.uuid4().hex[:12]}", assignment_id=task_id,
                q_id=str(raw.get("q_id") or q_id), order_index=index,
                number=raw["number"] if isinstance(raw.get("number"), str) else str(index + 1),
                type=normalize_question_type(raw.get("type")),
                stem=str(raw.get("stem") or ""),
                criterion=str(raw.get("criterion") or ""),
                max_score=float(raw.get("max_score") or 10),
                reference_answer=raw.get("reference_answer"),
                test_cases=_validated_test_cases(raw.get("stem"), raw.get("type"), raw.get("test_cases")), source=source,
                version=retained_versions.get(str(raw.get("q_id") or q_id), 0) + 1, created_at=now, updated_at=now,
            ))
        assignment.status = education.AssignmentStatus.READY.value
        assignment.published_at = None
        assignment.version += 1
        assignment.updated_at = now
        if operation is not None and manual_recovery:
            # Preserve the failed attempt and its diagnostic evidence. Only the
            # teacher's workflow moves forward; this is not model success.
            operation.checkpoint = validated_checkpoint
            operation.checkpoint_revision += 1
            operation.updated_at = now
            return expected + 1
        if operation is not None:
            payload = dict(operation.payload or {})
            payload.update({"filename": filename, "problem_count": len(problem_data)})
            from backend.services.workflow_deadlines import CHECKPOINT_KEY, guard_publication
            guard_publication(session, (operation.checkpoint or {}).get(CHECKPOINT_KEY), operation.operation_type)
            operation.status = "done"
            operation.progress = validated_progress
            operation.payload = payload
            operation.error_code = None
            operation.completed_at = now
            operation.updated_at = now
            operation.checkpoint_revision += 1
            operation.checkpoint_stage = operation_checkpoint_stage
            operation.checkpoint = validated_checkpoint
            operation.artifact_refs = validated_refs
            operation.terminal_summary = terminal_summary
            operation.lease_owner = None
            operation.lease_token = None
            operation.lease_expires_at = None
            operation.lease_heartbeat_at = None
        return expected + 1


def require_current_submission_pipeline(payload):
    if "manual_saved_sources" in (payload or {}) or (payload or {}).get("submission_structure_version") != 2:
        raise InvalidTransition("Saved text AI recovery has been retired.", code="saved_text_recovery_retired")


def _submission_operation_guard(expected_revision: int | None):
    """Bind the revision before choosing how to replace an active submission."""
    from functools import partial

    if expected_revision is None:
        return _ensure_no_other_active_operation
    return partial(_ensure_no_other_active_operation, expected_revision=expected_revision)


def queue_task_submission_parsing(
    *, task_id: str, owner_id: str, filename: str, content: bytes | None,
    content_type: str | None, registry, identity_mode: str = "filename",
    roster_entries: list[dict[str, str]] | None = None,
    roster_name: str | None = None, recognition_provider_id: str | None = None,
    upload_id: str | None = None,
    replace_confirmed: bool = False,
    acknowledged_restart_from: str | None = None,
    automatic_recovery_attempt: int = 0,
    retry_from: dict | None = None,
    expected_workflow_revision: int | None = None,
    manual_saved_sources: dict | None = None,
    large_zip_pdfs: bool | None = None, saved_zip_job_id: str | None = None,
) -> dict:
    if manual_saved_sources is not None:
        raise InvalidTransition("Saved text AI recovery has been retired.", code="saved_text_recovery_retired")
    # Freeze the archive policy for the durable runner and its recovery paths.
    if large_zip_pdfs is None:
        from backend.services.frontier_demo import USER_PREFIX
        large_zip_pdfs = (filename or "").lower().endswith(".zip") and not owner_id.startswith((USER_PREFIX, "demo_"))
    assignment = assignment_repository.get_assignment(task_id, actor_id=owner_id)
    from backend.services.upload_contract import UploadContractError, validate_submission_upload
    manifest = saved_zip = None
    if content is None:
        from backend.db.class_zip_repository import unavailable, validate_container
        origin_id = saved_zip_job_id or (retry_from or {}).get("operation_id")
        workflow = workflow_repository.get_live_workflow(task_id, owner_id=owner_id)
        if not origin_id or workflow.parse_job_id != origin_id:
            raise unavailable()
        original = workflow_repository.get_operation(origin_id, owner_id=owner_id)
        manifest = (original.payload or {}).get("class_zip")
        if (not manifest or original.assignment_id != task_id or original.status not in {"done", "error"}
                or original.operation_type not in {"submission_recognition", "submission_manual_review"}):
            raise unavailable()
        saved_zip = get_file(file_id=original.payload["input_file_id"], owner_id=owner_id)
        validate_container(saved_zip, manifest, owner_id, task_id)
        filename, content_type, large_zip_pdfs = saved_zip.original_name, saved_zip.content_type, True
    try:
        expanded_size = sum(manifest["sizes"]) if manifest else validate_submission_upload(filename, content, class_zip=large_zip_pdfs, owner_id=owner_id)
    except UploadContractError as exc:
        raise ValidationError("The submission upload is not allowed.", code=exc.code, details=exc.details) from None
    questions = assignment_repository.list_questions(task_id, teacher_id=owner_id)
    if not questions:
        raise InvalidTransition("problems_required")
    question_issues = _question_review_blockers(questions)
    if question_issues:
        raise InvalidTransition(question_issues[0], code=question_issues[0])
    active_submissions = _active_submissions(task_id, owner_id)
    if active_submissions and not replace_confirmed:
        _raise_replacement_confirmation_required()
    route = resolve_stage_provider_route(
        owner_id=owner_id,
        registry=registry,
        requested_route_id=recognition_provider_id,
    )
    resolved_provider_id = route.route_id
    route_fingerprint = stage_provider_configuration_fingerprint(owner_id=owner_id, route=route, registry=registry)
    question_snapshot = [(q.id, q.version) for q in questions]
    workflow = workflow_repository.get_live_workflow(
        task_id, owner_id=owner_id
    )
    if expected_workflow_revision is not None and workflow.workflow_revision != expected_workflow_revision:
        _raise_stale_revision()
    # Recheck the same revision inside the guard, before any cancellation.
    _ensure_no_other_active_operation = _submission_operation_guard(
        expected_workflow_revision if upload_id else None
    )
    replacement_file_ids = (
        source_storage_repository.replacement_source_file_ids(
            assignment_id=task_id,
            owner_id=owner_id,
            operation_id=workflow.parse_job_id,
            family="submission",
        )
        if replace_confirmed or not active_submissions
        else ()
    )
    digest = _hash_json({
        "submission_structure_version": 2,
        "input_workflow_revision": workflow.workflow_revision,
        "sha256": saved_zip.sha256 if saved_zip else hashlib.sha256(content).hexdigest(),
        "identity_mode": identity_mode,
        "roster": roster_entries or [],
        "provider": resolved_provider_id,
        "provider_configuration_fingerprint": route_fingerprint,
        "question_snapshot": question_snapshot,
        "replace_confirmed": replace_confirmed,
        **({"acknowledged_restart_from": acknowledged_restart_from} if acknowledged_restart_from else {}),
        **({"retry_from": retry_from} if retry_from else {}),
    })
    replacement_group_id = source_storage_repository.replacement_claim_group_id(
        assignment_id=task_id,
        family="submission",
        replacement_file_ids=replacement_file_ids,
    )
    replay = find_task_operation(
        task_id=task_id,
        owner_id=owner_id,
        operation_type="submission_recognition",
        input_hash=digest,
    )
    if replay is not None and not _operation_is_retryable(replay):
        return {
            "status": _operation_state(replay),
            "task_id": task_id,
            "job_id": replay.id,
            "workflow_revision": workflow.workflow_revision,
        }
    if (replay is not None and expanded_size is None) or retry_from or saved_zip:
        # Exact-input retry reuses registered originals and per-source results.
        # Retiring those files here would invalidate OCR caches before recovery.
        replacement_file_ids = ()
        replacement_group_id = None
    # Freeze this choice on the parent operation. Old or retried work must
    # keep its child OCR identity and any uncertain-submission checkpoint.
    initial_clock = {}
    timeout_profile = SOURCE_TIMEOUT_PROFILE
    execution_scope = f"{task_id}:{digest}"
    if replay is not None:
        if (replay.checkpoint or {}).get("structure_inflight") and not acknowledged_restart_from:
            raise InvalidTransition("A repeated model call may be billed.", code="provider_submit_uncertain")
        timeout_profile = (replay.payload or {}).get("recognition_timeout_profile")
        execution_scope = (replay.payload or {}).get("recognition_execution_scope")
    elif retry_from or acknowledged_restart_from:
        if retry_from:
            origin_id, origin_attempt = retry_from.get("operation_id"), retry_from.get("attempt")
        else:
            try:
                origin_id, attempt_text = acknowledged_restart_from.rsplit(":", 1)
                origin_attempt = int(attempt_text)
            except (ValueError, AttributeError):
                raise ValidationError("Recognition inputs changed.", code="recognition_plan_changed") from None
        origin = workflow_repository.get_operation(origin_id, owner_id=owner_id)
        if (origin.assignment_id != task_id or origin.operation_type != "submission_recognition"
                or origin.attempt != origin_attempt):
            raise ValidationError("Recognition inputs changed.", code="recognition_plan_changed")
        require_current_submission_pipeline(origin.payload)
        if automatic_recovery_attempt and (
            origin.payload.get("provider_configuration_fingerprint") != route_fingerprint
            or origin.payload.get("question_snapshot") != [[q.id, q.version] for q in questions]
        ):
            raise InvalidTransition("Recognition recovery inputs changed.", code="recognition_plan_changed")
        if (origin.checkpoint or {}).get("structure_inflight") and not acknowledged_restart_from:
            raise InvalidTransition("A repeated model call may be billed.", code="provider_submit_uncertain")
        if automatic_recovery_attempt:
            from backend.services.workflow_deadlines import continuation_checkpoint
            initial_clock = continuation_checkpoint(origin)
        timeout_profile = (origin.payload or {}).get("recognition_timeout_profile")
        if retry_from:
            execution_scope = (origin.payload or {}).get("recognition_execution_scope")
    # A rejected ZIP must not cancel the current recognition or leave a
    # half-adopted generation. Supersede it in the publication transaction.
    superseded_zip = active = None
    if (expanded_size is not None and replace_confirmed and workflow.active_job_id
            and workflow.active_job_id == workflow.parse_job_id):
        prior = workflow_repository.get_operation(workflow.active_job_id, owner_id=owner_id)
        if prior.status in {"pending", "running"} and prior.operation_type == "submission_recognition":
            superseded_zip = (prior.id, prior.attempt)
    if not superseded_zip:
        workflow, active = _ensure_no_other_active_operation(
            task_id=task_id, owner_id=owner_id,
            operation_type="submission_recognition", input_hash=digest,
            allow_supersede=replace_confirmed,
        )
    if active is not None:
        return {
            "status": "already_running", "task_id": task_id,
            "job_id": active.id, "workflow_revision": workflow.workflow_revision,
        }
    operation, created = workflow_repository.create_operation(
        assignment_id=task_id, owner_id=owner_id,
        operation_type="submission_recognition", input_hash=digest,
        payload={}, expires_at=time.time() + _OPERATION_PUBLICATION_TTL_SECONDS,
        initial_status="preparing",
    )
    if not created:
        return {
            "status": _operation_state(operation), "task_id": task_id,
            "job_id": operation.id, "workflow_revision": workflow.workflow_revision,
        }
    remove_reporter(operation.id)
    workflow_changes: dict[str, Any] = {
        "presentation_status": "parsing_submissions",
        "active_operation": "submission_recognition",
        "active_job_id": operation.id,
        "parse_job_id": operation.id,
        "pending_submission_file_name": filename,
        "submission_identity_mode": identity_mode,
        "submission_roster_name": roster_name,
        "submission_recognition_provider_id": resolved_provider_id,
        "error_code": None,
    }
    if replace_confirmed:
        # The teacher explicitly accepted downstream invalidation. Detach the
        # previous grading generation at claim time so a failed recognition
        # attempt cannot surface the obsolete grading error or result again.
        workflow_changes.update({
            "grading_job_id": None,
            "last_failed_job_id": None,
            "analysis_status": "not_generated",
            "analysis_result_version": None,
            "analysis_generated_at": None,
            "analysis_error_code": None,
        })
    staged_zip = None
    try:
        is_archive = (filename or "").lower().endswith(ARCHIVE_EXTENSIONS)
        source_kind = "submission_container" if is_archive else "submission_source"
        if saved_zip:
            stored = saved_zip
        elif expanded_size is not None and not retry_from:
            from backend.tools.file_processing import class_zip_sizes
            sizes = class_zip_sizes(content)
            staged_zip = stored = file_repository.stage_class_zip(
                storage=get_storage(), owner_id=owner_id, assignment_id=task_id, filename=filename,
                content=content, expanded_bytes=expanded_size, replacement_file_ids=replacement_file_ids,
                replacement_group_id=replacement_group_id)
            manifest = dict(version=1, id=stored.id, sha256=stored.sha256, sizes=sizes, members={})
        else:
            stored = next((
                item for item in file_repository.list_files(
                    owner_id=owner_id, assignment_id=task_id
                )
                if item.kind == source_kind
                and item.sha256 == hashlib.sha256(content).hexdigest()
                and item.availability_status == "available"
            ), None)
            if stored is not None:
                source_storage_repository.renew_replacement_claim_for_staged_file(
                    owner_id=owner_id,
                    assignment_id=task_id,
                    staged_file_id=stored.id,
                    replacement_file_ids=replacement_file_ids,
                    replacement_group_id=replacement_group_id,
                )
            if stored is None:
                stored = file_repository.save_file(
                    storage=get_storage(), owner_id=owner_id,
                    kind=source_kind, original_name=filename,
                    content=content,
                    content_type=infer_upload_content_type(
                        filename, content_type, content
                    ),
                    assignment_id=task_id,
                    replacement_file_ids=replacement_file_ids,
                    replacement_group_id=replacement_group_id,
                )
        source_ids: list[str] = []
        if not is_archive:
            source, _ = source_outcome_repository.register_source(
                owner_id=owner_id, assignment_id=task_id,
                operation_id=operation.id, expected_attempt=operation.attempt,
                order_index=0, stored_file_id=stored.id,
            )
            source_ids.append(source.id)
        workflow_repository.save_operation_checkpoint(
            operation.id,
            owner_id=owner_id,
            expected_attempt=operation.attempt,
            expected_checkpoint_revision=operation.checkpoint_revision,
            stage="submission_source_saved",
            checkpoint={"input_file_id": stored.id, **initial_clock},
            artifact_refs=[] if staged_zip else [stored.id],
        )
        claimed_revision = activate_workflow_operation_atomic(
            task_id=task_id, owner_id=owner_id, operation_id=operation.id,
            expected_operation_attempt=operation.attempt,
            expected_workflow_revision=workflow.workflow_revision,
            operation_payload={
                "input_file_id": stored.id,
                **({"class_zip": manifest} if manifest else {}),
                "source_ids": source_ids,
                "submission_structure_version": 2,
                "base_workflow_revision": workflow.workflow_revision,
                # Publish the receipt only with the workflow claim. Never use
                # a caller's correlation ID for authorization or deduplication.
                **({"upload_receipt": {"id": upload_id, "revision": expected_workflow_revision}} if upload_id else {}),
                "identity_mode": identity_mode,
                "roster_entries": roster_entries or [],
                "roster_name": roster_name,
                "recognition_provider_id": resolved_provider_id,
                "recognition_timeout_profile": timeout_profile,
                "recognition_execution_scope": execution_scope,
                "provider_configuration_fingerprint": route_fingerprint,
                "question_snapshot": question_snapshot,
                "replace_confirmed": replace_confirmed,
                **({"large_zip_pdfs": True} if large_zip_pdfs else {}),
                **({"large_class_zip": True} if expanded_size is not None and
                   max(saved_zip.size_bytes if saved_zip else len(content), expanded_size) > SUBMISSION_UPLOAD_MAX_BYTES else {}),
                **({"automatic_recovery_attempt": automatic_recovery_attempt} if automatic_recovery_attempt else {}),
                **({"acknowledged_restart_from": acknowledged_restart_from} if acknowledged_restart_from else {}),
                **({"retry_from": retry_from} if retry_from else {}),
            },
            workflow_changes=workflow_changes,
            replacement_file_ids=replacement_file_ids,
            replacement_keep_file_ids=(stored.id,),
            staged_zip_id=staged_zip.id if staged_zip else None, superseded_zip=superseded_zip,
        )
    except VersionConflict:
        if staged_zip:
            file_repository.discard_unpublished_zip(staged_zip, get_storage())
        workflow_repository.update_operation(
            operation.id, owner_id=owner_id,
            expected_attempt=operation.attempt, status="error",
            error_code="stale_revision", completed_at=time.time(),
        )
        _raise_stale_revision()
    except Exception:
        if staged_zip:
            file_repository.discard_unpublished_zip(staged_zip, get_storage())
        workflow_repository.update_operation(
            operation.id, owner_id=owner_id,
            expected_attempt=operation.attempt, status="error",
            error_code="submission_parse_failed", completed_at=time.time(),
        )
        raise
    return {
        "status": "started", "task_id": task_id, "job_id": operation.id,
        "workflow_revision": claimed_revision,
        "_job_attempt": operation.attempt,
        "_recognition_provider_id": resolved_provider_id,
    }


def _zip_waiting_for_memory(operation) -> bool:
    return (operation.status == "error" and operation.error_code in {"submission_memory_busy", "provider_submit_uncertain"}
            and bool((operation.payload or {}).get("large_class_zip")))


def require_submission_retryable_sources(*, operation, owner_id: str) -> None:
    """Reject unchanged, unusable originals at every automatic restart entry."""
    results = source_outcome_repository.list_source_results(
        operation_id=operation.id, owner_id=owner_id, attempt=operation.attempt,
    )
    if _zip_waiting_for_memory(operation) and len(results) < len(operation.payload.get("class_zip", {}).get("sizes", [])):
        return  # Unread members still have the original archive, even if an earlier file was invalid.
    unfinished = [result.outcome for result in results
                  if result.outcome is None or result.outcome.status not in {"parsed", "identity_conflict"}]
    if unfinished and all(outcome is not None
                          and source_requires_reupload(outcome.stable_error_code, outcome.retryable)
                          for outcome in unfinished):
        raise InvalidTransition(
            "Correct or replace the files before restarting recognition.",
            code="submission_retry_requires_reupload",
        )


def load_submission_retry_upload(
    *,
    task_id: str,
    owner_id: str,
    job_id: str,
    for_manual_review: bool = False,
) -> dict[str, Any]:
    """Load a failed submission upload from owner-scoped durable storage."""
    operation = workflow_repository.get_operation(job_id, owner_id=owner_id)
    if (
        operation.assignment_id != task_id
        or operation.operation_type != "submission_recognition"
    ):
        raise NotFound("submission_recognition")
    require_current_submission_pipeline(operation.payload)
    if operation.status not in {"error", "done"}:
        raise InvalidTransition(
            "Only a failed recognition operation can reuse its originals.",
            code="submission_retry_not_available",
        )
    # A model change cannot repair immutable file errors. Preserve mixed batches'
    # recoverable work, but do not reopen/requeue an unchanged, unusable upload.
    if not for_manual_review:
        require_submission_retryable_sources(operation=operation, owner_id=owner_id)
    payload = dict(operation.payload or {})
    manifest = payload.get("class_zip")
    stored = get_file(file_id=payload["input_file_id"], owner_id=owner_id) if manifest else None
    if manifest:
        from backend.db.class_zip_repository import validate_container
        validate_container(stored, manifest, owner_id, task_id)
    for file_id in (() if manifest else operation.artifact_refs):
        candidate = get_file(file_id=file_id, owner_id=owner_id)
        if (
            candidate is not None
            and candidate.assignment_id == task_id
            and candidate.kind == "submission_container"
        ):
            stored = candidate
            break
    if stored is None:
        sources = source_outcome_repository.list_sources(
            operation_id=operation.id,
            owner_id=owner_id,
            attempt=operation.attempt,
        )
        if len(sources) == 1:
            candidate = get_file(
                file_id=sources[0].stored_file_id,
                owner_id=owner_id,
            )
            if (
                candidate is not None
                and candidate.assignment_id == task_id
                and candidate.kind == "submission_source"
            ):
                stored = candidate
    from backend.services.upload_contract import UploadContractError, submission_upload_limit, validate_submission_upload
    from backend.services.class_zip_capacity import read_stored_submission
    class_zip = bool(payload.get("large_zip_pdfs"))
    maximum = submission_upload_limit(stored.original_name if stored else "", class_zip, SUBMISSION_UPLOAD_MAX_BYTES, owner_id=owner_id)
    if stored is None or stored.size_bytes > maximum:
        raise InvalidTransition(
            "The original upload is not available for retry.",
            code="submission_retry_source_unavailable",
        )
    content = None
    if not manifest:
        content = read_stored_submission(get_storage(), stored, maximum)
        if (not content or len(content) > maximum or len(content) != stored.size_bytes
                or hashlib.sha256(content).hexdigest() != stored.sha256):
            raise InvalidTransition(
                "The original upload is not available for retry.",
                code="submission_retry_source_unavailable",
            )
        try:
            validate_submission_upload(stored.original_name, content, class_zip=class_zip, owner_id=owner_id)
        except UploadContractError as exc:
            raise ValidationError("The saved upload is not allowed.", code=exc.code, details=exc.details) from None
    return {
        "filename": stored.original_name,
        "content": content,
        "content_type": payload.get("content_type") or stored.content_type,
        "identity_mode": str(payload.get("identity_mode") or "filename"),
        "roster_entries": list(payload.get("roster_entries") or []),
        "roster_name": payload.get("roster_name"),
        "replace_confirmed": bool(payload.get("replace_confirmed")),
        "retry_from": {"operation_id": operation.id, "attempt": operation.attempt},
    }


SUBMISSION_RESULT_ARTIFACT_MAX_BYTES = 16 * 1024 * 1024


def _submission_result_artifact(
    *, owner_id: str, task_id: str, job_id: str, job_attempt: int,
):
    expected_name = f"{job_id}-attempt-{job_attempt}-parsed.json"
    return next((
        item for item in file_repository.list_files(
            owner_id=owner_id, assignment_id=task_id
        )
        if item.kind == "submission_recognition_result"
        and item.original_name == expected_name
    ), None)


def _serialize_submission_results(
    results: list[SubmissionSourceParseResult],
) -> bytes:
    return json.dumps([
        {
            "source_id": result.source_id,
            "stored_file_id": result.stored_file_id,
            "filename": result.filename,
            "status": result.status,
            "student": result.student,
            "student_candidate": result.student_candidate,
            "matched_answer_count": result.matched_answer_count,
            "unknown_question_ids": list(result.unknown_question_ids),
            "stable_error_code": result.stable_error_code,
            "failure_phase": result.failure_phase,
            "retryable": result.retryable,
        }
        for result in results
    ], ensure_ascii=False, separators=(",", ":")).encode("utf-8")


class _InvalidSubmissionReceipt(RuntimeError):
    """The stored result cannot establish a verified answer."""


def _load_submission_results(artifact) -> list[SubmissionSourceParseResult]:
    limit = SUBMISSION_RESULT_ARTIFACT_MAX_BYTES
    if artifact.availability_status != "available" or artifact.size_bytes > limit:
        raise _InvalidSubmissionReceipt("recognition_artifact_unavailable")
    with get_storage().open(artifact.storage_key) as stream:
        body = stream.read(limit + 1)
    if len(body) != artifact.size_bytes or hashlib.sha256(body).hexdigest() != artifact.sha256:
        raise _InvalidSubmissionReceipt("recognition_artifact_invalid")
    payload = json.loads(body.decode("utf-8"))
    if not isinstance(payload, list) or not payload:
        raise _InvalidSubmissionReceipt("submission_parse_invalid")
    return [SubmissionSourceParseResult(
        source_id=str(item["source_id"]),
        stored_file_id=str(item["stored_file_id"]),
        filename=str(item["filename"]),
        status=item["status"],
        student=item.get("student"),
        student_candidate=item.get("student_candidate"),
        matched_answer_count=int(item.get("matched_answer_count") or 0),
        unknown_question_ids=tuple(item.get("unknown_question_ids") or []),
        stable_error_code=item.get("stable_error_code"),
        failure_phase=item.get("failure_phase"),
        retryable=bool(item.get("retryable")),
    ) for item in payload if isinstance(item, dict)]


async def _restore_legacy_native_result(result, problems, task_id, owner_id):
    from backend.tools.file_processing import decode_text_bytes
    version = ((result.student or {}).get("recognition") or {}).get("native_source_mapping_version")
    if (not result.student or version == NATIVE_SOURCE_MAPPING_VERSION
            or not may_contain_source(result.filename, problems)
            or result.stable_error_code == "provider_submit_uncertain"):
        return result
    # Earlier checkpoints may contain a model excerpt or an outdated entry match. The original file
    # is owner-scoped, size- and hash-verified; never repair it from teacher code.
    def original_bytes():
        stored = get_file(file_id=result.stored_file_id, owner_id=owner_id)
        source = source_outcome_repository.get_source(result.source_id, owner_id=owner_id)
        if (stored is None or source.stored_file_id != stored.id or source.assignment_id != task_id
                or stored.assignment_id != task_id or stored.sha256 != source.sha256
                or stored.availability_status != "available"
                or stored.kind not in {"submission_source", "submission_archive_member"}
                or stored.size_bytes > SUBMISSION_UPLOAD_MAX_BYTES):
            raise InvalidTransition("The original submission is unavailable.", code="submission_retry_source_unavailable")
        with get_storage().open(stored.storage_key) as stream:
            data = stream.read(stored.size_bytes + 1)
        if len(data) != stored.size_bytes or hashlib.sha256(data).hexdigest() != stored.sha256:
            raise InvalidTransition("The original submission changed.", code="submission_retry_source_unavailable")
        return data
    body = await run_in_threadpool(original_bytes)
    if result.filename.lower().endswith(".py"):
        from fastapi import HTTPException
        from backend.tools.file_processing import extract_text_from_upload
        try:
            text = await extract_text_from_upload(body, result.filename, purpose="submissions")
        except HTTPException as exc:
            code = exc.detail.get("code") if isinstance(exc.detail, dict) else None
            return replace(result, student=None, matched_answer_count=0, status="parse_failed",
                           stable_error_code=code or "source_decode_failed", failure_phase="source_read",
                           retryable=False)
    else:
        text = await decode_text_bytes(body)
    source = PreparedSubmissionSource(result.source_id, result.stored_file_id, result.filename, "text/plain", text)
    return await recover_native_submission_result(source, problems, result)


def _reusable_submission_results(*, owner_id, task_id, payload, questions, include_incomplete=False, page_runs=None, archive_members=None):
    """Load verified source results from an explicit failed-item retry lineage.

    Incomplete results are opt-in for per-question retry or manual recovery.
    Match the immutable original bytes, not a student name or model choice.
    A fresh upload has no retry_from and runs every source again.
    """
    origin = payload.get("retry_from")
    if not origin:
        return {}

    def previous_receipt(artifact):
        # Discard only unreadable evidence. A worker reclaim still uses the
        # strict reader before any new dispatch of that same child operation.
        try:
            return _load_submission_results(artifact)
        except (OSError, _InvalidSubmissionReceipt, ValueError, KeyError, TypeError):
            logger.warning("Unreadable submission receipt; artifact_id=%s", artifact.id)
            return []

    results = []
    artifacts = file_repository.list_files(owner_id=owner_id, assignment_id=task_id)
    visited = set()
    while origin:
        identity = (origin["operation_id"], int(origin["attempt"]))
        if identity in visited:
            raise ValidationError("Recognition retry cycle.", code="recognition_plan_changed")
        visited.add(identity)
        previous = workflow_repository.get_operation(identity[0], owner_id=owner_id)
        if (previous.assignment_id != task_id or previous.operation_type != "submission_recognition"
                or (previous.payload or {}).get("question_snapshot") != [[q.id, q.version] for q in questions]):
            raise ValidationError("Recognition inputs changed.", code="recognition_plan_changed")
        require_current_submission_pipeline(previous.payload)
        if payload.get("class_zip") and (previous.attempt != identity[1]
                or previous.payload.get("input_file_id") != payload["input_file_id"]
                or (previous.payload.get("class_zip") or {}).get("sha256") != payload["class_zip"]["sha256"]):
            raise ValidationError("Class upload changed.", code="recognition_plan_changed")
        artifact = _submission_result_artifact(owner_id=owner_id, task_id=task_id,
            job_id=previous.id, job_attempt=identity[1])
        previous_results = previous_receipt(artifact) if artifact is not None else []
        # A batch write can fail after each paid parse was durably saved.
        # Follow only the explicit retry lineage; unrelated runs must not be reused.
        sources = source_outcome_repository.list_sources(operation_id=previous.id,
            owner_id=owner_id, attempt=identity[1])
        source_files = {source.id: source.stored_file_id for source in sources}
        if payload.get("class_zip") and any(source_files.get(result.source_id) != result.stored_file_id
                                            for result in previous_results):
            from backend.db.class_zip_repository import unavailable
            raise unavailable()
        if archive_members is not None:
            for source in sources:
                archive_members.setdefault((source.order_index, source.original_name, source.sha256), source.stored_file_id)
        for unit_artifact in ([] if previous_results else reversed(artifacts)):
            if unit_artifact.kind != "submission_source_parse_v1":
                continue
            if not unit_artifact.original_name.startswith(f"{previous.id}-attempt-{identity[1]}-"):
                continue
            for result in previous_receipt(unit_artifact):
                if source_files.get(result.source_id) == result.stored_file_id:
                    previous_results.append(result)
        from backend.services.submission_incremental import invalidate_answer_units
        from backend.services.submission_source_state import load_source_states
        states = load_source_states(previous)
        if page_runs is not None:
            for source in sources:
                state = states.get(source.stored_file_id, {})
                if state.get("source_id") == source.id:
                    for operation_id in state.get("page_operation_ids", ()):
                        key = (source.original_name, source.sha256)
                        page_runs.setdefault((*key, source.stored_file_id) if payload.get("class_zip") else key, {}).setdefault(
                            (operation_id, source.stored_file_id), None)
        invalidations = {state["source_id"]: state.get("invalidated_question_ids", [])
                         for state in states.values()}
        results.extend(invalidate_answer_units(result, invalidations.get(result.source_id, []))
                       for result in previous_results)
        origin = (previous.payload or {}).get("retry_from")
    reusable = {}
    for result in results:
        if result.student is None:
            continue
        stored = file_repository.get_file(file_id=result.stored_file_id, owner_id=owner_id)
        if stored is not None and stored.assignment_id == task_id:
            key = (result.filename, stored.sha256)
            if payload.get("class_zip"):
                key = (*key, stored.id)
            if page_runs is not None:
                recognition = result.student.get("recognition") or {}
                for operation_id in recognition.get("operation_ids", ()):
                    page_runs.setdefault(key, {}).setdefault((operation_id, result.stored_file_id), None)
            newer = reusable.get(key)
            if newer is None:
                reusable[key] = result
                continue
            # Units may finish independently before the aggregate exists. Newest
            # evidence owns each question; older attempts only fill absent units.
            answers = {answer["q_id"]: answer for answer in result.student.get("stu_ans", [])}
            newer_answers = {answer["q_id"]: answer for answer in newer.student.get("stu_ans", [])}
            answers.update(newer_answers)
            # Review provenance belongs to the selected answer version, not the
            # first unit in the recovery scan or a union of superseded attempts.
            reviews = set((result.student.get("recognition") or {}).get("model_review_question_ids", [])) - set(newer_answers)
            reviews.update(set((newer.student.get("recognition") or {}).get("model_review_question_ids", [])) & set(newer_answers))
            student = {**newer.student, "stu_ans": [answers[q.q_id] for q in questions if q.q_id in answers],
                "recognition": {**(newer.student.get("recognition") or {}),
                    "model_review_question_ids": sorted(q.q_id for q in questions if q.q_id in reviews)}}
            reusable[key] = replace(newer, student=student, matched_answer_count=len(_matched_submission_questions(student)))
    normalized = {}
    for key, result in reusable.items():
        missing = {question.q_id for question in questions} - {
            answer.get("q_id") for answer in result.student.get("stu_ans", [])}
        if (result.student.get("recognition") or {}).get("missing_question_ids") is not None:
            result = replace(result, student={**result.student, "recognition": {
                **result.student["recognition"], "missing_question_ids": sorted(missing)}})
        if not missing:
            result = _restore_saved_submission_answers(result, {q.q_id for q in questions})
        incomplete = bool(missing or _submission_result_incomplete(result))
        if not include_incomplete and incomplete:
            continue
        if not incomplete and result.status in {"parse_failed", "no_matching_answer"}:
            matched = result.student.get("identity_status") == "matched"
            result = replace(result, status="parsed" if matched else "identity_conflict",
                stable_error_code=None if matched else "identity_needs_review",
                failure_phase=None if matched else "identity", retryable=False)
        normalized[key] = result
    return normalized


def _restore_saved_submission_answers(result, expected):
    """A failed page-final write can be superseded by the durable verified answers of that source."""
    student = result.student
    recognition = student.get("recognition") or {}
    error = recognition.get("error_code")
    if (error not in SUBMISSION_RESULT_SAVE_ERRORS or result.stable_error_code != error
            or result.status != "parse_failed" or not expected or recognition.get("repair_question_ids")
            or set(recognition.get("complete_question_ids") or ()) != expected):
        return result
    coverage = recognition.get("coverage") or {}
    pages = coverage.get("processed_pages") or []
    if (not pages or coverage.get("total_pages") != len(pages)
            or sorted(pages) != list(range(1, len(pages) + 1))
            or any(coverage.get(key) for key in ("failed_pages", "unprocessed_pages", "missing_targets"))
            or any(item.get("error_code") not in SUBMISSION_RESULT_SAVE_ERRORS
                   for item in (recognition.get("page_diagnostics") or {}).get("page_errors", ()))):
        return result
    answers = student.get("stu_ans", [])
    if (len(answers) != len(expected) or {a["q_id"] for a in answers} != expected
            or any("content" not in a or {BOUNDARY_REVIEW_FLAG, "recognition_incomplete"}.intersection(a.get("flag") or [])
                   or _submission_answer_retry_failures(a, recognition.get("model_review_question_ids")) for a in answers)):
        return result
    # The old page receipt and its error stay in the origin. These independent
    # structured answers already contain the accepted text, including formula edits.
    return replace(result, student={**student, "recognition": {**recognition, "status": "already_done",
        "error_code": None, "recovered_page_save_error": error}})


def _submission_answer_retry_failures(answer, review_ids):
    flags = answer.get("flag") or []
    failures = _answer_recognition_failures(flags)
    if (QUESTION_IDENTIFIER_CONFLICT_FLAGS.intersection(flags)
            and answer.get("q_id") in (review_ids or ())
            and _answer_matching_review_is_advisory(flags, answer.get("content"), answer_type=answer.get("type"))):
        failures.discard("recognition_manual_pending")
    return failures


def _matched_submission_questions(student):
    recognition = student.get("recognition") or {}
    reviews = recognition.get("model_review_question_ids")
    native = recognition.get("native_source_mapping_version")
    return {answer["q_id"] for answer in student.get("stu_ans", [])
            if native or not _submission_answer_retry_failures(answer, reviews)}


def _submission_result_incomplete(result):
    student = result.student or {}
    recognition = student.get("recognition") or {}
    coverage = recognition.get("coverage") or {}
    # Fully read native sources can still await the teacher's question association.
    native = recognition.get("native_source_mapping_version") in (1, 2, 4, 5, NATIVE_SOURCE_MAPPING_VERSION)
    ignored = {"recognition_manual_pending"} if native else set()
    review_ids = recognition.get("model_review_question_ids")
    return bool(any(coverage.get(key) for key in ("failed_pages", "unprocessed_pages", "missing_targets"))
                or recognition.get("error_code")
                or recognition.get("missing_question_ids")
                or any(_submission_answer_retry_failures(answer, review_ids) - ignored
                       for answer in student.get("stu_ans", [])))


def _merge_submission_retry_answers(result, saved, target_ids, questions, *, fresh_failed_retry=False):
    """Carry only verified answers from this explicit retry's immutable source."""
    if saved is None:
        return result
    previous = saved.student
    current = result.student or {}
    old_recognition = previous.get("recognition") or {}
    new_recognition = current.get("recognition") or {}
    old_answers = {answer["q_id"]: answer for answer in previous.get("stu_ans", [])}
    incoming = {answer["q_id"]: answer for answer in current.get("stu_ans", []) if answer["q_id"] in target_ids}
    answers = []
    for question in questions:
        q_id = question.q_id
        if q_id not in target_ids:
            answer = old_answers[q_id]
        elif q_id in incoming:
            answer = incoming[q_id]
            failures = _submission_answer_retry_failures(answer, new_recognition.get("model_review_question_ids"))
            if failures and not fresh_failed_retry:
                old_text = str(old_answers.get(q_id, {}).get("content") or "")
                new_text = str(answer.get("content") or "")
                # A retry that still cannot place unreadable fragments does not
                # establish the contents of a previously incomplete answer.
                if (failures == {"recognition_manual_pending"} and has_unreadable_marker(new_text)
                        and "recognition_incomplete" in old_answers.get(q_id, {}).get("flag", [])):
                    answer = {**answer, "flag": list(dict.fromkeys([*answer["flag"], "unclear_text",
                        "recognition_incomplete", "recognition_invalid_fields:content"]))}
                # Failed attempts are evidence for manual review, not replacements.
                # Keep distinct fragments in attempt order without inferring gaps;
                # merging the same checkpoint again must not duplicate its text.
                if old_text.strip():
                    if not new_text.strip() or new_text in old_text:
                        new_text = old_text
                    elif old_text not in new_text:
                        new_text = old_text + "\n\n" + new_text
                    answer = {**answer, "content": new_text}
        elif fresh_failed_retry:
            answer = {"q_id": q_id, "content": "", "flag": ["recognition_manual_pending"]}
        else:
            # Automatic recovery can preserve its interrupted attempt's fragments.
            answer = dict(old_answers.get(q_id) or {"q_id": q_id, "content": ""})
            answer["flag"] = list(dict.fromkeys([*answer.get("flag", []), "recognition_manual_pending"]))
        answers.append(answer)
    # Only the answer version retained here supplies its model review marker.
    # A missing result gets a server-created pending flag without that provenance.
    reviews = (set(old_recognition.get("model_review_question_ids") or ()) - set(target_ids)
               | (set(new_recognition.get("model_review_question_ids") or ()) & set(incoming)))
    matched_count = sum(not _submission_answer_retry_failures(answer, reviews) for answer in answers)
    student = {**previous, **current, "source_id": result.source_id, "stored_file_id": result.stored_file_id,
               "source_filename": result.filename, "stu_ans": answers}
    # A successful retry supersedes old document errors; individual saved
    # answers and confirmed source identity are not regenerated by that retry.
    if result.student is not None or fresh_failed_retry:
        student.pop("recognition", None)
        if current.get("recognition") is not None:
            student["recognition"] = current["recognition"]
    if current and result.stable_error_code != "duplicate_student_identity":
        from backend.services.submission_incremental import repair_submission_identity
        identity, remaining = repair_submission_identity(previous, current)
        student.update(identity)
        if "recognition" in student or remaining:
            student["recognition"] = {**student.get("recognition", {}), "identity_invalid_fields": remaining}
    changes = dict(student=student, student_candidate=student["stu_id"],
                   matched_answer_count=matched_count)
    if result.status in {"parsed", "identity_conflict"} and matched_count < len(answers):
        changes.update(status="parse_failed", stable_error_code="submission_parse_failed", failure_phase="recognition", retryable=True)
    elif result.status in {"parsed", "identity_conflict"}:
        matched = student.get("identity_status") == "matched"
        changes.update(status="parsed" if matched else "identity_conflict",
                       stable_error_code=None if matched else (result.stable_error_code if result.failure_phase == "identity"
                           else saved.stable_error_code if not fresh_failed_retry and saved.failure_phase == "identity"
                           else "identity_needs_review"),
                       failure_phase=None if matched else "identity")
    recognition = student.get("recognition") or {}
    if reviews or "model_review_question_ids" in recognition:
        student["recognition"] = {**recognition, "model_review_question_ids": sorted(reviews)}
    return replace(result, **changes)


def _submission_ocr_artifact_name(
    job_id: str,
    job_attempt: int,
    source_id: str,
) -> str:
    return f"{job_id}-attempt-{job_attempt}-ocr-{source_id}.md"


def _load_submission_ocr_artifacts(
    *, owner_id: str, task_id: str, job_id: str, job_attempt: int,
) -> tuple[dict[str, str], list[str]]:
    prefix = f"{job_id}-attempt-{job_attempt}-ocr-"
    recovered: dict[str, str] = {}
    artifact_ids: list[str] = []
    for artifact in file_repository.list_files(
        owner_id=owner_id,
        assignment_id=task_id,
    ):
        if (
            artifact.kind != "submission_ocr_text"
            or not artifact.original_name.startswith(prefix)
            or not artifact.original_name.endswith(".md")
        ):
            continue
        source_id = artifact.original_name[len(prefix):-3]
        if not source_id:
            continue
        with get_storage().open(artifact.storage_key) as stream:
            body = stream.read(10 * 1024 * 1024 + 1)
        if not body or len(body) > 10 * 1024 * 1024:
            continue
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if text.strip():
            recovered[source_id] = text
            artifact_ids.append(artifact.id)
    return recovered, artifact_ids


@submission_work_budget
async def run_task_submission_parsing(
    *, task_id: str, owner_id: str, job_id: str, filename: str,
    content: bytes | None, content_type: str | None, registry, job_attempt: int,
    identity_mode: str,
    roster_entries: list[dict[str, str]] | None, recognition_provider_id: str,
    replace_confirmed: bool, claimed_workflow_revision: int,
    leased_operation=None,
) -> None:
    reporter = get_or_create_reporter(job_id)
    current_failure_phase = "source_persistence"
    parsed_artifact = None
    paused_total = None
    document_ocr_skill = None
    try:
        await reporter.set_phase("parsing")
        await reporter.set_current_step("preparing_submission_files", message="Preparing submission files.")
        frozen_input = (leased_operation.payload or {}) if leased_operation else workflow_repository.get_operation(job_id, owner_id=owner_id).payload or {}
        require_current_submission_pipeline(frozen_input)
        if leased_operation is None:
            current_operation = workflow_repository.get_operation(
                job_id, owner_id=owner_id
            )
            if current_operation.status == "pending":
                workflow_repository.update_operation(
                    job_id,
                    owner_id=owner_id,
                    expected_attempt=job_attempt,
                    status="running",
                    started_at=time.time(),
                )
        assignment = assignment_repository.get_assignment(task_id, actor_id=owner_id)
        questions = assignment_repository.list_questions(task_id, teacher_id=owner_id)
        await reporter.set_totals(students=0, questions=len(questions))
        problem_data = {q.q_id: _serialize_problem(q) for q in questions}
        programming = any(is_programming_question_type(q.type) for q in questions)

        question_sources = {}
        def finalize_identities(values, *, restored=False):
            if filename.lower().endswith(ARCHIVE_EXTENSIONS) and (programming or any(is_source_file(r.filename) for r in values)):
                values, bindings = reconcile_archive_results(values, identity_mode, roster_entries if identity_mode == "roster" else [],
                                                              programming=programming, problems=problem_data)
                question_sources.update(bindings)
            elif restored:
                return values
            return normalize_submission_source_identities(values)

        results = None
        if leased_operation is not None:
            parsed_artifact = _submission_result_artifact(
                owner_id=owner_id,
                task_id=task_id,
                job_id=job_id,
                job_attempt=job_attempt,
            )
            if parsed_artifact is not None:
                results = _load_submission_results(parsed_artifact)
                if frozen_input.get("class_zip"):
                    from backend.db.class_zip_repository import unavailable
                    linked = {s.id: s.stored_file_id for s in source_outcome_repository.list_sources(
                        operation_id=job_id, owner_id=owner_id, attempt=job_attempt)}
                    if any(linked.get(result.source_id) != result.stored_file_id for result in results):
                        raise unavailable()
                else:
                    results = [await _restore_legacy_native_result(r, problem_data, task_id, owner_id)
                               for r in results]
                # Recovery must not publish an old partial parse or dispatch
                # another paid read. Leave it failed for the explicit retry.
                restored = []
                for result in results:
                    if result.status in {"parsed", "identity_conflict"} and _submission_result_incomplete(result):
                        result = replace(result, status="parse_failed", retryable=False,
                            stable_error_code=(result.student.get("recognition") or {}).get("error_code")
                                              or "submission_parse_failed",
                            failure_phase="recognition")
                    # Older artifacts can pair a unit-level no-match reason
                    # with a file-level parse failure. Validate each diagnostic
                    # without rewriting the original evidence.
                    reason, phase = safe_source_diagnostic(result.status, result.stable_error_code, result.failure_phase)
                    restored.append(replace(result, stable_error_code=reason, failure_phase=phase))
                results = finalize_identities(restored, restored=True)
        if results is None:
            route = resolve_stage_provider_route(
                owner_id=owner_id,
                registry=registry,
                requested_route_id=recognition_provider_id,
            )
            provider = route.provider
            route_fingerprint = stage_provider_configuration_fingerprint(owner_id=owner_id, route=route, registry=registry)
            frozen = workflow_repository.get_operation(job_id, owner_id=owner_id).payload or {}
            fresh_failed_retry = bool(frozen.get("retry_from") and not frozen.get("automatic_recovery_attempt"))
            if (frozen.get("provider_configuration_fingerprint") not in {None, route_fingerprint}
                    or (frozen.get("question_snapshot") is not None and
                        frozen["question_snapshot"] != [[q.id, q.version] for q in questions])):
                raise ValidationError("Recognition inputs changed.", code="recognition_plan_changed")
            vision = provider if can_attempt_images(provider) else None
            source_states = {}
            from backend.services.question_matching import question_number_aliases
            aliases = question_number_aliases(problem_data)
            from backend.services.submission_output_spacing import output_spacing_questions, restore_output_lines
            output_targets = output_spacing_questions(questions, aliases)
            source_output_lines = {}
            source_crop_readings = {}
            from backend.services.submission_program_literals import (
                program_page_evidence, python_answer_targets, restore_program_literals,
            )
            literal_targets = python_answer_targets(questions, aliases)
            verified_program_pages = {}
            programming_questions = {
                aliases[q.q_id][0]: (
                    "python" if re.search(r"^\s*```(?:python|py)[ \t]*$|\b(?:write|implement|code)\b[^.\n]{0,60}\bin Python\b",
                                          q.stem, re.I | re.M)
                    else "code"
                )
                for q in questions if is_programming_question_type(q.type) and aliases[q.q_id]
            }

            async def save_source_state(source_id, stored_file_id, **changes):
                if leased_operation is None:
                    return
                from backend.services.submission_source_state import save_source_state as save
                state = {**source_states.get(stored_file_id, {}), "source_id": source_id,
                         "stored_file_id": stored_file_id, **changes}
                state_id = await run_in_threadpool(save, owner_id=owner_id, task_id=task_id,
                    operation_id=job_id, attempt=job_attempt, lease_token=leased_operation.lease_token, state=state)
                source_states[stored_file_id] = state
                checkpoint = dict(leased_operation.checkpoint_data)
                checkpoint["source_state_refs"] = {
                    **checkpoint.get("source_state_refs", {}), stored_file_id: state_id}
                await leased_operation.checkpoint(stage="reading_sources", checkpoint=checkpoint,
                    artifact_refs=leased_operation.artifact_refs)

            recovered_ocr_text: dict[str, str] = {}
            ocr_artifact_ids: list[str] = []
            blocked_source_ids: set[str] = set()
            if leased_operation is not None and route.is_baidu_ocr:
                recovered_ocr_text, ocr_artifact_ids = _load_submission_ocr_artifacts(
                    owner_id=owner_id,
                    task_id=task_id,
                    job_id=job_id,
                    job_attempt=job_attempt,
                )
                inflight = str(
                    leased_operation.checkpoint_data.get("ocr_inflight_source_id")
                    or ""
                )
                if inflight and inflight not in recovered_ocr_text:
                    blocked_source_ids.add(inflight)

            async def read_submission_source(raw, stored_file_id):
                async def save_pages(diagnostics, operation_ids=()):
                    if diagnostics is not None:
                        await save_source_state(source_contexts[(stored_file_id, raw.filename)], stored_file_id,
                            page_diagnostics=diagnostics, **({"page_operation_ids": operation_ids} if operation_ids else {}))

                prior = None
                if prior_page_runs:
                    key = (raw.filename, hashlib.sha256(raw.content).hexdigest())
                    prior = prior_page_runs.get((*key, stored_file_id) if zip_manifest else key)
                try:
                    read = await read_question_source(
                        owner_id=owner_id, task_id=task_id, content=raw.content, filename=raw.filename,
                        content_type=raw.content_type, stored_file_id=stored_file_id,
                        route=route, registry=registry, purpose="submissions", reporter=reporter,
                        retry_key=(f"{job_id}:{job_attempt}" if
                                   frozen.get("retry_from") or frozen.get("acknowledged_restart_from") else None),
                        acknowledge_pending_retry=bool(frozen.get("acknowledged_restart_from")),
                        timeout_profile=frozen.get("recognition_timeout_profile"),
                        execution_scope=frozen.get("recognition_execution_scope"),
                        allow_partial=True,
                        media_slot_timeout_seconds=None,
                        programming_questions=programming_questions,
                        **({"include_program_native": True} if literal_targets else {}),
                        **({"output_targets": output_targets} if output_targets else {}),
                        **({"prior_page_runs": tuple(prior)} if prior else {}),
                        **({"fresh_failed_retry": True} if fresh_failed_retry else {}),
                        on_pages=lambda pages: on_saved_pages(raw, stored_file_id, pages),
                    )
                except DomainError as exc:
                    await save_pages((exc.details or {}).get("page_diagnostics"))
                    raise
                summary = read.recognition or {}
                await save_pages(summary.get("page_diagnostics"), summary.get("operation_ids"))
                return read

            prior_page_runs, prior_archive_members = {}, {}
            zip_manifest = frozen.get("class_zip") if leased_operation is not None else None
            # A lease can expire after one or more unit receipts and before
            # aggregation. Reuse this attempt first, then its explicit lineage.
            recovery = frozen
            if zip_manifest and zip_manifest["members"]:
                recovery = {**frozen, "retry_from": {"operation_id": job_id, "attempt": job_attempt}}
            retry_results = _reusable_submission_results(
                owner_id=owner_id, task_id=task_id, payload=recovery, questions=questions, include_incomplete=True,
                page_runs=prior_page_runs, archive_members=prior_archive_members)
            if not zip_manifest:
                retry_results = {key: await _restore_legacy_native_result(result, problem_data, task_id, owner_id)
                                 for key, result in retry_results.items()}
            document_scopes = {name: set(ids) for name, ids in (zip_manifest or {}).get("scopes", {}).items()}
            async def plan_archive_questions(members):
                if programming and "scopes" not in (zip_manifest or {}):
                    document_scopes.update(await document_question_scopes(
                        members, problem_data, roster_entries if identity_mode == "roster" else []))
                    if zip_manifest:
                        from backend.db.class_zip_repository import save_scopes
                        await run_in_threadpool(save_scopes, {k: sorted(v) for k, v in document_scopes.items()},
                            owner_id=owner_id, assignment_id=task_id, operation_id=job_id, expected_attempt=job_attempt,
                            expected_lease_token=leased_operation.lease_token)
            reused, partials, source_question_ids, source_contexts = {}, {}, {}, {}

            def reuse_source(raw, source_id, stored_file_id):
                source_contexts[(stored_file_id, raw.filename)] = source_id
                expected = document_scopes.get(raw.filename, problem_data.keys())
                if raw.filename in document_scopes:
                    source_question_ids[source_id] = expected
                key = (raw.filename, raw.saved_sha256 or hashlib.sha256(raw.content).hexdigest())
                saved = retry_results.get((*key, stored_file_id) if zip_manifest else key)
                # A retry can change which IDs collide. Reconcile the original
                # candidate again, never an earlier display suffix or hash.
                if (saved and saved.student and saved.student_candidate
                        and saved.student_candidate != saved.student["stu_id"]
                        and saved.student.get("identity_status") == "needs_review"):
                    saved = replace(saved, student={**saved.student, "stu_id": saved.student_candidate})
                if not (saved and saved.student and saved.status in {"parsed", "identity_conflict"}
                        and expected <= {a["q_id"] for a in saved.student["stu_ans"]}
                        and not _submission_result_incomplete(saved)):
                    if saved is not None and saved.student is not None:
                        good_ids = {answer["q_id"] for answer in saved.student.get("stu_ans", [])
                                    if "content" in answer and not _submission_answer_retry_failures(
                                        answer, (saved.student.get("recognition") or {}).get("model_review_question_ids"))
                                    and BOUNDARY_REVIEW_FLAG not in (answer.get("flag") or [])}
                        targets = [q.q_id for q in questions if q.q_id in expected and q.q_id not in good_ids]
                        # Global missing-page evidence cannot prove which answer
                        # is complete when there are no per-question boundaries.
                        if targets:
                            partials[source_id] = saved
                            source_question_ids[source_id] = targets
                    return False
                reused[source_id] = replace(saved, source_id=source_id, stored_file_id=stored_file_id,
                    student={**saved.student, "source_id": source_id, "stored_file_id": stored_file_id})
                return True

            from backend.services.submission_incremental import (
                answer_boundaries_on_read_pages,
                invalidate_answer_units, merge_parse_repair, merge_source_answer_units, split_submission_question_units,
                successful_submission_pages,
            )
            from backend.agents.question_preparation_agent import _major_question_generation_concurrency
            parse_capacity = asyncio.Semaphore(_major_question_generation_concurrency(provider) if provider else 4)
            boundary_invalidations = {}
            progress_answers, progress_students = {}, {}
            completed_sources = set()

            async def report_saved_answers(result, *, source_complete=False):
                student = result.student
                if student is not None:
                    progress_students[result.source_id] = student.get("identity_status")
                    matched = _matched_submission_questions(student)
                    if source_complete:
                        progress_answers[result.source_id] = matched
                    else:
                        progress_answers.setdefault(result.source_id, set()).update(matched)
                if source_complete:
                    completed_sources.add(result.source_id)
                    if student is not None:
                        file_question = filename_question_id(result.filename, problem_data)
                        diagnostics = public_answer_diagnostics([
                            {**answer, "flag": _public_answer_flags(answer.get("flag"), content=answer.get("content"),
                                answer_type=answer.get("type"), q_id=answer["q_id"],
                                number=answer.get("number"), match_problems=problem_data)}
                            if _answer_matching_review_is_advisory(answer.get("flag"), answer.get("content"),
                                                                   answer_type=answer.get("type")) else answer
                            for answer in student.get("stu_ans", [])
                            if not file_question or answer["q_id"] == file_question
                        ], limit=None)
                        await save_source_state(result.source_id, result.stored_file_id,
                            answer_diagnostics=diagnostics[:20], answer_diagnostic_count=len(diagnostics),
                            answer_required_diagnostic_count=len(public_answer_diagnostics(diagnostics, limit=None, required_only=True)))
                    await reporter.set_completed_units(len(completed_sources))
                await reporter.update_stage_metrics(
                    submissions_recognized=len(progress_students),
                    identities_matched=sum(value == "matched" for value in progress_students.values()),
                    identities_needing_review=sum(value != "matched" for value in progress_students.values()),
                    answers_split=sum(len(value) for value in progress_answers.values()))
                await reporter.set_current_step("recognizing_submissions", message="Recognized submission answers saved.")

            async def durable_source_parse(source, invoke, target_ids, *, repair_index=0):
                if leased_operation is None:
                    return attach_submission_recognition([await invoke()], [source])[0]
                async with local_slot(parse_capacity):
                    # Local failures have no paid dispatch to recover.
                    if source.pre_error_code or not source.text:
                        return await invoke()
                    await run_in_threadpool(source_outcome_repository.assert_source_write_fence,
                        owner_id=owner_id, assignment_id=task_id, operation_id=job_id,
                        expected_attempt=job_attempt, expected_lease_token=leased_operation.lease_token)
                    native = await native_submission_result(source, problem_data, set(target_ids), identity_mode, roster_entries or [])
                    parser_version = f"native-{NATIVE_SOURCE_MAPPING_VERSION}" if native else 3
                    key = _hash_json(dict(version=parser_version, operation_id=job_id, attempt=job_attempt,
                        file_id=source.stored_file_id, filename=source.filename,
                        text_sha256=hashlib.sha256(source.text.encode()).hexdigest(), questions=problem_data,
                        route=route_fingerprint, identity_mode=identity_mode, roster=roster_entries or [],
                        target_question_ids=sorted(target_ids), repair_index=repair_index))
                    child, _ = await run_in_threadpool(workflow_repository.create_operation,
                        assignment_id=task_id, owner_id=owner_id, operation_type="submission_structure_v1",
                        input_hash=key, retry_existing=False)
                    name = f"{job_id}-attempt-{job_attempt}-{child.id}-result.json"
                    saved = await run_in_threadpool(file_repository.find_latest_assignment_file,
                        owner_id=owner_id, assignment_id=task_id,
                        kind="submission_source_parse_v1", original_name_prefix=name)
                    if saved is not None:
                        restored = await run_in_threadpool(_load_submission_results, saved)
                        if len(restored) != 1 or restored[0].stored_file_id != source.stored_file_id:
                            raise RuntimeError("recognition_artifact_invalid")
                        student = None if restored[0].student is None else {
                            **restored[0].student, "source_id": source.source_id, "stored_file_id": source.stored_file_id}
                        result = replace(restored[0], source_id=source.source_id, student=student)
                        await report_saved_answers(result)
                        return result
                    worker = "submission-parser-" + uuid.uuid4().hex
                    from backend.services import recognition_runs
                    child = await run_in_threadpool(workflow_repository.claim_operation, child.id,
                        owner_id=owner_id, worker_id=worker, lease_seconds=recognition_runs._RENEWABLE_LEASE_SECONDS)
                    # A legal queue wait plus response can exceed a fixed lease.
                    # Reuse recognition's bounded renewal and terminal-write fence.
                    lease_context = SimpleNamespace(row=child, repository=workflow_repository, terminal_write=None)
                    heartbeat = recognition_runs._RecognitionLeaseHeartbeat(lease_context, worker=worker)
                    heartbeat.start()
                    try:
                        if child.checkpoint and native is None:
                            return SubmissionSourceParseResult(
                                source.source_id, source.stored_file_id, source.filename,
                                "parse_failed", None, None, 0, (), "provider_submit_uncertain",
                                "recognition", False,
                            )
                        child = await run_in_threadpool(workflow_repository.save_operation_checkpoint, child.id,
                            owner_id=owner_id, expected_attempt=child.attempt,
                            expected_checkpoint_revision=child.checkpoint_revision,
                            expected_lease_token=child.lease_token, stage="parser_pending", checkpoint={"pending": True})
                        if not route.is_baidu_ocr and native is None:
                            checkpoint = dict(leased_operation.checkpoint_data)
                            checkpoint["structure_inflight"] = {**checkpoint.get("structure_inflight", {}),
                                child.id: {"file_id": source.stored_file_id, "question_ids": sorted(target_ids)}}
                            await leased_operation.checkpoint(stage="recognizing_submissions", checkpoint=checkpoint,
                                artifact_refs=leased_operation.artifact_refs)
                        try:
                            from backend.llm.request_timeouts import response_timeout_scope
                            with response_timeout_scope(settings.llm_timeout, response_only=True) as response_scope:
                                result = attach_submission_recognition([native or await invoke()], [source])[0]
                                if response_scope.submission_may_exist:
                                    result = replace(result, status="parse_failed",
                                        stable_error_code="provider_submit_uncertain", failure_phase="recognition", retryable=False)
                        except TimeoutError:
                            # This unit may have reached its provider. Retain the
                            # explicit retry guard while independent units finish.
                            result = SubmissionSourceParseResult(source.source_id, source.stored_file_id,
                                source.filename, "parse_failed", None, None, 0, (),
                                "provider_submit_uncertain", "recognition", False)
                        result = invalidate_answer_units(result, boundary_invalidations.get(source.source_id, ()))
                        await run_in_threadpool(source_outcome_repository.assert_source_write_fence,
                            owner_id=owner_id, assignment_id=task_id, operation_id=job_id,
                            expected_attempt=job_attempt, expected_lease_token=leased_operation.lease_token)
                        try:
                            saved = await run_in_threadpool(file_repository.save_file, storage=get_storage(),
                                owner_id=owner_id, assignment_id=task_id, kind="submission_source_parse_v1",
                                original_name=name, content=_serialize_submission_results([result]),
                                content_type="application/json", fence_operation_id=job_id,
                                fence_operation_attempt=job_attempt, fence_lease_token=leased_operation.lease_token)
                        except (SourceStorageWriteFailed, SourceStorageIntegrityFailed, OSError):
                            # Keep the paid response for the aggregate. Without
                            # a receipt, leave the child fenced and skip repair.
                            if result.status in {"parse_failed", "no_matching_answer"}:
                                return replace(result, retryable=False)
                            return replace(result, status="parse_failed", stable_error_code="submission_persistence_failed",
                                           failure_phase="result_persistence", retryable=True)
                        terminal = asyncio.get_running_loop().create_future()
                        lease_context.terminal_write = terminal
                        try:
                            lease_context.row = await run_in_threadpool(workflow_repository.save_operation_checkpoint, child.id,
                                owner_id=owner_id, expected_attempt=child.attempt,
                                expected_checkpoint_revision=child.checkpoint_revision,
                                expected_lease_token=child.lease_token, stage="parser_saved", checkpoint={"artifact_id": saved.id},
                                artifact_refs=[saved.id], terminal_status="completed", terminal_summary={"artifact_id": saved.id})
                            terminal.set_result(True)
                        finally:
                            if not terminal.done():
                                terminal.set_result(False)
                            lease_context.terminal_write = None
                        checkpoint = dict(leased_operation.checkpoint_data)
                        pending = dict(checkpoint.get("structure_inflight", {}))
                        pending.pop(child.id, None)
                        checkpoint["structure_inflight"] = pending
                        await leased_operation.checkpoint(stage="recognizing_submissions", checkpoint=checkpoint,
                            # The unit's child operation owns its artifact. A
                            # parent with 500 students must not collect one ref
                            # per question and exceed the 2,048-ref limit.
                            artifact_refs=leased_operation.artifact_refs)
                        await report_saved_answers(result)
                        return result
                    finally:
                        await heartbeat.stop()
                        try:
                            await asyncio.shield(run_in_threadpool(workflow_repository.release_operation, child.id,
                                owner_id=owner_id, worker_id=worker, lease_token=child.lease_token))
                        except DomainError:
                            pass


            async def parse_unit(unit, target_ids):
                from backend.tools.structured_llm import llm_attempt_budget
                pending, retained = set(target_ids), None
                previous = partials.get(unit.source_id)
                if previous is not None:
                    recognition = previous.student.get("recognition") or {}
                    coverage = recognition.get("coverage") or {}
                    # A valid JSON field does not prove a failed source page
                    # complete. Keep that case on the existing fragment path.
                    reusable_fields = [answer for answer in previous.student.get("stu_ans", [])
                        if answer["q_id"] in target_ids and any(flag.startswith("recognition_invalid_fields:")
                            for flag in answer.get("flag", []))]
                    if fresh_failed_retry:
                        # A malformed type/number can leave independently valid
                        # transcription. Content or matching failures need a
                        # clean parse and must not seed this attempt's result.
                        accepted = []
                        for answer in reusable_fields:
                            if answer["q_id"] in (recognition.get("model_review_question_ids") or ()):
                                continue
                            flags = answer.get("flag") or []
                            fields = {name for flag in flags if flag.startswith("recognition_invalid_fields:")
                                      for name in flag.split(":", 1)[1].split(",")}
                            other_failures = _answer_recognition_failures(flags) - {"recognition_manual_pending"}
                            if "content" in fields or any(
                                    not flag.startswith("recognition_invalid_fields:") for flag in other_failures):
                                continue
                            accepted.append({**answer, "flag": [flag for flag in flags
                                if flag.startswith(("recognition_invalid_fields:", "answer_recognition_confidence:"))]})
                        reusable_fields = accepted
                    if reusable_fields and not recognition.get("error_code") and not any(
                            coverage.get(key) for key in ("failed_pages", "unprocessed_pages", "missing_targets")):
                        preserved_metadata = ({
                            "identity_invalid_fields": recognition.get("identity_invalid_fields", []),
                            "repair_question_ids": [answer["q_id"] for answer in reusable_fields],
                        } if fresh_failed_retry else recognition)
                        retained = replace(previous, student={**previous.student, "stu_ans": reusable_fields,
                                                              "recognition": preserved_metadata})
                # Each response is saved before a repair is dispatched. Repairs
                # see only unfinished questions and cannot overwrite valid fields.
                with llm_attempt_budget():
                    attempts = range(3)
                    for repair_index in attempts:
                        async def invoke():
                            parser_kwargs = dict(identity_mode=identity_mode, roster_entries=roster_entries,
                                source_question_ids={unit.source_id: list(pending)})
                            if route.is_baidu_ocr:
                                parsed = await parse_student_answer_sources_from_ocr_markdown(
                                    [unit], problem_data, **parser_kwargs)
                            else:
                                review_blank_ids = frozenset()
                                if repair_index == attempts[-1] and retained and retained.student:
                                    review_blank_ids = frozenset(a["q_id"] for a in retained.student["stu_ans"]
                                        if not (a.get("content") or "").strip() and "recognition_incomplete" in (a.get("flag") or []))
                                parsed = await parse_student_answer_sources([unit], problem_data, provider,
                                    single_attempt=True, independent_answers=True,
                                    review_blank_ids=review_blank_ids, **parser_kwargs)
                            return merge_parse_repair(retained, parsed[0], target_ids, problems=problem_data)
                        retained = await durable_source_parse(unit, invoke, pending, repair_index=repair_index)
                        if route.is_baidu_ocr or retained.stable_error_code == "provider_submit_uncertain":
                            break
                        pending = set(((retained.student or {}).get("recognition") or {}).get("repair_question_ids", []))
                        if not pending or not retained.retryable:
                            break
                return retained

            from backend.services.submission_incremental import programming_heading_numbers
            programming_numbers = programming_heading_numbers(problem_data)
            page_texts, incremental_tasks = {}, {}
            low_confidence_pages = {}
            async def schedule_pages(source_id, stored_file_id, source_filename, source_content_type,
                                     *, complete=False, end_page=None):
                from backend.services.source_question_units import question_headings, source_question_units, source_page_groups
                from backend.services.question_matching import question_number_aliases, resolve_question_match
                saved_pages = page_texts.get(source_id, {})
                number_ids = {alias: q_id for q_id, aliases in question_number_aliases(problem_data).items()
                              for alias in aliases}
                targets = set(source_question_ids.get(source_id, problem_data))
                dispatched = incremental_tasks.setdefault(source_id, {})
                prefix_parts, number = [], 1
                while number in saved_pages:
                    first_heading = next(iter(question_headings(saved_pages[number], programming_numbers=programming_numbers)), None)
                    if first_heading:
                        prefix_parts.append(saved_pages[number][:first_heading.start()])
                        break
                    prefix_parts.append(saved_pages[number])
                    number += 1
                else:
                    # Identity/header text may arrive later than an answer page.
                    if not complete:
                        return
                prefix = "\n\n".join(prefix_parts).strip()
                page_units = source_question_units(saved_pages, known_numbers=set(number_ids), number_key=number_ids.get,
                                                   programming_numbers=programming_numbers)
                invalid = {number_ids[unit.number] for unit in page_units if unit.closure == "repeated_heading"}
                if invalid - boundary_invalidations.get(source_id, set()):
                    boundary_invalidations.setdefault(source_id, set()).update(invalid)
                    # A later repeated heading can revoke an earlier closed
                    # unit even if that unit was already durably saved.
                    await save_source_state(source_id, stored_file_id,
                        invalidated_question_ids=sorted(boundary_invalidations[source_id]))
                for unit in source_page_groups(saved_pages, source_complete=complete,
                                               source_end_page=end_page, numbered=False, check_opening=True,
                                               programming_numbers=programming_numbers,
                                               number_key=number_ids.get):
                    headings = question_headings(unit.text, programming_numbers=programming_numbers)
                    if any(match.group("number") not in number_ids for match in headings):
                        # Ambiguous or unknown labels cannot prove an independent
                        # answer boundary. Retain the full source for matching.
                        continue
                    matched = [resolve_question_match(match.group("number"),
                        unit.text[match.start():headings[index + 1].start() if index + 1 < len(headings) else len(unit.text)],
                        problem_data) for index, match in enumerate(headings)]
                    if not matched or any(q_id is None for q_id in matched):
                        continue  # Keep all candidates for the existing semantic parse.
                    ids = set(matched) & targets
                    # A repeated identity across a gap is not a complete
                    # independent answer. Leave it for the existing partial-source
                    # parse so every available segment remains visible for review.
                    ids -= set(dispatched) | boundary_invalidations.get(source_id, set())
                    if not unit.complete or not ids:
                        continue
                    source = PreparedSubmissionSource(source_id, stored_file_id, source_filename, source_content_type,
                        "\n\n".join(part for part in (prefix, unit.text) if part),
                        recognition={"complete_question_ids": sorted(ids), "source_pages": list(unit.pages),
                                     "confidence_reasons": ["low_confidence_content"] if
                                     low_confidence_pages.get(source_id, set()).intersection(unit.pages) else []})
                    task = create_work_task(parse_unit(source, ids))
                    dispatched.update({q_id: task for q_id in ids})

            async def on_saved_pages(raw, stored_file_id, pages):
                source_id = source_contexts[(stored_file_id, raw.filename)]
                for page in pages:
                    source_crop_readings.setdefault(source_id, {})[page["page_number"]] = page.get("formula_crop_readings", {})
                if output_targets:
                    source_output_lines.setdefault(source_id, {}).update(
                        {p["page_number"]: p["output_lines"] for p in pages if p.get("output_lines")})
                if literal_targets:
                    proofs = await program_page_evidence(raw, pages, literal_targets, reporter)
                    verified_program_pages.setdefault(source_id, {}).update(proofs)
                confidence = low_confidence_pages.setdefault(source_id, set())
                for page in pages:
                    if page.get("low_confidence_content"):
                        confidence.add(page["page_number"])
                    else:
                        confidence.discard(page["page_number"])
                page_texts.setdefault(source_id, {}).update({page["page_number"]: page["text"] for page in pages})
                await schedule_pages(source_id, stored_file_id, raw.filename, raw.content_type)

            async def parse_ready_source(source):
                targets = set(source_question_ids.get(source.source_id, problem_data))
                coverage = (source.recognition or {}).get("coverage") or {}
                complete = not (source.pre_error_code or (source.recognition or {}).get("error_code") or
                                coverage.get("failed_pages") or coverage.get("unprocessed_pages"))
                requested = coverage.get("requested_pages") or []
                await schedule_pages(source.source_id, source.stored_file_id, source.filename, source.content_type,
                    complete=complete, end_page=max(requested) if requested else coverage.get("total_pages"))
                read_pages = successful_submission_pages(page_texts.get(source.source_id, {}), coverage)
                closed, openings, leading_headings = answer_boundaries_on_read_pages(read_pages, problem_data, coverage)
                invalid = boundary_invalidations.get(source.source_id, set())
                if read_pages:
                    source = replace(source, closed_question_ids=frozenset(closed - invalid),
                        opening_candidates={q_id: prefix for q_id, prefix in openings.items() if q_id not in invalid},
                        read_pages=read_pages, boundary_number_aliases=aliases,
                        leading_answer_headings={page: q_id for page, q_id in leading_headings.items()
                                                 if q_id not in invalid})
                dispatched = incremental_tasks.get(source.source_id, {})
                remaining = targets - set(dispatched)
                # PDFs use saved page groups. Other input formats retain their
                # existing conservative, explicitly labelled source handling.
                units = ([(source, remaining)] if source.source_id in page_texts else
                         split_submission_question_units(source, problem_data, remaining)) if remaining else []
                unit_tasks = [*dict.fromkeys(dispatched.values()), *[
                    create_work_task(parse_unit(unit, targets)) for unit, targets in units]]
                try:
                    values = await gather_work(*unit_tasks)
                finally:
                    for task in unit_tasks:
                        if not task.done():
                            task.cancel()
                    await gather_work(*unit_tasks, return_exceptions=True)
                result = merge_source_answer_units(values, source,
                    {q_id: problem_data[q_id] for q_id in problem_data if q_id in targets})
                if source_crop_readings.get(source.source_id):
                    from backend.services.submission_crop_review import apply_crop_readings
                    apply_crop_readings(result.student, source_crop_readings[source.source_id])
                if complete and source_output_lines.get(source.source_id):
                    restore_output_lines(result.student, source_output_lines[source.source_id], output_targets)
                if complete and verified_program_pages.get(source.source_id):
                    restore_program_literals(result.student, verified_program_pages[source.source_id], literal_targets)
                expected = document_scopes.get(source.filename, problem_data.keys())
                result = _merge_submission_retry_answers(result, partials.get(source.source_id), targets,
                    [q for q in questions if q.q_id in expected], fresh_failed_retry=fresh_failed_retry)
                invalid = boundary_invalidations.get(source.source_id, set())
                result = invalidate_answer_units(result, invalid)
                previous = partials.get(source.source_id)
                verified = (set(dispatched) | {answer["q_id"] for answer in
                    (previous.student.get("stu_ans", []) if previous else [])
                    if not _submission_answer_retry_failures(
                        answer, (previous.student.get("recognition") or {}).get("model_review_question_ids"))
                    and BOUNDARY_REVIEW_FLAG not in (answer.get("flag") or [])}) - invalid
                result = attach_submission_recognition([result], [source], verified_question_ids=verified)[0]
                if result.student is not None and result.status == "parse_failed":
                    # A server-created slot for a missing answer is not a match.
                    result = replace(result, matched_answer_count=len(_matched_submission_questions(result.student)))
                # Count a source once after all of its units and repairs finish,
                # including failed outcomes; a saved page alone is not a file.
                await report_saved_answers(result, source_complete=True)
                # All units for this source have joined, including repairs.
                # Keep the result and durable receipts, not the page working set.
                for scratch in (page_texts, incremental_tasks, source_crop_readings,
                                source_output_lines, verified_program_pages, low_confidence_pages,
                                boundary_invalidations, partials, source_question_ids):
                    scratch.pop(source.source_id, None)
                source_states.pop(source.stored_file_id, None)
                recovered_ocr_text.pop(source.source_id, None)
                return result

            source_tasks = {}
            async def on_source_ready(source):
                if source.pre_error_code:
                    reused.pop(source.source_id, None)
                if source.source_id not in reused:
                    # Start structure extraction now, while the next independent
                    # file is still being read. Each complete unit saves itself.
                    source_tasks[source.source_id] = create_work_task(parse_ready_source(source))
                else:
                    await report_saved_answers(reused[source.source_id], source_complete=True)
                await reporter.set_current_step("recognizing_submissions",
                    message="Saving answers as each submission becomes available.")

            try:
                preparation = prepare_submission_sources(
                    content=content, filename=filename, content_type=content_type,
                    owner_id=owner_id, task_id=task_id, job_id=job_id, job_attempt=job_attempt,
                    operation_lease_token=leased_operation.lease_token if leased_operation is not None else None,
                    ocr_skill=None, recognition_reader=read_submission_source, reuse_source=reuse_source,
                    on_archive_members=plan_archive_questions if programming and "scopes" not in (zip_manifest or {}) else None,
                    zip_manifest=zip_manifest, document_scopes=document_scopes,
                    prior_archive_members=prior_archive_members,
                    recovered_ocr_text_by_source=recovered_ocr_text, blocked_ocr_source_ids=blocked_source_ids,
                    vision_unavailable_code=None if route.is_baidu_ocr or vision is not None else "provider_vision_not_supported",
                    reporter=reporter, on_source_ready=on_source_ready, retain_payloads=False,
                    source_concurrency=_major_question_generation_concurrency(provider) if provider else 4,
                    large_zip_pdfs=bool(frozen.get("large_zip_pdfs")),
                )
                # Allow preparation to release the container as soon as its
                # members own their input, even while parsing is still busy.
                del content
                try:
                    all_sources = await preparation
                except ClassZipPaused as pause:
                    # Finish the work already dispatched. The remaining
                    # members have not been attempted and have no result.
                    all_sources, paused_total = pause.prepared, pause.total
                current_failure_phase = "recognition"
                values = await gather_work(*source_tasks.values())
            finally:
                pending_tasks = [*source_tasks.values(), *[
                    task for units in incremental_tasks.values() for task in units.values()]]
                for task in pending_tasks:
                    if not task.done():
                        task.cancel()
                await gather_work(*pending_tasks, return_exceptions=True)
            by_source = {**reused, **{result.source_id: result for result in values}}
            individual_results = [by_source[source.source_id] for source in all_sources]
            del all_sources, by_source, values, pending_tasks
            source_tasks.clear()
            retry_results.clear()
            reused.clear()
            results = finalize_identities(individual_results)
            await reporter.set_current_step("consolidating_submission_results", message="Saving submission results.")
            if leased_operation is not None and paused_total is None:
                current_failure_phase = "outcome_persistence"
                # A restart or failed-item retry needs the original contribution
                # of each member, before combining attachments into student rows.
                has_attachments = any(filename_question_id(r.filename, problem_data) for r in individual_results)
                aggregate = _serialize_submission_results(individual_results if has_attachments else results)
                # The aggregate is a read optimization; independently saved
                # units remain authoritative. Never create an aggregate that
                # the bounded recovery reader would subsequently reject.
                if len(aggregate) <= SUBMISSION_RESULT_ARTIFACT_MAX_BYTES:
                    parsed_artifact = file_repository.save_file(
                        storage=get_storage(), owner_id=owner_id, kind="submission_recognition_result",
                        original_name=f"{job_id}-attempt-{job_attempt}-parsed.json",
                        content=aggregate, content_type="application/json", assignment_id=task_id,
                        fence_operation_id=leased_operation.operation_id,
                        fence_operation_attempt=leased_operation.attempt,
                        fence_lease_token=leased_operation.lease_token)
                del aggregate
                await leased_operation.checkpoint(
                    stage="submissions_parsed",
                    checkpoint={**leased_operation.checkpoint_data,
                        "question_attachment_sources": question_sources,
                        "parsed_artifact_id": parsed_artifact.id if parsed_artifact else None},
                    artifact_refs=list(dict.fromkeys([
                        *leased_operation.artifact_refs,
                        *([parsed_artifact.id] if parsed_artifact else []),
                    ])),
                )

            del individual_results
        # Reconcile both a fresh run and an aggregate restored after a worker
        # restart. Use final normalized identities, not pre-merge candidates.
        recognized = [result for result in results if result.student is not None]
        total = paused_total if paused_total is not None else len(results)
        await reporter.set_totals(students=total, questions=len(questions))
        await reporter.set_completed_units(len(results))
        await reporter.update_stage_metrics(files_total=total, files_processed=len(results),
            submissions_recognized=len(recognized),
            identities_matched=sum(result.student.get("identity_status") == "matched" for result in recognized),
            identities_needing_review=sum(result.student.get("identity_status") != "matched" for result in recognized),
            answers_split=sum(result.matched_answer_count for result in results),
            parse_failures=sum(result.status in {"parse_failed", "no_matching_answer"} for result in results))

        current_failure_phase = "outcome_persistence"
        for result in results:
            source_outcome_repository.record_outcome(
                source_id=result.source_id,
                owner_id=owner_id,
                status=result.status,
                student_candidate=result.student_candidate,
                matched_answer_count=result.matched_answer_count,
                unknown_question_ids=list(result.unknown_question_ids),
                stable_error_code=result.stable_error_code,
                failure_phase=result.failure_phase,
                retryable=result.retryable,
                artifact_file_id=(
                    parsed_artifact.id if parsed_artifact is not None else None
                ),
                expected_attempt=job_attempt,
                expected_lease_token=(
                    leased_operation.lease_token
                    if leased_operation is not None
                    else None
                ),
            )

        current_failure_phase = "result_persistence"
        summary = source_outcome_repository.summarize_sources(
            operation_id=job_id,
            owner_id=owner_id,
            attempt=job_attempt,
        )
        students = [
            result.student
            for result in results
            if result.student is not None
            and result.status in {"parsed", "identity_conflict"}
        ]
        if paused_total is not None or not students or summary.failed_count or summary.pending_count:
            # A different file's earlier error must not hide an uncertain paid
            # request from the explicit-retry acknowledgement boundary.
            causes = {result.stable_error_code for result in results
                      if result.status in {"parse_failed", "no_matching_answer"}}
            code = submission_failure_code(causes)
            if code != "provider_submit_uncertain" and current_budget() is not None and current_budget().blocked:
                code = current_budget().code
            elif code != "provider_submit_uncertain" and paused_total is not None:
                code = "submission_memory_busy"
            safe_code = safe_background_error_code(code, "submission_parse_failed")
            await reporter.set_error(safe_code)
            snapshot = (await reporter.snapshot()).model_dump(mode="json")
            _fail_operation(
                task_id,
                owner_id,
                job_id,
                job_attempt,
                safe_code,
                has_save_failure=bool(causes & SUBMISSION_RESULT_SAVE_ERRORS),
                expected_lease_token=(
                    leased_operation.lease_token
                    if leased_operation is not None else None
                ),
                operation_progress=snapshot,
            )
            return

        await reporter.set_phase("done")
        snapshot = (await reporter.snapshot()).model_dump(mode="json")
        _commit_imported_submissions(
            task_id=task_id,
            owner_id=owner_id,
            course_id=assignment.course_id,
            students=students,
            replace_existing=replace_confirmed,
            expected_workflow_revision=claimed_workflow_revision,
            operation_id=job_id,
            expected_operation_attempt=job_attempt,
            expected_lease_token=(
                leased_operation.lease_token
                if leased_operation is not None else None
            ),
            operation_progress=snapshot,
            submission_file_name=filename,
            source_summary={
                "uploaded": summary.uploaded_count,
                "parsed": summary.success_count,
                "failed": summary.failed_count,
                "identity_needs_review": summary.conflict_count,
                "pending": summary.pending_count,
            },
        )
    except Exception as exc:
        if isinstance(exc, LeaseLost):
            raise
        persistence_code = {
            "source_persistence": "submission_source_persistence_failed",
            "outcome_persistence": "submission_outcome_persistence_failed",
            "result_persistence": "submission_persistence_failed",
        }.get(current_failure_phase)
        fallback_code = persistence_code or "submission_parse_failed"
        code = classify_background_error(
            exc,
            fallback_code,
            persistence_code=persistence_code,
        )
        logger.warning(
            "Background submission parsing failed; job_id=%s code=%s exception_type=%s",
            job_id,
            code,
            type(exc).__name__,
        )
        terminal_reason, terminal_phase = safe_source_diagnostic(
            "parse_failed",
            unresolved_source_code(code),
            current_failure_phase,
        )
        assert terminal_reason is not None and terminal_phase is not None
        try:
            source_outcome_repository.finalize_pending_sources_as_failed(
                owner_id=owner_id,
                assignment_id=task_id,
                operation_id=job_id,
                expected_attempt=job_attempt,
                expected_lease_token=leased_operation.lease_token if leased_operation is not None else None,
                reason_code=terminal_reason,
                failure_phase=terminal_phase,
                retryable=is_retryable_background_error(terminal_reason),
            )
        except Exception as cleanup_exc:
            logger.warning(
                "Pending submission source finalization failed; job_id=%s "
                "exception_type=%s",
                job_id,
                type(cleanup_exc).__name__,
            )
        await reporter.set_error(code)
        snapshot = (await reporter.snapshot()).model_dump(mode="json")
        _fail_operation(
            task_id,
            owner_id,
            job_id,
            job_attempt,
            code,
            expected_lease_token=(
                leased_operation.lease_token
                if leased_operation is not None else None
            ),
            operation_progress=snapshot,
        )
    finally:
        remove_reporter(job_id)
        if document_ocr_skill is not None:
            close = getattr(document_ocr_skill.client, "aclose", None)
            if close is not None:
                await close()


async def run_durable_submission_recognition(operation) -> None:
    """Recover one persisted submission archive and commit it under its lease."""
    from contextlib import AsyncExitStack
    from backend.services.class_zip_capacity import recognition_slot, read_stored_submission
    resources = AsyncExitStack()
    try:
        require_current_submission_pipeline(operation.payload)
        input_file_id = str(
            (operation.payload or {}).get("input_file_id") or ""
        )
        input_file = file_repository.get_file(
            file_id=input_file_id, owner_id=operation.owner_id
        )
        if input_file is None or input_file.assignment_id != operation.assignment_id:
            raise NotFound("stored_file")
        from backend.services.upload_contract import submission_upload_limit
        payload = operation.payload or {}
        maximum = submission_upload_limit(input_file.original_name, bool(payload.get("large_zip_pdfs")),
                                          SUBMISSION_UPLOAD_MAX_BYTES, owner_id=operation.owner_id)
        if payload.get("large_class_zip"):
            await resources.enter_async_context(recognition_slot(operation))
        if input_file.size_bytes > maximum:
            raise ValidationError("The saved upload exceeds the supported limit.", code="submission_source_too_large")
        # ZIP bytes live only inside the member preparation stage. Recovery
        # can satisfy the entire operation from its verified file receipts.
        content = None
        if payload.get("class_zip"):
            from backend.db.class_zip_repository import validate_container
            validate_container(input_file, payload["class_zip"], operation.owner_id, operation.assignment_id)
        else:
            content = read_stored_submission(get_storage(), input_file, maximum)
            if len(content) > maximum:
                raise ValidationError("The saved upload exceeds the supported limit.", code="submission_source_too_large")
            if len(content) != input_file.size_bytes or hashlib.sha256(content).hexdigest() != input_file.sha256:
                raise InvalidTransition("The saved upload changed.", code="submission_retry_source_unavailable")
        parsing = run_task_submission_parsing(
            task_id=operation.assignment_id,
            owner_id=operation.owner_id,
            job_id=operation.operation_id,
            filename=input_file.original_name,
            content=content,
            content_type=input_file.content_type,
            registry=_registry_for_owner(operation.owner_id),
            job_attempt=operation.attempt,
            identity_mode=str(
                (operation.payload or {}).get("identity_mode") or "filename"
            ),
            roster_entries=list(
                (operation.payload or {}).get("roster_entries") or []
            ),
            recognition_provider_id=(
                operation.payload or {}
            ).get("recognition_provider_id"),
            replace_confirmed=bool(
                (operation.payload or {}).get("replace_confirmed")
            ),
            claimed_workflow_revision=(
                int((operation.payload or {}).get("base_workflow_revision") or 0)
                + 1
            ),
            leased_operation=operation,
        )
        del content
        await parsing
    except Exception as exc:
        if isinstance(exc, LeaseLost):
            raise
        code = (
            _detail_error(exc, "submission_parse_failed")
            if isinstance(exc, DomainError)
            else "submission_parse_failed"
        )
        _fail_operation(
            operation.assignment_id, operation.owner_id, operation.operation_id,
            operation.attempt, code, expected_lease_token=operation.lease_token,
        )
    finally:
        await resources.aclose()


def apply_question_patches_atomic(
    *, task_id: str, owner_id: str, expected_workflow_revision: int,
    patches: list[dict[str, Any]], operation_id: str,
    expected_operation_attempt: int,
    expected_lease_token: str | None = None,
    required_operation_status: str, final_operation_status: str,
    operation_payload: dict[str, Any], operation_progress: dict | None = None,
    require_missing: bool = False,
) -> int:
    """Apply a generated/imported question batch and finish its job atomically.

    Every target and the workflow revision is validated before the first row is
    changed.  Any invalid target, stale revision, expired job, or database error
    rolls back the workflow claim, question changes, and operation transition.
    """
    validated_payload = workflow_repository._validate_json_object(
        operation_payload,
        field="payload",
        max_bytes=workflow_repository.MAX_OPERATION_PAYLOAD_BYTES,
    )
    validated_progress = (
        workflow_repository._validate_json_object(
            operation_progress,
            field="progress",
            max_bytes=workflow_repository.MAX_OPERATION_PROGRESS_BYTES,
        )
        if operation_progress is not None else None
    )
    now = time.time()
    allowed_fields = {
        "stem", "criterion", "max_score", "reference_answer", "test_cases"
    }
    allowed_presentation = {
        "review_status", "solution_code", "material_provenance", "recognition_confidence",
        "ai_completion_provenance", "preparation_issues", "rubric_draft", "rubric_generation_preferences",
        "max_score_source", "max_score_review_status",
    }
    with session_scope() as session:
        operation = _cas_operation_attempt_for_write(
            session, task_id=task_id, owner_id=owner_id,
            operation_id=operation_id,
            expected_operation_attempt=expected_operation_attempt,
            expected_statuses=(required_operation_status,),
            expected_lease_token=expected_lease_token,
        )
        if (
            expected_lease_token is None
            and operation.expires_at is not None
            and operation.expires_at <= now
        ):
            raise InvalidTransition("The workflow job expired.", code="stale_revision")

        from backend.services.linked_questions import lock_question_edit, sync_question_edits
        peers = lock_question_edit(session, task_id, owner_id)
        workflow = session.scalar(
            select(workflow_repository.AssignmentWorkflowRecord)
            .where(
                workflow_repository.AssignmentWorkflowRecord.assignment_id
                == task_id,
                workflow_repository.AssignmentWorkflowRecord.owner_id == owner_id,
            )
            .with_for_update()
        )
        if workflow is None:
            raise NotFound("workflow")
        if workflow.workflow_revision != expected_workflow_revision:
            _raise_stale_revision()
        assignment = workflow_repository._lock_live_assignment(
            session, assignment_id=task_id, owner_id=owner_id
        )
        if assignment.status not in education.EDITABLE_ASSIGNMENT_STATUSES:
            raise InvalidTransition("assignment_not_editable")

        questions = session.scalars(select(AssignmentQuestionRecord).where(
            assignment_repository.active_question_clause(),
            AssignmentQuestionRecord.assignment_id == task_id
        )).all()
        question_map = {question.q_id: question for question in questions}
        normalized: list[tuple[AssignmentQuestionRecord, dict, dict]] = []
        for patch in patches:
            q_id = str(patch.get("q_id") or "")
            question = question_map.get(q_id)
            if question is None:
                raise ValidationError(
                    "A generated target no longer matches a question.",
                    code="unknown_ai_completion_target" if require_missing else "stale_revision",
                )
            fields = dict(patch.get("fields") or {})
            presentation_updates = dict(patch.get("presentation") or {})
            if not set(fields).issubset(allowed_fields) or not set(
                presentation_updates
            ).issubset(allowed_presentation):
                raise ValidationError("Unsupported question patch.")
            if "test_cases" in fields:
                fields["test_cases"] = _validated_test_cases(
                    fields.get("stem", question.stem), question.type, fields["test_cases"]
                )
            if "max_score" in fields:
                max_score = float(fields["max_score"])
                if not math.isfinite(max_score) or not 0 < max_score <= 10_000:
                    raise ValidationError(
                        "Question maximum score must be between 0 and 10000.",
                        code="invalid_max_score",
                    )
                fields["max_score"] = max_score
            current_presentation = dict(
                (question.source or {}).get("presentation") or {}
            )
            if "stem" in fields:
                structure = build_major_question_structure(
                    {
                        "number": question.number,
                        "stem": fields["stem"],
                    },
                    major_order=question.order_index,
                    review_status="needs_review",
                )
            else:
                structure = MajorQuestionStructureV1.model_validate(
                    current_presentation.get("question_structure")
                    or build_major_question_structure(
                        {"number": question.number, "stem": question.stem},
                        major_order=question.order_index,
                        structure_source="legacy_single_question",
                        review_status="needs_review",
                    ).model_dump()
                )
            try:
                rubric_summary = validate_rubric_points(
                    str(fields.get("criterion", question.criterion) or ""),
                    fields.get("max_score", question.max_score),
                    structure, rubric_draft=presentation_updates.get("rubric_draft", current_presentation.get("rubric_draft")),
                )
            except QuestionRubricValidationError as exc:
                raise ValidationError(
                    "Explicit subpart rubric points must add up to the major-question maximum.",
                    code=exc.summary.issue_code or "rubric_subpart_points_mismatch",
                ) from exc
            presentation_updates["question_structure"] = structure.model_dump()
            presentation_updates["rubric_point_summary"] = rubric_summary.model_dump()
            if require_missing:
                for key in fields:
                    if getattr(question, key) not in (None, "", []):
                        raise InvalidTransition(
                            "A requested completion target is no longer missing.",
                            code="unknown_ai_completion_target",
                        )
                if (
                    "solution_code" in presentation_updates
                    and current_presentation.get("solution_code")
                ):
                    raise InvalidTransition(
                        "A requested completion target is no longer missing.",
                        code="unknown_ai_completion_target",
                    )
            normalized.append((question, fields, presentation_updates))

        workflow.workflow_revision += 1
        workflow.error_code = None
        workflow.updated_at = now
        if operation.operation_type in _AUXILIARY_QUESTION_OPERATION_TYPES:
            workflow.presentation_status = "problems_ready"
        if workflow.active_job_id == operation_id:
            workflow.active_job_id = None
            workflow.active_operation = None

        for question, fields, presentation_updates in normalized:
            source = dict(question.source or {})
            presentation = dict(source.get("presentation") or {})
            for key, value in presentation_updates.items():
                if key in {"material_provenance", "ai_completion_provenance"}:
                    merged = dict(presentation.get(key) or {})
                    merged.update(dict(value or {}))
                    presentation[key] = merged
                else:
                    presentation[key] = value
            # A successful completion/import repairs only the supplied target;
            # unrelated recognition failures remain evidence for teacher review.
            filled = {key for key, value in fields.items()
                      if value and (not isinstance(value, str) or value.strip())}
            retire_default_max_score_review(presentation)
            issues = _effective_question_issues(presentation, fields.get("type", question.type))
            for issue in issues:
                target = (issue.get("details") or {}).get("target") or {
                    "rubric": "criterion", "answer": "reference_answer", "stem": "stem",
                }.get(issue.get("field"))
                if issue.get("code") == "generation_failed" and target in filled:
                    issue.update(status="resolved", severity="warning")
                if issue.get("code") == "manual_completion_required":
                    remaining = [field for field in (issue.get("details") or {}).get("required_fields", [])
                                 if field not in filled]
                    issue["details"] = {**(issue.get("details") or {}), "required_fields": remaining}
                    if not remaining:
                        issue.update(status="resolved", severity="warning")
            presentation["preparation_issues"] = issues
            source["presentation"] = presentation
            for key, value in fields.items():
                setattr(question, key, value)
            question.source = source
            question.version += 1
            question.updated_at = now

        from backend.services.workflow_deadlines import CHECKPOINT_KEY, guard_publication
        sync_question_edits(session, task_id, peers, [question.q_id for question, _, _ in normalized])
        if required_operation_status == "running":
            guard_publication(session, (operation.checkpoint or {}).get(CHECKPOINT_KEY), operation.operation_type)
        operation.status = final_operation_status
        operation.payload = validated_payload
        operation.progress = (
            validated_progress
            if validated_progress is not None
            else workflow_repository._validate_json_object(
                dict(operation.progress or {}),
                field="progress",
                max_bytes=workflow_repository.MAX_OPERATION_PROGRESS_BYTES,
            )
        )
        operation.error_code = None
        operation.completed_at = now
        operation.updated_at = now
        operation.lease_owner = None
        operation.lease_token = None
        operation.lease_expires_at = None
        operation.lease_heartbeat_at = None
        session.flush()
        return expected_workflow_revision + 1


def complete_planning_operation_atomic(
    *, task_id: str, owner_id: str, expected_workflow_revision: int,
    operation_id: str, expected_operation_attempt: int,
    expected_lease_token: str | None = None,
    payload: dict[str, Any], progress: dict | None,
    final_status: str = "ready",
) -> int:
    """Publish a background-generated plan only if its task snapshot is current."""
    validated_payload = workflow_repository._validate_json_object(
        payload,
        field="payload",
        max_bytes=workflow_repository.MAX_OPERATION_PAYLOAD_BYTES,
    )
    validated_progress = workflow_repository._validate_json_object(
        progress or {},
        field="progress",
        max_bytes=workflow_repository.MAX_OPERATION_PROGRESS_BYTES,
    )
    now = time.time()
    with session_scope() as session:
        operation = _cas_operation_attempt_for_write(
            session, task_id=task_id, owner_id=owner_id,
            operation_id=operation_id,
            expected_operation_attempt=expected_operation_attempt,
            expected_statuses=("running",),
            expected_lease_token=expected_lease_token,
        )
        if (
            expected_lease_token is None
            and operation.expires_at is not None
            and operation.expires_at <= now
        ):
            _raise_stale_revision()
        workflow = session.scalar(
            select(workflow_repository.AssignmentWorkflowRecord)
            .where(
                workflow_repository.AssignmentWorkflowRecord.assignment_id == task_id,
                workflow_repository.AssignmentWorkflowRecord.owner_id == owner_id,
            )
            .with_for_update()
        )
        if workflow is None:
            raise NotFound("workflow")
        if (
            workflow.workflow_revision != expected_workflow_revision
            or workflow.active_job_id != operation_id
        ):
            _raise_stale_revision()
        workflow_repository._lock_live_assignment(
            session, assignment_id=task_id, owner_id=owner_id
        )
        workflow.active_job_id = None
        workflow.active_operation = None
        workflow.error_code = None
        if operation.operation_type in _AUXILIARY_QUESTION_OPERATION_TYPES:
            workflow.presentation_status = "problems_ready"
        workflow.updated_at = now
        from backend.services.workflow_deadlines import CHECKPOINT_KEY, guard_publication
        guard_publication(session, (operation.checkpoint or {}).get(CHECKPOINT_KEY), operation.operation_type)
        operation.status = final_status
        if final_status == "ready":
            operation.expires_at = now + _MATERIAL_PLAN_REVIEW_TTL_SECONDS
        operation.payload = validated_payload
        operation.progress = validated_progress
        operation.error_code = None
        operation.completed_at = now
        operation.updated_at = now
        operation.lease_owner = None
        operation.lease_token = None
        operation.lease_expires_at = None
        operation.lease_heartbeat_at = None
        session.flush()
        return expected_workflow_revision


def _commit_imported_submissions(
    *, task_id: str, owner_id: str, course_id: str, students: list[dict],
    replace_existing: bool = False,
    expected_workflow_revision: int | None = None,
    operation_id: str | None = None,
    expected_operation_attempt: int | None = None,
    expected_lease_token: str | None = None,
    operation_progress: dict | None = None,
    submission_file_name: str | None = None,
    source_id: str | None = None,
    source_artifact_file_id: str | None = None,
    source_summary: dict[str, int] | None = None,
    manual_recovery: bool = False,
) -> int:
    """Publish and persist a parsed teacher batch in one transaction.

    Parsing/OCR happens before this boundary.  If any normalized student,
    enrollment, revision, answer, or presentation row fails, the assignment
    remains in its previous state and no half-import is visible.
    """
    now = time.time()
    with session_scope() as session:
        operation = None
        if operation_id is not None:
            if expected_operation_attempt is None:
                raise ValidationError("operation_attempt_required")
            operation = _cas_operation_attempt_for_write(
                session, task_id=task_id, owner_id=owner_id,
                operation_id=operation_id,
                expected_operation_attempt=expected_operation_attempt,
                expected_statuses=("running",),
                expected_lease_token=expected_lease_token,
            )
        workflow = session.scalar(
            select(workflow_repository.AssignmentWorkflowRecord)
            .where(
                workflow_repository.AssignmentWorkflowRecord.assignment_id
                == task_id,
                workflow_repository.AssignmentWorkflowRecord.owner_id == owner_id,
            )
            .with_for_update()
        )
        if workflow is None:
            raise NotFound("workflow")
        count_handoff = False
        if manual_recovery:
            previous = session.get(workflow_repository.WorkflowOperationRecord, workflow.parse_job_id) if workflow.parse_job_id else None
            count_handoff = (operation is not None and previous is not None
                and (operation.payload or {}).get("manual_origin_id") == previous.id
                and previous.owner_id == owner_id and previous.assignment_id == task_id
                and previous.operation_type == "submission_manual_review" and previous.status == "done"
                and (previous.checkpoint or {}).get("manual_student_count_required") is True
                and workflow.presentation_status == "submissions_ready" and workflow.last_failed_job_id is None)
            if (operation is None or operation.operation_type != "submission_manual_review"
                    or workflow.active_job_id or (not count_handoff
                    and workflow.last_failed_job_id != (operation.payload or {}).get("manual_origin_id"))):
                raise InvalidTransition("Manual recognition recovery is no longer current.", code="workflow_busy")
        if (
            expected_workflow_revision is not None
            and workflow.workflow_revision != expected_workflow_revision
        ):
            _raise_stale_revision()
        if manual_recovery and operation.payload.get("class_zip") and not count_handoff:
            from backend.db.class_zip_repository import handoff_in_session
            source_storage_repository._lock_source_epoch(session, assignment_id=task_id, owner_id=owner_id)
            handoff_in_session(session, operation, operation.payload["class_zip"].get("scopes", {}))
        assignment = workflow_repository._lock_live_assignment(
            session, assignment_id=task_id, owner_id=owner_id
        )
        source = None
        if source_id is not None:
            if operation is None or source_artifact_file_id is None:
                raise ValidationError("operation_source_outcome_required")
            source = session.scalar(select(
                source_outcome_repository.WorkflowSourceItemRecord
            ).where(
                source_outcome_repository.WorkflowSourceItemRecord.id == source_id,
                source_outcome_repository.WorkflowSourceItemRecord.owner_id == owner_id,
                source_outcome_repository.WorkflowSourceItemRecord.assignment_id == task_id,
                source_outcome_repository.WorkflowSourceItemRecord.operation_id == operation_id,
                source_outcome_repository.WorkflowSourceItemRecord.attempt
                == expected_operation_attempt,
            ))
            if source is None:
                raise NotFound("workflow_source")
            artifact = session.scalar(select(file_repository.StoredFileRecord.id).where(
                file_repository.StoredFileRecord.id == source_artifact_file_id,
                file_repository.StoredFileRecord.owner_id == owner_id,
                file_repository.StoredFileRecord.assignment_id == task_id,
            ))
            if artifact is None:
                raise NotFound("workflow_source")
            if session.get(
                source_outcome_repository.WorkflowSourceOutcomeRecord, source_id
            ) is not None:
                raise VersionConflict("Workflow source outcome already exists.")
        if assignment.status not in (
            *education.EDITABLE_ASSIGNMENT_STATUSES,
            education.AssignmentStatus.PUBLISHED.value,
        ):
            raise InvalidTransition("assignment_not_open")

        questions = session.scalars(
            select(AssignmentQuestionRecord).where(
                assignment_repository.active_question_clause(),
                AssignmentQuestionRecord.assignment_id == task_id
            )
        ).all()
        question_map = {question.q_id: question for question in questions}
        if not question_map:
            raise InvalidTransition("problems_required")

        active_presentation = session.scalar(
            select(workflow_repository.AssignmentStudentPresentationRecord.id)
            .where(
                workflow_repository.AssignmentStudentPresentationRecord.assignment_id
                == task_id,
                workflow_repository.AssignmentStudentPresentationRecord.is_active.is_(True),
            )
            .limit(1)
        )
        if count_handoff and active_presentation is not None:
            raise InvalidTransition("Student rows already exist; edit them in review.")
        if active_presentation is not None and not replace_existing:
            _raise_replacement_confirmation_required()

        if expected_workflow_revision is not None:
            workflow.workflow_revision += 1
            workflow.presentation_status = "submissions_ready"
            workflow.active_operation = None
            workflow.active_job_id = None
            workflow.submission_file_name = submission_file_name
            workflow.pending_submission_file_name = None
            if manual_recovery:
                workflow.parse_job_id = operation.id
            workflow.grading_job_id = None
            workflow.last_failed_job_id = None
            workflow.analysis_status = "not_generated"
            workflow.analysis_generated_at = None
            workflow.analysis_error_code = None
            workflow.error_code = None
            workflow.updated_at = now

        if replace_existing:
            session.execute(
                update(workflow_repository.AssignmentStudentPresentationRecord)
                .where(
                    workflow_repository.AssignmentStudentPresentationRecord.assignment_id
                    == task_id
                )
                .values(is_active=False, updated_at=now)
            )

        for student in students:
            submission_repository.require_unique_questions(student.get("stu_ans", []))
            source_id = str(student.get("source_id") or "").strip() or None
            if source_id is not None:
                if operation is None or expected_operation_attempt is None:
                    raise ValidationError("submission_source_operation_required")
                linked_outcome_status = session.scalar(
                    select(source_outcome_repository.WorkflowSourceOutcomeRecord.status)
                    .join(
                        source_outcome_repository.WorkflowSourceItemRecord,
                        source_outcome_repository.WorkflowSourceItemRecord.id
                        == source_outcome_repository.WorkflowSourceOutcomeRecord.source_id,
                    )
                    .where(
                        source_outcome_repository.WorkflowSourceItemRecord.id == source_id,
                        source_outcome_repository.WorkflowSourceItemRecord.owner_id == owner_id,
                        source_outcome_repository.WorkflowSourceItemRecord.assignment_id == task_id,
                        source_outcome_repository.WorkflowSourceItemRecord.operation_id
                        == operation.id,
                        source_outcome_repository.WorkflowSourceItemRecord.attempt
                        == expected_operation_attempt,
                        source_outcome_repository.WorkflowSourceOutcomeRecord.status.in_(
                            ("parsed", "identity_conflict", "parse_failed", "no_matching_answer")
                            if manual_recovery else ("parsed", "identity_conflict")
                        ),
                    )
                )
                if linked_outcome_status is None:
                    raise NotFound("workflow_source")
            display_id = (
                str(student.get("stu_id") or "").strip()
                or f"unknown-{uuid.uuid4().hex[:6]}"
            )
            display_name = str(student.get("stu_name") or "").strip() or display_id
            digest = hashlib.sha256(
                f"{owner_id}\0{task_id}\0{display_id}".encode()
            ).hexdigest()[:16]
            student_id = f"imported_{digest}"
            # This is a task-local identity, not an authentication user. Keep
            # the stable ID for retries/history; names and school IDs already
            # live in AssignmentStudentPresentationRecord below.

            submission = session.scalar(
                select(SubmissionRecord).where(
                    SubmissionRecord.assignment_id == task_id,
                    SubmissionRecord.student_id == student_id,
                )
            )
            if submission is None:
                submission = SubmissionRecord(
                    id=f"sub_{uuid.uuid4().hex[:12]}",
                    assignment_id=task_id,
                    student_id=student_id,
                    current_revision_id=None,
                    created_at=now,
                    updated_at=now,
                )
                session.add(submission)
                session.flush()

            next_number = (
                session.scalar(
                    select(func.max(SubmissionRevisionRecord.revision_number)).where(
                        SubmissionRevisionRecord.submission_id == submission.id
                    )
                )
                or 0
            ) + 1
            revision_id = f"rev_{uuid.uuid4().hex[:12]}"
            revision = SubmissionRevisionRecord(
                id=revision_id,
                submission_id=submission.id,
                revision_number=next_number,
                source=education.SubmissionRevisionSource.TEACHER_IMPORT.value,
                file_name=str(student.get("source_filename") or ""),
                created_at=now,
            )
            session.add(revision)
            session.flush()

            answers = list(student.get("stu_ans") or [])
            present_ids = {str(answer.get("q_id") or "") for answer in answers}
            # An omitted model item is not evidence that the student left it blank.
            answers.extend({"q_id": q_id, "content": "", "flag": ["recognition_manual_pending"]}
                           for q_id in question_map if q_id not in present_ids)
            for raw in answers:
                question = question_map.get(str(raw.get("q_id") or ""))
                if question is None:
                    continue
                session.add(
                    SubmissionAnswerRecord(
                        id=f"ans_{uuid.uuid4().hex[:12]}",
                        revision_id=revision_id,
                        question_id=question.id,
                        q_id=question.q_id,
                        number=str(raw.get("number") or question.number),
                        type=str(raw.get("type") or question.type),
                        content=str(raw.get("content") or ""),
                        flag=list(raw.get("flag") or []),
                        created_at=now,
                    )
                )
            submission.current_revision_id = revision_id
            submission.updated_at = now

            presentation = session.scalar(
                select(workflow_repository.AssignmentStudentPresentationRecord).where(
                    workflow_repository.AssignmentStudentPresentationRecord.assignment_id
                    == task_id,
                    workflow_repository.AssignmentStudentPresentationRecord.student_id
                    == student_id,
                )
            )
            if presentation is None:
                presentation = workflow_repository.AssignmentStudentPresentationRecord(
                    id=f"sp_{uuid.uuid4().hex[:12]}",
                    assignment_id=task_id,
                    student_id=student_id,
                    source_id=source_id,
                    display_student_id=display_id,
                    display_name=display_name,
                    is_active=True,
                    created_at=now,
                    updated_at=now,
                )
                session.add(presentation)
            presentation.source_id = source_id or presentation.source_id
            presentation.display_student_id = display_id
            presentation.display_name = display_name
            presentation.source_filename = str(student.get("source_filename") or "")
            presentation.identity_match_method = str(
                student.get("identity_match_method") or "filename"
            )
            presentation.identity_status = str(
                student.get("identity_status") or "needs_review"
            )
            presentation.is_active = True
            presentation.updated_at = now

        if assignment.status in education.EDITABLE_ASSIGNMENT_STATUSES:
            assignment.status = education.AssignmentStatus.PUBLISHED.value
            assignment.published_at = now
            assignment.version += 1
        assignment.updated_at = now
        if operation is not None:
            payload = dict(operation.payload or {})
            payload.update({
                "filename": submission_file_name,
                "student_count": len(students),
                "replace_confirmed": replace_existing,
                "source_summary": source_summary or {},
            })
            from backend.services.workflow_deadlines import CHECKPOINT_KEY, guard_publication
            guard_publication(session, (operation.checkpoint or {}).get(CHECKPOINT_KEY), operation.operation_type)
            operation.status = "done"
            operation.progress = operation_progress or {}
            operation.payload = payload
            operation.error_code = None
            operation.completed_at = now
            operation.updated_at = now
            operation.lease_owner = None
            operation.lease_token = None
            operation.lease_expires_at = None
            operation.lease_heartbeat_at = None
        if source is not None:
            session.add(source_outcome_repository.WorkflowSourceOutcomeRecord(
                source_id=source.id,
                status="parsed",
                student_candidate=None,
                matched_answer_count=len(students),
                unknown_question_ids=[],
                stable_error_code=None,
                retryable=False,
                artifact_file_id=source_artifact_file_id,
                created_at=now,
            ))
        session.flush()
        return len(students)


def _fail_operation(
    task_id: str, owner_id: str, job_id: str, expected_operation_attempt: int,
    error_code: str, *, expected_lease_token: str | None = None,
    failed_source_id: str | None = None,
    operation_progress: dict | None = None,
    has_save_failure: bool = False,
) -> bool:
    safe = safe_background_error_code(error_code, "workflow_failed")
    now = time.time()
    # Keep the operation transition and workflow cleanup in one transaction.
    # Because retries reuse the operation id, splitting these writes would let
    # a newly claimed attempt become active between them and then be cleared by
    # the previous worker's late failure handler.
    with session_scope() as session:
        try:
            changes: dict[str, Any] = {
                "status": "error", "error_code": safe,
                "completed_at": now,
            }
            if operation_progress is not None:
                changes["progress"] = operation_progress
            operation = _cas_operation_attempt_for_write(
                session, task_id=task_id, owner_id=owner_id,
                operation_id=job_id,
                expected_operation_attempt=expected_operation_attempt,
                expected_statuses=("pending", "running", "ready"),
                expected_lease_token=expected_lease_token,
                changes=changes,
            )
        except (VersionConflict, InvalidTransition) as exc:
            if exc.code in {"stale_operation_attempt", "workflow_busy"}:
                return False
            raise
        workflow = session.scalar(select(
            workflow_repository.AssignmentWorkflowRecord
        ).where(
            workflow_repository.AssignmentWorkflowRecord.assignment_id == task_id,
            workflow_repository.AssignmentWorkflowRecord.owner_id == owner_id,
        ).with_for_update())
        if workflow is None:
            raise NotFound("workflow")
        if ((safe == "provider_submit_uncertain" and operation.operation_type in {"question_preparation", "submission_recognition"})
                or (operation.operation_type == "submission_recognition" and (
                    safe in SUBMISSION_RESULT_SAVE_ERRORS or (safe == "submission_batch_incomplete" and has_save_failure)))):
            from backend.services.execution_control import current_execution
            control = current_execution()
            from backend.services.workflow_deadlines import CHECKPOINT_KEY, policy
            from backend.services.submission_work_budget import current_budget
            clock = (operation.checkpoint or {}).get(CHECKPOINT_KEY)
            if clock and clock.get("attempt") == operation.attempt:
                # A failure between heartbeats still owes its last active interval.
                budget = current_budget()
                spent = max(now - clock["started_at"], clock.get("active_seconds", 0.0))
                if budget is not None and budget.job_id == job_id:
                    spent = max(spent, budget.elapsed)
                operation.checkpoint = {**operation.checkpoint, CHECKPOINT_KEY: {**clock, "active_seconds": spent}}
                limit, prefix = policy(operation.operation_type)
                if spent >= min(limit, clock["deadline_at"] - clock["started_at"]):
                    safe = prefix + "_wall_time_limit_reached"
                    operation.error_code = safe
                    operation.progress = {**(operation.progress or {}), "phase": "error", "error_detail": safe,
                                          "deadline_error_code": safe, "automatic_recovery": "time_limit_reached"}
                elif (operation.payload or {}).get("automatic_recovery_attempt", 0) < 3 and not (
                    control and (control.stopped or control.transport_limit_reached or control.blocked)
                ):
                    operation.progress = {**(operation.progress or {}), "automatic_recovery": "pending"}
        if expected_lease_token is not None:
            operation.lease_owner = None
            operation.lease_token = None
            operation.lease_expires_at = None
            operation.lease_heartbeat_at = None
        if failed_source_id is not None:
            source = session.scalar(select(
                source_outcome_repository.WorkflowSourceItemRecord
            ).where(
                source_outcome_repository.WorkflowSourceItemRecord.id == failed_source_id,
                source_outcome_repository.WorkflowSourceItemRecord.owner_id == owner_id,
                source_outcome_repository.WorkflowSourceItemRecord.assignment_id == task_id,
                source_outcome_repository.WorkflowSourceItemRecord.operation_id == job_id,
                source_outcome_repository.WorkflowSourceItemRecord.attempt
                == expected_operation_attempt,
            ))
            if source is None:
                raise NotFound("workflow_source")
            if session.get(
                source_outcome_repository.WorkflowSourceOutcomeRecord,
                failed_source_id,
            ) is None:
                session.add(source_outcome_repository.WorkflowSourceOutcomeRecord(
                    source_id=failed_source_id,
                    status="parse_failed",
                    student_candidate=None,
                    matched_answer_count=0,
                    unknown_question_ids=[],
                    stable_error_code=safe,
                    retryable=True,
                    artifact_file_id=None,
                    created_at=now,
                ))
        if operation.operation_type in _AUXILIARY_QUESTION_OPERATION_TYPES and workflow.active_job_id in {None, job_id}:
            workflow.last_failed_job_id = job_id
            workflow.error_code = safe
            workflow.updated_at = now
            workflow.presentation_status = "problems_ready"
            if workflow.active_job_id == job_id:
                workflow.active_operation = None
                workflow.active_job_id = None
        elif workflow.active_job_id == job_id:
            workflow.presentation_status = "error"
            workflow.active_operation = None
            workflow.active_job_id = None
            workflow.last_failed_job_id = job_id
            workflow.error_code = safe
            workflow.updated_at = now
        session.flush()
        return True


def task_state(*, task_id: str, owner_id: str, _live_claims: dict | None = None) -> dict:
    payload = get_task(task_id=task_id, owner_id=owner_id, full=False, _include_source_rows=True)
    try:
        workflow = workflow_repository.get_live_workflow(
            task_id, owner_id=owner_id
        )
    except NotFound:
        return payload
    source_rows = payload["submission_sources"]
    progress: dict | None = None
    active_operation_status: str | None = None
    if workflow.active_job_id:
        if workflow.active_operation == "grading":
            run = grading_repository.get_run(workflow.active_job_id, actor_id=owner_id)
            active_operation_status = "pending" if run.status == "queued" else run.status
            if _live_claims is not None and run.status == "running":
                _live_claims[run.id] = (run.lease_owner, run.lease_expiry)
        else:
            try:
                operation = workflow_repository.get_operation(
                    workflow.active_job_id, owner_id=owner_id
                )
                progress = dict(operation.progress or {}) or None
                if progress is not None:
                    progress.setdefault("job_id", operation.id)
                active_operation_status = operation.status
                if _live_claims is not None and operation.status == "running":
                    _live_claims[operation.id] = (operation.lease_token, operation.lease_expires_at)
            except NotFound:
                progress = None
    elif workflow.extract_job_id or workflow.parse_job_id:
        job_id = workflow.parse_job_id or workflow.extract_job_id
        if workflow.extract_job_id and workflow.last_failed_job_id == workflow.extract_job_id:
            job_id = workflow.extract_job_id
        if job_id:
            try:
                operation = workflow_repository.get_operation(job_id, owner_id=owner_id)
                # Manual recovery retains failed recognition for audit, not as
                # the current task's progress after its failure marker is cleared.
                if operation.status != "error" or workflow.last_failed_job_id == job_id:
                    progress = dict(operation.progress or {}) or None
                    if progress is not None:
                        progress.setdefault("job_id", operation.id)
            except NotFound:
                pass
    if (progress and payload["status"] == "error" and workflow.parse_job_id
            and workflow.last_failed_job_id == workflow.parse_job_id == progress.get("job_id")):
        if payload.get("error") == "submission_batch_incomplete":
            progress["error_detail"] = payload["error"]
        metrics = progress.get("stage_metrics") or {}
        if (metrics.get("files_processed") == metrics.get("files_total") == len(source_rows)
                and any(row["reason_code"] == "submission_parse_invalid" for row in source_rows)):
            progress["stage_metrics"] = {**metrics, "answers_split": sum(row["matched_answer_count"] for row in source_rows)}
    if progress and payload["status"] in {"problems_paused", "submissions_paused"}:
        progress.update(phase="paused", error_detail=None, model_waits=[], active=[])
    payload.update({
        "progress": progress,
        "recovering_saved_text": False,
        "active_job_id": workflow.active_job_id,
        "active_operation": workflow.active_operation,
        "active_operation_status": active_operation_status,
        "submission_sources": source_rows,
    })
    payload["queue_reason"] = None
    if active_operation_status == "pending":
        from backend.db.execution_admission import owner_is_running
        with session_scope() as session:
            payload["queue_reason"] = "user_busy" if owner_is_running(
                session, owner_id, exclude_id=workflow.active_job_id,
            ) else "server_busy"
    _project_recognition_progress(payload)
    return payload


def _project_recognition_progress(payload):
    progress = payload.get("progress")
    if progress is not None and (payload.get("status") in {"extracting_problems", "parsing_submissions"}
            or payload.get("active_operation") in {"question_preparation", "problem_extraction", "submission_recognition"}
            or (isinstance(progress, dict) and isinstance(progress.get("job_id"), str) and progress["job_id"] in {
                payload.get("extract_job_id"), payload.get("parse_job_id")
            } - {None})):
        from backend.progress.recognition_activity import public_progress
        payload["progress"] = public_progress(progress, terminal=payload.get("status") == "error" or payload.get("active_operation_status") == "pending")


async def async_task_state(*, task_id: str, owner_id: str) -> dict:
    # Reuse the ownership read. Keep tokens outside every response payload.
    claims = {}
    payload = await asyncio.to_thread(task_state, task_id=task_id, owner_id=owner_id, _live_claims=claims)
    active_job_id = payload.get("active_job_id")
    if (active_job_id and active_job_id != payload.get("grading_job_id")
            and (reporter := get_reporter(active_job_id)) is not None
            and matches_claim(reporter, claims.get(active_job_id))):
        payload["progress"] = (await reporter.snapshot()).model_dump(mode="json")
    grading_job_id = payload.get("grading_job_id")
    grading_owns_failure = bool(
        payload.get("status") == "error"
        and grading_job_id
        and (
            payload.get("last_failed_job_id") == grading_job_id
            or (
                payload.get("last_failed_job_id") is None
                and payload.get("active_operation") == "grading"
                and payload.get("active_job_id") == grading_job_id
            )
        )
    )
    if (
        grading_job_id
        and (payload.get("status") in {"grading", "grading_paused"} or grading_owns_failure)
    ):
        grading_progress = await asyncio.to_thread(_grading_progress, grading_job_id, owner_id)
        await merge_live_grading_counts(grading_progress, grading_job_id, claims.get(grading_job_id))
        # A reporter can reach ``done`` before result persistence finishes.
        # Prefer the durable failed-run projection so clients never render a
        # stale success phase after the database marks the run failed.
        if payload.get("status") in {"grading", "grading_paused"} or grading_owns_failure:
            payload["progress"] = grading_progress
            payload["error"] = payload.get("error") or grading_progress.get("error_detail")
            if payload.get("status") == "grading":
                payload["active_job_id"] = grading_job_id
                payload["active_operation"] = "grading"
    _project_recognition_progress(payload)
    return payload


async def merge_live_grading_counts(grading_progress: dict, grading_job_id: str, claim) -> None:
    # Borrow only a deduplicated running count from live units. Student,
    # skill and internal step identifiers must stay server-side. Phase
    # stays durable because the reporter finishes before persistence.
    if ((reporter := get_reporter(grading_job_id)) is not None
            and matches_claim(reporter, claim)):
        live = (await reporter.snapshot()).model_dump(mode="json")
        if grading_progress.get("phase") == "grading":
            grading_progress["running_units"] = len({
                (unit["student_id"], unit["q_id"]) for unit in live.get("active", [])
            })
        live_completed = live.get("completed_units")
        if (
            isinstance(live_completed, int)
            and not isinstance(live_completed, bool)
            and live_completed > grading_progress.get("completed_units", 0)
        ):
            grading_progress["completed_units"] = live_completed


def _grading_progress(run_id: str, owner_id: str) -> dict:
    from backend.progress.grading_activity import public_models, public_event, public_waits, model_eta_seconds, grading_eta_seconds
    run = grading_repository.get_run(run_id, actor_id=owner_id)
    paused = run.status == "cancelled" and run.error_message == "operation_cancelled"
    events = grading_repository.list_events(run_id, actor_id=owner_id,
        omit_payloads=("grading_math_final_trace",))
    model_waits = next((item.get("payload", {}).get("model_waits", [])
                        for item in reversed(events) if "model_waits" in item.get("payload", {})), [])
    question_count = len(assignment_repository.get_questions_by_assignment(run.assignment_id))
    completed_units = run.completed_submissions * question_count
    saved_pairs = set()
    saved_slots = {}
    from backend.services.grading_checkpoints import saved_experts
    for item in saved_experts(run_id, events=events):
        pair = (item["student_id"], item["q_id"])
        saved_pairs.add(pair)
        saved_slots.setdefault(pair, set()).add((item["provider_id"], item["sample_index"]))
    setup = workflow_repository.get_run_setup(run_id)
    config = TaskGradingSetup.model_validate(setup.setup) if setup else None
    expected_slots = {
        (provider, index)
        for provider in (config.selected_provider_ids if config else [])
        for index in (range(1, config.multi_sample_n + 1)
                      if len(config.selected_provider_ids) == 1 and config.multi_sample_n > 1 else [0])
    }
    fully_saved_pairs = {pair for pair, slots in saved_slots.items()
                        if expected_slots and expected_slots <= slots}
    finalized_pairs = set()
    for result in grading_repository.list_results_for_run(run_id):
        if result.effective_score is not None:
            saved_pairs.add((result.student_id, result.q_id))
        # Stop-time aggregates preserve votes but have not completed AI review.
        if not {"grading_paused", "grading_incomplete"}.intersection(result.initial_review_reasons):
            finalized_pairs.add((result.student_id, result.q_id))
    for item in events:
        value = item.get("payload", {}).get("completed_units")
        if isinstance(value, int) and not isinstance(value, bool):
            completed_units = max(completed_units, value)
    messages = [
        {
            "ts": item["created_at"],
            "level": item["level"] if item["level"] in {"info", "warn", "error"} else "info",
            "message": item["message"],
        }
        for item in events[-100:]
        if item["message"] in {"grading_started", "grading_progress", "run_completed", "run_failed"}
    ]
    models = next((item["payload"]["model_progress"] for item in reversed(events)
                   if "model_progress" in item.get("payload", {})), [])
    latest = next((event for item in reversed(events) if (event := public_event(item))), None)
    # Older run payloads are also projected through a field allowlist. Internal
    # active-unit names and free-form messages never cross the grading boundary.
    safe_waits = public_waits(model_waits)
    models = public_models(models, terminal=run.status in {"completed", "partial_failed", "failed", "cancelled"})
    review_rows, review_summary = [], {}
    if run.status in {"partial_failed", "failed", "cancelled"}:
        from backend.services.review_diagnostics import public_grading_diagnostics
        review_rows, review_summary = public_grading_diagnostics(
            [result for result in grading_repository.list_results_for_run(run_id, include_missing=True)
             if _correction_review_blocks_finalization(result)])
        presentations = workflow_repository.list_student_presentations(run.assignment_id)
        for row in review_rows:
            presentation = presentations.get(row["student_id"])
            if presentation:
                row["student_id"] = presentation.display_student_id
    return {
        "contract_version": 1, "job_id": run_id,
        "phase": "paused" if paused else "done" if run.status in {"completed", "partial_failed"} else (
            "error" if run.status in {"failed", "cancelled"} else "grading"
        ),
        "total_students": run.total_submissions,
        "total_questions": question_count,
        "completed_units": completed_units,
        "saved_units": len(saved_pairs),
        "fully_saved_units": len(fully_saved_pairs),
        "pending_finalization_units": len(fully_saved_pairs - finalized_pairs),
        "active": [], "messages": messages,
        "model_waits": safe_waits if run.status == "running" else [],
        "model_progress": models,
        "model_eta_seconds": model_eta_seconds(models, now=time.time()) if run.status == "running" else None,
        "grading_eta_seconds": grading_eta_seconds(models, events, total=run.total_submissions * question_count,
            completed=completed_units, now=time.time()) if run.status == "running" else None,
        "activity_latest": latest,
        "activity_cursor": events[-1]["sequence"] if events else 0,
        "running_units": 0,
        "error_detail": None if paused else _grading_failure_code(run),
        "grading_review": review_rows, "grading_review_summary": review_summary,
        "started_at": run.started_at or run.created_at,
        "workflow": "grading", "stage_sequence": [],
        "current_step": "completed" if run.status in {"completed", "partial_failed"} else "grading",
        "total_steps": None, "completed_steps": None, "stage_metrics": {},
    }


def grading_activity_history(*, task_id: str, owner_id: str, run_id: str, after: int, limit: int) -> dict:
    from backend.progress.grading_activity import public_event
    workflow_repository.get_live_workflow(task_id, owner_id=owner_id)
    run = grading_repository.get_run(run_id, actor_id=owner_id)
    if run.assignment_id != task_id:
        raise NotFound("grading_run")
    rows = grading_repository.list_events(run_id, actor_id=owner_id, after_sequence=after, limit=limit + 1,
        omit_payloads=("grading_math_final_trace", "grading_expert_checkpoint", "grading_math_rubric_plan"))
    page = rows[:limit]
    return {"run_id": run_id,
            "events": [event for row in page if (event := public_event(row))],
            "cursor": page[-1]["sequence"] if page else after,
            "has_more": len(rows) > limit}


def grading_readiness(
    *,
    task_id: str,
    owner_id: str,
    legacy_programming_bases=(),
    collection_student: str | None = None,
) -> dict[str, list[str] | bool]:
    """Separate unusable inputs from review advice for preflight and grading."""
    workflow = workflow_repository.get_live_workflow(
        task_id, owner_id=owner_id
    )
    questions = assignment_repository.get_questions_by_assignment(task_id)
    submissions = _active_submissions(task_id, owner_id, collection_student=collection_student)
    presentations = workflow_repository.list_student_presentations(task_id)
    source_summary, source_rows = _submission_source_projection(workflow, owner_id, questions=questions)

    issues: list[str] = []
    warnings: list[str] = []
    if not questions:
        issues.append("questions_required")
    issues.extend(_question_review_blockers(questions, require_prepared_tests=True,
                                          legacy_programming_bases=legacy_programming_bases))
    if not submissions:
        issues.append("submissions_required")
    if workflow.active_operation and workflow.active_operation != "grading":
        issues.append("workflow_busy")

    match_problems = _answer_match_problems(questions)
    if submissions:
        # Older tasks can have complete normalized questions and answers without
        # the source-evidence rows introduced by the newer ingestion workflow.
        # Missing evidence alone must not force a teacher to upload the same
        # files again. Pending/failed recognition still blocks grading, while
        # usable inputs awaiting teacher review remain available for grading.
        if source_summary["pending"]:
            issues.append("submission_sources_pending")
        if source_summary["failed"]:
            issues.append("submission_sources_failed")
        if source_summary.get("manual_review"):
            issues.append("submission_recognition_blocked")
        if source_summary["identity_needs_review"]:
            issues.append("submission_identities_unresolved")

        for submission in submissions:
            revision = None
            if submission.current_revision_id:
                try:
                    revision = submission_repository.get_revision(
                        revision_id=submission.current_revision_id,
                        actor_id=owner_id,
                    )
                except NotFound:
                    pass
            if revision is None or not revision.answers:
                issues.append("answers_required")
            elif revision is not None:
                if len({answer.q_id for answer in revision.answers}) != len(revision.answers):
                    issues.append("submission_recognition_blocked")
                answer_reviews = workflow_repository.answer_review_statuses([answer.id for answer in revision.answers])
                if {question.q_id for question in questions} - {answer.q_id for answer in revision.answers}:
                    issues.append("submission_recognition_blocked")
                for answer in revision.answers:
                    matching_advisory = _answer_matching_review_is_advisory(answer.flag, answer.content, answer_type=answer.type)
                    has_matching_related_advice = matching_advisory and bool(_public_answer_flags(
                        answer.flag, content=answer.content, answer_type=answer.type,
                        q_id=answer.q_id, number=answer.number, match_problems=match_problems,
                    ))
                    status = answer_reviews.get(answer.id)
                    if status == "edited_content":
                        pending_advice = bool(_ASSIGNMENT_REVIEW_FLAGS.intersection(answer.flag or []))
                    else:
                        pending_advice = status not in {"confirmed", "edited"} and (
                            has_matching_related_advice or bool({BOUNDARY_REVIEW_FLAG, "recognition_blank_review"}.intersection(answer.flag or []))
                            or confidence_needs_attention(_answer_recognition_confidence(answer.flag))
                            or (status == "edited_assignment" and bool(public_answer_diagnostics([{
                                "flag": answer.flag, "review_status": "edited", "reviewed_field": "assignment"}])))
                        )
                    if pending_advice:
                        warnings.append("submission_recognition_needs_review")
                    if _answer_recognition_failures(answer.flag) and not (
                        matching_advisory or (answer_reviews.get(answer.id) == "confirmed"
                            and _answer_matching_confirmation_allowed(answer.flag, answer.content))
                    ):
                        issues.append("submission_recognition_blocked")

            presentation = presentations.get(submission.student_id)
            # ``source_id`` was added after legacy structured submissions were
            # already persisted.  A legacy presentation can therefore retain
            # ``needs_review`` even though its normalized answers are usable.
            # Only source-backed presentation conflicts are current evidence.
            # Actual source-backed conflicts need explicit teacher resolution.
            if (
                presentation is not None
                and (
                    _student_identity_invalid(presentation.display_student_id, presentation.display_name)
                    or (presentation.source_id is not None and presentation.identity_status != "matched")
                )
            ):
                issues.append("submission_identities_unresolved")

    if any(row.get("unknown_question_ids") for row in source_rows):
        warnings.append("submission_question_ids_unmatched")
    ordered_issues = list(dict.fromkeys(issues))
    return {
        "ready": not ordered_issues,
        "blocking_issues": ordered_issues,
        "warnings": list(dict.fromkeys(warnings)),
    }


_ASSIGNMENT_REVIEW_FLAGS = QUESTION_IDENTIFIER_CONFLICT_FLAGS | {"recognition_matching_advisory", "recognition_matching_review"}
_FAILED_ANSWER_REVIEW_FLAGS = frozenset({"recognition_failed", "parse_failed", "no_matching_answer",
                                       "recognition_manual_pending", "submission_source_empty"})


def _answer_recognition_failures(flags):
    """Recognize persisted page failures as well as the original fixed flags."""
    return {flag for flag in (flags or []) if flag in _FAILED_ANSWER_REVIEW_FLAGS
            or flag.startswith(("recognition_failed_pages:", "recognition_unprocessed_pages:", "recognition_invalid_fields:"))}


def _answer_recognition_confidence(flags):
    for flag in flags or []:
        if flag.startswith("answer_recognition_confidence:"):
            try:
                return confidence_value(float(flag.split(":", 1)[1]))
            except ValueError:
                pass
    return None


def _answer_matching_confirmation_allowed(flags, content=None, *, has_content=None):
    """Only a complete transcription with a matching doubt can be confirmed as-is."""
    flags = list(flags or [])
    has_content = bool(str(content or "").strip()) if has_content is None else has_content
    return bool(has_content and "recognition_manual_pending" in flags
        and not any(flag in {"recognition_failed", "parse_failed", "no_matching_answer",
                             "recognition_incomplete", "recognition_paused", "provider_submit_uncertain"}
                    or flag.startswith(("recognition_failed_pages:", "recognition_unprocessed_pages:",
                                        "recognition_invalid_fields:")) for flag in flags))


def _answer_matching_review_is_advisory(flags, content=None, *, answer_type=None, has_content=None):
    # Keep the programming gate for original source bindings, including Python
    # modules uploaded as text that have no explicit source-language flag.
    return (not is_programming_question_type(answer_type)
            and SOURCE_LANGUAGE_FLAGS.isdisjoint(flags or ())
            and _answer_matching_confirmation_allowed(flags, content, has_content=has_content))


def _metadata_only_recognition_fields(flags, content=None, *, has_content=None):
    """A teacher may confirm verified text when only bounded metadata failed."""
    flags = list(flags or [])
    fields = {field for flag in flags if flag.startswith("recognition_invalid_fields:")
              for field in flag.split(":", 1)[1].split(",")}
    has_content = bool(str(content or "").strip()) if has_content is None else has_content
    if (not has_content or not fields
            or not fields <= {"number", "type", "flag", "recognition_confidence"}
            or any(flag in {"recognition_failed", "parse_failed", "no_matching_answer",
                            "recognition_incomplete", "recognition_paused", "provider_submit_uncertain"}
                   or flag.startswith(("recognition_failed_pages:", "recognition_unprocessed_pages:"))
                   for flag in flags)):
        return set()
    return fields


def _public_answer_flags(flags, *, content=None, answer_type=None, review_status=None, has_content=None,
                         q_id=None, number=None, match_problems=None):
    # Existing clients understand recognition_failed. Preserve the precise
    # source evidence too; projecting it must not mutate the stored answer.
    result = [flag for flag in flags or []
              if flag not in SOURCE_LANGUAGE_FLAGS and not flag.startswith(("recognition_confidence:", "answer_recognition_confidence:"))
              and flag not in {"recognition_matching_review", "recognition_matching_advisory", "answer_assignment_conflict", "recognition_metadata_review", "recognition_low_confidence", "recognition_very_low_confidence",
                               "low_confidence", "very_low_confidence", "recognition_needs_review"}]
    if _metadata_only_recognition_fields(flags, content, has_content=has_content):
        result.append("recognition_metadata_review")
    if _answer_matching_confirmation_allowed(flags, content, has_content=has_content):
        if review_status == "confirmed":
            result = [flag for flag in result if flag != "recognition_manual_pending"]
        elif _answer_matching_review_is_advisory(flags, content, answer_type=answer_type, has_content=has_content):
            result = [flag for flag in result if flag != "recognition_manual_pending"]
            if content and "[unclear]" in content.casefold() and "unclear_text" not in result:
                result.append("unclear_text")
            match = transcribed_answer_match(q_id, number, content, match_problems or {}, result)
            if match == "conflict":
                if not QUESTION_IDENTIFIER_CONFLICT_FLAGS.intersection(result):
                    result.append("question_identifier_conflict")
            elif match == "unverified" and content is not None:
                # Content-free polling only reports explicit facts. The detailed
                # review checks the actual transcription before giving this advice.
                result.append("recognition_matching_advisory")
        else:
            result.append("recognition_matching_review")
    if _answer_recognition_failures(result) and "recognition_failed" not in result:
        result.append("recognition_failed")
    if review_status == "edited_content":
        result.extend(flag for flag in flags or [] if flag in {"recognition_matching_advisory", "recognition_matching_review"}
                      and flag not in result)
    return result


def _question_review_blockers(questions, *, require_prepared_tests=False, legacy_programming_bases=()) -> list[str]:
    from backend.services.question_preparation_diagnostics import prepared_programming_tests_missing

    issues = []
    for question in questions:
        presentation = (question.source or {}).get("presentation") or {}
        problem = _serialize_problem(question)
        review_issues = [issue for issue in problem["preparation_issues"]
                         if not (question.q_id in legacy_programming_bases and
                                 (issue.get("details") or {}).get("reason") == "required_programming_tests_missing")]
        tests_missing = (require_prepared_tests and question.q_id not in legacy_programming_bases
                         and prepared_programming_tests_missing({
                             "type": question.type, "test_cases": question.test_cases,
                             "rubric_draft": {"programming_scoring": problem.get("programming_scoring")},
                         }))
        if (any(issue.get("code") == "manual_completion_required" and (issue.get("details") or {}).get("required_fields") for issue in review_issues)
                and _manual_question_fields_missing(question, presentation)):
            issues.append("question_manual_completion_required")
        if (not str(question.number or "").strip() or not normalize_question_type(question.type)
                or not str(question.stem or "").strip() or not str(question.criterion or "").strip()
                or not problem["rubric_point_summary"]["is_valid"]
                or tests_missing
                or (is_programming_question_type(question.type) and any(
                    issue.get("status") == "open" and issue.get("severity") == "blocking"
                    and (issue.get("details") or {}).get("reason") in {
                        "programming_test_award_unset", "required_programming_tests_missing",
                    } for issue in review_issues))
                or problem["rubric_confirmation_required"]
                or any(question_issue_blocks_progress(issue, presentation)
                       for issue in review_issues if issue.get("code") != "manual_completion_required")):
            issues.append("question_review_blocked")
    return list(dict.fromkeys(issues))


def _student_identity_invalid(student_id: str, student_name: str) -> bool:
    # Only the ingestion default is reserved. A teacher's edited, nonempty
    # value (including "Unknown Student") must not be guessed to be a placeholder.
    return any(not str(value or "").strip() or str(value).strip() == "[Unknown Student]"
               for value in (student_id, student_name))


def _rubric_is_placeholder(value):
    return str(value or "").strip().rstrip(".。!！").strip().casefold() in {
        "todo", "tbd", "待补充", "待填写", "待定",
    }


def _manual_question_fields_missing(question, presentation, patch=None):
    patch = patch or {}
    fields = {field for issue in presentation.get("preparation_issues", [])
              if issue.get("code") == "manual_completion_required"
              for field in (issue.get("details") or {}).get("required_fields", []) if field in {"number", "type", "stem", "criterion"}}
    for field in fields:
        value = patch.get(field, presentation.get(field) if field == "solution_code" else getattr(question, field, None))
        if not value or (isinstance(value, str) and not value.strip()):
            return True
    return False


def _grading_question_basis(items, *, include_draft):
    from backend.domain.code_output import code_output_data

    fields = ("id", "q_id", "number", "type", "stem", "criterion", "max_score", "reference_answer", "test_cases")
    source_fields = ("solution_code", "programming_reference_binding", "programming_scoring_required",
                     "question_structure", "teacher_subpart_points", "alternative_rules",
                     "rubric_schema_version", "rubric_generation_preferences")
    if include_draft:
        source_fields += ("rubric_draft",)
    result = []
    for item in items:
        presentation = (item.get("source") or {}).get("presentation") or {}
        result.append({
            **{key: item.get(key) for key in fields},
            **{key: presentation.get(key) for key in source_fields},
            "generated_fields": sorted(presentation.get("ai_completion_provenance") or {}),
            "code_output": code_output_data(item),
        })
    return result


def start_task_grading(
    *,
    task_id: str,
    owner_id: str,
    expected_workflow_revision: int,
    request_id: str | None = None,
    retry_scope: str = "full_batch",
    retry_provider_id: str | None = None,
    collection_student: str | None = None, member_revision: int | None = None,
) -> dict:
    if retry_provider_id is not None and (collection_student or retry_scope != "failed_only"):
        raise ValidationError("A retry model requires failed-only grading.", code="grading_retry_unavailable")
    workflow = workflow_repository.get_live_workflow(
        task_id, owner_id=owner_id
    )
    workflow = _reconcile_terminal_active_operation(
        task_id=task_id, owner_id=owner_id, workflow=workflow
    )
    # Legacy callers retain revision-based deduplication. New clients give one
    # click a stable id, independent of the reusable input/configuration hash.
    explicit_request = request_id is not None
    request_id = request_id or f"workflow-{expected_workflow_revision}"
    replay = grading_repository.bind_grading_request(
        assignment_id=task_id, teacher_id=owner_id, request_id=request_id,
        request_revision=expected_workflow_revision,
    )
    if replay is not None:
        if not collection_student and replay.status in {"queued", "running"} and (
            workflow.grading_job_id != replay.id or workflow.active_job_id != replay.id
        ):
            try:
                workflow_repository.bind_existing_active_grading_run(
                    task_id, owner_id=owner_id, run_id=replay.id,
                )
            except NotFound:
                # A fast worker may finish between binding the request and
                # repairing a legacy pointer. The durable intent still wins.
                replay = grading_repository.bind_grading_request(
                    assignment_id=task_id, teacher_id=owner_id, request_id=request_id,
                    request_revision=expected_workflow_revision,
                )
        return _grading_request_response(task_id, replay)
    if workflow.grading_setup is None:
        raise InvalidTransition("grading_setup_required")
    if workflow.active_job_id and workflow.active_operation != "grading":
        raise InvalidTransition("The task is busy.", code="workflow_busy")
    runs = [] if collection_student else grading_repository.list_runs_for_assignment(task_id, actor_id=owner_id)
    active = next((run for run in reversed(runs) if run.status in {"queued", "running"}), None)
    if active:
        workflow_repository.bind_existing_active_grading_run(
            task_id,
            owner_id=owner_id,
            run_id=active.id,
        )
        bound = grading_repository.bind_grading_request(
            assignment_id=task_id, teacher_id=owner_id, request_id=request_id,
            request_revision=expected_workflow_revision, run_id=active.id,
        )
        return _grading_request_response(task_id, bound)
    if workflow.active_job_id:
        raise InvalidTransition("The task is busy.", code="workflow_busy")
    if workflow.workflow_revision != expected_workflow_revision:
        raise VersionConflict("workflow_revision_conflict")
    from backend.services.programming_runs import VERSION as programming_version, artifacts_for_retry, runtime_identity
    latest = runs[-1] if runs else None
    if collection_student and retry_scope == "failed_only":
        latest = grading_repository.failed_collection_run(task_id, owner_id, collection_student, member_revision)
    previous = workflow_repository.get_run_setup(latest.id) if latest and retry_scope == "failed_only" else None
    if retry_scope == "failed_only" and (previous is None or latest.status not in {"partial_failed", "failed", "completed", "cancelled"}):
        raise ValidationError("No failed grading run to retry.", code="grading_retry_unavailable")
    old = (previous.input_manifest or {}) if previous else {}
    fresh_retry = previous is not None and latest.status != "cancelled"
    compatible_programming = old.get("programming_grading_version") == programming_version
    program_artifacts = {}
    if compatible_programming:
        from backend.services.grading_checkpoints import CheckpointWriteError
        try:
            program_artifacts = artifacts_for_retry(latest.id, old, owner_id, shared_only=fresh_retry)
        except CheckpointWriteError as exc:
            raise VersionConflict("The original test basis could not be verified. Review the question before starting a full grading run.",
                                  code="grading_inputs_changed") from exc
    legacy_programming_bases = {ref["q_id"] for ref in program_artifacts.values() if ref.get("q_id")}
    readiness = grading_readiness(task_id=task_id, owner_id=owner_id,
        **({"collection_student": collection_student} if collection_student else {}),
        **({"legacy_programming_bases": legacy_programming_bases} if legacy_programming_bases else {}))
    blocking_issues = list(readiness["blocking_issues"])
    if blocking_issues:
        issue = blocking_issues[0]
        raise InvalidTransition(issue, code=issue)
    questions = assignment_repository.get_questions_by_assignment(task_id)
    submissions = _active_submissions(task_id, owner_id, collection_student=collection_student)
    presentations = workflow_repository.list_student_presentations(task_id)
    revisions = [
        submission_repository.get_revision(
            revision_id=submission.current_revision_id, actor_id=owner_id
        )
        for submission in submissions
        if submission.current_revision_id is not None
    ]
    answer_statuses = workflow_repository.answer_review_statuses([
        answer.id for revision in revisions for answer in revision.answers
    ])
    try:
        setup = TaskGradingSetup.model_validate(workflow.grading_setup)
    except PydanticValidationError as exc:
        raise ValidationError(
            "grading_setup_invalid", code="grading_setup_invalid"
        ) from exc
    run_setup = workflow.grading_setup
    if retry_provider_id is not None:
        registry = _registry_for_owner(owner_id)
        try:
            registry.select([retry_provider_id], primary_provider_id=retry_provider_id)
        except ValueError as exc:
            raise ValidationError("Selected provider configuration is unavailable.", code="provider_not_enabled") from exc
        setup = setup.model_copy(update={
            "selected_provider_ids": [retry_provider_id],
            "primary_provider_id": retry_provider_id,
            "aggregation_method": "single",
            "expert_weights": {},
            "multi_sample_n": (
                setup.multi_sample_n
                if setup.aggregation_method == "single" and not registry.is_shared(retry_provider_id)
                else 1
            ),
        })
        run_setup = setup.model_dump(mode="json")
    assert_grading_routes_supported(setup)
    from backend.services.grading_input_security import (
        provider_configuration_fingerprint,
    )

    frozen_revision_ids = tuple(sorted(
        submission.current_revision_id
        for submission in submissions
        if submission.current_revision_id is not None
    ))
    source_file_ids = source_storage_repository.grading_source_file_ids(
        assignment_id=task_id,
        owner_id=owner_id,
        problem_operation_id=workflow.extract_job_id,
        submission_operation_id=workflow.parse_job_id,
        frozen_revision_ids=frozen_revision_ids,
    )
    from backend.knowledge.snapshots import freeze_documents
    knowledge_ids = sorted(_selected_knowledge(task_id, owner_id)) if setup.knowledge_scope != "none" else []
    knowledge_versions = freeze_documents(owner_id, knowledge_ids)
    input_manifest = {
        "questions": [question.model_dump(mode="json") for question in questions],
        "question_basis_frozen": True,
        "submission_revision_ids": list(frozen_revision_ids),
        "source_file_ids": list(source_file_ids),
        "knowledge_document_ids": knowledge_ids,
        "knowledge_content_versions": knowledge_versions,
        "provider_configuration_fingerprint": provider_configuration_fingerprint(
            owner_id=owner_id,
            selected_provider_ids=setup.selected_provider_ids,
        ),
        "student_presentations": [
            {
                "student_id": submission.student_id,
                "display_student_id": (
                    presentations[submission.student_id].display_student_id
                    if submission.student_id in presentations
                    else submission.student_id
                ),
                "display_name": (
                    presentations[submission.student_id].display_name
                    if submission.student_id in presentations
                    else submission.student_id
                ),
                "source_filename": (
                    presentations[submission.student_id].source_filename
                    if submission.student_id in presentations
                    else None
                ),
                "identity_match_method": (
                    presentations[submission.student_id].identity_match_method
                    if submission.student_id in presentations
                    else "filename"
                ),
                "identity_status": (
                    presentations[submission.student_id].identity_status
                    if submission.student_id in presentations
                    else "matched"
                ),
            }
            for submission in sorted(submissions, key=lambda item: item.student_id)
        ],
        "answer_review_statuses": {
            answer_id: answer_statuses[answer_id]
            for answer_id in sorted(answer_statuses)
        },
    }
    from backend.services.math_grading_context import (
        MATH_GRADING_ENGINE_VERSION, problem_from_question, uses_math_grading,
    )
    from backend.domain.code_output import code_output_data, code_output_form
    output_qids = {question.q_id for question in questions if code_output_data(question)}
    math_qids = {question.q_id for question in questions if uses_math_grading(question.type)
                 and (question.q_id not in output_qids or code_output_form(question) == "explanation")}
    if math_qids:
        from backend.services.math_rubric_plan import math_rubric_fingerprint
        input_manifest["math_grading_engine_version"] = MATH_GRADING_ENGINE_VERSION
        input_manifest["math_rubric_input_fingerprints"] = {
            question.q_id: math_rubric_fingerprint(problem_from_question(question))
            for question in questions if question.q_id in math_qids
        }
    from backend.models import is_programming_question_type
    sandbox_qids = output_qids | {q.q_id for q in questions if is_programming_question_type(q.type)}
    if sandbox_qids:
        input_manifest["programming_grading_version"] = programming_version
        input_manifest["programming_runtime"] = runtime_identity()
    fingerprint_manifest = deepcopy(input_manifest)
    fingerprint_manifest["questions"] = _grading_question_basis(input_manifest["questions"], include_draft=True)
    run_fingerprint = _hash_json({
        "grading_setup": run_setup,
        "input_manifest": fingerprint_manifest,
    })
    if latest and latest.status == "completed" and not (explicit_request and retry_scope == "full_batch"):
        frozen = workflow_repository.get_run_setup(latest.id)
        if (frozen is not None and frozen.fingerprint == run_fingerprint
                and (not math_qids or
                     (frozen.input_manifest or {}).get("math_grading_engine_version") == MATH_GRADING_ENGINE_VERSION)):
            cached = grading_repository.bind_grading_request(
                assignment_id=task_id, teacher_id=owner_id, request_id=request_id,
                request_revision=expected_workflow_revision, run_id=latest.id,
            )
            if cached.status in {"queued", "running"}:
                return _grading_request_response(task_id, cached)
            return {"status": "already_done", "task_id": task_id, "job_id": latest.id}
    if retry_scope == "failed_only":
        if collection_student:
            # Personal runs reference the locked question versions instead of copying their contents.
            old = dict(old, questions=[q.model_dump(mode="json") for q in grading_runs._questions_for_run(
                assignment_id=task_id, frozen_setup=previous)])
        old_questions = old.get("questions", [])
        # Older workers could publish a rubric draft during grading. The
        # original verified plan below remains authoritative for those runs.
        compare_drafts = bool(old.get("question_basis_frozen"))
        stable_keys = ("submission_revision_ids", "knowledge_document_ids", "knowledge_content_versions")
        saved_setup_fingerprint = _hash_json(workflow.grading_setup)
        previous_setup_fingerprint = old.get("retry_base_setup_fingerprint") or _hash_json(previous.setup)
        if (previous_setup_fingerprint != saved_setup_fingerprint
                or any(old.get(key) != input_manifest.get(key) for key in stable_keys)
                or _grading_question_basis(old_questions, include_draft=compare_drafts)
                    != _grading_question_basis(input_manifest["questions"], include_draft=compare_drafts)):
            raise VersionConflict("Grading inputs changed; review the setup before starting a new run.", code="grading_inputs_changed")
        # Review-only changes may bump the live row version. The original
        # snapshot also binds a legacy suite to the same question version.
        if all("assignment_id" in question for question in old_questions):
            input_manifest["questions"] = old_questions
        from backend.services.grading_checkpoints import saved_experts, saved_math_plans, teacher_review_snapshots
        # Validate completed scores against their original rubric before carrying
        # them forward. Pending answers still grade against the current question.
        plans = saved_math_plans(latest.id, questions=questions) if math_qids else {}
        previous_math_inputs = old.get("math_rubric_input_fingerprints") or {}
        current_math_inputs = input_manifest.get("math_rubric_input_fingerprints", {})
        verified_inherited = {
            (item["submission_revision_id"], item["q_id"]) for item in old.get("reused_results", [])
            if item["q_id"] in current_math_inputs
            and previous_math_inputs.get(item["q_id"]) == current_math_inputs[item["q_id"]]
        } if old.get("reused_results_validated") else set()
        if sandbox_qids and compatible_programming:
            if old.get("programming_runtime") != input_manifest["programming_runtime"]:
                raise VersionConflict("Programming runtime changed; start a new run.", code="grading_inputs_changed")
            # Retain the class's accepted test basis even when a provider
            # credential was rotated between the failed item and its retry.
            input_manifest["programming_preparation_config"] = old.get(
                "programming_preparation_config", old.get("provider_configuration_fingerprint"))
            input_manifest["programming_artifacts"] = program_artifacts
        # A run can stop before its worker writes all inherited results.
        previous_results_by_pair = {}
        for snapshot in old.get("reused_results", []):
            result = education.GradeResultDTO.model_validate(snapshot)
            previous_results_by_pair[(result.submission_revision_id, result.q_id)] = result
        for result in grading_repository.list_results_for_run(latest.id):
            previous_results_by_pair[(result.submission_revision_id, result.q_id)] = result
        previous_results = list(previous_results_by_pair.values())
        teacher_reviews = teacher_review_snapshots(
            old, previous_results, questions=questions, revision_ids=frozen_revision_ids,
        )
        confirmed_reviews = {
            (item["submission_revision_id"], item["question_id"]) for item in teacher_reviews
            if item["teacher_review"].get("confirmed")
        }
        reusable = [result.model_dump(mode="json") for result in previous_results
                    if result.effective_score is not None and math.isfinite(result.effective_score)
                    and (result.teacher_review or result.result_status != education.GradeResultStatus.FAILED.value)
                    and (result.q_id not in math_qids or result.q_id in plans
                         or (result.ai_score is None
                             and (result.submission_revision_id, result.question_id) in confirmed_reviews)
                         or (result.submission_revision_id, result.q_id) in verified_inherited)
                    and (result.q_id not in sandbox_qids or compatible_programming or result.teacher_review)
                    and (result.teacher_review or not {"grading_paused", "grading_incomplete"}.intersection(result.initial_review_reasons))]
        if len(reusable) == len(questions) * len(frozen_revision_ids):
            return {"status": "already_done", "task_id": task_id, "job_id": latest.id}
        # An inherited result keeps the source run's primary expert in review.
        previous_primary_models = _inherited_primary_models(old)
        for item in reusable:
            item["source_primary_provider_id"] = previous_primary_models.get(
                (item["submission_revision_id"], item["q_id"]), previous.setup.get("primary_provider_id")
            )
        input_manifest.update(retry_from_run_id=latest.id, reused_results=reusable,
                              retry_scope="failed_only", reused_results_validated=True,
                              fresh_failed_retry=fresh_retry)
        if retry_provider_id is not None:
            input_manifest["retry_base_setup_fingerprint"] = saved_setup_fingerprint
        input_manifest["teacher_review_overrides"] = teacher_reviews
        if math_qids:
            input_manifest["math_rubric_plans"] = {
                qid: plan.model_dump(mode="json") for qid, plan in plans.items()
            }
        # An explicit retry of a failed run grades unfinished pairs afresh.
        # A teacher continuing a paused run can still resume completed votes.
        input_manifest["reused_experts"] = (saved_experts(latest.id)
            if not fresh_retry and previous.setup == run_setup
            and old.get("provider_configuration_fingerprint") == input_manifest.get("provider_configuration_fingerprint") else [])
        if sandbox_qids and not compatible_programming:
            input_manifest["reused_experts"] = [item for item in input_manifest["reused_experts"]
                                                  if item.get("q_id") not in sandbox_qids]
        if math_qids:
            from backend.services.math_grading_context import expert_matches_plan
            input_manifest["reused_experts"] = [
                item for item in input_manifest["reused_experts"]
                if expert_matches_plan(item, math_qids, plans)
            ]
    # A new explicit full-batch intent reruns even identical inputs. HTTP
    # replays still bind to the original run above; failed-only retries reuse
    # valid scores, and legacy callers retain fingerprint-based reuse.
    if collection_student:
        from backend.services.collection_basis import require_basis
        require_basis(task_id, run_setup, questions, input_manifest)
        input_manifest.update(collection_student=collection_student, collection_task=task_id, member_revision=member_revision,
            questions=[dict(id=q.id, q_id=q.q_id, type=q.type, version=q.version) for q in questions])
    input_manifest.update(
        grading_request_id=request_id,
        grading_request_revision=expected_workflow_revision,
        grading_recovery_policy="manual_retry",
    )
    try:
        run = grading_runs.start_run(
            assignment_id=task_id,
            teacher_id=owner_id,
            grading_setup=run_setup,
            setup_fingerprint=run_fingerprint,
            input_manifest=input_manifest,
            workflow_expected_revision=expected_workflow_revision,
        )
    except (DuplicateActiveRun, VersionConflict):
        replay = grading_repository.bind_grading_request(
            assignment_id=task_id, teacher_id=owner_id, request_id=request_id,
            request_revision=expected_workflow_revision,
        )
        if replay is not None:
            return _grading_request_response(task_id, replay)
        if collection_student:
            raise
        concurrent_runs = grading_repository.list_runs_for_assignment(
            task_id,
            actor_id=owner_id,
        )
        concurrent = next(
            (
                item
                for item in reversed(concurrent_runs)
                if item.status in {"queued", "running"}
            ),
            None,
        )
        if concurrent is None:
            raise
        workflow_repository.bind_existing_active_grading_run(
            task_id,
            owner_id=owner_id,
            run_id=concurrent.id,
        )
        return {
            "status": "already_running",
            "task_id": task_id,
            "job_id": concurrent.id,
        }
    if run.status not in {"queued", "running"}:
        return _grading_request_response(task_id, run)
    return {"status": "started", "task_id": task_id, "job_id": run.id}


def _grading_request_response(task_id, run):
    if run.status in {"queued", "running"}:
        return {"status": "already_running", "task_id": task_id, "job_id": run.id}
    return {
        "status": "already_finished",
        "task_id": task_id, "job_id": run.id, "run_status": run.status,
    }


def _inherited_primary_models(manifest: dict) -> dict[tuple[str, str], str]:
    return {
        (item["submission_revision_id"], item["q_id"]): model_id
        for item in manifest.get("reused_results", [])
        if (model_id := item.get("source_primary_provider_id"))
    }


def task_results(*, task_id: str, owner_id: str) -> dict:
    from backend.db.models import TaskCollection
    with session_scope() as session:
        personal = session.get(TaskCollection, task_id) is not None
    if personal:
        from backend.services.collection_view import workspace
        view = workspace(task_id, owner_id)
        students = {
            r["id"]: dict(stu_id=r["id"], stu_name=r["name"] + ("(旁听)" if r["guest"] else ""),
                          student_number=r["number"], stu_ans=r["answers"])
            for r in view["rows"]
        }
        return dict(task_id=task_id, status="completed",
            problem_data={q["q_id"]: q for q in view["questions"]},
            student_data=students,
            results=[dict(student_id=r["id"], student_name=students[r["id"]]["stu_name"],
                student_number=r["number"], corrections=r["results"], total_cap=r["cap"])
                for r in view["rows"] if r["results"]])
    from backend.services.programming_judge_results import programming_overview
    from backend.services.math_final_feedback import final_result_feedback
    task = get_task(task_id=task_id, owner_id=owner_id, full=True)
    workflow = workflow_repository.get_live_workflow(
        task_id, owner_id=owner_id
    )
    runs = grading_repository.list_runs_for_assignment(task_id, actor_id=owner_id)
    run = _current_grading_run(workflow, runs)
    if run is None or (run.status == "failed" and task["last_failed_job_id"] != run.id):
        return {"status": task["status"], "task_id": task_id}
    if run.status not in {"completed", "partial_failed", "cancelled"}:
        return {
            "status": "not_found" if run.status == "failed" else task["status"],
            "task_id": task_id,
            "error": _grading_failure_code(run),
        }
    frozen_setup = workflow_repository.get_run_setup(run.id)
    feedback_language = frozen_setup.setup.get("feedback_language", "en") if frozen_setup else "en"
    results = final_result_feedback(grading_repository.list_results_for_run(run.id, include_missing=True),
        language=feedback_language)
    inherited_primary_models = _inherited_primary_models((frozen_setup.input_manifest or {}) if frozen_setup else {})
    presentations = workflow_repository.list_student_presentations(task_id)
    grouped: dict[str, list] = defaultdict(list)
    for result in results:
        grouped[result.student_id].append(result)
    rendered = []
    student_data = task["student_data"]
    for internal_id, rows in grouped.items():
        presentation = presentations.get(internal_id)
        display_id = presentation.display_student_id if presentation else internal_id
        rendered.append({
            "student_id": display_id,
            "student_name": presentation.display_name if presentation else internal_id,
            "corrections": [
                programming_overview(_serialize_correction(
                    row, primary_provider_id=inherited_primary_models.get((row.submission_revision_id, row.q_id))
                ), language=feedback_language)
                for row in rows
            ],
            "student_answers": student_data.get(display_id, {}).get("stu_ans", []),
        })
    return {
        "status": "completed", "task_id": task_id, "results": rendered,
        "grading_run_id": run.id, "grading_run_status": run.status,
        "primary_provider_id": frozen_setup.setup.get("primary_provider_id") if frozen_setup else None,
        "retry_scope": "failed_only" if run.status == "partial_failed" else None,
        "problem_data": task["problem_data"],
        "student_data": task["student_data"], "timestamp": run.completed_at,
    }


def task_programming_cases(*, task_id, result_id, owner_id, include_hidden):
    from backend.services.programming_judge_results import programming_judge

    workflow = workflow_repository.get_live_workflow(task_id, owner_id=owner_id)
    runs = grading_repository.list_runs_for_assignment(task_id, actor_id=owner_id)
    run = _current_grading_run(workflow, runs)
    if not run or run.status not in {"completed", "partial_failed", "cancelled"}:
        raise NotFound("grade_result")
    result = grading_repository.result_for_programming_judge(run.id, result_id)
    return {"programming_judge": programming_judge(run.id, result, owner_id, task_id, include_hidden=include_hidden)}


def _serialize_correction(result, *, primary_provider_id: str | None = None) -> dict:
    review = result.teacher_review or {}
    score = result.effective_score
    review_status = (
        "confirmed" if review.get("confirmed") else "edited"
    ) if review else (
        "pending" if result.requires_review else "confirmed"
    )
    return {
        "result_id": result.id,
        "q_id": result.q_id,
        "type": "",
        "score": score,
        "provisional_score": result.ai_score,
        "max_score": result.ai_max_score,
        "confidence": result.ai_confidence,
        "comment": result.ai_comment,
        "steps": result.ai_steps,
        "hits": None, "logs": None,
        "expert_results": result.ai_expert_results,
        **({"primary_provider_id": primary_provider_id} if primary_provider_id else {}),
        "synthesis_method": result.ai_synthesis_method,
        "is_score": None,
        "requires_human_review": result.requires_review,
        "review_reasons": list(result.review_reasons or []),
        "initial_review_reasons": list(result.initial_review_reasons or []),
        "teacher_score": review.get("new_score") if review else None,
        "teacher_comment": review.get("new_comment", "") if review else "",
        "review_status": review_status,
        "reviewed_at": review.get("created_at") if review else None,
    }


if TYPE_CHECKING:
    from backend.services.rubric_drafts import RubricDraft


@dataclass(frozen=True)
class _PendingRubricEdit:
    problem: ProblemInfo
    prior: RubricDraft | None
    revision: int
    question_version: int
    provider_id: str | None
    language: str
    alternative_ids: frozenset[str] | None
    generate_fresh: bool = False


def _compile_review_edit(owner_id, edit, run_async):
    from functools import partial
    from backend.services.rubric_drafts import compile_parts_draft

    registry = _registry_for_owner(owner_id)
    provider = resolve_stage_provider_route(
        owner_id=owner_id, registry=registry, requested_route_id=None if baidu_ocr_credential_id(edit.provider_id) else edit.provider_id,
    ).provider
    if provider is None:
        raise ValidationError("A language model is required to interpret the edited rubric.",
                              code="no_provider_configured")
    problem = edit.problem
    if edit.generate_fresh:
        # Only the question, reference answer and assignment preferences may
        # inform a new rubric. The placeholder and previous rules are absent.
        problem = problem.model_copy(update={"criterion": ""})
        presentation = (problem._math_rubric_source or {}).get("presentation") or {}
        problem._math_rubric_source = {"presentation": {
            **{key: presentation[key] for key in ("question_structure", "rubric_generation_preferences", "code_output")
               if key in presentation},
            "ai_completion_provenance": {"criterion": {"source_kind": "ai_generated"}},
        }}
    compile_edit = partial(compile_parts_draft, problem, provider,
                           grading_setup={"feedback_language": edit.language}, previous=edit.prior,
                           alternative_ids=edit.alternative_ids)
    try:
        return run_async(compile_edit) if run_async else asyncio.run(compile_edit())
    except DomainError:
        raise
    except Exception as exc:
        code = classify_background_error(exc, "provider_request_failed")
        raise ValidationError("The edited scoring rules could not be prepared. Your previous version is intact.",
                              code=code) from exc


def update_question_provider(*, task_id: str, owner_id: str, provider_id: str, expected_revision: int) -> dict:
    """Choose the model for this task's future question edits and AI completion."""
    task = get_task(task_id=task_id, owner_id=owner_id, full=False)
    route = resolve_stage_provider_route(owner_id=owner_id, registry=_registry_for_owner(owner_id),
                                         requested_route_id=provider_id)
    if route.is_baidu_ocr:
        raise ValidationError("Select a language model for rubric interpretation.", code="recognition_provider_not_enabled")
    with session_scope() as session:
        workflow = workflow_repository.lock_workflow_revision(
            session, assignment_id=task_id, owner_id=owner_id, expected_revision=expected_revision)
        workflow_repository._lock_live_assignment(session, assignment_id=task_id, owner_id=owner_id)
        if workflow.active_job_id:
            raise InvalidTransition("The task is busy.", code="workflow_busy")
        if workflow.workflow_revision != task["workflow_revision"]:
            _raise_stale_revision()
        if task["status"] != "problems_ready":
            raise InvalidTransition("Question materials are not editable.", code="task_stage_conflict")
        if workflow.question_recognition_provider_id != route.route_id:
            workflow.question_recognition_provider_id = route.route_id
            workflow.workflow_revision += 1
            workflow.updated_at = time.time()
        return {"question_recognition_provider_id": route.route_id,
                "workflow_revision": workflow.workflow_revision}


@review_save_priority()
def update_problem(
    *, task_id: str, owner_id: str, q_id: str, patch: dict,
    expected_revision: int | None = None, run_async=None,
) -> dict:
    args = dict(task_id=task_id, owner_id=owner_id, q_id=q_id, patch=patch, teacher_patch=patch)
    compiled = None
    version = None
    if {"type", "stem", "reference_answer", "solution_code", "test_cases"}.intersection(patch):
        from functools import partial
        from uuid import uuid4
        from backend.progress.tracker import ProgressReporter
        from backend.services.question_stem_save import prepare
        from backend.services.linked_questions import require_editable
        workflow = workflow_repository.get_live_workflow(task_id, owner_id=owner_id)
        workflow = _reconcile_terminal_active_operation(task_id=task_id, owner_id=owner_id, workflow=workflow)
        require_editable(workflow)
        if expected_revision is not None and workflow.workflow_revision != expected_revision:
            _raise_stale_revision()
        if workflow.active_job_id:
            raise InvalidTransition("The task is busy.", code="workflow_busy")
        question = next((row for row in assignment_repository.list_questions(task_id, teacher_id=owner_id)
                         if row.q_id == q_id), None)
        if question is None:
            raise NotFound("question")
        expected_revision, version = workflow.workflow_revision, question.version
        call = partial(prepare, question, workflow, patch, owner_id=owner_id,
                       reporter=ProgressReporter(f"question-edit-{uuid4().hex}", total_questions=1))
        args["patch"], compiled = run_async(call) if run_async else _run_question_edit(call)
    result = _save_problem_edit(**args, expected_revision=expected_revision,
                                question_version=version, compiled=compiled)
    if not isinstance(result, _PendingRubricEdit):
        return result
    # The first transaction has released its locks. Only a validated, still-current
    # interpretation can publish the new text, scoring JSON and workflow revision.
    draft = _compile_review_edit(owner_id, result, run_async)
    return _save_problem_edit(**args, expected_revision=result.revision,
                              compiled=draft, question_version=result.question_version,
                              generated_rubric=result.generate_fresh)


def publish_linked_question_edit(operation, question_version, patch, compiled, *, run_async=None):
    field = operation.payload.get("field", "stem")
    args = dict(
        task_id=operation.assignment_id, owner_id=operation.owner_id,
        q_id=operation.payload["q_id"], patch=patch,
        expected_revision=operation.payload["expected_workflow_revision"],
        question_version=question_version, linked_edit=operation,
        teacher_patch={field: operation.payload[field]},
    )
    pending = _save_problem_edit(**args, compiled=compiled)
    if isinstance(pending, _PendingRubricEdit):
        draft = _compile_review_edit(operation.owner_id, pending, run_async)
        _save_problem_edit(**args, compiled=draft, generated_rubric=pending.generate_fresh)


def _run_question_edit(call):
    # The HTTP endpoint supplies its event-loop bridge. Synchronous service
    # callers also include maintenance and async orchestration tests.
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(call())
    from anyio.from_thread import start_blocking_portal
    with start_blocking_portal() as portal:
        return portal.call(call)


def _save_problem_edit(*, task_id, owner_id, q_id, patch, expected_revision,
                       compiled=None, question_version=None, linked_edit=None, teacher_patch=None,
                       generated_rubric=False):
    teacher_patch = patch if teacher_patch is None else teacher_patch
    if generated_rubric:
        patch = {**patch, "criterion": compiled.plan.original_criterion}
    workflow = workflow_repository.get_live_workflow(
        task_id, owner_id=owner_id
    )
    workflow = _reconcile_terminal_active_operation(
        task_id=task_id, owner_id=owner_id, workflow=workflow
    )
    if workflow.active_job_id:
        raise InvalidTransition("The task is busy.", code="workflow_busy")
    now = time.time()
    substantive = bool({
        "number", "type", "stem", "criterion", "max_score", "reference_answer",
        "solution_code", "test_cases", "alternative_rule_edits", "programming_scoring",
    }.intersection(patch))
    with session_scope() as session:
        if linked_edit:
            op = workflow_repository.WorkflowOperationRecord
            receipt = session.scalar(select(op).where(
                op.id == linked_edit.operation_id, op.owner_id == owner_id,
                op.attempt == linked_edit.attempt, op.status == "running",
            ).with_for_update())
            if receipt is None or not workflow_repository._lease_allows_write(
                receipt, linked_edit.lease_token, time.time()
            ):
                raise LeaseLost("The question save lease expired.", code="lease_lost")
            from backend.services.workflow_deadlines import CHECKPOINT_KEY, guard_publication
            guard_publication(session, (receipt.checkpoint or {}).get(CHECKPOINT_KEY), receipt.operation_type)
        from backend.services.linked_questions import lock_question_edit, sync_question_edits
        peers = lock_question_edit(session, task_id, owner_id)
        workflow_row = workflow_repository.lock_workflow_revision(
            session, assignment_id=task_id, owner_id=owner_id, expected_revision=expected_revision,
        )
        assignment = workflow_repository._lock_live_assignment(
            session, assignment_id=task_id, owner_id=owner_id
        )
        if workflow_row.active_job_id:
            raise InvalidTransition("The task is busy.", code="workflow_busy")
        question = session.scalar(select(AssignmentQuestionRecord).where(
            assignment_repository.active_question_clause(),
            AssignmentQuestionRecord.assignment_id == task_id,
            AssignmentQuestionRecord.q_id == q_id,
        ))
        if question is None:
            raise NotFound("question")
        if question_version is not None and question.version != question_version:
            _raise_stale_revision()
        from backend.services.math_grading_context import problem_from_question, uses_math_grading
        from backend.services.math_rubric_plan import _question_input, _subpart_budgets, subpart_plan
        from backend.services.rubric_drafts import (
            RubricDraft, draft_fingerprint, rebind_review_edit, retarget_draft, saved_draft,
        )
        stored_draft = ((question.source or {}).get("presentation") or {}).get("rubric_draft") or {}
        prior_rules = (stored_draft.get("plan") or {}).get("part_rubric")
        pending_rule_review = any(
            issue.get("status") == "open" and issue.get("field") == "rubric"
            and (issue.get("details") or {}).get("reason") == "invalid_structured_rubric"
            for issue in ((question.source or {}).get("presentation") or {}).get("preparation_issues", [])
        )
        # Legacy drafts can still be confirmed. A new rubric edit must publish
        # its text and validated rules together, including the first manual fill.
        changed_rule = bool(prior_rules or pending_rule_review) and (
            ("stem" in patch and patch["stem"] != question.stem)
            or ("type" in patch and normalize_question_type(patch["type"]) != normalize_question_type(question.type))
            or ("reference_answer" in patch and patch["reference_answer"] != question.reference_answer)
            or ("criterion" in patch and patch["criterion"] != question.criterion)
            or ("max_score" in patch and patch["max_score"] != question.max_score)
            or bool(patch.get("alternative_rule_edits"))
        )
        changed_rule = changed_rule or (
            patch.get("review_status") == "confirmed" and not pending_rule_review
            and uses_math_grading(patch.get("type", question.type))
        )
        rubric_changed = ("criterion" in teacher_patch
                          and scoring_stem(teacher_patch["criterion"] or "") != scoring_stem(question.criterion or ""))
        fills_rubric = not str(question.criterion or "").strip() or _rubric_is_placeholder(question.criterion)
        fills_stem = not str(question.stem or "").strip() and bool(str(teacher_patch.get("stem") or "").strip())
        math_question = uses_math_grading(patch.get("type", question.type))
        changed_rule = changed_rule or (math_question and (
            fills_stem or (rubric_changed and (fills_rubric or patch.get("reference_answer", question.reference_answer)
                                              or _rubric_is_placeholder(teacher_patch["criterion"])))
        ))
        prior_problem = problem_from_question(question) if changed_rule or (math_question and rubric_changed) else None
        source = dict(question.source or {})
        presentation = dict(source.get("presentation") or {})
        retire_default_max_score_review(presentation)
        presentation["preparation_issues"] = _effective_question_issues(presentation, patch.get("type", question.type))
        candidate_type = normalize_question_type(patch.get("type", question.type))
        from backend.services.programming_rubric import (
            compile_programming_scoring, has_saved_scoring_contract, test_award_review_issue,
        )
        from backend.services.rubric_drafts import ProgrammingScoringPolicy

        programming = is_programming_question_type(candidate_type)
        prior_programming_draft = saved_draft(problem_from_question(question)) if programming else None
        programming_draft = compiled if programming else None
        programming_policy = None
        if "programming_scoring" in patch:
            if not programming:
                raise ValidationError("Test allocation is only available for programming questions.",
                                      code="invalid_programming_test_award")
            try:
                programming_policy = ProgrammingScoringPolicy.model_validate(patch["programming_scoring"])
            except ValueError as exc:
                raise ValidationError("Select the test points and provide the separate input rules.",
                                      code="invalid_programming_test_award") from exc
        elif programming and not compiled and (
            ("criterion" in patch and (patch["criterion"] != question.criterion or prior_programming_draft is None))
            or patch.get("max_score", question.max_score) != question.max_score
        ):
            raise ValidationError("Save the test allocation with the code rubric.", code="programming_test_award_required")
        if (programming and programming_policy is None and programming_draft is None
                and candidate_type == normalize_question_type(question.type)
                and (patch.get("reuse_scoring_rules") or
                     scoring_stem(patch.get("stem", question.stem)) == scoring_stem(question.stem))
                and all(patch.get(key, getattr(question, key)) == getattr(question, key)
                        for key in ("criterion", "max_score"))
                and not patch.get("alternative_rule_edits")):
            # Confirmations and reference-answer edits retain only an existing
            # verified rule. They do not infer a missing test allocation.
            programming_draft = prior_programming_draft
        elif (programming and prior_programming_draft and prior_programming_draft.programming_scoring
                and programming_policy is None and programming_draft is None and "stem" in patch
                and "criterion" not in patch and candidate_type == normalize_question_type(question.type)):
            programming_policy = prior_programming_draft.programming_scoring
        if programming and programming_draft is None and has_saved_scoring_contract(presentation):
            presentation["programming_scoring_required"] = True
        elif not programming:
            presentation.pop("programming_scoring_required", None)
        if candidate_type and not uses_math_grading(candidate_type) and programming_draft is None:
            for key in ("rubric_draft", "alternative_rules", "rubric_schema_version"):
                presentation.pop(key, None)
        test_cases_edited = "test_cases" in patch
        if "test_cases" in patch or (question.test_cases and {"stem", "type"}.intersection(patch)):
            patch = {**patch, "test_cases": _validated_test_cases(
                patch.get("stem", question.stem), patch.get("type", question.type),
                patch.get("test_cases", question.test_cases), edited="test_cases" in patch,
            )}
        elif patch.get("review_status") == "confirmed" and question.test_cases:
            _validated_test_cases(question.stem, question.type, question.test_cases)
        check_alternatives = "alternative_rule_edits" in patch or (
            presentation.get("alternative_rules") and ({"stem", "number", "max_score", "criterion"}.intersection(patch)
                                                       or patch.get("review_status") == "confirmed")
        )
        if check_alternatives:
            from backend.services.math_grading_context import problem_from_question
            from backend.services.rubric_drafts import edit_alternatives
            previous_problem = problem_from_question(question)
        if "criterion" in patch and patch["criterion"] != question.criterion:
            presentation["rubric_schema_version"] = 2
            provenance = dict(presentation.get("ai_completion_provenance") or {})
            provenance.pop("criterion", None)
            presentation["ai_completion_provenance"] = provenance
            if not linked_edit:
                presentation.pop("stem_save_teacher_criterion", None)
        if generated_rubric:
            presentation.pop("alternative_rules", None)
            presentation.pop("teacher_subpart_points", None)
            presentation["ai_completion_provenance"] = {
                **(presentation.get("ai_completion_provenance") or {}),
                "criterion": {"source_kind": "ai_generated"},
            }
            materials = dict(presentation.get("material_provenance") or {})
            materials.pop("criterion", None)
            presentation["material_provenance"] = materials
        original_problem = _serialize_problem(question)
        if test_cases_edited and not patch.get("derived_test_cases") and is_programming_question_type(patch.get("type", question.type)):
            patch["test_cases"] = _attribute_edited_test_cases(
                patch["test_cases"], original_problem["test_cases"], source,
            )
        manual_markers = [issue for issue in presentation.get("preparation_issues", [])
                          if issue.get("code") == "manual_completion_required"]
        protected_markers = [issue for issue in presentation.get("preparation_issues", [])
                            if question_issue_blocks_progress(issue, presentation)]
        for key in (
            "review_status", "solution_code", "material_provenance",
            "ai_completion_provenance", "preparation_issues", "stem_save_teacher_criterion",
            "teacher_material_supplements", "programming_reference_binding", "code_output",
        ):
            if key in patch:
                presentation[key] = patch[key]
        if "preparation_issues" in patch and protected_markers:
            protected_ids = {issue.get("issue_id") for issue in protected_markers}
            presentation["preparation_issues"] = [
                issue for issue in presentation["preparation_issues"]
                if issue.get("issue_id") not in protected_ids
            ] + protected_markers
        if manual_markers:
            presentation["preparation_issues"] = [issue for issue in presentation.get("preparation_issues", [])
                if issue.get("code") != "manual_completion_required"] + manual_markers
            if not _manual_question_fields_missing(question, presentation, patch):
                presentation["preparation_issues"] = [
                    {**issue, "status": "resolved"} if issue.get("code") == "manual_completion_required" else issue
                    for issue in presentation["preparation_issues"]]
        # Only the teacher's input acknowledges a module. Linked regeneration and
        # unchanged values echoed by a grouped form do not acknowledge its siblings.
        field_modules = {"stem": "stem", "reference_answer": "answer", "criterion": "rubric",
                         "solution_code": "solution_code", "test_cases": "programming_tests",
                         "number": "number", "type": "type", "max_score": "max_score"}
        fixed_fields = {module for key, module in field_modules.items()
                        if key in teacher_patch and teacher_patch[key] != original_problem.get(key)}
        for key in ("number", "stem", "reference_answer", "criterion"):
            if key in teacher_patch and str(teacher_patch[key] or "").strip() == str(original_problem.get(key) or "").strip():
                fixed_fields.discard(field_modules[key])
        if "type" in teacher_patch and normalize_question_type(teacher_patch["type"]) == normalize_question_type(question.type):
            fixed_fields.discard("type")
        scoring = original_problem.get("programming_scoring") or {}
        if teacher_patch.get("alternative_rule_edits") or any(
            scoring.get(key) != value for key, value in (teacher_patch.get("programming_scoring") or {}).items()
        ):
            fixed_fields.add("rubric")
        if fixed_fields and patch.get("review_status") is None:
            presentation["review_status"] = "edited"
        generated = set(patch.get("regenerated_fields", ()))
        prior_ids = {issue.get("issue_id") for issue in original_problem["preparation_issues"]}
        def resolve_module(issue):
            if issue.get("status") != "open" or issue.get("issue_id") not in prior_ids:
                return issue
            details = issue.get("details") or {}
            if issue.get("code") == "manual_completion_required" or details.get("reason") == "invalid_structured_rubric":
                return issue  # Required fields and frozen rule validity are checked separately.
            target = details.get("target")
            module = field_modules.get(target, issue.get("field"))
            if module == "source" and issue.get("code") == "ambiguous_question_match":
                module = "number"
            if module in fixed_fields or (issue.get("code") == "generation_failed"
                    and any(field_modules.get(key) == module and patch.get(key) for key in generated)):
                return {**issue, "status": "resolved"}
            return issue
        presentation["preparation_issues"] = [resolve_module(issue) for issue in presentation.get("preparation_issues", [])]
        if (pending_rule_review and changed_rule
                and str(patch.get("stem", question.stem) or "").strip()
                and str(patch.get("criterion", question.criterion) or "").strip()
                and uses_math_grading(patch.get("type", question.type))):
            # Resolution is provisional inside this transaction. The compiler
            # below must accept the corrected full ledger before it can commit.
            presentation["preparation_issues"] = [
                {**issue, "status": "resolved"}
                if issue.get("field") == "rubric"
                and (issue.get("details") or {}).get("reason") == "invalid_structured_rubric"
                else issue for issue in presentation.get("preparation_issues", [])
            ]
        # A saved or echoed diagnostic cannot decide confirmation after the
        # rubric or its evidence changes. Match the review page's current view.
        candidate_draft = ({"programming_scoring": programming_policy.model_dump()}
                           if programming_policy is not None else presentation.get("rubric_draft"))
        presentation["preparation_issues"] = current_programming_test_issues(
            presentation.get("preparation_issues", []),
            {"rubric_draft": candidate_draft, "type": candidate_type,
             "test_cases": patch.get("test_cases", question.test_cases)},
            question.q_id,
        )
        if patch.get("review_status") == "confirmed":
            fields = {"stem", "answer", "rubric", "programming_tests", "source", "max_score"}
            issues = presentation.get("preparation_issues", [])
            if not str(patch.get("number", question.number) or "").strip() or not normalize_question_type(patch.get("type", question.type)) or _manual_question_fields_missing(question, presentation, patch) or not str(patch.get("stem", question.stem) or "").strip() or not str(patch.get("criterion", question.criterion) or "").strip() or any(
                issue.get("status") == "open" and issue.get("severity") == "blocking"
                for issue in issues
            ):
                raise ValidationError("Fix the failed recognition or required material before confirming.", code="question_review_blocked")
            if "max_score" in fields:
                presentation["max_score_review_status"] = "confirmed"
            presentation["preparation_issues"] = [
                {**issue, "status": "acknowledged"}
                if issue.get("status") == "open" and issue.get("field") in fields else issue
                for issue in issues
            ]
            presentation["review_status"] = (
                "confirmed" if presentation.get("max_score_review_status") == "confirmed"
                and not any(issue.get("status") == "open" for issue in presentation["preparation_issues"])
                else "needs_review"
            )
        if "max_score" in fixed_fields:
            max_score = float(patch["max_score"])
            if not math.isfinite(max_score) or not 0 < max_score <= 10_000:
                raise ValidationError(
                    "Question maximum score must be between 0 and 10000.",
                    code="invalid_max_score",
                )
            presentation["max_score_source"] = "teacher_edited"
            presentation["max_score_review_status"] = "confirmed"
            presentation["preparation_issues"] = [
                issue for issue in presentation.get("preparation_issues", [])
                if issue.get("field") != "max_score"
            ]
        if "number" in patch:
            number = str(patch["number"] or "").strip()
            if not number or len(number) > 64:
                raise ValidationError("Question number is required.", code="invalid_question_number")
            patch["number"] = number
        if "type" in patch:
            patch["type"] = require_question_type(patch["type"])
        if "stem" in patch or "number" in patch:
            structure = build_major_question_structure(
                {"number": patch.get("number", question.number), "stem": patch.get("stem", question.stem)},
                major_order=question.order_index,
                structure_source="deterministic",
                review_status="needs_review",
                previous=presentation.get("question_structure"),
            )
        else:
            structure = MajorQuestionStructureV1.model_validate(
                presentation.get("question_structure")
                or build_major_question_structure(
                    {"number": question.number, "stem": question.stem},
                    major_order=question.order_index,
                    structure_source="legacy_single_question",
                    review_status="needs_review",
                ).model_dump()
            )
        # Recognize complete declarations before interpreting any free-text
        # rubric. Validate their total even when an earlier draft exists.
        declared_points = False
        scoring_edit = bool(fixed_fields) and (fixed_fields <= {"rubric", "max_score"} or
                                               (fixed_fields == {"stem"} and "criterion" in patch and not compiled))
        if math_question and scoring_edit and not patch.get("alternative_rule_edits"):
            context = _question_input(problem_from_question(question))
            context.update(stem=patch.get("stem", question.stem),
                           criterion=patch.get("criterion", question.criterion) or "",
                           max_score=patch.get("max_score", question.max_score),
                           question_structure=structure.model_dump(), teacher_subpart_points={})
            declared_points = bool(_subpart_budgets(context, require_matching_total=False))
        maximum = patch.get("max_score", question.max_score)
        criterion = str(patch.get("criterion", question.criterion) or "")
        # A complete declaration or one displayed award per part can be saved
        # in two steps. Never infer totals from complex structured prose.
        lines = [line.strip() for line in criterion.splitlines() if line.strip()]
        displayed_points = (scoring_edit and len(lines) == len(structure.subparts) > 1 and all(
            line.startswith(f"- {part.label} ") and printed_part_score(line.rstrip("。."))
            for part, line in zip(structure.subparts, lines)
        ))
        maximum_only = fixed_fields == {"max_score"} and prior_rules and structure.subparts
        if (not declared_points and not displayed_points and not maximum_only
                and (compiled or (changed_rule and math_question))
                and not (patch.get("review_status") == "confirmed" and not original_problem["rubric_point_summary"]["is_valid"])):
            rubric_summary = RubricPointSummaryV1(major_max_score=str(maximum))
        else:
            rubric_summary = summarize_rubric_points(
                criterion, maximum, structure, rubric_draft=presentation.get("rubric_draft"), review_maximum=math_question,
            )
            if not rubric_summary.is_valid and not (
                math_question and rubric_summary.issue_code == "rubric_subpart_points_mismatch"
                and patch.get("review_status") != "confirmed"
            ):
                raise ValidationError(
                    "Explicit subpart rubric points must add up to the major-question maximum.",
                    code=rubric_summary.issue_code,
                )
        presentation["question_structure"] = structure.model_dump()
        presentation["rubric_point_summary"] = rubric_summary.model_dump()
        if declared_points:
            presentation.pop("teacher_subpart_points", None)
        source["presentation"] = presentation
        for key in (
            "number", "type", "stem", "criterion", "max_score", "reference_answer", "test_cases"
        ):
            if key in patch:
                setattr(question, key, patch[key])
        question.source = source
        if check_alternatives:
            try:
                edit_alternatives(problem_from_question(question), presentation, patch.get("alternative_rule_edits"),
                                  previous=previous_problem, allow_pending=changed_rule or linked_edit is not None)
            except (ValueError, TypeError) as exc:
                raise ValidationError(str(exc), code="invalid_alternative_rule") from exc
        if programming_policy is not None:
            try:
                programming_draft = compile_programming_scoring(
                    problem_from_question(question), programming_policy,
                    previous=prior_programming_draft.plan if prior_programming_draft else None,
                )
            except ValueError as exc:
                raise ValidationError(
                    "Enter the test points separately and write a code rubric for the remaining points.",
                    code="invalid_programming_test_award",
                ) from exc
        if programming_draft is not None:
            if compiled:
                from backend.services.programming_rubric import verified_test_points

                policy = prior_programming_draft.programming_scoring if prior_programming_draft else None
                if policy:
                    if policy.test_points != (verified_test_points(programming_draft.plan) or 0):
                        raise ValidationError("The revised rubric must preserve the selected test allocation.",
                                              code="invalid_programming_test_award")
                    programming_draft = RubricDraft.model_validate({
                        **programming_draft.model_dump(), "programming_scoring": policy,
                    })
                presentation.pop("programming_scoring_required", None)
            presentation["rubric_draft"] = retarget_draft(
                programming_draft, problem_from_question(question),
            ).model_dump(mode="json")
            question.source = {**source, "presentation": presentation}
        if programming_policy is not None:
            if saved_draft(problem_from_question(question)) is None:
                raise ValidationError("The test allocation could not be bound to this rubric.",
                                      code="invalid_programming_test_award")
            if presentation.pop("programming_scoring_required", None):
                question.source = {**source, "presentation": presentation}
        if (patch.get("review_status") == "confirmed" and programming
                and test_award_review_issue(question, programming_draft)):
            raise ValidationError("Fix the failed recognition or required material before confirming.", code="question_review_blocked")
        if rubric_summary.is_valid and (((changed_rule or declared_points) and math_question) or (compiled and not programming)
                ) and question.stem.strip() and question.criterion.strip():
            candidate = problem_from_question(question)
            prior = saved_draft(prior_problem, allow_incomplete_alternative=True) if prior_problem else None
            if prior is None and compiled is None and prior_rules:
                # Historical rows could store new text next to an old plan. Only
                # reuse that plan if its complete original input still verifies.
                old_plan = (prior_problem._math_rubric_source["presentation"]["rubric_draft"]).get("plan") or {}
                original = prior_problem.model_copy(update={
                    "criterion": old_plan.get("original_criterion"), "max_score": old_plan.get("max_score"),
                })
                if original.max_score and original.criterion is not None:
                    prior = saved_draft(original, allow_incomplete_alternative=True)
                    if prior:
                        prior_problem = original
            generate_fresh = _rubric_is_placeholder(question.criterion) and (
                prior is None or ("criterion" in teacher_patch and teacher_patch["criterion"] != original_problem["criterion"])
            )
            draft = compiled or saved_draft(candidate)
            if draft is None and not generate_fresh:
                draft = rebind_review_edit(prior, prior_problem, candidate,
                                           reuse_scoring_rules=patch.get("reuse_scoring_rules", False))
            if draft is None and declared_points and (prior is None or prior.plan.part_rubric is None):
                plan = subpart_plan(_question_input(candidate))
                if plan is not None:
                    draft = RubricDraft(plan=plan, content_fingerprint=draft_fingerprint(candidate))
            if draft is None:
                # Free-text edits to just an alternative cannot change the main
                # steps or any other part, even if the model proposes changes.
                only_alternatives = (prior and patch.get("alternative_rule_edits")
                    and candidate.criterion == prior_problem.criterion and candidate.max_score == prior_problem.max_score
                    and candidate.stem == prior_problem.stem and candidate.reference_answer == prior_problem.reference_answer)
                pending = _PendingRubricEdit(
                    problem=candidate, prior=None if generate_fresh else prior, revision=workflow_row.workflow_revision,
                    question_version=question.version, provider_id=workflow.question_recognition_provider_id,
                    language=workflow_row.initial_content_language or "zh",
                    alternative_ids=frozenset(patch["alternative_rule_edits"]) if only_alternatives and not generate_fresh else None,
                    generate_fresh=generate_fresh,
                )
                session.rollback()
                return pending
            if generated_rubric:
                draft = retarget_draft(draft, candidate)
            if draft.content_fingerprint != draft_fingerprint(candidate):
                _raise_stale_revision()
            presentation["rubric_draft"] = draft.model_dump(mode="json")
            presentation["rubric_point_summary"] = validate_rubric_points(
                question.criterion, question.max_score, structure,
                rubric_draft=presentation["rubric_draft"],
            ).model_dump()
            question.source = {**source, "presentation": presentation}
        if rubric_summary.is_valid and (patch.get("review_status") == "confirmed"
                or ("rubric" in fixed_fields and not linked_edit) or patch.get("alternative_rule_edits")):
            # Acknowledge only this saved rubric; new inputs get a new fingerprint.
            fingerprint = ((presentation.get("rubric_draft") or {}).get("plan") or {}).get("input_fingerprint")
            if fingerprint:
                presentation["reviewed_rubric_advisory_fingerprint"] = fingerprint
                from backend.services.rubric_display import alternative_cap_issue
                rules = saved_draft(problem_from_question(question))
                if rules and rules.plan.part_rubric:
                    caps = alternative_cap_issue(q_id, rules.plan.part_rubric)
                    presentation["reviewed_alternative_cap_id"] = caps[0]["issue_id"] if caps else None
                question.source = {**source, "presentation": presentation}
        question.version += 1
        question.updated_at = now
        if substantive:
            session.execute(update(
                workflow_repository.AssignmentStudentPresentationRecord
            ).where(
                workflow_repository.AssignmentStudentPresentationRecord.assignment_id
                == task_id
            ).values(is_active=False, updated_at=now))
            workflow_row.presentation_status = "problems_ready"
            workflow_row.parse_job_id = None
            workflow_row.grading_job_id = None
            workflow_row.last_failed_job_id = None
            workflow_row.submission_file_name = None
            workflow_row.pending_submission_file_name = None
            workflow_row.submission_roster_name = None
            workflow_row.submission_recognition_provider_id = None
            workflow_row.analysis_status = "not_generated"
            workflow_row.analysis_generated_at = None
            workflow_row.analysis_error_code = None
            workflow_row.error_code = None
            assignment.status = education.AssignmentStatus.READY.value
            assignment.published_at = None
            assignment.version += 1
            assignment.updated_at = now
        workflow_row.workflow_revision += 1
        workflow_row.updated_at = now
        sync_question_edits(session, task_id, peers, [q_id])
        if linked_edit:
            if compiled and not saved_draft(problem_from_question(question)):
                raise ValidationError("The revised scoring rules do not match the saved materials.",
                                      code="invalid_structured_rubric")
            if not workflow_repository._lease_allows_write(receipt, linked_edit.lease_token, time.time()):
                raise LeaseLost("The question save lease expired.", code="lease_lost")
            receipt.status = "done"
            receipt.completed_at = receipt.updated_at = time.time()
            receipt.terminal_summary = {"workflow_revision": workflow_row.workflow_revision}
            receipt.payload = {"q_id": q_id, **({"field": receipt.payload["field"]} if "field" in receipt.payload else {})}
            receipt.checkpoint = {}
            receipt.lease_owner = receipt.lease_token = None
            receipt.lease_expires_at = receipt.lease_heartbeat_at = None
        session.flush()
        if linked_edit:
            return
        workflow_revision = workflow_row.workflow_revision
        updated = assignment_repository._question_to_dto(question)
        feedback_language = (workflow_row.grading_setup or {}).get("feedback_language", "zh")
    return {
        "status": "ok", "q_id": q_id,
        "problem": _serialize_problem(updated, feedback_language=feedback_language),
        "workflow_revision": workflow_revision,
    }


def update_student_answer(
    *, task_id: str, owner_id: str, display_student_id: str,
    q_id: str, patch: dict, expected_revision: int | None, collection_student: str | None = None,
) -> dict:
    if (patch.get("answer_id") or patch.get("target_q_id")) and expected_revision is None:
        raise ValidationError("The saved workflow revision is required.", code="stale_revision")
    workflow = workflow_repository.get_live_workflow(
        task_id, owner_id=owner_id
    )
    workflow = _reconcile_terminal_active_operation(
        task_id=task_id, owner_id=owner_id, workflow=workflow
    )
    if workflow.active_job_id:
        raise InvalidTransition("The task is busy.", code="workflow_busy")
    now = time.time()
    target_payload: dict[str, Any] | None = None
    with session_scope() as session:
        workflow_row = workflow_repository.lock_workflow_revision(
            session, assignment_id=task_id, owner_id=owner_id, expected_revision=None if collection_student else expected_revision,
        )
        assignment = workflow_repository._lock_live_assignment(
            session, assignment_id=task_id, owner_id=owner_id
        )
        if workflow_row.active_job_id:
            raise InvalidTransition("The task is busy.", code="workflow_busy")
        from backend.db.models import CollectionMember, TaskCollection
        collection = session.get(TaskCollection, task_id)
        if collection or collection_student:
            if not collection or not collection_student or display_student_id != collection_student:
                raise InvalidTransition(code="collection_inputs_locked")
            member = session.scalar(select(CollectionMember).where(
                CollectionMember.assignment_id == task_id, CollectionMember.student_id == collection_student,
            ).with_for_update())
            from backend.services.collection_view import locked
            if not member or locked(collection, member, editing=True) or not member.recognition_id or session.get(
                    workflow_repository.WorkflowOperationRecord, member.recognition_id).status != "completed":
                raise InvalidTransition(code="submission_locked")
            if member.revision != expected_revision:
                raise VersionConflict(code="stale_revision")
            member.revision += 1
            if not member.review_until:
                member.submitted_at = now
        presentation = session.scalar(
            select(workflow_repository.AssignmentStudentPresentationRecord).where(
                workflow_repository.AssignmentStudentPresentationRecord.assignment_id
                == task_id,
                workflow_repository.AssignmentStudentPresentationRecord.display_student_id
                == display_student_id,
                workflow_repository.AssignmentStudentPresentationRecord.is_active.is_(True),
            )
        )
        if presentation is None:
            retired = session.scalar(select(workflow_repository.AssignmentStudentPresentationRecord.id).where(
                workflow_repository.AssignmentStudentPresentationRecord.assignment_id == task_id,
                workflow_repository.AssignmentStudentPresentationRecord.is_active.is_(False),
                (workflow_repository.AssignmentStudentPresentationRecord.display_student_id == display_student_id)
                | (workflow_repository.AssignmentStudentPresentationRecord.student_id == display_student_id),
            ).limit(1))
            if retired is not None:
                raise NotFound("submission")
        internal_id = presentation.student_id if presentation else display_student_id
        if collection_student and internal_id != collection_student:
            raise NotFound("submission")
        submission = session.scalar(select(SubmissionRecord).where(
            SubmissionRecord.assignment_id == task_id,
            SubmissionRecord.student_id == internal_id,
        ))
        if submission is None or submission.current_revision_id is None:
            raise NotFound("submission")
        current_revision = session.get(
            SubmissionRevisionRecord, submission.current_revision_id
        )
        if current_revision is None:
            raise NotFound("submission_revision")
        answer_rows = session.scalars(
            select(SubmissionAnswerRecord)
            .where(SubmissionAnswerRecord.revision_id == current_revision.id)
            .order_by(SubmissionAnswerRecord.id)
        ).all()
        candidates = [answer for answer in answer_rows if
                      (answer.answer_key == patch["answer_id"] if patch.get("answer_id") else answer.q_id == q_id)]
        if len(candidates) > 1:
            raise ValidationError("Select the individual answer to edit.", code="answer_assignment_conflict")
        target = candidates[0] if candidates else None
        if patch.get("answer_id") and (target is None or target.q_id != q_id):
            raise NotFound("answer")
        target_q_id = patch.get("target_q_id") or q_id
        question = session.scalar(select(AssignmentQuestionRecord).where(
            assignment_repository.active_question_clause(),
            AssignmentQuestionRecord.assignment_id == task_id,
            AssignmentQuestionRecord.q_id == target_q_id,
        ))
        if question is None:
            raise NotFound("answer")
        missing_target = target is None
        if missing_target:
            if patch.get("target_q_id"):
                raise NotFound("answer")
            # Historical imports may predate placeholders. Only the explicit
            # teacher edit below persists this missing known question.
            target = SubmissionAnswerRecord(id=f"pending-{question.id}", answer_key=f"answer_{uuid.uuid4().hex}", question_id=question.id,
                q_id=q_id, number=question.number, type=question.type, content="",
                flag=["recognition_manual_pending"])
            answer_rows.append(target)

        # Confirming recognition is metadata-only. Keep the submission revision,
        # grading generation and analysis intact when the recognized text/flags
        # did not change (including an unchanged save from the editor).
        content_changed = patch.get("content") is not None and patch["content"] != target.content
        assignment_changed = target_q_id != target.q_id
        assignment_conflict = any(answer is not target and answer.q_id == target_q_id for answer in answer_rows)
        if patch.get("review_status") == "confirmed" and assignment_conflict:
            if patch.get("content") is None:
                raise ValidationError("Resolve duplicate question assignments before confirming.", code="answer_assignment_conflict")
            # Keep independent text edits, but a conflicting assignment remains
            # unconfirmed and cannot enter grading.
            patch = {**patch, "review_status": "pending"}
        verified_answer_save = patch.get("content") is not None or patch.get("target_q_id") is not None
        matching_confirmation = ((verified_answer_save or patch.get("review_status") == "confirmed")
                                 and _answer_matching_confirmation_allowed(target.flag, target.content))
        failed_flags = _FAILED_ANSWER_REVIEW_FLAGS | _answer_recognition_failures(target.flag)
        original_failures = _answer_recognition_failures(target.flag)
        metadata_fields = (_metadata_only_recognition_fields(target.flag, target.content)
                           if verified_answer_save or patch.get("review_status") == "confirmed" else set())
        manual_blank = (bool(original_failures)
                        and "manual_blank_confirmed" in (patch.get("flag") or [])
                        and patch.get("content") is not None and not str(patch["content"]).strip())
        if manual_blank:
            patch = {**patch, "content": ""}
            content_changed = target.content != ""
        if metadata_fields and not content_changed:
            # Saving verified content/assignment repairs bounded metadata failures.
            repaired_flags = failed_flags | {"recognition_metadata_review"}
            patch = {**patch, "flag": [flag for flag in target.flag or [] if flag not in repaired_flags]}
        elif matching_confirmation and not content_changed:
            # Preserve the metadata-only confirmation path. An explicit save
            # also resolves the doubt without requiring that confirmation.
            if patch.get("review_status") == "confirmed" and not is_programming_question_type(target.type):
                patch = {key: value for key, value in patch.items() if key != "flag"}
            else:
                patch = {**patch, "flag": [flag for flag in target.flag or [] if flag != "recognition_manual_pending"]}
        elif manual_blank or (content_changed and str(patch.get("content") or "").strip()
                and str(patch["content"]).strip() != str(target.content or "").strip()):
            # A teacher's replacement text repairs recognition failures while
            # preserving unrelated source/authorship observations.
            repaired_flags = failed_flags | {"recognition_manual_pending", "recognition_paused", "recognition_incomplete"}
            patch = {**patch, "flag": [flag for flag in (patch.get("flag", target.flag) or []) if flag not in repaired_flags]}
        elif original_failures and patch.get("flag") is not None:
            # Flag edits/one-click confirmation cannot erase missing evidence.
            patch = {**patch, "flag": list(dict.fromkeys([
                *patch["flag"], *sorted(original_failures),
            ]))}
        if assignment_changed or content_changed:
            flags = list(patch.get("flag", target.flag) or [])
            # Metadata failures can name multiple modules in one old flag.
            # Retain the part that the teacher did not edit.
            invalid = {key for flag in target.flag or [] if flag.startswith("recognition_invalid_fields:")
                       for key in flag.split(":", 1)[1].split(",")}
            if assignment_changed and not content_changed:
                flags.extend(flag for flag in target.flag or [] if flag.startswith(("recognition_failed_pages:", "recognition_unprocessed_pages:")))
            if assignment_changed:
                invalid -= {"q_id", "number", "type"}
                flags = [flag for flag in flags if flag not in QUESTION_IDENTIFIER_CONFLICT_FLAGS]
            if patch.get("review_status") == "confirmed":
                # Explicit confirmation also verifies bounded metadata against
                # the assigned question, including legacy edit-and-confirm calls.
                invalid -= metadata_fields
            elif content_changed and not assignment_changed:
                metadata_fields -= {"number", "type"}
            if content_changed and str(patch.get("content") or "").strip():
                invalid -= {"content", "flag", "recognition_confidence"}
            flags = [flag for flag in flags if not flag.startswith("recognition_invalid_fields:")]
            if invalid:
                flags.append("recognition_invalid_fields:" + ",".join(sorted(invalid)))
            patch = {**patch, "flag": list(dict.fromkeys(flags))}
        if patch.get("flag") is not None:
            stored_flags = _public_answer_flags(patch["flag"])
            if "recognition_failed" not in patch["flag"]:
                stored_flags = [flag for flag in stored_flags if flag != "recognition_failed"]
            original_confidence = [flag for flag in target.flag or [] if flag.startswith("answer_recognition_confidence:")]
            patch = {**patch, "flag": [*stored_flags, *original_confidence]}
        if content_changed and not assignment_changed:
            matching_flags = [flag for flag in target.flag or [] if flag in {"recognition_matching_review", "recognition_matching_advisory"}]
            if _answer_matching_confirmation_allowed(target.flag, target.content):
                previous_flags = _public_answer_flags(target.flag, content=target.content, answer_type=target.type,
                    q_id=target.q_id, number=target.number, match_problems=_answer_match_problems(_answer_review_questions(session, task_id)))
                matching_flags += [flag for flag in previous_flags if flag in _ASSIGNMENT_REVIEW_FLAGS]
            if matching_flags:
                patch = {**patch, "flag": list(dict.fromkeys([*(patch.get("flag") or []), *sorted(matching_flags)]))}
        if patch.get("flag") is not None or content_changed or target_q_id != target.q_id:
            flags = [f for f in (patch.get("flag", target.flag) or []) if f not in SOURCE_LANGUAGE_FLAGS and not f.startswith("programming_source_entry:")]
            flags.extend(f for f in target.flag or [] if f in SOURCE_LANGUAGE_FLAGS)
            if not content_changed and target_q_id == target.q_id:
                flags.extend(f for f in target.flag or [] if f.startswith("programming_source_entry:"))
            if flags != list(target.flag or []) or patch.get("flag") is not None:
                patch = {**patch, "flag": flags}
        flags_changed = patch.get("flag") is not None and list(patch["flag"]) != list(target.flag or [])
        if (content_changed or assignment_changed or flags_changed) and patch.get("review_status") is None:
            patch = {**patch, "review_status": "edited"}
        if patch.get("review_status") == "confirmed" and not matching_confirmation and any(
            flag in failed_flags
            for flag in (patch.get("flag", target.flag) or [])
        ):
            raise ValidationError("Retry or correct the failed recognition before confirming.", code="answer_review_blocked")
        if not missing_target and not assignment_changed and not assignment_conflict and not content_changed and not flags_changed and patch.get("review_status") is not None:
            review = session.get(
                workflow_repository.SubmissionAnswerPresentationRecord, target.id
            )
            if review is None:
                review = workflow_repository.SubmissionAnswerPresentationRecord(answer_id=target.id)
                session.add(review)
            review.review_status = str(patch["review_status"])
            review.updated_at = now
            workflow_row.workflow_revision += 0 if collection_student else 1
            workflow_row.updated_at = now
            session.flush()
            match_problems = None
            if review.review_status == "pending" and _answer_matching_review_is_advisory(
                target.flag, target.content, answer_type=target.type
            ):
                match_problems = _answer_match_problems(session.scalars(select(AssignmentQuestionRecord).where(
                    assignment_repository.active_question_clause(), AssignmentQuestionRecord.assignment_id == task_id,
                )))
            return {
                "status": "ok", "stu_id": display_student_id, "q_id": q_id,
                "answer": {
                    "answer_id": target.answer_key,
                    **_answer_source_language(target.flag),
                    "q_id": target.q_id, "number": target.number, "type": normalize_question_type(target.type),
                    "content": target.content, "flag": _public_answer_flags(target.flag, content=target.content,
                        answer_type=target.type, review_status=review.review_status,
                        q_id=target.q_id, number=target.number, match_problems=match_problems),
                    "recognition_confidence": _answer_recognition_confidence(target.flag),
                    "review_status": review.review_status,
                },
                "workflow_revision": member.revision if collection_student else workflow_row.workflow_revision,
            }

        if assignment.status != education.AssignmentStatus.PUBLISHED.value:
            raise InvalidTransition("assignment_closed", code="assignment_closed")
        next_number = (
            session.scalar(select(func.max(
                SubmissionRevisionRecord.revision_number
            )).where(
                SubmissionRevisionRecord.submission_id == submission.id
            ))
            or 0
        ) + 1
        new_revision = SubmissionRevisionRecord(
            id=f"rev_{uuid.uuid4().hex[:12]}",
            submission_id=submission.id,
            revision_number=next_number,
            source=current_revision.source if collection_student else education.SubmissionRevisionSource.TEACHER_IMPORT.value,
            file_name=current_revision.file_name,
            created_at=now,
        )
        session.add(new_revision)
        session.flush()
        # Carry per-answer review statuses into the new revision. The copy
        # below mints fresh answer rows; without this, confirming one answer
        # would silently reset every sibling answer back to "pending"
        # (2026-08-28 "按下葫芦浮起瓢" fix).
        old_answer_ids = [answer.id for answer in answer_rows]
        carried_review_statuses = {
            row.answer_id: row.review_status
            for row in session.scalars(
                select(workflow_repository.SubmissionAnswerPresentationRecord)
                .where(
                    workflow_repository.SubmissionAnswerPresentationRecord.answer_id.in_(
                        old_answer_ids
                    )
                )
            ).all()
        } if old_answer_ids else {}
        updated_answers = []
        updated_statuses = {}
        for answer in answer_rows:
            is_target = answer is target
            content = (
                patch["content"]
                if is_target and patch.get("content") is not None
                else answer.content
            )
            flags = (
                patch["flag"]
                if is_target and patch.get("flag") is not None
                else answer.flag
            )
            if is_target and assignment_changed and _answer_matching_confirmation_allowed(flags, content):
                flags = [flag for flag in flags if flag != "recognition_manual_pending"]
            number = question.number if is_target and (assignment_changed or "number" in metadata_fields) else answer.number
            answer_type = normalize_question_type(
                question.type if is_target and (assignment_changed or "type" in metadata_fields) else answer.type
            )
            answer_id = f"ans_{uuid.uuid4().hex[:12]}"
            updated_answer = SubmissionAnswerRecord(
                id=answer_id,
                answer_key=answer.answer_key,
                revision_id=new_revision.id,
                question_id=question.id if is_target else answer.question_id,
                q_id=target_q_id if is_target else answer.q_id,
                number=number,
                type=answer_type,
                content=content,
                flag=list(flags or []),
                created_at=now,
            )
            session.add(updated_answer)
            updated_answers.append(updated_answer)
            if is_target:
                next_review_status = str(patch.get("review_status") or "pending")
                if next_review_status == "edited" and content_changed != assignment_changed:
                    scope = "edited_content" if content_changed else "edited_assignment"
                    previous = carried_review_statuses.get(answer.id)
                    if previous in {None, "pending", scope}:
                        next_review_status = scope
            else:
                next_review_status = carried_review_statuses.get(answer.id)
            if next_review_status is not None:
                updated_statuses[answer_id] = next_review_status
                session.add(workflow_repository.SubmissionAnswerPresentationRecord(
                    answer_id=answer_id,
                    review_status=next_review_status,
                    updated_at=now,
                ))
        submission.current_revision_id = new_revision.id
        submission.updated_at = now

        # The answer edit and downstream invalidation are one transaction: a
        # stale browser cannot create a new current revision without also
        # detaching the obsolete grading generation.
        workflow_row.presentation_status = "submissions_ready"
        workflow_row.grading_job_id = None
        workflow_row.last_failed_job_id = None
        workflow_row.analysis_status = "not_generated"
        workflow_row.analysis_generated_at = None
        workflow_row.analysis_error_code = None
        workflow_row.error_code = None
        workflow_row.workflow_revision += 0 if collection_student else 1
        workflow_row.updated_at = now
        session.flush()
        workflow_revision = member.revision if collection_student else workflow_row.workflow_revision
        questions = _answer_review_questions(session, task_id)
        answer_payloads = _serialize_review_answers(updated_answers, updated_statuses, questions)
        target_payload = next(answer for answer in answer_payloads if answer.get("answer_id") == target.answer_key)
    return {
        "status": "ok", "stu_id": display_student_id, "q_id": q_id,
        "answer": target_payload, "workflow_revision": workflow_revision,
        "answers": answer_payloads,
    }


def update_student_identity(
    *, task_id: str, owner_id: str, current_display_id: str,
    new_display_id: str, new_display_name: str, expected_revision: int,
) -> dict:
    workflow = workflow_repository.get_live_workflow(
        task_id, owner_id=owner_id
    )
    workflow = _reconcile_terminal_active_operation(
        task_id=task_id, owner_id=owner_id, workflow=workflow
    )
    normalized_display_id = new_display_id.strip()
    normalized_display_name = new_display_name.strip()
    if not normalized_display_id or not normalized_display_name:
        raise ValidationError(
            "Student ID and name are required.", code="student_identity_required",
        )
    if _student_identity_invalid(normalized_display_id, normalized_display_name):
        raise ValidationError(
            'Replace the default placeholder "[Unknown Student]" before confirming the identity.',
            code="student_identity_placeholder",
        )
    if workflow.workflow_revision != expected_revision:
        _raise_stale_revision()
    if workflow.active_job_id:
        raise InvalidTransition("The task is busy.", code="workflow_busy")
    record = workflow_repository.AssignmentStudentPresentationRecord
    active = select(record).where(record.assignment_id == task_id, record.is_active.is_(True))
    with session_scope() as session:
        identities = dict(session.execute(select(record.display_student_id, record.student_id).where(
            record.assignment_id == task_id, record.is_active.is_(True),
            record.display_student_id.in_({current_display_id, normalized_display_id}),
        )).all())
        internal_id = identities.get(current_display_id)
        if internal_id and normalized_display_id != current_display_id and normalized_display_id in identities:
            raise ValidationError("The student ID is already used in this task.", code="student_identity_conflict")
        questions = _answer_review_questions(session, task_id)
    if internal_id is None:
        raise NotFound("student")
    submission = submission_repository.get_submission_for_student(task_id, student_id=internal_id)
    if submission is None or not submission.current_revision_id:
        raise NotFound("submission")
    student = _serialize_student_data(task_id, owner_id, [submission], questions).get(current_display_id)
    if student is None:
        _raise_stale_revision()
    # Serialize identity confirmation/editing with other workflow mutations.
    # A failed or busy item must not consume a revision during bulk review.
    with session_scope() as session:
        workflow_row = workflow_repository.lock_workflow_revision(
            session, assignment_id=task_id, owner_id=owner_id, expected_revision=expected_revision,
        )
        workflow_repository._lock_live_assignment(
            session, assignment_id=task_id, owner_id=owner_id
        )
        if workflow_row.active_job_id:
            raise InvalidTransition("The task is busy.", code="workflow_busy")
        presentation = session.scalar(active.where(record.display_student_id == current_display_id))
        if presentation is None:
            raise NotFound("student")
        if normalized_display_id != current_display_id and session.scalar(
            active.where(record.display_student_id == normalized_display_id)
        ) is not None:
            raise ValidationError(
                "The student ID is already used in this task.", code="student_identity_conflict",
            )
        presentation.display_student_id = normalized_display_id
        presentation.display_name = normalized_display_name
        presentation.identity_status = "matched"
        presentation.updated_at = time.time()
        workflow_row.workflow_revision += 1
        workflow_row.updated_at = presentation.updated_at
        session.flush()
        workflow_revision = workflow_row.workflow_revision
    return {
        "status": "ok", "previous_student_id": current_display_id,
        "student": {**student, "stu_id": normalized_display_id, "stu_name": normalized_display_name, "identity_status": "matched"},
        "workflow_revision": workflow_revision,
    }


def update_correction_review(
    *, task_id: str, owner_id: str, display_student_id: str, q_id: str,
    teacher_score: float, teacher_comment: str, confirm: bool,
    expected_revision: int,
) -> dict:
    workflow = workflow_repository.get_live_workflow(task_id, owner_id=owner_id)
    runs = grading_repository.list_runs_for_assignment(task_id, actor_id=owner_id)
    from backend.db.models import CollectionMember, TaskCollection
    def selected_run(session, state, available):
        if not session.get(TaskCollection, task_id):
            return _current_grading_run(state, available)
        run_id = session.scalar(select(CollectionMember.run_id).where(
            CollectionMember.assignment_id == task_id, CollectionMember.student_id == display_student_id))
        return next((item for item in available if item.id == run_id), None)
    with session_scope() as session:
        candidate = selected_run(session, workflow, runs)
    if candidate is None:
        raise NotFound("grading_run")

    with session_scope() as session:
        # Match publication/deletion's G -> W -> A lock order. SQLite ignores
        # FOR UPDATE, so take its writer gate before reading mutable state.
        if session.bind.dialect.name == "sqlite":
            session.execute(update(GradingRunRecord).where(
                GradingRunRecord.id == candidate.id,
                GradingRunRecord.assignment_id == task_id,
                GradingRunRecord.teacher_id == owner_id,
            ).values(created_at=GradingRunRecord.created_at))
        target_run = session.scalar(select(GradingRunRecord).where(
            GradingRunRecord.id == candidate.id,
            GradingRunRecord.assignment_id == task_id,
            GradingRunRecord.teacher_id == owner_id,
        ).with_for_update())
        if target_run is None:
            raise NotFound("grading_run")
        workflow_row = workflow_repository.lock_workflow_revision(
            session, assignment_id=task_id, owner_id=owner_id, expected_revision=expected_revision,
        )
        workflow_repository._lock_live_assignment(
            session, assignment_id=task_id, owner_id=owner_id,
        )
        runs = session.scalars(select(GradingRunRecord).where(
            GradingRunRecord.assignment_id == task_id,
            GradingRunRecord.teacher_id == owner_id,
        ).order_by(GradingRunRecord.created_at)).all()
        current = selected_run(session, workflow_row, runs)
        if current is None or current.id != target_run.id:
            raise VersionConflict("workflow_revision_conflict")
        if workflow_row.active_job_id:
            raise InvalidTransition("The task is busy.", code="workflow_busy")
        if target_run.status not in {"completed", "partial_failed"}:
            raise InvalidTransition("run_not_reviewable")
        presentation = session.scalar(select(
            workflow_repository.AssignmentStudentPresentationRecord
        ).where(
            workflow_repository.AssignmentStudentPresentationRecord.assignment_id == task_id,
            workflow_repository.AssignmentStudentPresentationRecord.display_student_id == display_student_id,
            workflow_repository.AssignmentStudentPresentationRecord.is_active.is_(True),
        ))
        internal_id = presentation.student_id if presentation else display_student_id
        row = session.scalar(select(GradeResultRecord).where(
            GradeResultRecord.grading_run_id == target_run.id,
            GradeResultRecord.student_id == internal_id,
            GradeResultRecord.q_id == q_id,
        ))
        if row is None:
            rows = session.execute(select(
                GradeResultRecord.submission_revision_id, GradeResultRecord.question_id,
            ).where(GradeResultRecord.grading_run_id == target_run.id)).all()
            row = next((item for item in grading_repository._missing_result_records(session, target_run, rows)
                        if item.student_id == internal_id and item.q_id == q_id), None)
        if row is None:
            raise NotFound("grade_result")
        # Validate against this run's frozen maximum before cloning or filling
        # a missing result; every subsequent write shares this transaction.
        grading_repository._validate_review_score(teacher_score, row.ai_max_score)
        if target_run.released_at is not None:
            target_run = grading_repository._clone_released_run_for_review_in_session(session, target_run)
            row = session.scalar(select(GradeResultRecord).where(
                GradeResultRecord.grading_run_id == target_run.id,
                GradeResultRecord.student_id == internal_id,
                GradeResultRecord.q_id == q_id,
            ))
            if row is None:
                raise NotFound("grade_result")
            workflow_row.presentation_status = "graded"
            workflow_row.grading_job_id = target_run.id
            workflow_row.analysis_status = "not_generated"
            workflow_row.analysis_generated_at = None
            workflow_row.analysis_error_code = None
        if not row.id:
            row.id = grading_repository._new_result_id()
            session.add(row)
            session.flush()
        review = grading_repository._latest_reviews_by_result(session, [row.id]).get(row.id)
        previous = grading_repository._result_to_dto(row, review)
        unchanged = previous.effective_score == teacher_score and previous.effective_comment == teacher_comment
        if not unchanged or confirm:
            grading_repository._add_teacher_review_in_session(
                session, row.id, teacher_id=owner_id,
                new_score=teacher_score, new_comment=teacher_comment, confirm=confirm,
            )
        review = grading_repository._latest_reviews_by_result(session, [row.id]).get(row.id)
        correction = _serialize_correction(grading_repository._result_to_dto(row, review))
        workflow_row.workflow_revision += 1
        workflow_row.updated_at = time.time()
        session.flush()
        revision = workflow_row.workflow_revision
    return {
        "status": "ok", "unchanged": unchanged,
        "student_id": display_student_id, "q_id": q_id,
        "correction": correction,
        "workflow_revision": revision,
    }


def _correction_review_blocks_finalization(result) -> bool:
    """Provisional scores with incomplete evidence need a recorded teacher decision."""
    def valid_score(value):
        return (value is not None and math.isfinite(value)
                and 0 <= value <= result.ai_max_score)

    if result.result_status in education.NON_SCOREABLE_RESULT_STATUSES or not valid_score(result.effective_score):
        return True
    review = result.teacher_review or {}
    reason = result_score_review_reason(result)
    return bool(reason) and not teacher_resolved_review(
        reason, result.ai_score, review.get("new_score"), result.ai_max_score, review.get("confirmed"), result.ai_steps, saved=bool(review),
    )


def _available_artifact_manifests(*, task_id: str, owner_id: str) -> list:
    # Retired formats must not reappear in either current or historical reports.
    return [
        record for record in workflow_repository.list_artifact_manifests(task_id, owner_id=owner_id)
        if is_current_artifact_manifest(record.manifest)
    ]


def finalization(*, task_id: str, owner_id: str) -> dict:
    from backend.services import collection_reports
    workflow = workflow_repository.get_live_workflow(
        task_id, owner_id=owner_id
    )
    reports = _available_artifact_manifests(task_id=task_id, owner_id=owner_id)
    collection = collection_reports.status(task_id, owner_id, reports[0] if reports else None)
    runs = [] if collection else grading_repository.list_runs_for_assignment(task_id, actor_id=owner_id)
    run = _current_grading_run(workflow, runs)
    remaining = []
    required_review_count = 0
    confirmed_required_count = 0
    if run is not None:
        for result in grading_repository.list_results_for_run(run.id, include_missing=True):
            blocked = _correction_review_blocks_finalization(result)
            score_reason = result_score_review_reason(result)
            if blocked or result.ai_score is None or score_reason:
                required_review_count += 1
                review = result.teacher_review or {}
                if (
                    result.result_status
                    not in education.NON_SCOREABLE_RESULT_STATUSES
                    and review.get("confirmed") is True
                ):
                    confirmed_required_count += 1
            if blocked:
                presentation = workflow_repository.list_student_presentations(task_id).get(result.student_id)
                remaining.append({
                    "student_id": presentation.display_student_id if presentation else result.student_id,
                    "q_id": result.q_id,
                    "reasons": list(result.review_reasons or ([score_reason] if score_reason else [])),
                    "confirmed": False,
                })
    released = bool(run and run.released_at is not None)
    if collection:
        status = "graded" if collection["collection_ready_count"] else workflow.presentation_status
    else:
        status = "finalized" if released else _presentation_status(
            workflow,
            assignment_repository.get_questions_by_assignment(task_id),
            submission_repository.list_submissions(task_id, actor_id=owner_id),
            run,
        )
    has_analysis = any(record.result_version == workflow.analysis_result_version for record in reports)
    return {
        "task_id": task_id, "task_status": status,
        "workflow_revision": workflow.workflow_revision,
        "ready_for_confirmation": bool(run and run.status in {"completed", "partial_failed"} and not remaining),
        "required_review_count": required_review_count,
        "confirmed_required_count": confirmed_required_count,
        "remaining_review_count": len(remaining), "remaining_reviews": remaining,
        "final_result_version": max(workflow.final_result_version, 1 if released else 0),
        "final_result_updated_at": workflow.final_result_updated_at or (run.released_at if run else None),
        "final_result_dirty": _final_result_is_dirty(runs, run),
        "analysis_status": workflow.analysis_status if has_analysis else "not_generated",
        "analysis_result_version": workflow.analysis_result_version if has_analysis else None,
        "analysis_generated_at": workflow.analysis_generated_at if has_analysis else None,
        "analysis_error": workflow.analysis_error_code if has_analysis else None,
        "available_result_versions": len(reports),
        **(collection or {}),
        "source_cleanup": source_storage_repository.cleanup_summary(
            assignment_id=task_id, owner_id=owner_id
        ),
    }


def _run_snapshot_payload(*, task_id: str, owner_id: str, run_id: str) -> dict:
    run = grading_repository.get_run(run_id, actor_id=owner_id)
    if run.assignment_id != task_id:
        raise NotFound("grading_run")
    rows = grading_repository.list_results_for_run(run_id)
    frozen_setup = workflow_repository.get_run_setup(run_id)
    questions = grading_runs._questions_for_run(
        assignment_id=task_id, frozen_setup=frozen_setup,
    )
    match_problems = _answer_match_problems(questions)
    math_plans = _math_plans_for_projection(run_id, questions)

    presentations = workflow_repository.list_student_presentations(task_id)
    frozen_manifest = (frozen_setup.input_manifest if frozen_setup else {}) or {}
    frozen_presentations = {
        str(item.get("student_id")): item
        for item in frozen_manifest.get("student_presentations", [])
        if isinstance(item, dict) and item.get("student_id")
    }
    student_data: dict[str, dict] = {}
    internal_to_display: dict[str, str] = {}
    frozen_rows = grading_repository.list_frozen_submissions(run_id)
    revisions = [
        (
            frozen,
            submission_repository.get_revision(
                revision_id=frozen.id, actor_id=owner_id
            ),
        )
        for frozen in frozen_rows
    ]
    answer_ids = [answer.id for _, revision in revisions for answer in revision.answers]
    frozen_answer_statuses = frozen_manifest.get("answer_review_statuses")
    answer_statuses = (
        {
            str(answer_id): str(status)
            for answer_id, status in frozen_answer_statuses.items()
        }
        if isinstance(frozen_answer_statuses, dict)
        else workflow_repository.answer_review_statuses(answer_ids)
    )
    for frozen, revision in revisions:
        presentation = presentations.get(frozen.student_id)
        frozen_presentation = frozen_presentations.get(frozen.student_id)
        display_id = (
            str(frozen_presentation.get("display_student_id"))
            if frozen_presentation is not None
            else (
                presentation.display_student_id
                if presentation else frozen.student_id
            )
        )
        internal_to_display[frozen.student_id] = display_id
        student_data[display_id] = {
            "stu_id": display_id,
            "stu_name": (
                str(frozen_presentation.get("display_name"))
                if frozen_presentation is not None
                else (
                    presentation.display_name
                    if presentation else frozen.student_id
                )
            ),
            "stu_ans": _serialize_review_answers(revision.answers, answer_statuses,
                                                   match_problems=match_problems),
            "source_filename": (
                frozen_presentation.get("source_filename")
                if frozen_presentation is not None
                else (
                    presentation.source_filename
                    if presentation else revision.file_name
                )
            ),
            "identity_match_method": (
                frozen_presentation.get("identity_match_method")
                if frozen_presentation is not None
                else (
                    presentation.identity_match_method
                    if presentation else "filename"
                )
            ),
            "identity_status": (
                frozen_presentation.get("identity_status")
                if frozen_presentation is not None
                else (
                    presentation.identity_status
                    if presentation else "matched"
                )
            ),
        }

    grouped: dict[str, list] = defaultdict(list)
    for row in rows:
        grouped[row.student_id].append(row)
    rendered_results = []
    for internal_id, result_rows in grouped.items():
        display_id = internal_to_display.get(internal_id, internal_id)
        student = student_data.get(display_id, {})
        rendered_results.append({
            "student_id": display_id,
            "student_name": student.get("stu_name", display_id),
            "corrections": [_serialize_correction(row) for row in result_rows],
            "student_answers": student.get("stu_ans", []),
        })
    return {
        "results": rendered_results,
        "problem_data": {
            question.q_id: _serialize_problem(
                question, math_plan=math_plans.get(question.q_id),
                feedback_language=((frozen_setup.setup if frozen_setup else {}) or {}).get("feedback_language", "zh"),
            ) for question in questions
        },
        "student_data": student_data,
    }


def result_snapshot(
    *, task_id: str, owner_id: str, result_version: int = 1,
    grading_run_id: str | None = None,
) -> dict:
    runs = grading_repository.list_runs_for_assignment(task_id, actor_id=owner_id)
    workflow = workflow_repository.get_live_workflow(
        task_id, owner_id=owner_id
    )
    run = (
        next((item for item in runs if item.id == grading_run_id), None)
        if grading_run_id is not None
        else _current_grading_run(workflow, runs)
    )
    if run is None or run.status not in {"completed", "partial_failed"}:
        raise NotFound("grading_run")
    payload = _run_snapshot_payload(
        task_id=task_id, owner_id=owner_id, run_id=run.id
    )
    fingerprint = _hash_json(payload)
    return {
        "version": result_version, "fingerprint": fingerprint,
        "created_at": run.released_at or run.completed_at or run.created_at,
        "payload": payload,
    }


def generate_artifacts(
    *, task_id: str, owner_id: str, expected_revision: int
) -> dict:
    from backend.services import collection_reports
    created = collection_reports.generate(task_id, owner_id, expected_revision)
    if created is None:
        created = _generate_single_run(task_id, owner_id, expected_revision)
    return {
        "status": "ok" if created else "already_done",
        "unchanged": not created,
        **finalization(task_id=task_id, owner_id=owner_id),
        "artifacts": artifact_index(task_id=task_id, owner_id=owner_id),
    }


def _generate_single_run(task_id, owner_id, expected_revision):
    workflow = workflow_repository.get_live_workflow(task_id, owner_id=owner_id)
    runs = grading_repository.list_runs_for_assignment(task_id, actor_id=owner_id)
    run = _current_grading_run(workflow, runs)
    if run is None:
        raise NotFound("grading_run")

    def render_manifest(version: int, released_at: float, task_name: str) -> dict:
        # Called under the run/workflow locks before either snapshot or report
        # metadata is written. No provider calls, storage writes or mutations.
        snapshot = result_snapshot(
            task_id=task_id, owner_id=owner_id, result_version=version,
            grading_run_id=run.id,
        )
        snapshot["created_at"] = released_at
        return build_artifact_manifest(
            task_id=task_id, task_name=task_name, snapshot=snapshot,
            generated_at=time.time(),
        )

    _workflow, _record, created = workflow_repository.generate_result_artifacts_atomic(
        assignment_id=task_id, grading_run_id=run.id, owner_id=owner_id,
        expected_revision=expected_revision, render_manifest=render_manifest,
        artifact_schema_version=ARTIFACT_SCHEMA_VERSION,
    )
    return created


def artifact_index(*, task_id: str, owner_id: str) -> dict:
    workflow = workflow_repository.get_live_workflow(
        task_id, owner_id=owner_id
    )
    records = _available_artifact_manifests(task_id=task_id, owner_id=owner_id)
    if records and "collection_rows" in records[0].manifest:
        from backend.services import collection_reports
        final_result_dirty = collection_reports.status(task_id, owner_id, records[0])["final_result_dirty"]
    else:
        runs = grading_repository.list_runs_for_assignment(task_id, actor_id=owner_id)
        final_result_dirty = _final_result_is_dirty(runs, _current_grading_run(workflow, runs))
    current = max(workflow.final_result_version, 1 if records else 0)
    versions = [
        {
            "version": record.result_version,
            "current": record.result_version == current,
            "status": (
                "stale"
                if record.result_version == current
                and (workflow.analysis_status == "stale" or final_result_dirty)
                else (
                    "ready"
                    if record.result_version == current
                    else "historical"
                )
            ),
            "confirmed_at": record.manifest.get("confirmed_at"),
            "generated_at": record.generated_at,
            "bundle_filename": artifact_download_filename(record.manifest, "bundle"),
            "files": [
                {**item, "filename": artifact_download_filename(record.manifest, item["artifact_id"])}
                for item in record.manifest.get("files", [])
                if is_artifact_enabled(item.get("artifact_id", ""))
            ],
        }
        for record in records
    ]
    has_current = any(item["current"] for item in versions)
    if current > 0 and not has_current:
        versions.insert(0, {
            "version": current,
            "current": True,
            "status": "not_generated",
            "confirmed_at": workflow.final_result_updated_at,
            "generated_at": None,
            "files": [],
        })
    return {
        "task_id": task_id, "current_result_version": current,
        "analysis_status": (
            "stale" if any(item["current"] and item["status"] == "stale" for item in versions)
            else workflow.analysis_status if has_current else "not_generated"
        ),
        "analysis_result_version": workflow.analysis_result_version if has_current else None,
        "versions": versions,
    }


def delete_historical_artifact(*, task_id: str, owner_id: str, version: int) -> dict:
    workflow = workflow_repository.get_live_workflow(task_id, owner_id=owner_id)
    index = artifact_index(task_id=task_id, owner_id=owner_id)
    report = next((item for item in index["versions"] if item["version"] == version), None)
    if report is None or not report["files"]:
        raise NotFound("artifact_manifest")
    if report["current"] and report["status"] != "stale":
        raise InvalidTransition("Only historical reports can be deleted.")
    workflow_repository.delete_artifact_manifest_atomic(
        assignment_id=task_id, owner_id=owner_id, result_version=version,
        expected_revision=workflow.workflow_revision,
    )
    return artifact_index(task_id=task_id, owner_id=owner_id)


def artifact_bytes(
    *, task_id: str, owner_id: str, version: int, artifact_id: str
) -> tuple[bytes, str, str]:
    workflow_repository.get_live_workflow(task_id, owner_id=owner_id)
    record = workflow_repository.get_artifact_manifest(
        task_id, version, owner_id=owner_id
    )
    if not is_current_artifact_manifest(record.manifest) or not is_artifact_enabled(artifact_id):
        raise NotFound("artifact")
    if "collection_rows" in record.manifest:
        from backend.services import collection_reports
        snapshot = collection_reports.download(record)
    else:
        snapshot = result_snapshot(
            task_id=task_id, owner_id=owner_id, result_version=version,
            grading_run_id=record.grading_run_id,
        )
    if snapshot["fingerprint"] != record.result_fingerprint:
        raise VersionConflict("artifact_source_changed")
    task_name = str(record.manifest.get("task_name") or "")
    if not task_name:
        task_name = get_task(
            task_id=task_id, owner_id=owner_id, full=False
        )["name"]
    files = build_artifact_files(
        task_id=task_id, task_name=task_name, snapshot=snapshot,
        generated_at=record.generated_at,
        # Older reports counted grade rows. Reproduce their frozen bytes.
        legacy_response_count="response_count_basis" not in record.manifest,
    )
    expected_files = {
        str(item.get("artifact_id")): item
        for item in record.manifest.get("files", [])
        if isinstance(item, dict) and item.get("artifact_id")
    }
    if {item.artifact_id for item in files} != {
        key for key in expected_files if is_artifact_enabled(key)
    }:
        raise VersionConflict("artifact_renderer_changed")
    for item in files:
        expected = expected_files.get(item.artifact_id)
        # Download names are presentation; verify content/other metadata here,
        # and authenticate the original stored filename in the manifest below.
        if expected != {**item.metadata(), "filename": expected.get("filename")}:
            raise VersionConflict("artifact_renderer_changed")
    # Verify the original manifest, including paused exports' metadata, without
    # rendering their bytes. Every downloadable file is verified above.
    rebuilt_fingerprint = artifact_fingerprint(
        task_id=task_id,
        task_name=task_name,
        snapshot=snapshot,
        generated_at=record.generated_at,
        files=record.manifest.get("files", []),
    )
    if (
        rebuilt_fingerprint
        != record.manifest.get("artifact_fingerprint")
    ):
        raise VersionConflict("artifact_manifest_changed")
    if artifact_id == "bundle":
        return (
            build_artifact_bundle(files, record.manifest),
            "application/zip",
            artifact_download_filename(record.manifest, "bundle"),
        )
    artifact = next((item for item in files if item.artifact_id == artifact_id), None)
    if artifact is None:
        raise NotFound("artifact")
    return artifact.content, artifact.media_type, artifact.filename


def _get_task_tags(task_id: str, owner_id: str) -> list[str]:
    try:
        from backend.db import tag_repository
        return tag_repository.list_assignment_tag_ids(
            assignment_id=task_id, owner_id=owner_id
        )
    except (ImportError, AttributeError):
        return []


def _set_task_tags(task_id: str, owner_id: str, tag_ids: list[str]) -> None:
    try:
        from backend.db import tag_repository
        tag_repository.set_assignment_tags(
            assignment_id=task_id, owner_id=owner_id, tag_ids=tag_ids
        )
    except (ImportError, AttributeError):
        if tag_ids:
            raise ValidationError("tags_unavailable")
