"""Read one authorized image source without inventing PDF/native evidence."""
from __future__ import annotations

import hashlib
import time
from typing import TYPE_CHECKING

from backend.domain.errors import PdfEvidenceError, RecognitionError
from backend.recognition import math_regions
from backend.recognition.budget import RecognitionBudget
from backend.recognition.engine import EngineReadInputV1, RecognitionEngine
from backend.recognition.executor import (
    LOCAL_IMAGE_FAILURES,
    ImageDetailPageV1, ReadUnitV1, RecognitionReadBatchV1, _can_continue_after_failure, _snapshot, build_read_batch,
)
from backend.recognition.local_limits import bounded_recognition_progress
from backend.recognition.models import NormalizedRegionV1, RecognitionSourceRefV1
from backend.recognition.planner import RecognitionPlanV1
from backend.recognition.runtime import LocalAdmissionError, RecognitionCapacity, region_budget_key, run_initial_read
from backend.tools.pdf_evidence import (
    ImagePreparedMetadata, ImagePrepareRequest, decode_image_payload, read_image_evidence,
)

if TYPE_CHECKING:
    from backend.progress.tracker import ProgressReporter
    from backend.services.recognition_local_evidence import RecognitionLocalEvidenceReader


async def read_image_plan(
    image_bytes: bytes,
    *,
    authorized_owner_id: str,
    source: RecognitionSourceRefV1,
    plan: RecognitionPlanV1,
    engine: RecognitionEngine | None,
    capacity: RecognitionCapacity,
    progress: ProgressReporter | None = None,
    budget: RecognitionBudget | None = None,
    local_reader: RecognitionLocalEvidenceReader | None = None,
    call_session=None, math_admission=None,
) -> RecognitionReadBatchV1:
    source, plan = _snapshot(source, plan, engine)
    if plan.policy.timeout_mode == "response_only":
        progress = bounded_recognition_progress(progress)
    if source.owner_id != authorized_owner_id or source.content_type not in {"image/png", "image/jpeg", "image/webp", "image/bmp", "image/tiff"} or not isinstance(image_bytes, bytes) or hashlib.sha256(image_bytes).hexdigest() != source.input_sha256:
        raise RecognitionError("recognition_source_mismatch")
    if plan.source_kind != "image" or plan.total_pages != 1 or plan.requested_pages != [1]:
        raise RecognitionError("recognition_plan_changed")
    if any(page.action in {"native", "blank"} or page.input_mode == "document" for page in plan.decisions):
        raise RecognitionError("recognition_plan_changed")
    if local_reader is not None:
        local_reader.assert_context(source, authorized_owner_id=authorized_owner_id)
    budget = budget or RecognitionBudget(source, plan.policy, plan.engine_capabilities)
    budget.assert_context(source, plan.policy, plan.engine_capabilities)
    started = time.monotonic()
    pages, units, stops, failed = [], [], [], set()
    try:
        for decision in plan.decisions:
            if decision.action != "visual":
                continue
            if engine is None or plan.engine_capabilities is None:
                raise RecognitionError("recognition_route_changed")
            for region in decision.regions:
                budget.remaining("read")
                if len(units) >= plan.initial_calls:
                    raise RecognitionError("recognition_budget_exhausted")
                if engine.capabilities != plan.engine_capabilities:
                    raise RecognitionError("recognition_route_changed")
                token_limit = budget.output_limit(8192 if plan.purpose == "submissions"
                                                  and plan.policy.version == "submission-truncated-page-v1" else 4096)
                math_read = math_regions.mode(plan,decision,region)
                if math_read == "crop":
                    token_limit = budget.output_limit(8192)
                command = ImagePrepareRequest(content_type=source.content_type, region=region.as_tuple())
                try:
                    if local_reader is not None:
                        prepared = (await local_reader.read(
                            image_bytes, command, timeout_seconds=budget.local_timeout(10, "read"),
                        )).evidence
                    else:
                        prepared = await read_image_evidence(
                            image_bytes, command, timeout_seconds=budget.local_timeout(10, "read"), progress=progress,
                        )
                except (PdfEvidenceError, RecognitionError) as exc:
                    if math_read != "crop" or exc.code not in LOCAL_IMAGE_FAILURES:
                        raise
                    stops.append(exc.code)
                    continue
                metadata = ImagePreparedMetadata.model_validate({
                    name: getattr(prepared, name) for name in ImagePreparedMetadata.model_fields
                })
                if not pages:
                    pages.append(ImageDetailPageV1(preparation=metadata))
                payload = decode_image_payload(prepared)
                effective_region = NormalizedRegionV1(**dict(zip(("x0", "y0", "x1", "y1"), prepared.effective_region)))
                request = EngineReadInputV1(
                    math_read="crop" if math_read == "crop" else None, purpose=plan.purpose, input_mode="page_image", page_number=1,
                    region=effective_region, content_type="image/png", payload=payload,
                    max_output_tokens=token_limit,
                )
                if call_session is not None:
                    request = call_session.initial_request(request, policy=plan.policy, capabilities=plan.engine_capabilities, budget=budget)
                    if request is None:
                        failed.add(1)
                        continue
                if progress:
                    await progress.set_current_step("recognition_read", message="Reading source evidence")
                try:
                    outcome = await run_initial_read(
                        engine, request, source=source, policy=plan.policy, capabilities=plan.engine_capabilities,
                        region_keys=(region_budget_key(1, region),), budget=budget, capacity=capacity, progress=progress,
                        call_session=call_session,
                    )
                except LocalAdmissionError as exc:
                    failed.add(1)
                    stops.append(exc.code)
                    continue
                candidate = outcome.candidate
                if math_read == "index" and math_regions.successful(candidate) and not outcome.submission_may_exist:
                    rows = math_regions.source_rows(payload, candidate.text)
                    candidate = candidate.model_copy(update={"math_regions": rows})
                units.append(ReadUnitV1(
                    unit_id=f"u{len(units):04d}", page_numbers=[1], region=region, input_mode="page_image",
                    payload_sha256=hashlib.sha256(payload).hexdigest(), payload_bytes=len(payload),
                    candidate=candidate, requested_output_tokens=request.max_output_tokens,
                    submission_may_exist=outcome.submission_may_exist,
                    output_mapping="single_region", image_preparation=metadata,
                ))
                if call_session is not None:
                    error = await call_session.record("initial", units[-1])
                    if error:
                        stops.append(error)
                        break
                if math_read == "index" and not outcome.submission_may_exist:
                    await math_regions.extend_plan(plan,decision,candidate,math_admission)
                if candidate.status == "error":
                    failed.add(1)
                    stops.append(candidate.safe_error_code or "recognition_response_invalid")
                    if _can_continue_after_failure(outcome, engine):
                        continue
                    break
                if candidate.finish_reason == "refused" or "provider_refused" in candidate.warning_codes:
                    failed.add(1)
                    stops.append(candidate.safe_error_code or "provider_content_blocked")
                    if _can_continue_after_failure(outcome, engine):
                        continue
                    break
    except (RecognitionError, PdfEvidenceError) as exc:
        stops.append(exc.code)
    return build_read_batch(source=source, plan=plan, pages=pages, units=units,
                            native_pages=[], failed=failed, stops=stops, started=started, call_session=call_session)
