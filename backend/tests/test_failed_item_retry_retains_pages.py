import pytest
from unittest.mock import AsyncMock
from backend.db import file_repository
from backend.progress.tracker import ProgressReporter
from backend.services.question_source_batches import read_question_pdf_batches
from backend.services.recognition_runs import RecognitionRunService
from backend.tests.test_recognition_recheck import Engine
from backend.tests.test_recognition_v2_artifacts import setup

def enable_dispatch_receipts(engine):
    from backend.llm.request_timeouts import current_response_scope
    recognize = engine.recognize
    async def sent(request):
        return await current_response_scope().run_response(lambda: recognize(request))
    engine.recognize = sent


@pytest.mark.asyncio
@pytest.mark.parametrize("change_model", [False, True])
async def test_explicit_failed_item_retry_reads_only_the_unfinished_page(tmp_path, change_model):
    agent, base, data, results = setup(tmp_path, pdf=True, pages=2, initial=["first original", "outstanding"])
    enable_dispatch_receipts(agent.engine)
    old = base.source.model_copy(update={"scope": "submission_source"})
    policy = base.policy.model_copy(update={"execution_scope": "same-frozen-assignment"})
    req = base.model_copy(update={"source": old, "purpose": "submissions", "policy": policy})
    service = RecognitionRunService(store=results.store, capacity=agent.capacity)
    params = dict(service=service, content=data, total_pages=2, reporter=ProgressReporter("scoped-retry"),
                  on_pages=AsyncMock(), allow_partial=True)
    first = req.model_copy(update={"pages":[1], "scope":"pages"})
    _, before = await read_question_pdf_batches(request=first, engine=agent.engine, **params)
    assert [r.page_number for r in agent.engine.reads] == [1]
    other = file_repository.save_file(storage=results.store.storage, owner_id=old.owner_id, kind="uploaded_test_fixture",
        original_name=old.original_name, content=data, content_type=old.content_type, **results.binding.repository_links)
    req = req.model_copy(update={"source":old.model_copy(update={"stored_file_id":other.id})})
    engine = Engine(initial=["REPEATED", "second original"])
    enable_dispatch_receipts(engine)
    if change_model:
        engine.capabilities = engine.capabilities.model_copy(update={"fingerprint":"second-configured-model"})
    prior = [(op, old.stored_file_id) for op in before["operation_ids"]]
    text, summary = await read_question_pdf_batches(request=req, engine=engine, retry_key="explicit-attempt-2",
        prior_page_runs=prior, **params)
    assert [r.page_number for r in engine.reads] == [2]
    assert text == "first original\n\nsecond original"
    assert summary["coverage"]["processed_pages"] == [1, 2]
    assert summary["usage"]["initial_calls"] == 1
    assert before["operation_ids"][0] in summary["operation_ids"]
    fresh = req.model_copy(update={"policy":policy.model_copy(update={"execution_scope":"new-upload"})})
    engine.reads.clear()
    text, _ = await read_question_pdf_batches(request=fresh, engine=engine, retry_key="other-task-scope",
        prior_page_runs=prior, **params)
    assert sorted(r.page_number for r in engine.reads) == [1, 2]
    assert "first original" not in text
