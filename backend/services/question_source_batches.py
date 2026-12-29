"""Read a complete question PDF with bounded, independently durable page batches."""
import asyncio
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from backend.services.submission_page_window import preparing_page
from backend.services.submission_work_budget import create_work_task, gather_work
from backend.domain.errors import PdfEvidenceError, RecognitionError
from backend.llm.image_capability import image_quality_failure
from backend.recognition.local_limits import bounded_recognition_progress
from backend.recognition.formula_panel import PRINTED_FORMULA_POLICY, MATH_REGION_POLICIES
from backend.recognition.models import RecognitionCoverageV1, RecognitionUsageV1
from backend.services.recognition_timeouts import apply_source_timeout_profile
from backend.services.recognition_runs import page_read_errors
from backend.skills.recognition_reader import PROMPT_VERSION


_LOCAL_INDEX_ERRORS = {
    "pdf_character_limit_exceeded", "pdf_structure_limit_exceeded",
    "pdf_evidence_timeout", "pdf_processing_failed", "pdf_response_too_large",
}


def printed_formula_summary(pages):
    from backend.services.question_preparation_diagnostics import formula_conflict_map

    records = ({"formula_conflicts": getattr(page, "formula_conflicts", ()),
                "formula_disputes": {label: [item.model_dump(mode="json") for item in items]
                                     for label, items in getattr(page, "formula_disputes", {}).items()}}
               for page in pages)
    conflicts = formula_conflict_map(records)
    details = {label: items for label, items in conflicts.items() if items}
    summary = {"formula_conflicts": list(conflicts)} if conflicts else {}
    if details:
        summary["formula_disputes"] = details
    return summary


def saved_page_evidence(page, *, output_targets=None, include_program_native=False, submission_assembly=None):
    extra = {}
    if submission_assembly is not None:
        from backend.services.submission_crop_review import page_crop_readings
        readings = page_crop_readings(submission_assembly, page)
        if readings:
            extra["formula_crop_readings"] = readings
    if include_program_native and getattr(page, "geometry_unit", None) == "points":
        extra["native_program_page"] = page.native_text
    if output_targets:
        from backend.services.submission_output_spacing import page_output_lines
        extra["output_lines"] = page_output_lines(page, output_targets)
    return dict(**extra, page_number=page.page_number,
                text="\n".join(span.final_text for span in page.spans if span.final_text),
                **printed_formula_summary([page]),
                **({"low_confidence_content": True} if any(getattr(span, "confidence", None) == "low" for span in page.spans) else {}))


def _receipt(run):
    # Keep only the accounting fields for final aggregation. The durable
    # assembly may include full raw page and repair evidence.
    return SimpleNamespace(operation_id=run.operation_id, status=run.status,
                           artifact_ids=run.artifact_ids, current_usage=run.current_usage,
                           operation_usage=run.operation_usage)


def _usage(runs, attribute):
    values = [getattr(run, attribute) for run in runs]
    fields = RecognitionUsageV1.model_fields
    result = {}
    for name in fields:
        items = [getattr(value, name) for value in values]
        result[name] = all(items) if name == "usage_complete" else None if None in items else sum(items)
    return RecognitionUsageV1(**result).model_dump(mode="json")


async def read_with_truncation_recovery(service, request, content, *, reserve_recovery=None, **options):
    """A synchronous teacher preflight may retry a failure from before this request."""
    from backend.services.submission_work_budget import current_budget

    run = await _read_with_truncation_recovery(service, request, content, reserve_recovery=reserve_recovery, **options)
    budget = current_budget()
    started = getattr(budget, "request_started_at", None)
    restored = getattr(run, "restored_at", None)
    if (started is not None and restored is not None and restored < started and run.status == "needs_review"
            and not options.get("retry_key") and run.safe_error_code != "provider_submit_uncertain"):
        return await _read_with_truncation_recovery(
            service, request, content, reserve_recovery=reserve_recovery,
            **{**options, "retry_key": budget.job_id, "fresh_failed_retry": True})
    return run


async def _read_with_truncation_recovery(service, request, content, *, reserve_recovery=None, **options):
    """Recover a confirmed truncated teacher material read once, preserving the original usage and evidence."""
    from backend.services.recognition_runs import (
        TEACHER_OCR_PURPOSES, TRUNCATED_READ_RETRY, teacher_page_error, teacher_recovery_limits, _larger_visual_read,
    )

    run = await service.run(request, content, reuse_retained_source=True, **options)
    if getattr(run, "retained_source_after_optional_read", False):
        # Advance the source consumer without changing the original receipt or its recorded usage.
        return replace(run, status="completed" if run.current_usage.total_calls else "already_done", safe_error_code=None)
    if getattr(run, "restored_at", None) is not None and not options.get("retry_key"):
        from backend.services.submission_work_budget import current_budget
        if run.restored_at < (getattr(current_budget(), "request_started_at", None) or 0):
            return run  # Historical failures have no say in the new request's token budget.
    fresh_retry = bool(options.get("fresh_failed_retry") and options.get("retry_key"))
    if (request.purpose not in TEACHER_OCR_PURPOSES or (options.get("retry_key") and not fresh_retry)
            or not request.policy.enable_repair
            or run.status != "needs_review" or not run.assembly
            or not getattr(getattr(options.get("engine"), "capabilities", None), "bounded_output_tokens", False)):
        return run

    document = run.assembly.document
    if document is None or not document.coverage.failed_pages:
        return run
    limits = teacher_recovery_limits(run, request, options.get("engine"))
    keys = limits.keys()
    batch = run.assembly.raw.read_batch
    if not batch or not run.operation_usage.usage_complete or any(unit.submission_may_exist for unit in batch.units):
        return run
    if run.safe_error_code is not None:
        from backend.recognition.runtime import local_read_failure
        # Require settled, page-specific evidence for every stop before using
        # the existing allowance for a different, confirmed clipped response.
        local = set(batch.local_page_errors.values())
        local.update(teacher_page_error(unit) for unit in batch.units if local_read_failure(unit.candidate))
        if (run.safe_error_code not in local | {"question_source_incomplete"} or not local
                or set(run.assembly.raw.stop_codes + batch.stop_codes) - local):
            return run
    if keys and request.policy.timeout_mode != "response_only" and reserve_recovery:
        if not await reserve_recovery("empty_recovery", len(keys)):
            keys = ()
    ceiling = getattr(options.get("engine"), "page_output_ceiling", 32768)
    deferred = {page: reason for page, reason in batch.local_page_errors.items()
                if page in document.coverage.failed_pages}
    for unit, record in zip(batch.units, batch.provenance, strict=True):
        if record.identity.key in keys:
            continue
        reason = teacher_page_error(unit)
        if record.artifact_id and _larger_visual_read(unit, ceiling):
            reason = "teacher_page_recovery_budget_exhausted"
        if reason:
            deferred.update((page, reason) for page in unit.page_numbers if page in document.coverage.failed_pages)
    if not keys:
        unfunded = tuple((page, code) for page, code in deferred.items() if code == "teacher_page_recovery_budget_exhausted")
        return replace(run, deferred_page_errors=unfunded) if unfunded else run

    async def skip_additional_patches(_kind):
        # This automatic retry is already the repair. Reuse good evidence and
        # leave no allowance for extra semantic patch calls on this child.
        return False

    retried = await service.run(request, content, **{
        **options, "retry_key": options["retry_key"] if fresh_retry else TRUNCATED_READ_RETRY,
        "repair_admission": skip_additional_patches,
        **({"recover_retry_truncation": True} if fresh_retry else {}),
    })
    code = retried.safe_error_code
    if deferred and retried.assembly and retried.assembly.document and code != "provider_submit_uncertain":
        remaining = {cause for page, cause in deferred.items()
                     if page in retried.assembly.document.coverage.failed_pages
                     and cause != "teacher_page_recovery_budget_exhausted"}
        if remaining:
            if code:
                remaining.add(code)
            if teacher_output_diagnostics(retried)[1]:
                remaining.add("teacher_page_output_truncated")
            code = next(iter(remaining)) if len(remaining) == 1 else "question_source_incomplete"
    return replace(retried, deferred_page_errors=tuple(deferred.items()), safe_error_code=code,
                   current_usage=RecognitionUsageV1(**_usage([run, retried], "current_usage")),
                   operation_usage=RecognitionUsageV1(**_usage([run, retried], "operation_usage")),
                   artifact_ids=tuple(dict.fromkeys((*run.artifact_ids, *retried.artifact_ids))))


def teacher_output_diagnostics(run):
    """Keep the cause of an unfunded read even when a sibling was recovered."""
    coverage = run.assembly.document.coverage
    failed = set(coverage.failed_pages)
    batch = getattr(getattr(run.assembly, "raw", None), "read_batch", None)
    reasons = {page: "teacher_page_output_truncated" for unit in getattr(batch, "units", ())
               if not getattr(unit, "submission_may_exist", False) and getattr(unit.candidate, "finish_reason", None) == "length"
               for page in unit.page_numbers if page in failed}
    local = getattr(batch, "local_page_errors", {})
    reasons.update((page, cause) for page, cause in getattr(run, "deferred_page_errors", ())
                   if page in failed and page not in local)
    only_clipped = (failed and reasons.keys() == failed and not coverage.unprocessed_pages and not run.safe_error_code
                    and all(cause in {"teacher_page_output_truncated", "teacher_page_recovery_budget_exhausted"}
                            for cause in reasons.values()))
    return ("teacher_page_output_truncated" if only_clipped else None,
            [dict(page=page, error_code=reason, status_code=None) for page, reason in sorted(reasons.items())])


def _truncated_submission_page(run, request):
    """Only a confirmed, complete provider response can authorize a second paid read."""
    pages = request.pages or ([1] if request.source.content_type.startswith("image/") else [])
    if request.purpose != "submissions" or len(pages) != 1 or run.safe_error_code or not run.assembly:
        return False
    document = run.assembly.document
    batch = getattr(getattr(run.assembly, "raw", None), "read_batch", None)
    units = getattr(batch, "units", ())
    if not document or document.coverage.failed_pages != pages or len(units) != 1:
        return False
    unit = units[0]
    return (unit.page_numbers == pages and not unit.submission_may_exist
            and unit.candidate.status in {"ok", "empty"} and not unit.candidate.safe_error_code
            and unit.candidate.finish_reason == "length")


def _longer_submission_read(request):
    return request.model_copy(update={"policy": request.policy.model_copy(update={
        "version": "submission-truncated-page-v1", "enable_repair": False})})


async def read_question_pdf_batches(*, service, request, content, engine, total_pages, reporter, binding=None,
                                    allow_native_partial=False, retry_key=None, acknowledge_pending_retry=False,
                                    timeout_profile=None, allow_partial=False, on_pages=None, output_targets=None,
                                    include_program_native=False, prior_page_runs=(), fresh_failed_retry=False):
    requested = request.pages or list(range(1, total_pages + 1))
    image = request.source.content_type.startswith("image/")
    incremental = engine is not None and (on_pages is not None or image)
    batches = [requested[offset:offset + 12] for offset in range(0, len(requested), 12)]
    runs, documents, pages = [], [], {}
    failed_pages, unprocessed_pages, page_errors, failure_codes = set(), set(), [], []

    restored = {}
    if prior_page_runs and retry_key and not image and incremental and request.policy.execution_scope:
        from backend.services.submission_page_recovery import completed_recognition_pages
        restored = await completed_recognition_pages(service.store.storage, request, prior_page_runs, requested)

    panel_pages = set()
    def scoped_request(batch):
        # Preserve the operation and cache identity of an existing single-image read.
        scoped = request if image else request.model_copy(update={"scope": "pages", "pages": batch})
        if request.purpose == "problems" and request.policy.version not in MATH_REGION_POLICIES and len(batch) == 1 and batch[0] in panel_pages:
            scoped = scoped.model_copy(update={"policy": scoped.policy.model_copy(update={"version": PRINTED_FORMULA_POLICY})})
        return apply_source_timeout_profile(scoped, engine=engine, timeout_profile=timeout_profile,
                                             total_pages=total_pages)

    async def process(batch, repair_admission=None, saved_rereads=()):
        scoped = scoped_request(batch)
        progress = reporter
        if scoped.policy.timeout_mode == "response_only":
            progress = bounded_recognition_progress(reporter)
        await progress.set_current_step("recognition_document_batch", message=(
            f"Reading source pages {batch[0]}–{batch[-1]}; {len(pages)}/{len(requested)} pages completed"))
        async def read(page_request):
            if len(batch) == 1 and batch[0] in restored:
                return restored[batch[0]]
            # This wait precedes rendering and the per-read timeout. Native
            # batches, existing receipts and non-LLM routes keep their path.
            limited = (request.purpose == "submissions" and repair_admission is not None
                       and getattr(engine, "provider", None) is not None)
            async with preparing_page() if limited else nullcontext():
                return await read_with_truncation_recovery(
                    service, page_request, content,
                    reserve_recovery=None if batch[0] in saved_rereads else repair_admission,
                    engine=engine, prompt_version=PROMPT_VERSION,
                    authorized_owner_id=request.source.owner_id, binding=binding, retry_key=retry_key,
                    acknowledge_pending_retry=acknowledge_pending_retry,
                    **({"fresh_failed_retry": True} if fresh_failed_retry else {}),
                    **({"repair_admission": repair_admission} if repair_admission is not None else {}),
                )
        try:
            run = await read(scoped)
            if repair_admission is not None and _truncated_submission_page(run, scoped):
                # Each confirmed failed page gets one reread, independently of
                # semantic empty-response repairs on other pages. The second
                # policy has a separate durable/cache identity and cannot recurse.
                runs.append(_receipt(run))
                del run
                await progress.set_current_step("recognition_recheck", message=f"Retrying truncated submission page {batch[0]}")
                run = await read(_longer_submission_read(scoped))

            if run.status == "already_running":
                raise RecognitionError("recognition_already_running")
        except RecognitionError as exc:
            # A failed independent batch must not suppress later pages. These
            # pages are recorded as failed, never automatically resubmitted.
            code = "provider_submit_uncertain" if exc.submission_may_exist else exc.code
            failed_pages.update(batch)
            failure_codes.append(code)
            page_errors.extend(dict(page=number, error_code=code, status_code=None) for number in batch)
            return
        runs.append(_receipt(run))
        document = run.assembly.document if run.assembly else None
        if document is None:
            code = run.safe_error_code or "recognition_artifact_unavailable"
            # A local index can fail before learning the page count. Only split
            # a window with evidence that it never reached a provider.
            if (len(batch) > 1 and code in _LOCAL_INDEX_ERRORS and run.assembly is not None
                    and run.assembly.raw.total_pages is None and not run.operation_usage.total_calls):
                return True
            failed_pages.update(batch)
            failure_codes.append(code)
            page_errors.extend(dict(page=number, error_code=code, status_code=None) for number in batch)
            return
        documents.append(document)
        # Successful page evidence may be reused, but incomplete input must not
        # progress to question/answer generation as though the whole file read.
        native_partial = (allow_native_partial and engine is None
                          and run.safe_error_code in {None, "visual_capability_unavailable"})
        ready = []
        for page in document.pages:
            if page.page_number in document.coverage.processed_pages:
                pages[page.page_number] = page
                evidence = saved_page_evidence(page, output_targets=output_targets, include_program_native=include_program_native,
                    submission_assembly=run.assembly if scoped.purpose == "submissions" else None)
                if scoped.purpose != "submissions":
                    evidence["operation_id"] = run.operation_id
                ready.append(evidence)
        if ready and on_pages is not None:
            # service.run has already persisted and verified these page results.
            # A page completion is deliberately not a question-boundary claim.
            await on_pages(ready)
        failed_pages.update(document.coverage.failed_pages)
        code = image_quality_failure(run.safe_error_code or "question_source_incomplete", document)
        if scoped.purpose != "submissions":
            output_code, details = teacher_output_diagnostics(run)
            code = output_code or code
            page_errors.extend(details)
        if _truncated_submission_page(run, scoped):
            code = "submission_page_output_truncated"
        if run.safe_error_code or document.coverage.failed_pages:
            failure_codes.append(code)
        read_batch = getattr(getattr(run.assembly, "raw", None), "read_batch", None)
        if code == "submission_page_output_truncated":
            page_errors.extend(dict(page=number, error_code=code, status_code=None) for number in document.coverage.failed_pages)
        else:
            page_errors.extend(page_read_errors(run.assembly))
        pending = document.coverage.unprocessed_pages
        if native_partial:
            failed_pages.update(pending)
            return
        if pending:
            deferred = {decision.page_number for decision in read_batch.plan.decisions
                        if decision.action == "deferred"} if read_batch else set()
            # The executor can stop a batch after one failed request. Its
            # persisted unit ledger proves later untouched pages were never
            # sent. They may proceed independently; attempted/unaligned output
            # is never treated as safe deferred work.
            untouched = (set(pending) - {number for unit in read_batch.units for number in unit.page_numbers}
                         if read_batch is not None and hasattr(read_batch, "units") else set())
            safe_to_start = (set(pending) & (deferred | untouched)) if len(batch) > 1 else set()
            unresolved = set(pending) - safe_to_start
            if unresolved:
                unprocessed_pages.update(unresolved)
                failure_codes.append(code)
            batches[0:0] = [[number] for number in sorted(safe_to_start)]

    async def inspect_window(window):
        try:
            native, panels = await service.inspect_page_window(scoped_request(window), content, engine=engine,
                authorized_owner_id=request.source.owner_id, binding=binding, rebuild_invalid=retry_key is not None)
            panel_pages.update(panels)
            return native, window
        except (PdfEvidenceError, RecognitionError) as exc:
            # The index is local. Isolate a failed window before any model
            # dispatch, keeping one shared repair allowance for its pages.
            if exc.code not in _LOCAL_INDEX_ERRORS and exc.code not in {
                    "recognition_timeout", "recognition_artifact_invalid", "recognition_artifact_unavailable"}:
                raise
            if len(window) == 1:
                failed_pages.update(window)
                failure_codes.append(exc.code)
                page_errors.append(dict(page=window[0], error_code=exc.code, status_code=None))
                return False, []
        ready = []
        for number in window:
            _, checked = await inspect_window([number])
            ready.extend(checked)
        return False, ready

    while batches:
        window = batches.pop(0)
        budget_pages = window
        native = False
        if incremental and not image and hasattr(service, "inspect_page_window"):
            native, window = await inspect_window(window)
            if not window:
                continue
        if not incremental or (native and not any(page in restored for page in window)):
            split = await process(window)
            if not split:
                continue
            if engine is None:
                batches[0:0] = [[number] for number in window]
                continue
            # Visual reads below still share this window's repair allowance.
        scoped = [scoped_request([page]) for page in budget_pages]
        used = (await service.saved_page_extras(scoped, engine=engine, prompt_version=PROMPT_VERSION,
            authorized_owner_id=request.source.owner_id, binding=binding, retry_key=retry_key,
            **({"fresh_failed_retry": True} if fresh_failed_retry else {}))
            if hasattr(service, "saved_page_extras") else {"patch": 0, "empty_recovery": 0})
        limits = {"patch": request.policy.max_patches, "empty_recovery": request.policy.max_empty_recoveries}
        admitted_math = set(used.get("math_regions", ()))
        allowance_lock = asyncio.Lock()

        async def admit(kind, count=1):
            if used.get("extras_unverified"):
                return False
            async with allowance_lock:
                if kind.startswith("math_region:"):
                    key = kind.removeprefix("math_region:")
                    if key in admitted_math:
                        return True
                    if len(admitted_math) >= limits["patch"]:
                        return False
                    admitted_math.add(key)
                    return True
                if used[kind] + count > limits[kind]:
                    return False
                # Reserve before dispatch; a cancelled or uncertain submission
                # never refunds this window. The child also checkpoints it.
                used[kind] += count
                return True

        # Bound prepared page work by the existing window. Actual model starts
        # share grading's credential/model RPM and adaptive resource scheduler.
        tasks = [create_work_task(process([page], admit, used.get("truncated_pages", ()))) for page in window]
        try:
            await gather_work(*tasks)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await gather_work(*tasks, return_exceptions=True)
        for page in window:
            restored.pop(page, None)
    failed_pages.difference_update(pages)
    unprocessed_pages.difference_update(pages)
    unprocessed_pages.update(set(requested) - set(pages) - failed_pages)
    coverage = RecognitionCoverageV1(scope=request.scope, total_pages=total_pages,
                                     requested_pages=requested, processed_pages=sorted(pages),
                                     failed_pages=sorted(failed_pages), unprocessed_pages=sorted(unprocessed_pages))
    text = "\n\n".join(span.final_text for number in sorted(pages)
                        for span in pages[number].spans if span.final_text)
    incomplete = bool(failed_pages or unprocessed_pages or failure_codes)
    failure_codes.extend(item["error_code"] for item in page_errors if item["error_code"] and
                         item["error_code"] != "teacher_page_recovery_budget_exhausted")
    error_code = ("provider_submit_uncertain" if "provider_submit_uncertain" in failure_codes
                  else failure_codes[0] if len(set(failure_codes)) == 1 else "question_source_incomplete") if incomplete else None
    if error_code == "teacher_page_output_truncated" and (unprocessed_pages or len(set(failure_codes)) > 1):
        error_code = "question_source_incomplete"
    diagnostics = dict(total_pages=total_pages, processed_pages=sorted(pages), failed_pages=sorted(failed_pages),
                       unprocessed_pages=sorted(unprocessed_pages), page_errors=page_errors)
    if not text.strip() or (incomplete and not (allow_partial or allow_native_partial)):
        if allow_native_partial and not text.strip() and error_code in {None, "visual_capability_unavailable"}:
            error_code = "provider_vision_not_supported"
        raise RecognitionError(error_code or (
            image_quality_failure("ocr_empty_result", documents[-1] if documents else None)),
            failed_pages=sorted(failed_pages | unprocessed_pages), processed_pages=sorted(pages),
            page_diagnostics=diagnostics)
    await reporter.set_current_step("recognition_document_complete", message=f"Read {len(pages)}/{len(requested)} requested source pages")
    unique = lambda values: list(dict.fromkeys(values))
    summary = dict(
        schema_version=1, operation_id=runs[0].operation_id,
        operation_ids=unique(run.operation_id for run in runs),
        status="failed" if incomplete else "already_done" if all(run.status == "already_done" for run in runs) else "completed",
        artifact_ids=unique(item for run in runs for item in run.artifact_ids),
        coverage=coverage.model_dump(mode="json"),
        confidence="low" if incomplete else min((doc.confidence for doc in documents), key={"low": 0, "medium": 1, "high": 2}.get),
        confidence_reasons=unique(item for doc in documents for item in doc.confidence_reasons),
        warning_codes=unique(item for doc in documents for item in doc.warning_codes),
        error_code=error_code, page_diagnostics=diagnostics,
        **printed_formula_summary(pages.values()),
        usage=_usage(runs, "current_usage"), operation_usage=_usage(runs, "operation_usage"), requires_review=True,
    )
    return text, summary
