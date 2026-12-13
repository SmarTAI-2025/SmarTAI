"""Durable assignment-bound recognition, without wiring a business endpoint.

One stable operation owns the pre-submit checkpoint and every derived write.
Restart can reuse confirmed successful leaves; ambiguous submits never repeat.
No API key, source text or pixels belong in the operation checkpoint.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import math
import time
from typing import Literal
import uuid

from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from backend.agents.recognition_agent import LOCATOR_OUTPUT_TOKENS, RecognitionAgent, RecognitionReadRequestV1
from backend.db import workflow_repository
from backend.domain.errors import DomainError, LeaseLost, RecognitionError, RECOGNITION_ERROR_CODES
from backend.recognition.cache_identity import final_cache_identity, model_cache_identity
from backend.recognition.durable_records import (
    RecognitionRunCheckpointV1, authorize_dispatch, finish_dispatch, operation_usage,
)
from backend.recognition.fusion import only_optional_formula_regions_pending, retained_formula_panel_failures
from backend.recognition.invocation import evidence_usage
from backend.recognition.local_cache import RecognitionByteCache
from backend.recognition.local_limits import LOCAL_STEP_SECONDS, bounded_recognition_progress
from backend.recognition.models import RecognitionUsageV1
from backend.recognition.planner import EngineCapabilitiesV1
from backend.recognition.workflow_v2 import RecognitionAssemblyV2
from backend.services.recognition_artifacts import RecognitionArtifactBindingV1, RecognitionArtifactFenceV1, artifact_assignment_id
from backend.services.recognition_calls import RecognitionCallLookup, RecognitionCallService, _leaf
from backend.services.recognition_local_evidence import RecognitionLocalEvidenceReader
from backend.services.recognition_results import RecognitionResultService
from backend.tools.pdf_evidence import MAX_IMAGE_INPUT_BYTES, MAX_INPUT_BYTES

OPERATION_TYPE = "recognition_harness_v2"
TEACHER_OCR_PURPOSES = {"problems", "reference", "rubric", "test_cases"}
TRUNCATED_READ_RETRY = "confirmed-visual-truncation-v1"
_RENEWABLE_LEASE_SECONDS = 300
_RENEWABLE_HEARTBEAT_SECONDS = 60


@dataclass(frozen=True)
class RecognitionRunResultV1:
    status: Literal["completed", "already_done", "already_running", "needs_review"]
    operation_id: str
    assembly: RecognitionAssemblyV2 | None
    current_usage: RecognitionUsageV1
    operation_usage: RecognitionUsageV1
    artifact_ids: tuple[str, ...] = ()
    safe_error_code: str | None = None
    retained_source_after_optional_read: bool = False
    restored_at: float | None = None  # Completion time of a historical result.
    deferred_page_errors: tuple[tuple[int, str], ...] = ()

    def __post_init__(self):
        # Keep immutable assembly artifacts unchanged, including older ones.
        # Their missing-page-count diagnostic must not hide the actual local
        # read failure at the business boundary.
        if self.safe_error_code == "source_extent_unavailable" and self.assembly is not None:
            cause = next((code for code in self.assembly.raw.stop_codes
                          if code in RECOGNITION_ERROR_CODES), self.safe_error_code)
            object.__setattr__(self, "safe_error_code", cause)


def _retained_source_after_optional_read(checkpoint, assembly, error_code):
    pending = {(call.kind, call.identity_key) for call in checkpoint.calls if call.state == "pending"}
    if not error_code or assembly is None or assembly.safe_error_code:
        return False
    document, batch, repair = assembly.document, assembly.raw.read_batch, assembly.repair_execution
    if not pending:
        # Older operations may have marked a settled supplemental failure as a failed source.
        return bool(batch and error_code in assembly.raw.stop_codes + batch.stop_codes
                    and (retained_formula_panel_failures(assembly) or only_optional_formula_regions_pending(assembly)))
    if error_code != "provider_submit_uncertain":
        return False
    if batch and any(kind == "initial" for kind, _ in pending):
        # Only the supplemental request may be missing its provider receipt.
        # Match its dispatch identity as well as its position in the retained page plan.
        failed = {u.unit_id for u in retained_formula_panel_failures(assembly) if u.submission_may_exist}
        return pending == {("initial", record.identity.key) for unit, record in zip(batch.units, batch.provenance, strict=True)
                           if unit.unit_id in failed}
    if (assembly.raw.stop_codes or document is None or not document.coverage.complete or not document.final_markdown.strip()
            or batch is None or batch.stop_codes or repair is None
            or set(repair.stop_codes) != {"repair_submission_pending"}):
        return False
    # Every uncertain dispatch must be the optional patch whose rejected result
    # retained its input. An unresolved primary read or empty-page recovery still blocks.
    return pending == {
        ("patch", record.identity.key)
        for call, record in zip(repair.calls, repair.provenance, strict=True)
        if record.kind == "patch" and call.submission_may_exist and call.result is not None
        and call.result.decision == "still_unknown" and call.result.final_text == call.result.context.before_text
    }


def _zero():
    return RecognitionUsageV1(input_tokens=0, output_tokens=0)


def _truncated_locator_key(row, assembly):
    if (assembly is None or "scan_response_truncated" not in assembly.raw.stop_codes
            or assembly.raw.budget.pending_calls):
        return None
    # Later sheets and independent page reads can follow a clipped response.
    # Match the exact stored dispatch instead of inheriting the last call.
    for record in assembly.raw.locator_provenance:
        if (record.origin == "dispatch" and record.artifact_id and record.original.result.parse_status == "truncated"
                and not record.original.submission_may_exist and record.original.requested_output_tokens == LOCATOR_OUTPUT_TOKENS
                and any(call.get("kind") == "locator" and call.get("state") == "stored"
                        and call.get("identity_key") == record.identity.key and call.get("artifact_id") == record.artifact_id
                        for call in row.checkpoint["calls"])):
            return record.identity.key
    return None


def _retry_hash(key, retry_key):
    return hashlib.sha256(f"{key}:explicit-retry:{retry_key}".encode()).hexdigest()


def _teacher_output_budget(request, first_read):
    # Ordinary product reads get room for the bounded plan and one larger
    # reread per initial unit. Explicit tighter policies remain authoritative.
    policy = request.policy
    if (request.purpose not in TEACHER_OCR_PURPOSES or policy.timeout_mode != "response_only"
            or policy.max_output_tokens != 32768):
        return policy.max_output_tokens
    pages = len(request.pages) if request.pages else policy.max_detail_pages
    if request.source.content_type.startswith("image/"):
        pages = 1
    units = min(pages, policy.max_initial_calls, policy.max_calls)
    return policy.max_output_tokens + units * (first_read + min(32768, 2 * first_read))


def _confirmed_page_truncation(unit):
    return (unit.input_mode == "page_image" and unit.output_mapping == "single_region"
            and not unit.submission_may_exist and unit.candidate.status in {"ok", "empty"}
            and not unit.candidate.safe_error_code and unit.candidate.finish_reason == "length")


def teacher_page_error(unit):
    candidate = unit.candidate
    if unit.submission_may_exist:
        return "provider_submit_uncertain"
    if candidate.safe_error_code or candidate.status == "error":
        return candidate.safe_error_code or "recognition_response_invalid"
    if _confirmed_page_truncation(unit):
        return "teacher_page_output_truncated"
    if candidate.finish_reason == "refused" or "provider_refused" in candidate.warning_codes:
        return "provider_content_blocked"
    if candidate.status == "empty":
        return "ocr_empty_result"
    return None


def page_read_errors(assembly):
    """Report only errors tied to a failed page, including failures before dispatch."""
    failed = set(assembly.document.coverage.failed_pages)
    batch = getattr(getattr(assembly, "raw", None), "read_batch", None)
    errors = []
    for unit in getattr(batch, "units", ()):
        candidate = unit.candidate
        refused = (getattr(candidate, "finish_reason", None) == "refused"
                   or "provider_refused" in getattr(candidate, "warning_codes", ()))
        if candidate.status == "error" or refused:
            cause = candidate.safe_error_code or ("provider_content_blocked" if refused else "recognition_response_invalid")
            errors.extend(dict(page=number, error_code=cause, status_code=candidate.upstream_status_code)
                          for number in unit.page_numbers if number in failed)
    local = getattr(batch, "local_page_errors", {})
    if not local and "pdf_render_limit_exceeded" in getattr(batch, "stop_codes", ()):
        # Older batches stopped at the first render limit and had no per-page field.
        remaining = failed - {number for unit in batch.units for number in unit.page_numbers}
        if len(remaining) == 1:
            local = {remaining.pop(): "pdf_render_limit_exceeded"}
    errors.extend(dict(page=number, error_code=cause, status_code=None)
                  for number, cause in sorted(local.items()) if number in failed)
    return errors


def _larger_visual_read(unit, ceiling=32768):
    if _confirmed_page_truncation(unit) and unit.requested_output_tokens < ceiling:
        return min(ceiling, max(8192, 2 * unit.requested_output_tokens))
    return None


def truncated_visual_read_limits(assembly, *, remaining_output=None, available_calls=None, ceiling=32768):
    batch = assembly.raw.read_batch if assembly is not None else None
    if batch is None:
        return {}
    by_page = {}
    limits = {}
    for unit, record in zip(batch.units, batch.provenance, strict=True):
        if available_calls is not None and unit.page_numbers[0] not in assembly.document.coverage.failed_pages:
            continue
        if assembly.raw.request.purpose not in TEACHER_OCR_PURPOSES and unit.requested_output_tokens not in {4096, 8192}:
            continue
        limit = _larger_visual_read(unit, ceiling)
        if record.artifact_id and limit:
            limits[record.identity.key] = limit
            by_page.setdefault(unit.page_numbers[0], []).append((record.identity.key, unit.requested_output_tokens))
    if remaining_output is None and available_calls is None:
        return limits
    remaining = remaining_output if remaining_output is not None else sum(limits.values())
    slots = len(limits) if available_calls is None else available_calls
    admitted = {}
    for group in by_page.values():
        if len(group) > slots:
            continue
        desired = sum(limits[key] for key, _ in group)
        if len(group) == 1 and remaining < desired:
            continue
        fitted = {key: limits[key] * min(remaining, desired) // desired for key, _ in group}
        if not all(fitted[key] > old for key, old in group):
            continue
        admitted.update(fitted)
        remaining -= sum(fitted.values())
        slots -= len(group)
    return admitted


def teacher_recovery_limits(run, request, engine):
    usage = run.operation_usage
    if not run.assembly or not run.assembly.document or not usage.usage_complete or usage.output_tokens is None:
        return {}
    budget = _teacher_output_budget(request, _full_page_read_limit(request, engine=engine))
    slots = request.policy.max_calls - usage.total_calls
    if request.policy.timeout_mode != "response_only":
        slots = min(slots, request.policy.max_empty_recoveries - usage.empty_recovery_calls)
    return truncated_visual_read_limits(run.assembly, remaining_output=max(0, budget - usage.output_tokens),
                                        available_calls=slots, ceiling=getattr(engine, "page_output_ceiling", 32768))


def _stored_read_limits(payload):
    # Earlier retry operations stored just the keys and doubled each cap.
    if "truncated_read_limits" in payload:
        return payload["truncated_read_limits"]
    return dict.fromkeys(payload.get("truncated_read_keys") or ())


def _full_page_read_limit(request, stored=None, *, engine=None):
    longer = request.purpose == "submissions" and request.policy.version == "submission-truncated-page-v1"
    if stored is None:
        config = getattr(getattr(engine, "provider", None), "config", None)
        if request.purpose in TEACHER_OCR_PURPOSES:
            first = 16384 if getattr(config, "reasoning_effort", None) in {"xhigh", "max"} else 8192
            return min(first, getattr(engine, "page_output_ceiling", 32768))
        return 32768 if longer else 8192
    if "full_page_read_limit" in stored:
        return stored["full_page_read_limit"]
    # Older operations pinned the ordinary cap and doubled it on the recovery read.
    ordinary = stored.get("full_page_output_tokens", 4096)
    return ordinary * 2 if longer else ordinary


async def _storage_step(awaitable, *, response_only):
    if not response_only:
        return await awaitable
    try:
        async with asyncio.timeout(LOCAL_STEP_SECONDS):
            return await awaitable
    except TimeoutError:
        raise RecognitionError("recognition_artifact_unavailable") from None


class _RunContext:
    def __init__(self, row, *, identity, request, capabilities, store, progress, clock, binding, repository):
        self.row, self.identity, self.request, self.capabilities = row, identity, request, capabilities
        self.store, self.progress, self.clock = store, progress, clock
        self.binding = binding
        self.repository = repository
        self.policy = request.policy.model_copy(deep=True)
        if request.scope == "targets":
            self.policy.max_detail_pages = min(self.policy.max_detail_pages, 2 * len(request.targets) + 4)
        self.checkpoint = None
        self.terminal_write = None

    @property
    def fence(self):
        return RecognitionArtifactFenceV1(operation_id=self.row.id, attempt=self.row.attempt,
                                          lease_token=self.row.lease_token)

    async def write(self, checkpoint, *, status=None, error=None):
        checkpoint = RecognitionRunCheckpointV1.model_validate(checkpoint.model_dump())
        refs = list(dict.fromkeys([*(call.artifact_id for call in checkpoint.calls if call.artifact_id),
                                   *([checkpoint.final_artifact_id] if checkpoint.final_artifact_id else [])]))
        # A terminal checkpoint atomically clears its lease. The heartbeat must
        # distinguish our own successful commit from another worker fencing us.
        finished = asyncio.get_running_loop().create_future() if status is not None else None
        if finished is not None:
            self.terminal_write = finished
        try:
            row = await _storage_step(run_in_threadpool(
                self.repository.save_operation_checkpoint, self.row.id, owner_id=self.row.owner_id,
                expected_attempt=self.row.attempt, expected_checkpoint_revision=self.row.checkpoint_revision,
                expected_lease_token=self.row.lease_token, stage="recognition_" + (status or "checkpoint"),
                checkpoint=checkpoint.model_dump(mode="json"), artifact_refs=refs,
                terminal_status=status,
                terminal_summary=None if status is None else dict(status=status, error_code=error,
                                                                  final_artifact_id=checkpoint.final_artifact_id),
            ), response_only=self.policy.timeout_mode == "response_only")
            self.row, self.checkpoint = row, checkpoint
            if finished is not None:
                finished.set_result(True)
        finally:
            if finished is not None:
                if not finished.done():
                    finished.set_result(False)
                self.terminal_write = None

    async def active(self):
        return await _storage_step(self.store.active_source(
            source=self.request.source, identity=self.identity,
            binding=self.binding, authorized_owner_id=self.row.owner_id,
        ), response_only=self.policy.timeout_mode == "response_only")


class _RecognitionLeaseHeartbeat:
    """Keep a long source read alive without a long crash-recovery lease."""

    def __init__(self, context, *, worker):
        self.context, self.worker = context, worker
        self.row = context.row  # Keep the original claim token after terminal writes.
        self.deadline = self.row.lease_expires_at
        self.owner_task = asyncio.current_task()
        self.task = None
        self.failure = None
        self.cancelled_run = False

    def start(self):
        self.task = asyncio.create_task(self._run())

    @staticmethod
    def _discard(task):
        # Cancelling an await cannot stop an already running database thread.
        # Its late write remains fenced by the original live owner/token.
        if not task.done():
            task.cancel()
        task.add_done_callback(lambda done: None if done.cancelled() else done.exception())

    async def _run(self):
        try:
            while True:
                remaining = self.deadline - time.time()
                await asyncio.sleep(min(_RENEWABLE_HEARTBEAT_SECONDS, max(0, remaining)))
                if self.context.row.terminal_summary is not None:
                    return
                remaining = self.deadline - time.time()
                if remaining <= 0:
                    raise LeaseLost("Recognition lease expired.")
                started = time.time()
                renewal = asyncio.create_task(run_in_threadpool(
                    self.context.repository.heartbeat_operation, self.row.id,
                    owner_id=self.row.owner_id, worker_id=self.worker,
                    lease_token=self.row.lease_token, lease_seconds=_RENEWABLE_LEASE_SECONDS,
                ))
                try:
                    done, _ = await asyncio.wait(
                        {renewal}, timeout=min(_RENEWABLE_HEARTBEAT_SECONDS, remaining),
                    )
                    if not done:
                        raise TimeoutError("Recognition lease renewal timed out.")
                    renewal.result()
                finally:
                    self._discard(renewal)
                # Conservative: the repository sampled its clock after this.
                self.deadline = started + _RENEWABLE_LEASE_SECONDS
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            terminal = self.context.terminal_write
            if terminal is not None:
                # Only the result of this context's own write proves success;
                # another worker's terminal record does not authorize this run.
                done, _ = await asyncio.wait({terminal}, timeout=min(
                    _RENEWABLE_HEARTBEAT_SECONDS, max(0, self.deadline - time.time()),
                ))
                if done and terminal.result():
                    return
            if self.context.row.terminal_summary is not None:
                return
            self.failure = exc
            if not self.owner_task.cancelling():
                self.cancelled_run = self.owner_task.cancel()

    async def stop(self):
        if self.task is not None:
            cancellations = asyncio.current_task().cancelling()
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling() > cancellations:
                    raise


class _GuardedCalls(RecognitionCallService):
    def __init__(self, context, *, fresh_failed_retry=False, completed_page_reads=(), retry_receipts=()):
        self.context = context
        self.page_output_ceiling = (context.row.payload or {}).get("page_output_ceiling", 32768)
        self.recovery_inputs = (context.row.payload or {}).get("recovery_inputs", {})
        self.skipped_read_keys = (context.row.payload or {}).get("skipped_read_keys", ())
        self.fresh_failed_retry = fresh_failed_retry
        self.completed_page_reads = frozenset(completed_page_reads)
        self.retry_receipts = frozenset(retry_receipts)
        super().__init__(store=context.store, binding=context.binding, authorized_owner_id=context.row.owner_id,
                         fence=context.fence)

    async def lookup(self, *args, **kwargs):
        if self.fresh_failed_retry:
            current = {call.artifact_id for call in self.context.checkpoint.calls if call.state == "stored"}
            # Older batches persisted independent page reads in one operation.
            # Keep only a verified whole-page read, never a failed response,
            # an unfinished patch, or a locator decision from that batch.
            if not (current or self.completed_page_reads or self.retry_receipts):
                return RecognitionCallLookup("miss")
            found = await super().lookup(*args, **kwargs)
            if found.artifact_id in current or found.status == "source_unavailable":
                return found
            if found.status == "hit" and found.artifact_id in self.retry_receipts:
                return found
            if found.status == "hit" and found.artifact_id in self.completed_page_reads:
                payload = found.receipt.envelope.payload
                if payload.output_mapping == "single_region" and payload.region.as_tuple() == (0, 0, 1, 1):
                    return found
            return RecognitionCallLookup("miss")
        found = await super().lookup(*args, **kwargs)
        if found.status in {"not_success", "corrupt", "unavailable"} and (self.context.row.payload or {}).get("retry_origin_id"):
            # Only verified successful results survive a user retry. Missing or
            # invalid derived evidence can be regenerated from the live source;
            # source authorization/unavailability still fails closed.
            return RecognitionCallLookup("miss")
        return found

    async def before_dispatch(self, source, request, *, region_keys, **options):
        ctx = self.context
        if source != ctx.request.source or options["policy"] != ctx.policy or options["capabilities"] != ctx.capabilities:
            raise RecognitionError("recognition_plan_changed")
        if self.recovery_inputs:
            # A missing cache leaf is never permission to re-send an unrelated
            # page, locator, or patch during a confirmed-truncation recovery.
            original = self.recovery_inputs.get(region_keys[0]) if len(region_keys) == 1 else None
            allowed = _stored_read_limits(ctx.row.payload)
            if options["kind"] != "initial" or not original or allowed.get(original[0]) != request.max_output_tokens:
                raise RecognitionError("recognition_artifact_unavailable")
        if not await ctx.active():
            raise RecognitionError("recognition_source_unavailable")
        identity = model_cache_identity(source, request, capabilities=ctx.capabilities, policy=ctx.policy,
                                        prompt_version=options["prompt_version"])
        checkpoint = authorize_dispatch(
            ctx.checkpoint, kind=options["kind"], identity_key=identity.key, region_keys=region_keys,
            max_output_tokens=request.max_output_tokens, policy=ctx.policy,
            capabilities=ctx.capabilities, now=ctx.clock(), output_budget=(ctx.row.payload or {}).get("output_budget"),
            math_crop=getattr(request, "math_read", None) == "crop",
        )
        # A failed or cancelled checkpoint write never reaches provider dispatch.
        await ctx.write(checkpoint)
        if ctx.progress and ctx.policy.timeout_mode == "legacy":
            await ctx.progress.increment_stage_metrics(recognition_submits_checkpointed=1)

    async def record(self, *args, **kwargs):
        receipt = await super().record(*args, **kwargs)
        candidate, uncertain = _leaf(receipt.envelope)
        checkpoint = finish_dispatch(
            self.context.checkpoint, identity_key=receipt.envelope.identity.key, artifact_id=receipt.artifact_id,
            candidate=candidate, submission_may_exist=uncertain,
        )
        await self.context.write(checkpoint)
        return receipt


class RecognitionRunService:
    """Internal source-authorized service; returns execution state, not acceptance.

    Existing business operations may call this boundary after their own source
    association checks. The stable child operation never resets error attempts.
    A new policy/route/source is a different explicitly requested run, not fallback.
    """

    def __init__(self, *, store, capacity, cache=None, progress=None, clock=time.time,
                 operation_repository=workflow_repository, binding_resolver=artifact_assignment_id):
        self.store, self.capacity = store, capacity
        self.cache = cache if cache is not None else RecognitionByteCache()
        self.progress, self.clock = progress, clock
        self.repository, self.binding_resolver = operation_repository, binding_resolver

    async def _interrupted_read_limits(self, row, request, binding):
        # A pending call for another page does not invalidate earlier receipts.
        checkpoint = RecognitionRunCheckpointV1.model_validate(row.checkpoint)
        limits = {}
        options = dict(source=request.source, binding=binding, authorized_owner_id=row.owner_id)
        for call in checkpoint.calls:
            if call.kind != "initial" or call.state != "stored" or call.requested_output_tokens >= 32768:
                continue
            try:
                leaf = await self.store.load_checkpoint_read(call, **options)
            except RecognitionError as exc:
                if exc.code in {"recognition_artifact_invalid", "recognition_artifact_unavailable"}:
                    continue  # No verified truncation. Keep the ordinary retry limit.
                raise
            limit = _larger_visual_read(leaf.payload)
            if limit:
                # Keep a newer successful read at its original cache identity.
                latest = await self.store.find_success(identity=leaf.identity, payload_kind="visual_read", **options)
                if latest.status == "not_success" and latest.artifact_id == call.artifact_id:
                    limits[call.identity_key] = limit
        return limits

    async def saved_page_extras(self, requests, *, engine, prompt_version, authorized_owner_id,
                                binding=None, retry_key=None, fresh_failed_retry=False):
        """Seed the shared window allowance from persisted dispatches, including pending calls."""
        first = requests[0]
        if any(request.source != first.source for request in requests) or first.source.owner_id != authorized_owner_id:
            raise RecognitionError("recognition_source_mismatch")
        binding = binding or RecognitionArtifactBindingV1(link="assignment", business_id=first.source.business_id)
        assignment_id = await run_in_threadpool(self.binding_resolver, binding, authorized_owner_id)
        caps = engine.capabilities if engine is not None else None
        hashes = [final_cache_identity(request, capabilities=caps, prompt_version=prompt_version,
                                      workflow_version=2).key for request in requests]
        retries = {key: _retry_hash(key, retry_key)
                   for key in hashes} if retry_key is not None else {}
        automatic = {key: _retry_hash(retries.get(key, key), TRUNCATED_READ_RETRY)
                     for key, req in zip(hashes, requests) if (retry_key is None or fresh_failed_retry)
                     and req.purpose in TEACHER_OCR_PURPOSES and req.policy.enable_repair}
        # A fresh retry accounts only for this attempt and its bounded
        # recovery child. Twelve pages fit the existing 24-key lookup.
        original = [] if fresh_failed_retry and retry_key is not None else hashes
        rows = await run_in_threadpool(self.repository.find_operations_by_hashes,
            assignment_id=assignment_id, owner_id=authorized_owner_id, operation_type=OPERATION_TYPE,
            input_hashes=original + list(retries.values()) + list(automatic.values()))
        counts = {"patch": 0, "empty_recovery": 0}
        for request, key in zip(requests, hashes):
            row = rows.get(key)
            if retry_key is not None and (fresh_failed_retry or (row is not None
                    and row.status not in {"pending", "running", "completed"})):
                row = rows.get(retries[key])
            if row is None:
                continue
            recovered = rows.get(automatic.get(key))
            if recovered is not None:
                counts.setdefault("truncated_pages", []).extend(request.pages or [])
                if request.policy.timeout_mode != "response_only":
                    counts["empty_recovery"] += len(_stored_read_limits(recovered.payload or {}))
            if not row.checkpoint:
                continue
            try:
                checkpoint = RecognitionRunCheckpointV1.model_validate(row.checkpoint)
            except ValidationError:
                # The owning page will report its own invalid receipt. Other
                # first reads do not draw from the shared extra-call budget.
                counts["extras_unverified"] = True
                continue
            for call in checkpoint.calls:
                if call.math_crop:
                    counts.setdefault("math_regions", []).extend(call.region_keys)
                if call.kind in counts:
                    counts[call.kind] += 1
        return counts

    async def inspect_page_window(self, request, source_bytes, *, engine, authorized_owner_id, binding=None,
                                  rebuild_invalid=False):
        """Keep the native-text fast path batched; inspection itself never invokes a model."""
        from backend.recognition.planner import RecognitionPlanRequestV1, plan_recognition
        from backend.tools.pdf_evidence import PdfIndexRequest

        if request.purpose == "submissions":
            return False, set()
        binding = binding or RecognitionArtifactBindingV1(link="assignment", business_id=request.source.business_id)
        reader = RecognitionLocalEvidenceReader(store=self.store, cache=self.cache, source=request.source,
            binding=binding, authorized_owner_id=authorized_owner_id, progress=self.progress, rebuild_invalid=rebuild_invalid)
        start = min(request.pages)
        index = (await reader.read(source_bytes, PdfIndexRequest(
            start_page=start, window_pages=min(request.search_window_pages, max(request.pages) - start + 1),
            detect_column_layout=request.purpose == "problems",
        ))).evidence
        plan = plan_recognition(RecognitionPlanRequestV1(purpose=request.purpose, scope="pages",
            total_pages=index.total_pages, requested_pages=request.pages,
            observations=[page.observation for page in index.pages]),
            engine=engine.capabilities, policy=request.policy)
        panels = {page.page_number for page in index.pages if page.observation.formula_panels}
        return all(page.action in {"native", "blank"} for page in plan.decisions), panels

    async def _restored(self, row, request, identity, *, status):
        pending = False
        try:
            checkpoint = RecognitionRunCheckpointV1.model_validate(row.checkpoint)
            if (checkpoint.identity_key != identity.key or checkpoint.operation_id != row.id
                    or checkpoint.attempt != row.attempt):
                raise ValueError
            pending = status == "needs_review" and any(call.state == "pending" for call in checkpoint.calls)
            assembly = None
            if checkpoint.final_artifact_id:
                envelope = await _storage_step(self.store.load(
                    checkpoint.final_artifact_id, source=request.source, identity=identity,
                    binding=RecognitionArtifactBindingV1.model_validate((row.payload or {}).get("binding") or
                        dict(link="assignment", business_id=request.source.business_id)),
                    authorized_owner_id=row.owner_id,
                ), response_only=request.policy.timeout_mode == "response_only")
                if envelope.payload_kind != "assembly_v2":
                    raise ValueError
                assembly = envelope.payload
            error = (row.terminal_summary or {}).get("error_code")
            if pending:
                error = "provider_submit_uncertain"
            return RecognitionRunResultV1(
                status, row.id, assembly, _zero(), operation_usage(checkpoint, now=row.completed_at or self.clock()),
                tuple(row.artifact_refs or []), error,
                retained_source_after_optional_read=_retained_source_after_optional_read(checkpoint, assembly, error),
                restored_at=row.completed_at,
            )
        except (ValidationError, ValueError, TypeError, AttributeError, RecognitionError) as exc:
            return RecognitionRunResultV1("needs_review", row.id, None, _zero(),
                                          RecognitionUsageV1(input_tokens=None, output_tokens=None, usage_complete=False),
                                          safe_error_code=("provider_submit_uncertain" if pending else
                                              "recognition_artifact_unavailable" if
                                              request.policy.timeout_mode == "response_only" and isinstance(exc, RecognitionError)
                                              and exc.code == "recognition_artifact_unavailable" else "recognition_artifact_invalid"))

    async def run(self, request, source_bytes, *, engine, prompt_version, authorized_owner_id, binding=None,
                  retry_key=None, acknowledge_pending_retry=False, repair_admission=None, reuse_retained_source=False,
                  fresh_failed_retry=False, recover_retry_truncation=False):
        # Only the business worker supplies this key after its explicit retry
        # endpoint has checked authorization and any duplicate-call acknowledgement.
        if retry_key is not None and (not isinstance(retry_key, str) or not 1 <= len(retry_key) <= 160):
            raise RecognitionError("recognition_request_invalid")
        if recover_retry_truncation and not (fresh_failed_retry and retry_key):
            raise RecognitionError("recognition_request_invalid")
        try:
            request = RecognitionReadRequestV1.model_validate(request.model_dump(warnings=False))
            caps = None if engine is None else EngineCapabilitiesV1.model_validate(engine.capabilities.model_dump(warnings=False))
        except (ValidationError, ValueError, TypeError, AttributeError):
            raise RecognitionError("recognition_request_invalid") from None
        first_read = _full_page_read_limit(request, engine=engine)
        ceiling = getattr(engine, "page_output_ceiling", 32768) if request.purpose in TEACHER_OCR_PURPOSES else 32768
        source = request.source
        response_only = request.policy.timeout_mode == "response_only"
        progress = bounded_recognition_progress(self.progress) if response_only else self.progress
        if source.owner_id != authorized_owner_id:
            raise RecognitionError("recognition_source_mismatch")
        identity = final_cache_identity(request, capabilities=caps, prompt_version=prompt_version, workflow_version=2)
        binding = binding or RecognitionArtifactBindingV1(link="assignment", business_id=source.business_id)
        binding = RecognitionArtifactBindingV1.model_validate(binding.model_dump())
        if binding.business_id != source.business_id:
            raise RecognitionError("recognition_source_mismatch")
        assignment_id = await _storage_step(
            run_in_threadpool(self.binding_resolver, binding, authorized_owner_id), response_only=response_only,
        )
        # create_operation checks live assignment ownership. Crucially, this
        # internal operation never uses the legacy error/expiry retry reset.
        scope = dict(assignment_id=assignment_id, owner_id=authorized_owner_id, operation_type=OPERATION_TYPE)
        if fresh_failed_retry and retry_key is not None:
            historical_hash = _retry_hash(identity.key, retry_key) if recover_retry_truncation else identity.key
            prior = await _storage_step(run_in_threadpool(
                self.repository.find_operations_by_hashes, **scope, input_hashes=[historical_hash],
            ), response_only=response_only)
            row = prior.get(historical_hash)
            if recover_retry_truncation and (row is None or row.status != "needs_review"):
                raise RecognitionError("recognition_request_invalid")
        else:
            row, _ = await _storage_step(run_in_threadpool(
                self.repository.create_operation, **scope, input_hash=identity.key, retry_existing=False,
                payload=dict(identity_key=identity.key, binding=binding.model_dump(), full_page_read_limit=first_read,
                             output_budget=_teacher_output_budget(request, first_read), page_output_ceiling=ceiling),
            ), response_only=response_only)
        if fresh_failed_retry and not recover_retry_truncation and self.repository is workflow_repository:
            from backend.services.submission_work_budget import current_budget
            if getattr(current_budget(), "request_started_at", None) is not None:
                # Synchronous preflights have no parent list of completed pages.
                # Revalidate a successful child before retrying its failed parent.
                verified = await run_in_threadpool(self.repository.completed_recognition_for_input,
                                                   **scope, identity_key=identity.key)
                if verified is not None:
                    row = verified
        if retry_key is not None and row is not None and row.status == "completed":
            restored = await self._restored(row, request, identity, status="already_done")
            document = restored.assembly.document if restored.assembly else None
            if (restored.safe_error_code is None and document and document.coverage.complete
                    and (document.final_markdown.strip() or (document.pages and all(p.verified_blank for p in document.pages)))):
                return restored
        completed_page_reads = retry_receipts = ()
        if retry_key is not None and (fresh_failed_retry or row.status not in {"pending", "running"}):
            # Preserve the failed checkpoint and its uncertain-call evidence.
            # A stable parent attempt gives one retry child; successful leaf
            # artifacts keep their original identity and can still be reused.
            retry_hash = _retry_hash(identity.key, retry_key)
            if recover_retry_truncation:
                retry_hash = _retry_hash(retry_hash, TRUNCATED_READ_RETRY)
            retry_payload = dict(identity_key=identity.key, binding=binding.model_dump())
            if row is not None:
                retry_payload["retry_origin_id"] = row.id
            if fresh_failed_retry and row is not None and row.checkpoint:
                try:
                    recorded = RecognitionRunCheckpointV1.model_validate(row.checkpoint)
                except ValidationError:
                    recorded = None  # An unreadable historical checkpoint cannot seed a manual retry.
                if (recorded is not None and recorded.operation_id == row.id
                        and recorded.attempt == row.attempt and recorded.identity_key == identity.key):
                    if request.scope == "targets" or (request.scope == "pages" and len(request.pages or ()) > 1):
                        completed_page_reads = tuple(call.artifact_id for call in recorded.calls
                            if call.kind == "initial" and call.state == "stored" and not call.math_crop)
            retry_payload["full_page_read_limit"] = _full_page_read_limit(
                request, None if fresh_failed_retry else (row.payload or {}), engine=engine)
            retry_payload["page_output_ceiling"] = ceiling
            retry_payload["output_budget"] = _teacher_output_budget(request, first_read)
            bounded = caps is not None and caps.bounded_output_tokens
            if ((not fresh_failed_retry or recover_retry_truncation)
                    and request.purpose != "knowledge" and row.status == "needs_review"
                    and (bounded or reuse_retained_source)):
                restored = await self._restored(row, request, identity, status="needs_review")
                if reuse_retained_source and restored.retained_source_after_optional_read:
                    return restored
                automatic = retry_key == TRUNCATED_READ_RETRY or recover_retry_truncation
                if not automatic and request.purpose == "problems" and bounded:
                    if truncated_key := _truncated_locator_key(row, restored.assembly):
                        retry_payload["truncated_locator_key"] = truncated_key
                if automatic:
                    limits = teacher_recovery_limits(restored, request, engine) if bounded else {}
                    if not limits:
                        return restored
                else:
                    limits = truncated_visual_read_limits(restored.assembly, ceiling=ceiling) if bounded else {}
                if automatic:
                    from backend.recognition.runtime import region_budget_key
                    batch = restored.assembly.raw.read_batch
                    retry_payload["recovery_inputs"] = {
                        region_budget_key(unit.page_numbers[0], unit.region): [record.identity.key, unit.requested_output_tokens]
                        for unit, record in zip(batch.units, batch.provenance, strict=True)
                    }
                    retry_payload["skipped_read_keys"] = [
                        record.identity.key for unit, record in zip(batch.units, batch.provenance, strict=True)
                        if record.identity.key not in limits and teacher_page_error(unit)
                    ]
                if recover_retry_truncation:
                    raw = restored.assembly.raw
                    # Carry forward what this attempt actually used, including
                    # whole pages it inherited from a verified older read.
                    retry_receipts = tuple(record.artifact_id for record in
                        [*raw.locator_provenance, *raw.read_batch.provenance] if record.artifact_id)
                if (not recover_retry_truncation and acknowledge_pending_retry and bounded and retry_key != TRUNCATED_READ_RETRY
                        and request.purpose in TEACHER_OCR_PURPOSES and restored.assembly is None
                        and restored.safe_error_code == "provider_submit_uncertain"):
                    try:
                        limits = await _storage_step(self._interrupted_read_limits(row, request, binding),
                                                     response_only=response_only)
                    except RecognitionError as exc:
                        if exc.code != "recognition_artifact_unavailable":
                            raise
                        # The teacher already authorized this retry. If receipt lookup
                        # times out, the ordinary request still has its usual fences.
                if limits:
                    retry_payload["truncated_read_limits"] = limits
            row, _ = await _storage_step(run_in_threadpool(
                self.repository.create_operation, assignment_id=assignment_id, owner_id=authorized_owner_id,
                operation_type=OPERATION_TYPE, input_hash=retry_hash, retry_existing=False,
                payload=retry_payload,
            ), response_only=response_only)
        if row.terminal_summary is not None:
            return await self._restored(row, request, identity,
                                        status="already_done" if row.status == "completed" else "needs_review")
        if row.status not in {"pending", "running"}:
            return await self._restored(row, request, identity, status="needs_review")
        maximum = MAX_INPUT_BYTES if source.content_type == "application/pdf" else MAX_IMAGE_INPUT_BYTES
        if (type(source_bytes) is not bytes or not source_bytes or len(source_bytes) > maximum
                or hashlib.sha256(source_bytes).hexdigest() != source.input_sha256):
            raise RecognitionError("recognition_source_mismatch")
        if not await _storage_step(self.store.active_source(
            source=source, identity=identity, binding=binding, authorized_owner_id=authorized_owner_id,
        ), response_only=response_only):
            raise RecognitionError("recognition_source_unavailable")
        renew_lease = ((response_only or (request.policy.total_seconds > 900 and caps is not None and caps.candidate_kind == "vision"))
                       and source.scope != "knowledge_document" and request.purpose != "knowledge")
        from backend.services.workflow_deadlines import KNOWLEDGE_WALL_SECONDS
        # Knowledge pages are fenced by their parent job's renewed lease. A
        # page may wait for a provider slot, so its sublease must cover the job.
        lease_seconds = (_RENEWABLE_LEASE_SECONDS if renew_lease else
                         KNOWLEDGE_WALL_SECONDS + 60 if response_only else math.ceil(request.policy.total_seconds) + 60)
        worker = "recognition-" + uuid.uuid4().hex
        try:
            row = await _storage_step(run_in_threadpool(
                self.repository.claim_operation, row.id, owner_id=authorized_owner_id,
                worker_id=worker, lease_seconds=lease_seconds,
            ), response_only=response_only)
        except LeaseLost:
            latest = await _storage_step(
                run_in_threadpool(self.repository.get_operation, row.id, owner_id=authorized_owner_id),
                response_only=response_only,
            )
            if latest.terminal_summary is not None:
                return await self._restored(latest, request, identity,
                                            status="already_done" if latest.status == "completed" else "needs_review")
            if latest.checkpoint:
                return await self._restored(latest, request, identity, status="already_running")
            return RecognitionRunResultV1("already_running", row.id, None, _zero(), _zero())
        context = _RunContext(row, identity=identity, request=request, capabilities=caps,
                              store=self.store, progress=progress, clock=self.clock, binding=binding,
                              repository=self.repository)
        heartbeat = _RecognitionLeaseHeartbeat(context, worker=worker) if renew_lease else None
        assembly = None
        try:
            if heartbeat is not None:
                heartbeat.start()
            if row.checkpoint:
                checkpoint = RecognitionRunCheckpointV1.model_validate(row.checkpoint)
                if (checkpoint.identity_key != identity.key or checkpoint.operation_id != row.id
                        or checkpoint.attempt != row.attempt):
                    raise RecognitionError("recognition_plan_changed")
            else:
                checkpoint = RecognitionRunCheckpointV1(operation_id=row.id, attempt=row.attempt,
                                                         identity_key=identity.key, started_at=self.clock())
            context.checkpoint = checkpoint
            if any(call.state == "pending" for call in checkpoint.calls):
                await context.write(checkpoint, status="needs_review", error="provider_submit_uncertain")
                if (not fresh_failed_retry and retry_key is not None and acknowledge_pending_retry
                        and not (row.payload or {}).get("retry_origin_id")):
                    # The old run was safely claimed and is now terminal. An
                    # acknowledged restart can enter its unique retry child
                    # immediately; never replay an uncertain retry child itself.
                    return await self.run(request, source_bytes, engine=engine,
                        prompt_version=prompt_version, authorized_owner_id=authorized_owner_id,
                        binding=binding, retry_key=retry_key, acknowledge_pending_retry=True,
                        repair_admission=repair_admission, reuse_retained_source=reuse_retained_source,
                        fresh_failed_retry=fresh_failed_retry)
                return await self._restored(context.row, request, identity, status="needs_review")
            if checkpoint.final_artifact_id:
                await context.write(checkpoint, status="completed")
                return await self._restored(context.row, request, identity, status="already_done")
            remaining = None if response_only else min(
                request.policy.total_seconds, checkpoint.started_at + request.policy.total_seconds - self.clock(),
            )
            if remaining is not None and remaining <= 0:
                await context.write(checkpoint, status="needs_review", error="recognition_timeout")
                return await self._restored(context.row, request, identity, status="needs_review")
            await context.write(checkpoint)
            if progress:
                await progress.set_current_step("recognition_resume", message="Checking durable recognition progress")
            local = RecognitionLocalEvidenceReader(
                store=self.store, cache=self.cache, binding=binding, source=source,
                authorized_owner_id=authorized_owner_id, fence=context.fence, progress=progress,
                rebuild_invalid=retry_key not in (None, TRUNCATED_READ_RETRY) and not recover_retry_truncation,
            )
            calls = _GuardedCalls(context, fresh_failed_retry=fresh_failed_retry,
                                  completed_page_reads=completed_page_reads, retry_receipts=retry_receipts)
            results = RecognitionResultService(store=self.store, binding=binding, authorized_owner_id=authorized_owner_id,
                                                fence=context.fence)
            async with asyncio.timeout(remaining):
                assembly = await RecognitionAgent(engine, capacity=self.capacity, progress=progress,
                                                   local_reader=local, call_service=calls,
                                                   output_budget=(row.payload or {}).get("output_budget"),
                                                   full_page_output_tokens=_full_page_read_limit(request, row.payload or {}),
                                                   truncated_locator_key=(row.payload or {}).get("truncated_locator_key"),
                                                   truncated_read_limits=_stored_read_limits(row.payload or {}),
                                                   repair_admission=repair_admission,
                                                   elapsed_seconds=max(0, self.clock() - checkpoint.started_at)).recognize(
                    request, source_bytes, authorized_owner_id=authorized_owner_id, prompt_version=prompt_version,
                )
                if response_only and request.purpose == "submissions":
                    # The parent workflow owns the deadline while the same page write finishes.
                    receipt = await results.record(assembly, timeout_seconds=None, retry_local=True)
                else:
                    receipt = await results.record(assembly, timeout_seconds=10 if remaining is None else min(10, remaining))
                checkpoint = context.checkpoint.model_copy(deep=True)
                checkpoint.final_artifact_id = receipt.artifact_id
                pending = any(call.state == "pending" for call in checkpoint.calls)
                codes = [*assembly.raw.stop_codes,
                         *(assembly.raw.read_batch.stop_codes if assembly.raw.read_batch else [])]
                error = "provider_submit_uncertain" if pending else assembly.safe_error_code or (codes[0] if codes else None)
                if not pending and not assembly.safe_error_code and assembly.document:
                    causes = {item["error_code"] for item in page_read_errors(assembly)}
                    if assembly.raw.unlocated_targets:
                        causes.update(call.result.candidate.safe_error_code or call.result.reason_codes[0]
                                      for call in assembly.raw.locator_calls if call.result.parse_status != "ok")
                    if len(causes) > 1:
                        error = "question_source_incomplete"
                complete = assembly.document is not None and assembly.document.coverage.complete
                if codes and not pending and (retained_formula_panel_failures(assembly) or only_optional_formula_regions_pending(assembly)):
                    error = None
                status = "needs_review" if error or not complete else "completed"
                await context.write(checkpoint, status=status, error=error)
                return RecognitionRunResultV1(status, row.id, assembly, receipt.current_usage,
                                              operation_usage(checkpoint, now=self.clock()), tuple(context.row.artifact_refs), error,
                                              retained_source_after_optional_read=_retained_source_after_optional_read(checkpoint, assembly, error))
        except asyncio.CancelledError:
            # Keep the durable pending marker. A new worker may inspect it but
            # cannot infer that cancellation prevented the remote submission.
            from backend.services.submission_work_budget import current_budget
            budget = current_budget()
            if (budget is not None and budget.exhausted.is_set()
                    and request.purpose in TEACHER_OCR_PURPOSES and context.checkpoint
                    and any(call.state == "pending" and call.kind in {"initial", "locator"}
                            for call in context.checkpoint.calls)):
                budget.cancelled_with_pending_read = True
            raise
        except (DomainError, ValidationError, TimeoutError) as exc:
            if response_only and isinstance(exc, LeaseLost):
                raise
            code = "recognition_timeout" if isinstance(exc, TimeoutError) else (
                exc.code if isinstance(exc, DomainError) and exc.code in RECOGNITION_ERROR_CODES else "recognition_artifact_unavailable")
            if context.checkpoint is not None:
                # A failed receipt write cannot turn a pending dispatch into
                # permission to resend it on the next upload.
                if any(call.state == "pending" for call in context.checkpoint.calls):
                    code = "provider_submit_uncertain"
                try:
                    await context.write(context.checkpoint, status="needs_review", error=code)
                except DomainError:
                    pass
            usage = operation_usage(context.checkpoint, now=self.clock()) if context.checkpoint else _zero()
            return RecognitionRunResultV1("needs_review", row.id, assembly,
                                          evidence_usage(assembly) if assembly is not None else
                                          RecognitionUsageV1(input_tokens=None, output_tokens=None, usage_complete=False),
                                          usage, tuple(context.row.artifact_refs or []), code)
        finally:
            try:
                try:
                    if heartbeat is not None:
                        await heartbeat.stop()
                finally:
                    try:
                        release = run_in_threadpool(self.repository.release_operation, row.id,
                                                    owner_id=authorized_owner_id, worker_id=worker,
                                                    lease_token=row.lease_token)
                        if heartbeat is None:
                            await asyncio.shield(release)
                        else:
                            release = asyncio.create_task(release)
                            waiter = asyncio.create_task(asyncio.wait(
                                {release}, timeout=_RENEWABLE_HEARTBEAT_SECONDS))
                            cancelled = False
                            try:
                                # Parent cleanup and the stop watcher can cancel
                                # us again. Finish bounded, token-fenced release
                                # before returning; never cancel it with the run.
                                while not waiter.done():
                                    try:
                                        await asyncio.shield(waiter)
                                    except asyncio.CancelledError:
                                        cancelled = True
                                if waiter.result()[0]:
                                    release.result()
                            finally:
                                heartbeat._discard(release)
                                if cancelled:
                                    raise asyncio.CancelledError
                    except DomainError:
                        pass
                    except Exception:
                        # A cleanup DB outage must not replace the original fencing,
                        # cancellation or saved result. The short lease still expires.
                        if heartbeat is None:
                            raise
            finally:
                # Include cancellation during error handling and cleanup, not
                # only the main try body. Remove only our own cancellation.
                if heartbeat is not None and heartbeat.cancelled_run:
                    heartbeat.cancelled_run = False
                    if asyncio.current_task().uncancel() == 0:
                        raise LeaseLost("Recognition lease renewal failed.") from None
