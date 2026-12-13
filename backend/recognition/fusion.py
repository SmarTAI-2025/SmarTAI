"""Deterministic, lossless evidence assembly; no model, solver, retry or cache I/O.

Whole-page candidates have a common input scope and can be compared directly.
Document-only and cropped output remains independent until a later authorized
alignment/repair stage proves its placement. Native text is never concatenated
with overlapping visual output merely to make the result look complete.
"""
from __future__ import annotations

import hashlib
import json
from typing import Literal

from pydantic import Field, ValidationError, model_validator

from backend.agents.recognition_agent import RecognitionWorkflowReadV1
from backend.domain.errors import RecognitionError
from backend.recognition.executor import ImageDetailPageV1, LOCAL_IMAGE_FAILURES, LOCAL_PDF_FAILURES
from backend.recognition.models import (
    Code, EvidenceModel, NormalizedRegionV1, RecognitionCandidateV1,
    RecognitionCoverageV1, RecognitionDocumentV1, RecognitionPageV1,
    RecognitionSpanV1, RecognitionUnalignedUnitV1, RecognitionUsageV1,
)
from backend.recognition.quality import assess_candidates
from backend.recognition.repair_records import RepairExecutionV1

ASSEMBLY_VERSION = "faithful-assembly-v1"


def _codes(values, limit=32):
    # These are fixed diagnostic codes, never source text or provider errors.
    unique = list(dict.fromkeys(values))
    return unique if len(unique) <= limit else unique[:limit - 1] + ["additional_diagnostics_omitted"]


def _usable(candidate):
    return (candidate is not None and candidate.status == "ok" and candidate.safe_error_code is None
            and candidate.finish_reason != "refused" and "provider_refused" not in candidate.warning_codes)


def _failed(unit):
    candidate = unit.candidate
    return (unit.submission_may_exist or not _usable(candidate) or candidate.finish_reason == "length"
            or "output_truncated" in candidate.warning_codes)


def _is_formula_panel(unit, decisions):
    if len(unit.page_numbers) != 1 or unit.region == NormalizedRegionV1():
        return False
    decision = decisions.get(unit.page_numbers[0])
    return bool(decision and (unit.region in decision.math_regions
                or "scan_formula_crosscheck" in decision.reason_codes and unit.region in decision.regions))


def only_optional_formula_regions_pending(assembly):
    """Classify historical and new pre-send stops without rewriting their evidence."""
    batch, doc = assembly.raw.read_batch, assembly.document
    if (not batch or not doc or assembly.safe_error_code or assembly.raw.locator_halted
            or (assembly.repair_execution and assembly.repair_execution.stop_codes)
            or not doc.coverage.complete or not doc.final_markdown.strip() or not batch.unprocessed_regions
            or batch.unprocessed_pages or any(_failed(unit) for unit in batch.units)
            or any(record.storage_error for record in [*assembly.raw.locator_provenance, *batch.provenance])):
        return False
    stops = set(assembly.raw.stop_codes + batch.stop_codes)
    local = LOCAL_PDF_FAILURES if batch.plan.source_kind == "pdf" else LOCAL_IMAGE_FAILURES
    if not stops or stops - {"provider_vision_not_supported", *local}:
        return False
    decisions = {item.page_number: item for item in batch.plan.decisions}
    readable = {u.page_numbers[0] for u in batch.units if len(u.page_numbers) == 1
                and u.region == NormalizedRegionV1() and u.candidate.text.strip() and not u.submission_may_exist}
    if set(batch.failed_pages) - {region.page_number for region in batch.unprocessed_regions}:
        return False
    return all(region.page_number in readable and region.page_number in decisions
               and region.region != NormalizedRegionV1()
               and (region.region in decisions[region.page_number].math_regions
                    or "scan_formula_crosscheck" in decisions[region.page_number].reason_codes)
               for region in batch.unprocessed_regions)


def retained_formula_panel_failures(assembly):
    """Return failed optional calls only when every source page is accounted for."""
    doc, batch = assembly.document, assembly.raw.read_batch
    if (assembly.safe_error_code or assembly.raw.locator_halted or not doc or not doc.coverage.complete
            or not doc.final_markdown.strip() or "optional_formula_read_unavailable" not in doc.warning_codes or not batch):
        return []
    if any(record.storage_error for record in [*assembly.raw.locator_provenance, *batch.provenance]):
        return []
    decisions = {d.page_number: d for d in batch.plan.decisions}
    readable = {u.page_numbers[0] for u in batch.units if len(u.page_numbers) == 1
                and u.region == NormalizedRegionV1() and not _failed(u) and u.candidate.text.strip()}
    failures = [u for u in batch.units if _failed(u)]
    if any(not _is_formula_panel(u, decisions) or u.page_numbers[0] not in readable for u in failures):
        return []
    causes = {u.candidate.safe_error_code or ("provider_content_blocked" if u.candidate.finish_reason == "refused"
              else "recognition_response_invalid") for u in failures}
    if set(assembly.raw.stop_codes + batch.stop_codes) - causes:
        return []
    return failures


def _identity(raw, prompt_version):
    value = {"assembly_version": "faithful-assembly-v2" if raw.schema_version == 2 else ASSEMBLY_VERSION,
             "request": raw.request.model_dump(mode="json"),
             "execution_policy": raw.execution_policy.model_dump(mode="json"),
             "engine": raw.engine_capabilities.model_dump(mode="json") if raw.engine_capabilities else None,
             "prompt_version": prompt_version}
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


def _native(text):
    return RecognitionCandidateV1(kind="native", status="ok", text=text) if text.strip() else None


def _span(page, native, visual, purpose, *, partial=False):
    assessment = assess_candidates(native, visual, purpose=purpose, page_risks=tuple(page.observation.risks), partial=partial)
    adopted = native if assessment.preferred == "native" else visual if assessment.preferred == "visual" else None
    text = adopted.text if adopted is not None else ""
    return RecognitionSpanV1(
        span_id=f"p{page.page_number:04d}-s0001", order_index=0,
        native_char_start=0 if native is not None else None,
        native_char_end=len(page.native_text) if native is not None else None,
        native=native, visual=visual, final_text=text, adopted_from=adopted.kind if text else "none",
        confidence=assessment.confidence if text else "low", confidence_reasons=list(assessment.reasons),
        issues=list(assessment.issues),
    )


def _build_document(raw: RecognitionWorkflowReadV1, prompt_version: str):
    if raw.total_pages is None:
        return None, "source_extent_unavailable"
    request, batch = raw.request, raw.read_batch
    if request.scope == "document":
        requested = list(range(1, raw.total_pages + 1))
    elif request.scope == "pages":
        requested = request.pages
    else:
        requested = raw.selected_pages

    # Localization detail is useful fallback evidence, not proof that a visual
    # read succeeded. Retain only pages in the requested transcription scope.
    details = {page.page_number: page for page in raw.native_details if page.page_number in requested}
    if batch:
        details.update({page.page_number: page for page in batch.pages})
    if len(details) > 24 or any(len(page.native_text) > 400_000 for page in details.values()):
        return None, "recognition_assembly_limit"
    units = batch.units if batch else []
    grouped = [unit for unit in units if len(unit.page_numbers) != 1 or unit.output_mapping != "single_region"
               or unit.region != NormalizedRegionV1()]
    decisions = {item.page_number: item for item in batch.plan.decisions} if batch else {}
    panels = [unit for unit in grouped if _is_formula_panel(unit, decisions)]
    unaligned = [RecognitionUnalignedUnitV1(
        unit_id=unit.unit_id, page_numbers=unit.page_numbers, region=unit.region, candidate=unit.candidate,
        submission_may_exist=unit.submission_may_exist,
        reason="document_page_alignment_unverified" if len(unit.page_numbers) > 1 else "region_composition_unverified",
    ) for unit in grouped if not _is_formula_panel(unit, decisions)]
    grouped_pages = {p for unit in unaligned for p in unit.page_numbers}
    single = {unit.page_numbers[0]: unit for unit in units if unit not in grouped}
    failed = set(batch.failed_pages if batch else []) | {p for unit in units if _failed(unit) for p in unit.page_numbers}
    partial = set(batch.partial_pages if batch else [])
    # An optional panel cannot invalidate a completed full-page transcription.
    # Uncertain provider submissions remain in the raw call ledger.
    for number, unit in single.items():
        decision = decisions.get(number)
        if decision and ("scan_formula_crosscheck" in decision.reason_codes or decision.math_regions) and not _failed(unit):
            failed.discard(number)
            partial.discard(number)
    processed, pages = [], []
    warnings = list(raw.stop_codes)
    if grouped:
        warnings.extend(unit.reason for unit in unaligned)
    if any(_failed(unit) for unit in panels):
        warnings.append("optional_formula_read_unavailable")
    from backend.recognition.formula_panel import TEX_TOKEN_POLICIES, SOURCE_PANEL_RECHECK_POLICIES, ITEM_CONFIRMATION_POLICIES
    policy_version = raw.execution_policy.version
    for number, detail in sorted(details.items()):
        decision, unit = decisions.get(number), single.get(number)
        native = _native(detail.native_text)
        blank = bool(detail.observation.verified_blank and not any(number in item.page_numbers for item in units))
        incomplete = number in partial or number in grouped_pages or number in failed or decision is None or decision.action in {"blocked", "deferred"}
        spans = [] if blank else [_span(detail, native, unit.candidate if unit else None, request.purpose, partial=incomplete)]
        if isinstance(detail, ImageDetailPageV1):
            geometry = {"geometry_unit": "pixels", "width_pixels": detail.width_pixels, "height_pixels": detail.height_pixels}
        else:
            geometry = {"width_points": detail.width_points, "height_points": detail.height_points}
        conflicts = []
        if panels and unit is not None and not _failed(unit):
            from backend.recognition.formula_panel import conflicting_heading
            for panel in panels:
                if panel.page_numbers == [number] and not _failed(panel) and panel.region not in decision.math_regions:
                    label = conflicting_heading(unit.candidate.text, panel.candidate.text,
                        compare_layout=policy_version in SOURCE_PANEL_RECHECK_POLICIES,
                        explicit_tex_spacing=policy_version in TEX_TOKEN_POLICIES,
                        display_math=policy_version in ITEM_CONFIRMATION_POLICIES)
                    if label and label not in conflicts:
                        conflicts.append(label)
        if conflicts and spans and (policy_version == "printed-formula-panels-v2" or policy_version in SOURCE_PANEL_RECHECK_POLICIES):
            spans[0] = spans[0].model_copy(update={"issues": list(dict.fromkeys([
                *spans[0].issues, "conflicting_printed_formula"]))[:32]})
            if policy_version in SOURCE_PANEL_RECHECK_POLICIES:
                spans[0] = spans[0].model_copy(update={"confidence": "low", "confidence_reasons":
                    list(dict.fromkeys([*spans[0].confidence_reasons, "conflicting_printed_formula"]))[:32]})
        if batch and spans:
            from backend.recognition.math_regions import conflicts as region_conflicts
            if region_conflicts(batch,number,spans[0]):
                spans[0].issues = _codes([*spans[0].issues,"formula_region_conflict"])
                spans[0].confidence = "low"
                spans[0].confidence_reasons = _codes([*spans[0].confidence_reasons,"formula_region_conflict"])
        page = RecognitionPageV1(
            formula_conflicts=conflicts,
            page_index=number - 1, page_number=number, **geometry, native_text=detail.native_text,
            verified_blank=blank, selected_for_visual=bool(decision and decision.action == "visual"),
            selection_reasons=decision.reason_codes if decision else ["localization_evidence_only"], spans=spans,
        )
        pages.append(page)
        if incomplete:
            continue
        if blank or (decision.action == "native" and native is not None) or (unit is not None and _usable(unit.candidate)):
            processed.append(number)
    failed &= set(requested)
    processed = sorted(set(processed) - failed)
    coverage = RecognitionCoverageV1(
        scope=request.scope, total_pages=raw.total_pages, requested_pages=requested, processed_pages=processed,
        failed_pages=sorted(failed), unprocessed_pages=sorted(set(requested) - failed - set(processed)),
        requested_targets=request.targets, missing_targets=raw.unlocated_targets,
        # Locating a label/page does not yet establish the complete problem body.
        unverified_targets=[target for target in request.targets if target not in raw.unlocated_targets],
    )
    final_text = "\n\n".join(span.final_text for page in pages for span in page.spans if span.final_text)
    if len(final_text) > 400_000:
        return None, "recognition_assembly_limit"
    low = not coverage.complete or any(span.confidence == "low" for page in pages for span in page.spans)
    reasons = ["quality_uncalibrated", "coverage_not_semantic_accuracy"]
    if any(span.confidence == "low" for page in pages for span in page.spans):
        reasons.append("low_confidence_content")
    if not coverage.complete:
        reasons.append("coverage_incomplete")
    if request.targets:
        reasons.append("target_content_unverified")
    if raw.budget.pending_calls:
        low = True
        warnings.append("provider_submission_pending")
    usage = RecognitionUsageV1(
        locator_calls=raw.budget.locator_calls, initial_calls=raw.budget.initial_calls,
        empty_recovery_calls=raw.budget.empty_recovery_calls, patch_calls=raw.budget.patch_calls,
        input_tokens=raw.budget.input_tokens, output_tokens=raw.budget.output_tokens,
        duration_ms=raw.budget.duration_ms, usage_complete=raw.budget.usage_complete,
        cache_hits=raw.logical_budget.cache_hits if raw.schema_version == 2 else 0,
    )
    return RecognitionDocumentV1(
        policy_version=raw.execution_policy.version, prompt_version=prompt_version, source=request.source,
        purpose=request.purpose, provider_fingerprint=raw.engine_capabilities.fingerprint if raw.engine_capabilities else "native-only",
        pages=pages, unaligned_units=unaligned, final_markdown=final_text, coverage=coverage,
        confidence="low" if low else "medium", confidence_reasons=_codes(reasons), warning_codes=_codes(warnings, 64),
        usage=usage, result_cache_key=_identity(raw, prompt_version),
    ), None


class RecognitionAssemblyV1(EvidenceModel):
    contract: Literal["smartai.recognition.assembly"] = "smartai.recognition.assembly"
    schema_version: Literal[1] = 1
    assembly_version: Literal["faithful-assembly-v1"] = ASSEMBLY_VERSION
    prompt_version: str = Field(min_length=1, max_length=120)
    raw: RecognitionWorkflowReadV1 = Field(repr=False)
    document: RecognitionDocumentV1 | None
    repair_execution: RepairExecutionV1 | None = Field(default=None, repr=False)
    safe_error_code: Code | None = None
    recognition_complete: Literal[False] = False

    @model_validator(mode="after")
    def exact_derivation(self):
        self.raw = RecognitionWorkflowReadV1.model_validate(self.raw.model_dump(warnings=False))
        expected, error = _build_document(self.raw, self.prompt_version)
        if self.repair_execution is not None:
            from backend.recognition.recheck import build_rechecked_document

            initial = RecognitionAssemblyV1(raw=self.raw, prompt_version=self.prompt_version,
                                            document=expected, safe_error_code=error)
            expected, error = build_rechecked_document(initial, self.repair_execution)
        if self.document != expected or self.safe_error_code != error:
            raise ValueError("assembled output must derive from its complete raw evidence")
        return self


def assemble_recognition(raw: RecognitionWorkflowReadV1, *, prompt_version: str) -> RecognitionAssemblyV1:
    """Retain every raw outcome, even when a bounded document cannot be rendered.

    A digest is a future cache identity, not evidence of a hit or permission to
    persist/reuse the result. The caller supplies the actual adapter prompt
    version. Cached artifacts must later be checked against authorized originals.
    """
    try:
        frozen = RecognitionWorkflowReadV1.model_validate(raw.model_dump(warnings=False))
        document, error = _build_document(frozen, prompt_version)
        return RecognitionAssemblyV1(raw=frozen, prompt_version=prompt_version, document=document, safe_error_code=error)
    except (ValidationError, AttributeError, TypeError):
        raise RecognitionError("recognition_response_invalid") from None
