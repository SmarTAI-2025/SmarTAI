"""Assignment-source adapter shared by formal and compatibility question paths.

Recognition produces saved evidence, never questions or generated solutions.
The caller retains its existing structure/score/review transaction.
"""
from __future__ import annotations
from backend.llm.image_capability import can_attempt_images, image_quality_failure

from dataclasses import dataclass
import asyncio
import hashlib
import logging
import re
import weakref
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import HTTPException
from pydantic import Field, ValidationError, model_validator
from starlette.concurrency import run_in_threadpool

from backend.agents.recognition_agent import RecognitionReadRequestV1
from backend.domain.errors import RecognitionError
from backend.progress.tracker import ProgressReporter
from backend.recognition.local_cache import RecognitionByteCache
from backend.recognition.models import EvidenceModel, RecognitionSourceRefV1, RecognitionPolicyV1
from backend.recognition.runtime import RecognitionCapacity
from backend.services.recognition_artifacts import RecognitionArtifactStore
from backend.services.recognition_runs import RecognitionRunService
from backend.services.recognition_timeouts import apply_source_timeout_profile
from backend.services.question_preparation_diagnostics import formula_conflict_map, formula_conflict_rows, normalize_formula_issue
from backend.services.question_source_batches import printed_formula_summary, read_question_pdf_batches, saved_page_evidence
from backend.services.stage_provider_routing import (
    StageProviderRoute, build_owner_baidu_ocr_skill, stage_provider_configuration_fingerprint,
)
from backend.skills.recognition_reader import BaiduRecognitionEngine, LLMRecognitionEngine, PROMPT_VERSION
from backend.storage import get_storage
from backend.tools.file_processing import extract_text_from_upload, inspect_upload_content, validate_upload_content
from backend.tools.pdf_evidence import PdfIndexRequest, read_pdf_evidence

_CAPACITIES = weakref.WeakKeyDictionary()
_CACHE = RecognitionByteCache()
_VISUAL_TYPES = {"application/pdf", "image/png", "image/jpeg", "image/webp", "image/bmp", "image/tiff"}


async def expire_recognition_cache():
    from backend.knowledge.index import INDEX_CACHE
    while True:
        await asyncio.sleep(30)
        _CACHE.expire()
        # Reuse the existing lifespan task. Large indexes can take time to
        # destruct and builders also take this lock in a worker thread.
        try:
            await asyncio.to_thread(INDEX_CACHE.expire)
        except Exception:
            logging.getLogger(__name__).warning("Knowledge cache expiry failed")


def recognition_capacity():
    loop = asyncio.get_running_loop()
    if loop not in _CAPACITIES:
        _CAPACITIES[loop] = RecognitionCapacity()
    return _CAPACITIES[loop]


@asynccontextmanager
async def recognition_engine(*, owner_id, route, registry, programming_questions=None):
    """One reusable engine adapter; the caller freezes and authorizes the route."""
    skill, engine = None, None
    if route is not None and route.is_baidu_ocr:
        fingerprint = stage_provider_configuration_fingerprint(owner_id=owner_id, route=route, registry=registry)
        skill = build_owner_baidu_ocr_skill(owner_id, route)
        engine = BaiduRecognitionEngine(skill.client, route_id=route.route_id, fingerprint=fingerprint, max_document_pages=1)
    elif route is not None and route.provider is not None and can_attempt_images(route.provider):
        fingerprint = stage_provider_configuration_fingerprint(owner_id=owner_id, route=route, registry=registry)
        engine = LLMRecognitionEngine(route.provider, route_id=route.route_id, fingerprint=fingerprint,
                                      programming_questions=programming_questions)
    try:
        yield engine
    finally:
        if skill is not None:
            await skill.client.aclose()


Page = Annotated[int, Field(strict=True, ge=1, le=10000)]
Target = Annotated[str, Field(min_length=1, max_length=80)]


class QuestionRecognitionOptionsV1(EvidenceModel):
    pages: list[Page] = Field(default_factory=list, max_length=10000)
    targets: list[Target] = Field(default_factory=list, max_length=64)
    search_start_page: Page = 1
    search_window_pages: int = Field(default=500, strict=True, ge=1, le=500)

    @model_validator(mode="after")
    def valid_scope(self):
        if self.pages != sorted(set(self.pages)) or len(self.targets) != len(set(self.targets)):
            raise ValueError("recognition scope must be unique and ordered")
        if any(not target.strip() or any(c in target for c in "\r\n\x00") for target in self.targets):
            raise ValueError("invalid target")
        return self


def _update_options(options, **changes):
    try:
        return QuestionRecognitionOptionsV1.model_validate({**options.model_dump(), **changes})
    except ValidationError:
        raise RecognitionError("recognition_request_invalid") from None


def question_recognition_options(value=None, *, extraction_hint=""):
    try:
        options = (QuestionRecognitionOptionsV1.model_validate_json(value) if isinstance(value, str) and value.strip()
                   else QuestionRecognitionOptionsV1.model_validate(value or {}))
    except (ValidationError, ValueError, TypeError):
        raise RecognitionError("recognition_request_invalid") from None
    # Earlier upload forms only offered a free-text hint. A hint consisting
    # entirely of hierarchical IDs is an explicit target list too; otherwise
    # we would OCR unrelated pages before applying the teacher's selection.
    if not options.targets and re.fullmatch(r"\s*\d+(?:\.\d+){2,}(?:\s*[,，;；、\s]\s*\d+(?:\.\d+){2,})*\s*", extraction_hint):
        targets = list(dict.fromkeys(re.findall(r"\d+(?:\.\d+){2,}", extraction_hint)))
        options = _update_options(options, targets=targets)
    # Only explicit hierarchical question IDs are inferred; ordinary prose,
    # decimal quantities and arbitrary integers must not choose source pages.
    explicit = re.search(r"(?:题号|question\s+numbers?|exercises?)\s*[:：]?\s*([0-9.,，\s\-–]+)", extraction_hint, re.I)
    if not options.targets and explicit:
        targets = []
        for part in re.split(r"[,，\s]+", explicit.group(1).strip()):
            if not part:
                continue
            parts = re.split(r"[-–]", part)
            if len(parts) == 2 and all(item.isdigit() for item in parts):
                start, end = map(int, parts)
                if not 1 <= start <= end <= 10000 or end - start >= 64:
                    raise RecognitionError("recognition_request_invalid")
                targets.extend(str(number) for number in range(start, end + 1))
            elif len(parts) == 1 and re.fullmatch(r"\d+(?:\.\d+)*", part):
                targets.append(part)
            else:
                raise RecognitionError("recognition_request_invalid")
        options = _update_options(options, targets=list(dict.fromkeys(targets)))
    if not options.targets and re.search(r"题|exercise|question", extraction_hint, re.I):
        targets = list(dict.fromkeys(re.findall(r"(?<![\d.])\d+(?:\.\d+){2,}(?![\d.])", extraction_hint)))
        options = _update_options(options, targets=targets)
    if not options.pages:
        match = re.search(r"(?:页码|pages?)\s*[:：]?\s*([0-9 ,，\-]+)", extraction_hint, re.I)
        if match:
            pages = set()
            for part in re.split(r"[,，\s]+", match.group(1).strip()):
                if not part:
                    continue
                ends = part.split("-")
                if len(ends) > 2 or not all(end.isdigit() for end in ends):
                    raise RecognitionError("recognition_request_invalid")
                start, end = int(ends[0]), int(ends[-1])
                if not 1 <= start <= end <= 10000:
                    raise RecognitionError("recognition_request_invalid")
                pages.update(range(start, end + 1))
            try:
                options = QuestionRecognitionOptionsV1.model_validate({**options.model_dump(), "pages": sorted(pages)})
            except ValidationError:
                raise RecognitionError("recognition_request_invalid") from None
    return options


@dataclass(frozen=True)
class QuestionSourceRead:
    text: str
    recognition: dict | None = None
    stored_file_id: str | None = None


async def read_question_source(*, owner_id, task_id, content, filename, content_type=None, model_owner_id=None,
                               route: StageProviderRoute, registry, stored_file_id=None,
                               extraction_hint="", options=None, purpose="problems", reporter=None, text_reader=None,
                               allow_vision=None, binding=None, retry_key=None, acknowledge_pending_retry=False,
                               timeout_profile=None, execution_scope=None, allow_partial=False, on_pages=None,
                               media_slot_timeout_seconds: float | None = 10, programming_questions=None, output_targets=None,
                               include_program_native=False, prior_page_runs=(), fresh_failed_retry=False):
    from backend.services.source_files import persist_problem_source

    scope = question_recognition_options(options, extraction_hint=extraction_hint)
    restricted_role = purpose in {"rubric", "test_cases"}
    allow_vision = not restricted_role if allow_vision is None else allow_vision is True
    reporter = reporter or ProgressReporter(f"recognition-{task_id}")
    inspection = await validate_upload_content(
        content, filename, content_type=content_type, purpose=purpose,
        media_slot_timeout_seconds=media_slot_timeout_seconds,
    )
    media_type = inspection.content_type
    if media_type not in _VISUAL_TYPES:
        if text_reader is None or text_reader is extract_text_from_upload:
            # Text may quote a PDF header, so the built-in reader can repeat
            # the bounded format check. Preserve this caller's admission policy.
            text = await extract_text_from_upload(
                content, filename, purpose=purpose, reporter=reporter,
                media_slot_timeout_seconds=media_slot_timeout_seconds,
            )
        else:
            # Legacy/custom readers retain their existing callback contract.
            text = await text_reader(content, filename, purpose=purpose, reporter=reporter)
        return QuestionSourceRead(text, stored_file_id=stored_file_id)
    total_pages = None
    if media_type == "application/pdf":
        index = await read_pdf_evidence(content, PdfIndexRequest(window_pages=1), progress=reporter, wait_for_slot=True)
        total_pages = index.total_pages
        if scope.pages and max(scope.pages) > index.total_pages:
            raise RecognitionError("question_source_pages_out_of_range")
    if not allow_vision and media_type.startswith("image/"):
        raise RecognitionError("material_ocr_confirmation_required")
    if stored_file_id is None:
        if binding is not None and binding.link != "assignment":
            raise RecognitionError("recognition_source_unavailable")
        stored, _ = await run_in_threadpool(
            persist_problem_source, storage=get_storage(), owner_id=owner_id, task_id=task_id,
            original_name=filename, content=content, content_type=media_type,
        )
        stored_file_id = stored.id
    source = RecognitionSourceRefV1(
        owner_id=owner_id, scope="submission_source" if purpose == "submissions" else "assignment_source",
        business_id=binding.business_id if binding is not None else task_id, stored_file_id=stored_file_id,
        original_name=filename, content_type=media_type, input_sha256=hashlib.sha256(content).hexdigest(),
    )
    # Broad page hints are read in full; the structure extractor still applies
    # the teacher's target IDs. Never silently truncate an explicit page range.
    locate_targets = bool(scope.targets) and len(scope.pages) <= 24
    policy = RecognitionPolicyV1(allow_native_fallback=allow_vision, execution_scope=execution_scope)
    if purpose in {"problems","submissions"} and allow_vision:
        from backend.recognition.math_regions import POLICY
        from backend.recognition.formula_panel import PRINTED_DISPUTE_POLICY
        policy.version = PRINTED_DISPUTE_POLICY if purpose == "problems" else POLICY
    request = RecognitionReadRequestV1(
        source=source, purpose=purpose, scope="targets" if locate_targets else "pages" if scope.pages else "document",
        targets=scope.targets if locate_targets else [], pages=[] if locate_targets else scope.pages,
        page_hints={target: scope.pages for target in scope.targets} if locate_targets and scope.pages else {},
        search_start_page=scope.search_start_page, search_window_pages=scope.search_window_pages,
        policy=policy,
    )
    async with recognition_engine(owner_id=model_owner_id or owner_id, route=route if allow_vision else None, registry=registry,
                                  programming_questions=programming_questions) as engine:
        if media_type.startswith("image/") and engine is None:
            raise RecognitionError("provider_vision_not_supported" if route.provider is not None else "visual_capability_unavailable")
        service = RecognitionRunService(store=RecognitionArtifactStore(get_storage()), capacity=recognition_capacity(),
                                        cache=_CACHE, progress=reporter)
        async def read_native_question_pdf():
            # A visual locator cannot establish that a target is absent when
            # images are unsupported. Read the bounded native page range and
            # let the normal structure extractor apply the teacher's targets.
            native_request = request.model_copy(update={
                "scope": "pages" if scope.pages else "document", "pages": scope.pages,
                "targets": [], "page_hints": {},
            })
            text, summary = await read_question_pdf_batches(
                service=service, request=native_request, content=content, engine=None,
                total_pages=total_pages, reporter=reporter, binding=binding, allow_native_partial=True,
                retry_key=retry_key, acknowledge_pending_retry=acknowledge_pending_retry,
                timeout_profile=timeout_profile, allow_partial=allow_partial, on_pages=on_pages, output_targets=output_targets,
                include_program_native=include_program_native,
                **({"fresh_failed_retry": True} if fresh_failed_retry else {}),
            )
            return QuestionSourceRead(text, summary, stored_file_id)

        if total_pages is not None and engine is None and allow_vision and route.provider is not None:
            return await read_native_question_pdf()
        submission_image = purpose == "submissions" and media_type.startswith("image/") and not locate_targets
        if submission_image or (total_pages is not None and not locate_targets):
            try:
                text, summary = await read_question_pdf_batches(
                    service=service, request=request, content=content, engine=engine,
                    total_pages=1 if submission_image else total_pages, reporter=reporter, binding=binding, retry_key=retry_key,
                    acknowledge_pending_retry=acknowledge_pending_retry,
                    timeout_profile=timeout_profile, allow_partial=allow_partial, on_pages=on_pages, output_targets=output_targets,
                    include_program_native=include_program_native,
                    **({"prior_page_runs": prior_page_runs} if prior_page_runs else {}),
                    **({"fresh_failed_retry": True} if fresh_failed_retry else {}),
                )
            except RecognitionError as exc:
                if not allow_vision and exc.code in {"visual_capability_unavailable", "ocr_empty_result"}:
                    raise RecognitionError("material_ocr_confirmation_required", **(exc.details or {})) from None
                if submission_image or exc.code != "provider_vision_not_supported" or not allow_vision or engine is None:
                    raise
                # An actual image rejection says nothing about native PDF text.
                # Replan without vision; no second provider request is made.
                return await read_native_question_pdf()
            if not allow_vision and summary.get("error_code") == "visual_capability_unavailable":
                summary["error_code"] = "material_ocr_confirmation_required"
            return QuestionSourceRead(text, summary, stored_file_id)
        timed_request = apply_source_timeout_profile(request, engine=engine, timeout_profile=timeout_profile,
                                                     total_pages=total_pages)
        from backend.services.question_source_batches import read_with_truncation_recovery, teacher_output_diagnostics
        run = await read_with_truncation_recovery(
            service, timed_request, content, engine=engine, prompt_version=PROMPT_VERSION, authorized_owner_id=owner_id, binding=binding,
            retry_key=retry_key, acknowledge_pending_retry=acknowledge_pending_retry,
            **({"fresh_failed_retry": True} if fresh_failed_retry else {}),
        )
        if media_type == "application/pdf" and allow_vision and engine is not None and run.safe_error_code == "provider_vision_not_supported":
            if total_pages is not None:
                return await read_native_question_pdf()
            run = await service.run(
                request, content, engine=None, prompt_version=PROMPT_VERSION,
                authorized_owner_id=owner_id, binding=binding, retry_key=retry_key,
                acknowledge_pending_retry=acknowledge_pending_retry,
                **({"fresh_failed_retry": True} if fresh_failed_retry else {}),
            )
    if run.status == "already_running":
        raise RecognitionError("recognition_already_running")
    assembly = run.assembly
    if assembly is None or assembly.document is None:
        if not allow_vision and run.safe_error_code == "visual_capability_unavailable":
            raise RecognitionError("material_ocr_confirmation_required")
        raise RecognitionError(run.safe_error_code or "recognition_artifact_unavailable")
    document = assembly.document
    text = document.final_markdown
    # A nonempty first page is not a successful document read. Keep the durable
    # page artifacts for recovery, but never let missing source evidence become
    # an apparently unanswered question in the structure parser.
    coverage = document.coverage
    if on_pages is not None:
        ready = [saved_page_evidence(page, output_targets=output_targets, include_program_native=include_program_native,
                                     submission_assembly=assembly if purpose == "submissions" else None)
                 for page in document.pages if page.page_number in coverage.processed_pages]
        if ready:
            await on_pages(ready)
    incomplete = bool(coverage.failed_pages or coverage.unprocessed_pages or coverage.missing_targets)
    failure_code = run.safe_error_code or assembly.safe_error_code
    if not allow_vision and failure_code == "visual_capability_unavailable":
        failure_code = "material_ocr_confirmation_required"
    diagnostics = recognition_page_diagnostics(assembly)
    if purpose != "submissions":
        output_code, details = teacher_output_diagnostics(run)
        failure_code = failure_code or output_code
        diagnostics["page_errors"].extend(details)
    if incomplete and not (allow_partial and text.strip()):
        raise RecognitionError(
            failure_code or "question_source_incomplete",
            failed_pages=sorted(set(coverage.failed_pages) | set(coverage.unprocessed_pages)),
            processed_pages=coverage.processed_pages,
            page_diagnostics=diagnostics,
        )
    if not text.strip():
        if not allow_vision and run.safe_error_code == "visual_capability_unavailable":
            raise RecognitionError("material_ocr_confirmation_required")
        if run.safe_error_code == "visual_capability_unavailable" and route.provider is not None:
            raise RecognitionError("provider_vision_not_supported" if not can_attempt_images(route.provider) else "image_recognition_unconfirmed")
        failure_code = failure_code or "ocr_empty_result"
        failure_code = image_quality_failure(failure_code, document)
        raise RecognitionError(failure_code)
    summary = dict(
        schema_version=1, operation_id=run.operation_id, status="failed" if incomplete else run.status,
        artifact_ids=list(run.artifact_ids), coverage=document.coverage.model_dump(mode="json"),
        confidence=document.confidence, warning_codes=document.warning_codes,
        **printed_formula_summary(document.pages),
        confidence_reasons=document.confidence_reasons,
        error_code=(failure_code or "question_source_incomplete") if incomplete else run.safe_error_code,
        page_diagnostics=diagnostics,
        usage=run.current_usage.model_dump(mode="json"), operation_usage=run.operation_usage.model_dump(mode="json"),
        requires_review=True,
    )
    return QuestionSourceRead(text, summary, stored_file_id)


def recognition_page_diagnostics(assembly):
    """Public-safe page facts only; never provider response text or credentials."""
    coverage = assembly.document.coverage
    errors = []
    batch = assembly.raw.read_batch
    for unit in batch.units if batch else []:
        candidate = unit.candidate
        if candidate.status != "error":
            continue
        for page in unit.page_numbers:
            if page in coverage.failed_pages:
                errors.append(dict(page=page, error_code=candidate.safe_error_code or "recognition_response_invalid",
                                   status_code=candidate.upstream_status_code))
    return dict(total_pages=coverage.total_pages, processed_pages=coverage.processed_pages,
                failed_pages=coverage.failed_pages, unprocessed_pages=coverage.unprocessed_pages,
                page_errors=errors)


def recognition_has_failure(summary):
    """Concrete missing source evidence cannot be accepted as complete material."""
    if not summary:
        return False
    coverage = summary.get("coverage") or {}
    return bool(summary.get("error_code") or any(
        coverage.get(key) for key in ("failed_pages", "unprocessed_pages", "missing_targets")
    ))


def recognition_requires_confirmation(summary):
    """Actual failure evidence and numeric confidence, never an uncalibrated label."""
    from backend.domain.confidence_policy import confidence_requires_review
    return recognition_has_failure(summary) or confidence_requires_review((summary or {}).get("confidence"))


def attach_recognition_review(packages, sources):
    """Project per-question confidence and concrete source failures separately."""
    from backend.domain.confidence_policy import confidence_needs_attention

    for q_id, problem in packages.items():
        problem["preparation_issues"] = [normalize_formula_issue(issue) for issue in problem.get("preparation_issues", [])]
        confidence = problem.get("recognition_confidence")
        if confidence_needs_attention(confidence):
            issue_id = f"recognition_confidence_{q_id}"
            issues = problem.setdefault("preparation_issues", [])
            if not any(item.get("issue_id") == issue_id for item in issues):
                issues.append(dict(
                    issue_id=issue_id, q_id=q_id, field="stem", severity="warning",
                    status="open", code="low_confidence", source_ids=[],
                    details=dict(confidence=confidence, confidence_scope="question"),
                ))
    for source in sources:
        summary = source.get("recognition")
        if not summary:
            continue
        coverage = summary.get("coverage") or {}
        incomplete = any(coverage.get(key) for key in ("failed_pages", "unprocessed_pages", "missing_targets"))
        conflicts = formula_conflict_map([summary])
        if conflicts:
            for q_id, details in formula_conflict_rows(packages, conflicts).items():
                problem = packages[q_id]
                issues = problem.setdefault("preparation_issues", [])
                existing = next((i for i in issues if i.get("details", {}).get("reason") == "conflicting_printed_formula"), None)
                if existing:
                    if details.get("formula_items") and summary["operation_id"] in existing.get("source_ids", []):
                        existing["details"].update(details)
                    continue
                problem["review_status"] = "needs_review"
                issues.append(dict(issue_id=f"formula_conflict_{q_id}", q_id=q_id, field="stem", severity="warning",
                    status="open", code="recognition_needs_review", source_ids=[summary["operation_id"]],
                    details=details))
        if not recognition_has_failure(summary):
            continue
        for q_id, problem in packages.items():
            issue_id = "recognition_" + hashlib.sha256(f"{summary.get('operation_id')}:{q_id}".encode()).hexdigest()[:24]
            issues = problem.setdefault("preparation_issues", [])
            if any(item.get("issue_id") == issue_id for item in issues):
                continue
            problem["review_status"] = "needs_review"
            issues.append(dict(
                issue_id=issue_id, q_id=q_id, field="stem", severity="blocking", status="open",
                code="recognition_partial" if incomplete else "recognition_needs_review",
                source_ids=[summary["operation_id"]], details=dict(coverage=coverage,
                    artifact_ids=summary.get("artifact_ids", []), error_code=summary.get("error_code"),
                    confidence_scope="source"),
            ))
