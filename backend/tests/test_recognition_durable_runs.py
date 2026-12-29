import asyncio
import json

import pytest

from backend.db import workflow_repository
from backend.domain.errors import RecognitionError
from backend.recognition.durable_records import (
    RecognitionRunCheckpointV1, authorize_dispatch, finish_dispatch, operation_usage,
)
from backend.recognition.models import RecognitionCandidateV1, RecognitionPolicyV1
from backend.services.recognition_runs import RecognitionRunService, OPERATION_TYPE
from backend.tests.test_recognition_v2_artifacts import setup


def runner(tmp_path, **kwargs):
    agent, request, data, results = setup(tmp_path, **kwargs)
    service = RecognitionRunService(store=results.store, capacity=agent.capacity)
    return service, request, data, agent.engine


async def run(service, request, data, engine):
    return await service.run(request, data, engine=engine, prompt_version="faithful-reader-v1",
                             authorized_owner_id=request.source.owner_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("stored,expected", [({}, 8192), ({"full_page_output_tokens": 8192}, 16384)])
async def test_existing_submission_page_recovery_keeps_its_pinned_limit(tmp_path, stored, expected):
    from backend.recognition.cache_identity import final_cache_identity
    from backend.services.question_source_batches import _longer_submission_read

    service, req, data, engine = runner(tmp_path, initial=["Q1. x = -2"])
    req = _longer_submission_read(req.model_copy(update={"purpose": "submissions"}))
    identity = final_cache_identity(req, capabilities=engine.capabilities, prompt_version="faithful-reader-v1",
                                    workflow_version=2)
    service.repository.create_operation(assignment_id=req.source.business_id, owner_id=req.source.owner_id,
        operation_type=OPERATION_TYPE, input_hash=identity.key, retry_existing=False,
        payload={"identity_key": identity.key, "binding": {"link": "assignment", "business_id": req.source.business_id}, **stored})
    first = await run(service, req, data, engine)
    assert first.status == "completed"
    assert (await run(service, req, data, engine)).operation_id == first.operation_id
    assert [unit.max_output_tokens for unit in engine.reads] == [expected]


@pytest.mark.asyncio
async def test_final_reuse_no_new_cost_and_content_free_checkpoint(tmp_path):
    service, request, data, engine = runner(tmp_path, initial=["literal 1 + 1 = 3"])
    first = await run(service, request, data, engine)
    assert first.status == "completed", first.safe_error_code
    assert first.current_usage.initial_calls == first.operation_usage.initial_calls == 1
    assert first.operation_usage.output_tokens == 2
    second = await run(service, request, None, engine)
    assert second.status == "already_done" and second.assembly == first.assembly
    assert second.current_usage.total_calls == second.current_usage.output_tokens == 0
    assert second.operation_usage.output_tokens == 2 and len(engine.reads) == 1
    row = workflow_repository.get_operation(first.operation_id, owner_id=request.source.owner_id)
    checkpoint = RecognitionRunCheckpointV1.model_validate(row.checkpoint)
    assert "1 + 1 = 3" not in checkpoint.model_dump_json() and "payload_b64" not in checkpoint.model_dump_json()
    assert checkpoint.calls[0].state == "stored" and checkpoint.final_artifact_id
    assert row.lease_token is None and row.status == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["pdf_evidence_busy", "recognition_timeout", "submission_time_limit_reached"])
async def test_missing_extent_preserves_local_cause_for_fresh_and_restored_run(tmp_path, monkeypatch, cause):
    from backend.services.recognition_local_evidence import RecognitionLocalEvidenceReader
    from backend.domain.errors import PdfEvidenceError
    service, request, data, engine = runner(tmp_path, pdf=True, pages=2)

    async def unreadable(*args, **kwargs):
        if cause == "pdf_evidence_busy":
            raise PdfEvidenceError(cause)
        raise RecognitionError(cause)

    monkeypatch.setattr(RecognitionLocalEvidenceReader, "read", unreadable)
    first = await run(service, request, data, engine)
    assert first.safe_error_code == cause
    assert first.assembly.safe_error_code == "source_extent_unavailable"
    assert first.assembly.raw.stop_codes == [cause]
    second = await run(service, request, None, engine)
    assert second.safe_error_code == cause
    assert second.assembly == first.assembly
    assert not engine.reads


@pytest.mark.asyncio
async def test_each_local_render_failure_is_scoped_and_other_pages_are_dispatched(tmp_path, monkeypatch):
    from backend.domain.errors import PdfEvidenceError
    from backend.services import recognition_local_evidence
    from backend.services.question_sources import recognition_page_diagnostics
    from backend.tools.pdf_evidence import PdfRenderRequest
    from pydantic import ValidationError

    service, req, data, engine = runner(tmp_path, pdf=True, pages=4, initial=["literal 1 + 1 = 3"])
    read = recognition_local_evidence.read_pdf_evidence
    errors = {1: "pdf_render_limit_exceeded", 3: "pdf_evidence_timeout"}
    rendered = []

    async def render(content, command, **kwargs):
        if isinstance(command, PdfRenderRequest):
            rendered.append(command.page_number)
            if command.page_number in errors:
                raise PdfEvidenceError(errors[command.page_number])
        return await read(content, command, **kwargs)

    monkeypatch.setattr(recognition_local_evidence, "read_pdf_evidence", render)
    first = await run(service, req, data, engine)
    again = await run(service, req, None, engine)
    assert rendered == [1, 2, 3, 4] and [r.page_number for r in engine.reads] == [2, 4]
    assert first.operation_usage.initial_calls == 2 and again.current_usage.total_calls == 0
    assert first.safe_error_code == again.safe_error_code == "question_source_incomplete"
    assert again.assembly == first.assembly
    assert recognition_page_diagnostics(again.assembly) == dict(
        total_pages=4, processed_pages=[2, 4], failed_pages=[1, 3], unprocessed_pages=[],
        page_errors=[dict(page=page, error_code=code, status_code=None) for page, code in errors.items()])
    batch = again.assembly.raw.read_batch
    for forged in ({2: "pdf_evidence_timeout"}, {1: "provider_auth_failed"}):
        with pytest.raises(ValidationError):
            type(batch).model_validate({**batch.model_dump(), "local_page_errors": forged})


@pytest.mark.asyncio
async def test_pending_before_provider_cancel_never_replays(tmp_path):
    service, request, data, engine = runner(tmp_path)
    entered = asyncio.Event()
    calls = 0

    async def blocked(_):
        nonlocal calls
        calls += 1
        entered.set()
        await asyncio.Event().wait()

    engine.recognize = blocked
    task = asyncio.create_task(run(service, request, data, engine))
    await asyncio.wait_for(entered.wait(), timeout=15)
    concurrent = await run(service, request, data, engine)
    assert concurrent.status == "already_running" and concurrent.operation_usage.initial_calls == 1
    assert concurrent.operation_usage.output_tokens is None
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    resumed = await run(service, request, data, engine)
    assert resumed.status == "needs_review" and resumed.safe_error_code == "provider_submit_uncertain"
    assert resumed.operation_usage.total_calls == 1 and resumed.operation_usage.input_tokens is None
    assert calls == 1
    again = await run(service, request, None, engine)
    assert again.status == "needs_review" and calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("acknowledge,retry_cancelled", [(False, False), (True, False), (True, True)])
async def test_pending_restart_requires_ack_and_never_replays_active_or_uncertain_retry(tmp_path, acknowledge, retry_cancelled):
    service, request, data, engine = runner(tmp_path)
    original_read = engine.recognize
    entered = asyncio.Event()
    calls = 0
    should_block = True

    async def controlled(unit):
        nonlocal calls
        calls += 1
        entered.set()
        if should_block:
            await asyncio.Event().wait()
        return await original_read(unit)

    engine.recognize = controlled
    initial = asyncio.create_task(run(service, request, data, engine))
    await asyncio.wait_for(entered.wait(), timeout=15)
    args = dict(engine=engine, prompt_version="faithful-reader-v1",
                authorized_owner_id=request.source.owner_id, retry_key="acknowledged-parent:1",
                acknowledge_pending_retry=acknowledge)
    assert (await service.run(request, data, **args)).status == "already_running"
    assert calls == 1  # Even acknowledgement cannot bypass an active lease.
    initial.cancel()
    with pytest.raises(asyncio.CancelledError):
        await initial

    should_block = retry_cancelled
    entered.clear()
    if retry_cancelled:
        retry = asyncio.create_task(service.run(request, data, **args))
        await asyncio.wait_for(entered.wait(), timeout=15)
        retry.cancel()
        with pytest.raises(asyncio.CancelledError):
            await retry
    result = await service.run(request, data, **args)
    assert result.status == ("completed" if acknowledge and not retry_cancelled else "needs_review")
    assert calls == (2 if acknowledge else 1)
    # Repeating the same acknowledged action never creates a third paid call.
    if not acknowledge:
        assert result.safe_error_code == "provider_submit_uncertain"
    else:
        again = await service.run(request, data, **args)
        assert again.status == ("needs_review" if retry_cancelled else "already_done")
        assert calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("finish,expected_limit", [("length", 16384), ("refused", 8192), ("already_read", None), ("still_truncated", 16384)])
async def test_acknowledged_interruption_recovers_settled_truncation_before_pending_page(
    tmp_path, finish, expected_limit,
):
    service, request, data, engine = runner(tmp_path, pdf=True, pages=3)
    request = request.model_copy(update={"purpose": "problems", "policy": RecognitionPolicyV1(
        force_visual=True, enable_repair=False, max_output_tokens=32768)})
    entered = asyncio.Event()
    reads = []

    async def read(unit):
        reads.append((unit.page_number, unit.max_output_tokens))
        if unit.page_number == 3 and not entered.is_set():
            entered.set()
            await asyncio.Event().wait()
        bad = unit.page_number == 2 and (not entered.is_set() or finish == "still_truncated")
        return RecognitionCandidateV1(kind="vision", provider_route_id="selected", input_tokens=10,
            status="empty" if bad else "ok", text="" if bad else f"Question {unit.page_number}. Find x.",
            output_tokens=unit.max_output_tokens if bad else 10,
            finish_reason=("refused" if finish == "refused" else "length") if bad else "stop")

    engine.recognize = read
    first = asyncio.create_task(run(service, request, data, engine))
    await asyncio.wait_for(entered.wait(), timeout=15)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    paused = await run(service, request, data, engine)
    assert paused.safe_error_code == "provider_submit_uncertain" and paused.assembly is None
    assert reads == [(1, 8192), (2, 8192), (3, 8192)]

    if finish == "already_read":
        # A separately settled read now exists at the ordinary cap.
        one_page = request.model_copy(update={"scope": "pages", "pages": [2]})
        await run(service, one_page, data, engine)  # Check the prior unsuccessful leaf before retry.
        independently_read = await service.run(one_page, data, engine=engine, prompt_version="faithful-reader-v1",
            authorized_owner_id=request.source.owner_id, retry_key="earlier-retry")
        assert independently_read.assembly.document.coverage.processed_pages == [2]

    before = len(reads)
    options = dict(engine=engine, prompt_version="faithful-reader-v1", authorized_owner_id=request.source.owner_id,
                   acknowledge_pending_retry=True, retry_key="teacher-confirmed:1")
    recovered = await service.run(request, data, **options)
    assert recovered.assembly.document.coverage.failed_pages == ([2] if finish == "still_truncated" else [])
    expected_reads = [(3, 8192)] if expected_limit is None else [(2, expected_limit), (3, 8192)]
    assert reads[before:] == expected_reads
    assert recovered.current_usage.initial_calls == len(expected_reads)
    again = await service.run(request, data, **options)
    assert again.operation_id == recovered.operation_id and again.current_usage.total_calls == 0
    assert reads[before:] == expected_reads


@pytest.mark.asyncio
async def test_confirmed_first_page_reused_after_local_interruption(tmp_path, monkeypatch):
    service, request, data, engine = runner(tmp_path, pdf=True, pages=2, initial=["literal 1 + 1 = 3"])
    from backend.services.recognition_runs import _GuardedCalls
    original = _GuardedCalls.before_dispatch
    count = 0

    async def stop_before_second(self, *args, **kwargs):
        nonlocal count
        count += 1
        if count == 2:
            raise asyncio.CancelledError
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(_GuardedCalls, "before_dispatch", stop_before_second)
    with pytest.raises(asyncio.CancelledError):
        await run(service, request, data, engine)
    assert len(engine.reads) == 1
    monkeypatch.setattr(_GuardedCalls, "before_dispatch", original)
    resumed = await run(service, request, data, engine)
    assert resumed.status == "completed", resumed.safe_error_code
    assert len(engine.reads) == 2
    assert resumed.operation_usage.initial_calls == 2 and resumed.current_usage.initial_calls == 1
    assert resumed.assembly.raw.read_batch.provenance[0].origin == "cache_hit"


@pytest.mark.asyncio
async def test_checkpoint_failure_prevents_provider(tmp_path, monkeypatch):
    service, request, data, engine = runner(tmp_path)
    original = workflow_repository.save_operation_checkpoint

    def fail_pending(*args, **kwargs):
        if kwargs["checkpoint"]["calls"]:
            raise RecognitionError("recognition_artifact_unavailable")
        return original(*args, **kwargs)

    monkeypatch.setattr(workflow_repository, "save_operation_checkpoint", fail_pending)
    result = await run(service, request, data, engine)
    assert result.status == "needs_review" and not engine.reads and not engine.repairs


@pytest.mark.asyncio
async def test_owner_mismatch_and_source_mismatch_never_dispatch(tmp_path):
    service, request, data, engine = runner(tmp_path)
    with pytest.raises(RecognitionError):
        await service.run(request, data, engine=engine, prompt_version="faithful-reader-v1", authorized_owner_id="other")
    with pytest.raises(RecognitionError):
        await run(service, request, b"changed", engine)
    assert not engine.reads


@pytest.mark.asyncio
async def test_failed_operation_is_not_reset(tmp_path):
    service, request, data, engine = runner(tmp_path)
    first = await run(service, request, data, engine)
    row = workflow_repository.get_operation(first.operation_id, owner_id=request.source.owner_id)
    same, created = workflow_repository.create_operation(
        assignment_id=request.source.business_id, owner_id=request.source.owner_id,
        operation_type=OPERATION_TYPE, input_hash=row.input_hash, retry_existing=False,
    )
    assert not created and same.attempt == row.attempt and same.checkpoint == row.checkpoint


@pytest.mark.asyncio
async def test_explicit_retry_reuses_successful_pages_without_replaying_on_refresh(tmp_path):
    service, request, data, engine = runner(tmp_path, pdf=True, pages=2, initial=[
        "literal 1 + 1 = 3", RecognitionError("provider_upstream_unavailable", submission_may_exist=True),
    ])
    first = await run(service, request, data, engine)
    assert first.status == "needs_review"
    assert first.safe_error_code == "provider_submit_uncertain"
    original = workflow_repository.get_operation(first.operation_id, owner_id=request.source.owner_id)
    original_checkpoint = original.checkpoint
    assert [call.page_number for call in engine.reads] == [1, 2]
    engine.initial[1] = "literal 1 + 1 = 3"
    assert (await run(service, request, data, engine)).status == "needs_review"
    assert len(engine.reads) == 2  # A refresh never authorizes another paid call.

    args = dict(engine=engine, prompt_version="faithful-reader-v1",
                authorized_owner_id=request.source.owner_id, retry_key="parent-retry:1")
    retried = await service.run(request, data, **args)
    assert retried.status == "completed", retried.safe_error_code
    assert retried.operation_id != first.operation_id
    assert [call.page_number for call in engine.reads] == [1, 2, 2]
    assert retried.assembly.raw.read_batch.provenance[0].origin == "cache_hit"
    assert (await service.run(request, data, **args)).status == "already_done"
    assert len(engine.reads) == 3
    preserved = workflow_repository.get_operation(first.operation_id, owner_id=request.source.owner_id)
    assert preserved.checkpoint == original_checkpoint and preserved.attempt == original.attempt
    with pytest.raises(RecognitionError):
        await service.run(request, data, **{**args, "authorized_owner_id": "other"})
    assert len(engine.reads) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("purpose,total_budget,retry_limit,finish", [
    ("submissions", 32768, 16384, "length"),
    ("submissions", 6000, 6000, "length"),
    ("problems", 32768, 16384, "length"),
    ("reference", 32768, 16384, "length"),
    ("reference", 6000, 6000, "length"),
    ("reference", 32768, 8192, "refused"),
])
async def test_explicit_retry_spends_more_only_on_a_truncated_visual_read(
    tmp_path, purpose, total_budget, retry_limit, finish,
):
    service, req, data, engine = runner(tmp_path, pdf=True, pages=2)
    req = req.model_copy(update={"purpose": purpose, "policy": RecognitionPolicyV1(
        force_visual=True, enable_repair=False, max_output_tokens=total_budget,
    )})

    async def read(unit):
        engine.reads.append(unit)
        failed_first_read = unit.page_number == 2 and len(engine.reads) == 2
        return RecognitionCandidateV1(kind="vision", provider_route_id="selected", input_tokens=10,
            status="empty" if failed_first_read else "ok", text="" if failed_first_read else f"Q{unit.page_number}. x = -2",
            output_tokens=unit.max_output_tokens - 4 if failed_first_read else 2, finish_reason=finish if failed_first_read else "stop")

    engine.recognize = read
    first = await run(service, req, data, engine)
    assert first.status == "needs_review"
    assert first.assembly.document.coverage.failed_pages == [2]
    first_limit, second_limit = min(8192, total_budget), min(8192, total_budget - 2)
    assert [unit.max_output_tokens for unit in engine.reads] == [first_limit, second_limit]
    assert (await run(service, req, data, engine)).operation_id == first.operation_id
    args = dict(engine=engine, prompt_version="faithful-reader-v1", authorized_owner_id=req.source.owner_id,
                retry_key="user-retry:1")
    retried = await service.run(req, data, **args)
    assert [(unit.page_number, unit.max_output_tokens) for unit in engine.reads] == [
        (1, first_limit), (2, second_limit), (2, retry_limit)]
    assert retried.assembly.raw.read_batch.provenance[0].origin == "cache_hit"
    assert retried.assembly.document.coverage.failed_pages == []
    assert (await service.run(req, data, **args)).operation_id == retried.operation_id
    assert len(engine.reads) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("fresh", [True, False])
async def test_locator_retry_uses_exact_receipt_after_later_sheet_and_page_reads(tmp_path, fresh):
    from backend.tests.test_recognition_agent import Engine
    service, req, data, _ = runner(tmp_path, pdf=True, pages=9)
    req = req.model_copy(update={"scope": "targets", "targets": ["Q1", "X9"], "page_hints": {"Q1": [1]}})
    engine = Engine()

    def response(unit):
        assert unit.targets == ["X9"]
        if len(engine.locates) == 1:
            return RecognitionCandidateV1(kind="vision", status="empty", provider_route_id="selected",
                                          input_tokens=8, output_tokens=4092, finish_reason="length")
        found = unit.images[0].page_numbers == [9] and len(engine.locates) == 4
        return engine.candidate(json.dumps({"locations": [{
            "target": "X9", "status": "candidate" if found else "not_visible",
            "pages": [9] if found else [], "evidence": "source" if found else ""}]}))

    engine.locations = response
    first = await run(service, req, data, engine)
    assert first.assembly.document.coverage.missing_targets == ["X9"]
    assert (await run(service, req, None, engine)).current_usage.total_calls == 0
    assert [u.page_number for u in engine.reads] == [1] and len(engine.locates) == 2
    opts = dict(engine=engine, prompt_version="faithful-reader-v1", authorized_owner_id=req.source.owner_id,
                retry_key="explicit:1", fresh_failed_retry=fresh)
    retried = await service.run(req, data, **opts)
    assert retried.safe_error_code is None and not retried.assembly.document.coverage.missing_targets
    assert retried.assembly.document.coverage.processed_pages == [1, 9]
    assert (await service.run(req, data, **opts)).current_usage.total_calls == 0
    assert [u.max_output_tokens for u in engine.locates] == [4096, 4096, 4096 if fresh else 16384, 4096]
    assert [u.page_number for u in engine.reads] == [1, 9]
    assert retried.assembly.raw.read_batch.provenance[0].origin == "cache_hit"


@pytest.mark.asyncio
@pytest.mark.parametrize("total_budget,retry_limit,first_invalid", [(32768, 16384, False), (12000, 7903, False), (32768, 16384, True)])
async def test_manual_retry_increases_only_the_exact_stored_truncated_locator(tmp_path, total_budget, retry_limit, first_invalid):
    from backend.tests.test_recognition_agent import Engine

    service, req, data, _ = runner(tmp_path, pdf=True, pages=9)
    req = req.model_copy(update={"scope": "targets", "targets": ["X9"],
                                 "policy": RecognitionPolicyV1(force_visual=True, max_output_tokens=total_budget)})
    engine = Engine()

    def response(unit):
        last_sheet = unit.images[0].page_numbers == [9]
        if first_invalid and len(engine.locates) == 1:
            return engine.candidate("invalid")
        if last_sheet and len(engine.locates) == 2:
            return RecognitionCandidateV1(kind="vision", status="empty", text="", provider_route_id="selected",
                                          input_tokens=8, output_tokens=4092, finish_reason="length")
        location = {"target": "X9", "status": "candidate" if last_sheet else "not_visible",
                    "pages": [9] if last_sheet else [], "evidence": "visible label" if last_sheet else ""}
        return engine.candidate(json.dumps({"locations": [location]}))

    engine.locations = response
    first = await run(service, req, data, engine)
    assert first.safe_error_code == ("question_source_incomplete" if first_invalid else "scan_response_truncated")
    await run(service, req, data, engine)  # Refresh cannot authorize another call.
    assert [unit.max_output_tokens for unit in engine.locates] == [4096, 4096]
    args = dict(engine=engine, prompt_version="faithful-reader-v1", authorized_owner_id=req.source.owner_id,
                retry_key="user-retry:1")
    retried = await service.run(req, data, **args)
    assert retried.safe_error_code is None
    # A not-visible result is not cacheable as positive location evidence.
    # Its new observation on manual retry still uses the ordinary limit.
    assert [(unit.images[0].page_numbers, unit.max_output_tokens) for unit in engine.locates] == [
        (list(range(1, 9)), 4096), ([9], 4096), (list(range(1, 9)), 4096), ([9], retry_limit)]
    assert len(engine.reads) == 1 and engine.reads[0].max_output_tokens == min(8192, total_budget - 2)
    restored = await service.run(req, data, **args)
    assert restored.operation_id == retried.operation_id
    assert restored.safe_error_code == retried.safe_error_code
    assert restored.status == ("already_done" if retried.status == "completed" else retried.status)
    assert len(engine.locates) == 4


def test_durable_budget_pending_unknown_duplicate_and_limits():
    from backend.tests.test_recognition_recheck import Engine
    caps = Engine().capabilities
    checkpoint = RecognitionRunCheckpointV1(operation_id="op", attempt=1, identity_key="a" * 64, started_at=100)
    policy = RecognitionPolicyV1(max_output_tokens=10)
    args = dict(kind="initial", identity_key="b" * 64, region_keys=("p1:r",), max_output_tokens=8,
                policy=policy, capabilities=caps, now=101)
    pending = authorize_dispatch(checkpoint, **args)
    assert checkpoint.calls == [] and operation_usage(pending, now=102).input_tokens is None
    with pytest.raises(RecognitionError) as exc:
        authorize_dispatch(pending, **{**args, "identity_key": "c" * 64})
    assert exc.value.code == "provider_submit_uncertain"
    done = finish_dispatch(pending, identity_key="b" * 64, artifact_id="file",
                           candidate=RecognitionCandidateV1(kind="vision", status="ok", text="raw", input_tokens=2, output_tokens=4),
                           submission_may_exist=False)
    assert operation_usage(done, now=102).output_tokens == 4
    with pytest.raises(RecognitionError) as exc:
        authorize_dispatch(done, **{**args, "identity_key": "c" * 64, "region_keys": ("p2:r",)})
    assert exc.value.code == "recognition_budget_exhausted"
    with pytest.raises(RecognitionError):
        authorize_dispatch(done, **{**args, "max_output_tokens": 2})
    with pytest.raises(RecognitionError):
        authorize_dispatch(checkpoint, **{**args, "now": 800})
    with pytest.raises(RecognitionError):
        operation_usage(done, now=float("nan"))

@pytest.mark.asyncio
@pytest.mark.parametrize("purpose", ["problems", "reference", "rubric", "test_cases"])
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("finish,token_budget,expected_calls", [
    ("length", 32768, 3), ("refused", 32768, 2), ("length", 9000, 2),
])
async def test_question_material_read_recovers_confirmed_truncation_once_and_preserves_other_pages(tmp_path, purpose, finish, token_budget, expected_calls, legacy):
    from backend.services.question_source_batches import read_with_truncation_recovery

    service, req, data, engine = runner(tmp_path, pdf=True, pages=2)
    req = req.model_copy(update={"purpose": purpose, "policy": RecognitionPolicyV1(force_visual=True, max_patches=0, max_output_tokens=token_budget)})

    default = 4096 if legacy else 8192
    if legacy:
        # This pending operation was created before full-page limits were
        # persisted. Its confirmed siblings must retain their original cache keys.
        from backend.recognition.cache_identity import final_cache_identity
        identity = final_cache_identity(req, capabilities=engine.capabilities, prompt_version="faithful-reader-v1", workflow_version=2)
        service.repository.create_operation(assignment_id=req.source.business_id, owner_id=req.source.owner_id,
            operation_type=OPERATION_TYPE, input_hash=identity.key, retry_existing=False,
            payload={"identity_key": identity.key, "binding": {"link": "assignment", "business_id": req.source.business_id}})

    async def read(unit):
        engine.reads.append(unit)
        bad = unit.page_number == 2 and unit.max_output_tokens == default
        return RecognitionCandidateV1(kind="vision", provider_route_id="selected", input_tokens=10,
            status="empty" if bad else "ok", text="" if bad else f"Q{unit.page_number}. x = -2",
            output_tokens=default - 4 if bad else 2, finish_reason=finish if bad else "stop")

    engine.recognize = read
    options = dict(engine=engine, prompt_version="faithful-reader-v1", authorized_owner_id=req.source.owner_id)
    result = await read_with_truncation_recovery(service, req, data, **options)
    assert len(engine.reads) == expected_calls
    if expected_calls == 3:
        assert [(x.page_number, x.max_output_tokens) for x in engine.reads] == [(1, default), (2, default), (2, default * 2)]
        assert result.assembly.document.coverage.failed_pages == []
        assert result.current_usage.output_tokens == default
        saved = await service.saved_page_extras([req], **options)
        assert saved["empty_recovery"] == 1
    again = await read_with_truncation_recovery(service, req, data, **options)
    assert len(engine.reads) == expected_calls
    assert again.current_usage.total_calls == 0


@pytest.mark.asyncio
async def test_manual_retry_recovers_truncation_from_this_attempt_only(tmp_path):
    from backend.services.question_source_batches import read_with_truncation_recovery

    service, req, data, engine = runner(tmp_path, pdf=True, pages=2)
    req = req.model_copy(update={"scope": "pages", "pages": [1, 2]})
    async def read(unit):
        engine.reads.append(unit)
        clipped = unit.page_number == 2 and unit.max_output_tokens == 8192
        return RecognitionCandidateV1(kind="vision", provider_route_id="selected", input_tokens=10,
            status="empty" if clipped else "ok", text="" if clipped else f"Q{unit.page_number}. x = -2",
            output_tokens=8188 if clipped else 2, finish_reason="length" if clipped else "stop")

    engine.recognize = read
    options = dict(engine=engine, prompt_version="faithful-reader-v1", authorized_owner_id=req.source.owner_id)
    before = await run(service, req, data, engine)
    assert before.assembly.document.coverage.failed_pages == [2]
    engine.reads.clear()
    retry_options = dict(options, retry_key="manual-attempt", fresh_failed_retry=True)
    retried = await read_with_truncation_recovery(service, req, data, **retry_options)
    assert retried.status == "completed"
    assert [(unit.page_number, unit.max_output_tokens) for unit in engine.reads] == [(2, 8192), (2, 16384)]
    assert retried.assembly.document.coverage.processed_pages == [1, 2]
    replay = await read_with_truncation_recovery(service, req, data, **retry_options)
    assert replay.operation_id == retried.operation_id and replay.current_usage.total_calls == 0
    assert len(engine.reads) == 2


@pytest.mark.asyncio
async def test_manual_retry_reads_again_with_unreadable_historical_checkpoint(tmp_path):
    from backend.db.session import session_scope
    from backend.recognition.cache_identity import final_cache_identity

    service, req, data, engine = runner(tmp_path, pdf=True, pages=2, initial=["First answer", "Second answer"])
    req = req.model_copy(update={"scope": "pages", "pages": [1, 2]})
    options = dict(engine=engine, prompt_version="faithful-reader-v1", authorized_owner_id=req.source.owner_id)
    identity = final_cache_identity(req, capabilities=engine.capabilities,
                                    prompt_version=options["prompt_version"], workflow_version=2)
    historical, _ = service.repository.create_operation(
        assignment_id=req.source.business_id, owner_id=req.source.owner_id, operation_type=OPERATION_TYPE,
        input_hash=identity.key, retry_existing=False,
    )
    with session_scope() as session:
        row = session.get(workflow_repository.WorkflowOperationRecord, historical.id)
        row.status = "needs_review"
        row.checkpoint = {"calls": "unreadable"}
    retried = await service.run(req, data, **options, retry_key="manual-attempt", fresh_failed_retry=True)
    assert retried.status == "completed"
    assert retried.operation_id != historical.id
    assert [unit.page_number for unit in engine.reads] == [1, 2]


@pytest.mark.asyncio
@pytest.mark.parametrize("total_budget,expected_calls", [(32768, 4), (24576, 2)])
async def test_two_truncated_regions_fit_recovery_without_raising_total(tmp_path, monkeypatch, total_budget, expected_calls):
    import io
    import pymupdf
    from PIL import Image
    from backend.services.question_source_batches import read_with_truncation_recovery


    with pymupdf.open() as pdf:
        page = pdf.new_page(width=400, height=640)
        for box in [(25, 20, 350, 260), (25, 290, 350, 330)]:
            buf = io.BytesIO()
            Image.new("RGB", (600, 80), color="#333333").save(buf, format="PNG")
            page.insert_image(box, stream=buf.getvalue(), keep_proportion=False)
        original = pdf.tobytes()
    monkeypatch.setattr("backend.tests.test_recognition_v2_artifacts.source_file",
                        lambda **_: (original, "application/pdf"))
    service, req, data, engine = runner(tmp_path, pdf=True)
    engine.capabilities = engine.capabilities.model_copy(update={"region_reads": True})
    req = req.model_copy(update={"scope": "pages", "pages": [1], "policy": RecognitionPolicyV1(
        version="printed-formula-panels-v2", max_patches=0, max_output_tokens=total_budget)})

    async def read(unit):
        engine.reads.append(unit)
        baseline = 8192 if unit.region.as_tuple() == (0, 0, 1, 1) else 4096
        clipped = unit.max_output_tokens <= baseline
        return RecognitionCandidateV1(kind="vision", provider_route_id="selected", input_tokens=10,
            status="empty" if clipped else "ok", text="" if clipped else "1.10. Order functions.",
            output_tokens=unit.max_output_tokens if clipped else 2, finish_reason="length" if clipped else "stop")

    engine.recognize = read
    opts = dict(engine=engine, prompt_version="faithful-reader-v1", authorized_owner_id=req.source.owner_id)
    result = await read_with_truncation_recovery(service, req, data, **opts)
    caps = [unit.max_output_tokens for unit in engine.reads]
    assert caps[:2] == [8192, 4096]
    assert len(caps) == expected_calls
    if expected_calls == 4:
        assert caps[2] > caps[0] and caps[3] > caps[1]
        assert sum(caps) <= total_budget
        assert result.assembly.document.coverage.processed_pages == [1]
        assert result.operation_usage.output_tokens == 12292
    else:
        assert result.assembly.document.coverage.failed_pages == [1]
        assert result.operation_usage.output_tokens == 12288
    restored = await read_with_truncation_recovery(service, req, data, **opts)
    assert len(engine.reads) == expected_calls and restored.current_usage.total_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('purpose', ['problems', 'submissions'])
@pytest.mark.parametrize('primary', ['[unclear] + 1 = 3', ''])
async def test_source_read_after_an_unconfirmed_recheck(tmp_path, purpose, primary):
    from backend.services.question_source_batches import read_with_truncation_recovery

    service, req, data, engine = runner(tmp_path, initial=[primary])
    req = req.model_copy(update={'purpose': purpose})
    engine.error = RecognitionError('provider_submit_uncertain', submission_may_exist=True)
    options = dict(engine=engine, prompt_version='faithful-reader-v1', authorized_owner_id=req.source.owner_id)
    result = await read_with_truncation_recovery(service, req, data, **options)
    operation = workflow_repository.get_operation(result.operation_id, owner_id=req.source.owner_id)
    assert operation.status == 'needs_review'
    calls = operation.checkpoint['calls']
    assert [(call['kind'], call['state']) for call in calls] == [
        ('initial', 'stored'), ('patch' if primary else 'empty_recovery', 'pending')]
    assert not result.operation_usage.usage_complete
    if not primary:
        assert result.safe_error_code == 'provider_submit_uncertain'
        return
    assert result.status == 'completed' and result.safe_error_code is None
    assert result.assembly.document.final_markdown == primary
    assert 'repair_submission_pending' in result.assembly.document.warning_codes
    for retry_key in (None, 'retry-another-failed-page'):
        retry = await read_with_truncation_recovery(service, req, data, retry_key=retry_key, **options)
        assert retry.operation_id == result.operation_id
        assert retry.status == 'already_done' and retry.current_usage.total_calls == 0
        assert retry.assembly.document == result.assembly.document
    assert len(engine.reads) == len(engine.repairs) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("effort, clipped, expected_recovered", [
    ("high", set(), set()),
    ("high", {1, 2, 3, 5}, {1, 2, 3, 5}),
    ("max", {1, 2, 5}, {1, 2, 5}),
])
async def test_teacher_multi_page_first_reads_and_independent_recovery(tmp_path, effort, clipped, expected_recovered):
    from types import SimpleNamespace
    from backend.tests.test_recognition_response_deadlines import new_runner
    from backend.services.question_source_batches import read_with_truncation_recovery

    service, req, data, engine = new_runner(tmp_path, pdf=True, pages=5)
    req = req.model_copy(update={"policy": req.policy.model_copy(update={"max_patches": 0})})
    engine.provider = SimpleNamespace(config=SimpleNamespace(reasoning_effort=effort))
    first = 16384 if effort == "max" else 8192
    calls = []

    async def respond(scope, unit):
        calls.append((unit.page_number, unit.max_output_tokens))
        bad = unit.page_number in clipped and unit.max_output_tokens == first
        return RecognitionCandidateV1(kind="vision", provider_route_id="selected", input_tokens=20,
            output_tokens=first if bad else 4010, status="empty" if bad else "ok",
            text="" if bad else f"Q{unit.page_number}. Verified text", finish_reason="length" if bad else "stop")

    engine.response = respond
    opts = dict(engine=engine, authorized_owner_id=req.source.owner_id, prompt_version="faithful-reader-v1")
    result = await read_with_truncation_recovery(service, req, data, **opts)
    assert result.status == "completed", (result.safe_error_code, calls)
    assert calls == [(n, first) for n in range(1, 6)] + [(n, first * 2) for n in sorted(expected_recovered)]
    assert result.assembly.document.coverage.processed_pages == [1, 2, 3, 4, 5]
    assert result.operation_usage.output_tokens == len(clipped) * first + 5 * 4010
    replay = await read_with_truncation_recovery(service, req, data, **opts)
    assert replay.current_usage.total_calls == 0 and replay.operation_id == result.operation_id


@pytest.mark.asyncio
@pytest.mark.parametrize("again_clipped", [False, True])
@pytest.mark.parametrize("policy_limit", [{"max_calls": 4}, {"max_output_tokens": 32760}])
async def test_teacher_partial_recovery_retains_page_evidence_and_reason(tmp_path, again_clipped, policy_limit):
    from backend.services.question_source_batches import read_with_truncation_recovery, teacher_output_diagnostics
    from backend.tests.test_recognition_response_deadlines import new_runner

    service, req, data, engine = new_runner(tmp_path, pdf=True, pages=3)
    # Only one larger read fits the remaining call or token allowance.
    req = req.model_copy(update={"policy": req.policy.model_copy(update={**policy_limit, "max_patches": 0})})
    calls = []

    async def respond(scope, unit):
        calls.append((unit.page_number, unit.max_output_tokens))
        bad = unit.page_number < 3 and (unit.max_output_tokens == 8192 or again_clipped)
        return RecognitionCandidateV1(kind="vision", provider_route_id="selected", input_tokens=5,
            output_tokens=unit.max_output_tokens - 10 if bad else 9, status="empty" if bad else "ok",
            text="" if bad else f"Q{unit.page_number}. Read completely", finish_reason="length" if bad else "stop")

    engine.response = respond
    opts = dict(engine=engine, authorized_owner_id=req.source.owner_id, prompt_version="faithful-reader-v1")
    for attempt in range(2):
        result = await read_with_truncation_recovery(service, req, data, **opts)
        assert calls == [(1, 8192), (2, 8192), (3, 8192), (1, 16384)]
        assert result.assembly.document.coverage.processed_pages == ([3] if again_clipped else [1, 3])
        code, errors = teacher_output_diagnostics(result)
        assert code == "teacher_page_output_truncated"
        assert {e["page"]: e["error_code"] for e in errors} == {
            **({1: "teacher_page_output_truncated"} if again_clipped else {}), 2: "teacher_page_recovery_budget_exhausted"}
        from backend.progress.recognition_activity import public_progress
        projected = public_progress({"recognition_failure": {"failed_pages": result.assembly.document.coverage.failed_pages,
                                                             "page_diagnostics": {"page_errors": errors}}})
        assert public_progress(projected)["recognition_failure"]["recovery_budget_pages"] == [2]
        assert result.current_usage.total_calls == (4 if attempt == 0 else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("last_clipped", [False, True])
async def test_legacy_batch_with_reduced_last_page_cap_recovers_without_rereading_siblings(tmp_path, last_clipped):
    from backend.recognition.cache_identity import final_cache_identity
    from backend.services.question_source_batches import read_with_truncation_recovery
    from backend.tests.test_recognition_response_deadlines import new_runner

    service, req, data, engine = new_runner(tmp_path, pdf=True, pages=5)
    req = req.model_copy(update={"policy": req.policy.model_copy(update={"max_patches": 0})})
    opts = dict(engine=engine, authorized_owner_id=req.source.owner_id, prompt_version="faithful-reader-v1")
    identity = final_cache_identity(req, capabilities=engine.capabilities, prompt_version=opts["prompt_version"],
                                    workflow_version=2)
    service.repository.create_operation(assignment_id=req.source.business_id, owner_id=req.source.owner_id,
        operation_type=OPERATION_TYPE, input_hash=identity.key, retry_existing=False,
        payload={"identity_key": identity.key, "full_page_read_limit": 8192,
                 "binding": {"link": "assignment", "business_id": req.source.business_id}})
    calls = []

    async def respond(scope, unit):
        calls.append((unit.page_number, unit.max_output_tokens))
        clipped = (unit.page_number, unit.max_output_tokens) == (1, 8192) or (
            last_clipped and (unit.page_number, unit.max_output_tokens) == (5, 3576))
        output = unit.max_output_tokens if clipped else min(7000, unit.max_output_tokens)
        return RecognitionCandidateV1(kind="vision", provider_route_id="selected", input_tokens=5,
            output_tokens=output, status="empty" if clipped else "ok", text="" if clipped else f"Q{unit.page_number}. Text",
            finish_reason="length" if clipped else "stop")

    engine.response = respond
    before = await service.run(req, data, **opts)
    assert before.operation_usage.output_tokens == 32768
    assert calls[-1] == (5, 3576)
    result = await read_with_truncation_recovery(service, req, data, **opts)
    assert calls[5:] == [(1, 16384)] + ([(5, 8192)] if last_clipped else [])
    assert result.assembly.document.coverage.processed_pages == [1, 2, 3, 4, 5]
    assert result.current_usage.total_calls == 1 + int(last_clipped)


@pytest.mark.asyncio
async def test_confirmed_truncation_at_model_ceiling_has_no_second_charge(tmp_path):
    from backend.services.question_source_batches import read_with_truncation_recovery, teacher_output_diagnostics
    from backend.tests.test_recognition_response_deadlines import new_runner
    service, req, data, engine = new_runner(tmp_path)
    engine.page_output_ceiling = 4096

    async def respond(scope, unit):
        assert unit.max_output_tokens == 4096
        return RecognitionCandidateV1(kind="vision", provider_route_id="selected", status="empty", input_tokens=25,
                                      output_tokens=4096, finish_reason="length")

    engine.response = respond
    result = await read_with_truncation_recovery(service, req, data, engine=engine,
                authorized_owner_id=req.source.owner_id, prompt_version="faithful-reader-v1")
    assert result.status == "needs_review" and teacher_output_diagnostics(result)[0] == "teacher_page_output_truncated"
    assert engine.sends == [("recognize", 1)]


@pytest.mark.asyncio
async def test_teacher_truncation_followed_by_uncertain_send_stops_recovery(tmp_path):
    from backend.services.question_source_batches import read_with_truncation_recovery
    from backend.tests.test_recognition_response_deadlines import new_runner
    service, req, data, engine = new_runner(tmp_path, pdf=True, pages=2)

    async def respond(scope, unit):
        if unit.page_number == 2:
            raise RecognitionError("provider_submit_uncertain", submission_may_exist=True)
        return RecognitionCandidateV1(kind="vision", provider_route_id="selected", status="empty",
                                      input_tokens=15, output_tokens=unit.max_output_tokens, finish_reason="length")

    engine.response = respond
    opts = dict(engine=engine, prompt_version="faithful-reader-v1", authorized_owner_id=req.source.owner_id)
    for _ in range(2):
        result = await read_with_truncation_recovery(service, req, data, **opts)
        assert result.safe_error_code == "provider_submit_uncertain"
        assert engine.sends == [("recognize", 1), ("recognize", 2)]


@pytest.mark.asyncio
@pytest.mark.parametrize("repair_succeeds,persistent", [(True, False), (False, False), (True, True)])
async def test_render_failure_does_not_cancel_another_pages_confirmed_truncation_retry(tmp_path, monkeypatch, repair_succeeds, persistent):
    from backend.domain.errors import PdfEvidenceError
    from backend.services import recognition_local_evidence
    from backend.services.recognition_runs import page_read_errors
    from backend.services.question_source_batches import read_with_truncation_recovery, teacher_output_diagnostics
    from backend.tests.test_recognition_response_deadlines import new_runner
    from backend.tools.pdf_evidence import PdfRenderRequest

    service, req, data, engine = new_runner(tmp_path, pdf=True, pages=3)
    req = req.model_copy(update={"policy": req.policy.model_copy(update={"max_patches": 0})})
    read = recognition_local_evidence.read_pdf_evidence
    failed = False

    async def render(content, command, **kwargs):
        nonlocal failed
        if isinstance(command, PdfRenderRequest) and command.page_number == 2 and (persistent or not failed):
            failed = True
            raise PdfEvidenceError("pdf_evidence_timeout")
        return await read(content, command, **kwargs)

    async def respond(scope, unit):
        clipped = unit.page_number == 1 and (unit.max_output_tokens == 8192 or not repair_succeeds)
        return RecognitionCandidateV1(kind="vision", provider_route_id="selected", input_tokens=15,
            status="empty" if clipped else "ok", text="" if clipped else "Q1. Complete",
            output_tokens=unit.max_output_tokens if clipped else 25, finish_reason="length" if clipped else "stop")

    engine.response = respond
    monkeypatch.setattr(recognition_local_evidence, "read_pdf_evidence", render)
    for _ in range(2):
        result = await read_with_truncation_recovery(service, req, data, engine=engine,
            authorized_owner_id=req.source.owner_id, prompt_version="faithful-reader-v1")
        assert engine.sends == [("recognize", 1), ("recognize", 3), ("recognize", 1)]
        assert result.assembly.document.coverage.processed_pages == ([1, 3] if repair_succeeds else [3])
        assert result.safe_error_code == ("pdf_evidence_timeout" if repair_succeeds else "question_source_incomplete")
        rows = page_read_errors(result.assembly) + teacher_output_diagnostics(result)[1]
        assert len(rows) == len(result.assembly.document.coverage.failed_pages)
        assert {row["page"]: row["error_code"] for row in rows} == {
            2: "pdf_evidence_timeout", **({} if repair_succeeds else {1: "teacher_page_output_truncated"})}


@pytest.mark.asyncio
async def test_teacher_recovers_settled_truncation_alongside_a_refused_page(tmp_path):
    from backend.services.question_source_batches import read_with_truncation_recovery
    from backend.tests.test_recognition_response_deadlines import new_runner
    service, req, data, engine = new_runner(tmp_path, pdf=True, pages=2)
    async def respond(scope, unit):
        refusal = unit.page_number == 2
        clipped = not refusal and unit.max_output_tokens == 8192
        return RecognitionCandidateV1(kind="vision", provider_route_id="selected", input_tokens=15,
            status="empty" if clipped or refusal else "ok", text="" if clipped or refusal else "Q1. Complete",
            output_tokens=8192 if clipped else 25, finish_reason="refused" if refusal else "length" if clipped else "stop")
    engine.response = respond
    result = await read_with_truncation_recovery(service, req, data, engine=engine,
                  authorized_owner_id=req.source.owner_id, prompt_version="faithful-reader-v1")
    assert engine.sends == [("recognize", 1), ("recognize", 2), ("recognize", 1)]
    assert result.assembly.document.coverage.processed_pages == [1]
    assert result.assembly.document.coverage.failed_pages == [2]
    assert result.safe_error_code == "provider_content_blocked"
    assert result.deferred_page_errors == ((2, "provider_content_blocked"),)


@pytest.mark.asyncio
async def test_two_column_target_keeps_consistent_page_evidence(tmp_path, monkeypatch):
    import pymupdf
    from backend.tests import test_recognition_v2_artifacts
    from backend.tests.test_recognition_agent import Engine

    with pymupdf.open() as book:
        page = book.new_page()
        for y in (40, 60):
            page.insert_text((30, y), "1. Show that x > 0")
            page.insert_text((340, y), "2. Show that x < 1")
        pdf = book.tobytes()
    monkeypatch.setattr(test_recognition_v2_artifacts, "source_file", lambda **kw: (pdf, "application/pdf"))
    service, request, data, _ = runner(tmp_path, pdf=True)
    request = request.model_copy(update=dict(scope="targets", targets=["1"], page_hints={"1": [1]}))
    result = await run(service, request, data, Engine())
    assert result.safe_error_code is None
