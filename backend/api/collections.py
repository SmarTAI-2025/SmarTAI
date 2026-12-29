"""Publication of a prepared, reviewable task. No legacy enrollment routes."""
from __future__ import annotations

import secrets
import time

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Request, UploadFile
from sqlalchemy import select

from backend.api.errors import domain_error_response
from backend.auth import get_current_user, require_teacher
from backend.db import assignment_repository, workflow_repository as workflows
from backend.db.models import AssignmentQuestionRecord, CollectionMember, TaskCollection
from backend.db.session import session_scope
from backend.domain.errors import DomainError, InvalidTransition
from backend.llm.registry import get_scoped_expert_registry
from backend.services.linked_questions import has_started_answers, lock_question_group
from backend.services.roster_import import parse_email_roster
from backend.services.stage_provider_routing import resolve_stage_provider_route
from backend.services.task_facade import collection_fields
from backend.tools.submission_limits import SUBMISSION_ROSTER_MAX_BYTES

router = APIRouter(prefix="/tasks", tags=["collections"])


def protect_published_inputs(request: Request):
    """Teacher mutations on a published task are limited to grading reviews."""
    task_id = request.path_params.get("task_id")
    if not task_id or request.method in {"GET", "HEAD", "OPTIONS"}:
        return
    if request.scope["route"].name in {"update_correction_review", "generate_artifacts",
                                        "delete_artifact", "delete_task", "update_task"}:
        return
    with session_scope() as session:
        if session.get(TaskCollection, task_id):
            raise HTTPException(409, detail={"code": "collection_inputs_locked"})


def check_deadlines(soft_due, hard_due, late_factor):
    now = time.time()
    if (any(t is not None and (t % 60 or t <= now or t > 253402300740) for t in (soft_due, hard_due))
            or soft_due is not None and hard_due is not None and soft_due >= hard_due
            or soft_due is not None and (late_factor is None or not 0 <= late_factor <= 1)):
        raise HTTPException(422, detail={"code": "invalid_deadlines"})
    return now


def publish(task_id, owner_id, expected_revision, recognition_provider_id, emails,
            soft_due=None, hard_due=None, late_factor=None, show_prepared_rubric=False, show_rubric=False,
            *, allow_student_grading=False):
    now = check_deadlines(soft_due, hard_due, late_factor)
    from backend.services.task_facade import _question_review_blockers

    with session_scope() as session:
        workflow, _ = lock_question_group(session, task_id, owner_id)
        # Use the same workflow -> knowledge owner -> assignment order as grading.
        from backend.db.knowledge_storage_repository import lock_knowledge_owner_in_session
        lock_knowledge_owner_in_session(session, owner_id)
        assignment = workflows._lock_live_assignment(session, assignment_id=task_id, owner_id=owner_id)
        existing = session.get(TaskCollection, task_id)
        if existing:
            return collection_fields(existing)
        if (workflow.workflow_revision != expected_revision or workflow.active_job_id
                or workflow.active_operation or has_started_answers(session, workflow)):
            raise InvalidTransition(code="collection_unavailable")
        questions = [assignment_repository._question_to_dto(row) for row in session.scalars(
            select(AssignmentQuestionRecord).where(AssignmentQuestionRecord.assignment_id == task_id,
                                                   assignment_repository.active_question_clause()))]
        if not questions or _question_review_blockers(questions, require_prepared_tests=True):
            raise InvalidTransition(code="question_review_blocked")
        if not workflow.grading_setup:
            raise InvalidTransition(code="grading_setup_required")
        if workflow.question_group_id:
            session.get(workflows.PreparedQuestionGroup, workflow.question_group_id).locked = True
        else:
            group = workflows.PreparedQuestionGroup(id=secrets.token_hex(16), owner_id=owner_id, locked=True)
            session.add(group)
            workflow.question_group_id = group.id
        from backend.services.collection_basis import at_publication, freeze_shared_routes
        basis = at_publication(session, task_id, owner_id, workflow.grading_setup, questions)
        record = TaskCollection(assignment_id=task_id, published_at=now, grading_basis=basis,
            code="".join(secrets.choice("23456789ABCDEFGHJKLMNPQRSTUVWXYZ") for _ in range(12)),
            soft_due=soft_due, hard_due=hard_due, late_factor=late_factor if soft_due else 1,
            show_prepared_rubric=show_prepared_rubric, show_rubric=show_rubric, has_roster=bool(emails),
            allow_student_grading=allow_student_grading)
        session.add(record)
        workflow.submission_recognition_provider_id = recognition_provider_id
        workflow.workflow_revision += 1
        workflow.updated_at = now
        assignment.status = "published"
        assignment.published_at = now
        session.flush()
        freeze_shared_routes(session, task_id, workflow.grading_setup["selected_provider_ids"])
        session.add_all(CollectionMember(assignment_id=task_id, email=email, on_roster=True) for email in emails)
        return collection_fields(record)


@router.post("/{task_id}/collection")
def publish_collection(task_id: str, revision: int = Form(ge=0), recognition_provider_id: str = Form(max_length=240),
                       soft_due: int | None = Form(None), hard_due: int | None = Form(None),
                       late_factor: float | None = Form(None), roster: UploadFile | None = File(None),
                       show_prepared_rubric: bool = Form(False), show_rubric: bool = Form(False),
                       allow_student_grading: bool = Form(False),
                       current=Depends(require_teacher), registry=Depends(get_scoped_expert_registry)):
    from backend.api.tasks import _validate_grading_setup
    from backend.models import TaskGradingSetup
    try:
        workflow = workflows.get_live_workflow(task_id, owner_id=current.id)
        if not workflow.grading_setup:
            raise InvalidTransition(code="grading_setup_required")
        _validate_grading_setup(TaskGradingSetup.model_validate(workflow.grading_setup), registry, current.id)
        route = resolve_stage_provider_route(owner_id=current.id, registry=registry,
                                             requested_route_id=recognition_provider_id)
        emails = roster_emails(roster)
        return publish(task_id, current.id, revision, route.route_id, emails, soft_due, hard_due, late_factor,
                       show_prepared_rubric, show_rubric, allow_student_grading=allow_student_grading)
    except DomainError as exc:
        return domain_error_response(exc)

def _own_files(owner_id):
    from backend.db.models import StoredFileRecord as FileRow
    from backend.domain.source_storage import TASK_SOURCE_CLEANUP_KINDS

    return select(FileRow).where(FileRow.owner_id == owner_id, FileRow.source_quota_owner_id == owner_id,
        FileRow.kind.in_([*TASK_SOURCE_CLEANUP_KINDS, "student_original"]), FileRow.source_quota_bytes > 0,
        FileRow.availability_status == "available")


@router.get("/source-storage/originals")
def originals(current=Depends(get_current_user)):
    from backend.db.models import StoredFileRecord
    from backend.db.source_storage_repository import source_quota_usage

    with session_scope() as session:
        files = [{"id": row.id, "name": row.original_name, "bytes": row.source_quota_bytes,
                  "created_at": row.created_at} for row in session.scalars(
                      _own_files(current.id).order_by(StoredFileRecord.created_at.desc()))]
    return {"usage": source_quota_usage(current.id).as_dict(), "files": files}


@router.delete("/source-storage/originals/{file_id}")
def clean_original(file_id: str, current=Depends(get_current_user)):
    from backend.db.models import StoredFileRecord
    from backend.db.source_storage_repository import _lock_quota_owner
    from backend.storage import get_storage
    from backend.storage.base import StorageObjectNotFound

    storage = get_storage()
    with session_scope() as session:
        _lock_quota_owner(session, current.id)
        row = session.scalar(_own_files(current.id).where(StoredFileRecord.id == file_id).with_for_update())
        if row is None:
            raise HTTPException(404)
        if row.assignment_id:
            workflow = session.get(workflows.AssignmentWorkflowRecord, row.assignment_id)
            if workflow and workflow.active_operation:
                raise HTTPException(409, detail={"code": "workflow_busy"})
        if row.replacement_claim_group_id or row.replacement_group_id:
            raise HTTPException(409, detail={"code": "workflow_busy"})
        if row.kind == "student_original" and workflows.student_recognition_in_progress(session, current.id, file_id=row.id):
            raise HTTPException(409, detail={"code": "submission_in_progress"})
        try:
            storage.delete(row.storage_key)
            if storage.exists(row.storage_key):
                raise HTTPException(503)
        except StorageObjectNotFound:
            pass
        except OSError as exc:
            raise HTTPException(503, detail={"code": "source_storage_delete_failed"}) from exc
        row.availability_status = "unavailable"
        row.availability_reason = "missing"
        row.unavailable_at = time.time()
        row.lifecycle_revision += 1
    return {"status": "deleted"}


def roster_emails(roster):
    if not roster:
        return []
    body = roster.file.read(SUBMISSION_ROSTER_MAX_BYTES + 1)
    if len(body) > SUBMISSION_ROSTER_MAX_BYTES:
        raise HTTPException(413, detail={"code": "submission_roster_too_large"})
    return parse_email_roster(body, roster.filename or "")


@router.post("/{task_id}/collection/preview")
def preview(task_id: str, roster: UploadFile | None = File(None), soft_due: int | None = Form(None),
            hard_due: int | None = Form(None), late_factor: float | None = Form(None),
            current=Depends(require_teacher)):
    try:
        workflows.get_live_workflow(task_id, owner_id=current.id)
        check_deadlines(soft_due, hard_due, late_factor)
        return {"emails": roster_emails(roster)}
    except DomainError as exc:
        return domain_error_response(exc)


@router.get("/{task_id}/collection")
def overview(task_id: str, current=Depends(require_teacher)):
    from backend.services.collection_view import workspace
    try:
        return workspace(task_id, current.id)
    except DomainError as exc:
        return domain_error_response(exc)


@router.get("/{task_id}/collection/result/{result_id}/programming-cases")
def collection_programming_cases(task_id: str, result_id: str, current=Depends(require_teacher)):
    from backend.services.collection_view import review_cases
    try:
        return review_cases(task_id, current.id, result_id, student_id=None)
    except DomainError as exc:
        return domain_error_response(exc)


@router.post("/{task_id}/collection/grade")
def grade_remaining(task_id: str, revisions: dict[str, int], current=Depends(require_teacher)):
    return _grade_collection(task_id, revisions, current.id, retry_failed=False)


@router.post("/{task_id}/collection/retry")
def retry_failed_grading(task_id: str, revisions: dict[str, int], acknowledge_cost: bool = Body(),
                         current=Depends(require_teacher)):
    if not acknowledge_cost:
        return domain_error_response(InvalidTransition(code="retry_cost_confirmation_required"))
    return _grade_collection(task_id, revisions, current.id, retry_failed=True)


def _grade_collection(task_id, revisions, owner, *, retry_failed):
    from backend.api.student_work import start
    from backend.services.collection_view import workspace
    try:
        view = workspace(task_id, owner)
        queued, blocked = [], []
        for row in view["rows"]:
            sid = row["id"]
            if retry_failed:
                if sid not in revisions or row["grading"] not in {"failed", "partial_failed"}:
                    continue
            elif row["grading"] or not row["uploaded"]:
                continue
            # Only lock work the teacher actually saw when confirming the batch.
            if row["needs_confirmation"] or revisions.get(sid) != row["revision"] or row["recognition"] != "completed":
                blocked.append(sid)
                continue
            try:
                result = start(task_id, owner, sid, row["revision"], retry_failed=retry_failed)
                if result["status"] != "already_done":
                    queued.append(sid)
            except DomainError as exc:
                if exc.code in {"submission_recognition_blocked", "submission_not_ready", "stale_revision",
                                "answers_required", "grading_request_conflict"}:
                    blocked.append(sid)
                    continue
                raise
        return {"queued": queued, "blocked": blocked}
    except DomainError as exc:
        return domain_error_response(exc)


@router.post("/{task_id}/collection/{student_id}/review")
def allow_correction(task_id: str, student_id: str, until: int = Form(), revision: int = Form(),
                     current=Depends(require_teacher)):
    from backend.services.collection_view import failed_original, locked
    from backend.services.task_facade import grading_readiness
    try:
        if until % 60 or until <= time.time() or until > 253402300740:
            raise HTTPException(422, detail={"code": "invalid_deadlines"})
        readiness = grading_readiness(task_id=task_id, owner_id=current.id, collection_student=student_id)
        with session_scope() as session:
            workflows._lock_live_assignment(session, assignment_id=task_id, owner_id=current.id)
            member = session.scalar(select(CollectionMember).where(CollectionMember.assignment_id == task_id,
                CollectionMember.student_id == student_id).with_for_update())
            collection = session.get(TaskCollection, task_id)
            if not collection or not member or member.run_id or not locked(collection, member) or member.revision != revision:
                raise InvalidTransition(code="submission_locked")
            operation = session.get(workflows.WorkflowOperationRecord, member.recognition_id) if member.recognition_id else None
            if not (operation and operation.status == "completed"
                    and "submission_recognition_blocked" in readiness["blocking_issues"]
                    or failed_original(session, member)):
                raise InvalidTransition(code="no_required_review")
            member.review_until = until
            member.revision += 1
            return {"review_until": until}
    except DomainError as exc:
        return domain_error_response(exc)
