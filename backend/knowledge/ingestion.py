"""Whole-document ingestion: bounded page batches, not one giant LLM prompt."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from pathlib import Path
import sys

from starlette.concurrency import run_in_threadpool

from backend.agents.recognition_agent import RecognitionReadRequestV1
from backend.db import knowledge_ingestion_repository as repo
from backend.db.knowledge_repository import get_document
from backend.db.file_repository import get_file
from backend.config import settings
from backend.domain.errors import DomainError, RecognitionError, ValidationError
from backend.knowledge.evidence import KnowledgeEvidenceStore
from backend.progress.tracker import ProgressReporter
from backend.recognition.models import RecognitionPolicyV1, RecognitionSourceRefV1
from backend.services.recognition_artifacts import RecognitionArtifactBindingV1
from backend.services.recognition_runs import RecognitionRunService
from backend.services.question_sources import recognition_capacity, recognition_engine, _CACHE
from backend.services.stage_provider_routing import resolve_stage_provider_route, stage_provider_configuration_fingerprint
from backend.skills.recognition_reader import PROMPT_VERSION
from backend.storage import get_storage
from backend.tools.media_validation import validate_media_content
from backend.rag.chunker import MAX_STORED_FILE_BYTES
from backend.services.upload_contract import UploadContractError, validate_upload

logger = logging.getLogger(__name__)
POLICY = "knowledge-economy-v1"


def frozen_configuration(owner_id, registry, requested_route_id=None, *, native_only=False, require_visual=False):
    if native_only:
        if require_visual:
            raise ValidationError("Images require a vision/OCR model.", code="knowledge_image_requires_ocr")
        if requested_route_id:
            raise ValueError("Native-only ingestion cannot select an OCR model.")
        return dict(policy_version=POLICY, prompt_version=PROMPT_VERSION,
                    route_id=None, route_fingerprint=None, native_only=True)
    route = None
    try:
        route = resolve_stage_provider_route(owner_id=owner_id, registry=registry, requested_route_id=requested_route_id)
    except DomainError:
        if requested_route_id or require_visual:
            raise
    if require_visual:
        from backend.llm.image_capability import can_attempt_images
        if route is None:
            raise ValidationError("Images require a vision/OCR model.", code="vision_provider_required")
        if not route.is_baidu_ocr and (route.provider is None or not can_attempt_images(route.provider)):
            raise RecognitionError("provider_vision_not_supported")
    return dict(policy_version=POLICY, prompt_version=PROMPT_VERSION,
        route_id=route.route_id if route else None,
        route_fingerprint=stage_provider_configuration_fingerprint(owner_id=owner_id, route=route, registry=registry) if route else None)


NATIVE_INPUT_ERRORS = {"source_docx_limit_exceeded", "source_docx_invalid", "source_docx_incomplete", "source_text_too_large"}


def _read_source(job):
    return read_original(job.document_id, job.owner_id)


def read_original(document_id, owner_id):
    maximum = MAX_STORED_FILE_BYTES
    document = get_document(document_id, owner_id)
    if document is None:
        raise RecognitionError("recognition_source_unavailable")
    stored = get_file(file_id=document.stored_file_id, owner_id=owner_id)
    if stored is None or stored.availability_status != "available" or stored.size_bytes > maximum:
        raise RecognitionError("recognition_source_unavailable")
    storage = get_storage()
    if stored.storage_backend != storage.name:
        raise RecognitionError("recognition_source_unavailable")
    with storage.open(stored.storage_key) as stream:
        body = stream.read(maximum + 1)
    if len(body) != stored.size_bytes or hashlib.sha256(body).hexdigest() != document.sha256:
        raise RecognitionError("recognition_source_mismatch")
    try:
        validate_upload("course_knowledge", stored.original_name, body, from_library=True)
    except UploadContractError as exc:
        raise RecognitionError(exc.code) from None
    return document, body


async def native_units(filename, body):
    if Path(filename).suffix.lower() == ".docx":
        from fastapi import HTTPException
        from backend.tools.file_processing import _extract_docx_text
        try:
            text = await _extract_docx_text(body, slot_timeout_seconds=None)
        except HTTPException as exc:
            raise RecognitionError(exc.detail["code"]) from None
        return dict(units=[text[i:i + 80000] for i in range(0, len(text), 80000)] or [""],
                    unit="section", warning_codes=[])
    process = await asyncio.create_subprocess_exec(sys.executable, "-B", "-m", "backend.knowledge.native_worker",
        Path(filename).suffix.lower(), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        async with asyncio.timeout(10):
            output, _ = await process.communicate(body)
        if process.returncode or len(output) > 64 * 1024 * 1024:
            raise RecognitionError("recognition_request_invalid")
        return json.loads(output)
    finally:
        if process.returncode is None:
            process.kill()
            await asyncio.shield(process.wait())


def _page_result(run):
    assembly = run.assembly
    document = assembly.document if assembly else None
    evidence = dict(artifact_ids=list(run.artifact_ids), usage=run.operation_usage.model_dump(mode="json"),
                    error_code=run.safe_error_code)
    if document is None:
        return "", "failed", evidence
    warnings = list(document.warning_codes)
    if assembly.raw.read_batch:
        if any(getattr(p, "reading_order_unverified", False) for p in assembly.raw.read_batch.pages):
            warnings.append("knowledge_layout_unverified")
        for decision in assembly.raw.read_batch.plan.decisions:
            if "knowledge_native_math_unverified" in decision.reason_codes:
                warnings.append("knowledge_native_math_unverified")
            if "risk_layout" in decision.reason_codes:
                warnings.append("knowledge_layout_unverified")
    evidence.update(confidence=document.confidence, warning_codes=sorted(set(warnings)))
    if not document.coverage.complete:
        state = "failed"
        evidence["warning_codes"] = sorted(set(warnings + ["coverage_incomplete"]))
    elif run.safe_error_code and not getattr(run, "retained_source_after_optional_read", False):
        # Partial text stays searchable, but a failed read must stay a gap.
        state = "failed"
    elif all(page.verified_blank for page in document.pages) and document.pages:
        state = "blank_confirmed"
    elif not document.final_markdown.strip():
        state = "failed"
    else:
        state = "searchable_with_warning" if warnings or document.confidence != "high" or run.safe_error_code else "searchable"
    return document.final_markdown, state, evidence


class KnowledgeIngestionWorker:
    def __init__(self, *, registry_factory=None, page_reader=None):
        if registry_factory is None:
            from backend.services.task_facade import _registry_for_owner
            registry_factory = _registry_for_owner
        self.registry_factory, self.page_reader = registry_factory, page_reader
        self.stopped = False

    def stop(self):
        self.stopped = True

    async def run_once(self, job_id=None):
        job = await run_in_threadpool(repo.claim_next, job_id=job_id)
        if job is None:
            return False
        reporter = ProgressReporter(job.id)
        owner = asyncio.current_task()
        lease_lost = False
        budget = None
        async def renew():
            nonlocal lease_lost
            try:
                while True:
                    await asyncio.sleep(60)
                    async with asyncio.timeout(10):
                        if not await run_in_threadpool(repo.heartbeat, job, **({"active_seconds": budget.elapsed} if budget else {})):
                            return
            except Exception:
                lease_lost = True
                owner.cancel()  # A fenced worker must stop before sending more work.
        heartbeat = asyncio.create_task(renew())
        try:
            from backend.services.workflow_deadlines import processing_budget, run_owned_work, CHECKPOINT_KEY
            clock = job.configuration[CHECKPOINT_KEY]
            async with processing_budget(job.id, kind="knowledge_ingestion",
                    started_at=clock["started_at"], deadline_at=clock["deadline_at"], active_seconds=clock.get("active_seconds")) as budget:
                from backend.services.workflow_deadlines import MAX_EXECUTION_ATTEMPTS
                if job.configuration.get("abandoned_claims", 0) >= MAX_EXECUTION_ATTEMPTS:
                    raise RecognitionError("knowledge_ingestion_failed")
                await run_owned_work(self._process_job(job, reporter))
        except asyncio.CancelledError:
            # Keep any before-submit marker. Resumption never assumes a cancelled
            # HTTP client cancelled work already accepted by its provider.
            if not lease_lost or owner.cancelling() > 1:
                raise
            owner.uncancel()  # Losing one job must not stop the shared worker loop.
        except Exception as exc:
            code = exc.code if isinstance(exc, DomainError) else "knowledge_ingestion_failed"
            try:
                immutable = code in NATIVE_INPUT_ERRORS
                await run_in_threadpool(repo.release, job, status="failed" if immutable else "paused", error=code)
            except DomainError:
                pass
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)
            from backend.progress.tracker import remove_reporter
            remove_reporter(job.id)
        return True

    async def _process_job(self, job, reporter):
        from backend.services.submission_work_budget import current_budget
        budget = current_budget()
        def clock_sample():
            return {"active_seconds": budget.elapsed} if budget else {}

        document, body = await run_in_threadpool(_read_source, job)
        visual = document.content_type == "application/pdf" or (document.content_type or "").startswith("image/")
        native = None
        if document.content_type == "application/pdf":
            from fastapi import HTTPException
            await reporter.set_current_step("knowledge_inspect", message="Checking PDF page count")
            try:
                metadata = await validate_media_content(body, document.content_type, max_pdf_pages=10_000,
                                                        wait_for_slot=True, slot_timeout_seconds=None)
            except HTTPException as exc:
                code = exc.detail.get("code") if isinstance(exc.detail, dict) else None
                if code in {"pdf_invalid", "pdf_encrypted", "pdf_input_too_large", "pdf_page_limit_exceeded"}:
                    raise RecognitionError(code) from None
                raise RecognitionError({408: "pdf_evidence_timeout", 503: "pdf_processing_unavailable"}.get(
                    exc.status_code, "pdf_processing_failed")) from None
            total = metadata["page_count"]
        elif visual:
            total = 1
        else:
            native = await native_units(document.original_name, body)
            total = len(native["units"])
        await run_in_threadpool(repo.initialize, job, total, unit=native["unit"] if native else "page",
                               warning_codes=native["warning_codes"] if native else ())
        route, registry = None, None
        provider_stop = job.configuration.get("provider_stop")
        if visual and not provider_stop and job.configuration.get("route_id"):
            registry = await run_in_threadpool(self.registry_factory, job.owner_id)
            try:
                route = resolve_stage_provider_route(owner_id=job.owner_id, registry=registry,
                                                     requested_route_id=job.configuration["route_id"])
                fingerprint = stage_provider_configuration_fingerprint(owner_id=job.owner_id, route=route, registry=registry)
                if fingerprint != job.configuration.get("route_fingerprint"):
                    raise RecognitionError("recognition_route_changed")
            except (ValidationError, RecognitionError) as exc:
                if document.content_type != "application/pdf":
                    raise
                # A frozen route cannot be replaced silently. Native reads need no credentials.
                route, provider_stop = None, exc.code
        source = RecognitionSourceRefV1(owner_id=job.owner_id, scope="knowledge_document", business_id=document.id,
            stored_file_id=document.stored_file_id, input_sha256=document.sha256, original_name=document.original_name,
            content_type=document.content_type) if visual else None
        async with recognition_engine(owner_id=job.owner_id, route=route, registry=registry) as engine:
            extra_left = 2
            for page in await run_in_threadpool(repo.next_pages, job):
                if self.stopped:
                    break
                reused = await run_in_threadpool(repo.reusable_page, job, page)
                if reused is not None:
                    await run_in_threadpool(repo.prepare_page, job, page.id, batch_extra_remaining=0)
                    await run_in_threadpool(repo.finish_page, job, page.id, **reused, **clock_sample())
                    continue
                page = await run_in_threadpool(repo.prepare_page, job, page.id, batch_extra_remaining=extra_left)
                await reporter.set_current_step("knowledge_page", message=f"Processing page {page.page_number} of {total}")
                if native:
                    text = native["units"][page.page_number - 1]
                    warnings = native["warning_codes"]
                    # Office images are not evidence of a blank or fully read
                    # page. Native text remains useful but coverage is partial.
                    state = "failed" if warnings else "searchable" if text.strip() else "blank_confirmed"
                    evidence = dict(confidence="medium", warning_codes=warnings, artifact_ids=[],
                                    usage=dict(initial_calls=0, input_tokens=0, output_tokens=0, usage_complete=True))
                else:
                    repository = repo.KnowledgeRunRepository(job, page.id)
                    policy = RecognitionPolicyV1(version=POLICY, max_detail_pages=1, max_regions=1,
                        max_initial_calls=1, max_calls=1 + int(page.extra_allowed), max_locator_calls=0,
                        max_empty_recoveries=int(page.extra_allowed), max_patches=int(page.extra_allowed),
                        timeout_mode="response_only", per_call_seconds=settings.llm_timeout)
                    request = RecognitionReadRequestV1(source=source, purpose="knowledge", scope="pages",
                        pages=[page.page_number], search_start_page=page.page_number, search_window_pages=1, policy=policy)
                    service = RecognitionRunService(store=KnowledgeEvidenceStore(repository, progress=reporter),
                        capacity=recognition_capacity(), cache=_CACHE, progress=reporter,
                        operation_repository=repository, binding_resolver=repository.resolve_binding)
                    run = await (self.page_reader or service.run)(request, body, engine=None if provider_stop else engine,
                        prompt_version=job.configuration["prompt_version"], authorized_owner_id=job.owner_id,
                        binding=RecognitionArtifactBindingV1(link="knowledge_document", business_id=document.id))
                    text, state, evidence = _page_result(run)
                    if provider_stop and evidence.get("error_code") == "visual_capability_unavailable":
                        evidence.update(error_code=None, model_skipped_reason=provider_stop)
                    extra_left -= min(1, run.operation_usage.patch_calls + run.operation_usage.empty_recovery_calls)
                stopped = await run_in_threadpool(repo.finish_page, job, page.id, text=text, state=state,
                                                  evidence=evidence, **clock_sample())
                provider_stop = provider_stop or stopped
        await run_in_threadpool(repo.release, job, **clock_sample())

    async def _watch_deadlines(self):
        while not self.stopped:
            try:
                await run_in_threadpool(repo.expire_overdue_ingestions)
            except Exception as exc:
                logger.warning("Knowledge deadline check failed; type=%s", type(exc).__name__)
            await asyncio.sleep(2)

    async def run_forever(self):
        watcher = asyncio.create_task(self._watch_deadlines())
        try:
            await self._run_batches()
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)

    async def _run_batches(self):
        while not self.stopped:
            try:
                worked = await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Knowledge ingestion batch failed; durable lease will expire")
                worked = False
            await asyncio.sleep(.1 if worked else 2)
