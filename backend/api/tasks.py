"""Figma task presentation façade backed by normalized repositories.

The public paths remain ``/tasks/*`` so the shipped UI does not change, while
``task_id`` maps directly to ``AssignmentRecord.id``.  No legacy TaskStore or
JobStore is imported here.
"""
from __future__ import annotations

from backend.agents.history_query_agent import interpret_history_query
from backend.progress.tracker import ProgressReporter
from backend.services.rubric_drafts import ProgrammingScoringPolicy

import asyncio
import hashlib
import json
import logging
import time
from typing import Any, Literal
from urllib.parse import quote

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from pydantic import BaseModel, Field, StrictInt, ValidationError as PydanticValidationError, model_validator

from backend.api.errors import domain_error_response
from backend.analytics.admin_usage import track_usage_event
from backend.auth import require_task_teacher as require_teacher
from backend.db import (
    assignment_repository,
    grading_repository,
    source_outcome_repository,
    source_storage_repository,
    workflow_repository,
)
from backend.domain.errors import DomainError, InvalidTransition, NotFound, ValidationError, VersionConflict
from backend.knowledge.service import ingest_document
from backend.llm.registry import (
    resolve_owner_default_provider,
    ExpertRegistry,
    get_scoped_expert_registry,
    resolve_owner_default_provider_id,
)
from backend.models import TaskGradingSetup, User
from backend.services import source_files as source_file_service
from backend.services import question_stem_save, task_facade
from backend.services.roster_import import parse_roster as _parse_roster
from backend.services.stage_provider_routing import (
    baidu_ocr_credential_id,
    list_stage_provider_options,
)
from backend.storage import get_storage
from backend.tools.file_processing import SUBMISSION_UPLOAD_MAX_BYTES, validate_submission_upload
from backend.services.task_history_progress import enrich_history_progress, progress_fields


router = APIRouter(prefix="/tasks", tags=["tasks"])
logger = logging.getLogger(__name__)


class CreateTaskRequest(BaseModel):
    question_source_task_id: str | None = Field(default=None, min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=200)
    semester_id: str | None = Field(default=None, max_length=64)
    course_id: str | None = Field(default=None, max_length=64)
    tag_ids: list[str] = Field(default_factory=list, max_length=30)


class TaskMetadataSnapshot(BaseModel):
    name: str = Field(max_length=200)
    semester_id: str | None = Field(max_length=64)
    course_id: str | None = Field(max_length=64)
    tag_ids: list[str] = Field(max_length=30)


class UpdateTaskRequest(BaseModel):
    expected_metadata: TaskMetadataSnapshot
    name: str | None = Field(default=None, max_length=200)
    semester_id: str | None = Field(default=None, max_length=64)
    course_id: str | None = Field(default=None, max_length=64)
    tag_ids: list[str] | None = Field(default=None, max_length=30)


class InterpretTaskQueryRequest(BaseModel):
    query: str = Field(min_length=1, max_length=500)


class GradeRequest(BaseModel):
    retry_scope: Literal["full_batch", "failed_only"] = "full_batch"
    retry_provider_id: str | None = Field(default=None, min_length=1, max_length=240)
    language: str = "en"
    multi_sample_n: int | None = Field(default=None, ge=1, le=10)
    expected_workflow_revision: int = Field(ge=0)
    request_id: str | None = Field(default=None, min_length=1, max_length=160, pattern=r"^[A-Za-z0-9_-]+$")


class RetrySubmissionRecognitionRequest(BaseModel):
    recognition_provider_id: str | None = Field(default=None, max_length=240)
    expected_workflow_revision: int = Field(ge=0)
    acknowledge_possible_duplicate_call: bool = Field(default=False, strict=True)


class ManualSubmissionRecognitionRequest(BaseModel):
    model_config = {"extra": "forbid"}
    expected_workflow_revision: int = Field(ge=0)
    student_count: int | None = Field(default=None, ge=1, le=500, strict=True)


class UpdateGradingSetupRequest(BaseModel):
    expected_workflow_revision: int = Field(ge=0)
    grading_setup: dict[str, Any]


class ReviewRowMutationRequest(BaseModel):
    model_config = {"extra": "forbid"}
    expected_workflow_revision: int = Field(ge=0)


class InitializeContentLanguageRequest(BaseModel):
    language: Literal["zh", "en"]


class UpdateProblemRequest(BaseModel):
    model_config = {"extra": "forbid"}
    expected_workflow_revision: int | None = Field(default=None, ge=0)
    number: str | None = Field(default=None, min_length=1, max_length=64)
    type: str | None = Field(default=None, min_length=1, max_length=64)
    stem: str | None = None
    criterion: str | None = None
    programming_scoring: ProgrammingScoringPolicy | None = None
    alternative_rule_edits: dict[str, str] = Field(default_factory=dict, max_length=100)
    max_score: float | None = Field(
        default=None,
        gt=0,
        le=10_000,
        allow_inf_nan=False,
    )
    reference_answer: str | None = None
    solution_code: str | None = None
    test_cases: list[dict] | None = None
    test_case_origins: list[StrictInt | None] | None = Field(default=None, max_length=50)
    review_status: Literal["needs_review", "edited", "confirmed"] | None = None
    review_fields: list[Literal["stem", "answer", "rubric", "programming_tests", "source", "max_score"]] | None = None

    @model_validator(mode="after")
    def bind_test_case_origins(self):
        if self.test_case_origins is not None and (self.test_cases is None or self.expected_workflow_revision is None):
            raise ValueError("Test case row origins require the test cases and their workflow revision.")
        return self


class SaveQuestionStemRequest(BaseModel):
    model_config = {"extra": "forbid"}
    stem: str = Field(min_length=1, max_length=200_000)
    expected_workflow_revision: int = Field(ge=0)
    retry_of: str | None = Field(default=None, max_length=64)


class SaveQuestionMaterialRequest(BaseModel):
    model_config = {"extra": "forbid"}
    field: Literal["type", "reference_answer", "solution_code"]
    value: str = Field(max_length=200_000)
    expected_workflow_revision: int = Field(ge=0)
    retry_of: str | None = Field(default=None, max_length=64)


class UpdateStudentAnswerRequest(BaseModel):
    expected_workflow_revision: int | None = Field(default=None, ge=0)
    answer_id: str | None = Field(default=None, min_length=1, max_length=64)
    target_q_id: str | None = Field(default=None, min_length=1, max_length=64)
    content: str | None = None
    flag: list[str] | None = None
    review_status: Literal["pending", "confirmed"] | None = None


class UpdateStudentIdentityRequest(BaseModel):
    expected_workflow_revision: int = Field(ge=0)
    student_id: str = Field(min_length=1, max_length=160)
    student_name: str = Field(min_length=1, max_length=160)


class UpdateCorrectionReviewRequest(BaseModel):
    expected_workflow_revision: int = Field(ge=0)
    teacher_score: float = Field(ge=0, allow_inf_nan=False)
    teacher_comment: str = Field(default="", max_length=4000)
    confirm: bool = False


class GenerateResultArtifactsRequest(BaseModel):
    expected_workflow_revision: int = Field(ge=0)


def _domain(call):
    try:
        return call()
    except DomainError as exc:
        return domain_error_response(exc)


@router.post("/")
def create_task(
    request: CreateTaskRequest,
    current: User = Depends(require_teacher),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    body = request.model_dump(exclude={"question_source_task_id"} if request.question_source_task_id is None else set())
    key = idempotency_key or f"legacy-{hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()}"
    try:
        if request.question_source_task_id and (current.auth_scope != "user" or current.id.startswith("demo_")):
            raise NotFound("prepared_question_source")
        result = task_facade.create_task(
            owner_id=current.id, name=request.name, semester_id=request.semester_id,
            course_id=request.course_id, tag_ids=request.tag_ids,
            idempotency_key=key, question_source_task_id=request.question_source_task_id,
        )
    except DomainError as exc:
        return domain_error_response(exc)
    track_usage_event(event_name="task_created", user_id=current.id, role=current.role)
    return result


@router.get("/prepared-question-sources")
def prepared_question_sources(current: User = Depends(require_teacher)):
    from backend.services.linked_questions import list_prepared_tasks
    return list_prepared_tasks(current.id) if current.auth_scope == "user" and not current.id.startswith("demo_") else []


@router.get("/")
async def list_tasks(
    page: int | None = Query(default=None, ge=1),
    page_size: int | None = Query(default=None, ge=1, le=100),
    q: str | None = Query(default=None, max_length=200),
    semester_id: str | None = Query(default=None, max_length=64),
    course_id: str | None = Query(default=None, max_length=64),
    tag_ids: str | None = None,
    statuses: str | None = None,
    unfinished: bool | None = None,
    needs_attention: bool | None = None,
    sort: str = "updated_desc",
    current: User = Depends(require_teacher),
):
    try:
        task_map = await asyncio.to_thread(task_facade.list_tasks, owner_id=current.id)
    except DomainError as exc:
        return domain_error_response(exc)
    # The dashboard contract is a mapping. Supplying page/page_size selects the
    # history contract without changing the path used by the Figma client.
    if page is None and page_size is None and not any(
        [q, semester_id, course_id, tag_ids, statuses, unfinished, needs_attention]
    ):
        return task_map
    items = list(task_map.values())
    selected_tags = {item for item in (tag_ids or "").split(",") if item}
    selected_statuses = {item for item in (statuses or "").split(",") if item}
    if q:
        needle = q.casefold().strip()
        items = [item for item in items if needle in item["name"].casefold()]
    if semester_id:
        items = [item for item in items if item.get("semester_id") == semester_id]
    if course_id:
        items = [item for item in items if item.get("course_id") == course_id]
    if selected_tags:
        items = [item for item in items if selected_tags.issubset(set(item.get("tag_ids") or []))]
    if selected_statuses:
        items = [item for item in items if item.get("status") in selected_statuses]
    if unfinished:
        items = [item for item in items if item.get("status") not in {"finalized"}]
    if needs_attention is not None:
        items = [item for item in items if bool(item.get("needs_attention")) == needs_attention]
    items = _sort_tasks(await enrich_history_progress(items, owner_id=current.id), sort)
    current_page = page or 1
    size = page_size or 25
    start = (current_page - 1) * size
    return {
        "items": items[start:start + size], "total": len(items),
        "page": current_page, "page_size": size,
        "available_facets": await asyncio.to_thread(_history_facets, list(task_map.values()), current.id),
    }


def _sort_tasks(items: list[dict], sort: str) -> list[dict]:
    if sort in {"progress_asc", "progress_desc", "eta_asc", "eta_desc"}:
        field = "progress_percent" if sort.startswith("progress") else "eta_seconds"
        known = [item for item in items if item.get(field) is not None]
        unknown = [item for item in items if item.get(field) is None]
        return sorted(known, key=lambda item: item[field], reverse=sort.endswith("_desc")) + unknown
    reverse = sort in {"updated_desc", "created_desc", "name_desc", "attention_first", "stage_desc"}
    if sort.startswith("created"):
        key = lambda item: item.get("created_at") or 0
    elif sort.startswith("name"):
        key = lambda item: item.get("name", "").casefold()
    elif sort == "attention_first":
        key = lambda item: (bool(item.get("needs_attention")), item.get("updated_at") or 0)
    elif sort.startswith("stage"):
        order = {name: index for index, name in enumerate([
            "draft", "extracting_problems", "problems_paused", "problems_ready", "parsing_submissions",
            "submissions_paused", "submissions_ready", "grading_setup", "grading", "grading_paused", "graded", "finalized", "error",
        ])}
        key = lambda item: order.get(item.get("status"), 99)
    else:
        key = lambda item: item.get("updated_at") or 0
    return sorted(items, key=key, reverse=reverse)


def _history_facets(items: list[dict], owner_id: str) -> dict:
    from backend.services.courses import list_courses_for

    statuses: dict[str, int] = {}
    for item in items:
        statuses[item["status"]] = statuses.get(item["status"], 0) + 1
    courses = [course for course in list_courses_for(owner_id, "teacher") if course.code != task_facade.SYSTEM_COURSE_CODE]
    try:
        from backend.db import tag_repository
        tags = tag_repository.list_tags(owner_id=owner_id)
        rendered_tags = [tag_repository.serialize_tag(tag, usage_count=tag_repository.usage_count(tag.id)) for tag in tags]
    except (ImportError, AttributeError):
        rendered_tags = []
    return {
        "semesters": sorted({item["semester_id"] for item in items if item.get("semester_id")}),
        "courses": [{"id": course.id, "name": course.name, "code": course.code} for course in courses],
        "tags": rendered_tags, "statuses": statuses,
    }


@router.post("/query/interpret")
async def interpret_task_query(
    request: InterpretTaskQueryRequest,
    current: User = Depends(require_teacher),
    registry: ExpertRegistry = Depends(get_scoped_expert_registry),
):
    """Use bounded semantic routing after owner-scoped deterministic filters."""
    try:
        task_map = task_facade.list_tasks(owner_id=current.id)
        facets = _history_facets(list(task_map.values()), current.id)
    except DomainError as exc:
        return domain_error_response(exc)
    query_id = f"query_{hashlib.sha256(request.query.encode()).hexdigest()[:12]}"
    result = await interpret_history_query(
        request.query,
        semesters=facets["semesters"],
        courses=facets["courses"],
        tags=[{"id": tag["id"], "name": tag["name"]} for tag in facets["tags"]],
        provider=resolve_owner_default_provider(current.id, registry),
        reporter=ProgressReporter(query_id),
        owner_id=current.id,
    )
    return {
        **result,
        "query_id": query_id,
    }


@router.get("/source-storage/usage")
def get_source_storage_usage(current: User = Depends(require_teacher)):
    usage = source_storage_repository.source_quota_usage(current.id)
    return {
        **usage.as_dict(),
        "scope": "task_originals",
        "knowledge_storage_included": False,
    }


@router.get("/{task_id}")
def get_task(task_id: str, current: User = Depends(require_teacher)):
    return _domain(lambda: task_facade.get_task(task_id=task_id, owner_id=current.id))


class BandBaseScoreRequest(BaseModel):
    base_score: float = Field(gt=0, le=1000)


def _check_band_base_score_access(task_id: str, current: User) -> None:
    from backend.services.band_deduction import can_manage_base_score

    assignment = assignment_repository.get_assignment_unscoped(task_id)
    if not can_manage_base_score(
        user_id=current.id,
        user_role=getattr(current, "role", ""),
        assignment_owner_id=assignment.teacher_id,
        assignment_teacher_id=assignment.teacher_id,
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="No permission to manage band base score")


@router.get("/{task_id}/band-base-score")
def get_band_base_score(task_id: str, current: User = Depends(require_teacher)):
    from backend.services.band_deduction import get_band_state

    try:
        _check_band_base_score_access(task_id, current)
        return get_band_state(task_id)
    except DomainError as exc:
        return domain_error_response(exc)


@router.put("/{task_id}/band-base-score")
async def update_band_base_score(
    task_id: str,
    payload: BandBaseScoreRequest,
    current: User = Depends(require_teacher),
):
    from starlette.concurrency import run_in_threadpool
    from backend.services.band_deduction import adjust_base_score

    if getattr(current, "is_read_only", False):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Read-only account")
    try:
        _check_band_base_score_access(task_id, current)
        return await run_in_threadpool(
            adjust_base_score,
            assignment_id=task_id,
            new_base_score=payload.base_score,
            actor_id=current.id,
        )
    except DomainError as exc:
        return domain_error_response(exc)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get("/{task_id}/source-files")
def get_source_files(
    task_id: str,
    current: User = Depends(require_teacher),
):
    try:
        return source_file_service.describe_source_files(
            task_id=task_id,
            owner_id=current.id,
            storage=get_storage(),
        )
    except DomainError as exc:
        return domain_error_response(exc)


@router.get("/{task_id}/source-files/{file_id}/content")
def get_source_file_content(
    task_id: str,
    file_id: str,
    current: User = Depends(require_teacher),
    as_text: bool = False,
):
    try:
        source = source_file_service.read_source_file_content(
            task_id=task_id,
            file_id=file_id,
            owner_id=current.id,
            storage=get_storage(),
            as_text=as_text,
        )
    except DomainError as exc:
        return domain_error_response(exc)
    disposition = "attachment" if source.mime_type == "application/octet-stream" else "inline"
    return Response(
        content=source.content,
        headers={
            "Content-Type": source.mime_type,
            "Content-Disposition": (
                f"{disposition}; filename*=UTF-8''"
                f"{quote(source.display_name, safe='')}"
            ),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
            "Content-Length": str(len(source.content)),
        },
    )


@router.put("/{task_id}")
def update_task(task_id: str, request: UpdateTaskRequest, current: User = Depends(require_teacher)):
    body = request.model_dump(exclude_unset=True)
    return _domain(lambda: task_facade.update_task(
        task_id=task_id, owner_id=current.id,
        name=body.get("name"),
        semester_id=body["semester_id"] if "semester_id" in body else ...,
        course_id=body["course_id"] if "course_id" in body else ...,
        tag_ids=body.get("tag_ids") if "tag_ids" in body else None,
        expected_metadata=body["expected_metadata"],
    ))


@router.delete("/{task_id}", status_code=status.HTTP_202_ACCEPTED)
def delete_task(task_id: str, current: User = Depends(require_teacher)):
    try:
        return task_facade.delete_task(task_id=task_id, owner_id=current.id)
    except DomainError as exc:
        return domain_error_response(exc)


@router.post("/{task_id}/extract_problems")
async def extract_problems_endpoint(
    task_id: str,
    background_tasks: BackgroundTasks,
    file: UploadFile | None = File(default=None),
    source_token: str | None = Form(default=None),
    confirmed_candidate_ids: str = Form(default="[]"),
    replace_confirmed: bool = Form(default=False),
    current: User = Depends(require_teacher),
    registry: ExpertRegistry = Depends(get_scoped_expert_registry),
):
    try:
        selected_candidates = json.loads(confirmed_candidate_ids)
        if not isinstance(selected_candidates, list) or not all(
            isinstance(item, str) for item in selected_candidates
        ):
            raise ValueError
    except (json.JSONDecodeError, ValueError):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "invalid_confirmed_candidate_ids"},
        )
    if source_token and file is None:
        return await _extract_from_source_token(
            task_id, source_token, selected_candidates, replace_confirmed,
            current, registry, background_tasks,
        )
    if file is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail={"code": "source_required"})
    # Keep legacy format compatibility while sharing the preparation byte limit.
    from backend.api.task_preparation import MAX_SOURCE_BYTES

    from backend.services.upload_contract import question_source_limit
    max_bytes = question_source_limit(current.id, MAX_SOURCE_BYTES)
    content = await file.read(max_bytes + 1)
    if not content:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail={"code": "source_empty"})
    if len(content) > max_bytes:
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail={"code": "source_too_large", "max_bytes": max_bytes},
        )
    try:
        queued = task_facade.queue_task_problem_extraction(
            task_id=task_id, owner_id=current.id,
            filename=file.filename or "problems", content=content,
            content_type=file.content_type, registry=registry,
            replace_confirmed=replace_confirmed,
        )
        return queued
    except DomainError as exc:
        return domain_error_response(exc)


@router.post("/{task_id}/parse_submissions")
async def parse_submissions_endpoint(
    task_id: str,
    background_tasks: BackgroundTasks,
    file: UploadFile | None = File(default=None),
    identity_mode: str = Form(default="filename"),
    roster_file: UploadFile | None = File(default=None),
    recognition_provider_id: str | None = Form(default=None),
    replace_confirmed: bool = Form(default=False),
    stored_file_id: str | None = Form(default=None),
    reuse_input_from_job_id: str | None = Form(default=None),
    reuse_roster_from_job_id: str | None = Form(default=None),
    expected_workflow_revision: int | None = Form(default=None),
    acknowledge_possible_duplicate_call: bool = Form(default=False),
    current: User = Depends(require_teacher),
    registry: ExpertRegistry = Depends(get_scoped_expert_registry),
    upload_id: str | None = Form(default=None, pattern=r"^[0-9a-f]{32}$"),
):
    # Form defaults are Param objects in direct Python calls used by workers/tests.
    upload_id = upload_id if isinstance(upload_id, str) else None
    stored_file_id = stored_file_id if isinstance(stored_file_id, str) else None
    reuse_input_from_job_id = reuse_input_from_job_id if isinstance(reuse_input_from_job_id, str) else None
    reuse_roster_from_job_id = reuse_roster_from_job_id if isinstance(reuse_roster_from_job_id, str) else None
    expected_workflow_revision = expected_workflow_revision if isinstance(expected_workflow_revision, int) else None
    if upload_id and (expected_workflow_revision is None or (file is None and roster_file is None)):
        raise HTTPException(422, detail={"code": "invalid_submission_upload"})
    acknowledge_possible_duplicate_call = acknowledge_possible_duplicate_call is True
    restart_origin = saved_zip_job_id = None
    from backend.services.workflow_inputs import load_submission_input, load_saved_roster, submission_inputs
    from contextlib import ExitStack
    from backend.services.class_zip_capacity import check_stored_read, large_zip_slot
    from backend.services.upload_contract import submission_upload_limit
    class_zip = getattr(current, "auth_scope", None) == "user" and not current.id.startswith("demo_")
    from backend.tools.submission_limits import SUBMISSION_ROSTER_MAX_BYTES, demo_submission
    maximum = submission_upload_limit(getattr(file, "filename", "") or "", class_zip,
                                      SUBMISSION_UPLOAD_MAX_BYTES, owner_id=current.id)
    with ExitStack() as resources:
        # Bound a new upload before looking up or publishing any workflow state.
        if file is not None and stored_file_id is None:
            size = file.size or 0
            if size > maximum:
                raise HTTPException(413, detail={"code": "submission_source_too_large", "max_bytes": maximum})
            if size > SUBMISSION_UPLOAD_MAX_BYTES:
                try:
                    resources.enter_context(large_zip_slot(new_upload=True))
                    check_stored_read(size, new_upload=True)
                except DomainError as exc:
                    return domain_error_response(exc)
            body = await file.read(maximum + 1)
            if len(body) > maximum:
                raise HTTPException(
                    status.HTTP_413_CONTENT_TOO_LARGE,
                    detail={"code": "submission_source_too_large", "max_bytes": maximum},
                )
            filename, content_type = file.filename or "submissions", file.content_type
        try:
            workflow = workflow_repository.get_live_workflow(task_id, owner_id=current.id)
            if expected_workflow_revision is not None and workflow.workflow_revision != expected_workflow_revision:
                raise VersionConflict("The task changed before submission.", code="stale_revision")
            if sum(source is not None for source in (file, stored_file_id, reuse_input_from_job_id)) != 1:
                raise ValidationError("Choose exactly one submission source.", code="exactly_one_source_required")
            if reuse_input_from_job_id is not None:
                # Recover only the original upload. The current form owns all settings,
                # and the normal queue path creates a fresh recognition round.
                saved = submission_inputs(task_id=task_id, owner_id=current.id)["input"]
                if not saved or saved["job_id"] != reuse_input_from_job_id or not saved["available"]:
                    raise NotFound("submission_source")
                stored_file_id = saved["stored_file_id"]
            if stored_file_id is not None:
                if expected_workflow_revision is None:
                    raise ValidationError("Confirm the current task revision.", code="stale_revision")
                if workflow.parse_job_id:
                    original = workflow_repository.get_operation(workflow.parse_job_id, owner_id=current.id)
                    if (original.assignment_id == task_id and original.operation_type == "submission_recognition"
                            and original.status in {"error", "done"}
                            and (original.payload or {}).get("input_file_id") == stored_file_id):
                        task_facade.require_submission_retryable_sources(operation=original, owner_id=current.id)
                    if (original.assignment_id == task_id and original.status in {"error", "done"}
                            and (original.payload or {}).get("class_zip")
                            and original.payload.get("input_file_id") == stored_file_id):
                        # The settings form starts a whole batch, even with
                        # unchanged settings. Only /retry inherits answers.
                        saved_zip_job_id = original.id
                if saved_zip_job_id:
                    from backend.db import file_repository
                    stored = file_repository.get_file(file_id=stored_file_id, owner_id=current.id)
                    if not stored or stored.assignment_id != task_id:
                        raise InvalidTransition(code="submission_retry_source_unavailable")
                    body = None
                else:
                    stored, body = load_submission_input(task_id=task_id, owner_id=current.id, stored_file_id=stored_file_id, class_zip=class_zip)
                maximum = submission_upload_limit(stored.original_name, class_zip, SUBMISSION_UPLOAD_MAX_BYTES, owner_id=current.id)
                filename, content_type = stored.original_name, stored.content_type
            if workflow.last_failed_job_id == workflow.parse_job_id and workflow.parse_job_id:
                failed = workflow_repository.get_operation(workflow.parse_job_id, owner_id=current.id)
                task_facade.require_current_submission_pipeline(failed.payload)
                if (failed.error_code == "provider_submit_uncertain" or (failed.checkpoint or {}).get("ocr_inflight_source_id")
                        or (failed.checkpoint or {}).get("structure_inflight")):
                    restart_origin = f"{failed.id}:{failed.attempt}"
                elif failed.error_code == "operation_cancelled" and acknowledge_possible_duplicate_call:
                    # A stopped vision call keeps its pending marker in the child
                    # recognition run, rather than the legacy parent OCR checkpoint.
                    restart_origin = f"{failed.id}:{failed.attempt}"
        except DomainError as exc:
            return domain_error_response(exc)
        if body is not None and len(body) > maximum:
            raise HTTPException(
                status.HTTP_413_CONTENT_TOO_LARGE,
                detail={"code": "submission_source_too_large"},
            )
        if body is not None:
            await validate_submission_upload(body, filename, content_type)
        roster_entries: list[dict[str, str]] = []
        roster_name = None
        try:
            if roster_file is not None:
                roster_name = roster_file.filename or "roster.csv"
                roster_limit = SUBMISSION_UPLOAD_MAX_BYTES if demo_submission(current.id) else SUBMISSION_ROSTER_MAX_BYTES
                roster_body = await roster_file.read(roster_limit + 1)
                if len(roster_body) > roster_limit:
                    raise ValidationError(code="submission_roster_too_large", status_code=413,
                                          details={"max_bytes": roster_limit})
                roster_entries = _parse_roster(roster_body, filename=roster_name)
            if roster_file is None and reuse_roster_from_job_id and identity_mode == "roster":
                roster_entries, roster_name = load_saved_roster(task_id=task_id, owner_id=current.id, job_id=reuse_roster_from_job_id)
            queued = task_facade.queue_task_submission_parsing(
                task_id=task_id, owner_id=current.id,
                filename=filename, content=body,
                content_type=content_type, registry=registry,
                identity_mode=identity_mode, roster_entries=roster_entries,
                roster_name=roster_name,
                upload_id=upload_id if class_zip else None,
                recognition_provider_id=recognition_provider_id,
                replace_confirmed=replace_confirmed,
                expected_workflow_revision=expected_workflow_revision,
                acknowledged_restart_from=restart_origin,
                saved_zip_job_id=saved_zip_job_id,
                large_zip_pdfs=class_zip and filename.lower().endswith(".zip"),
            )
            if upload_id and class_zip and queued["status"] != "started":
                # An identical request can still be staging files or belong to
                # another tab. Only a published attempt can confirm receipt.
                saved = submission_inputs(task_id=task_id, owner_id=current.id)["input"]
                receipt = (saved or {}).get("upload_receipt", {})
                if (receipt.get("id") != upload_id or receipt.get("revision") != expected_workflow_revision
                        or saved["job_id"] != queued["job_id"]):
                    raise VersionConflict("Upload not confirmed.", code="stale_revision")
            return queued
        except DomainError as exc:
            return domain_error_response(exc)


class StopTaskRunRequest(BaseModel):
    job_id: str = Field(min_length=1, max_length=128)
    expected_workflow_revision: int = Field(ge=0)


class ContinueTaskRunRequest(StopTaskRunRequest):
    manual: bool = False


@router.post("/{task_id}/continue")
async def continue_stopped_auxiliary_task(task_id: str, request: ContinueTaskRunRequest, current: User = Depends(require_teacher)):
    from backend.services.task_execution import continue_auxiliary_run, continue_manual_grading
    from backend.progress.tracker import remove_reporter
    try:
        result = await asyncio.to_thread(continue_manual_grading if request.manual else continue_auxiliary_run, task_id=task_id, owner_id=current.id,
                                        job_id=request.job_id, expected_revision=request.expected_workflow_revision)
        if result["status"] == "started":
            remove_reporter(request.job_id)
        return result
    except DomainError as exc:
        return domain_error_response(exc)


@router.post("/{task_id}/stop")
async def stop_task_run(task_id: str, request: StopTaskRunRequest, current: User = Depends(require_teacher)):
    from backend.services.task_execution import stop_task_run as stop
    from backend.services.execution_control import cancel_local
    try:
        result = await asyncio.to_thread(stop, task_id=task_id, owner_id=current.id,
            job_id=request.job_id, expected_revision=request.expected_workflow_revision)
    except DomainError as exc:
        return domain_error_response(exc)
    if result["status"] == "stopped":
        cancel_local(request.job_id)
    return result


@router.get("/{task_id}/submission-recognition/input")
def get_submission_recognition_input(task_id: str, current: User = Depends(require_teacher)):
    from backend.services.workflow_inputs import submission_inputs
    try:
        return submission_inputs(task_id=task_id, owner_id=current.id)
    except DomainError as exc:
        return domain_error_response(exc)


@router.post("/{task_id}/submission-recognition/{job_id}/retry")
async def retry_submission_recognition_endpoint(
    task_id: str,
    job_id: str,
    request: RetrySubmissionRecognitionRequest,
    background_tasks: BackgroundTasks,
    current: User = Depends(require_teacher),
    registry: ExpertRegistry = Depends(get_scoped_expert_registry),
):
    """Retry a failed recognition job from its durable original upload."""
    return await _retry_submission_recognition(task_id, job_id, request, background_tasks, current, registry)


async def _retry_submission_recognition(task_id, job_id, request, background_tasks, current, registry, *, automatic=False):
    try:
        workflow = workflow_repository.get_live_workflow(
            task_id, owner_id=current.id
        )
        if workflow.workflow_revision != request.expected_workflow_revision:
            raise ValidationError(
                "The task changed before recognition retry.",
                code="stale_revision",
            )
        failed = workflow_repository.get_operation(job_id, owner_id=current.id)
        if failed.assignment_id != task_id or failed.operation_type != "submission_recognition":
            raise NotFound("submission_recognition")
        task_facade.require_current_submission_pipeline(failed.payload)
        summary = source_outcome_repository.summarize_sources(operation_id=job_id, owner_id=current.id, attempt=failed.attempt)
        legacy_partial = workflow.parse_job_id == job_id and bool(summary.failed_count)
        if workflow.last_failed_job_id != job_id and not legacy_partial:
            raise InvalidTransition("Only the latest failed input can be retried.", code="submission_retry_not_available")
        uncertain = failed.error_code == "provider_submit_uncertain" or bool(
            (failed.checkpoint or {}).get("ocr_inflight_source_id") or (failed.checkpoint or {}).get("structure_inflight"))
        retry = task_facade.load_submission_retry_upload(
            task_id=task_id,
            owner_id=current.id,
            job_id=job_id,
        )
        if retry["content"] is not None:
            await validate_submission_upload(retry["content"], retry["filename"], retry["content_type"])
        queued = task_facade.queue_task_submission_parsing(
            task_id=task_id,
            owner_id=current.id,
            filename=retry["filename"],
            content=retry["content"],
            content_type=retry["content_type"],
            registry=registry,
            identity_mode=retry["identity_mode"],
            roster_entries=retry["roster_entries"],
            roster_name=retry["roster_name"],
            recognition_provider_id=request.recognition_provider_id,
            replace_confirmed=retry["replace_confirmed"] or legacy_partial,
            retry_from=retry["retry_from"],
            large_zip_pdfs=bool((failed.payload or {}).get("large_zip_pdfs")),
            automatic_recovery_attempt=(failed.payload or {}).get("automatic_recovery_attempt", 0) + 1 if automatic else 0,
            acknowledged_restart_from=(f"{failed.id}:{failed.attempt}" if uncertain or
                (failed.error_code == "operation_cancelled" and request.acknowledge_possible_duplicate_call) else None),
            expected_workflow_revision=request.expected_workflow_revision,
        )
        # Submission recognition is owned exclusively by the durable workflow
        # worker.  A retry only republishes the persisted operation; running it
        # in request memory as well would bypass the lease fence and could race
        # a fresh worker with a stale provider selection.
        queued.pop("_job_attempt", None)
        queued.pop("_recognition_provider_id", None)
        return {**queued, "reused_original_upload": True}
    except DomainError as exc:
        return domain_error_response(exc)


@router.post("/{task_id}/submission-recognition/{job_id}/manual-review")
async def manually_complete_submission_recognition(
    task_id: str, job_id: str, request: ManualSubmissionRecognitionRequest,
    current: User = Depends(require_teacher),
):
    from backend.services.submission_manual_review import continue_manually
    try:
        return await continue_manually(task_id=task_id, owner_id=current.id, job_id=job_id,
                                       expected_revision=request.expected_workflow_revision,
                                       student_count=request.student_count)
    except DomainError as exc:
        return domain_error_response(exc)


@router.post("/{task_id}/grade")
def start_grading(
    task_id: str,
    request: GradeRequest,
    current: User = Depends(require_teacher),
):
    try:
        result = task_facade.start_task_grading(
            task_id=task_id,
            owner_id=current.id,
            expected_workflow_revision=request.expected_workflow_revision,
            request_id=request.request_id,
            retry_scope=request.retry_scope,
            retry_provider_id=request.retry_provider_id,
        )
    except DomainError as exc:
        return domain_error_response(exc)
    track_usage_event(event_name="grading_run_started", user_id=current.id, role=current.role, dimensions={"surface": "task"})
    return result


@router.get("/{task_id}/state")
async def task_state(task_id: str, current: User = Depends(require_teacher)):
    try:
        state = await task_facade.async_task_state(task_id=task_id, owner_id=current.id)
        return {**state, **progress_fields(state.get("status"), state.get("progress"))}
    except DomainError as exc:
        return domain_error_response(exc)


@router.get("/{task_id}/result")
def task_result(task_id: str, current: User = Depends(require_teacher)):
    return _domain(lambda: task_facade.task_results(task_id=task_id, owner_id=current.id))


@router.get("/{task_id}/result/{result_id}/programming-cases")
def task_programming_cases(task_id: str, result_id: str, current: User = Depends(require_teacher)):
    return _domain(lambda: task_facade.task_programming_cases(task_id=task_id, result_id=result_id,
        owner_id=current.id, include_hidden=getattr(current, "auth_scope", None) == "user"))


@router.get("/{task_id}/grading/activity")
def grading_activity(task_id: str, run_id: str, after: int = Query(0, ge=0),
                     limit: int = Query(200, ge=1, le=200), current: User = Depends(require_teacher)):
    return _domain(lambda: task_facade.grading_activity_history(
        task_id=task_id, owner_id=current.id, run_id=run_id, after=after, limit=limit,
    ))


@router.post("/{task_id}/problems")
def add_review_question(task_id: str, request: ReviewRowMutationRequest,
                        current: User = Depends(require_teacher)):
    from backend.services.question_review_rows import add_question
    return _domain(lambda: add_question(task_id=task_id, owner_id=current.id,
        expected_revision=request.expected_workflow_revision))


@router.delete("/{task_id}/problems/{q_id}")
def delete_review_question(task_id: str, q_id: str, request: ReviewRowMutationRequest,
                           current: User = Depends(require_teacher)):
    from backend.services.question_review_rows import delete_question
    return _domain(lambda: delete_question(task_id=task_id, owner_id=current.id, q_id=q_id,
        expected_revision=request.expected_workflow_revision))


@router.post("/{task_id}/students")
def add_review_student(task_id: str, request: ReviewRowMutationRequest,
                       current: User = Depends(require_teacher)):
    from backend.services.student_review_rows import add_student
    return _domain(lambda: add_student(task_id=task_id, owner_id=current.id,
        expected_revision=request.expected_workflow_revision))


@router.delete("/{task_id}/students/{student_id}")
def delete_review_student(task_id: str, student_id: str, request: ReviewRowMutationRequest,
                          current: User = Depends(require_teacher)):
    from backend.services.student_review_rows import delete_student
    return _domain(lambda: delete_student(task_id=task_id, owner_id=current.id, student_id=student_id,
        expected_revision=request.expected_workflow_revision))


class UpdateQuestionProviderRequest(BaseModel):
    model_config = {"extra": "forbid"}
    provider_id: str = Field(min_length=1, max_length=240)
    expected_workflow_revision: int = Field(ge=0)


@router.put("/{task_id}/question-preparation/provider")
def update_question_provider(task_id: str, request: UpdateQuestionProviderRequest,
                             current: User = Depends(require_teacher)):
    return _domain(lambda: task_facade.update_question_provider(
        task_id=task_id, owner_id=current.id, provider_id=request.provider_id,
        expected_revision=request.expected_workflow_revision,
    ))


@router.put("/{task_id}/problems/{q_id}")
def update_problem(task_id: str, q_id: str, request: UpdateProblemRequest,
                   current: User = Depends(require_teacher)):
    from anyio.from_thread import run
    return _domain(lambda: task_facade.update_problem(
        task_id=task_id, owner_id=current.id, q_id=q_id,
        patch=request.model_dump(exclude_unset=True, exclude={"expected_workflow_revision"}),
        expected_revision=request.expected_workflow_revision, run_async=run,
    ))


def _submit_review_save(http_request: Request, submit):
    receipt = _domain(submit)
    worker = getattr(http_request.app.state, "workflow_worker", None)
    if worker is not None and isinstance(receipt, dict) and receipt.get("status") == "pending":
        from anyio.from_thread import run_sync
        run_sync(worker.wake)
    return receipt


@router.post("/{task_id}/problems/{q_id}/stem-save", status_code=202)
def save_question_stem(task_id: str, q_id: str, request: SaveQuestionStemRequest, http_request: Request,
                       current: User = Depends(require_teacher)):
    return _submit_review_save(http_request, lambda: question_stem_save.start(
        task_id=task_id, owner_id=current.id, q_id=q_id, **request.model_dump(),
    ))


@router.post("/{task_id}/problems/{q_id}/material-save", status_code=202)
def save_question_material(task_id: str, q_id: str, request: SaveQuestionMaterialRequest, http_request: Request,
                           current: User = Depends(require_teacher)):
    return _submit_review_save(http_request, lambda: question_stem_save.start_field(
        task_id=task_id, owner_id=current.id, q_id=q_id, **request.model_dump(),
    ))


@router.get("/{task_id}/question-stem-saves")
def get_question_stem_saves(task_id: str, current: User = Depends(require_teacher)):
    return _domain(lambda: question_stem_save.list_latest(task_id=task_id, owner_id=current.id))


@router.put("/{task_id}/students/{student_id}/answers/{q_id}")
def update_student_answer(
    task_id: str, student_id: str, q_id: str,
    request: UpdateStudentAnswerRequest,
    current: User = Depends(require_teacher),
):
    return _domain(lambda: task_facade.update_student_answer(
        task_id=task_id, owner_id=current.id, display_student_id=student_id,
        q_id=q_id, patch=request.model_dump(exclude_unset=True),
        expected_revision=request.expected_workflow_revision,
    ))


@router.put("/{task_id}/students/{student_id}/identity")
def update_student_identity(
    task_id: str, student_id: str, request: UpdateStudentIdentityRequest,
    current: User = Depends(require_teacher),
):
    return _domain(lambda: task_facade.update_student_identity(
        task_id=task_id, owner_id=current.id,
        current_display_id=student_id, new_display_id=request.student_id,
        new_display_name=request.student_name,
        expected_revision=request.expected_workflow_revision,
    ))


@router.put("/{task_id}/reviews/{student_id}/{q_id}")
def update_correction_review(
    task_id: str, student_id: str, q_id: str,
    request: UpdateCorrectionReviewRequest,
    current: User = Depends(require_teacher),
):
    return _domain(lambda: task_facade.update_correction_review(
        task_id=task_id, owner_id=current.id, display_student_id=student_id,
        q_id=q_id, teacher_score=request.teacher_score,
        teacher_comment=request.teacher_comment, confirm=request.confirm,
        expected_revision=request.expected_workflow_revision,
    ))


@router.get("/{task_id}/teacher_comments")
def list_teacher_comments(task_id: str, current: User = Depends(require_teacher)):
    try:
        results = task_facade.task_results(task_id=task_id, owner_id=current.id)
    except DomainError as exc:
        return domain_error_response(exc)
    comments = {}
    for student in results.get("results", []):
        for correction in student.get("corrections", []):
            if correction.get("teacher_comment"):
                comments[f"{student['student_id']}::{correction['q_id']}"] = correction["teacher_comment"]
    return {"comments": comments}


@router.get("/{task_id}/grading-setup")
def get_grading_setup(
    task_id: str,
    current: User = Depends(require_teacher),
    registry: ExpertRegistry = Depends(get_scoped_expert_registry),
):
    try:
        return _grading_setup_payload(task_id, current.id, registry)
    except DomainError as exc:
        return domain_error_response(exc)


@router.put("/{task_id}/content-language/default")
def initialize_content_language(task_id: str, request: InitializeContentLanguageRequest,
                                current: User = Depends(require_teacher)):
    return _domain(lambda: {"language": workflow_repository.initialize_content_language(
        task_id, owner_id=current.id, language=request.language,
    )})


@router.put("/{task_id}/grading-setup")
def save_grading_setup(
    task_id: str,
    request: UpdateGradingSetupRequest,
    current: User = Depends(require_teacher),
    registry: ExpertRegistry = Depends(get_scoped_expert_registry),
):
    try:
        workflow = workflow_repository.get_live_workflow(
            task_id, owner_id=current.id
        )
        setup = _project_saved_model_ids(TaskGradingSetup.model_validate(request.grading_setup))
        _validate_grading_setup(setup, registry, current.id)
        body = setup.model_dump(mode="json")
        fingerprint = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        unchanged = workflow.grading_setup_fingerprint == fingerprint
        if not unchanged and workflow.active_operation:
            code = (
                "grading_setup_locked"
                if workflow.active_operation == "grading"
                else "workflow_busy"
            )
            raise InvalidTransition(
                "Grading setup cannot change while the workflow is active.",
                code=code,
            )
        if not unchanged:
            workflow_repository.update_workflow(
                task_id, owner_id=current.id,
                expected_revision=request.expected_workflow_revision,
                grading_setup=body, grading_setup_fingerprint=fingerprint,
                grading_setup_updated_at=time.time(),
            )
        else:
            workflow_repository.update_workflow(
                task_id, owner_id=current.id,
                expected_revision=request.expected_workflow_revision,
                bump_revision=False,
            )
        return {**_grading_setup_payload(task_id, current.id, registry),
                "status": "unchanged" if unchanged else "saved"}
    except PydanticValidationError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail={"code": "invalid_grading_setup"}) from exc
    except DomainError as exc:
        return domain_error_response(exc)


def _project_saved_model_ids(setup: TaskGradingSetup) -> TaskGradingSetup:
    from backend.services.shared_connections import public_id_for_saved_selection

    aliases = {pid: public_id_for_saved_selection(pid) for pid in setup.selected_provider_ids}
    return setup.model_copy(update={
        "selected_provider_ids": [aliases[pid] for pid in setup.selected_provider_ids],
        "primary_provider_id": aliases.get(setup.primary_provider_id, setup.primary_provider_id),
        "expert_weights": {aliases.get(pid, pid): weight for pid, weight in (setup.expert_weights or {}).items()},
    })


def _validate_grading_setup(
    setup: TaskGradingSetup,
    registry: ExpertRegistry,
    owner_id: str,
) -> None:
    configs = {
        str(item["provider_id"]): item
        for item in list_stage_provider_options(owner_id, registry)
    }
    selected = setup.selected_provider_ids
    if len(set(selected)) != len(selected):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail={"code": "duplicate_provider_ids"})
    if setup.primary_provider_id not in selected:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail={"code": "primary_provider_not_selected"})
    if any(provider_id not in configs or not configs[provider_id].get("enabled") for provider_id in selected):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail={"code": "provider_not_enabled"})
    if setup.aggregation_method == "single" and len(selected) != 1:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail={"code": "invalid_provider_count"})
    if setup.aggregation_method != "single" and len(selected) < 2:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail={"code": "invalid_provider_count"})
    selected_uses_shared_pool = any(
        configs[provider_id].get("is_shared") for provider_id in selected
    )
    if selected_uses_shared_pool and (len(selected) != 1 or setup.aggregation_method != "single" or setup.multi_sample_n != 1):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail={"code": "shared_pool_single_expert_required"})


def _grading_setup_payload(task_id: str, owner_id: str, registry: ExpertRegistry) -> dict:
    task = task_facade.get_task(task_id=task_id, owner_id=owner_id, full=False)
    workflow = workflow_repository.get_live_workflow(
        task_id, owner_id=owner_id
    )
    configs = []
    for item in list_stage_provider_options(owner_id, registry):
        configs.append({
            key: item.get(key) for key in (
                "provider_id", "provider_type", "model", "display_name", "enabled",
                "scope", "is_shared", "editable", "max_concurrent", "rpm",
                "verification_status", "base_url", "provider_kind",
                "credential_id", "supports_vision", "byok_connection_id", "byok_saved_preset", "reasoning_effort", "shared_model_group_id",
                "image_capability_status", "image_checked_at", "image_reason",
            )
        })
    default_id = resolve_owner_default_provider_id(owner_id, registry)
    feedback_language = workflow.initial_content_language or "zh"
    suggested = None
    if default_id is not None:
        suggested = TaskGradingSetup(
            selected_provider_ids=[default_id],
            primary_provider_id=default_id,
            feedback_language=feedback_language,
            knowledge_scope="all_task_docs" if task["kb_doc_count"] else "none",
        ).model_dump(mode="json")
    blocking = []
    warnings = []
    if not configs:
        blocking.append("provider_required")
    if workflow.active_operation == "grading":
        blocking.append("grading_setup_locked")
    if task["status"] not in {
        "submissions_ready", "grading_setup", "grading_paused", "graded", "finalized", "error",
    }:
        blocking.append("invalid_state")
    source_readiness = task_facade.grading_readiness(
        task_id=task_id,
        owner_id=owner_id,
    )
    blocking.extend(source_readiness["blocking_issues"])
    warnings.extend(source_readiness["warnings"])
    saved_setup = None
    if workflow.grading_setup:
        try:
            saved_setup = _project_saved_model_ids(TaskGradingSetup.model_validate(workflow.grading_setup))
            _validate_grading_setup(saved_setup, registry, owner_id)
            if any(
                baidu_ocr_credential_id(provider_id) is not None
                for provider_id in saved_setup.selected_provider_ids
            ):
                blocking.append("ocr_provider_grading_not_supported")
        except PydanticValidationError:
            saved_setup = None
            blocking.append("invalid_grading_setup")
        except HTTPException:
            blocking.append("invalid_grading_setup")
    return {
        "task_id": task_id, "task_status": task["status"],
        "workflow_revision": workflow.workflow_revision,
        "configured": workflow.grading_setup is not None,
        "grading_setup": saved_setup.model_dump(mode="json") if saved_setup else None,
        "suggested_setup": suggested,
        "default_feedback_language": feedback_language,
        "grading_setup_fingerprint": workflow.grading_setup_fingerprint,
        "grading_setup_updated_at": workflow.grading_setup_updated_at,
        "available_experts": configs,
        "knowledge": {
            "scope_options": ["none", "all_task_docs"],
            "task_doc_count": task["kb_doc_count"],
            "task_docs": list(task["kb_docs"].values()),
        },
        "readiness": {
            "ready": not blocking,
            "blocking_issues": list(dict.fromkeys(blocking)),
            "warnings": list(dict.fromkeys(warnings)),
        },
    }


@router.get("/{task_id}/finalization")
def get_finalization(task_id: str, current: User = Depends(require_teacher)):
    return _domain(lambda: task_facade.finalization(task_id=task_id, owner_id=current.id))


@router.get("/{task_id}/artifacts")
def list_artifacts(task_id: str, current: User = Depends(require_teacher)):
    return _domain(lambda: task_facade.artifact_index(task_id=task_id, owner_id=current.id))


@router.post("/{task_id}/artifacts/generate")
def generate_artifacts(
    task_id: str, request: GenerateResultArtifactsRequest,
    current: User = Depends(require_teacher),
):
    return _domain(lambda: task_facade.generate_artifacts(
        task_id=task_id, owner_id=current.id,
        expected_revision=request.expected_workflow_revision,
    ))


@router.get("/{task_id}/artifacts/{version_number}/{artifact_id}")
def download_artifact(
    task_id: str, version_number: int, artifact_id: str,
    current: User = Depends(require_teacher),
):
    try:
        content, media_type, filename = task_facade.artifact_bytes(
            task_id=task_id, owner_id=current.id,
            version=version_number, artifact_id=artifact_id,
        )
    except DomainError as exc:
        return domain_error_response(exc)
    return Response(
        content=content, media_type=media_type,
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename, safe='')}"},
    )


@router.delete("/{task_id}/artifacts/{version_number}")
def delete_artifact(
    task_id: str, version_number: int,
    current: User = Depends(require_teacher),
):
    return _domain(lambda: task_facade.delete_historical_artifact(
        task_id=task_id, owner_id=current.id, version=version_number,
    ))


# ─── Assignment-scoped personal knowledge compatibility ─────────────────────


@router.post("/{task_id}/kb")
async def upload_task_knowledge(
    task_id: str,
    file: UploadFile | None = File(default=None),
    library_material_id: str | None = Form(default=None),
    save_to_library: bool = Form(default=False),
    native_only: bool = Form(default=False),
    recognition_route_id: str | None = Form(default=None),
    expected_workflow_revision: int | None = Form(default=None),
    current: User = Depends(require_teacher),
):
    unattached_task_only_document_id: str | None = None

    def cleanup_unattached_task_only() -> None:
        if unattached_task_only_document_id is None:
            return
        from backend.db.knowledge_storage_repository import (
            request_task_only_cleanup_if_unreferenced,
        )
        from backend.domain.knowledge_storage import (
            KNOWLEDGE_CLEANUP_TASK_ATTACH_FAILED,
        )

        try:
            request_task_only_cleanup_if_unreferenced(
                unattached_task_only_document_id,
                current.id,
                reason=KNOWLEDGE_CLEANUP_TASK_ATTACH_FAILED,
            )
        except Exception:
            # Do not replace the actual upload/attachment response with a
            # secondary cleanup error.  Task-only publication retains an
            # unattached grace deadline that the durable worker will scan.
            logger.warning(
                "Failed to enqueue unattached task-only knowledge cleanup; document_id=%s",
                unattached_task_only_document_id,
                exc_info=True,
            )

    try:
        assignment_repository.get_assignment(task_id, actor_id=current.id)
        workflow = workflow_repository.get_live_workflow(
            task_id, owner_id=current.id
        )
        if expected_workflow_revision is not None and workflow.workflow_revision != expected_workflow_revision:
            from backend.domain.errors import VersionConflict
            raise VersionConflict("workflow_revision_conflict")
        if library_material_id:
            from backend.db import course_library_repository as library_repo

            material = library_repo.get_material(library_material_id, current.id)
            if material is None:
                raise NotFound("course_material")
            document_id = material.document_id
            document = _knowledge_document(document_id, current.id)
            created = False
            source_kind = "library"
            effective_material_id = material.material_id
            saved_material_created = False
        elif file is not None:
            from backend.services.upload_contract import upload_limit
            body = await file.read(upload_limit("knowledge_max_bytes") + 1)
            document = await ingest_document(
                owner_id=current.id, original_name=file.filename or "knowledge.txt",
                content=body, content_type=file.content_type,
                retention_policy=("retained" if save_to_library else "task_only"),
                origin_assignment_id=(None if save_to_library else task_id),
                native_only=native_only is True, retry_incomplete=True,
                recognition_route_id=recognition_route_id if isinstance(recognition_route_id, str) else None,
            )
            document_id = document.id
            if not save_to_library:
                unattached_task_only_document_id = document_id
            created = True
            source_kind = "upload"
            from backend.db import course_library_repository as library_repo

            material = library_repo.get_material_by_document(
                document_id, current.id
            )
            saved_material_created = False
            if save_to_library and material is None:
                material, saved_material_created = library_repo.create_material(
                    owner_id=current.id,
                    document_id=document_id,
                    filename=document.original_name,
                    category="other",
                    labels=[],
                    course_id=None,
                    group_id=None,
                )
            effective_material_id = (
                material.material_id if material is not None else None
            )
        else:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail={"code": "knowledge_source_required"})
        from backend.db.knowledge_repository import (
            list_selected_documents,
            set_selected_document_metadata,
            set_task_documents,
        )
        selected = list_selected_documents(task_id, current.id, include_pending=True)
        ids = [item.id for item in selected]
        if document_id not in ids:
            ids.append(document_id)
        set_task_documents(assignment_id=task_id, owner_id=current.id, document_ids=ids)
        # From here on the assignment row is the durable owner of a task-only
        # upload.  Later presentation/workflow errors must not clean it up.
        unattached_task_only_document_id = None
        try:
            set_selected_document_metadata(
                assignment_id=task_id,
                owner_id=current.id,
                document_id=document_id,
                source_kind=source_kind,
                library_material_id=effective_material_id,
            )
        except ValueError as exc:
            raise ValidationError(
                "Knowledge attachment metadata is invalid.",
                code="knowledge_attachment_invalid",
            ) from exc
        revised = workflow_repository.update_workflow(task_id, owner_id=current.id)
        return {
            "status": "started" if created else "already_done", "task_id": task_id,
            "doc_id": document.id, "filename": document.original_name,
            "chunk_count": document.chunk_count, "workflow_revision": revised.workflow_revision,
            "source_kind": source_kind,
            "library_material_id": effective_material_id,
            "saved_to_library": effective_material_id is not None,
            "saved_material_id": effective_material_id if save_to_library else None,
            "saved_material_created": saved_material_created,
        }
    except DomainError as exc:
        cleanup_unattached_task_only()
        return domain_error_response(exc)
    except ValueError as exc:
        cleanup_unattached_task_only()
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception:
        cleanup_unattached_task_only()
        raise


@router.get("/{task_id}/kb")
def list_task_knowledge(task_id: str, current: User = Depends(require_teacher)):
    try:
        task = task_facade.get_task(task_id=task_id, owner_id=current.id, full=False)
    except DomainError as exc:
        return domain_error_response(exc)
    return {"docs": list(task["kb_docs"].values())}


@router.delete("/{task_id}/kb/{doc_id}")
def delete_task_knowledge(
    task_id: str, doc_id: str,
    expected_workflow_revision: int | None = Query(default=None, ge=0),
    current: User = Depends(require_teacher),
):
    try:
        workflow = workflow_repository.get_live_workflow(
            task_id, owner_id=current.id
        )
        if expected_workflow_revision is not None and workflow.workflow_revision != expected_workflow_revision:
            from backend.domain.errors import VersionConflict
            raise VersionConflict("workflow_revision_conflict")
        from backend.db.knowledge_repository import list_selected_documents, set_task_documents
        selected = list_selected_documents(task_id, current.id, include_pending=True)
        if doc_id not in {item.id for item in selected}:
            raise NotFound("knowledge_document")
        set_task_documents(
            assignment_id=task_id, owner_id=current.id,
            document_ids=[item.id for item in selected if item.id != doc_id],
        )
        revised = workflow_repository.update_workflow(task_id, owner_id=current.id)
        return {"status": "success", "doc_id": doc_id, "workflow_revision": revised.workflow_revision}
    except DomainError as exc:
        return domain_error_response(exc)


def _material_document_id(material_id: str, owner_id: str) -> str:
    try:
        from backend.db import material_repository
        material = material_repository.get_material(material_id=material_id, owner_id=owner_id)
        return material.document_id
    except (ImportError, AttributeError):
        raise NotFound("course_material")


def _knowledge_document(document_id: str, owner_id: str):
    from backend.db.knowledge_repository import get_document
    document = get_document(document_id, owner_id)
    if document is None or document.status not in {"ready", "partial", "processing", "failed"}:
        raise NotFound("knowledge_document")
    return document


# Source-token implementation is added below the router endpoints so the core
# task contract remains readable.
async def _extract_from_source_token(
    task_id: str, source_token: str, confirmed_candidate_ids: list[str],
    replace_confirmed: bool, current: User, registry: ExpertRegistry,
    background_tasks: BackgroundTasks,
):
    try:
        operation = workflow_repository.get_operation(source_token, owner_id=current.id)
        if operation.assignment_id != task_id or operation.operation_type != "problem_source":
            raise NotFound("problem_source")
        if operation.expires_at is not None and operation.expires_at <= time.time():
            raise InvalidTransition("Problem source expired.", code="stale_revision")
        payload = dict(operation.payload or {})
        candidates = list(payload.get("candidates") or [])
        available = {
            str(candidate.get("candidate_id"))
            for candidate in candidates
            if candidate.get("candidate_id")
        }
        selected = set(confirmed_candidate_ids)
        if not selected.issubset(available):
            raise ValidationError(
                "One or more selected problem candidates are unknown.",
                code="stale_revision",
            )
        if (
            payload.get("structure_mode") == "extract_from_source"
            and candidates
            and not selected
        ):
            raise InvalidTransition(
                "Problem candidates must be confirmed before extraction.",
                code="replacement_confirmation_required",
            )
        content = str(payload.get("text") or "").encode("utf-8")
        extraction_options = {
            "structure_mode": payload.get("structure_mode", "organized"),
            "extraction_hint": payload.get("extraction_hint", ""),
            "confirmed_candidates": [
                candidate for candidate in candidates
                if not selected or candidate.get("candidate_id") in selected
            ],
        }
        queued = task_facade.queue_task_problem_extraction(
            task_id=task_id, owner_id=current.id,
            filename=str(payload.get("filename") or "source.txt"),
            content=content,
            content_type=str(payload.get("content_type") or "text/plain"),
            registry=registry,
            input_hash=operation.input_hash,
            expected_workflow_revision=int(payload.get("base_workflow_revision") or 0),
            replace_confirmed=replace_confirmed,
            extraction_options=extraction_options,
        )
        return queued
    except DomainError as exc:
        return domain_error_response(exc)
