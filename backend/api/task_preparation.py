"""Question-preparation and material-completion task façade endpoints.

Source drafts and candidate plans are durable, TTL-bounded workflow-operation
rows.  Confirmed question fields are committed only to normalized assignment
question records.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    UploadFile,
    status,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from pydantic import BaseModel, Field, field_validator

from backend.agents.ingest_agent import (
    AICompletionCandidateOutput,
    MaterialImportCandidateOutput,
    generate_missing_question_materials,
    material_generation_batches,
    parse_material_import_to_candidates,
)
from backend.agents.question_preparation_agent import (
    QUESTION_PREPARATION_STAGE_SEQUENCE,
    prepare_ocr_question_packages,
    prepare_question_packages,
)
from backend.api.errors import domain_error_response
from backend.services.workflow_deadlines import QUESTION_WALL_SECONDS
from backend.auth import require_task_teacher as require_teacher
from backend.db import (
    assignment_repository,
    file_repository,
    knowledge_storage_repository,
    source_outcome_repository,
    source_storage_repository,
    workflow_repository,
)
from backend.domain.errors import (
    DomainError,
    InvalidTransition,
    LeaseLost,
    NotFound,
    RecognitionError,
    PDF_EVIDENCE_STATUS_CODES,
    ValidationError,
    VersionConflict,
)
from backend.llm.registry import (
    ExpertRegistry,
    get_scoped_expert_registry,
)
from backend.knowledge.service import KNOWLEDGE_UPLOAD_EXTENSIONS, ingest_document
from backend.models import (
    ProblemSourceDraft,
    QuestionScorePolicy,
    User,
    is_programming_question_type,
)
from backend.progress.tracker import get_or_create_reporter, get_reporter, matches_claim, remove_reporter
from backend.services import source_files as source_file_service
from backend.services import task_facade
from backend.services.recognition_timeouts import SOURCE_TIMEOUT_PROFILE
from backend.services.teacher_score_constraints import teacher_score_requirements
from backend.services.stage_provider_routing import (
    StageProviderRoute,
    baidu_ocr_credential_id,
    list_stage_provider_options,
    resolve_stage_provider_route,
    stage_provider_configuration_fingerprint,
)
from backend.storage import StorageObjectNotFound, get_storage
from backend.services.background_errors import (
    classify_background_error,
    safe_background_error_code,
)
from backend.services.question_preparation_identity import (
    question_preparation_input_hash as _question_preparation_input_hash,
    source_fingerprint as _source_fingerprint,
    validate_preparation_source_roles,
)
from backend.services.question_sources import read_question_source, question_recognition_options, attach_recognition_review, recognition_has_failure, recognition_requires_confirmation
from backend.domain.confidence_policy import confidence_needs_attention, confidence_requires_review
from backend.services.upload_contract import DOCX_MIME, ROLE_EXTENSIONS, QUESTION_SOURCE_MAX_BYTES, UploadContractError, question_source_limit, upload_limit, upload_role_for_purpose, validate_upload
from backend.tools.file_processing import (
    IMAGE_MEDIA_TYPES,
    extract_text_from_upload,
    validate_upload_content,
    inspect_upload_content,
)


router = APIRouter(prefix="/tasks", tags=["task-preparation"])
logger = logging.getLogger(__name__)

MAX_SOURCE_BYTES = QUESTION_SOURCE_MAX_BYTES
MAX_SOURCE_CHARACTERS = 400_000
SOURCE_TTL_SECONDS = 2 * 60 * 60

_IMAGE_SOURCE_EXTENSIONS = tuple(IMAGE_MEDIA_TYPES)
_SOURCE_ROLE_OCR_PURPOSE = {
    "problem": "problems",
    "reference_answer": "reference",
    "rubric": "rubric",
    "programming_tests": "test_cases",
}


def _question_preparation_failure_code(exc: Exception) -> str:
    """Return a stable, non-sensitive code for a background preparation failure."""
    return classify_background_error(exc, "problem_extraction_failed")


def _failed_question_preparation_replay_response(operation):
    """Project an exact failed replay without republishing the provider work."""

    checkpoint = dict(operation.checkpoint or {})
    submission_uncertain = (
        operation.error_code == "provider_submit_uncertain"
        or bool(checkpoint.get("base_provider_inflight_stage"))
        or bool(checkpoint.get("provider_inflight_question_ids"))
    )
    code = (
        "provider_submit_uncertain"
        if submission_uncertain
        else safe_background_error_code(
            operation.error_code,
            "problem_extraction_failed",
        )
    )
    message = (
        "The previous provider submission state is uncertain and was not replayed."
        if submission_uncertain
        else "The previous question preparation failed; use the explicit retry action."
    )
    return domain_error_response(InvalidTransition(message, code=code))


def _provider_http_status_for_code(code: str) -> int:
    if code in PDF_EVIDENCE_STATUS_CODES:
        return PDF_EVIDENCE_STATUS_CODES[code]
    if code == "source_docx_limit_exceeded":
        return 413
    if code in {"source_docx_invalid", "source_docx_incomplete"}:
        return 422
    if code == "source_docx_busy":
        return 429
    if code == "source_docx_timeout":
        return 408
    if code == "source_docx_unavailable":
        return 503
    if code == "recognition_already_running":
        return 409
    if code.startswith("recognition_") or code.startswith("target_") or code == "visual_capability_unavailable":
        return 422
    if code in {"provider_rate_limited", "media_inspection_busy", "shared_pool_weekly_limit_reached", "shared_pool_budget_pending"}:
        return status.HTTP_429_TOO_MANY_REQUESTS
    if code in {
        "provider_timeout",
        "provider_unreachable",
        "provider_unavailable",
        "provider_submit_uncertain",
        "media_inspection_unavailable",
        "media_inspection_timeout",
        "shared_pool_usage_unavailable",
        "shared_pool_billing_unavailable",
    }:
        return status.HTTP_503_SERVICE_UNAVAILABLE
    if code in {
        "material_ocr_not_allowed_for_role",
        "material_ocr_confirmation_required",
        "provider_vision_not_supported",
        "provider_model_not_found",
        "provider_request_rejected",
        "provider_auth_failed",
        "provider_permission_denied",
        "provider_quota_exceeded",
        "ocr_input_invalid",
        "ocr_unsupported_file",
        "ocr_file_too_large",
        "ocr_image_dimension_limit_exceeded",
        "pdf_page_limit_exceeded",
        "shared_pool_request_too_large",
    }:
        return status.HTTP_422_UNPROCESSABLE_ENTITY
    return status.HTTP_502_BAD_GATEWAY


_SOURCE_MIME_TYPES = {
    ".pdf": frozenset({"application/pdf", "application/x-pdf"}),
    ".txt": frozenset({"text/plain"}),
    ".md": frozenset({"text/markdown", "text/plain"}),
    ".markdown": frozenset({"text/markdown", "text/plain"}),
    ".json": frozenset({"application/json", "text/json", "text/plain"}),
    ".csv": frozenset({"text/csv", "application/csv", "text/plain"}),
    ".docx": frozenset({DOCX_MIME, "application/zip", "application/x-zip-compressed"}),
    ".jpg": frozenset({"image/jpeg"}),
    ".jpeg": frozenset({"image/jpeg"}),
    ".png": frozenset({"image/png"}),
    ".bmp": frozenset({"image/bmp"}),
    ".tif": frozenset({"image/tiff"}),
    ".tiff": frozenset({"image/tiff"}),
    ".webp": frozenset({"image/webp"}),
}


def _accepted_source_extensions(role: str, *, has_vision: bool) -> list[str]:
    canonical_role = upload_role_for_purpose(_source_role_ocr_purpose(role))
    # Selectability describes the upload contract, not reader availability.
    return ["." + extension for extension in sorted(ROLE_EXTENSIONS[canonical_role])]


def _material_import_source_role(targets: list[str]) -> str:
    """Choose the strictest upload policy for a combined material import."""

    if "test_cases" in targets:
        return "programming_tests"
    if targets == ["reference_answer"]:
        return "reference_answer"
    if "criterion" in targets:
        return "rubric"
    return "problem"


def _source_role_ocr_purpose(role: str) -> str:
    """Keep OCR instructions aligned with the uploaded material's role."""

    try:
        return _SOURCE_ROLE_OCR_PURPOSE[role]
    except KeyError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "invalid_source_role", "role": role},
        ) from exc


def _validate_source_upload(
    file: UploadFile,
    *,
    role: str,
    has_vision: bool,
    vision_error_code: str = "vision_provider_required",
    enforce_vision: bool = True,
) -> str:
    """Validate role, extension, and declared MIME before reading upload bytes."""

    filename = Path(file.filename or "source").name
    extension = Path(filename.lower()).suffix
    accepted = _accepted_source_extensions(role, has_vision=has_vision)
    if extension not in accepted:
        raise HTTPException(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail={
                "code": "source_type_not_allowed",
                "role": role,
                "filename": filename,
                "accepted_extensions": accepted,
            },
        )

    declared_mime = (file.content_type or "").split(";", 1)[0].strip().lower()
    allowed_mimes = _SOURCE_MIME_TYPES[extension]
    if (
        declared_mime
        and declared_mime != "application/octet-stream"
        and declared_mime not in allowed_mimes
    ):
        raise HTTPException(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail={
                "code": "source_mime_type_not_allowed",
                "role": role,
                "filename": filename,
                "content_type": declared_mime,
            },
        )
    return extension


def _stable_vision_error(
    exc: HTTPException,
    *,
    role: str,
    filename: str,
    vision_error_code: str,
    stored_file_id: str | None = None,
) -> None:
    detail = exc.detail
    structured_code = detail.get("code") if isinstance(detail, dict) else None
    if structured_code in {
        "vision_provider_required",
        "provider_vision_not_supported",
    } or (
        exc.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        and isinstance(detail, str)
        and "requires OCR" in detail
    ):
        public_detail = {
            "code": vision_error_code,
            "role": role,
            "filename": filename,
            "recovery": (
                "choose_another_provider"
                if vision_error_code == "provider_vision_not_supported"
                else "configure_vision_provider"
            ),
        }
        if stored_file_id is not None:
            public_detail["stored_file_id"] = stored_file_id
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=public_detail,
        ) from exc
    raise exc


class StartQuestionPreparationRequest(BaseModel):
    model_config = {"extra": "forbid"}
    source_tokens: list[str] = Field(min_length=1, max_length=20)
    expected_workflow_revision: int = Field(ge=0)
    replace_confirmed: bool = False
    generation_policy: Literal["complete_required_materials"] = "complete_required_materials"
    generation_language: Literal["zh", "en"] | None = None
    score_policy: QuestionScorePolicy = Field(default_factory=QuestionScorePolicy)
    recognition_provider_id: str | None = Field(default=None, max_length=240)

    @field_validator("source_tokens")
    @classmethod
    def _require_unique_source_tokens(cls, value: list[str]) -> list[str]:
        if len(value) != len(set(value)):
            raise ValueError("source_tokens must be unique")
        return value


class RetryQuestionPreparationRequest(BaseModel):
    model_config = {"extra": "forbid"}
    recognition_provider_id: str | None = Field(default=None, max_length=240)
    expected_workflow_revision: int = Field(ge=0)
    acknowledge_possible_duplicate_call: bool = Field(default=False, strict=True)
    use_current_configuration: bool = Field(default=False, strict=True)
    enable_material_ocr: bool = Field(default=False, strict=True)


class ManualQuestionPreparationRequest(BaseModel):
    model_config = {"extra": "forbid"}
    expected_workflow_revision: int = Field(ge=0)
    question_count: int | None = Field(default=None, ge=1, le=500, strict=True)


def _resolve_recognition_provider(
    *,
    owner_id: str,
    registry: ExpertRegistry,
    requested_provider_id: str | None,
) -> tuple[str, Any]:
    route = resolve_stage_provider_route(
        owner_id=owner_id,
        registry=registry,
        requested_route_id=requested_provider_id,
    )
    return route.route_id, route


class StartMaterialImportRequest(BaseModel):
    source_token: str = Field(min_length=1, max_length=128)


class ApplyMaterialImportRequest(BaseModel):
    accepted_candidate_ids: list[str] = Field(default_factory=list, max_length=200)
    overwrite_candidate_ids: list[str] = Field(default_factory=list, max_length=200)
    expected_workflow_revision: int = Field(ge=0)


class ConfirmAICompletionRequest(BaseModel):
    target_ids: list[str] = Field(min_length=1, max_length=200)
    expected_workflow_revision: int = Field(ge=0)
    test_case_count: int = Field(default=6, ge=1, le=12)


@router.get("/{task_id}/question-preparation/capabilities")
def question_preparation_capabilities(
    task_id: str,
    current: User = Depends(require_teacher),
    registry: ExpertRegistry = Depends(get_scoped_expert_registry),
):
    try:
        assignment_repository.get_assignment(task_id, actor_id=current.id)
    except DomainError as exc:
        return domain_error_response(exc)
    has_vision = registry.pick_vision() is not None or any(
        item.get("provider_kind") == "ocr"
        for item in list_stage_provider_options(current.id, registry)
    )
    common = {
        "course_library": True,
        "inline_text": True,
    }
    return {
        "contract_version": 2,
        "operation": "question_preparation",
        "stage_sequence": [],
        "source_roles": {
            "problem": {
                **common,
                "allow_vision": True,
                "accepted_extensions": _accepted_source_extensions(
                    "problem", has_vision=has_vision
                ),
            },
            "reference_answer": {
                **common,
                "allow_vision": True,
                "accepted_extensions": _accepted_source_extensions(
                    "reference_answer", has_vision=has_vision
                ),
            },
            "rubric": {
                **common,
                "allow_vision": False,
                "accepted_extensions": _accepted_source_extensions(
                    "rubric", has_vision=has_vision
                ),
            },
            "programming_tests": {
                **common,
                "allow_vision": False,
                "accepted_extensions": _accepted_source_extensions(
                    "programming_tests", has_vision=has_vision
                ),
            },
        },
        "reader": {
            "selectable_text_pdf": True,
            "plain_text": True,
            "markdown": True,
            "json_programming_tests": True,
            "ocr": has_vision,
            "material_ocr_default_enabled": False,
            "material_ocr_opt_in_supported": True,
            "vision": has_vision,
            "scanned_pdf": has_vision,
            "images": has_vision,
            "docx": True,
        },
        "limits": {
            "max_file_bytes": question_source_limit(current.id, MAX_SOURCE_BYTES),
            "max_text_characters": MAX_SOURCE_CHARACTERS,
            "max_inline_rubric_characters": 12_000,
        },
        "score_policy": {
            "supported_modes": ["default_10", "uniform", "per_question"],
            "default_mode": "default_10",
            "default_max_score": 10,
            "maximum_max_score": 10_000,
            "per_question_text_max_characters": 12_000,
            "rubric_weight_format": "percentage",
        },
    }


@router.get("/{task_id}/problem-sources/library")
def problem_source_library(
    task_id: str,
    scope: Literal["course", "all"] = "course",
    q: str | None = None,
    current: User = Depends(require_teacher),
):
    try:
        task = task_facade.get_task(task_id=task_id, owner_id=current.id, full=False)
        from backend.db import course_library_repository

        materials = course_library_repository.list_materials(
            owner_id=current.id,
            course_id=task.get("course_id") if scope == "course" else None,
            query=q or None,
        )
    except ImportError:
        materials = []
    except DomainError as exc:
        return domain_error_response(exc)
    items = [
        {
            "material_id": material.material_id,
            "filename": material.filename,
            "course_id": material.course_id,
            "content_type": material.content_type,
            "size_bytes": material.size_bytes,
            "created_at": material.created_at,
        }
        for material in materials
    ]
    return {"items": items, "total": len(items), "scope": scope}


@router.get("/{task_id}/problem-sources/draft-reference")
def check_problem_draft_reference(
    task_id: str,
    stored_file_id: str | None = None,
    library_material_id: str | None = None,
    prepared_id: str | None = None,
    current: User = Depends(require_teacher),
):
    """Read-only draft recovery; never preflight, upload, recognize, or renew a TTL."""
    try:
        workflow = workflow_repository.get_live_workflow(task_id, owner_id=current.id)
        stored = None
        filename = None
        if stored_file_id:
            stored = file_repository.get_file(file_id=stored_file_id, owner_id=current.id)
            if stored is None or stored.assignment_id != task_id or stored.kind != "problem_source":
                raise NotFound("draft_source")
        elif library_material_id:
            from backend.db import course_library_repository
            material = course_library_repository.get_material(library_material_id, current.id)
            if material is None or material.stored_file_id is None:
                raise NotFound("draft_source")
            stored = file_repository.get_file(file_id=material.stored_file_id, owner_id=current.id)
            if stored is None or stored.knowledge_document_id != material.document_id:
                raise NotFound("draft_source")
            filename = material.filename
        if stored is not None:
            if stored.availability_status != "available":
                raise NotFound("draft_source")
            try:
                with get_storage().open(stored.storage_key) as stream:
                    if not stream.read(1):
                        raise NotFound("draft_source")
            except StorageObjectNotFound:
                raise NotFound("draft_source") from None
            except DomainError:
                raise
            except Exception:
                raise HTTPException(503, detail={"code": "source_preview_storage_unavailable"}) from None
            filename = filename or source_file_service.safe_display_name(stored.original_name)
        prepared = False
        if prepared_id:
            try:
                operation = workflow_repository.get_operation(prepared_id, owner_id=current.id)
                payload = operation.payload or {}
                ref = payload.get("source_ref") or {}
                prepared = bool(
                    operation.assignment_id == task_id
                    and operation.operation_type == "problem_source"
                    and operation.status == "ready"
                    and (operation.expires_at is None or operation.expires_at > time.time())
                    and payload.get("base_workflow_revision", 0) == workflow.workflow_revision
                    and (not stored_file_id or ref.get("stored_file_id") == stored_file_id)
                    and (not library_material_id or ref.get("library_material_id") == library_material_id)
                )
            except NotFound:
                pass
        return {"available": True, "filename": filename, "prepared": prepared}
    except DomainError as exc:
        return domain_error_response(exc)


@router.get("/{task_id}/question-preparation/input")
def get_question_preparation_input(task_id: str, current: User = Depends(require_teacher)):
    from backend.services.workflow_inputs import question_inputs
    try:
        return question_inputs(task_id=task_id, owner_id=current.id)
    except DomainError as exc:
        return domain_error_response(exc)


@router.get("/{task_id}/material-imports/draft-reference")
def check_material_draft_reference(
    task_id: str,
    prepared_id: str,
    current: User = Depends(require_teacher),
):
    """Validate a material preflight without renewing it or dispatching work."""
    try:
        workflow = workflow_repository.get_live_workflow(task_id, owner_id=current.id)
        operation = workflow_repository.get_operation(prepared_id, owner_id=current.id)
        if operation.assignment_id != task_id or operation.operation_type != "material_source":
            raise NotFound("draft_source")
        payload = operation.payload or {}
        if (operation.status != "pending"
                or (operation.expires_at is not None and operation.expires_at <= time.time())
                or payload.get("base_workflow_revision", 0) != workflow.workflow_revision):
            raise HTTPException(410, detail={"code": "stale_revision"})
        stored = file_repository.get_file(
            file_id=str(payload.get("text_artifact_id") or ""), owner_id=current.id,
        )
        if (stored is None or stored.assignment_id != task_id
                or stored.kind != "material_import_text" or stored.availability_status != "available"):
            raise NotFound("draft_source")
        try:
            with get_storage().open(stored.storage_key) as stream:
                if not stream.read(1):
                    raise NotFound("draft_source")
        except StorageObjectNotFound:
            raise NotFound("draft_source") from None
        except DomainError:
            raise
        except Exception:
            raise HTTPException(503, detail={"code": "source_preview_storage_unavailable"}) from None
        return {"available": True, "prepared": True}
    except DomainError as exc:
        return domain_error_response(exc)


def _source_request_deadline():
    from backend.services.submission_work_budget import current_budget
    budget = current_budget()
    return getattr(budget, "request_started_at", time.time()) + QUESTION_WALL_SECONDS


def _timed_question_request(function):
    """Bound synchronous source OCR too; its saved recognition evidence survives."""
    from functools import wraps
    @wraps(function)
    async def bounded(*args, **kwargs):
        from backend.services.workflow_deadlines import processing_budget, run_owned_work, LIMIT_CODES
        started = time.time()
        guard = None
        try:
            async with processing_budget("preflight-" + uuid.uuid4().hex,
                    kind="question_preparation", started_at=started) as guard:
                guard.request_started_at = started
                return await run_owned_work(function(*args, **kwargs))
        except DomainError as exc:
            operation = getattr(guard, "source_operation", None)
            if operation is not None and exc.code in LIMIT_CODES:
                try:
                    async with asyncio.timeout(10):
                        await run_in_threadpool(workflow_repository.fail_timed_out_operation,
                            operation.id, owner_id=operation.owner_id, expected_attempt=operation.attempt,
                            expected_lease_token=None, code=exc.code)
                except Exception:
                    logger.warning("Could not persist source request timeout; operation_id=%s", operation.id)
            return domain_error_response(exc)
        finally:
            logger.info("Source request finished; route=%s elapsed_seconds=%.3f",
                        function.__name__, max(0, time.time() - started))
    return bounded


@router.post("/{task_id}/problem-sources/preflight")
@router.post("/{task_id}/question-preparation/sources/preflight")
@_timed_question_request
async def preflight_problem_source(
    task_id: str,
    file: UploadFile | None = File(default=None),
    library_material_id: str | None = Form(default=None),
    stored_file_id: str | None = Form(default=None),
    inline_text: str | None = Form(default=None),
    structure_mode: str = Form(default="organized"),
    role: str = Form(default="problem"),
    extraction_hint: str = Form(default=""),
    save_to_library: bool = Form(default=False),
    recognition_provider_id: str | None = Form(default=None),
    replace_confirmed: bool = Form(default=False),
    recognition_options: str | None = Form(default=None),
    enable_material_ocr: bool = Form(default=False),
    defer_recognition: bool = Form(default=False),
    current: User = Depends(require_teacher),
    registry: ExpertRegistry = Depends(get_scoped_expert_registry),
):
    try:
        # Endpoint functions are also exercised directly by service tests;
        # FastAPI's Form sentinel is not a submitted boolean in that path.
        replace_confirmed = (
            replace_confirmed if isinstance(replace_confirmed, bool) else False
        )
        enable_material_ocr = enable_material_ocr is True
        defer_recognition = defer_recognition is True
        stored_file_id = (
            stored_file_id.strip()
            if isinstance(stored_file_id, str) and stored_file_id.strip()
            else None
        )
        recognition_provider_id = (
            recognition_provider_id.strip()
            if isinstance(recognition_provider_id, str)
            and recognition_provider_id.strip()
            else None
        )
        workflow = workflow_repository.get_live_workflow(
            task_id, owner_id=current.id
        )
        from backend.services.linked_questions import require_replaceable
        require_replaceable(workflow)
        task = task_facade.get_task(task_id=task_id, owner_id=current.id, full=False)
        may_supersede_raw_generation = (
            replace_confirmed or not bool(task.get("problem_count"))
        )
        replacement_file_ids = (
            source_storage_repository.replacement_source_file_ids(
                assignment_id=task_id,
                owner_id=current.id,
                operation_id=workflow.extract_job_id,
                family="problem",
            )
            if may_supersede_raw_generation
            else ()
        )
        # One server-derived group is shared by every source preflight in this
        # workflow generation.  It survives page reloads and failed requests,
        # while an untrusted client cannot select or steal another live claim.
        replacement_group_id = (
            source_storage_repository.replacement_claim_group_id(
                assignment_id=task_id,
                family="problem",
                replacement_file_ids=replacement_file_ids,
            )
        )
        resolved_provider_id, route = _resolve_recognition_provider(
            owner_id=current.id,
            registry=registry,
            requested_provider_id=recognition_provider_id,
        )
        parsed_recognition_options = question_recognition_options(
            recognition_options if isinstance(recognition_options, str) else None,
            extraction_hint=extraction_hint if isinstance(extraction_hint, str) else "",
        )
        if not isinstance(extraction_hint, str) or len(extraction_hint) > 2000:
            raise ValidationError("Recognition hints exceed the supported length.", code="recognition_request_invalid")
        descriptor = await _select_source(
            file=file, save_to_library=save_to_library,
            library_material_id=library_material_id,
            stored_file_id=stored_file_id,
            inline_text=inline_text,
            owner_id=current.id,
            registry=registry,
            role=role,
            provider=route.provider,
            document_ocr_available=route.is_baidu_ocr,
            task_id=task_id,
        )
        provisional_payload = {
            "filename": descriptor["filename"],
            "content_type": descriptor.get("content_type"),
            "size_bytes": descriptor["size_bytes"],
            "sha256": descriptor["sha256"],
            "source_kind": descriptor["kind"],
            "library_material_id": descriptor.get("library_material_id"),
            "structure_mode": structure_mode,
            "role": role,
            "extraction_hint": extraction_hint,
            "save_to_library": save_to_library,
            "base_workflow_revision": workflow.workflow_revision,
            "recognition_provider_id": resolved_provider_id,
            "replace_confirmed": replace_confirmed,
            "enable_material_ocr": enable_material_ocr,
            "replacement_group_id": replacement_group_id,
            "recognition_options": parsed_recognition_options.model_dump(mode="json"),
            "recognition_configuration_fingerprint": stage_provider_configuration_fingerprint(
                owner_id=current.id, route=route, registry=registry,
            ),
        }
        if descriptor.get("_original_filename"):
            provisional_payload["original_filename"] = descriptor["_original_filename"]
        # Preserve identities of older prepared sources. Only new upload-only
        # requests opt into recognition by the existing durable progress job.
        if defer_recognition:
            provisional_payload["defer_recognition"] = True
        input_hash = _source_fingerprint(provisional_payload)
        replay = task_facade.find_task_operation(
            task_id=task_id,
            owner_id=current.id,
            operation_type="problem_source",
            input_hash=input_hash,
        )
        if replay is not None and not task_facade._operation_is_retryable(replay):
            if replay.status == "ready" and (replay.payload.get("text") or replay.payload.get("recognition_pending")):
                return _problem_source_preflight_response(
                    operation=replay,
                    workflow_revision=workflow.workflow_revision,
                )
            if replay.status == "error":
                code = str(replay.error_code or "problem_source_parse_failed")
                detail: dict[str, Any] = {"code": code, **dict((replay.payload or {}).get("recognition_failure") or {})}
                replay_ref = dict((replay.payload or {}).get("source_ref") or {})
                if not replay_ref:
                    checkpoint_refs = list(
                        (replay.checkpoint or {}).get("source_refs") or []
                    )
                    if checkpoint_refs and isinstance(checkpoint_refs[0], dict):
                        replay_ref = dict(checkpoint_refs[0])
                if isinstance(replay_ref.get("stored_file_id"), str):
                    detail["stored_file_id"] = replay_ref["stored_file_id"]
                raise HTTPException(_provider_http_status_for_code(code), detail=detail)
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail={"code": "problem_source_preflight_processing"},
            )
        operation, created = workflow_repository.create_operation(
            assignment_id=task_id,
            owner_id=current.id,
            operation_type="problem_source",
            input_hash=input_hash,
            payload=provisional_payload,
            expires_at=_source_request_deadline(),
            initial_status="preparing",
        )
        if not created:
            if operation.status == "ready" and operation.payload.get("text"):
                return _problem_source_preflight_response(
                    operation=operation,
                    workflow_revision=workflow.workflow_revision,
                )
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail={"code": "problem_source_preflight_processing"},
            )

        from backend.services.submission_work_budget import current_budget
        if current_budget() is not None:
            current_budget().source_operation = operation
        source_ref = {
            "role": role,
            "source_kind": descriptor["kind"],
            "display_name": descriptor["filename"],
            "source_id": None,
            "stored_file_id": descriptor.get("stored_file_id"),
            "source_operation_id": operation.id,
            "source_attempt": operation.attempt,
            "library_material_id": descriptor.get("library_material_id"),
            "knowledge_document_id": descriptor.get("knowledge_document_id"),
        }
        artifact_refs: list[str] = []
        stored_created = False
        stored = descriptor.get("_stored")
        if descriptor["kind"] == "upload" or descriptor.get("_recognition_original"):
            try:
                if stored is None:
                    stored, stored_created = source_file_service.persist_problem_source(
                        storage=get_storage(),
                        owner_id=current.id,
                        task_id=task_id,
                        original_name=descriptor.get("_original_filename", descriptor["filename"]),
                        content=descriptor["_body"],
                        content_type=descriptor["content_type"],
                        replacement_file_ids=replacement_file_ids,
                        replacement_group_id=replacement_group_id,
                    )
                source, _ = source_outcome_repository.register_source(
                    owner_id=current.id,
                    assignment_id=task_id,
                    operation_id=operation.id,
                    expected_attempt=operation.attempt,
                    order_index=0,
                    stored_file_id=stored.id,
                )
                source_ref.update(
                    source_id=source.id,
                    stored_file_id=stored.id,
                )
                artifact_refs.append(stored.id)
            except DomainError as exc:
                if stored_created and stored is not None:
                    file_repository.delete_unlinked_file(
                        storage=get_storage(),
                        file_id=stored.id,
                        owner_id=current.id,
                        assignment_id=task_id,
                    )
                _mark_problem_source_failed(
                    operation=operation,
                    owner_id=current.id,
                    error_code=exc.code,
                )
                raise
            except Exception as exc:
                if stored_created and stored is not None:
                    file_repository.delete_unlinked_file(
                        storage=get_storage(),
                        file_id=stored.id,
                        owner_id=current.id,
                        assignment_id=task_id,
                    )
                _mark_problem_source_failed(
                    operation=operation,
                    owner_id=current.id,
                    error_code="source_persistence_failed",
                )
                logger.warning(
                    "Problem source persistence failed; operation_id=%s exception_type=%s",
                    operation.id,
                    type(exc).__name__,
                )
                raise HTTPException(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail={"code": "source_persistence_failed"},
                ) from None

        try:
            operation = workflow_repository.save_operation_checkpoint(
                operation.id,
                owner_id=current.id,
                expected_attempt=operation.attempt,
                expected_checkpoint_revision=operation.checkpoint_revision,
                stage="problem_source_saved",
                checkpoint={"source_refs": [source_ref]},
                artifact_refs=artifact_refs,
            )
            operation = workflow_repository.update_operation(
                operation.id,
                owner_id=current.id,
                expected_attempt=operation.attempt,
                payload={**provisional_payload, "source_ref": source_ref},
            )
            if defer_recognition and stored is not None:
                operation = workflow_repository.update_operation(
                    operation.id, owner_id=current.id, expected_attempt=operation.attempt,
                    status="ready", expires_at=time.time() + SOURCE_TTL_SECONDS,
                    payload={**provisional_payload, "source_ref": source_ref,
                                             "text": "", "recognition_pending": True},
                )
                return _problem_source_preflight_response(
                    operation=operation, workflow_revision=workflow.workflow_revision,
                )
            if (descriptor.get("content_type") in {"application/pdf", "image/png", "image/jpeg", "image/webp", "image/bmp", "image/tiff"}
                    and (descriptor["kind"] == "upload" or descriptor.get("_recognition_original"))):
                try:
                    read = await read_question_source(
                        owner_id=current.id, task_id=task_id, content=descriptor["_body"],
                        filename=descriptor.get("_original_filename", descriptor["filename"]),
                        content_type=descriptor.get("content_type"),
                        route=route, registry=registry, stored_file_id=stored.id if stored else None,
                        extraction_hint=extraction_hint, options=parsed_recognition_options.model_dump(),
                        purpose=_source_role_ocr_purpose(role),
                        allow_vision=role not in {"rubric", "programming_tests"} or enable_material_ocr,
                        reporter=get_or_create_reporter(operation.id),
                        retry_key=f"{operation.id}:{operation.attempt}" if operation.attempt > 1 else None,
                        fresh_failed_retry=operation.attempt > 1,
                    )
                except RecognitionError as exc:
                    detail = {"code": exc.code, "role": role, "filename": descriptor["filename"],
                              "stored_file_id": stored.id if stored else None, **(exc.details or {})}
                    if exc.code == "provider_vision_not_supported":
                        detail["recovery"] = "choose_another_provider"
                    raise HTTPException(_provider_http_status_for_code(exc.code), detail=detail) from None
                finally:
                    remove_reporter(operation.id)
                text = read.text
                descriptor["recognition"] = read.recognition
                source_ref["recognition"] = read.recognition
            else:
                text = await _extract_selected_source(
                    descriptor=descriptor,
                    registry=registry,
                    role=role,
                    provider=route.provider,
                    vision_error_code=(
                        "provider_vision_not_supported"
                        if route.provider is not None
                        else "vision_provider_required"
                    ),
                    stored_file_id=stored.id if stored is not None else None,
                )
        except HTTPException as exc:
            detail = dict(exc.detail) if isinstance(exc.detail, dict) else {}
            if stored is not None and "stored_file_id" not in detail:
                detail["stored_file_id"] = stored.id
            _mark_problem_source_failed(
                operation=operation,
                owner_id=current.id,
                error_code=str(detail.get("code") or "problem_source_parse_failed"),
                recognition_failure={key: detail[key] for key in ("failed_pages", "processed_pages") if key in detail},
            )
            if detail != exc.detail:
                raise HTTPException(exc.status_code, detail=detail) from exc
            raise
        except DomainError as exc:
            _mark_problem_source_failed(
                operation=operation,
                owner_id=current.id,
                error_code=task_facade._detail_error(
                    exc, "problem_source_parse_failed"
                ),
            )
            raise
        except Exception as exc:
            error_code = _question_preparation_failure_code(exc)
            _mark_problem_source_failed(
                operation=operation,
                owner_id=current.id,
                error_code=error_code,
            )
            logger.warning(
                "Problem source extraction failed; operation_id=%s error_code=%s exception_type=%s",
                operation.id,
                error_code,
                type(exc).__name__,
            )
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "code": error_code,
                    **(
                        {"stored_file_id": stored.id}
                        if stored is not None
                        else {}
                    ),
                },
            ) from None

        try:
            saved_material = await _save_source_to_library(
                save=save_to_library,
                descriptor=descriptor,
                owner_id=current.id,
                task_id=task_id,
                role=role,
                existing_material_id=library_material_id,
                registry=registry, recognition_route_id=route.route_id, enable_material_ocr=enable_material_ocr,
            )
        except DomainError as exc:
            _mark_problem_source_failed(
                operation=operation,
                owner_id=current.id,
                error_code=task_facade._detail_error(
                    exc, "problem_source_library_save_failed"
                ),
            )
            raise
        except Exception as exc:
            _mark_problem_source_failed(
                operation=operation,
                owner_id=current.id,
                error_code="problem_source_library_save_failed",
            )
            logger.warning(
                "Problem source library save failed; operation_id=%s exception_type=%s",
                operation.id,
                type(exc).__name__,
            )
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={"code": "problem_source_library_save_failed"},
            ) from None
        effective_material_id = (
            library_material_id
            or (saved_material or {}).get("material_id")
        )
        candidates = _detect_candidates(text)
        payload = {
            **provisional_payload,
            "text": text,
            "library_material_id": effective_material_id,
            "candidates": candidates,
            "source_ref": source_ref,
            "saved_material": saved_material,
            "recognition": descriptor.get("recognition"),
        }
        operation = workflow_repository.update_operation(
            operation.id,
            owner_id=current.id,
            expected_attempt=operation.attempt,
            status="ready", expires_at=time.time() + SOURCE_TTL_SECONDS,
            payload=payload,
        )
        return _problem_source_preflight_response(
            operation=operation,
            workflow_revision=workflow.workflow_revision,
        )
    except DomainError as exc:
        return domain_error_response(exc)


def _mark_problem_source_failed(*, operation, owner_id: str, error_code: str, recognition_failure: dict | None = None) -> None:
    try:
        workflow_repository.update_operation(
            operation.id,
            owner_id=owner_id,
            expected_attempt=operation.attempt,
            status="error",
            error_code=error_code[:128],
            completed_at=time.time(),
            **({"payload": {**operation.payload, "recognition_failure": recognition_failure}} if recognition_failure else {}),
        )
    except Exception:
        return


def _problem_source_preflight_response(*, operation, workflow_revision: int) -> dict:
    payload = dict(operation.payload or {})
    source_ref = dict(payload.get("source_ref") or {})
    candidates = list(payload.get("candidates") or [])
    structure_mode = str(payload.get("structure_mode") or "organized")
    return {
        "status": "ready",
        "source_token": operation.id,
        "source": {
            "kind": payload.get("source_kind"),
            "filename": payload.get("filename"),
            "size_bytes": payload.get("size_bytes"),
            "sha256": payload.get("sha256"),
            "library_material_id": payload.get("library_material_id"),
            "stored_file_id": source_ref.get("stored_file_id"),
        },
        "role": payload.get("role", "problem"),
        "structure_mode": structure_mode,
        "requires_confirmation": (
            structure_mode == "extract_from_source" and bool(candidates)
        ),
        "candidate_summary": {
            "matched": candidates if structure_mode == "organized" else [],
            "possible_matches": candidates if structure_mode != "organized" else [],
            "not_found": [],
            "semantic_match_performed": False,
            "notice": None,
        },
        "base_workflow_revision": payload.get("base_workflow_revision", 0),
        "workflow_revision": workflow_revision,
        "recognition_provider_id": payload.get("recognition_provider_id"),
        "saved_material": payload.get("saved_material"),
        "recognition": payload.get("recognition"),
    }


async def _select_source(
    *, file: UploadFile | None, library_material_id: str | None,
    stored_file_id: str | None = None,
    inline_text: str | None, owner_id: str, registry: ExpertRegistry,
    role: str,
    provider=None,
    document_ocr_available: bool = False,
    save_to_library: bool = False,
    task_id: str | None = None,
) -> dict:
    _accepted_source_extensions(
        role,
        has_vision=(
            document_ocr_available
            or (provider is not None and registry.pick_vision(provider) is not None)
        ),
    )
    selected = (
        int(file is not None)
        + int(bool(stored_file_id))
        + int(bool(library_material_id))
        + int(bool((inline_text or "").strip()))
    )
    if selected != 1:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail={"code": "exactly_one_source_required"})
    if file is not None or stored_file_id:
        max_bytes = question_source_limit(owner_id, MAX_SOURCE_BYTES)
        if provider is None and not document_ocr_available:
            provider = registry.pick_default()
        vision = registry.pick_vision(provider) if provider is not None else None
        vision_error_code = (
            "provider_vision_not_supported"
            if provider is not None
            else "vision_provider_required"
        )
        stored = None
        source_upload = file
        if stored_file_id:
            if task_id is None:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail={"code": "stored_source_task_required"},
                )
            stored = await run_in_threadpool(
                file_repository.get_file,
                file_id=stored_file_id,
                owner_id=owner_id,
            )
            if (
                stored is None
                or stored.assignment_id != task_id
                or stored.kind != "problem_source"
            ):
                raise HTTPException(
                    status.HTTP_404_NOT_FOUND,
                    detail={"code": "stored_source_not_found"},
                )

            class _StoredUpload:
                filename = stored.original_name
                content_type = stored.content_type

            source_upload = _StoredUpload()
        assert source_upload is not None
        _validate_source_upload(
            source_upload,
            role=role,
            has_vision=vision is not None or document_ocr_available,
            vision_error_code=vision_error_code,
            enforce_vision=False,
        )
        if stored is not None:
            storage = get_storage()

            def _read_stored_source() -> bytes:
                with storage.open(stored.storage_key) as stream:
                    return stream.read(max_bytes + 1)

            try:
                body = await run_in_threadpool(_read_stored_source)
            except StorageObjectNotFound:
                raise HTTPException(
                    status.HTTP_404_NOT_FOUND,
                    detail={"code": "stored_source_not_found"},
                ) from None
            except Exception:
                raise HTTPException(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail={"code": "source_preview_storage_unavailable"},
                ) from None
        else:
            assert file is not None
            body = await file.read(max_bytes + 1)
        if not body:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, detail={"code": "source_empty"})
        if len(body) > max_bytes:
            raise HTTPException(
                status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail={"code": "source_too_large", "max_bytes": max_bytes},
            )
        filename = source_file_service.safe_display_name(
            source_upload.filename or "source"
        )
        extension = Path(filename.lower()).suffix
        detected = (await validate_upload_content(
            body, filename, content_type=source_upload.content_type,
            purpose=_source_role_ocr_purpose(role),
        )).content_type
        if detected not in _SOURCE_MIME_TYPES[extension]:
            raise HTTPException(
                status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                detail={
                    "code": "source_content_type_not_allowed",
                    "role": role,
                    "filename": filename,
                },
            )
        descriptor = {
            "kind": "upload", "filename": filename,
            "size_bytes": len(body), "content_type": detected,
            "sha256": hashlib.sha256(body).hexdigest(),
            "stored_file_id": stored.id if stored is not None else None,
            "_body": body,
            "_vision": vision,
            "_vision_error_code": vision_error_code,
            "_stored": stored,
        }
        if save_to_library is True:
            _validate_source_library_format(save=True, filename=filename)
            await run_in_threadpool(knowledge_storage_repository.check_upload_space,
                owner_id=owner_id, sha256=descriptor["sha256"], size_bytes=len(body))
    elif library_material_id:
        from backend.db import course_library_repository

        material = course_library_repository.get_material(
            material_id=library_material_id, owner_id=owner_id
        )
        if material is None:
            raise NotFound("course_material")
        original = file_repository.get_file(file_id=material.stored_file_id, owner_id=owner_id)
        if original is None or original.knowledge_document_id != material.document_id:
            raise NotFound("stored_file")

        class _LibraryUpload:
            filename = original.original_name
            content_type = original.content_type

        _validate_source_upload(_LibraryUpload(), role=role, has_vision=True, enforce_vision=False)
        maximum = upload_limit("knowledge_max_bytes")
        if original.size_bytes > maximum:
            raise HTTPException(413, detail={"code": "source_too_large", "max_bytes": maximum})
        def read_original():
            with get_storage().open(original.storage_key) as stream:
                return stream.read(maximum + 1)
        body = await run_in_threadpool(read_original)
        if (len(body) != original.size_bytes or hashlib.sha256(body).hexdigest() != material.sha256
                or original.sha256 != material.sha256):
            raise HTTPException(422, detail={"code": "recognition_source_mismatch"})
        try:
            validate_upload(upload_role_for_purpose(_source_role_ocr_purpose(role)), original.original_name, body, from_library=True)
        except UploadContractError as exc:
            code = "source_content_type_not_allowed" if exc.code == "submission_source_content_type_mismatch" else exc.code
            raise HTTPException(413 if exc.code.endswith("too_large") or exc.code == "source_docx_limit_exceeded" else 422 if exc.code == "programming_tests_json_invalid" else 415,
                                detail={"code": code, **exc.details}) from None
        descriptor = {
            "kind": "library", "filename": material.filename,
            "size_bytes": material.size_bytes,
            "content_type": material.content_type,
            "sha256": material.sha256,
            "library_material_id": material.material_id,
            "knowledge_document_id": material.document_id,
            "stored_file_id": material.stored_file_id,
        }
        if Path(original.original_name).suffix.lower() == ".docx" or material.content_type in {"application/pdf", "image/png", "image/jpeg", "image/webp", "image/bmp", "image/tiff"}:
            # A library title is editable and need not have a file extension.
            # Decode and persist copies using the owner-bound original's name,
            # while keeping the title in UI/source-reference metadata.
            descriptor.update(_body=body, _recognition_original=True,
                              _original_filename=original.original_name)
    else:
        text = (inline_text or "").strip()
        descriptor = {
            "kind": "inline_text", "filename": "inline-text.txt",
            "size_bytes": len(text.encode("utf-8")), "content_type": "text/plain",
            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "_body": text.encode("utf-8"),
            "_text": text,
        }
    return descriptor


async def _extract_selected_source(
    *, descriptor: dict, registry: ExpertRegistry, role: str, provider=None,
    vision_error_code: str | None = None, stored_file_id: str | None = None,
) -> str:
    """Text-only fallback. Visual business inputs must use the durable adapter."""
    if descriptor["kind"] == "upload" or descriptor.get("_recognition_original"):
        if descriptor.get("content_type") in {"application/pdf", *IMAGE_MEDIA_TYPES.values()}:
            raise RecognitionError("recognition_request_invalid")
        text = await extract_text_from_upload(descriptor["_body"], descriptor.get("_original_filename", descriptor["filename"]),
                                             purpose=_source_role_ocr_purpose(role))
    elif descriptor["kind"] == "library":
        from backend.db.knowledge_repository import list_chunks
        text = "\n\n".join(chunk.content for chunk in list_chunks([descriptor["knowledge_document_id"]]))
    else:
        text = str(descriptor.get("_text") or "")
    if not text.strip():
        raise HTTPException(400, detail={"code": "source_empty"})
    if len(text) > MAX_SOURCE_CHARACTERS:
        raise HTTPException(413, detail={"code": "source_text_too_large"})
    return text


async def _read_source(
    *, file: UploadFile | None, library_material_id: str | None,
    retry_key: str | None = None,
    stored_file_id: str | None = None, inline_text: str | None, owner_id: str,
    registry: ExpertRegistry, role: str, provider=None, task_id: str | None = None,
    route: StageProviderRoute | None = None, enable_material_ocr: bool = False,
    extraction_hint: str = "", reporter=None, save_to_library: bool = False,
) -> tuple[str, dict]:
    if task_id is None:
        raise RecognitionError("recognition_request_invalid")
    route = route or resolve_stage_provider_route(
        owner_id=owner_id, registry=registry, requested_route_id=getattr(provider, "provider_id", None))
    descriptor = await _select_source(
        file=file, library_material_id=library_material_id, stored_file_id=stored_file_id,
        inline_text=inline_text, owner_id=owner_id, registry=registry, role=role,
        provider=route.provider, document_ocr_available=route.is_baidu_ocr, task_id=task_id,
        save_to_library=save_to_library,
    )
    if descriptor["kind"] == "upload" or descriptor.get("_recognition_original"):
        stored_file_id = descriptor.get("stored_file_id") if descriptor["kind"] == "upload" else None
        filename = descriptor.get("_original_filename", descriptor["filename"])
        if stored_file_id is None and (descriptor["kind"] == "upload" or descriptor.get("content_type") == DOCX_MIME):
            stored, _ = await run_in_threadpool(
                source_file_service.persist_problem_source, storage=get_storage(),
                owner_id=owner_id, task_id=task_id, original_name=filename,
                content=descriptor["_body"], content_type=descriptor["content_type"],
            )
            stored_file_id = stored.id
            if descriptor["kind"] == "upload":
                descriptor["stored_file_id"] = stored.id
        result = await read_question_source(
            owner_id=owner_id, task_id=task_id, content=descriptor["_body"],
            filename=filename,
            content_type=descriptor.get("content_type"), route=route, registry=registry,
            stored_file_id=stored_file_id, retry_key=retry_key, fresh_failed_retry=bool(retry_key),
            purpose=_source_role_ocr_purpose(role), extraction_hint=extraction_hint, reporter=reporter,
            allow_vision=role not in {"rubric", "programming_tests"} or enable_material_ocr,
        )
        text = result.text
        descriptor.update(recognition=result.recognition, recognition_stored_file_id=result.stored_file_id)
    else:
        text = await _extract_selected_source(descriptor=descriptor, registry=registry, role=role, provider=provider)
    if len(text) > MAX_SOURCE_CHARACTERS:
        raise HTTPException(413, detail={"code": "source_text_too_large"})
    return text, descriptor


def _validate_source_library_format(*, save: bool, filename: str) -> None:
    """Reject unsupported library originals before OCR or persistent writes."""
    if save is True and Path(filename).suffix.lower() not in KNOWLEDGE_UPLOAD_EXTENSIONS:
        raise HTTPException(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail={
                "code": "source_library_type_not_allowed",
                "accepted_extensions": sorted(KNOWLEDGE_UPLOAD_EXTENSIONS),
            },
        )


async def _save_source_to_library(
    *, save: bool, descriptor: dict, owner_id: str, task_id: str,
    role: str, existing_material_id: str | None,
    registry=None, recognition_route_id: str | None = None, enable_material_ocr: bool = False,
    media_slot_timeout_seconds: float | None = 10,
) -> dict | None:
    if not save:
        return None
    from backend.db import course_library_repository

    if existing_material_id:
        material = course_library_repository.get_material(
            existing_material_id, owner_id
        )
        if material is None:
            raise NotFound("course_material")
        return {**material.public(), "created": False}

    body = descriptor.get("_body")
    if not isinstance(body, bytes) or not body:
        raise InvalidTransition("library_source_bytes_unavailable")
    filename = Path(str(descriptor.get("filename") or "source.txt")).name
    _validate_source_library_format(save=save, filename=filename)
    native_only = role in {"rubric", "programming_tests", "material_import"} and enable_material_ocr is not True
    document = await ingest_document(
        owner_id=owner_id,
        original_name=filename,
        content=body,
        content_type=descriptor.get("content_type"),
        title=Path(filename).stem,
        retention_policy="retained",
        registry=registry, recognition_route_id=None if native_only else recognition_route_id,
        native_only=native_only, media_slot_timeout_seconds=media_slot_timeout_seconds,
    )
    if document.status not in {"ready", "partial", "processing", "failed"}:
        raise InvalidTransition("knowledge_document_not_ready")
    task = task_facade.get_task(task_id=task_id, owner_id=owner_id, full=False)
    category = {
        "reference_answer": "answer",
        "rubric": "rubric",
    }.get(role, "other")
    material, created = course_library_repository.create_material(
        owner_id=owner_id,
        document_id=document.id,
        filename=filename,
        category=category,
        labels=[],
        course_id=task.get("course_id"),
        group_id=None,
    )
    return {**material.public(), "created": created}


def _detect_candidates(text: str) -> list[dict]:
    pattern = re.compile(
        r"(?im)^\s*(?:question\s+|q)?(?P<number>\d+(?:\.\d+)*)\s*[.、):：]\s*(?P<title>[^\n]{0,180})"
    )
    candidates = []
    for index, match in enumerate(pattern.finditer(text[:MAX_SOURCE_CHARACTERS])):
        candidates.append({
            "candidate_id": f"source_candidate_{index + 1}",
            "question_number": match.group("number"),
            "preview": match.group("title").strip()[:180],
            "line_number": text.count("\n", 0, match.start()) + 1,
            "match_kind": "heading", "reason": "Explicit question heading",
        })
    return candidates[:200]


def _validated_question_source_ref(
    *, operation, payload: dict, task_id: str, owner_id: str
) -> dict:
    if operation.status != "ready":
        raise InvalidTransition(
            "Problem source is not ready.", code="problem_source_not_ready"
        )
    source_kind = str(payload.get("source_kind") or "upload")
    raw_ref = payload.get("source_ref")
    if not isinstance(raw_ref, dict):
        if source_kind == "upload":
            raise InvalidTransition(
                "Problem source bytes were not persisted.",
                code="problem_source_not_persisted",
            )
        raw_ref = {}
    ref = {
        "role": str(payload.get("role") or "problem"),
        "source_kind": source_kind,
        "display_name": source_file_service.safe_display_name(
            payload.get("filename") or "source"
        ),
        "source_id": raw_ref.get("source_id"),
        "stored_file_id": raw_ref.get("stored_file_id"),
        "source_operation_id": operation.id,
        "source_attempt": operation.attempt,
        "library_material_id": payload.get("library_material_id"),
        "knowledge_document_id": raw_ref.get("knowledge_document_id"),
    }
    if source_kind == "upload":
        source_id = ref["source_id"]
        file_id = ref["stored_file_id"]
        if not isinstance(source_id, str) or not isinstance(file_id, str):
            raise InvalidTransition(
                "Problem source bytes were not persisted.",
                code="problem_source_not_persisted",
            )
        source = source_outcome_repository.get_source(
            source_id, owner_id=owner_id
        )
        stored = file_repository.get_file(file_id=file_id, owner_id=owner_id)
        if (
            source.assignment_id != task_id
            or source.operation_id != operation.id
            or source.attempt != operation.attempt
            or source.stored_file_id != file_id
            or stored is None
            or stored.assignment_id != task_id
            or stored.kind != "problem_source"
        ):
            raise NotFound("problem_source")
    elif source_kind == "library":
        from backend.db import course_library_repository

        material_id = ref["library_material_id"]
        if not isinstance(material_id, str):
            raise NotFound("problem_source")
        material = course_library_repository.get_material(material_id, owner_id)
        if material is None:
            raise NotFound("problem_source")
        clone_id = ref["stored_file_id"] if ref.get("source_id") and ref["stored_file_id"] != material.stored_file_id else None
        if clone_id:
            clone = file_repository.get_file(file_id=clone_id, owner_id=owner_id)
            original_source = source_outcome_repository.get_source(ref["source_id"], owner_id=owner_id)
            if (clone is None or clone.assignment_id != task_id or clone.kind != "problem_source" or clone.sha256 != material.sha256
                    or original_source.assignment_id != task_id
                    or original_source.operation_id != operation.id or original_source.attempt != operation.attempt
                    or original_source.stored_file_id != clone_id):
                raise NotFound("problem_source")
        ref.update(stored_file_id=clone_id or material.stored_file_id, knowledge_document_id=material.document_id)
        if material.stored_file_id is not None:
            stored = file_repository.get_file(
                file_id=material.stored_file_id, owner_id=owner_id
            )
            if (
                stored is None
                or stored.knowledge_document_id != material.document_id
                or stored.assignment_id is not None
            ):
                raise NotFound("problem_source")
    else:
        ref.update(source_id=None, stored_file_id=None)
    if ref.get("stored_file_id"):
        original = file_repository.get_file(file_id=ref["stored_file_id"], owner_id=owner_id)
        maximum = (upload_limit("knowledge_max_bytes") if source_kind == "library"
                   else question_source_limit(owner_id, MAX_SOURCE_BYTES))
        if original is None or original.size_bytes > maximum:
            raise ValidationError("The saved source exceeds the supported limit.", code="source_too_large")
        with get_storage().open(original.storage_key) as stream:
            body = stream.read(maximum + 1)
        if len(body) != original.size_bytes or hashlib.sha256(body).hexdigest() != original.sha256:
            raise ValidationError("The saved original changed.", code="recognition_source_mismatch")
        try:
            validate_upload(upload_role_for_purpose(_source_role_ocr_purpose(ref["role"])),
                            stored.original_name if source_kind == "library" else original.original_name, body,
                            from_library=source_kind == "library")
        except UploadContractError as exc:
            raise ValidationError("The saved source is not allowed for this role.", code=exc.code, details=exc.details) from None
    return ref


@router.post("/{task_id}/question-preparation/jobs")
async def start_question_preparation(
    task_id: str,
    request: StartQuestionPreparationRequest,
    background_tasks: BackgroundTasks,
    current: User = Depends(require_teacher),
    registry: ExpertRegistry = Depends(get_scoped_expert_registry),
):
    return await _start_question_preparation(
        task_id=task_id,
        request=request,
        background_tasks=background_tasks,
        current=current,
        registry=registry,
        allow_prepared_source_reuse=False,
    )


async def _start_question_preparation(
    *,
    task_id: str,
    request: StartQuestionPreparationRequest,
    background_tasks: BackgroundTasks,
    current: User,
    registry: ExpertRegistry,
    allow_prepared_source_reuse: bool,
    input_workflow_revision: int | None = None,
    retry_source_contract: Mapping[str, Any] | None = None,
    acknowledged_restart_from: str | None = None,
    retry_origin_id: str | None = None,
    automatic_recovery_attempt: int = 0,
    continuation_checkpoint: dict | None = None,
    use_current_configuration: bool = False,
    enable_material_ocr: bool = False,
    manual_saved_sources: dict | None = None,
):
    # Kept in the endpoint signature for API compatibility. Question
    # preparation is published only to the durable workflow worker below.
    del background_tasks
    try:
        if manual_saved_sources is not None or (retry_source_contract is not None and (
                "manual_saved_sources" in retry_source_contract or retry_source_contract.get("question_preparation_version") != 2)):
            raise InvalidTransition("Saved-text AI recovery has been retired.", code="saved_text_recovery_retired")
        workflow = workflow_repository.get_live_workflow(
            task_id, owner_id=current.id
        )
        task = task_facade.get_task(task_id=task_id, owner_id=current.id, full=False)
        may_supersede_raw_generation = (
            request.replace_confirmed or not bool(task.get("problem_count"))
        )
        replacement_file_ids = (
            source_storage_repository.replacement_source_file_ids(
                assignment_id=task_id,
                owner_id=current.id,
                operation_id=workflow.extract_job_id,
                family="problem",
            )
            if may_supersede_raw_generation
            else ()
        )
        recognition_provider_id, route = _resolve_recognition_provider(
            owner_id=current.id,
            registry=registry,
            requested_provider_id=request.recognition_provider_id,
        )
        provider_configuration_fingerprint = (
            stage_provider_configuration_fingerprint(
                owner_id=current.id,
                route=route,
                registry=registry,
            )
        )
        sources = []
        source_fingerprints = []
        job_source_refs: list[dict] = []
        job_artifact_refs: list[str] = []
        for token in request.source_tokens:
            operation = workflow_repository.get_operation(token, owner_id=current.id)
            if operation.assignment_id != task_id or operation.operation_type != "problem_source":
                raise NotFound("problem_source")
            payload = dict(operation.payload or {})
            if (
                not allow_prepared_source_reuse
                and operation.expires_at
                and operation.expires_at < time.time()
            ):
                raise InvalidTransition("Problem source expired.", code="stale_revision")
            source_ref = _validated_question_source_ref(
                operation=operation,
                payload=payload,
                task_id=task_id,
                owner_id=current.id,
            )
            draft = ProblemSourceDraft(
                source_token=operation.id, task_id=task_id, owner_id=current.id,
                role=payload.get("role", "problem"),
                source_kind=payload.get("source_kind", "upload"),
                structure_mode=payload.get("structure_mode", "organized"),
                extraction_hint=payload.get("extraction_hint", ""),
                filename=payload.get("filename", "source.txt"),
                content_type=payload.get("content_type") or "text/plain",
                size_bytes=int(payload.get("size_bytes") or 0),
                content_sha256=payload.get("sha256", operation.input_hash),
                library_material_id=payload.get("library_material_id"),
                recognition=payload.get("recognition"),
                recognition_requires_review=recognition_requires_confirmation(payload.get("recognition")),
                base_workflow_revision=int(payload.get("base_workflow_revision") or 0),
                resident_bytes=len(str(payload.get("text") or "").encode("utf-8")),
                candidates=list(payload.get("candidates") or []),
                expires_at=operation.expires_at or time.time() + SOURCE_TTL_SECONDS,
            )
            source_ref["content_sha256"] = draft.content_sha256
            source_ref["prepared_text_sha256"] = hashlib.sha256(
                str(payload.get("text") or "").encode("utf-8")
            ).hexdigest()
            if (
                not allow_prepared_source_reuse
                and draft.base_workflow_revision != request.expected_workflow_revision
            ):
                raise VersionConflict(
                    "A selected problem source was prepared from an older task version.",
                    code="stale_revision",
                )
            sources.append((draft, str(payload.get("text") or ""), payload))
            source_fingerprints.append(operation.input_hash)
            job_source_refs.append(source_ref)
            if (
                source_ref["source_kind"] == "upload"
                and isinstance(source_ref.get("stored_file_id"), str)
            ):
                job_artifact_refs.append(source_ref["stored_file_id"])
        validate_preparation_source_roles(draft.role for draft, _, _ in sources)
        ordered_source_inputs = [
            {
                "source_token": draft.source_token,
                "source_fingerprint": fingerprint,
                "role": draft.role,
            }
            for (draft, _text, _payload), fingerprint in zip(
                sources,
                source_fingerprints,
                strict=True,
            )
        ]
        source_content_hashes = {
            draft.source_token: draft.content_sha256
            for draft, _text, _payload in sources
        }
        source_text_hashes = {
            draft.source_token: hashlib.sha256(text.encode("utf-8")).hexdigest()
            for draft, text, _payload in sources
        }
        prepared_source_provider_ids = sorted({
            str(payload.get("recognition_provider_id"))
            for _draft, _text, payload in sources
            if payload.get("recognition_provider_id")
        })
        if allow_prepared_source_reuse:
            frozen = dict(retry_source_contract or {})
            if (
                frozen.get("source_tokens") != request.source_tokens
                or frozen.get("source_refs") != job_source_refs
                or frozen.get("source_content_hashes") != source_content_hashes
                or frozen.get("source_text_hashes") != source_text_hashes
                or frozen.get("prepared_source_provider_ids")
                != prepared_source_provider_ids
            ):
                raise InvalidTransition(
                    "Prepared question sources changed before retry.",
                    code="question_preparation_retry_source_unavailable",
                )
            if not use_current_configuration and (
                frozen.get("recognition_provider_id")
                != recognition_provider_id
                or frozen.get("provider_configuration_fingerprint")
                != provider_configuration_fingerprint
                or frozen.get("provider_capability")
                != ("ocr" if route.is_baidu_ocr else "text")
            ):
                raise InvalidTransition(
                    "The original question-preparation provider changed.",
                    code=(
                        "question_preparation_provider_configuration_changed"
                    ),
                )
        logical_input_revision = (
            request.expected_workflow_revision
            if input_workflow_revision is None
            else input_workflow_revision
        )
        if logical_input_revision < 0:
            raise ValidationError(
                "The question-preparation input revision is invalid.",
                code="stale_revision",
            )
        previous_input = retry_source_contract or {}
        restart_origin = acknowledged_restart_from or previous_input.get("acknowledged_restart_from")
        # Returning to an earlier model must inherit the latest retry's results,
        # even when an older attempt used the exact same provider configuration.
        model_retry_origin = previous_input.get("model_retry_origin")
        if retry_origin_id and (
            previous_input.get("recognition_provider_id") != recognition_provider_id
            or previous_input.get("provider_configuration_fingerprint") != provider_configuration_fingerprint
        ):
            model_retry_origin = retry_origin_id
        manual_retry_origin = retry_origin_id if not automatic_recovery_attempt else None
        # Consent belongs to this immutable set of sources. Never infer it from
        # a model change, an error code or an acknowledgement about billing.
        material_ocr = previous_input.get("enable_material_ocr") is True or (
            bool(manual_retry_origin) and enable_material_ocr is True
        )
        operation_hash = _question_preparation_input_hash(
            ordered_source_inputs=ordered_source_inputs,
            logical_input_revision=logical_input_revision,
            replace_confirmed=request.replace_confirmed,
            generation_policy=request.generation_policy,
            generation_language=request.generation_language,
            score_policy=request.score_policy.model_dump(mode="json"),
            recognition_provider_id=recognition_provider_id,
            provider_configuration_fingerprint=(
                provider_configuration_fingerprint
            ),
            acknowledged_restart_from=restart_origin,
            model_retry_origin=model_retry_origin,
            manual_retry_origin=manual_retry_origin,
            enable_material_ocr=material_ocr,
        )
        replay = task_facade.find_task_operation(
            task_id=task_id, owner_id=current.id,
            operation_type="question_preparation", input_hash=operation_hash,
        )
        if replay is not None:
            # A repeated start request is only an idempotency lookup. Failed
            # work may advance an attempt solely through the explicit retry
            # endpoint, which first validates its frozen prepared sources.
            if replay.status == "error" and not allow_prepared_source_reuse:
                return _failed_question_preparation_replay_response(replay)
            if not task_facade._operation_is_retryable(replay):
                if replay.status == "error":
                    return _failed_question_preparation_replay_response(replay)
                return {
                    "status": task_facade._operation_state(replay),
                    "task_id": task_id, "job_id": replay.id,
                    "workflow_revision": workflow.workflow_revision,
                }
        claim_base_revision = task_facade.retryable_operation_claim_revision(
            workflow=workflow, replay=replay,
            requested_revision=request.expected_workflow_revision,
        )
        if task.get("problem_count") and not request.replace_confirmed:
            task_facade._raise_replacement_confirmation_required()
        if not allow_prepared_source_reuse and any(
            payload.get("recognition_provider_id") != recognition_provider_id
            for _draft, _text, payload in sources
        ):
            raise ValidationError(
                "Problem sources were prepared with a different model.",
                code="recognition_provider_changed",
            )
        workflow, active = task_facade._ensure_no_other_active_operation(
            task_id=task_id, owner_id=current.id,
            operation_type="question_preparation", input_hash=operation_hash,
            allow_supersede=request.replace_confirmed,
        )
        if active is not None:
            return {
                "status": "already_running", "task_id": task_id,
                "job_id": active.id,
                "workflow_revision": workflow.workflow_revision,
            }
        # A retry must retain the original OCR identity, including legacy
        # timeouts, so a deployment cannot bypass a pending provider submit.
        timeout_contract = (replay.payload or {}) if replay is not None else retry_source_contract
        inherited_from = (replay.payload or {}).get("retry_origin_id") if replay is not None else retry_origin_id
        operation_payload = {
            "question_preparation_version": 2,
            **({"retry_origin_id": inherited_from} if inherited_from else {}),
            **({"automatic_recovery_attempt": automatic_recovery_attempt} if automatic_recovery_attempt else {}),
            **({"model_retry_origin": model_retry_origin} if model_retry_origin else {}),
            **({"enable_material_ocr": True} if material_ocr else {}),
            **({"manual_retry_origin": manual_retry_origin} if manual_retry_origin else {}),
            **({"acknowledged_restart_from": restart_origin} if restart_origin else {}),
            "contract_version": 1,
            "owner_id": current.id,
            "task_id": task_id,
            "operation_type": "question_preparation",
            "input_hash": operation_hash,
            "source_tokens": request.source_tokens,
            "source_refs": job_source_refs,
            "source_content_hashes": source_content_hashes,
            "source_text_hashes": source_text_hashes,
            "requested_workflow_revision": logical_input_revision,
            "base_workflow_revision": claim_base_revision,
            "claimed_workflow_revision": claim_base_revision + 1,
            "replace_confirmed": request.replace_confirmed,
            "generation_policy": request.generation_policy,
            **({"generation_language": request.generation_language} if request.generation_language else {}),
            "score_policy": request.score_policy.model_dump(mode="json"),
            "recognition_provider_id": recognition_provider_id,
            "recognition_timeout_profile": (
                timeout_contract.get("recognition_timeout_profile")
                if timeout_contract is not None else SOURCE_TIMEOUT_PROFILE
            ),
            "recognition_execution_scope": (
                timeout_contract.get("recognition_execution_scope")
                if timeout_contract is not None else f"{task_id}:{operation_hash}"
            ),
            "provider_configuration_fingerprint": (
                provider_configuration_fingerprint
            ),
            "provider_capability": "ocr" if route.is_baidu_ocr else "text",
            "prepared_source_provider_ids": prepared_source_provider_ids,
        }
        job, published, claimed_revision = (
            task_facade.publish_checkpointed_operation_atomic(
                task_id=task_id,
                owner_id=current.id,
                operation_type="question_preparation",
                input_hash=operation_hash,
                expected_workflow_revision=claim_base_revision,
                operation_payload=operation_payload,
                initial_checkpoint_stage="sources_validated",
                initial_checkpoint={
                    **(continuation_checkpoint or {}),
                    "contract_version": 1,
                    "incremental_version": 1,
                    "preparation_counts": {"questions": 0, "stems": 0, "reference_answers": 0, "rubrics": 0},
                    "stage": "sources_validated",
                    "base_workflow_revision": claim_base_revision,
                    "claimed_workflow_revision": claim_base_revision + 1,
                    "provider_record_id": recognition_provider_id,
                    "source_content_hashes": operation_payload[
                        "source_content_hashes"
                    ],
                    "source_text_hashes": operation_payload[
                        "source_text_hashes"
                    ],
                    "source_refs": job_source_refs,
                    "source_ids": [
                        ref["source_id"]
                        for ref in job_source_refs
                        if isinstance(ref.get("source_id"), str)
                    ],
                    "stored_file_ids": [
                        ref["stored_file_id"]
                        for ref in job_source_refs
                        if isinstance(ref.get("stored_file_id"), str)
                    ],
                    "question_ids": [],
                    "completed_question_ids": [],
                    "failed_question_ids": [],
                    "provider_inflight_question_ids": [],
                    "base_provider_inflight_stage": None,
                    "question_artifact_ids": {},
                },
                artifact_refs=list(dict.fromkeys(job_artifact_refs)),
                workflow_changes={
                    "presentation_status": "extracting_problems",
                    "active_operation": "question_preparation",
                    "error_code": None,
                    "last_failed_job_id": None,
                    "question_recognition_provider_id": (
                        recognition_provider_id
                    ),
                },
                workflow_job_id_fields=("active_job_id", "extract_job_id"),
                replacement_file_ids=replacement_file_ids,
                retry_observed_operation_id=(
                    replay.id if replay is not None else None
                ),
                retry_observed_attempt=(
                    replay.attempt if replay is not None else None
                ),
            )
        )
        if not published:
            return {
                "status": task_facade._operation_state(job),
                "task_id": task_id,
                "job_id": job.id,
                "workflow_revision": claimed_revision,
            }
        remove_reporter(job.id)
        return {
            "status": "started", "task_id": task_id, "job_id": job.id,
            "source_count": len(sources), "operation": "question_preparation",
            "progress_contract_version": 1,
            "recognition_provider_id": recognition_provider_id,
            "workflow_revision": claimed_revision,
        }
    except DomainError as exc:
        return domain_error_response(exc)


def _question_preparation_recovery_revision(
    operation: workflow_repository.WorkflowOperationRecord,
) -> int | None:
    base = (operation.payload or {}).get("base_workflow_revision")
    if isinstance(base, bool) or not isinstance(base, int):
        return None
    # Publishing advances once; an explicit stop advances once more. Neither
    # change is a teacher edit. Any additional revision must still be rejected.
    return base + 1 + int(operation.error_code == "operation_cancelled")


@router.post("/{task_id}/question-preparation/{job_id}/manual-review")
async def manually_complete_question_preparation(
    task_id: str, job_id: str, request: ManualQuestionPreparationRequest,
    current: User = Depends(require_teacher),
):
    from backend.services.question_preparation_manual import recover_manual_question_packages
    try:
        workflow = workflow_repository.get_live_workflow(task_id, owner_id=current.id)
        failed = workflow_repository.get_operation(job_id, owner_id=current.id)
        if failed.assignment_id != task_id or failed.operation_type != "question_preparation":
            raise NotFound("question_preparation")
        count_pending = (
            (failed.checkpoint or {}).get("manual_question_count_required") is True
            and workflow.presentation_status == "problems_ready"
            and workflow.extract_job_id == failed.id
            and workflow.last_failed_job_id is None
        )
        if (failed.status != "error" or (workflow.last_failed_job_id != failed.id and not count_pending)
                or workflow.active_job_id):
            raise InvalidTransition("Only the latest failed preparation can be completed manually.",
                                    code="question_preparation_manual_unavailable")
        if (workflow.workflow_revision != request.expected_workflow_revision
                or (not count_pending and workflow.workflow_revision != _question_preparation_recovery_revision(failed))):
            raise VersionConflict("The task changed after question preparation.", code="stale_revision")
        checkpoint = failed.checkpoint or {}
        if "manual_saved_sources" in (failed.payload or {}) or (failed.payload or {}).get("question_preparation_version") != 2:
            raise InvalidTransition("Saved-text AI recovery has been retired.", code="saved_text_recovery_retired")
        validate_preparation_source_roles(ref.get("role") for ref in (failed.payload or {}).get("source_refs", [])
                                          if isinstance(ref, dict))
        has_checkpoint = (checkpoint.get("questions_extracted_artifact_id") or checkpoint.get("incremental_saving_units")
                          or checkpoint.get("incremental_view_from_units"))
        if has_checkpoint:
            packages, missing = await run_in_threadpool(recover_manual_question_packages, failed)
        else:
            # Even a stop before the first worker checkpoint must retain
            # the explicit target list/teacher outline from frozen inputs.
            from backend.services.question_preparation_manual import initial_manual_question_packages
            packages = await run_in_threadpool(initial_manual_question_packages, failed)
            missing = list(packages)
        if request.question_count is not None:
            # A saved checkpoint can contain no questions after all extraction
            # fails. Only verified rows, including material-only/target rows,
            # prohibit creating blanks; artifact presence alone does not.
            if packages:
                raise InvalidTransition("Verified question drafts already exist; edit them in review.")
            from backend.services.question_preparation_manual import blank_manual_question_packages
            packages = blank_manual_question_packages(failed, request.question_count)
            missing = list(packages)
        elif count_pending and not packages:
            return {"status": "ready_for_review", "task_id": task_id,
                    "workflow_revision": workflow.workflow_revision, "first_question_id": None}
        revision = task_facade._replace_draft_questions(
            task_id, current.id, packages, workflow.problem_file_name or "",
            expected_workflow_revision=request.expected_workflow_revision,
            replace_confirmed=bool((failed.payload or {}).get("replace_confirmed")),
            operation_id=failed.id, expected_operation_attempt=failed.attempt,
            expected_checkpoint_revision=failed.checkpoint_revision,
            operation_checkpoint={**(failed.checkpoint or {}), "manual_completion_question_ids": missing,
                                  "manual_question_count_required": not packages},
            operation_artifact_refs=failed.artifact_refs,
            recognition_provider_id=(failed.payload or {}).get("recognition_provider_id"),
            manual_recovery=True,
        )
        return {"status": "ready_for_review", "task_id": task_id,
                "workflow_revision": revision, "first_question_id": next(iter(missing or packages), None)}
    except DomainError as exc:
        return domain_error_response(exc)


@router.post("/{task_id}/question-preparation/{job_id}/retry")
async def retry_question_preparation(
    task_id: str,
    job_id: str,
    request: RetryQuestionPreparationRequest,
    background_tasks: BackgroundTasks,
    current: User = Depends(require_teacher),
    registry: ExpertRegistry = Depends(get_scoped_expert_registry),
):
    """Retry the failed generation stage from its durable prepared sources."""
    return await _retry_question_preparation(task_id, job_id, request, background_tasks, current, registry)


async def _retry_question_preparation(task_id, job_id, request, background_tasks, current, registry, *, automatic=False):
    try:
        workflow = workflow_repository.get_live_workflow(
            task_id, owner_id=current.id
        )
        failed = workflow_repository.get_operation(job_id, owner_id=current.id)
        if (
            failed.assignment_id != task_id
            or failed.operation_type != "question_preparation"
        ):
            raise NotFound("question_preparation")
        if failed.status != "error" or workflow.last_failed_job_id != failed.id:
            raise InvalidTransition(
                "Only the task's latest failed question preparation can be retried.",
                code="question_preparation_retry_not_available",
            )
        submission_uncertain = bool(
            failed.error_code == "provider_submit_uncertain"
            or (failed.checkpoint or {}).get("incremental_inflight_units")
            or (failed.checkpoint or {}).get("base_provider_inflight_stage")
            or list(
                (failed.checkpoint or {}).get(
                    "provider_inflight_question_ids"
                )
                or []
            )
        )
        if workflow.workflow_revision != request.expected_workflow_revision:
            raise VersionConflict(
                "The task changed before question preparation retry.",
                code="stale_revision",
            )
        payload = dict(failed.payload or {})
        if "manual_saved_sources" in payload or payload.get("question_preparation_version") != 2:
            raise InvalidTransition("Saved-text AI recovery has been retired.", code="saved_text_recovery_retired")
        if (not automatic and not request.enable_material_ocr and not payload.get("enable_material_ocr")
                and (failed.error_code == "material_ocr_confirmation_required"
                     or (getattr(failed, "progress", None) or {}).get("material_ocr_required"))):
            raise InvalidTransition("Allow visual recognition or supply text.", code="material_ocr_confirmation_required")
        frozen_provider_id = payload.get("recognition_provider_id")
        if not isinstance(frozen_provider_id, str) or not frozen_provider_id:
            raise InvalidTransition(
                "The failed question-preparation provider is unavailable.",
                code="question_preparation_retry_source_unavailable",
            )
        if (
            not request.use_current_configuration
            and
            request.recognition_provider_id is not None
            and request.recognition_provider_id != frozen_provider_id
        ):
            raise InvalidTransition(
                "Question preparation retry must use the original provider.",
                code=(
                    "question_preparation_provider_configuration_changed"
                ),
            )
        if workflow.workflow_revision != _question_preparation_recovery_revision(failed):
            raise VersionConflict(
                "The task changed after the failed question preparation.",
                code="stale_revision",
            )
        source_tokens = [
            str(token)
            for token in payload.get("source_tokens") or []
            if isinstance(token, str) and token
        ]
        if not source_tokens:
            raise InvalidTransition(
                "Prepared question sources are unavailable for retry.",
                code="question_preparation_retry_source_unavailable",
            )
        retry_request = StartQuestionPreparationRequest(
            generation_language=payload.get("generation_language"),
            source_tokens=source_tokens,
            expected_workflow_revision=workflow.workflow_revision,
            replace_confirmed=bool(payload.get("replace_confirmed")),
            score_policy=QuestionScorePolicy.model_validate(
                payload.get("score_policy") or {}
            ),
            recognition_provider_id=(request.recognition_provider_id or frozen_provider_id),
        )
        original_input_revision = payload.get("requested_workflow_revision")
        if (
            isinstance(original_input_revision, bool)
            or not isinstance(original_input_revision, int)
            or original_input_revision < 0
        ):
            raise InvalidTransition(
                "The failed question-preparation input is unavailable.",
                code="question_preparation_retry_source_unavailable",
            )
        from backend.services.workflow_deadlines import continuation_checkpoint
        response = await _start_question_preparation(
            task_id=task_id,
            request=retry_request,
            background_tasks=background_tasks,
            current=current,
            registry=registry,
            allow_prepared_source_reuse=True,
            input_workflow_revision=original_input_revision,
            retry_source_contract=payload,
            retry_origin_id=failed.id,
            automatic_recovery_attempt=(failed.payload or {}).get("automatic_recovery_attempt", 0) + 1 if automatic else 0,
            continuation_checkpoint=continuation_checkpoint(failed) if automatic else None,
            use_current_configuration=request.use_current_configuration,
            enable_material_ocr=request.enable_material_ocr,
            # Acknowledged uncertainty starts a distinct operation, preserving the
            # original evidence and never weakening automatic replay protection.
            acknowledged_restart_from=(f"{failed.id}:{failed.attempt}" if submission_uncertain or
                (failed.error_code == "operation_cancelled" and request.acknowledge_possible_duplicate_call) else None),
        )
        if isinstance(response, dict):
            return {**response, "reused_prepared_sources": True}
        return response
    except DomainError as exc:
        return domain_error_response(exc)


def _question_preparation_recovery_error(
    message: str,
    *,
    code: str = "question_preparation_contract_invalid",
) -> ValidationError:
    return ValidationError(message, code=code)


def _merge_question_preparation_checkpoint_progress(
    snapshot: Mapping[str, Any],
    checkpoint: Mapping[str, Any],
) -> dict[str, Any]:
    """Keep persisted per-major counters authoritative across worker restarts."""

    merged = dict(snapshot)
    if checkpoint.get("incremental_version") == 1:
        merged["preparation_counts"] = dict(checkpoint.get("preparation_counts") or {})
        merged["preparation_review"] = list(checkpoint.get("preparation_review") or [])
        merged["preparation_review_summary"] = dict(checkpoint.get("preparation_review_summary") or {})
        merged["stage_sequence"] = []
        return merged
    if "generation_question_ids" not in checkpoint:
        return merged
    generation_ids = list(checkpoint.get("generation_question_ids") or [])
    completed_ids = list(checkpoint.get("completed_question_ids") or [])
    failed_ids = list(checkpoint.get("failed_question_ids") or [])
    inflight_ids = list(
        checkpoint.get("provider_inflight_question_ids") or []
    )
    merged.update({
        "total_questions": len(generation_ids),
        "completed_question_ids": completed_ids,
        "failed_question_ids": failed_ids,
        "active_question_ids": inflight_ids,
        "question_error_codes": dict(
            checkpoint.get("question_error_codes") or {}
        ),
    })
    if checkpoint.get("updated_at") is not None:
        merged["last_activity_at"] = checkpoint["updated_at"]
    stage_metrics = dict(merged.get("stage_metrics") or {})
    stage_metrics.update({
        "solution_total_questions": len(generation_ids),
        "solution_completed_questions": len(completed_ids),
        "solution_failed_questions": len(failed_ids),
    })
    merged["stage_metrics"] = stage_metrics
    return merged


def _rehydrate_question_preparation_inputs(operation):
    """Rebuild request-independent inputs from one frozen durable operation."""

    payload = dict(operation.payload or {})
    if "manual_saved_sources" in payload or payload.get("question_preparation_version") != 2:
        raise InvalidTransition("Saved-text AI recovery has been retired.", code="saved_text_recovery_retired")
    if (
        payload.get("contract_version") != 1
        or payload.get("owner_id") != operation.owner_id
        or payload.get("task_id") != operation.assignment_id
        or payload.get("operation_type") != "question_preparation"
        or payload.get("input_hash") != operation.input_hash
    ):
        raise _question_preparation_recovery_error(
            "The question-preparation operation contract is invalid."
        )

    source_tokens = payload.get("source_tokens")
    source_refs = payload.get("source_refs")
    source_hashes = payload.get("source_content_hashes")
    source_text_hashes = payload.get("source_text_hashes")
    generation_policy = payload.get("generation_policy")
    generation_language = payload.get("generation_language")
    replace_confirmed = payload.get("replace_confirmed")
    if (
        not isinstance(source_tokens, list)
        or not 1 <= len(source_tokens) <= 20
        or any(not isinstance(token, str) or not token for token in source_tokens)
        or len(source_tokens) != len(set(source_tokens))
        or not isinstance(source_refs, list)
        or len(source_refs) != len(source_tokens)
        or not isinstance(source_hashes, dict)
        or not isinstance(source_text_hashes, dict)
        or generation_policy != "complete_required_materials"
        or generation_language not in {None, "zh", "en"}
        or not isinstance(replace_confirmed, bool)
    ):
        raise _question_preparation_recovery_error(
            "The frozen question sources are invalid."
        )

    recognition_provider_id = payload.get("recognition_provider_id")
    if not isinstance(recognition_provider_id, str) or not recognition_provider_id:
        raise _question_preparation_recovery_error(
            "The frozen recognition provider is invalid."
        )
    registry = task_facade._registry_for_owner(operation.owner_id)
    route = resolve_stage_provider_route(
        owner_id=operation.owner_id,
        registry=registry,
        requested_route_id=recognition_provider_id,
    )
    expected_capability = "ocr" if route.is_baidu_ocr else "text"
    frozen_provider_fingerprint = payload.get(
        "provider_configuration_fingerprint"
    )
    if (
        route.route_id != recognition_provider_id
        or payload.get("provider_capability") != expected_capability
    ):
        raise _question_preparation_recovery_error(
            "The frozen recognition provider capability changed.",
            code="recognition_provider_not_enabled",
        )
    current_provider_fingerprint = stage_provider_configuration_fingerprint(
        owner_id=operation.owner_id,
        route=route,
        registry=registry,
    )
    if (
        not isinstance(frozen_provider_fingerprint, str)
        or not re.fullmatch(r"[0-9a-f]{64}", frozen_provider_fingerprint)
        or current_provider_fingerprint != frozen_provider_fingerprint
    ):
        raise _question_preparation_recovery_error(
            "The recognition provider configuration changed after publication.",
            code="question_preparation_provider_configuration_changed",
        )

    sources: list[tuple[ProblemSourceDraft, str, dict[str, Any]]] = []
    source_fingerprints: list[str] = []
    for token, frozen_ref in zip(source_tokens, source_refs, strict=True):
        if not isinstance(frozen_ref, dict):
            raise _question_preparation_recovery_error(
                "A frozen question source reference is invalid."
            )
        try:
            source_operation = workflow_repository.get_operation(
                token,
                owner_id=operation.owner_id,
            )
            if (
                source_operation.assignment_id != operation.assignment_id
                or source_operation.operation_type != "problem_source"
            ):
                raise NotFound("problem_source")
            source_payload = dict(source_operation.payload or {})
            if _source_fingerprint(source_payload) != source_operation.input_hash:
                raise NotFound("problem_source")
            current_ref = _validated_question_source_ref(
                operation=source_operation,
                payload=source_payload,
                task_id=operation.assignment_id,
                owner_id=operation.owner_id,
            )
        except DomainError as exc:
            raise _question_preparation_recovery_error(
                "A frozen question source is no longer available.",
                code="question_preparation_source_unavailable",
            ) from exc

        frozen_sha = source_hashes.get(token)
        frozen_text_sha = source_text_hashes.get(token)
        actual_sha = source_payload.get("sha256", source_operation.input_hash)
        if (
            frozen_ref.get("source_operation_id") != source_operation.id
            or frozen_ref.get("source_attempt") != source_operation.attempt
            or frozen_ref.get("role") != current_ref.get("role")
            or frozen_ref.get("source_kind") != current_ref.get("source_kind")
            or frozen_ref.get("source_id") != current_ref.get("source_id")
            or frozen_ref.get("stored_file_id")
            != current_ref.get("stored_file_id")
            or frozen_ref.get("library_material_id")
            != current_ref.get("library_material_id")
            or not isinstance(frozen_sha, str)
            or not frozen_sha
            or frozen_ref.get("content_sha256") != frozen_sha
            or actual_sha != frozen_sha
            or not isinstance(frozen_text_sha, str)
            or not frozen_text_sha
            or frozen_ref.get("prepared_text_sha256") != frozen_text_sha
        ):
            raise _question_preparation_recovery_error(
                "A frozen question source changed after publication.",
                code="question_preparation_source_unavailable",
            )
        text = source_payload.get("text")
        if not isinstance(text, str) or (not text.strip() and not source_payload.get("recognition_pending")):
            raise _question_preparation_recovery_error(
                "A frozen question source has no recoverable text.",
                code="question_preparation_source_unavailable",
            )
        if hashlib.sha256(text.encode("utf-8")).hexdigest() != frozen_text_sha:
            raise _question_preparation_recovery_error(
                "A frozen question source's prepared text changed.",
                code="question_preparation_source_unavailable",
            )
        draft = ProblemSourceDraft(
            source_token=source_operation.id,
            task_id=operation.assignment_id,
            owner_id=operation.owner_id,
            role=source_payload.get("role", "problem"),
            source_kind=source_payload.get("source_kind", "upload"),
            structure_mode=source_payload.get("structure_mode", "organized"),
            extraction_hint=source_payload.get("extraction_hint", ""),
            filename=source_payload.get("filename", "source.txt"),
            content_type=source_payload.get("content_type") or "text/plain",
            size_bytes=int(source_payload.get("size_bytes") or 0),
            content_sha256=frozen_sha,
            library_material_id=source_payload.get("library_material_id"),
            recognition=source_payload.get("recognition"),
            recognition_requires_review=recognition_requires_confirmation(source_payload.get("recognition")),
            base_workflow_revision=int(
                source_payload.get("base_workflow_revision") or 0
            ),
            resident_bytes=len(text.encode("utf-8")),
            candidates=list(source_payload.get("candidates") or []),
            expires_at=(
                source_operation.expires_at
                or time.time() + SOURCE_TTL_SECONDS
            ),
        )
        sources.append((draft, text, source_payload))
        source_fingerprints.append(source_operation.input_hash)

    prepared_provider_ids = payload.get("prepared_source_provider_ids")
    actual_prepared_provider_ids = sorted({
        str(source_payload.get("recognition_provider_id"))
        for _draft, _text, source_payload in sources
        if source_payload.get("recognition_provider_id")
    })
    if (
        not isinstance(prepared_provider_ids, list)
        or prepared_provider_ids != actual_prepared_provider_ids
    ):
        raise _question_preparation_recovery_error(
            "A prepared source's recognition provider changed.",
            code="question_preparation_source_unavailable",
        )

    base_revision = payload.get("base_workflow_revision")
    claimed_revision = payload.get("claimed_workflow_revision")
    requested_revision = payload.get("requested_workflow_revision")
    if (
        isinstance(requested_revision, bool)
        or not isinstance(requested_revision, int)
        or requested_revision < 0
        or isinstance(base_revision, bool)
        or not isinstance(base_revision, int)
        or isinstance(claimed_revision, bool)
        or not isinstance(claimed_revision, int)
        or claimed_revision != base_revision + 1
    ):
        raise _question_preparation_recovery_error(
            "The frozen workflow revision is invalid."
        )
    try:
        score_policy = QuestionScorePolicy.model_validate(
            payload.get("score_policy") or {}
        )
    except Exception as exc:
        raise _question_preparation_recovery_error(
            "The frozen question score policy is invalid."
        ) from exc
    ordered_source_inputs = [
        {
            "source_token": draft.source_token,
            "source_fingerprint": fingerprint,
            "role": draft.role,
        }
        for (draft, _text, _payload), fingerprint in zip(
            sources,
            source_fingerprints,
            strict=True,
        )
    ]
    expected_input_hash = _question_preparation_input_hash(
        ordered_source_inputs=ordered_source_inputs,
        logical_input_revision=requested_revision,
        replace_confirmed=replace_confirmed,
        generation_policy=generation_policy,
        generation_language=generation_language,
        score_policy=score_policy.model_dump(mode="json"),
        recognition_provider_id=recognition_provider_id,
        provider_configuration_fingerprint=frozen_provider_fingerprint,
        acknowledged_restart_from=payload.get("acknowledged_restart_from"),
        model_retry_origin=payload.get("model_retry_origin"),
        manual_retry_origin=payload.get("manual_retry_origin"),
        enable_material_ocr=payload.get("enable_material_ocr") is True,
    )
    manual_origin = payload.get("manual_retry_origin")
    if expected_input_hash != operation.input_hash or (
            manual_origin is not None and manual_origin != payload.get("retry_origin_id")):
        raise _question_preparation_recovery_error(
            "The frozen question-preparation input hash is invalid."
        )

    return {
        "sources": sources,
        "registry": registry,
        "route": route,
        "recognition_provider_id": recognition_provider_id,
        "claimed_workflow_revision": claimed_revision,
        "replace_confirmed": replace_confirmed,
        "score_policy": score_policy,
        "generation_language": generation_language,
    }


async def _recognize_saved_question_sources(sources, *, operation, route, registry, reporter, allow_partial=False, on_pages=None):
    """Read owner-bound originals inside the existing progress worker.

    Frozen source inputs stay immutable, including their prepared-text hash.
    Recognition artifacts provide the existing durable cache on safe retries.
    """
    retry_key = (f"{operation.operation_id}:{operation.attempt}"
                 if (operation.payload or {}).get("retry_origin_id") or operation.attempt > 1 else None)
    resolved = []
    for index, (draft, text, payload) in enumerate(sources):
        pending = bool(payload.get("recognition_pending"))
        revalidate_native = (draft.role in {"rubric", "programming_tests"}
                             and draft.content_type == "application/pdf"
                             and payload.get("enable_material_ocr") is not True)
        if not pending and not revalidate_native:
            resolved.append((draft, text, payload))
            continue
        await reporter.set_current_step(
            "reading_source", message=f"Reading source {index + 1}/{len(sources)}: {draft.filename}",
        )
        await operation.update_progress((await reporter.snapshot()).model_dump(mode="json"))
        file_id = (payload.get("source_ref") or {}).get("stored_file_id")
        stored = file_repository.get_file(file_id=file_id, owner_id=operation.owner_id)
        if (stored is None or stored.assignment_id != operation.assignment_id
                or stored.kind != "problem_source" or stored.sha256 != draft.content_sha256):
            raise RecognitionError("recognition_source_unavailable")
        maximum = (upload_limit("knowledge_max_bytes") if draft.source_kind == "library"
                   else question_source_limit(operation.owner_id, MAX_SOURCE_BYTES))
        if stored.size_bytes > maximum:
            raise RecognitionError("source_too_large")
        def read_original():
            with get_storage().open(stored.storage_key) as stream:
                return stream.read(maximum + 1)
        body = await run_in_threadpool(read_original)
        if len(body) != stored.size_bytes or hashlib.sha256(body).hexdigest() != draft.content_sha256:
            raise RecognitionError("recognition_source_mismatch")
        filename = ((payload.get("original_filename") if draft.source_kind == "library" else None)
                    or stored.original_name)
        content_type = draft.content_type
        if (draft.source_kind == "library"
                and content_type not in _SOURCE_MIME_TYPES.get(Path(filename).suffix.lower(), ())):
            from backend.db import course_library_repository

            material = course_library_repository.get_material(draft.library_material_id, operation.owner_id)
            original = (file_repository.get_file(file_id=material.stored_file_id, owner_id=operation.owner_id)
                        if material is not None else None)
            if (original is None or original.knowledge_document_id != material.document_id
                    or original.sha256 != draft.content_sha256 or material.sha256 != draft.content_sha256):
                raise RecognitionError("recognition_source_unavailable")
            filename, content_type = original.original_name, original.content_type
        # Only legacy, wrongly named clones need their owner/hash-bound library
        # original. New sources use frozen metadata, not a live library lookup.
        if draft.source_kind == "upload" and payload.get("save_to_library") is True:
            await run_in_threadpool(knowledge_storage_repository.check_upload_space,
                owner_id=operation.owner_id, sha256=stored.sha256, size_bytes=len(body))
        prior_page_runs = (getattr(operation, "checkpoint_data", {}).get("incremental_page_runs") or {}).get(
            draft.source_token, ())
        result = await read_question_source(
            owner_id=operation.owner_id, task_id=operation.assignment_id,
            content=body, filename=filename, content_type=content_type,
            route=route, registry=registry, stored_file_id=stored.id,
            extraction_hint=draft.extraction_hint, options=payload.get("recognition_options"),
            purpose=_source_role_ocr_purpose(draft.role), reporter=reporter,
            allow_vision=(draft.role not in {"rubric", "programming_tests"}
                          or payload.get("enable_material_ocr") is True
                          or (operation.payload or {}).get("enable_material_ocr") is True),
            retry_key=retry_key,
            acknowledge_pending_retry=bool((operation.payload or {}).get("acknowledged_restart_from")),
            **({"prior_page_runs": [(op_id, file_id) for op_id in prior_page_runs]} if prior_page_runs else {}),
            **({"fresh_failed_retry": True} if (operation.payload or {}).get("manual_retry_origin") else {}),
            timeout_profile=(operation.payload or {}).get("recognition_timeout_profile"),
            execution_scope=(operation.payload or {}).get("recognition_execution_scope"),
            allow_partial=allow_partial,
            media_slot_timeout_seconds=None,
            on_pages=on_pages,
        )
        if not result.text.strip():
            raise RecognitionError("ocr_empty_result")
        if not pending and not (operation.payload or {}).get("enable_material_ocr"):
            # Eligibility is rechecked without rewriting previously frozen
            # transcripts or claiming the historical OCR result is native.
            resolved.append((draft, text, payload))
            continue
        if len(result.text) > MAX_SOURCE_CHARACTERS:
            raise ValidationError("The extracted source is too large.", code="source_text_too_large")
        saved = await _save_source_to_library(
            save=payload.get("save_to_library") is True,
            descriptor={"_body": body, "filename": draft.filename, "content_type": draft.content_type},
            owner_id=operation.owner_id, task_id=operation.assignment_id,
            role=draft.role, existing_material_id=draft.library_material_id,
            registry=registry, recognition_route_id=route.route_id,
            enable_material_ocr=payload.get("enable_material_ocr") is True or (operation.payload or {}).get("enable_material_ocr") is True,
            media_slot_timeout_seconds=None,
        )
        updated = {**payload, "recognition": result.recognition, "saved_material": saved}
        updated.pop("source_error", None)
        from backend.services.question_sources import recognition_has_failure
        if recognition_has_failure(result.recognition):
            updated["source_error"] = result.recognition.get("error_code") or "ocr_incomplete"
        resolved.append((draft.model_copy(update={
            "recognition": result.recognition,
            "recognition_requires_review": recognition_requires_confirmation(result.recognition),
            "resident_bytes": len(result.text.encode("utf-8")),
            "candidates": _detect_candidates(result.text),
        }), result.text, updated))
    return resolved


async def run_durable_question_preparation(operation) -> None:
    """Prepare independently persisted units under the existing workflow lease."""
    from backend.agents.incremental_question_preparation import IncrementalQuestionPreparation

    remove_reporter(operation.operation_id)
    reporter = get_or_create_reporter(operation.operation_id)
    pipeline = None
    try:
        inputs = _rehydrate_question_preparation_inputs(operation)
        route = inputs["route"]

        async def read_source(source, *, on_pages=None):
            return (await _recognize_saved_question_sources(
                [source], operation=operation, route=route,
                registry=inputs["registry"], reporter=reporter, allow_partial=True, on_pages=on_pages,
            ))[0]

        pipeline = IncrementalQuestionPreparation(
            operation=operation, sources=list(inputs["sources"]), provider=route.provider,
            provider_id=inputs["recognition_provider_id"], reporter=reporter,
            score_policy=inputs["score_policy"], read_source=read_source,
            generation_language=inputs["generation_language"], ocr_only=route.is_baidu_ocr,
        )
        packages = await pipeline.run()
        packages = await pipeline.freeze_supplied_rules(packages)
        # Final publication remains one fenced transaction. Incremental drafts
        # already exist independently if this transaction fails or loses its lease.
        await _run_question_preparation(
            task_id=operation.assignment_id, owner_id=operation.owner_id,
            job_id=operation.operation_id, job_attempt=operation.attempt,
            sources=pipeline.sources, provider=route.provider,
            claimed_workflow_revision=inputs["claimed_workflow_revision"],
            replace_confirmed=inputs["replace_confirmed"], score_policy=inputs["score_policy"],
            generation_language=inputs["generation_language"],
            recognition_provider_id=inputs["recognition_provider_id"],
            ocr_only=route.is_baidu_ocr, durable_operation=operation, prebuilt_packages=packages,
        )
    except LeaseLost:
        raise
    except Exception as exc:
        error_code = _question_preparation_failure_code(exc)
        if operation.checkpoint_data.get("incremental_inflight_units"):
            error_code = "provider_submit_uncertain"
        logger.warning("Durable question preparation failed; job_id=%s error_code=%s exception_type=%s",
                       operation.operation_id, error_code, type(exc).__name__)
        await reporter.set_error(error_code)
        snapshot = (await reporter.snapshot()).model_dump(mode="json")
        if isinstance(exc, RecognitionError) and exc.details:
            snapshot["recognition_failure"] = exc.details
        # A sibling source can fail first. Keep the opt-in visible alongside
        # its error even when that error is the primary diagnosis.
        if "material_ocr_confirmation_required" in (operation.checkpoint_data.get("incremental_errors") or {}).values():
            snapshot["material_ocr_required"] = True
        snapshot = _merge_question_preparation_checkpoint_progress(snapshot, operation.checkpoint_data)
        task_facade._fail_operation(
            operation.assignment_id, operation.owner_id, operation.operation_id, operation.attempt,
            error_code, expected_lease_token=operation.lease_token, operation_progress=snapshot,
        )
    finally:
        remove_reporter(operation.operation_id)

async def _run_question_preparation(
    *, task_id: str, owner_id: str, job_id: str, job_attempt: int,
    sources: list[tuple[ProblemSourceDraft, str, dict[str, Any]]],
    provider, claimed_workflow_revision: int, replace_confirmed: bool,
    score_policy: QuestionScorePolicy,
    recognition_provider_id: str,
    ocr_only: bool = False,
    generation_language: str | None = None,
    source_checkpoint: dict | None = None,
    source_artifact_refs: list[str] | None = None,
    durable_operation=None,
    prebuilt_packages: Mapping[str, Mapping[str, Any]] | None = None,
    recovered_extracted_problem_data: Mapping[
        str, Mapping[str, Any]
    ] | None = None,
    on_extraction_started: Callable[[], Awaitable[None]] | None = None,
    on_questions_extracted: Callable[
        [dict[str, dict[str, Any]]], Awaitable[None]
    ] | None = None,
    on_base_alignment_started: Callable[[], Awaitable[None]] | None = None,
    on_base_failed: Callable[
        [str, Exception], Awaitable[None]
    ] | None = None,
    recovered_base_problem_data: Mapping[str, Mapping[str, Any]] | None = None,
    recovered_base_issues: Mapping[
        str, Sequence[Mapping[str, Any]]
    ] | None = None,
    on_base_prepared: Callable[
        [dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]],
        Awaitable[None],
    ] | None = None,
    recovered_candidates_by_question: Mapping[
        str, Sequence[AICompletionCandidateOutput]
    ] | None = None,
    completed_question_ids: Sequence[str] | None = None,
    on_question_started: Callable[[str], Awaitable[None]] | None = None,
    on_question_completed: Callable[
        [str, list[AICompletionCandidateOutput]], Awaitable[None]
    ] | None = None,
    on_question_failed: Callable[[str, Exception], Awaitable[None]] | None = None,
    on_packages_prepared: Callable[
        [dict[str, dict[str, Any]]], Awaitable[dict[str, dict[str, Any]]]
    ] | None = None,
) -> None:
    reporter = get_or_create_reporter(job_id)
    try:
        if durable_operation is not None and (
                "manual_saved_sources" in durable_operation.payload or durable_operation.payload.get("question_preparation_version") != 2):
            raise InvalidTransition("Saved-text AI recovery has been retired.", code="saved_text_recovery_retired")
        if prebuilt_packages is not None:
            packages = {
                str(q_id): dict(problem)
                for q_id, problem in prebuilt_packages.items()
            }
        elif ocr_only:
            packages = await prepare_ocr_question_packages(
                [(draft, text) for draft, text, _payload in sources],
                provider_id=recognition_provider_id,
                reporter=reporter,
                score_policy=score_policy,
            )
        else:
            packages = await prepare_question_packages(
                [(draft, text) for draft, text, _payload in sources],
                provider,
                provider_id=recognition_provider_id,
                reporter=reporter,
                score_policy=score_policy,
                generation_language=generation_language,
                recovered_extracted_problem_data=(
                    recovered_extracted_problem_data
                ),
                on_extraction_started=on_extraction_started,
                on_questions_extracted=on_questions_extracted,
                on_base_alignment_started=on_base_alignment_started,
                on_base_failed=on_base_failed,
                recovered_base_problem_data=recovered_base_problem_data,
                recovered_base_issues=recovered_base_issues,
                on_base_prepared=on_base_prepared,
                recovered_candidates_by_question=(
                    recovered_candidates_by_question
                ),
                completed_question_ids=completed_question_ids,
                on_question_started=on_question_started,
                on_question_completed=on_question_completed,
                on_question_failed=on_question_failed,
                provider_submission_safe=(durable_operation is not None),
            )
        # Restored final artifacts must obey the same frozen teacher policy.
        if not (durable_operation is not None and durable_operation.checkpoint_data.get("incremental_version") == 1):
            attach_recognition_review(packages, [payload for _draft, _text, payload in sources])
        else:
            attach_recognition_review(packages, [])
        teacher_score_requirements(packages, score_policy, check_rubrics=True)
        if on_packages_prepared is not None:
            packages = await on_packages_prepared(packages)
        snapshot = (await reporter.snapshot()).model_dump(mode="json")
        if durable_operation is not None:
            snapshot = _merge_question_preparation_checkpoint_progress(
                snapshot,
                durable_operation.checkpoint_data,
            )
        terminal_steps = len(QUESTION_PREPARATION_STAGE_SEQUENCE)
        terminal_snapshot = {
            **snapshot,
            "phase": "done",
            "current_step": "committing_question_packages",
            "total_steps": terminal_steps,
            "completed_steps": terminal_steps,
        }
        operation_checkpoint = dict(
            durable_operation.checkpoint_data
            if durable_operation is not None
            else source_checkpoint or {}
        )
        if durable_operation is not None:
            operation_checkpoint.update({
                "stage": "question_packages_committed",
                "updated_at": time.time(),
            })
        operation_artifact_refs = (
            durable_operation.artifact_refs
            if durable_operation is not None
            else source_artifact_refs or []
        )
        task_facade._replace_draft_questions(
            task_id, owner_id, packages,
            ", ".join(draft.filename for draft, _text, _payload in sources),
            expected_workflow_revision=claimed_workflow_revision,
            replace_confirmed=replace_confirmed,
            operation_id=job_id,
            expected_operation_attempt=job_attempt,
            expected_lease_token=(
                durable_operation.lease_token
                if durable_operation is not None
                else None
            ),
            expected_checkpoint_revision=(
                durable_operation.checkpoint_revision
                if durable_operation is not None
                else None
            ),
            expected_active_operation=(
                "question_preparation"
                if durable_operation is not None
                else None
            ),
            operation_progress=terminal_snapshot,
            operation_checkpoint=operation_checkpoint,
            operation_artifact_refs=operation_artifact_refs,
            operation_checkpoint_stage="question_packages_committed",
            recognition_provider_id=recognition_provider_id,
        )
        await reporter.set_stage_progress(
            "committing_question_packages",
            total_steps=terminal_steps,
            completed_steps=terminal_steps,
            message="Question packages committed.",
        )
        await reporter.set_phase("done")
    except LeaseLost:
        raise
    except DomainError as exc:
        error_code = task_facade._detail_error(exc, "problem_extraction_failed")
        if durable_operation is not None and (
            durable_operation.checkpoint_data.get("base_provider_inflight_stage")
            or durable_operation.checkpoint_data.get(
                "provider_inflight_question_ids"
            )
        ):
            error_code = "provider_submit_uncertain"
        await reporter.set_error(error_code)
        snapshot = (await reporter.snapshot()).model_dump(mode="json")
        if durable_operation is not None:
            snapshot = _merge_question_preparation_checkpoint_progress(
                snapshot,
                durable_operation.checkpoint_data,
            )
        task_facade._fail_operation(
            task_id, owner_id, job_id, job_attempt,
            error_code,
            expected_lease_token=(
                durable_operation.lease_token
                if durable_operation is not None
                else None
            ),
            operation_progress=snapshot,
        )
    except Exception as exc:
        error_code = _question_preparation_failure_code(exc)
        if durable_operation is not None and (
            durable_operation.checkpoint_data.get("base_provider_inflight_stage")
            or durable_operation.checkpoint_data.get(
                "provider_inflight_question_ids"
            )
        ):
            error_code = "provider_submit_uncertain"
        logger.warning(
            "Background question preparation failed; job_id=%s error_code=%s exception_type=%s",
            job_id,
            error_code,
            type(exc).__name__,
        )
        await reporter.set_error(error_code)
        snapshot = (await reporter.snapshot()).model_dump(mode="json")
        if durable_operation is not None:
            snapshot = _merge_question_preparation_checkpoint_progress(
                snapshot,
                durable_operation.checkpoint_data,
            )
        task_facade._fail_operation(
            task_id, owner_id, job_id, job_attempt, error_code,
            expected_lease_token=(
                durable_operation.lease_token
                if durable_operation is not None
                else None
            ),
            operation_progress=snapshot,
        )
    finally:
        remove_reporter(job_id)


# ─── Q08 material import ─────────────────────────────────────────────────────


@router.post("/{task_id}/material-imports/preflight")
@_timed_question_request
async def preflight_material_import(
    task_id: str,
    file: UploadFile | None = File(default=None),
    library_material_id: str | None = Form(default=None),
    targets: str = Form(...),
    request_id: str | None = Form(default=None, min_length=1, max_length=96),
    structure_mode: str = Form(default="organized"),
    extraction_hint: str = Form(default=""),
    save_to_library: bool = Form(default=False),
    recognition_provider_id: str | None = Form(default=None),
    parser_provider_id: str | None = Form(default=None),
    enable_material_ocr: bool = Form(default=False),
    current: User = Depends(require_teacher),
    registry: ExpertRegistry = Depends(get_scoped_expert_registry),
):
    draft = None
    try:
        requested_targets = json.loads(targets)
        if (not isinstance(requested_targets, list) or not requested_targets
                or any(not isinstance(target, str) or target not in {"criterion", "reference_answer", "test_cases"} for target in requested_targets)
                or len(set(requested_targets)) != len(requested_targets)):
            raise ValueError
    except (json.JSONDecodeError, ValueError):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail={"code": "invalid_targets"})
    try:
        workflow = workflow_repository.get_live_workflow(
            task_id, owner_id=current.id
        )
        _provider_id, route = _resolve_recognition_provider(
            owner_id=current.id,
            registry=registry,
            requested_provider_id=recognition_provider_id if isinstance(recognition_provider_id, str) else None,
        )
        parser_id = parser_provider_id if isinstance(parser_provider_id, str) and parser_provider_id.strip() else None
        if route.is_baidu_ocr and parser_id is None:
            raise ValidationError("Choose a text model for material parsing.", code="material_parser_provider_required")
        parser_route = (resolve_stage_provider_route(owner_id=current.id, registry=registry, requested_route_id=parser_id)
                        if parser_id else route)
        if parser_route.provider is None:
            raise ValidationError("Material parsing requires a text model.", code="material_parser_provider_required")
        parser_fingerprint = stage_provider_configuration_fingerprint(owner_id=current.id, registry=registry, route=parser_route)
        if not isinstance(extraction_hint, str) or len(extraction_hint) > 2000:
            raise RecognitionError("recognition_request_invalid")
        if file is not None:
            _validate_source_library_format(save=save_to_library, filename=file.filename or "source")
        text, descriptor = await _read_source(
            # Replaying one click reuses its child even after a lost response.
            retry_key=f"material:{request_id}" if isinstance(request_id, str) else None,
            file=file, library_material_id=library_material_id, save_to_library=save_to_library,
            inline_text=None, owner_id=current.id, registry=registry,
            role=_material_import_source_role(requested_targets),
            provider=route.provider, route=route, task_id=task_id,
            enable_material_ocr=enable_material_ocr is True, extraction_hint=extraction_hint,
        )
        text_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
        # Create the durable producer before any task-owned object write.  The
        # request nonce preserves the endpoint's existing one-token-per-
        # preflight behavior, while the preparing row lets task deletion wait
        # for or fence this external-write window.
        draft, _ = workflow_repository.create_operation(
            assignment_id=task_id,
            owner_id=current.id,
            operation_type="material_source",
            input_hash=hashlib.sha256(uuid.uuid4().bytes).hexdigest(),
            payload={
                "base_workflow_revision": workflow.workflow_revision,
                "state": "preparing_artifact",
            },
            expires_at=_source_request_deadline(),
            initial_status="preparing",
        )
        from backend.services.submission_work_budget import current_budget
        if current_budget() is not None:
            current_budget().source_operation = draft
        target_role = (
            "rubric" if requested_targets == ["criterion"]
            else "reference_answer" if requested_targets == ["reference_answer"]
            else "material_import"
        )
        saved_material = await _save_source_to_library(
            save=save_to_library,
            descriptor=descriptor,
            owner_id=current.id,
            task_id=task_id,
            role=target_role,
            existing_material_id=library_material_id,
            registry=registry, recognition_route_id=route.route_id, enable_material_ocr=enable_material_ocr,
        )
        effective_material_id = (
            library_material_id
            or (saved_material or {}).get("material_id")
        )
        text_artifact = file_repository.save_file(
            storage=get_storage(), owner_id=current.id,
            kind="material_import_text", original_name="material-source.txt",
            content=text.encode("utf-8"), content_type="text/plain",
            assignment_id=task_id,
            fence_operation_id=draft.id,
            fence_operation_attempt=draft.attempt,
        )
        payload = {
            "text_artifact_id": text_artifact.id, "filename": descriptor["filename"],
            "original_stored_file_id": descriptor.get("recognition_stored_file_id") or descriptor.get("stored_file_id"),
            "original_sha256": descriptor["sha256"],
            "source_kind": descriptor["kind"], "size_bytes": descriptor["size_bytes"],
            "sha256": text_sha256,
            "library_material_id": effective_material_id,
            "targets": requested_targets, "structure_mode": structure_mode,
            "extraction_hint": extraction_hint,
            "enable_material_ocr": enable_material_ocr is True,
            "base_workflow_revision": workflow.workflow_revision,
            "parser_provider_id": parser_route.route_id,
            "parser_fingerprint": parser_fingerprint,
            "recognition": descriptor.get("recognition"),
            "recognition_stored_file_id": descriptor.get("recognition_stored_file_id"),
            "source_authority": "uploaded_material",
            "preparation_started_at": current_budget().request_started_at,
            "preparation_active_seconds": current_budget().elapsed,
        }
        draft = workflow_repository.update_operation(
            draft.id,
            owner_id=current.id,
            expected_attempt=draft.attempt,
            status="pending",
            payload=payload,
            expires_at=time.time() + SOURCE_TTL_SECONDS,
        )
        return {
            "status": "ready", "source_token": draft.id,
            "source": {
                "kind": descriptor["kind"], "filename": descriptor["filename"],
                "size_bytes": descriptor["size_bytes"],
                "sha256": payload["sha256"], "library_material_id": effective_material_id,
            },
            "targets": requested_targets, "structure_mode": structure_mode,
            "extraction_hint": extraction_hint,
            "candidate_summary": {
                "matched": [], "possible_matches": [], "not_found": [],
                "semantic_match_performed": False,
                "notice": "Candidates are generated after confirmation.",
            },
            "base_workflow_revision": workflow.workflow_revision,
            "workflow_revision": workflow.workflow_revision,
            "expires_at": draft.expires_at,
            "saved_material": saved_material,
            "recognition": descriptor.get("recognition"),
        }
    except HTTPException:
        raise
    except DomainError as exc:
        if draft is not None and draft.status == "preparing":
            try:
                workflow_repository.update_operation(
                    draft.id,
                    owner_id=current.id,
                    expected_attempt=draft.attempt,
                    status="error",
                    error_code=getattr(exc, "code", "material_source_failed"),
                    completed_at=time.time(),
                )
            except DomainError:
                pass
        return domain_error_response(exc)
    except Exception as exc:
        if draft is not None and draft.status == "preparing":
            try:
                workflow_repository.update_operation(
                    draft.id,
                    owner_id=current.id,
                    expected_attempt=draft.attempt,
                    status="error",
                    error_code="material_source_persistence_failed",
                    completed_at=time.time(),
                )
            except DomainError:
                pass
        logger.warning(
            "Material-source preflight persistence failed; task_id=%s exception_type=%s",
            task_id,
            type(exc).__name__,
        )
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "material_source_persistence_failed"},
        ) from None


@router.post("/{task_id}/material-imports")
async def start_material_import(
    task_id: str,
    request: StartMaterialImportRequest,
    background_tasks: BackgroundTasks,
    current: User = Depends(require_teacher),
    registry: ExpertRegistry = Depends(get_scoped_expert_registry),
):
    try:
        source = workflow_repository.get_operation(request.source_token, owner_id=current.id)
        if source.assignment_id != task_id or source.operation_type != "material_source":
            raise NotFound("material_source")
        if source.expires_at is not None and source.expires_at <= time.time():
            raise InvalidTransition("Material source expired.", code="stale_revision")
        payload = dict(source.payload or {})
        base_revision = int(payload.get("base_workflow_revision") or 0)
        workflow = workflow_repository.get_live_workflow(
            task_id, owner_id=current.id
        )
        provider_id, route = _resolve_recognition_provider(
            owner_id=current.id,
            registry=registry,
            requested_provider_id=payload.get("parser_provider_id"),
        )
        _validate_material_parser_route(payload, route, registry, current.id)
        operation_hash = hashlib.sha256(json.dumps({
            "source": source.input_hash,
            "base_revision": base_revision,
            "provider_id": provider_id,
            "parser_fingerprint": payload.get("parser_fingerprint"),
        }, sort_keys=True).encode()).hexdigest()
        replay = task_facade.find_task_operation(
            task_id=task_id, owner_id=current.id,
            operation_type="material_import", input_hash=operation_hash,
        )
        if replay is not None and not task_facade._operation_is_retryable(replay):
            if replay.status == "error":
                raise InvalidTransition("The previous submission could not be verified.", code="provider_submit_uncertain")
            state = (
                "already_running" if replay.status in {"pending", "running"}
                else "plan_ready" if replay.status == "ready"
                else "already_done"
            )
            return {
                "status": state, "job_id": replay.id, "task_id": task_id,
                "request_fingerprint": operation_hash,
                "workflow_revision": workflow.workflow_revision,
            }
        claim_base_revision = task_facade.retryable_operation_claim_revision(
            workflow=workflow, replay=replay, requested_revision=base_revision,
        )
        task = task_facade.get_task(task_id=task_id, owner_id=current.id, full=True)
        workflow, active = task_facade._ensure_no_other_active_operation(
            task_id=task_id, owner_id=current.id,
            operation_type="material_import", input_hash=operation_hash,
        )
        if active is not None:
            return {
                "status": "already_running", "job_id": active.id,
                "task_id": task_id,
                "request_fingerprint": operation_hash,
                "workflow_revision": workflow.workflow_revision,
            }
        job, created = workflow_repository.create_operation(
            assignment_id=task_id, owner_id=current.id,
            operation_type="material_import", input_hash=operation_hash,
            payload={
                "source_token": source.id,
                "base_workflow_revision": claim_base_revision,
                "provider_id": provider_id,
                "preparation_started_at": payload.get("preparation_started_at"),
                "preparation_active_seconds": payload.get("preparation_active_seconds"),
            }, expires_at=time.time() + task_facade._OPERATION_PUBLICATION_TTL_SECONDS,
            initial_status="preparing",
        )
        if not created:
            if job.status == "error":
                raise InvalidTransition("The material import failed.", code=job.error_code or "material_import_failed")
            state = (
                "already_running" if job.status in {"pending", "running"}
                else "plan_ready" if job.status == "ready"
                else "already_done"
            )
            return {"status": state, "job_id": job.id, "task_id": task_id,
                    "request_fingerprint": operation_hash,
                    "workflow_revision": workflow.workflow_revision}
        remove_reporter(job.id)
        try:
            claimed_revision = task_facade.activate_workflow_operation_atomic(
                task_id=task_id, owner_id=current.id, operation_id=job.id,
                expected_operation_attempt=job.attempt,
                expected_workflow_revision=claim_base_revision,
                operation_payload=dict(job.payload or {}),
                workflow_changes={
                    "active_operation": "material_import",
                    "active_job_id": job.id, "error_code": None,
                },
            )
        except VersionConflict:
            workflow_repository.update_operation(
                job.id, owner_id=current.id, expected_attempt=job.attempt,
                status="error",
                error_code="stale_revision", completed_at=time.time(),
            )
            task_facade._raise_stale_revision()
        return {
            "status": "started", "job_id": job.id, "task_id": task_id,
            "request_fingerprint": operation_hash,
            "workflow_revision": claimed_revision,
        }
    except DomainError as exc:
        return domain_error_response(exc)


async def _run_material_import(
    *, task_id: str, owner_id: str, job_id: str, job_attempt: int,
    source_id: str,
    source_payload: dict[str, Any], problems_data: dict[str, dict], provider,
    claimed_workflow_revision: int,
    expected_lease_token: str | None = None,
    durable_operation=None,
    recovered_candidates: list[MaterialImportCandidateOutput] | None = None,
    result_artifact=None,
) -> None:
    try:
        reporter = get_or_create_reporter(job_id)
        await reporter.configure_workflow(
            "material_import", ("matching_questions", "validating_matches", "plan_ready")
        )
        candidates = recovered_candidates
        if candidates is None:
            candidates = await parse_material_import_to_candidates(
                text=str(source_payload.get("text") or ""),
                problems_data=problems_data,
                targets=list(source_payload.get("targets") or []),
                structure_mode=str(source_payload.get("structure_mode") or "organized"),
                extraction_hint=str(source_payload.get("extraction_hint") or ""),
                provider=provider, reporter=reporter,
            )
            if candidates and durable_operation is not None:
                result_artifact = _save_auxiliary_result_artifact(
                    operation=durable_operation,
                    kind="material_import_result",
                    stage="material-candidates",
                    payload=[item.model_dump(mode="json") for item in candidates],
                )
        if not candidates:
            raise ValidationError("No verified candidates were returned.", code="provider_response_invalid")
        if durable_operation is not None and result_artifact is not None and (
            durable_operation.checkpoint_data.get("result_artifact_id")
            != result_artifact.id
        ):
            await durable_operation.checkpoint(
                stage="material_candidates_generated",
                checkpoint={"result_artifact_id": result_artifact.id},
                artifact_refs=[result_artifact.id],
            )
        serialized = []
        for index, candidate in enumerate(candidates, start=1):
            problem = problems_data.get(candidate.q_id, {})
            existing = problem.get(candidate.target)
            serialized.append({
                "candidate_id": f"material_{index}_{hashlib.sha256((candidate.q_id + candidate.target).encode()).hexdigest()[:8]}",
                "q_id": candidate.q_id, "target": candidate.target,
                "match_status": candidate.match_status,
                "text_value": candidate.text_value,
                "test_cases": [case.model_dump(mode="json", exclude_unset=True) for case in (candidate.test_cases or [])] or None,
                "confidence": candidate.confidence,
                "source_excerpt": candidate.source_excerpt[:600],
                "source_location": candidate.source_location[:160],
                "reason": candidate.reason[:300],
                "would_overwrite": bool(existing),
                "recognition": source_payload.get("recognition"),
                "recognition_requires_review": recognition_requires_confirmation(source_payload.get("recognition")),
            })
        snapshot = (await reporter.snapshot()).model_dump(mode="json")
        completed_at = time.time()
        persisted_source_payload = {
            key: value for key, value in source_payload.items() if key != "text"
        }
        task_facade.complete_planning_operation_atomic(
            task_id=task_id, owner_id=owner_id,
            expected_workflow_revision=claimed_workflow_revision,
            operation_id=job_id,
            expected_operation_attempt=job_attempt,
            expected_lease_token=expected_lease_token,
            progress=snapshot,
            payload={
                **persisted_source_payload,
                "source_token": source_id, "candidates": serialized,
                "applied_candidate_ids": [], "completed_at": completed_at,
                "base_workflow_revision": claimed_workflow_revision,
            },
        )
    except DomainError as exc:
        task_facade._fail_operation(
            task_id, owner_id, job_id, job_attempt,
            task_facade._detail_error(exc, "material_import_failed"),
            expected_lease_token=expected_lease_token,
        )
    except Exception as exc:
        logger.warning("Background material import failed; job_id=%s", job_id)
        task_facade._fail_operation(
            task_id, owner_id, job_id, job_attempt,
            classify_background_error(exc, "material_import_failed"),
            expected_lease_token=expected_lease_token,
        )
    finally:
        remove_reporter(job_id)


async def _revalidate_material_original(payload, *, owner_id: str, task_id: str) -> None:
    """A decoded/parser artifact cannot grant permissions to an old original."""
    targets = payload.get("targets")
    if (not isinstance(targets, list) or not targets
            or any(not isinstance(target, str) or target not in {"criterion", "reference_answer", "test_cases"} for target in targets)):
        raise RecognitionError("invalid_source_role")
    role = _material_import_source_role(targets)
    file_id = payload.get("original_stored_file_id") or payload.get("recognition_stored_file_id")
    stored = file_repository.get_file(file_id=str(file_id or ""), owner_id=owner_id)
    if stored is None or stored.availability_status != "available":
        # Old text-only artifacts cannot establish original bytes/hash. Keep
        # them for review, but require re-upload instead of pretending otherwise.
        raise RecognitionError("recognition_source_unavailable")
    if stored.assignment_id != task_id or stored.kind != "problem_source":
        from backend.db import course_library_repository
        material = course_library_repository.get_material(str(payload.get("library_material_id") or ""), owner_id)
        if (payload.get("source_kind") != "library" or material is None
                or material.stored_file_id != stored.id or material.document_id != stored.knowledge_document_id
                or material.sha256 != stored.sha256):
            raise RecognitionError("recognition_source_unavailable")
    from_library = payload.get("source_kind") == "library"
    maximum = (upload_limit("knowledge_max_bytes") if from_library
               else question_source_limit(owner_id, MAX_SOURCE_BYTES))
    if stored.size_bytes > maximum:
        raise RecognitionError("source_too_large")
    def read_original():
        with get_storage().open(stored.storage_key) as stream:
            return stream.read(maximum + 1)
    body = await run_in_threadpool(read_original)
    if (len(body) != stored.size_bytes or hashlib.sha256(body).hexdigest() != stored.sha256
            or payload.get("original_sha256", stored.sha256) != stored.sha256):
        raise RecognitionError("recognition_source_mismatch")
    try:
        validated = validate_upload(upload_role_for_purpose(_source_role_ocr_purpose(role)),
                                    stored.original_name, body, from_library=from_library)
    except UploadContractError as exc:
        raise RecognitionError(exc.code) from None
    if role in {"rubric", "programming_tests"} and payload.get("enable_material_ocr") is not True:
        if validated.media_type.startswith("image/"):
            raise RecognitionError("material_ocr_confirmation_required")
        if validated.extension == "pdf":
            await read_question_source(owner_id=owner_id, task_id=task_id, content=body,
                filename=stored.original_name, content_type=validated.media_type, stored_file_id=stored.id,
                purpose=_source_role_ocr_purpose(role), allow_vision=False, route=None, registry=None)


async def run_durable_material_import(operation) -> None:
    source_id = str((operation.payload or {}).get("source_token") or "")
    source = workflow_repository.get_operation(source_id, owner_id=operation.owner_id)
    if source.assignment_id != operation.assignment_id or source.operation_type != "material_source":
        raise NotFound("material_source")
    source_payload = dict(source.payload or {})
    await _revalidate_material_original(source_payload, owner_id=operation.owner_id, task_id=operation.assignment_id)
    artifact = file_repository.get_file(
        file_id=str(source_payload.get("text_artifact_id") or ""),
        owner_id=operation.owner_id,
    )
    if artifact is None or artifact.assignment_id != operation.assignment_id:
        raise NotFound("stored_file")
    maximum = 4 * MAX_SOURCE_CHARACTERS
    if artifact.size_bytes > maximum:
        raise ValidationError("Material text exceeds the supported limit.", code="source_text_too_large")
    with get_storage().open(artifact.storage_key) as stream:
        body = stream.read(maximum + 1)
    if len(body) != artifact.size_bytes or hashlib.sha256(body).hexdigest() != artifact.sha256:
        raise RecognitionError("recognition_source_mismatch")
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        raise RecognitionError("recognition_artifact_invalid") from None
    if len(text) > MAX_SOURCE_CHARACTERS:
        raise ValidationError("Material text exceeds the supported limit.", code="source_text_too_large")
    source_payload["text"] = text
    result_artifact = _find_auxiliary_result_artifact(
        operation=operation, kind="material_import_result",
        stage="material-candidates",
    )
    recovered_candidates = (
        _read_auxiliary_candidates(result_artifact, MaterialImportCandidateOutput)
        if result_artifact is not None else None
    )
    if recovered_candidates == [] and _prior_auxiliary_result(operation, result_artifact, "material-candidates"):
        recovered_candidates = result_artifact = None
    provider = None
    if recovered_candidates is None:
        registry = task_facade._registry_for_owner(operation.owner_id)
        route = resolve_stage_provider_route(owner_id=operation.owner_id, registry=registry,
            requested_route_id=source_payload.get("parser_provider_id") or (operation.payload or {}).get("provider_id"))
        _validate_material_parser_route(source_payload, route, registry, operation.owner_id)
        provider = route.provider
    if provider is None and recovered_candidates is None:
        raise ValidationError("No enabled provider is available.", code="no_provider_configured")
    task = task_facade.get_task(task_id=operation.assignment_id, owner_id=operation.owner_id, full=True)
    await _run_material_import(
        task_id=operation.assignment_id, owner_id=operation.owner_id,
        job_id=operation.operation_id, job_attempt=operation.attempt,
        source_id=source.id, source_payload=source_payload,
        problems_data=task["problem_data"], provider=provider,
        claimed_workflow_revision=int((operation.payload or {}).get("base_workflow_revision") or 0) + 1,
        expected_lease_token=operation.lease_token,
        durable_operation=operation,
        recovered_candidates=recovered_candidates,
        result_artifact=result_artifact,
    )


def _validate_material_parser_route(payload, route, registry, owner_id):
    if route.provider is None:
        raise ValidationError("Material parsing requires a text model.", code="material_parser_provider_required")
    frozen = payload.get("parser_fingerprint")
    if frozen and frozen != stage_provider_configuration_fingerprint(owner_id=owner_id, route=route, registry=registry):
        raise RecognitionError("recognition_route_changed")


@router.get("/{task_id}/material-imports/{job_id}")
async def get_material_import(
    task_id: str, job_id: str, current: User = Depends(require_teacher)
):
    try:
        job = workflow_repository.get_operation(job_id, owner_id=current.id)
        if job.assignment_id != task_id or job.operation_type != "material_import":
            raise NotFound("material_import")
        payload = dict(job.payload or {})
        workflow = workflow_repository.get_live_workflow(
            task_id, owner_id=current.id
        )
        candidates = list(payload.get("candidates") or [])
        progress = job.progress or None
        if (job.status == "running" and (reporter := get_reporter(job.id)) is not None
                and matches_claim(reporter, (job.lease_token, job.lease_expires_at))):
            progress = (await reporter.snapshot()).model_dump(mode="json")
        return {
            "job_id": job.id, "task_id": task_id,
            "status": job.status if job.status in {"running", "ready", "applied", "error"} else "running",
            "request_fingerprint": job.input_hash,
            "source": {
                "kind": payload.get("source_kind", "upload"),
                "filename": payload.get("filename", "source"),
                "size_bytes": payload.get("size_bytes"), "sha256": payload.get("sha256"),
                "library_material_id": payload.get("library_material_id"),
            },
            "targets": payload.get("targets", []),
            "structure_mode": payload.get("structure_mode", "organized"),
            "extraction_hint": payload.get("extraction_hint", ""),
            "overwrite_policy": "missing_only", "candidates": candidates,
            "summary": _material_summary(candidates, payload.get("applied_candidate_ids", [])),
            "progress": progress, "error": job.error_code,
            "applied_candidate_ids": payload.get("applied_candidate_ids", []),
            "workflow_revision": workflow.workflow_revision,
            "created_at": job.created_at, "completed_at": job.completed_at,
            "expires_at": job.expires_at or job.created_at + SOURCE_TTL_SECONDS,
            "storage": "database",
        }
    except DomainError as exc:
        return domain_error_response(exc)


def _material_summary(candidates: list[dict], applied: list[str]) -> dict:
    return {
        "candidate_count": len(candidates),
        "conflict_count": sum(bool(item.get("would_overwrite")) for item in candidates),
        "low_confidence_count": sum(confidence_needs_attention(item.get("confidence")) for item in candidates),
        "exact_match_count": sum(item.get("match_status") == "exact" for item in candidates),
        "possible_match_count": sum(item.get("match_status") == "possible" for item in candidates),
        "by_target": {
            target: sum(item.get("target") == target for item in candidates)
            for target in ("criterion", "reference_answer", "test_cases")
        },
        "applied_candidate_ids": applied,
    }


@router.get("/{task_id}/material-imports/{job_id}/source")
def material_import_source_content(task_id: str, job_id: str, current: User = Depends(require_teacher)):
    try:
        workflow_repository.get_live_workflow(task_id, owner_id=current.id)
        job = workflow_repository.get_operation(job_id, owner_id=current.id)
        if job.assignment_id != task_id or job.operation_type != "material_import":
            raise NotFound("material_import")
        payload = job.payload or {}
        file_id = payload.get("recognition_stored_file_id") or payload.get("text_artifact_id")
        stored = file_repository.get_file(file_id=str(file_id or ""), owner_id=current.id)
        if stored is None or stored.assignment_id != task_id or stored.availability_status != "available":
            raise NotFound("stored_file")
        maximum = 64 * 1024 * 1024
        if stored.size_bytes > maximum:
            raise RecognitionError("recognition_artifact_limit")
        with get_storage().open(stored.storage_key) as stream:
            body = stream.read(maximum + 1)
        if len(body) != stored.size_bytes or hashlib.sha256(body).hexdigest() != stored.sha256:
            raise RecognitionError("recognition_source_mismatch")
        current_file = file_repository.get_file(file_id=stored.id, owner_id=current.id)
        if current_file is None or current_file.availability_status != "available":
            raise NotFound("stored_file")
        workflow_repository.get_live_workflow(task_id, owner_id=current.id)
        mime = source_file_service.detected_preview_mime(body[:4096], stored.original_name)
        disposition = "inline"
        if mime == DOCX_MIME and stored.content_type == DOCX_MIME:
            disposition = "attachment"
        elif mime not in {"application/pdf", "image/png", "image/jpeg", "image/webp", "image/bmp", "image/tiff"}:
            mime = "text/plain"
        return Response(content=body, media_type=mime, headers={
            "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
            "Content-Disposition": disposition + "; filename*=UTF-8''" + quote(source_file_service.safe_display_name(stored.original_name), safe=""),
        })
    except DomainError as exc:
        return domain_error_response(exc)


@router.post("/{task_id}/material-imports/{job_id}/apply")
def apply_material_import(
    task_id: str, job_id: str, request: ApplyMaterialImportRequest,
    current: User = Depends(require_teacher),
):
    job = None
    try:
        job = workflow_repository.get_operation(job_id, owner_id=current.id)
        if job.assignment_id != task_id or job.operation_type != "material_import":
            raise NotFound("material_import")
        payload = dict(job.payload or {})
        if job.status == "applied":
            workflow = workflow_repository.get_live_workflow(
                task_id, owner_id=current.id
            )
            return {
                "status": "already_done", "job_id": job_id, "task_id": task_id,
                "summary": _material_summary(payload.get("candidates", []), payload.get("applied_candidate_ids", [])),
                "workflow_revision": workflow.workflow_revision,
            }
        if job.status != "ready":
            raise InvalidTransition("Material import is not ready.", code="workflow_busy")
        if job.expires_at is not None and job.expires_at <= time.time():
            raise InvalidTransition("Material import expired.", code="stale_revision")
        accepted = set(request.accepted_candidate_ids)
        overwrite = set(request.overwrite_candidate_ids)
        if not overwrite.issubset(accepted):
            raise ValidationError("Overwrite candidates must also be accepted.")
        candidates = list(payload.get("candidates") or [])
        candidate_map = {
            str(candidate.get("candidate_id")): candidate
            for candidate in candidates if candidate.get("candidate_id")
        }
        if not accepted.issubset(candidate_map):
            raise ValidationError(
                "The material plan changed.", code="stale_revision"
            )
        task = task_facade.get_task(task_id=task_id, owner_id=current.id, full=True)
        applied = []
        patch_map: dict[str, dict[str, Any]] = {}
        for candidate_id in request.accepted_candidate_ids:
            candidate = candidate_map[candidate_id]
            if candidate.get("target") == "test_cases" and candidate_id in applied:
                continue
            if candidate.get("would_overwrite") and candidate_id not in overwrite:
                continue
            target = candidate.get("target")
            if target not in {"criterion", "reference_answer", "test_cases"}:
                raise ValidationError("Unsupported material target.")
            value = candidate.get("test_cases") if target == "test_cases" else candidate.get("text_value")
            if value in (None, "", []):
                raise ValidationError("Material candidate is empty.")
            problem = task["problem_data"].get(str(candidate.get("q_id") or ""))
            if problem is None:
                raise VersionConflict("Question no longer exists.", code="stale_revision")
            if target == "test_cases" and not is_programming_question_type(problem.get("type")):
                raise ValidationError("Test cases require a programming question.")
            if recognition_has_failure(payload.get("recognition")):
                raise RecognitionError("material_recognition_review_required")
            if target == "test_cases" and (candidate.get("match_status") != "exact"
                    or confidence_requires_review(candidate.get("confidence"))
                    or recognition_requires_confirmation(payload.get("recognition"))):
                raise RecognitionError("material_recognition_review_required")
            provenance = {
                "import_job_id": job_id, "candidate_id": candidate_id,
                "source_kind": payload.get("source_kind", "upload"),
                "source_filename": payload.get("filename", "source"),
                "library_material_id": payload.get("library_material_id"),
                "confidence": candidate.get("confidence", 0),
                "match_status": candidate.get("match_status", "possible"),
                "source_excerpt": candidate.get("source_excerpt", ""),
                "source_location": candidate.get("source_location", ""),
                "reason": candidate.get("reason", ""),
                "review_status": "pending", "imported_at": time.time(), "updated_at": time.time(),
                "authority": "uploaded_reference" if target == "reference_answer" else "uploaded_material",
                "recognition": payload.get("recognition"),
                "stored_file_id": payload.get("recognition_stored_file_id"),
            }
            q_id = str(candidate["q_id"])
            patch = patch_map.setdefault(q_id, {
                "q_id": q_id, "fields": {},
                "presentation": {"material_provenance": {}},
            })
            if target == "test_cases" and target in patch["fields"]:
                patch["fields"][target].extend(value)
                first = patch["presentation"]["material_provenance"][target]
                first.setdefault("candidate_ids", [first["candidate_id"]]).append(candidate_id)
            else:
                patch["fields"][target] = list(value) if target == "test_cases" else value
                patch["presentation"]["material_provenance"][target] = provenance
            applied.append(candidate_id)
        payload["applied_candidate_ids"] = applied
        revised_revision = task_facade.apply_question_patches_atomic(
            task_id=task_id, owner_id=current.id,
            expected_workflow_revision=request.expected_workflow_revision,
            patches=list(patch_map.values()), operation_id=job_id,
            expected_operation_attempt=job.attempt,
            required_operation_status="ready", final_operation_status="applied",
            operation_payload=payload, operation_progress=dict(job.progress or {}),
        )
        return {
            "status": "applied", "job_id": job_id, "task_id": task_id,
            "summary": _material_summary(payload.get("candidates", []), applied),
            "workflow_revision": revised_revision,
        }
    except DomainError as exc:
        if (job is not None and job.status not in {"applied", "error"}
                and exc.code != "material_recognition_review_required"):
            task_facade._fail_operation(
                task_id, current.id, job.id, job.attempt,
                task_facade._detail_error(exc, "material_import_failed"),
            )
        return domain_error_response(exc)


# ─── Q09 AI completion ───────────────────────────────────────────────────────


def _missing_targets(task: dict) -> list[dict]:
    from backend.services.programming_materials import has_teacher_reference_code
    output = []
    labels = {
        "criterion": "Rubric", "reference_answer": "Reference answer",
        "solution_code": "Reference solution", "test_cases": "Test cases",
    }
    for q_id, problem in task["problem_data"].items():
        targets = ["criterion", "reference_answer"]
        if is_programming_question_type(problem.get("type")):
            if not has_teacher_reference_code(problem):
                targets.append("solution_code")
            targets.append("test_cases")
        for target in targets:
            if problem.get(target):
                continue
            output.append({
                "target_id": f"{q_id}:{target}", "q_id": q_id,
                "question_number": problem.get("number", ""),
                "question_type": problem.get("type", ""),
                "target": target, "label": labels[target],
            })
    return output


@router.get("/{task_id}/ai-completions/preflight")
def ai_completion_preflight(task_id: str, current: User = Depends(require_teacher)):
    try:
        task = task_facade.get_task(task_id=task_id, owner_id=current.id, full=True)
    except DomainError as exc:
        return domain_error_response(exc)
    missing = _missing_targets(task)
    by_target = {target: sum(item["target"] == target for item in missing) for target in (
        "criterion", "reference_answer", "solution_code", "test_cases"
    )}
    return {
        "status": "ready", "task_id": task_id, "overwrite_policy": "missing_only",
        "missing_targets": missing,
        "summary": {"question_count": task["problem_count"], "missing_count": len(missing), "by_target": by_target},
        "workflow_revision": task["workflow_revision"],
        "provider_call_performed": False, "storage": "database",
    }


@router.post("/{task_id}/ai-completions/confirm")
async def confirm_ai_completion(
    task_id: str, request: ConfirmAICompletionRequest,
    background_tasks: BackgroundTasks,
    current: User = Depends(require_teacher),
    registry: ExpertRegistry = Depends(get_scoped_expert_registry),
):
    try:
        from backend.services.workflow_inputs import question_generation_language
        generation_language = question_generation_language(task_id=task_id, owner_id=current.id)
        task = task_facade.get_task(task_id=task_id, owner_id=current.id, full=True)
        requested_ids = list(dict.fromkeys(request.target_ids))
        provider_id, route = _resolve_recognition_provider(
            owner_id=current.id,
            registry=registry,
            # An OCR-only route has never been a rubric language model. Keep
            # the default LLM until the teacher selects a question model.
            requested_provider_id=(None if baidu_ocr_credential_id(task.get("question_recognition_provider_id"))
                                   else task.get("question_recognition_provider_id")),
        )
        provider_fingerprint = stage_provider_configuration_fingerprint(
            owner_id=current.id, registry=registry, route=route,
        )
        input_hash = hashlib.sha256(json.dumps({
            "target_ids": sorted(requested_ids),
            **({"generation_language": generation_language} if generation_language else {}),
            "test_case_count": request.test_case_count,
            "base_revision": request.expected_workflow_revision,
            "provider_id": provider_id,
            "provider_configuration_fingerprint": provider_fingerprint,
        }, sort_keys=True).encode()).hexdigest()
        replay = task_facade.find_task_operation(
            task_id=task_id, owner_id=current.id,
            operation_type="ai_completion", input_hash=input_hash,
        )
        if replay is not None and not task_facade._operation_is_retryable(replay):
            return {
                "status": task_facade._operation_state(replay),
                "job_id": replay.id, "task_id": task_id,
                "request_fingerprint": input_hash,
                "workflow_revision": task["workflow_revision"],
            }
        workflow = workflow_repository.get_live_workflow(
            task_id, owner_id=current.id
        )
        claim_base_revision = task_facade.retryable_operation_claim_revision(
            workflow=workflow, replay=replay,
            requested_revision=request.expected_workflow_revision,
        )
        allowed = {item["target_id"]: item for item in _missing_targets(task)}
        if len(requested_ids) != len(request.target_ids) or any(
            target_id not in allowed for target_id in requested_ids
        ):
            raise ValidationError(
                "A requested AI completion target is unknown or no longer missing.",
                code="unknown_ai_completion_target",
            )
        selected = [allowed[target_id] for target_id in requested_ids]
        workflow, active = task_facade._ensure_no_other_active_operation(
            task_id=task_id, owner_id=current.id,
            operation_type="ai_completion", input_hash=input_hash,
        )
        if active is not None:
            return {
                "status": "already_running", "job_id": active.id,
                "task_id": task_id, "request_fingerprint": input_hash,
                "workflow_revision": workflow.workflow_revision,
            }
        job, created = workflow_repository.create_operation(
            assignment_id=task_id, owner_id=current.id,
            operation_type="ai_completion", input_hash=input_hash,
            payload={
                "target_ids": requested_ids,
                **({"generation_language": generation_language} if generation_language else {}),
                "test_case_count": request.test_case_count,
                "base_workflow_revision": claim_base_revision,
                "provider_id": provider_id,
                "provider_configuration_fingerprint": provider_fingerprint,
            }, expires_at=time.time() + task_facade._OPERATION_PUBLICATION_TTL_SECONDS,
            initial_status="preparing",
        )
        if not created:
            state = "already_running" if job.status in {"pending", "running"} else "already_done"
            return {"status": state, "job_id": job.id, "task_id": task_id,
                    "request_fingerprint": input_hash, "workflow_revision": task["workflow_revision"]}
        remove_reporter(job.id)
        try:
            claimed_revision = task_facade.activate_workflow_operation_atomic(
                task_id=task_id, owner_id=current.id, operation_id=job.id,
                expected_operation_attempt=job.attempt,
                expected_workflow_revision=claim_base_revision,
                operation_payload=dict(job.payload or {}),
                workflow_changes={
                    "active_operation": "ai_completion",
                    "active_job_id": job.id, "error_code": None,
                },
            )
        except VersionConflict:
            workflow_repository.update_operation(
                job.id, owner_id=current.id, expected_attempt=job.attempt,
                status="error",
                error_code="stale_revision", completed_at=time.time(),
            )
            task_facade._raise_stale_revision()
        return {
            "status": "started", "job_id": job.id, "task_id": task_id,
            "request_fingerprint": input_hash,
            "workflow_revision": claimed_revision,
        }
    except DomainError as exc:
        return domain_error_response(exc)


async def _generate_ai_completion_candidates(*, problems_data, selected, test_case_count,
                                             provider, reporter, generation_language, operation=None):
    """Retry only rejected targets, retaining independently validated siblings."""
    from copy import deepcopy
    from backend.services.code_output_answers import CodeOutputUnavailable
    from backend.llm.providers import ProviderRequestError
    from backend.tools.structured_llm import (
        PermanentLLMError, TransientLLMError, llm_attempt_budget,
    )

    data, pending, accepted, feedback = deepcopy(problems_data), list(selected), [], {}
    # Share the existing three-attempt generation/format/transport allowance.
    # Required proof audits keep their existing independent bounded allowance.
    with llm_attempt_budget():
        for attempt, (execution, batch) in enumerate(material_generation_batches(data, pending)):
            if attempt:
                await reporter._emit_message(f"Preparing {len(batch)} remaining material targets; accepted fields are kept.")
            # Mixed completion jobs publish atomically. Keep verified output across
            # worker restarts while the remaining model targets are still pending.
            receipt = None
            candidates = []
            if execution and operation and len(batch) < len(selected):
                receipt = dict(operation=operation, kind="ai_completion_result", stage="verified-output")
                previous = _find_auxiliary_result_artifact(**receipt)
                if previous:
                    candidates = _read_auxiliary_candidates(previous, AICompletionCandidateOutput)
            restored_ids = {item.target_id for item in candidates}
            missing = [t for t in batch if t["target_id"] not in restored_ids]
            try:
                if missing:
                    candidates.extend(await generate_missing_question_materials(
                        problems_data=data, requested_targets=missing, test_case_count=test_case_count,
                        provider=provider, reporter=reporter, generation_language=generation_language,
                        manage_progress_lifecycle=attempt == 0, allow_partial=True, repair_feedback=feedback,
                    ))
            except (ValueError, OSError, ProviderRequestError, PermanentLLMError, TransientLLMError):
                if not accepted:
                    raise
                break  # A later failed request must not discard accepted independent fields.
            for candidate in candidates:
                target = next((t for t in batch if t["target_id"] == candidate.target_id), None)
                if target is None or (target["q_id"], target["target"]) != (candidate.q_id, candidate.target):
                    raise ValidationError("The AI returned an unknown completion target.",
                                          code="unknown_ai_completion_target")
                row = data[candidate.q_id]
                row[candidate.target] = ([c.model_dump(mode="json") for c in candidate.test_cases]
                                         if candidate.target == "test_cases" else candidate.text_value)
                row["ai_completion_provenance"] = {**(row.get("ai_completion_provenance") or {}),
                    candidate.target: {"source_kind": "ai_generated"}}
                if candidate.rubric_draft:
                    row["rubric_draft"] = candidate.rubric_draft
                accepted.append(candidate)
                pending.remove(target)
                feedback.pop(candidate.target_id, None)
            if receipt and len(candidates) > len(restored_ids):
                _save_auxiliary_result_artifact(**receipt, payload=[c.model_dump(mode="json") for c in candidates])
    if not accepted:
        if pending and all(feedback.get(t["target_id"]) == CodeOutputUnavailable.code for t in pending):
            raise ValidationError("The reference answer could not be verified from the given program.",
                                  code=CodeOutputUnavailable.code)
        raise ValidationError("No requested materials could be verified.", code="provider_response_invalid")
    return accepted


async def _run_ai_completion(
    *, task_id: str, owner_id: str, job_id: str, job_attempt: int,
    problems_data: dict[str, dict], selected: list[dict],
    requested_ids: list[str], test_case_count: int, provider,
    claimed_workflow_revision: int,
    generation_language: str | None = None,
    expected_lease_token: str | None = None,
    durable_operation=None,
    recovered_candidates: list[AICompletionCandidateOutput] | None = None,
    result_artifact=None,
    result_provider_id: str | None = None,
) -> None:
    try:
        reporter = get_or_create_reporter(job_id)
        await reporter.configure_workflow(
            "ai_completion",
            ("generating_missing_materials", "validating_generated_materials", "applying_generated_materials"),
        )
        candidates = recovered_candidates
        if candidates is None:
            candidates = await _generate_ai_completion_candidates(
                problems_data=problems_data, selected=selected,
                test_case_count=test_case_count, provider=provider,
                reporter=reporter, generation_language=generation_language, operation=durable_operation,
            )
            result_provider_id = provider.provider_id
            if durable_operation is not None:
                result_artifact = _save_auxiliary_result_artifact(
                    operation=durable_operation,
                    kind="ai_completion_result",
                    stage="ai-candidates",
                    payload={
                        "provider_id": result_provider_id,
                        "candidates": [
                            item.model_dump(mode="json") for item in candidates
                        ],
                    },
                )
        if durable_operation is not None and result_artifact is not None and (
            durable_operation.checkpoint_data.get("result_artifact_id")
            != result_artifact.id
        ):
            await durable_operation.checkpoint(
                stage="ai_candidates_generated",
                checkpoint={"result_artifact_id": result_artifact.id},
                artifact_refs=[result_artifact.id],
            )
        effective_provider_id = result_provider_id or provider.provider_id
        applied = []
        serialized = []
        generated_at = time.time()
        requested = {item["target_id"]: item for item in selected}
        patch_map: dict[str, dict[str, Any]] = {}
        seen_target_ids: set[str] = set()
        for index, candidate in enumerate(candidates, start=1):
            expected = requested.get(candidate.target_id)
            if (
                expected is None
                or candidate.target_id in seen_target_ids
                or expected["q_id"] != candidate.q_id
                or expected["target"] != candidate.target
            ):
                raise ValidationError(
                    "The AI returned an unknown completion target.",
                    code="unknown_ai_completion_target",
                )
            seen_target_ids.add(candidate.target_id)
            value = ([{**case.model_dump(mode="json", exclude_unset=True), "source": "llm_generated"}
                      for case in (candidate.test_cases or [])] if candidate.target == "test_cases" else candidate.text_value)
            if not value:
                continue
            candidate_id = f"ai_{job_id}_{index}"
            provenance = {
                "job_id": job_id, "candidate_id": candidate_id,
                "source_kind": "ai_generated", "provider_id": effective_provider_id,
                "review_status": "pending", "generated_at": generated_at,
                "updated_at": generated_at,
            }
            patch = patch_map.setdefault(candidate.q_id, {
                "q_id": candidate.q_id, "fields": {},
                "presentation": {"ai_completion_provenance": {}},
            })
            if candidate.target == "solution_code":
                patch["presentation"]["solution_code"] = value
            else:
                patch["fields"][candidate.target] = value
            if candidate.input_review_fingerprint:
                provenance["input_review_fingerprint"] = candidate.input_review_fingerprint
            patch["presentation"]["ai_completion_provenance"][candidate.target] = provenance
            if candidate.rubric_draft:
                patch["presentation"]["rubric_draft"] = candidate.rubric_draft
            applied.append(candidate.target_id)
            serialized.append({
                "candidate_id": candidate_id, "target_id": candidate.target_id,
                "q_id": candidate.q_id, "target": candidate.target,
            })
        await reporter.set_stage_progress(
            "applying_generated_materials", total_steps=3, completed_steps=3,
            message="Generated materials applied.",
        )
        await reporter.set_phase("done")
        snapshot = (await reporter.snapshot()).model_dump(mode="json")
        task_facade.apply_question_patches_atomic(
            task_id=task_id, owner_id=owner_id,
            expected_workflow_revision=claimed_workflow_revision,
            patches=list(patch_map.values()), operation_id=job_id,
            expected_operation_attempt=job_attempt,
            expected_lease_token=expected_lease_token,
            required_operation_status="running", final_operation_status="done",
            operation_progress=snapshot, require_missing=True,
            operation_payload={
                "target_ids": requested_ids, "test_case_count": test_case_count,
                "base_workflow_revision": claimed_workflow_revision,
                "candidates": serialized,
                "applied_target_ids": applied,
                "skipped_target_ids": [item for item in requested_ids if item not in applied],
            },
        )
    except DomainError as exc:
        task_facade._fail_operation(
            task_id, owner_id, job_id, job_attempt,
            task_facade._detail_error(exc, "ai_completion_failed"),
            expected_lease_token=expected_lease_token,
        )
    except Exception as exc:
        logger.warning("Background AI completion failed; job_id=%s", job_id)
        task_facade._fail_operation(
            task_id, owner_id, job_id, job_attempt,
            classify_background_error(exc, "ai_completion_failed"),
            expected_lease_token=expected_lease_token,
        )
    finally:
        remove_reporter(job_id)


async def run_durable_ai_completion(operation) -> None:
    task = task_facade.get_task(task_id=operation.assignment_id, owner_id=operation.owner_id, full=True,
                                _include_code_output=True)
    requested_ids = list((operation.payload or {}).get("target_ids") or [])
    allowed = {item["target_id"]: item for item in _missing_targets(task)}
    selected = [allowed[item] for item in requested_ids if item in allowed]
    if len(selected) != len(requested_ids):
        raise ValidationError(
            "A requested AI completion target is unknown or no longer missing.",
            code="unknown_ai_completion_target",
        )
    result_artifact = _find_auxiliary_result_artifact(
        operation=operation, kind="ai_completion_result", stage="ai-candidates",
    )
    recovered_candidates = None
    result_provider_id = None
    if result_artifact is not None:
        raw_result = _read_auxiliary_result(result_artifact)
        if isinstance(raw_result, dict):
            result_provider_id = str(raw_result.get("provider_id") or "") or None
            raw_candidates = raw_result.get("candidates")
        else:
            raw_candidates = raw_result
        recovered_candidates = [
            AICompletionCandidateOutput.model_validate(item)
            for item in raw_candidates
        ]
        if not recovered_candidates:
            if not _prior_auxiliary_result(operation, result_artifact, "ai-candidates"):
                raise ValidationError("No verified AI result was saved.", code="provider_response_invalid")
            recovered_candidates = result_artifact = result_provider_id = None
    payload = operation.payload or {}
    selected_provider_id = payload.get("provider_id")
    provider = None
    if recovered_candidates is None:
        if not selected_provider_id:
            raise ValidationError("The AI completion has no saved provider.", code="no_provider_configured")
        registry = task_facade._registry_for_owner(operation.owner_id)
        route = resolve_stage_provider_route(
            owner_id=operation.owner_id, registry=registry, requested_route_id=selected_provider_id,
        )
        if route.provider is None:
            raise ValidationError("The selected provider cannot complete question materials.", code="no_provider_configured")
        frozen = payload.get("provider_configuration_fingerprint")
        if frozen and frozen != stage_provider_configuration_fingerprint(owner_id=operation.owner_id, registry=registry, route=route):
            raise ValidationError("The selected model configuration changed.", code="recognition_route_changed")
        provider = route.provider
    elif not result_provider_id or (selected_provider_id and result_provider_id != selected_provider_id):
        raise ValidationError("The saved AI result does not identify the selected provider.", code="recognition_route_changed")
    await _run_ai_completion(
        task_id=operation.assignment_id, owner_id=operation.owner_id,
        job_id=operation.operation_id, job_attempt=operation.attempt,
        problems_data=task["problem_data"], selected=selected,
        requested_ids=requested_ids,
        generation_language=(operation.payload or {}).get("generation_language"),
        test_case_count=int((operation.payload or {}).get("test_case_count") or 5),
        provider=provider,
        claimed_workflow_revision=int((operation.payload or {}).get("base_workflow_revision") or 0) + 1,
        expected_lease_token=operation.lease_token,
        durable_operation=operation,
        recovered_candidates=recovered_candidates,
        result_artifact=result_artifact,
        result_provider_id=result_provider_id,
    )


def _auxiliary_result_name(operation, stage: str) -> str:
    return f"{operation.operation_id}-attempt-{operation.attempt}-{stage}.json"


def _prior_auxiliary_result(operation, artifact, stage: str) -> bool:
    # A stopped attempt may have left an empty file. Only a manual continuation
    # can start a new call. A worker reclaim of the same attempt stays fenced.
    return bool((operation.payload or {}).get("resume_saved_results")
                and artifact.original_name != _auxiliary_result_name(operation, stage))


def _find_auxiliary_result_artifact(*, operation, kind: str, stage: str):
    expected_name = _auxiliary_result_name(operation, stage)
    def matching_name(name):
        if name == expected_name:
            return True
        prefix, suffix = f"{operation.operation_id}-attempt-", f"-{stage}.json"
        if not ((operation.payload or {}).get("resume_saved_results") and name.startswith(prefix) and name.endswith(suffix)):
            return False
        try:
            return 0 < int(name[len(prefix):-len(suffix)]) < operation.attempt
        except ValueError:
            return False
    matches = [
        item for item in file_repository.list_files(
            owner_id=operation.owner_id, assignment_id=operation.assignment_id
        )
        if item.kind == kind and matching_name(item.original_name)
    ]
    return max(matches, key=lambda item: item.created_at) if matches else None


def _save_auxiliary_result_artifact(*, operation, kind: str, stage: str, payload):
    return file_repository.save_file(
        storage=get_storage(), owner_id=operation.owner_id, kind=kind,
        original_name=_auxiliary_result_name(operation, stage),
        content=json.dumps(
            payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf-8"),
        content_type="application/json", assignment_id=operation.assignment_id,
        fence_operation_id=operation.operation_id,
        fence_operation_attempt=operation.attempt,
        fence_lease_token=operation.lease_token,
    )


def _read_auxiliary_result(artifact):
    with get_storage().open(artifact.storage_key) as stream:
        return json.loads(stream.read().decode("utf-8"))


def _read_auxiliary_candidates(artifact, model_type):
    raw = _read_auxiliary_result(artifact)
    if not isinstance(raw, list):
        raise ValueError("Durable auxiliary result must be a list.")
    return [model_type.model_validate(item) for item in raw]


@router.get("/{task_id}/ai-completions/{job_id}")
async def get_ai_completion(task_id: str, job_id: str, current: User = Depends(require_teacher)):
    try:
        job = workflow_repository.get_operation(job_id, owner_id=current.id)
        if job.assignment_id != task_id or job.operation_type != "ai_completion":
            raise NotFound("ai_completion")
        payload = dict(job.payload or {})
        workflow = workflow_repository.get_live_workflow(
            task_id, owner_id=current.id
        )
        requested = list(payload.get("target_ids") or [])
        applied = list(payload.get("applied_target_ids") or [])
        skipped = list(payload.get("skipped_target_ids") or [])
        progress = job.progress or None
        if (job.status == "running" and (reporter := get_reporter(job.id)) is not None
                and matches_claim(reporter, (job.lease_token, job.lease_expires_at))):
            progress = (await reporter.snapshot()).model_dump(mode="json")
        by_target = {target: sum(item.endswith(f":{target}") for item in applied) for target in (
            "criterion", "reference_answer", "solution_code", "test_cases"
        )}
        return {
            "job_id": job.id, "task_id": task_id,
            "status": "done" if job.status == "done" else ("error" if job.status == "error" else "running"),
            "overwrite_policy": "missing_only", "target_ids": requested,
            "summary": {
                "requested_count": len(requested), "generated_count": len(payload.get("candidates") or []),
                "applied_count": len(applied), "skipped_count": len(skipped),
                "invalid_count": 0, "by_target": by_target,
            },
            "applied_target_ids": applied, "skipped_target_ids": skipped,
            "error": job.error_code, "progress": progress,
            "workflow_revision": workflow.workflow_revision,
            "created_at": job.created_at, "completed_at": job.completed_at,
            "expires_at": job.expires_at or job.created_at + SOURCE_TTL_SECONDS,
            "storage": "database",
        }
    except DomainError as exc:
        return domain_error_response(exc)


# ─── Legacy focused auxiliary uploads retained by existing UI actions ───────


@router.post("/{task_id}/upload_reference")
async def upload_reference(
    task_id: str, file: UploadFile = File(...),
    current: User = Depends(require_teacher),
    registry: ExpertRegistry = Depends(get_scoped_expert_registry),
):
    return await _apply_auxiliary_upload(
        task_id=task_id, file=file, current=current, registry=registry,
        target="reference_answer",
    )


@router.post("/{task_id}/upload_test_cases")
async def upload_test_cases(
    task_id: str, file: UploadFile = File(...),
    current: User = Depends(require_teacher),
    registry: ExpertRegistry = Depends(get_scoped_expert_registry),
):
    return await _apply_auxiliary_upload(
        task_id=task_id, file=file, current=current, registry=registry,
        target="test_cases",
    )


async def _apply_auxiliary_upload(
    *, task_id: str, file: UploadFile, current: User,
    registry: ExpertRegistry, target: str, enable_material_ocr: bool = False,
):
    """Compatibility uploads create candidates; only the apply endpoint mutates."""
    preflight = await preflight_material_import(
        task_id=task_id, file=file, library_material_id=None, targets=json.dumps([target]),
        structure_mode="organized", extraction_hint="", save_to_library=False,
        recognition_provider_id=None, parser_provider_id=None,
        enable_material_ocr=enable_material_ocr, current=current, registry=registry,
    )
    if not isinstance(preflight, dict):
        return preflight
    return await start_material_import(
        task_id=task_id, request=StartMaterialImportRequest(source_token=preflight["source_token"]),
        background_tasks=BackgroundTasks(), current=current, registry=registry,
    )
