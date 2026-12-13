import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.domain.errors import PdfEvidenceError, RecognitionError
from backend.progress.tracker import ProgressReporter
from backend.recognition.models import RecognitionUsageV1
from backend.services import question_sources
from backend.services.question_source_batches import read_question_pdf_batches
from backend.services.stage_provider_routing import StageProviderRoute
from backend.tests.test_recognition_agent import pdf, request
from backend.tests.test_recognition_v2_artifacts import setup
from backend.tools.pdf_evidence import PdfRenderRequest


@pytest.mark.asyncio
@pytest.mark.parametrize("incremental", [True, False])
async def test_local_index_error_on_page_two_does_not_stop_other_pages(tmp_path, monkeypatch, incremental):
    from backend.services import recognition_local_evidence, recognition_runs
    from backend.tests.test_recognition_response_deadlines import AdmittedEngine
    from backend.tools.pdf_evidence import PdfIndexRequest

    agent, req, data, results = setup(tmp_path, pdf=True, pages=3, initial=["[unclear] + 1 = 3"] * 3)
    service = recognition_runs.RecognitionRunService(store=results.store, capacity=agent.capacity)
    read = recognition_local_evidence.read_pdf_evidence
    indexed = []

    async def fail_second(content, command, **kwargs):
        if isinstance(command, PdfIndexRequest):
            indexed.append((command.start_page, command.window_pages))
            if command.start_page <= 2 < command.start_page + command.window_pages:
                raise PdfEvidenceError("pdf_evidence_timeout")
        return await read(content, command, **kwargs)

    monkeypatch.setattr(recognition_local_evidence, "read_pdf_evidence", fail_second)
    engine = AdmittedEngine(agent.engine)
    options = dict(service=service, request=req, content=data, engine=engine, total_pages=3,
                   reporter=ProgressReporter("local-index"), binding=results.binding,
                   allow_partial=True, on_pages=AsyncMock() if incremental else None)
    for _ in range(2):
        _, summary = await read_question_pdf_batches(**options)
        assert summary["coverage"]["processed_pages"] == [1, 3]
        assert summary["coverage"]["failed_pages"] == [2]
        assert summary["page_diagnostics"]["page_errors"] == [
            dict(page=2, error_code="pdf_evidence_timeout", status_code=None)]
        assert sorted(r.page_number for r in agent.engine.reads) == [1, 3]
        assert sorted(engine.sends) == [("recognize", 1), ("recognize", 3), ("repair", 1), ("repair", 3)]
    assert (1, 3) in indexed and (2, 1) in indexed


@pytest.mark.asyncio
async def test_invalid_page_checkpoint_does_not_stop_unsent_siblings_or_grant_extra_calls(tmp_path):
    from backend.db.session import session_scope
    from backend.db.workflow_repository import WorkflowOperationRecord
    from backend.tests.test_recognition_response_deadlines import new_runner
    from backend.skills.recognition_reader import PROMPT_VERSION

    service, req, data, engine = new_runner(tmp_path, pdf=True, pages=3, initial=["[unclear] + 1 = 3"] * 4)
    page = req.model_copy(update={"scope": "pages", "pages": [2]})
    first = await service.run(page, data, engine=engine, prompt_version=PROMPT_VERSION,
                              authorized_owner_id=req.source.owner_id)
    assert engine.sends == [("recognize", 2), ("repair", 2)]
    with session_scope() as session:
        row = session.get(WorkflowOperationRecord, first.operation_id)
        row.checkpoint = {**row.checkpoint, "calls": ["unreadable"]}
    engine.sends.clear()
    opts = dict(service=service, request=req, content=data, engine=engine, total_pages=3,
                reporter=ProgressReporter("bad-checkpoint"), allow_partial=True, on_pages=AsyncMock())
    for _ in range(2):
        _, summary = await read_question_pdf_batches(**opts)
        assert sorted(engine.sends) == [("recognize", 1), ("recognize", 3)]
        assert summary["coverage"]["processed_pages"] == [1, 3]
        assert summary["page_diagnostics"]["page_errors"] == [
            dict(page=2, error_code="recognition_artifact_invalid", status_code=None)]


@pytest.mark.asyncio
@pytest.mark.parametrize("incremental", [True, False])
async def test_fresh_retry_rebuilds_invalid_local_evidence_from_the_verified_pdf(tmp_path, incremental):
    from backend.db import file_repository
    from backend.tests.test_recognition_response_deadlines import new_runner

    service, req, data, engine = new_runner(tmp_path, pdf=True, initial=["[unclear] + 1 = 3"])
    page = req.model_copy(update={"scope": "pages", "pages": [1]})
    owner = req.source.owner_id
    await service.inspect_page_window(page, data, engine=engine, authorized_owner_id=owner)
    index = file_repository.find_latest_assignment_file(owner_id=owner, assignment_id=req.source.business_id,
        kind="recognition_artifact_v1", original_name_prefix="ocr-v2-native-")
    service.store.storage.save(index.storage_key, b"corrupt")
    options = dict(service=service, request=req, content=data, engine=engine, total_pages=1,
                   reporter=ProgressReporter("rebuild-index"), on_pages=AsyncMock() if incremental else None)
    with pytest.raises(RecognitionError, match="recognition_artifact_invalid"):
        await read_question_pdf_batches(**options)
    assert not engine.sends
    for _ in range(2):
        _, summary = await read_question_pdf_batches(**options, retry_key="new-attempt", fresh_failed_retry=True)
        assert summary["coverage"]["processed_pages"] == [1]
        assert engine.sends == [("recognize", 1), ("repair", 1)]


@pytest.mark.asyncio
async def test_full_teacher_window_retry_actually_dispatches_all_gaps_once(tmp_path):
    from backend.tests.test_recognition_response_deadlines import new_runner

    service, req, data, engine = new_runner(tmp_path, pdf=True, pages=12, initial=["[unclear] + 1 = 3"])
    opts = dict(service=service, request=req, content=data, engine=engine, total_pages=12,
                reporter=ProgressReporter("full-window-retry"), on_pages=AsyncMock(),
                retry_key="fresh-window", fresh_failed_retry=True)
    for _ in range(2):
        _, summary = await read_question_pdf_batches(**opts)
        assert summary["coverage"]["processed_pages"] == list(range(1, 13))
        assert sorted(n for kind, n in engine.sends if kind == "recognize") == list(range(1, 13))
        repairs = [n for kind, n in engine.sends if kind == "repair"]
        assert len(set(repairs)) == len(repairs) == req.policy.max_patches
        assert set(repairs) <= set(range(1, 13))


@pytest.mark.asyncio
async def test_index_ownership_failure_stops_before_any_dispatch():
    service = SimpleNamespace(run=AsyncMock(),
        inspect_page_window=AsyncMock(side_effect=RecognitionError("recognition_source_mismatch")))
    with pytest.raises(RecognitionError, match="recognition_source_mismatch"):
        await read_question_pdf_batches(service=service, request=request(b"pdf"), content=b"pdf",
            engine=SimpleNamespace(), total_pages=3, reporter=ProgressReporter("mismatch"), on_pages=AsyncMock())
    service.run.assert_not_awaited()
    service.inspect_page_window.assert_awaited_once()


@pytest.mark.asyncio
async def test_local_render_failure_records_the_page_before_model_dispatch(tmp_path, monkeypatch):
    from backend.services import recognition_local_evidence, recognition_runs

    agent, req, data, results = setup(tmp_path, pdf=True)
    service = recognition_runs.RecognitionRunService(store=results.store, capacity=agent.capacity)
    read = recognition_local_evidence.read_pdf_evidence

    async def fail_render(content, command, **kwargs):
        if isinstance(command, PdfRenderRequest):
            raise PdfEvidenceError("pdf_render_limit_exceeded")
        return await read(content, command, **kwargs)

    monkeypatch.setattr(recognition_local_evidence, "read_pdf_evidence", fail_render)
    with pytest.raises(RecognitionError, match="pdf_render_limit_exceeded") as caught:
        await read_question_pdf_batches(
            service=service, request=req, content=data, engine=agent.engine, total_pages=1,
            reporter=ProgressReporter("local-render"), binding=results.binding,
            allow_partial=True, on_pages=AsyncMock(),
        )
    assert agent.engine.reads == []
    assert caught.value.details["page_diagnostics"] == {
        "total_pages": 1, "processed_pages": [], "failed_pages": [1], "unprocessed_pages": [],
        "page_errors": [dict(page=1, error_code="pdf_render_limit_exceeded", status_code=None)],
    }


@pytest.mark.asyncio
async def test_stopped_parallel_pages_restart_without_stale_lease_or_replaying_success(tmp_path, monkeypatch):
    from backend.db import workflow_repository
    from backend.llm.request_timeouts import current_response_scope
    from backend.services import recognition_runs
    from backend.services.recognition_timeouts import SOURCE_TIMEOUT_PROFILE

    agent, req, data, results = setup(tmp_path, pdf=True, pages=2, initial=["literal 1 + 1 = 3"])
    service = recognition_runs.RecognitionRunService(store=results.store, capacity=agent.capacity)
    saved, pending, stopping, proceed = (asyncio.Event() for _ in range(4))
    original_read = agent.engine.recognize
    original_stop = recognition_runs._RecognitionLeaseHeartbeat.stop
    calls = []
    block = True
    stopped_rows = []

    async def read(unit):
        async def send():
            calls.append(unit.page_number)
            if unit.page_number == 2 and block:
                pending.set()
                await asyncio.Event().wait()
            return await original_read(unit)
        return await current_response_scope().run_response(send)

    async def stop(self):
        await original_stop(self)
        if self.context.checkpoint.final_artifact_id is None:
            stopped_rows.append(self.row)
            stopping.set()
            await proceed.wait()

    async def on_pages(pages):
        if any(page["page_number"] == 1 for page in pages):
            saved.set()

    agent.engine.recognize = read
    monkeypatch.setattr(recognition_runs._RecognitionLeaseHeartbeat, "stop", stop)
    args = dict(service=service, request=req, content=data, engine=agent.engine,
        total_pages=2, reporter=ProgressReporter("stop-restart"), on_pages=on_pages,
        allow_partial=True, timeout_profile=SOURCE_TIMEOUT_PROFILE)
    task = asyncio.create_task(read_question_pdf_batches(**args))
    try:
        await asyncio.wait_for(asyncio.gather(saved.wait(), pending.wait()), 10)
        task.cancel()
        await asyncio.wait_for(stopping.wait(), 10)
        task.cancel()  # Repeated cancellation propagates through the real page gather.
        await asyncio.sleep(0)
        proceed.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 10)
        assert stopped_rows
        for row in stopped_rows:
            assert workflow_repository.get_operation(row.id, owner_id=req.source.owner_id).lease_token is None
        _, uncertain = await read_question_pdf_batches(**args)
        assert uncertain["error_code"] == "provider_submit_uncertain"
        assert uncertain["coverage"]["processed_pages"] == [1]
        assert sorted(calls) == [1, 2]

        block = False
        retry_args = dict(**args, retry_key="acknowledged-restart:1", acknowledge_pending_retry=True)
        _, restarted = await read_question_pdf_batches(**retry_args)
        assert restarted["status"] == "completed"
        assert restarted["coverage"]["processed_pages"] == [1, 2]
        assert calls.count(1) == 1 and calls.count(2) == 2
        _, reused = await read_question_pdf_batches(**retry_args)
        assert reused["status"] == "already_done" and len(calls) == 3
    finally:
        proceed.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_native_pdf_with_selected_model_keeps_one_window_and_indexes_pages_once(tmp_path, monkeypatch):
    import hashlib
    from backend.db import file_repository
    from backend.recognition.models import RecognitionPolicyV1
    from backend.services import recognition_local_evidence as local
    from backend.services.recognition_runs import RecognitionRunService
    from backend.tools.pdf_evidence import PdfIndexRequest

    agent, original, _, results = setup(tmp_path)
    data = pdf([f"Question {n}. Explain the independent statement in words." for n in range(1, 13)])
    stored = file_repository.save_file(storage=results.store.storage, owner_id=original.source.owner_id,
        assignment_id=original.source.business_id, kind="problem_source", original_name="native.pdf",
        content=data, content_type="application/pdf")
    req = original.model_copy(update={"source": original.source.model_copy(update={
        "stored_file_id": stored.id, "content_type": "application/pdf", "input_sha256": hashlib.sha256(data).hexdigest()}),
        "policy": RecognitionPolicyV1()})
    service = RecognitionRunService(store=results.store, capacity=agent.capacity)
    indexed = []
    original_read = local.read_pdf_evidence
    async def observed(content, command, **kwargs):
        result = await original_read(content, command, **kwargs)
        if isinstance(command, PdfIndexRequest):
            indexed.extend(page.page_number for page in result.pages)
        return result
    monkeypatch.setattr(local, "read_pdf_evidence", observed)
    saved = []
    async def on_pages(pages):
        saved.extend(pages)
    _, summary = await read_question_pdf_batches(service=service, request=req, content=data,
        engine=agent.engine, total_pages=12, reporter=ProgressReporter("native-window"), on_pages=on_pages)
    assert indexed == list(range(1, 13))
    assert len(summary["operation_ids"]) == 1
    assert len(saved) == 12 and not agent.engine.reads


@pytest.mark.asyncio
async def test_real_saved_page_runs_cap_rechecks_and_reuse_without_new_calls(tmp_path):
    from backend.services.recognition_runs import RecognitionRunService

    agent, req, data, results = setup(tmp_path, pdf=True, pages=6, initial=["[unclear] + 1 = 3"] * 6)
    from backend.tests.test_recognition_response_deadlines import AdmittedEngine
    engine = AdmittedEngine(agent.engine)
    service = RecognitionRunService(store=results.store, capacity=agent.capacity)
    async def on_pages(pages):
        pass
    args = dict(service=service, request=req, content=data, engine=engine,
        total_pages=6, reporter=ProgressReporter("actual-window"), on_pages=on_pages, allow_partial=True)
    _, first = await read_question_pdf_batches(**args)
    assert len(agent.engine.reads) == 6 and len(agent.engine.repairs) == 4
    _, second = await read_question_pdf_batches(**args)
    assert len(agent.engine.reads) == 6 and len(agent.engine.repairs) == 4
    assert sorted(second["operation_ids"]) == sorted(first["operation_ids"])
    assert second["usage"]["initial_calls"] == 0 and second["usage"]["patch_calls"] == 0


@pytest.mark.asyncio
async def test_real_200_page_pdf_covers_every_page_and_reuses_saved_batches(tmp_path, monkeypatch):
    from backend.db import file_repository

    _agent, original, _data, results = setup(tmp_path)
    # Plain-text native evidence needs no OCR. Exercise the actual PDF worker,
    # authorization, operation IDs, artifacts and resume path for all 200 pages.
    data = pdf([f"Exercise {page}. Explain the stated property in words." for page in range(1, 201)])
    stored = file_repository.save_file(
        storage=results.store.storage, owner_id=original.source.owner_id,
        assignment_id=original.source.business_id, kind="problem_source",
        original_name="200-pages.pdf", content=data, content_type="application/pdf",
    )
    monkeypatch.setattr(question_sources, "get_storage", lambda: results.store.storage)
    args = dict(owner_id=original.source.owner_id, task_id=original.source.business_id, content=data,
                filename=stored.original_name, stored_file_id=stored.id, registry=None,
                route=StageProviderRoute(route_id="no-model-needed", kind="llm", provider=None))
    first = await question_sources.read_question_source(**args)
    second = await question_sources.read_question_source(**args)
    assert first.text == second.text
    assert "Exercise 1." in first.text and "Exercise 100." in first.text and "Exercise 200." in first.text
    assert first.recognition["coverage"]["processed_pages"] == list(range(1, 201))
    assert first.recognition["coverage"]["scope"] == "document"
    assert not first.recognition["coverage"]["unprocessed_pages"]
    assert len(first.recognition["operation_ids"]) == 17
    assert second.recognition["operation_ids"] == first.recognition["operation_ids"]
    assert second.recognition["status"] == "already_done"
    assert second.recognition["usage"]["initial_calls"] == 0
    selected = await question_sources.read_question_source(**args, options={"pages": [100, 200]})
    assert selected.recognition["coverage"]["scope"] == "pages"
    assert selected.recognition["coverage"]["processed_pages"] == [100, 200]
    assert "Exercise 100." in selected.text and "Exercise 200." in selected.text
    assert "Exercise 1." not in selected.text


def fake_result(pages, *, deferred=(), error=None):
    processed = [page for page in pages if page not in deferred]
    document = SimpleNamespace(
        pages=[SimpleNamespace(page_number=page, spans=[SimpleNamespace(final_text=f"Question {page}")]) for page in processed],
        coverage=SimpleNamespace(processed_pages=processed, unprocessed_pages=list(deferred), failed_pages=[]),
        confidence="high", confidence_reasons=[], warning_codes=[],
    )
    return SimpleNamespace(status="completed", operation_id=f"op-{pages}",
                           assembly=SimpleNamespace(document=document, raw=SimpleNamespace(read_batch=SimpleNamespace(
                               plan=SimpleNamespace(decisions=[SimpleNamespace(page_number=p, action="deferred") for p in deferred])))),
                           safe_error_code=error,
                           artifact_ids=[f"artifact-{pages}"], current_usage=RecognitionUsageV1(),
                           operation_usage=RecognitionUsageV1())


@pytest.mark.asyncio
@pytest.mark.parametrize("purpose", ["reference", "rubric", "test_cases", "submissions"])
async def test_non_question_pdf_sources_enumerate_every_page_and_emit_saved_pages(tmp_path, monkeypatch, purpose):
    from backend.db import file_repository

    _agent, original, _data, results = setup(tmp_path)
    data = pdf([f"Material page {page}. Describe the independent source." for page in range(1, 26)])
    stored = file_repository.save_file(storage=results.store.storage, owner_id=original.source.owner_id,
        assignment_id=original.source.business_id, kind="problem_source", original_name=f"{purpose}.pdf",
        content=data, content_type="application/pdf")
    monkeypatch.setattr(question_sources, "get_storage", lambda: results.store.storage)
    emitted = []
    async def on_pages(pages):
        emitted.extend(pages)
    read = await question_sources.read_question_source(owner_id=original.source.owner_id,
        task_id=original.source.business_id, content=data, filename=stored.original_name,
        stored_file_id=stored.id, registry=None, purpose=purpose, on_pages=on_pages,
        route=StageProviderRoute(route_id="no-model-needed", kind="llm", provider=None))
    assert read.recognition["coverage"]["processed_pages"] == list(range(1, 26))
    assert len(read.recognition["operation_ids"]) == 3
    assert [page["page_number"] for page in emitted] == list(range(1, 26))
    assert "Material page 25." in emitted[-1]["text"]


@pytest.mark.asyncio
async def test_confirmed_submission_truncation_uses_one_larger_read_and_reuses_both_pages(tmp_path):
    from backend.recognition.models import RecognitionCandidateV1
    from backend.services.recognition_runs import RecognitionRunService
    from backend.tests.test_recognition_response_deadlines import AdmittedEngine

    agent, req, data, results = setup(tmp_path, pdf=True, pages=2)
    req = req.model_copy(update={"purpose": "submissions"})
    calls = []

    async def recognize(unit):
        calls.append((unit.page_number, unit.max_output_tokens))
        clipped = unit.page_number == 2 and unit.max_output_tokens < 27_000
        return RecognitionCandidateV1(
            kind="vision", provider_route_id="selected", input_tokens=10,
            status="empty" if clipped else "ok", text="" if clipped else f"Q{unit.page_number}. x = -2",
            output_tokens=unit.max_output_tokens if clipped else 10, finish_reason="length" if clipped else "stop",
        )

    agent.engine.recognize = recognize
    options = dict(service=RecognitionRunService(store=results.store, capacity=agent.capacity),
                   request=req, content=data, engine=AdmittedEngine(agent.engine), total_pages=2,
                   reporter=ProgressReporter("truncated-scan"), on_pages=AsyncMock(), allow_partial=True)
    for _ in range(2):
        _, summary = await read_question_pdf_batches(**options)
        assert sorted(calls) == [(1, 8192), (2, 8192), (2, 32768)]
        assert summary["coverage"]["processed_pages"] == [1, 2]


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery", ["success", "still_truncated", "uncertain", "exhausted", "resume"])
async def test_submission_truncation_rereads_only_the_confirmed_failed_page(recovery):
    calls = []
    async def run(scoped, *args, **kwargs):
        page = scoped.pages[0]
        longer = scoped.policy.version == "submission-truncated-page-v1"
        calls.append((page, longer))
        row = fake_result([page])
        if page == 2 and (not longer or recovery == "still_truncated"):
            row.assembly.document.pages = []
            row.assembly.document.coverage.processed_pages = []
            row.assembly.document.coverage.failed_pages = [2]
            row.assembly.raw.read_batch.units = [SimpleNamespace(page_numbers=[2],
                candidate=SimpleNamespace(status="ok", safe_error_code=None, finish_reason="length"),
                submission_may_exist=recovery == "uncertain")]
            if recovery == "uncertain":
                row.safe_error_code = "provider_submit_uncertain"
        return row
    saved = {"patch": 0, "empty_recovery": 2 if recovery in {"exhausted", "resume"} else 0}
    if recovery == "resume":
        saved["truncated_pages"] = [2]
    service = SimpleNamespace(run=run, saved_page_extras=AsyncMock(return_value=saved))
    _, summary = await read_question_pdf_batches(service=service, request=request(b"pdf").model_copy(
        update={"purpose": "submissions"}), content=b"pdf", engine=SimpleNamespace(), total_pages=2,
        reporter=ProgressReporter("truncated-page"), allow_partial=True, on_pages=AsyncMock())
    assert calls.count((1, False)) == calls.count((2, False)) == 1
    assert (1, True) not in calls
    assert calls.count((2, True)) == int(recovery != "uncertain")
    if recovery in {"success", "exhausted", "resume"}:
        assert summary["coverage"]["processed_pages"] == [1, 2]
        assert not summary["error_code"]
    else:
        code = "provider_submit_uncertain" if recovery == "uncertain" else "submission_page_output_truncated"
        assert summary["error_code"] == code
        if recovery != "uncertain":
            assert summary["page_diagnostics"]["page_errors"] == [{"page": 2, "error_code": code, "status_code": None}]


@pytest.mark.asyncio
async def test_three_independent_length_failures_get_one_reread_each_even_when_empty_repairs_are_used():
    calls = []
    async def run(scoped, *_args, **_kwargs):
        page, = scoped.pages
        longer = scoped.policy.version == "submission-truncated-page-v1"
        calls.append((page, longer))
        result = fake_result([page])
        if page <= 3 and not longer:
            result.assembly.document.pages = []
            result.assembly.document.coverage.processed_pages = []
            result.assembly.document.coverage.failed_pages = [page]
            result.assembly.raw.read_batch.units = [SimpleNamespace(page_numbers=[page],
                submission_may_exist=False, candidate=SimpleNamespace(status="empty", safe_error_code=None,
                                                                       finish_reason="length"))]
        return result

    service = SimpleNamespace(run=run, saved_page_extras=AsyncMock(return_value={"patch": 0, "empty_recovery": 2}))
    _, summary = await read_question_pdf_batches(service=service, request=request(b"pdf").model_copy(
        update={"purpose": "submissions"}), content=b"pdf", engine=SimpleNamespace(), total_pages=4,
        reporter=ProgressReporter("independent-length"), allow_partial=True, on_pages=AsyncMock())
    assert sorted(calls) == [(1, False), (1, True), (2, False), (2, True),
                             (3, False), (3, True), (4, False)]
    assert summary["coverage"]["processed_pages"] == [1, 2, 3, 4]


@pytest.mark.asyncio
async def test_running_page_does_not_cancel_sibling_or_replay_the_busy_page():
    calls = []

    async def run(scoped, *_args, **_kwargs):
        page, = scoped.pages
        if page != 1:
            await asyncio.sleep(0.01)
        calls.append(page)
        if page == 1:
            return SimpleNamespace(status="already_running", safe_error_code=None)
        return fake_result([page])

    text, summary = await read_question_pdf_batches(
        service=SimpleNamespace(run=run), request=request(b"pdf"), content=b"pdf", engine=SimpleNamespace(),
        total_pages=3, reporter=ProgressReporter("running"), allow_partial=True, on_pages=AsyncMock())
    assert sorted(calls) == [1, 2, 3]
    assert text == "Question 2\n\nQuestion 3"
    assert summary["coverage"]["failed_pages"] == [1]
    assert summary["error_code"] == "recognition_already_running"


@pytest.mark.asyncio
async def test_deferred_pages_get_smaller_batches_without_repeating_processed_pages():
    calls = []
    async def run(scoped, *_args, **_kwargs):
        calls.append(scoped.pages)
        return fake_result(scoped.pages, deferred=[2] if len(scoped.pages) > 1 else [])
    text, summary = await read_question_pdf_batches(
        service=SimpleNamespace(run=run), request=request(b"pdf"), content=b"pdf", engine=None,
        total_pages=3, reporter=ProgressReporter("batches"),
    )
    assert calls == [[1, 2, 3], [2]]
    assert text == "Question 1\n\nQuestion 2\n\nQuestion 3"
    assert summary["coverage"]["processed_pages"] == [1, 2, 3]


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_partial", [False, True])
async def test_uncertain_page_does_not_replay_but_later_untouched_pages_and_batches_continue(allow_partial):
    calls, callbacks = [], []
    async def run(scoped, *_args, **_kwargs):
        calls.append(scoped.pages)
        if len(calls) == 1:
            result = fake_result(scoped.pages, deferred=list(range(2, 13)), error="provider_submit_uncertain")
            result.assembly.document.coverage.failed_pages = [2]
            result.assembly.document.coverage.unprocessed_pages = list(range(3, 13))
            result.assembly.raw.read_batch.plan.decisions = []
            result.assembly.raw.read_batch.units = [SimpleNamespace(page_numbers=[1], candidate=SimpleNamespace(status="ok")),
                SimpleNamespace(page_numbers=[2], candidate=SimpleNamespace(status="error",
                    safe_error_code="provider_submit_uncertain", upstream_status_code=503))]
            return result
        return fake_result(scoped.pages)
    async def on_pages(pages):
        callbacks.extend(page["page_number"] for page in pages)
    args = dict(service=SimpleNamespace(run=run), request=request(b"pdf"), content=b"pdf", engine=None,
        total_pages=25, reporter=ProgressReporter("batches"), allow_partial=allow_partial, on_pages=on_pages)
    if allow_partial:
        text, summary = await read_question_pdf_batches(**args)
        assert "Question 25" in text and "Question 2\n" not in text
        assert summary["status"] == "failed" and summary["error_code"] == "provider_submit_uncertain"
        assert summary["coverage"]["failed_pages"] == [2]
        assert summary["page_diagnostics"]["page_errors"] == [dict(page=2, error_code="provider_submit_uncertain", status_code=503)]
    else:
        with pytest.raises(RecognitionError) as caught:
            await read_question_pdf_batches(**args)
        assert caught.value.code == "provider_submit_uncertain"
        assert caught.value.details["failed_pages"] == [2]
        assert 25 in caught.value.details["processed_pages"]
    assert calls == [list(range(1, 13)), *[[page] for page in range(3, 13)], list(range(13, 25)), [25]]
    assert sorted(callbacks) == [page for page in range(1, 26) if page != 2]


@pytest.mark.asyncio
async def test_failed_batch_without_any_document_still_attempts_later_batch():
    calls = []
    async def run(scoped, *_args, **_kwargs):
        calls.append(scoped.pages)
        if len(calls) == 1:
            raise RecognitionError("provider_submit_uncertain")
        return fake_result(scoped.pages)
    with pytest.raises(RecognitionError) as caught:
        await read_question_pdf_batches(service=SimpleNamespace(run=run), request=request(b"pdf"),
            content=b"pdf", engine=None, total_pages=13, reporter=ProgressReporter("batches"))
    assert caught.value.code == "provider_submit_uncertain"
    assert calls == [list(range(1, 13)), [13]]
    assert caught.value.details["processed_pages"] == [13]


@pytest.mark.asyncio
async def test_active_page_eight_failure_keeps_pages_nine_and_ten_independent():
    calls, saved = [], []
    async def run(scoped, *_args, **_kwargs):
        calls.append(scoped.pages)
        if scoped.pages == [8]:
            raise RecognitionError("provider_submit_uncertain")
        return fake_result(scoped.pages)
    async def on_pages(pages):
        saved.extend(page["page_number"] for page in pages)
    text, summary = await read_question_pdf_batches(service=SimpleNamespace(run=run), request=request(b"pdf"),
        content=b"pdf", engine=SimpleNamespace(), total_pages=10, reporter=ProgressReporter("page-eight"),
        allow_partial=True, on_pages=on_pages)
    assert calls == [[page] for page in range(1, 11)]
    assert saved == [1, 2, 3, 4, 5, 6, 7, 9, 10]
    assert summary["status"] == "failed" and summary["coverage"]["failed_pages"] == [8]
    assert "Question 9" in text and "Question 10" in text


@pytest.mark.asyncio
async def test_unaligned_paid_output_is_not_treated_as_safe_deferred_work():
    result = fake_result([1, 2], deferred=[2])
    result.assembly.raw.read_batch.plan.decisions = []
    run = AsyncMock(return_value=result)
    with pytest.raises(RecognitionError) as caught:
        await read_question_pdf_batches(service=SimpleNamespace(run=run), request=request(b"pdf"),
            content=b"pdf", engine=None, total_pages=2, reporter=ProgressReporter("batches"))
    assert caught.value.code == "question_source_incomplete"
    assert run.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("top_code", ["provider_content_blocked", "pdf_render_limit_exceeded"])
async def test_mixed_page_errors_preserve_each_pages_own_failure(top_code):
    result = fake_result([1, 2, 3], error=top_code)
    coverage = result.assembly.document.coverage
    coverage.processed_pages, coverage.failed_pages = [1], [2, 3]
    batch = result.assembly.raw.read_batch
    batch.stop_codes = ["provider_content_blocked", "pdf_render_limit_exceeded"]
    batch.units = [SimpleNamespace(page_numbers=[2], candidate=SimpleNamespace(
        status="error", safe_error_code="provider_content_blocked", upstream_status_code=403))]
    _, summary = await read_question_pdf_batches(
        service=SimpleNamespace(run=AsyncMock(return_value=result)), request=request(b"pdf"), content=b"pdf",
        engine=None, total_pages=3, reporter=ProgressReporter("mixed-errors"), allow_partial=True,
    )
    assert sorted(summary["page_diagnostics"]["page_errors"], key=lambda item: item["page"]) == [
        dict(page=2, error_code="provider_content_blocked", status_code=403),
        dict(page=3, error_code="pdf_render_limit_exceeded", status_code=None),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_text", ["", "Q1: partial"])
async def test_submission_image_retries_confirmed_truncation_with_longer_budget(tmp_path, monkeypatch, initial_text):
    from contextlib import asynccontextmanager

    from backend.llm.request_timeouts import current_response_scope
    from backend.recognition.models import RecognitionCandidateV1

    agent, req, data, results = setup(tmp_path)
    limits = []

    async def recognize(unit):
        limits.append(unit.max_output_tokens)

        async def response():
            truncated = unit.max_output_tokens == 8192
            text = initial_text if truncated else "Q1. x = -2"
            return RecognitionCandidateV1(kind="vision", provider_route_id="selected",
                status="ok" if text else "empty", text=text, input_tokens=10,
                output_tokens=8188 if truncated else 9, finish_reason="length" if truncated else "stop")
        return await current_response_scope().run_response(response)

    @asynccontextmanager
    async def engine(**_):
        yield agent.engine

    agent.engine.recognize = recognize
    monkeypatch.setattr(question_sources, "recognition_engine", engine)
    monkeypatch.setattr(question_sources, "get_storage", lambda: results.store.storage)
    args = dict(owner_id=req.source.owner_id, task_id=req.source.business_id, content=data,
                filename="S01.png", content_type=req.source.content_type, stored_file_id=req.source.stored_file_id,
                registry=None, purpose="submissions", on_pages=AsyncMock(),
                route=StageProviderRoute(route_id="selected", kind="llm", provider=None))
    for fresh in (True, False):
        read = await question_sources.read_question_source(**args)
        assert limits == [8192, 32768]
        assert read.text == "Q1. x = -2"
        assert read.recognition["coverage"]["processed_pages"] == [1]
        assert len(read.recognition["operation_ids"]) == 2
        assert read.recognition["usage"]["initial_calls"] == (2 if fresh else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("always_truncated", [False, True])
async def test_teacher_targeted_pdf_read_preserves_page_diagnostics(tmp_path, monkeypatch, always_truncated):
    from contextlib import asynccontextmanager
    from backend.llm.request_timeouts import current_response_scope
    from backend.recognition.models import RecognitionCandidateV1

    agent, req, data, results = setup(tmp_path, pdf=True, pages=5)
    calls = []

    async def recognize(unit):
        async def respond():
            calls.append((unit.page_number, unit.max_output_tokens))
            clipped = unit.page_number in {2, 5} and (always_truncated or unit.max_output_tokens == 8192)
            return RecognitionCandidateV1(kind="vision", provider_route_id="selected",
                status="empty" if clipped else "ok", text="" if clipped else f"Q{unit.page_number}. Complete",
                input_tokens=25, output_tokens=unit.max_output_tokens if clipped else 7000,
                finish_reason="length" if clipped else "stop")
        return await current_response_scope().run_response(respond)

    @asynccontextmanager
    async def engine(**_):
        yield agent.engine

    agent.engine.recognize = recognize
    monkeypatch.setattr(question_sources, "recognition_engine", engine)
    monkeypatch.setattr(question_sources, "get_storage", lambda: results.store.storage)
    args = dict(owner_id=req.source.owner_id, task_id=req.source.business_id, content=data, filename="exercises.pdf",
                stored_file_id=req.source.stored_file_id, registry=None, options={"targets": ["1", "2", "3", "4", "5"],
                "pages": [1, 2, 3, 4, 5]}, allow_partial=True, on_pages=AsyncMock(),
                route=StageProviderRoute(route_id="selected", kind="llm", provider=None))
    # This fixture has clean text. Force the visual planning decision, leaving
    # the real target locator, source reader, checkpoint and assembly in use.
    original = question_sources.RecognitionPolicyV1
    monkeypatch.setattr(question_sources, "RecognitionPolicyV1", lambda **kw: original(force_visual=True, **kw))
    result = await question_sources.read_question_source(**args)
    assert calls == [(n, 8192) for n in range(1, 6)] + [(2, 16384), (5, 16384)]
    assert result.recognition["coverage"]["failed_pages"] == ([2, 5] if always_truncated else [])
    if always_truncated:
        assert result.recognition["error_code"] == "teacher_page_output_truncated"
        assert [e["page"] for e in result.recognition["page_diagnostics"]["page_errors"]
                if e["error_code"] == "teacher_page_output_truncated"] == [2, 5]
    else:
        assert result.recognition["coverage"]["processed_pages"] == [1, 2, 3, 4, 5]
        assert not question_sources.recognition_has_failure(result.recognition)
