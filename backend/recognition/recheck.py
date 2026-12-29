"""Source-bound, one-extra-call rechecks; initial evidence is never overwritten."""
from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING

from pydantic import ValidationError

from backend.domain.errors import PdfEvidenceError, RecognitionError
from backend.recognition.budget import RecognitionBudget, validate_budget_accounting, validate_budget_timing
from backend.recognition.engine import EngineRepairInputV1, RecognitionEngine
from backend.recognition.executor import LOCAL_IMAGE_FAILURES, LOCAL_PDF_FAILURES
from backend.recognition.formula_focus import difference, witnessed
from backend.recognition.formula_panel import PRINTED_DISPUTE_POLICY, SPLIT_SPAN_POLICIES
from backend.recognition.local_limits import bounded_recognition_progress
from backend.recognition.models import NormalizedRegionV1, RecognitionDocumentV1, RecognitionPatchV1
from backend.recognition.repair_records import (
    RECHECK_VERSION, RepairCallEvidenceV1, RepairExecutionV1, RepairImageEvidenceV1,
)
from backend.recognition.repair_response import REPAIR_PROMPT_VERSION, parse_repair_response
from backend.recognition.repair_selection import select_repair_targets
from backend.recognition.runtime import LocalAdmissionError, RecognitionCapacity, can_continue_reading, region_budget_key, run_repair_call
from backend.tools.pdf_evidence import (
    ImagePrepareRequest, ImagePreparedMetadata, ImagePreparedResult,
    PdfRenderResult, decode_pdf_payload, read_image_evidence, read_pdf_evidence,
    recognition_page_render, whole_page_render_size,
)

if TYPE_CHECKING:
    from backend.progress.tracker import ProgressReporter
    from backend.recognition.fusion import RecognitionAssemblyV1
    from backend.services.recognition_local_evidence import RecognitionLocalEvidenceReader


def _codes(values, limit=32):
    unique = list(dict.fromkeys(values))
    return unique if len(unique) <= limit else unique[:limit - 1] + ["additional_diagnostics_omitted"]


def _initial_halt(initial, *, engine):
    raw = initial.raw
    if raw.schema_version == 2:
        provenance = [*raw.locator_provenance, *(raw.read_batch.provenance if raw.read_batch else [])]
        if any(record.storage_error for record in provenance):
            return "repair_initial_persistence_failed"
        if any(code.startswith("recognition_cache_") for code in raw.stop_codes):
            return "repair_initial_cache_failed"
    if raw.budget.pending_calls:
        return "repair_initial_submission_pending"
    if raw.locator_halted:
        return "repair_initial_localization_failed"
    if raw.read_batch and any(
        (unit.candidate.status == "error" or unit.candidate.safe_error_code is not None)
        and not can_continue_reading(unit.candidate, engine=engine)
        for unit in raw.read_batch.units
    ):
        return "repair_initial_read_failed"
    return None


def _halts_remaining_rechecks(call, *, engine):
    # Invalid, truncated and empty replies retain the original text. The
    # selector has already reserved distinct targets in the original budget.
    candidate = call.result.candidate
    return call.submission_may_exist or (candidate.status == "error" and not can_continue_reading(candidate, engine=engine))


def _records(raw):
    if raw.schema_version == 2:
        from backend.recognition.workflow_v2 import current_records
        return current_records(raw)
    result = [(call.result.candidate, call.submission_may_exist, call.requested_output_tokens)
              for call in raw.locator_calls]
    if raw.read_batch:
        result.extend((unit.candidate, unit.submission_may_exist, unit.requested_output_tokens)
                      for unit in raw.read_batch.units)
    return result


def _pdf_recheck_render(raw, context):
    page = next(page for page in raw.read_batch.pages if page.page_number == context.page_number)
    command = recognition_page_render(page, context.region.as_tuple(), raw.request.purpose, math_crop=context.formula_view=="math_region" and any(context.region in d.math_regions for d in raw.read_batch.plan.decisions if d.page_number == page.page_number))
    preparation = "pdf_render_scale_2" if command.scale == 2 else "pdf_render_fitted"
    return page, command, preparation


def _focused_view(raw, target):
    context = target.context
    if context.formula_view == "handwritten":
        parent, = [unit for unit in raw.read_batch.units if unit.unit_id == target.unit_id]
        return parent, raw.read_batch.submission_views[target.unit_id]
    confirm = context.formula_view in {"confirm", "list_confirm"}
    window, = [w for w in raw.read_batch.formula_windows
               if (w.panel_id if confirm else w.whole_id) == target.unit_id and w.heading == context.formula_headings[0]]
    parent, = [u for u in raw.read_batch.units if u.unit_id == window.panel_id and u.payload_sha256 == window.parent_sha256]
    return parent, window.views[int(confirm)]


def _validate_image(raw, target, unit, image):
    if (image.source_sha256 != raw.request.source.input_sha256
            or image.page_number != target.context.page_number or image.region != target.context.region):
        raise ValueError("recheck image must retain its source page and exact region")
    if target.context.formula_view in {"focus","confirm","handwritten","list_read","list_confirm"}:
        parent, view = _focused_view(raw, target)
        if (image.preparation != "formula_window" or view.region != image.region or image.payload_sha256 != view.sha256
                or image.payload_bytes != view.size or (image.width,image.height) != view.pixel_size):
            raise ValueError("focused reading must retain its exact witnessed subimage")
        return
    if raw.request.source.content_type == "application/pdf":
        page, command, preparation = _pdf_recheck_render(raw, target.context)
        if image.preparation != preparation or image.image_preparation is not None:
            raise ValueError("PDF recheck cannot invent image-source metadata")
        if (image.width, image.height) != whole_page_render_size(
                page.width_points, page.height_points, scale=command.scale, region=command.region):
            raise ValueError("PDF recheck dimensions disagree with source geometry")
    elif image.preparation != "oriented_image" or image.image_preparation != unit.image_preparation:
        raise ValueError("recheck must preserve the inspected image transformation")
    if target.context.localized_formula:
        panels = [other for other in raw.read_batch.units if other.page_numbers == unit.page_numbers
                  and other.region == image.region and other.input_mode == "page_image"]
        if len(panels) != 1:
            raise ValueError("recheck panel must match one inspected region")
        unit = panels[0]
    # The recheck must reproduce the original inspected pixels.
    if unit.input_mode == "page_image" and (
        image.payload_sha256 != unit.payload_sha256 or image.payload_bytes != unit.payload_bytes
    ):
        raise ValueError("same-source recheck pixels differ from the original inspected region")


def _witness(result):
    context = result.context
    change = difference(context.before_text, context.formula_comparisons[0], context.formula_headings[0])
    return change, witnessed(result.candidate.text, change) if change and result.parse_status == "ok" else None


def _no_confirmation(target, calls, policy_version):
    if target.context.formula_view == "list_confirm" and calls:
        result = calls[-1].result
        if not result or result.context.formula_view != "list_read" or result.context.span_id != target.context.span_id:
            return True
        observation = _item_confirmation(result)
        if policy_version in SPLIT_SPAN_POLICIES:
            # A malformed list can still contain readable ink. The reserved
            # independently bounded view may confirm previously disputed items.
            return calls[-1].submission_may_exist or not (result.candidate.status == "ok" and
                result.candidate.finish_reason != "refused" and (not observation or observation.pending))
        return not (result.parse_status == "ok" and observation and observation.needs_witness)
    if target.context.formula_view != "confirm" or not calls:
        return False
    previous = calls[-1].result
    return previous is None or (previous.context.formula_view == "focus"
            and previous.context.span_id == target.context.span_id and _witness(previous)[1] is None)


def _validate_execution(initial, execution):
    raw, caps = initial.raw, initial.raw.engine_capabilities
    expected = select_repair_targets(initial)
    if execution.selection != expected or execution.prompt_version != REPAIR_PROMPT_VERSION:
        raise ValueError("recheck must retain its exact initial selection and prompt")
    if [call.unit_id for call in execution.calls] != [target.unit_id for target in expected.targets[:len(execution.calls)]]:
        raise ValueError("rechecks must be a prefix of the selected original units")
    if len(execution.calls) < len(expected.targets) and not execution.stop_codes:
        raise ValueError("unattempted selected rechecks require an explicit stop")
    halt = _initial_halt(initial, engine=None)
    if halt and (execution.calls or halt not in execution.stop_codes):
        raise ValueError("initial failed or pending submissions must halt every recheck")
    units = {unit.unit_id: unit for unit in raw.read_batch.units} if raw.read_batch else {}
    records, counts = _records(raw), {"empty_recovery": 0, "patch": 0}
    for index, call in enumerate(execution.calls):
        target, unit = expected.targets[index], units[call.unit_id]
        image = call.image
        if image is not None:
            _validate_image(raw, target, unit, image)
        if _no_confirmation(target, execution.calls[:index], raw.execution_policy.version):
            reason = "formula_list_confirmation_not_needed" if target.context.formula_view == "list_confirm" else "formula_first_view_inconclusive"
            if call.safe_error_code != reason or image is not None or call.result is not None:
                raise ValueError("an unreadable first view cannot authorize its confirming read")
            continue
        if call.result is None:
            local = LOCAL_PDF_FAILURES if raw.request.source.content_type == "application/pdf" else LOCAL_IMAGE_FAILURES
            independent = call.safe_error_code in local | LocalAdmissionError.codes or call.safe_error_code == "repair_" + target.kind + "_limit"
            if call.safe_error_code not in execution.stop_codes or (index != len(execution.calls) - 1 and not independent):
                raise ValueError("only recorded local failures permit another independent recheck")
            continue
        candidate = call.result.candidate
        if (caps is None or call.result.context != target.context
                or candidate.provider_route_id != caps.route_id or candidate.kind != caps.candidate_kind):
            raise ValueError("repair result belongs to another context or engine")
        if (candidate.status == "not_run" or candidate.safe_error_code is not None and candidate.status != "error"
                or candidate.safe_error_code == "provider_submit_uncertain" and not call.submission_may_exist):
            raise ValueError("repair error and uncertainty accounting is inconsistent")
        if call.submission_may_exist or call.result.parse_status != "ok":
            reason = "repair_submission_pending" if call.submission_may_exist else call.result.reason_codes[0]
            if reason not in execution.stop_codes and not (
                index == len(execution.calls) - 1 and execution.stop_codes
            ):
                raise ValueError("failed recheck requires a recorded reason")
            if index != len(execution.calls) - 1 and _halts_remaining_rechecks(call, engine=None):
                raise ValueError("pending or shared recheck failure must halt subsequent calls")
        records.append((candidate, call.submission_may_exist, call.requested_output_tokens))
        counts[target.kind] += 1
    budget = execution.budget
    expected_counts = {
        "locator_calls": raw.budget.locator_calls, "initial_calls": raw.budget.initial_calls,
        "empty_recovery_calls": counts["empty_recovery"], "patch_calls": counts["patch"],
        "read_calls": raw.budget.read_calls + sum(counts.values()),
        "total_calls": raw.budget.total_calls + sum(counts.values()),
    }
    if any(getattr(budget, field) != value for field, value in expected_counts.items()):
        raise ValueError("final budget must retain all initial and additional calls exactly once")
    validate_budget_accounting(budget, caps, records)
    validate_budget_timing(budget, raw.execution_policy)
    if budget.duration_ms < raw.budget.duration_ms or (
        budget.global_remaining_seconds is not None
        and budget.global_remaining_seconds > raw.budget.global_remaining_seconds
    ):
        raise ValueError("recheck cannot restart the original deadline")
    if raw.schema_version == 2:
        from backend.recognition.workflow_v2 import validate_logical, validate_provenance
        for kind in ("empty_recovery", "patch"):
            leaves = [call for call in execution.calls if call.result is not None
                      and next(target for target in expected.targets if target.unit_id == call.unit_id).kind == kind]
            provenance = [record for record in execution.provenance if record.kind == kind]
            if any(record.origin != "dispatch" for record in provenance):
                raise ValueError("unverified repair proposals cannot be reused as successful calls")
            validate_provenance(leaves, provenance, kind=kind, source=raw.request.source,
                                purpose=raw.request.purpose, policy=raw.execution_policy, capabilities=caps)
        if len(execution.provenance) != sum(call.result is not None for call in execution.calls):
            raise ValueError("repair provenance must account for dispatched calls only")
        for record in execution.provenance:
            if record.storage_error and (record.storage_error not in execution.stop_codes
                                         or not execution.calls or execution.calls[-1] != record.original):
                raise ValueError("repair persistence failure must halt all subsequent work")
        validate_logical(raw, execution.logical_budget, execution.calls, expected)


def _apply_printed_view(page, span, call, first_witness, failed_storage):
    result = call.result
    context = result.context
    label, = context.formula_headings
    change, witness = _witness(result)
    if call.submission_may_exist:
        witness = None
    previous = first_witness.get(context.span_id)
    if context.formula_view == "focus":
        first_witness[context.span_id] = witness
    agreed = previous and witness and previous[0] == witness[0]
    if agreed and not failed_storage:
        final = context.before_text
        if witness[0] != change.original:
            final = final[:change.start] + previous[1] + final[change.end:]
        decision = "keep_visual" if final == context.before_text else "replace"
        span.patch = RecognitionPatchV1(status="applied", attempt_count=2, decision=decision,
            before_text=context.before_text, proposed_text=final, final_text=final,
            unresolved_codes=[])
        span.final_text = final
        if decision == "replace":
            span.adopted_from = "repair"
        page.formula_conflicts = [h for h in page.formula_conflicts if h != label]
        span.issues = [code for code in span.issues if code != "conflicting_printed_formula"]
        span.confidence_reasons = _codes([c for c in span.confidence_reasons if c != "conflicting_printed_formula"]
                                          + ["formula_window_confirmed"])
    else:
        span.patch = RecognitionPatchV1(status="still_unknown", decision="still_unknown",
            attempt_count=2 if context.formula_view == "confirm" else 1,
            before_text=context.before_text, final_text=context.before_text,
            unresolved_codes=_codes([*span.issues,*result.reason_codes]))


def _item_confirmation(result, independent=None):
    from backend.recognition.formula_items import reconcile
    context = result.context
    return reconcile(context.before_text, context.formula_comparisons[0],
                     context.formula_headings[0], result.candidate.text.strip(), independent)


def _record_printed_items(page, span, result, applied, confirmation=None):

    context = result.context
    label, = context.formula_headings
    confirmation = confirmation or _item_confirmation(result)
    if confirmation:
        span.patch.confirmed_formula_items = list(confirmation.confirmed)
        span.patch.pending_formula_items = list(confirmation.pending)
    if applied:
        span.patch.unresolved_codes = [c for c in span.patch.unresolved_codes if c not in {
            "formula_items_confirmed", "formula_items_partially_confirmed", "formula_items_unresolved",
        }]
    if applied and not (confirmation and confirmation.pending):
        # A full-list or complete item-by-item confirmation closes only this heading.
        page.formula_conflicts = [h for h in page.formula_conflicts if h != label]
        span.issues = [i for i in span.issues if i != "conflicting_printed_formula"]
        span.confidence_reasons = [i for i in span.confidence_reasons if i != "conflicting_printed_formula"]
        span.patch.unresolved_codes = [i for i in span.patch.unresolved_codes if i != "conflicting_printed_formula"]


def _apply_math_calls(batch, page, span, calls, failed_writes):
    from backend.recognition.math_regions import conflicts, interval

    before = span.visual.text
    original = span.model_copy(update={"final_text": before})
    pending = set(conflicts(batch, page.page_number, original))
    revised = span.final_text
    any_settled = False
    for call in calls:
        result = call.result
        if (
            call.submission_may_exist
            or call.unit_id in failed_writes
            or result.parse_status != "ok"
            or result.decision not in {"keep_visual", "replace"}
        ):
            continue
        quote = result.context.math_quote
        old = interval(before, quote)
        current = interval(revised, quote)
        # Another bounded repair may already have edited this region.
        if not old or not current:
            continue
        if result.decision == "replace":
            replacement = result.final_text[old[0] : len(result.final_text) - (len(before) - old[1])]
            revised = revised[: current[0]] + replacement + revised[current[1] :]
        any_settled = True
        pending.discard(call.unit_id)
    if len(revised) > 8000:
        return
    changed = revised != before
    settled = any_settled or span.patch.status == "applied"
    remaining = list(span.patch.unresolved_codes)
    remaining = [c for c in remaining if c != "formula_region_conflict"]
    if pending:
        remaining.append("formula_region_conflict")
    span.patch = RecognitionPatchV1(
        status="applied" if settled else "still_unknown",
        attempt_count=span.patch.attempt_count + len(calls),
        decision="replace" if changed else "keep_visual" if settled else "still_unknown",
        before_text=before,
        confirmed_formula_items=span.patch.confirmed_formula_items,
        pending_formula_items=span.patch.pending_formula_items,
        final_text=revised,
        proposed_text=revised if settled else "",
        unresolved_codes=_codes(remaining),
    )
    if changed:
        span.final_text, span.adopted_from = revised, "repair"
    if not pending:
        span.issues = [i for i in span.issues if i != "formula_region_conflict"]
        span.confidence_reasons = _codes(
            [i for i in span.confidence_reasons if i != "formula_region_conflict"]
            + ["formula_region_confirmed"]
        )


def _retain_reread_disputes(page, span, first, second):
    from backend.recognition.formula_items import disputed_rereads

    ctx = first.context
    heading, = ctx.formula_headings
    if any(r.candidate.status != "ok" or r.candidate.finish_reason == "refused" for r in (first, second)):
        return
    result = disputed_rereads(ctx.before_text, ctx.formula_comparisons[0], heading,
                             first.candidate.text.strip(), second.candidate.text.strip(), span.final_text)
    if not result:
        return
    text, disputes = result
    positions = {item.position for item in disputes}
    page.formula_disputes[heading] = disputes
    page.formula_conflicts = _codes([*page.formula_conflicts, heading])
    code = "conflicting_printed_formula"
    span.issues = _codes([code, *span.issues])
    span.confidence_reasons = _codes([code, *(r for r in span.confidence_reasons if r != "formula_items_confirmed")])
    patch = span.patch
    patch.pending_formula_items = sorted(positions.union(patch.pending_formula_items))
    patch.confirmed_formula_items = sorted(set(patch.confirmed_formula_items) - positions)
    patch.attempt_count = 2
    patch.unresolved_codes = _codes([code, *(r for r in patch.unresolved_codes if r != "formula_items_confirmed")])
    if text != span.final_text:
        # A partial rollback must fit the same bounded replacement contract.
        if len(text) > 8000:
            text = ctx.before_text
            patch.pending_formula_items = sorted(set(patch.pending_formula_items + patch.confirmed_formula_items))
            patch.confirmed_formula_items = []
        span.final_text = patch.final_text = text
    if text == ctx.before_text and not patch.confirmed_formula_items:
        patch.status = patch.decision = "still_unknown"
        patch.proposed_text = ""
        span.adopted_from = span.visual.kind if text == ctx.visual_text else "native"
    elif patch.status == "applied":
        patch.proposed_text = text
        if text == ctx.before_text:
            visual = text == ctx.visual_text
            patch.decision = "keep_visual" if visual else "keep_native"
            span.adopted_from = span.visual.kind if visual else "native"


def build_rechecked_document(initial: RecognitionAssemblyV1, execution: RepairExecutionV1):
    """Re-derive final output from original evidence and explicit bounded changes."""
    execution_type = RepairExecutionV1
    if initial.schema_version == 2:
        from backend.recognition.workflow_v2 import RepairExecutionV2
        execution_type = RepairExecutionV2
    execution = execution_type.model_validate(execution.model_dump(warnings=False))
    _validate_execution(initial, execution)
    if initial.document is None:
        return None, initial.safe_error_code
    document = initial.document.model_copy(deep=True)
    pages = {page.page_number: page for page in document.pages}
    recovered = set()
    failed_writes = {r.original.unit_id for r in getattr(execution, "provenance", ()) if r.storage_error}
    first_witness = {}
    list_reads = {}
    list_pairs = {}
    math_calls={}
    for call in execution.calls:
        if call.result is None:
            continue
        result = call.result
        span = next(span for span in pages[result.context.page_number].spans if span.span_id == result.context.span_id)
        failed_storage = call.unit_id in failed_writes
        if result.context.formula_view == "list_read" and not (failed_storage or call.submission_may_exist):
            list_reads[span.span_id] = result
        if result.context.formula_view == "list_confirm":
            # Keep earlier confirmations when the second call fails. The printed-list
            # policy checks located contradictions after all accepted edits.
            first = list_reads.get(span.span_id)
            settled_pair = first is not None and not (failed_storage or call.submission_may_exist)
            if settled_pair and initial.raw.execution_policy.version == PRINTED_DISPUTE_POLICY:
                list_pairs[span.span_id] = (first, result)
            if settled_pair and result.parse_status == "ok":
                if initial.raw.execution_policy.version in SPLIT_SPAN_POLICIES:
                    from backend.recognition.formula_items import combine_confirmations
                    ctx = first.context
                    confirmed = combine_confirmations(ctx.before_text, ctx.formula_comparisons[0], ctx.formula_headings[0],
                                                      first.candidate.text.strip(), result.candidate.text.strip())
                else:
                    confirmed = _item_confirmation(first, result.candidate.text.strip())
                if confirmed and confirmed.confirmed and len(confirmed.final_text) <= 8000:
                    final = confirmed.final_text
                    changed = final != first.context.before_text
                    span.patch = span.patch.model_copy(update={
                        "attempt_count":2, "status":"applied", "decision":"replace" if changed else "keep_visual",
                        "proposed_text":final, "final_text":final,
                    })
                    span.final_text = final
                    if changed:
                        span.adopted_from = "repair"
                    _record_printed_items(pages[result.context.page_number], span, first, True, confirmed)
                    if not confirmed.pending:
                        span.confidence_reasons = _codes([c for c in span.confidence_reasons if c not in {
                            "formula_items_partially_confirmed","formula_items_unresolved"
                        }] + ["formula_items_confirmed"])
            continue
        if result.context.formula_view == "math_region":
            math_calls.setdefault(span.span_id,[]).append(call)
            continue
        if result.context.formula_view in {"focus", "confirm"}:
            _apply_printed_view(pages[result.context.page_number], span, call, first_witness, failed_storage)
            continue
        settled = not call.submission_may_exist and not ((result.context.formula_view or result.context.formula_token_comparison == "source-list-items-v2") and failed_storage)
        applied = result.parse_status == "ok" and result.decision != "still_unknown" and settled
        span.patch = RecognitionPatchV1(
            status="applied" if applied else "still_unknown" if result.parse_status == "ok" else "rejected",
            attempt_count=1, decision=result.decision if settled else "still_unknown",
            before_text=result.context.before_text, proposed_text=result.proposed_text if settled else "",
            final_text=result.final_text if applied else result.context.before_text,
            unresolved_codes=_codes([*span.issues, *result.reason_codes]),
        )
        if applied:
            span.final_text = result.final_text
            span.adopted_from = ("native" if result.decision == "keep_native" else span.visual.kind
                                 if result.decision == "keep_visual" else "repair")
            recovered.add(result.context.page_number)
        if (settled and result.parse_status == "ok" and result.context.localized_formula
                and result.context.formula_token_comparison == "source-list-items-v2"):
            _record_printed_items(pages[result.context.page_number], span, result, applied)
        span.confidence = "low"
        span.confidence_reasons = _codes([*span.confidence_reasons, *result.reason_codes, "repair_fidelity_unverified"])
        span.issues = _codes([*span.issues, "repair_fidelity_unverified"])
    if initial.raw.execution_policy.version in SPLIT_SPAN_POLICIES:
        from backend.recognition.formula_items import Confirmation, containing_list_read, combine_confirmations, merge_confirmations
        for span_id, first in list_reads.items():
            ctx = first.context
            page = pages[ctx.page_number]
            span = next(s for s in page.spans if s.span_id == span_id)
            heading, = ctx.formula_headings
            if heading not in page.formula_conflicts or first.parse_status != "ok":
                continue
            used = {c.image.payload_sha256 for c in execution.calls if c.image and c.result and c.result.context.span_id == span_id}
            independent = containing_list_read(initial.raw.read_batch, ctx.page_number, ctx.region, used, ctx.before_text, heading)
            if not independent:
                continue
            evidence = combine_confirmations(ctx.before_text, ctx.formula_comparisons[0], heading, first.candidate.text, independent)
            previous = Confirmation(span.final_text, tuple(span.patch.confirmed_formula_items), tuple(span.patch.pending_formula_items), ())
            merged = merge_confirmations(previous, evidence, heading)
            if not merged or not merged.confirmed or len(merged.final_text) > 8000:
                continue
            span.final_text = merged.final_text
            changed = span.final_text != ctx.before_text
            span.patch = span.patch.model_copy(update={"status": "applied", "decision": "replace" if changed else "keep_visual",
                "final_text": span.final_text, "proposed_text": span.final_text})
            if changed:
                span.adopted_from = "repair"
            _record_printed_items(page, span, first, True, merged)
    for page in pages.values():
        for span in page.spans:
            if span.span_id in list_pairs:
                _retain_reread_disputes(page, span, *list_pairs[span.span_id])
            if span.span_id in math_calls:
                _apply_math_calls(initial.raw.read_batch,page,span,math_calls[span.span_id],failed_writes)
    # A complete-region recheck can recover an empty read, not missing targets,
    # unaligned page groups or unprocessed regions (selection excludes them).
    if recovered:
        coverage = document.coverage
        coverage.failed_pages = sorted(set(coverage.failed_pages) - recovered)
        coverage.unprocessed_pages = sorted(set(coverage.unprocessed_pages) - recovered)
        coverage.processed_pages = sorted(set(coverage.processed_pages) | recovered)
    final_text = "\n\n".join(span.final_text for page in document.pages for span in page.spans if span.final_text)
    if len(final_text) > 400_000:
        return None, "recognition_assembly_limit"
    document.final_markdown = final_text
    document.warning_codes = _codes([*document.warning_codes, *execution.stop_codes], 64)
    if execution.calls:
        document.confidence = "low"
        document.confidence_reasons = _codes([*document.confidence_reasons, "repair_fidelity_unverified"])
    ledger = execution.budget
    for field in ("locator_calls", "initial_calls", "empty_recovery_calls", "patch_calls", "input_tokens",
                  "output_tokens", "duration_ms", "usage_complete"):
        setattr(document.usage, field, getattr(ledger, field))
    identity = {"initial": document.result_cache_key, "recheck": RECHECK_VERSION, "prompt": execution.prompt_version}
    document.result_cache_key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    return RecognitionDocumentV1.model_validate(document.model_dump(warnings=False)), None


async def _prepare_image(source_bytes, raw, target, budget, progress, *, local_reader=None):
    source = raw.request.source
    context = target.context
    if source.content_type == "application/pdf":
        original_context = context
        if context.formula_view in {"focus","confirm","handwritten","list_read","list_confirm"}:
            parent, view = _focused_view(raw, target)
            original_context = context.model_copy(update={"region":parent.region})
        _, command, preparation = _pdf_recheck_render(raw, original_context)
        if local_reader is not None:
            result = (await local_reader.read(source_bytes, command, timeout_seconds=budget.local_timeout(10, "read"))).evidence
        else:
            result = await read_pdf_evidence(
                source_bytes, command, timeout_seconds=budget.local_timeout(10, "read"), progress=progress,
            )
        if (not isinstance(result, PdfRenderResult) or result.total_pages != raw.total_pages
                or result.page_number != context.page_number or result.region != original_context.region.as_tuple()):
            raise RecognitionError("recognition_response_invalid")
        metadata, region = None, result.region
    else:
        region = context.region
        if context.formula_view == "math_region":
            region = next(u.region for u in raw.read_batch.units if u.unit_id==target.unit_id)
        command = ImagePrepareRequest(content_type=source.content_type, region=region.as_tuple())
        if local_reader is not None:
            result = (await local_reader.read(source_bytes, command, timeout_seconds=budget.local_timeout(10, "read"))).evidence
        else:
            result = await read_image_evidence(
                source_bytes, command, timeout_seconds=budget.local_timeout(10, "read"), progress=progress,
            )
        if not isinstance(result, ImagePreparedResult):
            raise RecognitionError("recognition_response_invalid")
        metadata = ImagePreparedMetadata.model_validate({name: getattr(result, name) for name in ImagePreparedMetadata.model_fields})
        preparation, region = "oriented_image", metadata.effective_region
    payload = decode_pdf_payload(result)
    if context.formula_view in {"focus","confirm","handwritten","list_read","list_confirm"}:
        from io import BytesIO
        from PIL import Image
        from backend.recognition.formula_focus import encode_crop
        if hashlib.sha256(payload).hexdigest() != parent.payload_sha256:
            raise RecognitionError("recognition_source_mismatch")
        with Image.open(BytesIO(payload)) as panel_image:
            view.check_geometry(parent.region, panel_image.size)
            payload = encode_crop(panel_image, view.box, view.zoom)
        if hashlib.sha256(payload).hexdigest() != view.sha256 or len(payload) != view.size:
            raise RecognitionError("recognition_source_mismatch")
        width, height = view.pixel_size
        return payload, RepairImageEvidenceV1(source_sha256=source.input_sha256, page_number=context.page_number,
            region=context.region, payload_sha256=hashlib.sha256(payload).hexdigest(), payload_bytes=len(payload),
            width=width,height=height,preparation="formula_window")
    image = RepairImageEvidenceV1(
        source_sha256=source.input_sha256, page_number=context.page_number,
        region=NormalizedRegionV1(**dict(zip(("x0", "y0", "x1", "y1"), region))),
        payload_sha256=hashlib.sha256(payload).hexdigest(), payload_bytes=len(payload),
        width=result.width, height=result.height, preparation=preparation, image_preparation=metadata,
    )
    return payload, image


async def recheck_recognition(
    initial: RecognitionAssemblyV1, source_bytes: bytes, *, authorized_owner_id: str,
    engine: RecognitionEngine | None, budget: RecognitionBudget, capacity: RecognitionCapacity,
    progress: ProgressReporter | None = None,
    local_reader: RecognitionLocalEvidenceReader | None = None,
    call_session=None, repair_admission=None,
) -> RecognitionAssemblyV1:
    """Use the original live reservation authority, never a reconstituted ledger."""
    from backend.recognition.fusion import RecognitionAssemblyV1

    assembly_type, execution_type = RecognitionAssemblyV1, RepairExecutionV1
    if call_session is not None:
        from backend.recognition.workflow_v2 import RecognitionAssemblyV2, RepairExecutionV2
        assembly_type, execution_type = RecognitionAssemblyV2, RepairExecutionV2
    try:
        initial = assembly_type.model_validate(initial.model_dump(warnings=False))
    except (ValidationError, AttributeError, TypeError):
        raise RecognitionError("recognition_request_invalid") from None
    if initial.repair_execution is not None:
        raise RecognitionError("recognition_request_invalid")
    raw, source = initial.raw, initial.raw.request.source
    if raw.execution_policy.timeout_mode == "response_only":
        progress = bounded_recognition_progress(progress)
    if (authorized_owner_id != source.owner_id or not isinstance(source_bytes, bytes)
            or hashlib.sha256(source_bytes).hexdigest() != source.input_sha256):
        raise RecognitionError("recognition_source_mismatch")
    if local_reader is not None:
        local_reader.assert_context(source, authorized_owner_id=authorized_owner_id)
    budget.assert_context(source, raw.execution_policy, raw.engine_capabilities)
    if call_session is not None and budget.logical_snapshot() != raw.logical_budget:
        raise RecognitionError("recognition_plan_changed")
    # Reading consumed these calls on this exact live ledger. A fresh same-context
    # budget is not authority to replay them or to obtain additional credits.
    snapshot = budget.snapshot()
    for field in ("total_calls", "locator_calls", "initial_calls", "patch_calls", "empty_recovery_calls",
                  "settled_calls", "pending_calls", "known_input_tokens", "known_output_tokens",
                  "reserved_output_tokens", "charged_output_tokens"):
        if getattr(snapshot, field) != getattr(raw.budget, field):
            raise RecognitionError("recognition_plan_changed")
    selection = select_repair_targets(initial)
    calls, stops = [], []
    halt = _initial_halt(initial, engine=engine)
    if halt:
        stops.append(halt)
    else:
        units = {unit.unit_id: unit for unit in raw.read_batch.units} if raw.read_batch else {}
        for target in selection.targets:
            if _no_confirmation(target, calls, raw.execution_policy.version):
                reason = "formula_list_confirmation_not_needed" if target.context.formula_view == "list_confirm" else "formula_first_view_inconclusive"
                calls.append(RepairCallEvidenceV1(unit_id=target.unit_id, safe_error_code=reason))
                continue
            image = None
            try:
                if engine is None or engine.capabilities != raw.engine_capabilities:
                    raise RecognitionError("recognition_route_changed")
                if repair_admission is not None and not await repair_admission(target.kind):
                    # Page operations share the original window's allowance.
                    # Keep the selected-but-unsubmitted outcome as evidence;
                    # neither it nor a restart is permission for an extra call.
                    reason = "repair_" + target.kind + "_limit"
                    calls.append(RepairCallEvidenceV1(unit_id=target.unit_id, safe_error_code=reason))
                    stops.append(reason)
                    continue
                if progress:
                    await progress.set_current_step("recognition_recheck", message="Rechecking uncertain source evidence")
                token_limit = budget.output_limit(target.context.output_token_limit)
                try:
                    payload, image = await _prepare_image(source_bytes, raw, target, budget, progress,
                                                          local_reader=local_reader)
                except (RecognitionError, PdfEvidenceError) as exc:
                    local = LOCAL_PDF_FAILURES if source.content_type == "application/pdf" else LOCAL_IMAGE_FAILURES
                    if exc.code not in local:
                        raise
                    calls.append(RepairCallEvidenceV1(unit_id=target.unit_id, safe_error_code=exc.code))
                    stops.append(exc.code)
                    continue
                unit = units[target.unit_id]
                try:
                    _validate_image(raw, target, unit, image)
                except ValueError:
                    raise RecognitionError("recognition_source_mismatch") from None
                result = await run_repair_call(
                    engine, EngineRepairInputV1(
                        purpose=raw.request.purpose, page_number=target.context.page_number, region=image.region,
                        content_type="image/png", payload=payload, max_output_tokens=token_limit, repair_context=target.context,
                    ), kind=target.kind, source=source, policy=raw.execution_policy, capabilities=raw.engine_capabilities,
                    initial_region_key=region_budget_key(unit.page_numbers[0], unit.region), budget=budget,
                    capacity=capacity, progress=progress,
                    call_session=call_session,
                )
                parsed = parse_repair_response(result.candidate, target.context)
                calls.append(RepairCallEvidenceV1(unit_id=unit.unit_id, image=image, requested_output_tokens=token_limit,
                                                  result=parsed, submission_may_exist=result.submission_may_exist))
                if call_session is not None:
                    error = await call_session.record(target.kind, calls[-1])
                    if error:
                        stops.append(error)
                        break
                if result.submission_may_exist or parsed.parse_status != "ok":
                    stops.append("repair_submission_pending" if result.submission_may_exist else parsed.reason_codes[0])
                    if _halts_remaining_rechecks(calls[-1], engine=engine):
                        break
            except (RecognitionError, PdfEvidenceError) as exc:
                calls.append(RepairCallEvidenceV1(unit_id=target.unit_id, safe_error_code=exc.code))
                stops.append(exc.code)
                if isinstance(exc, LocalAdmissionError):
                    continue
                break
    extra = {} if call_session is None else dict(logical_budget=budget.logical_snapshot(),
                                                provenance=call_session.records("empty_recovery") + call_session.records("patch"))
    execution = execution_type(**extra, prompt_version=REPAIR_PROMPT_VERSION, selection=selection, calls=calls,
                                  stop_codes=stops, budget=budget.snapshot())
    document, error = build_rechecked_document(initial, execution)
    if progress:
        await progress.increment_stage_metrics(recognition_rechecks_finished=1)
    return assembly_type(raw=raw, prompt_version=initial.prompt_version, document=document,
                                safe_error_code=error, repair_execution=execution)
