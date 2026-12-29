"""Durable boundary regressions for the current preparation workflow."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.agents import incremental_question_preparation as inc
from backend.agents.ingest_agent import AICompletionCandidateOutput
from backend.api import task_preparation as api
from backend.db import workflow_repository
from backend.domain.errors import ValidationError
from backend.progress.tracker import ProgressReporter
from backend.services import task_facade
from backend.services.question_preparation_artifacts import read_base_preparation_artifact, QUESTIONS_EXTRACTED_STAGE
from backend.tests.test_question_preparation_recovery import _queue_question_preparation, _claim, _RecoveryRegistry
from backend.tests.test_task_background_workflows import _seed_task, _BackgroundTasks


def row(number, *, stem=None, criterion="", reference_answer=""):
    return dict(number=str(number), type="概念题", stem=stem or f"Explain item {number}.",
                criterion=criterion, reference_answer=reference_answer, max_score=10)


def generated(target, value):
    return AICompletionCandidateOutput(q_id="q1", target=target,
        target_id="q1:" + target, text_value=value)


async def setup(monkeypatch, text="one"):
    owner, task = _seed_task()
    _, queued, _ = await _queue_question_preparation(owner, task, source_text=text)
    monkeypatch.setattr(task_facade, "_registry_for_owner", lambda _: _RecoveryRegistry())
    operation = _claim(owner, queued["job_id"], "incremental")
    inputs = api._rehydrate_question_preparation_inputs(operation)
    async def read(source, **kwargs):
        return source
    pipeline = inc.IncrementalQuestionPreparation(operation=operation, sources=inputs["sources"],
        provider=inputs["route"].provider, provider_id=inputs["recognition_provider_id"],
        reporter=ProgressReporter(operation.operation_id), score_policy=inputs["score_policy"],
        read_source=read)
    return owner, task, operation, pipeline


def mock_supplied_rule_interpretation(monkeypatch):
    from backend.services import rubric_drafts
    async def compile_rule(row, *_args, **_kwargs):
        definition = rubric_drafts.RubricDefinition(part_rubric=dict(
            id=row["q_id"], label=row["number"], stem=row["stem"], total_pts=row["max_score"],
            parts=[dict(id="p1", total_pts=row["max_score"], alternative={"deduct_per_error": 1}, steps=[dict(
                id="s1", criterion=row["criterion"], total_pts=row["max_score"])])]))
        return rubric_drafts.generated_rubric(row, definition)[1]
    monkeypatch.setattr(rubric_drafts, "compile_parts_draft", compile_rule)


def persisted(owner, operation):
    saved = workflow_repository.get_operation(operation.operation_id, owner_id=owner)
    file_id = saved.checkpoint["questions_extracted_artifact_id"]
    envelope = read_base_preparation_artifact(file_id, owner_id=owner,
        task_id=saved.assignment_id, operation_id=saved.id, attempt=saved.attempt,
        input_hash=saved.input_hash, provider_record_id="test-provider", stage=QUESTIONS_EXTRACTED_STAGE)
    return saved, envelope.payload.problem_data


@pytest.mark.asyncio
async def test_supplied_rule_failure_does_not_skip_queued_questions(monkeypatch):
    from backend.services import rubric_drafts
    from backend.tests.test_teacher_frozen_allocations import make_row

    owner, _, operation, pipeline = await setup(monkeypatch)
    pipeline.concurrency = 1
    mock_supplied_rule_interpretation(monkeypatch)
    compile_good = rubric_drafts.compile_parts_draft
    calls = []

    async def compile_one(problem, *args, **kwargs):
        calls.append(problem["number"])
        if problem["number"] == "1":
            raise ValidationError("Malformed response.", code="provider_response_invalid")
        return await compile_good(problem, *args, **kwargs)

    monkeypatch.setattr(rubric_drafts, "compile_parts_draft", compile_one)
    questions = [{**make_row("A correct explanation earns full credit."), "number": str(i),
                  "stem": f"Explain method {i}."} for i in range(1, 4)]
    monkeypatch.setattr(inc, "_extract_problems_call", AsyncMock(return_value=inc._rows(questions)))
    packages = await pipeline.run()
    with pytest.raises(ValidationError, match="Malformed response"):
        await pipeline.freeze_supplied_rules(packages)
    assert calls == ["1", "2", "3"]
    saved, rows = persisted(owner, operation)
    assert len(saved.checkpoint["incremental_errors"]) == 1
    assert [bool(rubric_drafts.saved_draft(row)) for row in rows.values()] == [False, True, True]


@pytest.mark.asyncio
@pytest.mark.parametrize("change_model", [False, True])
async def test_failed_generation_still_interprets_other_supplied_rules_before_retry(monkeypatch, change_model):
    from backend.llm.providers import LLMResponse, ProviderRequestError
    from backend.services.rubric_drafts import saved_draft
    from backend.tests.part_rubric_fixtures import definition_for

    owner, task, operation, _ = await setup(monkeypatch)
    teacher = row(2, criterion="Credit a correct explanation.", reference_answer="Second solution.")
    extract = AsyncMock(return_value=inc._rows([row(1), teacher]))
    monkeypatch.setattr(inc, "_extract_problems_call", extract)
    calls = []

    async def invoke(provider, messages):
        prompt = messages[-1].content
        if prompt.startswith("[Generation request]"):
            problem, = json.loads(prompt.split("\n", 1)[1])["known_problems"]
            calls.append(("generate", problem["number"], provider))
            if len(calls) == 1:
                raise ProviderRequestError("provider_content_blocked", status_code=422)
            result = {"candidates": [
                {"target_id": "q1:reference_answer", "text_value": "First solution."},
                {"target_id": "q1:criterion", "rubric_definition": definition_for(problem)},
            ]}
        else:
            problem = json.loads(prompt)
            calls.append(("interpret", problem["number"], provider))
            result = definition_for(problem)
        return LLMResponse(content=json.dumps(result), model="test", provider="test", duration_ms=1)

    monkeypatch.setattr(_RecoveryRegistry.Provider, "ainvoke", invoke)
    await api.run_durable_question_preparation(operation)
    saved, rows = persisted(owner, operation)
    assert saved.status == "error" and saved.error_code == "provider_content_blocked"
    assert [(stage, n) for stage, n, _ in calls] == [("generate", "1"), ("interpret", "2")]
    assert saved_draft(rows["q2"]) and rows["q2"]["criterion"] == teacher["criterion"]
    assert len(saved.checkpoint["incremental_errors"]) == 1

    registry = _RecoveryRegistry("new-model" if change_model else "test-model")
    if change_model:
        registry.provider = _RecoveryRegistry.Provider()
    monkeypatch.setattr(task_facade, "_registry_for_owner", lambda _: registry)
    workflow = workflow_repository.get_workflow(task, owner_id=owner)
    retry = await api.retry_question_preparation(task_id=task, job_id=operation.operation_id,
        request=api.RetryQuestionPreparationRequest(expected_workflow_revision=workflow.workflow_revision,
            use_current_configuration=change_model), background_tasks=None, current=SimpleNamespace(id=owner),
        registry=registry)
    resumed = _claim(owner, retry["job_id"], "retry")
    await api.run_durable_question_preparation(resumed)
    finished, after = persisted(owner, resumed)
    assert finished.status == "done", finished.error_code
    assert [(stage, n) for stage, n, _ in calls[2:]] == [("generate", "1")]
    assert (calls[0][2] is calls[-1][2]) is not change_model
    assert after["q2"]["rubric_draft"] == rows["q2"]["rubric_draft"]
    assert not finished.checkpoint["incremental_errors"]
    extract.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery", ["auto", "same", "changed", "legacy_same", "legacy_changed"])
async def test_incomplete_question_reaches_provider_again_before_generating(monkeypatch, recovery):
    from backend.llm.providers import LLMResponse
    from backend.tests.part_rubric_fixtures import freeze_reply

    text = "(3) Compute the limit of x / (1 + x) as x approaches zero."
    owner, task, operation, pipeline = await setup(monkeypatch, text=text)
    prompts, providers = [], []
    failures = 1 if recovery == "auto" else 3

    async def extract(provider, messages):
        prompts.append(messages[-1].content)
        providers.append(provider)
        partial = len(prompts) <= failures
        item = row("" if partial else "3", stem=text[:-8] if partial else text)
        return LLMResponse(content=json.dumps({"problems": [{**item, "source_incomplete": partial}]}),
                           model="test", provider="test", duration_ms=1)

    monkeypatch.setattr(_RecoveryRegistry.Provider, "ainvoke", extract)
    def candidates(data, targets, *_args, **_kwargs):
        assert data["q1"]["stem"] == text
        return freeze_reply(data["q1"], [generated(t["target"], "Verified material.") for t in targets])
    generate = AsyncMock(side_effect=candidates)
    monkeypatch.setattr(inc, "generate_missing_question_materials", generate)
    if recovery != "auto":
        with pytest.raises(ValidationError, match="Some question text is incomplete"):
            await pipeline.run()
        assert len(prompts) == 3
        generate.assert_not_awaited()
        progress = await pipeline.reporter.snapshot()
        assert not progress.failed_question_ids
        _, partial = persisted(owner, operation)
        assert [i["details"].get("reason") for i in partial["q1"]["preparation_issues"]
                if i["code"] == "recognition_partial"] == ["incomplete_question_text"]
        assert not any(i["code"] == "generation_failed" for i in partial["q1"]["preparation_issues"])
        key, = (k for k in pipeline.incomplete_units if k.startswith("extract:"))
        if recovery.startswith("legacy_"):
            # Old releases saved the fragment with a successful chunk marker.
            await pipeline.finish(key, pipeline.units[key])
            assert key not in pipeline.incomplete_units
        task_facade._fail_operation(task, owner, operation.operation_id, operation.attempt,
            "question_source_incomplete", expected_lease_token=operation.lease_token)
        workflow = workflow_repository.get_workflow(task, owner_id=owner)
        changed = recovery.endswith("changed")
        registry = _RecoveryRegistry("new-model" if changed else "test-model")
        if changed:
            registry.provider = _RecoveryRegistry.Provider()
        monkeypatch.setattr(task_facade, "_registry_for_owner", lambda _: registry)
        retry = await api.retry_question_preparation(task_id=task, job_id=operation.operation_id,
            request=api.RetryQuestionPreparationRequest(expected_workflow_revision=workflow.workflow_revision,
                use_current_configuration=changed), background_tasks=None, current=SimpleNamespace(id=owner),
            registry=registry)
        operation = _claim(owner, retry["job_id"], "retry")

    await api.run_durable_question_preparation(operation)
    finished, rows = persisted(owner, operation)
    assert finished.status == "done", finished.error_code
    assert len(prompts) == failures + 1
    assert ("previous extraction left a question incomplete" in prompts[-1]) == (recovery == "auto")
    assert (providers[0] is providers[-1]) is (not recovery.endswith("changed"))
    generate.assert_awaited_once()
    assert list(rows) == ["q1"] and rows["q1"]["stem"] == text
    assert rows["q1"]["rubric_draft"] and rows["q1"]["reference_answer"]
    assert not any(i["code"] == "recognition_partial" for i in rows["q1"]["preparation_issues"])
    assert not finished.checkpoint["incremental_errors"] and not finished.checkpoint["incremental_incomplete_units"]


@pytest.mark.asyncio
async def test_omitting_a_fragment_during_repair_keeps_it_and_the_verified_sibling(monkeypatch):
    _, _, _, pipeline = await setup(monkeypatch)
    complete = row(1, criterion="Teacher rubric.", reference_answer="Teacher answer.")
    fragment = {**row(2, stem="First half"), "source_incomplete": True}
    fresh = row(2, stem="Now includes the missing second half.", criterion="Rule.", reference_answer="Answer.")
    extract = AsyncMock(side_effect=[inc._rows([complete, fragment]), inc._rows([complete]), inc._rows([fresh])])
    monkeypatch.setattr(inc, "_extract_problems_call", extract)
    generate = AsyncMock(side_effect=AssertionError("Both questions have teacher material"))
    monkeypatch.setattr(inc, "generate_missing_question_materials", generate)
    rows = await pipeline.run()
    assert extract.await_count == 3
    assert [(r["number"], r["stem"]) for r in rows.values()] == [("1", complete["stem"]), ("2", fresh["stem"])]
    assert not any(i["code"] == "recognition_partial" for r in rows.values() for i in r["preparation_issues"])
    generate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("reworded", [False, True])
async def test_short_unlabelled_fragment_cannot_claim_a_verified_siblings_reply(monkeypatch, reworded):
    _, _, _, pipeline = await setup(monkeypatch)
    fragment = {**row("", stem="x"), "source_incomplete": True}
    sibling = row(2, stem="Solve x + 1 = 0.", criterion="Teacher rule.", reference_answer="x = -1.")
    fixed = row(1, stem="Find the derivative of x.", criterion="Rule.", reference_answer="1.")
    repeated = {**sibling, "stem": "Find x such that x plus one is zero."} if reworded else sibling
    extract = AsyncMock(side_effect=[
        inc._rows([fragment, sibling]), inc._rows([repeated]), inc._rows([fixed, repeated]),
    ])
    monkeypatch.setattr(inc, "_extract_problems_call", extract)
    rows = await pipeline.run()
    assert extract.await_count == 3
    assert [(r["number"], r["stem"]) for r in rows.values()] == [("1", fixed["stem"]), ("2", sibling["stem"])]
    assert not any(inc._incomplete_stem(r) for r in rows.values())


@pytest.mark.asyncio
async def test_repaired_programming_stem_keeps_teacher_examples_and_code_omitted_on_reread(monkeypatch):
    code = "print(int(input()) * 2)"
    text = 'Double the integer from standard input.\n{"input":"2","expected_output":"4"}\n' + code
    _, _, _, pipeline = await setup(monkeypatch, text=text)
    fragment = {**row(1, stem="Double the integer"), "type": "编程题", "source_incomplete": True,
                "solution_code": code, "test_cases": [
                    {"input": "2", "expected_output": "4", "source": "teacher"},
                    {"input": "3", "expected_output": "7", "source": "teacher"},
                    {"input": "5", "expected_output": "10", "source": "llm_generated"},
                ]}
    completed = {**row(1, stem=text.splitlines()[0]), "type": "编程题"}
    extract = AsyncMock(side_effect=[inc._rows([fragment]), inc._rows([completed])])
    monkeypatch.setattr(inc, "_extract_problems_call", extract)
    draft = pipeline.sources[0][0]
    key = pipeline._chunk_key(draft, text, 0, "")
    rows = await pipeline._extract_chunk(key, draft, text, None, "", (), ())
    assert extract.await_count == 2
    assert rows["q1"].get("solution_code") == code
    assert [(c["input"], c["expected_output"], c["source"]) for c in rows["q1"]["test_cases"]] == [
        ("2", "4", "teacher")]


@pytest.mark.asyncio
async def test_full_reread_replaces_anonymous_fragments_without_reverting_a_verified_sibling(monkeypatch):
    _, _, _, pipeline = await setup(monkeypatch)
    def supplied(number, stem):
        return row(number, stem=stem, criterion="Teacher rubric.", reference_answer="Teacher answer.")
    sibling = supplied(1, "Independent question.")
    partials = [{**row("", stem=fragment), "source_incomplete": True} for fragment in ("(a) x", "(b) y")]
    repaired = [supplied(2, "Find the integer roots."), supplied(3, "Compute the derivative.")]
    extract = AsyncMock(side_effect=[inc._rows([sibling, *partials]), inc._rows([sibling, *repaired])])
    monkeypatch.setattr(inc, "_extract_problems_call", extract)
    rows = await pipeline.run()
    assert extract.await_count == 2
    assert [r["stem"] for r in rows.values()] == [sibling["stem"], *(r["stem"] for r in repaired)]
    assert not any(inc._incomplete_stem(r) for r in rows.values())


@pytest.mark.asyncio
async def test_retry_of_entirely_empty_extraction_rereads_the_source(monkeypatch):
    _, _, operation, pipeline = await setup(monkeypatch)
    extract = AsyncMock(side_effect=[{}, inc._rows([row(1, criterion="Rule.", reference_answer="Answer.")])])
    monkeypatch.setattr(inc, "_extract_problems_call", extract)
    with pytest.raises(ValidationError, match="No questions"):
        await pipeline.run()
    resumed = inc.IncrementalQuestionPreparation(operation=operation, sources=pipeline.sources,
        provider=_RecoveryRegistry().provider, provider_id="test-provider", reporter=ProgressReporter(operation.operation_id),
        score_policy=pipeline.policy, read_source=pipeline.read_source)
    rows = await resumed.run()
    assert rows["q1"]["stem"] == "Explain item 1."
    assert extract.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("stopped", ["before_reply", "after_partial_write", "after_complete_write"])
async def test_interrupted_fragment_repair_uses_only_this_calls_durable_outcome(monkeypatch, stopped):
    _, _, operation, pipeline = await setup(monkeypatch, text="A self-contained exercise.")
    original_read = inc.read_base_preparation_artifact
    complete = row(1, criterion="Rule.", reference_answer="Answer.")
    partial = {**complete, "source_incomplete": True}
    calls = 0
    async def extract(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 2 and stopped == "before_reply":
            raise asyncio.CancelledError
        return inc._rows([partial if calls == 1 or (calls == 2 and stopped == "after_partial_write") else complete])
    def crash_after_write(*args, **kwargs):
        saved = original_read(*args, **kwargs)
        if calls == 2 and stopped != "before_reply":
            raise asyncio.CancelledError
        return saved
    monkeypatch.setattr(inc, "_extract_problems_call", extract)
    monkeypatch.setattr(inc, "read_base_preparation_artifact", crash_after_write)
    with pytest.raises(asyncio.CancelledError):
        await pipeline.run()
    monkeypatch.setattr(inc, "read_base_preparation_artifact", original_read)
    resumed = inc.IncrementalQuestionPreparation(operation=operation, sources=pipeline.sources,
        provider=_RecoveryRegistry().provider, provider_id="test-provider", reporter=ProgressReporter(operation.operation_id),
        score_policy=pipeline.policy, read_source=pipeline.read_source)
    if stopped == "before_reply":
        with pytest.raises(RuntimeError, match="provider_submit_uncertain"):
            await resumed.run()
        assert calls == 2
    else:
        rows = await resumed.run()
        assert not inc._incomplete_stem(rows["q1"])
        assert calls == (3 if stopped == "after_partial_write" else 2)
        assert not resumed.incomplete_units


@pytest.mark.asyncio
async def test_one_chunk_is_durable_while_another_waits_and_manual_never_calls_model(monkeypatch):
    owner, task, operation, pipeline = await setup(monkeypatch)
    blocked = asyncio.Event()
    saved_first = asyncio.Event()
    monkeypatch.setattr(inc, "_chunk_problem_text", lambda *_: ["one", "two"])
    async def extract(text, *args, **kwargs):
        if text == "two":
            await blocked.wait()
        return inc._rows([row(1 if text == "one" else 2)])
    monkeypatch.setattr(inc, "_extract_problems_call", extract)
    async def generate(*args, **kwargs):
        saved_first.set()
        await blocked.wait()
        return []
    monkeypatch.setattr(inc, "generate_missing_question_materials", generate)
    runner = asyncio.create_task(pipeline.run())
    await asyncio.wait_for(saved_first.wait(), 3)
    _, rows = persisted(owner, operation)
    assert len(rows) == 1 and rows["q1"]["stem"] == "Explain item 1."
    runner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await runner
    from backend.services.task_execution import stop_task_run
    workflow = workflow_repository.get_workflow(task, owner_id=owner)
    stop_task_run(task_id=task, owner_id=owner, job_id=operation.operation_id,
                  expected_revision=workflow.workflow_revision)
    workflow = workflow_repository.get_workflow(task, owner_id=owner)
    provider = AsyncMock(side_effect=AssertionError("manual handoff must never invoke AI"))
    monkeypatch.setattr(inc, "generate_missing_question_materials", provider)
    result = await api.manually_complete_question_preparation(task, operation.operation_id,
        api.ManualQuestionPreparationRequest(expected_workflow_revision=workflow.workflow_revision),
        current=SimpleNamespace(id=owner))
    assert result["status"] == "ready_for_review", getattr(result, "body", result)
    provider.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("malformed_reply", [False, True])
async def test_failed_field_keeps_valid_answer_and_retries_only_rubric(monkeypatch, malformed_reply):
    from backend.tools.structured_llm import StructuredOutputInvalidError
    owner, _, operation, pipeline = await setup(monkeypatch)
    monkeypatch.setattr(inc, "_extract_problems_call", AsyncMock(return_value=inc._rows([row(1)])))
    calls = []
    async def generate(data, targets, *args, **kwargs):
        calls.append([target["target"] for target in targets])
        if len(calls) == 1:
            return [generated("reference_answer", "A valid explanation.")]
        if malformed_reply:
            raise StructuredOutputInvalidError("Invalid material response.")
        return []
    monkeypatch.setattr(inc, "generate_missing_question_materials", generate)
    await pipeline.run()
    saved, rows = persisted(owner, operation)
    assert rows["q1"]["reference_answer"] == "A valid explanation."
    assert not rows["q1"]["criterion"]
    assert calls == [["reference_answer", "criterion"], ["criterion"], ["criterion"]]
    assert saved.checkpoint["preparation_counts"] == dict(questions=1, stems=1, reference_answers=1, rubrics=0)
    assert not saved.checkpoint["incremental_inflight_units"]


@pytest.mark.asyncio
async def test_missing_programming_supplements_publish_review_without_manual_handoff(monkeypatch):
    mock_supplied_rule_interpretation(monkeypatch)
    owner, task, operation, _ = await setup(monkeypatch)
    original = {**row(1, criterion="Correct implementation earns full credit.", reference_answer="Supplied answer."),
                "type": "编程题", "stem": "Implement stable_softmax(xs). Return [] for an empty list."}
    monkeypatch.setattr(inc, "_extract_problems_call", AsyncMock(return_value=inc._rows([original])))
    generate = AsyncMock(return_value=[])
    monkeypatch.setattr(inc, "generate_missing_question_materials", generate)
    await api.run_durable_question_preparation(operation)
    saved, rows = persisted(owner, operation)
    assert generate.await_count == 3
    assert saved.status == "done", saved.error_code
    task_view = task_facade.get_task(task_id=task, owner_id=owner)
    assert task_view["status"] == "problems_ready"
    assert not task_view.get("error")
    current = task_view["problem_data"]["q1"]
    assert current["reference_answer"] == original["reference_answer"]
    assert current["criterion"] == original["criterion"]
    assert not current.get("test_cases")
    warnings = [issue for issue in current["preparation_issues"] if issue["field"] == "programming_tests"]
    assert len(warnings) == 1 and warnings[0]["severity"] == "warning"
    assert any(issue["field"] == "programming_tests" for issue in rows["q1"]["preparation_issues"])


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RuntimeError("provider_submit_uncertain"),
    ValidationError("Transport failed", code="provider_upstream_unavailable")])
async def test_optional_material_transport_failure_is_not_reported_as_ready(monkeypatch, failure):
    _, _, _, pipeline = await setup(monkeypatch)
    original = {**row(1, criterion="Supplied rubric", reference_answer="Supplied answer"), "type": "编程题"}
    monkeypatch.setattr(inc, "_extract_problems_call", AsyncMock(return_value=inc._rows([original])))
    monkeypatch.setattr(inc, "generate_missing_question_materials", AsyncMock(side_effect=failure))
    with pytest.raises(type(failure)):
        await pipeline.run()


@pytest.mark.asyncio
async def test_automatic_handoff_does_not_publish_malformed_generated_unicode(monkeypatch):
    from backend.tests.test_question_material_format_repair import Provider

    owner, _, operation, pipeline = await setup(monkeypatch)
    monkeypatch.setattr(inc, "_extract_problems_call", AsyncMock(return_value=inc._rows([
        row(1, criterion="Teacher rubric.", reference_answer="Teacher answer."),
        row(2, criterion="Supplied rubric."),
    ])))
    broken = (r'{"candidates":[{"target_id":"q1:reference_answer","q_id":"q1",'
              r'"target":"reference_answer","text_value":"\u8bbe $\\mathbb{Z}$ \uffa"}]}')
    pipeline.provider = Provider([broken] * 3)
    await pipeline.run()
    saved, rows = persisted(owner, operation)
    assert len(pipeline.provider.calls) == 3
    assert rows["q1"]["reference_answer"] == "Teacher answer."
    assert rows["q2"]["reference_answer"] == ""
    assert rows["q2"]["criterion"] == "Supplied rubric."
    assert saved.checkpoint["preparation_counts"] == dict(questions=2, stems=2, reference_answers=1, rubrics=2)
    assert not any(key.startswith("generated:") for key in saved.checkpoint["incremental_unit_artifacts"])

    assert any(issue["field"] == "answer" and issue["severity"] == "warning"
               for issue in rows["q2"]["preparation_issues"])


@pytest.mark.asyncio
async def test_recovered_u_tex_is_saved_once_without_changing_teacher_material(monkeypatch):
    from backend.tests.test_question_material_format_repair import Provider

    owner, _, operation, pipeline = await setup(monkeypatch)
    monkeypatch.setattr(inc, "_extract_problems_call", AsyncMock(return_value=inc._rows([
        row(1, criterion="Teacher rubric."),
        row(2, criterion="Second rubric.", reference_answer="Teacher answer."),
    ])))
    pipeline.provider = Provider([
        r'{"candidates":[{"target_id":"q1:reference_answer","q_id":"q1",'
        r'"target":"reference_answer","text_value":"\u8bbe $\underbrace{x}_{n} + \\frac{1}{2}$"}]}',
    ])
    await pipeline.run()
    saved, rows = persisted(owner, operation)
    assert len(pipeline.provider.calls) == 1
    assert rows["q1"]["reference_answer"] == r"设 $\underbrace{x}_{n} + \frac{1}{2}$"
    assert rows["q1"]["criterion"] == "Teacher rubric."
    assert rows["q2"]["reference_answer"] == "Teacher answer."
    assert saved.checkpoint["preparation_counts"] == dict(questions=2, stems=2, reference_answers=2, rubrics=2)


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [9, 10, 28])
async def test_real_worker_roundtrip_multiple_snapshot_sizes(monkeypatch, count):
    mock_supplied_rule_interpretation(monkeypatch)
    owner, task, operation, _ = await setup(monkeypatch)
    monkeypatch.setattr(inc, "_chunk_problem_text", lambda *_: [str(i) for i in range(1, count + 1)])
    monkeypatch.setattr(inc, "_extract_problems_call", AsyncMock(
        side_effect=lambda text, *a, **kw: inc._rows([row(int(text), criterion="Full credit for a correct explanation.",
                                                       reference_answer="Supplied answer.")])))
    await api.run_durable_question_preparation(operation)
    saved, rows = persisted(owner, operation)
    assert saved.status == "done", (saved.error_code, saved.checkpoint)
    assert list(rows) == [f"q{i}" for i in range(1, count + 1)]
    assert [rows[f"q{i}"]["number"] for i in range(1, count + 1)] == [str(i) for i in range(1, count + 1)]
    assert task_facade.get_task(task_id=task, owner_id=owner)["problem_count"] == count
    assert len(saved.checkpoint["incremental_unit_artifacts"]) == 2 * count


@pytest.mark.asyncio
async def test_one_chunk_failure_does_not_cancel_other_questions(monkeypatch):
    owner, _, operation, pipeline = await setup(monkeypatch)
    monkeypatch.setattr(inc, "_chunk_problem_text", lambda *_: ["8", "9", "10"])
    async def extract(text, *a, **kw):
        if text == "8":
            raise ValidationError("Invalid response", code="provider_response_invalid")
        return inc._rows([row(int(text), criterion="Teacher rubric", reference_answer="Teacher answer")])
    monkeypatch.setattr(inc, "_extract_problems_call", extract)
    with pytest.raises(ValidationError):
        await pipeline.run()
    _, rows = persisted(owner, operation)
    assert [item["number"] for item in rows.values()] == ["9", "10"]


@pytest.mark.asyncio
async def test_retired_worker_rejects_before_resolving_any_provider(monkeypatch):
    owner, _, operation, _ = await setup(monkeypatch)
    operation.payload["manual_saved_sources"] = {"artifacts": {}}
    registry = AsyncMock(side_effect=AssertionError("retired path must not resolve provider"))
    monkeypatch.setattr(task_facade, "_registry_for_owner", registry)
    await api.run_durable_question_preparation(operation)
    saved = workflow_repository.get_operation(operation.operation_id, owner_id=owner)
    assert saved.error_code == "saved_text_recovery_retired"
    registry.assert_not_called()


@pytest.mark.asyncio
async def test_two_hundred_questions_save_independent_fields_with_bounded_current_manifest(monkeypatch):
    mock_supplied_rule_interpretation(monkeypatch)
    owner, task, operation, _ = await setup(monkeypatch)
    monkeypatch.setattr(inc, "_extract_problems_call", AsyncMock(return_value=inc._rows([row(i) for i in range(1, 201)])))
    calls = []
    async def generate(data, targets, *args, **kwargs):
        from backend.services.rubric_drafts import RubricDefinition, generated_rubric, retarget_draft
        source = data["q1"]
        calls.append(source["number"])
        definition = RubricDefinition(part_rubric=dict(id="q1", stem=source["stem"], label=source["number"],
            total_pts=10, parts=[dict(id="p", total_pts=10, alternative={"deduct_per_error": 1}, steps=[dict(id="s", criterion="Explain.", total_pts=10)])]))
        criterion, draft = generated_rubric(source, definition)
        completed = {**source, "reference_answer": "A complete explanation.", "criterion": criterion,
                     "ai_completion_provenance": {target["target"]: {"source_kind":"ai_generated"} for target in targets}}
        candidates = [generated(target["target"], completed[target["target"]]) for target in targets]
        next(c for c in candidates if c.target == "criterion").rubric_draft = retarget_draft(draft, completed).model_dump(mode="json")
        return candidates
    monkeypatch.setattr(inc, "generate_missing_question_materials", generate)
    await api.run_durable_question_preparation(operation)
    saved, rows = persisted(owner, operation)
    assert saved.status == "done", (saved.error_code, len(saved.artifact_refs))
    assert len(calls) == 200 and len(set(calls)) == 200
    assert len(rows) == 200 and all(value["criterion"] and value["reference_answer"] for value in rows.values())
    assert 400 <= len(saved.artifact_refs) < 450
    assert len(saved.checkpoint["artifact_attempts"]) < 450
    assert task_facade.get_task(task_id=task, owner_id=owner)["problem_count"] == 200


@pytest.mark.asyncio
async def test_composite_subparts_from_different_chunks_remain_one_scored_question(monkeypatch):
    owner, _, operation, pipeline = await setup(monkeypatch)
    await pipeline.finish("extract:" + pipeline.sources[0][0].source_token + ":0:a",
                          inc._rows([row("1(a)", stem="Compute A.")]))
    await pipeline.finish("extract:" + pipeline.sources[0][0].source_token + ":1:b",
                          inc._rows([row("1(b)", stem="Compute B.")]))
    _, rows = persisted(owner, operation)
    assert len(rows) == 1
    assert rows["q1"]["number"] == "1"
    assert "Compute A." in rows["q1"]["stem"] and "Compute B." in rows["q1"]["stem"]
    assert len(rows["q1"]["question_structure"]["subparts"]) == 2


@pytest.mark.asyncio
async def test_page_closed_question_is_saved_while_next_page_is_still_reading(monkeypatch):
    owner, _, operation, pipeline = await setup(monkeypatch)
    saved = asyncio.Event()
    waiting = asyncio.Event()
    async def read(source, *, on_pages):
        await on_pages([dict(page_number=1, text="Question 1\nExplain A."),
                        dict(page_number=2, text="Question 2\nExplain B.")])
        await waiting.wait()
        return source
    pipeline.read_source = read
    monkeypatch.setattr(inc, "_extract_problems_call", AsyncMock(
        return_value=inc._rows([row(1, criterion="Teacher rubric.", reference_answer="Teacher answer.")])))
    original_finish = pipeline.finish
    async def finish(key, *args, **kwargs):
        await original_finish(key, *args, **kwargs)
        if key.startswith("extract:"):
            saved.set()
    pipeline.finish = finish
    runner = asyncio.create_task(pipeline.run())
    try:
        await asyncio.wait_for(saved.wait(), 3)
        _, rows = persisted(owner, operation)
        assert rows["q1"]["stem"] and rows["q1"]["reference_answer"]
    finally:
        runner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await runner


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_id", ["q1:criterion", ["q1:criterion"], {"id": "q1:criterion"}])
async def test_independent_generation_parser_retains_valid_field_from_mixed_response(monkeypatch, invalid_id):
    from backend.agents import ingest_agent
    from backend.llm.providers import LLMResponse
    provider = SimpleNamespace(provider_id="test")
    response = LLMResponse(content=json.dumps({"candidates": [
        {"target_id": "q1:reference_answer", "q_id": "q1", "target": "reference_answer", "text_value": "Good answer."},
        {"target_id": invalid_id, "q_id": "q1", "target": "criterion", "text_value": {"invalid": "object"}},
    ]}), provider="test", model="test", duration_ms=1)
    invoke = AsyncMock(return_value=response)
    monkeypatch.setattr(ingest_agent, "ainvoke_with_retry", invoke)
    feedback = {}
    result = await ingest_agent.generate_missing_question_materials(
        inc._rows([row(1)]),
        [dict(q_id="q1", target_id="q1:" + target, target=target) for target in ("reference_answer", "criterion")],
        6, provider, allow_partial=True, repair_feedback=feedback, review_feedback={})
    assert set(feedback) == {"q1:criterion"}
    assert [candidate.target for candidate in result] == ["reference_answer"]
    invoke.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["invalid question item", row("x" * 65)])
async def test_invalid_question_item_cannot_erase_valid_siblings_or_claim_success(monkeypatch, invalid):
    from backend.agents import ingest_agent
    from backend.llm.providers import LLMResponse
    owner, _, operation, pipeline = await setup(monkeypatch, text="Teacher rubric. Teacher answer.")
    response = LLMResponse(content=json.dumps({"problems": [
        row(1, criterion="Teacher rubric.", reference_answer="Teacher answer."), invalid,
    ]}), provider="test", model="test", duration_ms=1)
    invoke = AsyncMock(return_value=response)
    monkeypatch.setattr(ingest_agent, "ainvoke_with_retry", invoke)
    with pytest.raises(ingest_agent.PartialQuestionExtractionError):
        await pipeline.run()
    saved, rows = persisted(owner, operation)
    assert len(rows) == 1 and rows["q1"]["stem"] == "Explain item 1."
    assert rows["q1"]["reference_answer"] == "Teacher answer."
    assert invoke.await_count == 3
    assert any(key.startswith("extract:") for key in saved.checkpoint["incremental_incomplete_units"])
    assert not saved.checkpoint["incremental_inflight_units"]


@pytest.mark.asyncio
async def test_large_projection_recovers_from_durable_units_without_ai(monkeypatch):
    from backend.services import question_preparation_artifacts as artifacts
    from backend.services.task_execution import stop_task_run
    owner, task, operation, pipeline = await setup(monkeypatch)
    monkeypatch.setattr(artifacts, "MAX_QUESTION_PREPARATION_ARTIFACT_BYTES", 16_000)
    monkeypatch.setattr(inc, "_chunk_problem_text", lambda *_: ["1", "2"])
    extract = AsyncMock(side_effect=lambda text, *a, **kw: inc._rows([
        row(text, stem="A" * 4_500, criterion="Teacher rubric.", reference_answer="Teacher answer.")]))
    monkeypatch.setattr(inc, "_extract_problems_call", extract)
    result = await pipeline.run()
    saved = workflow_repository.get_operation(operation.operation_id, owner_id=owner)
    assert len(result) == 2 and len(saved.checkpoint["incremental_unit_artifacts"]) == 2
    assert saved.checkpoint["incremental_view_from_units"] is True
    assert saved.checkpoint["questions_extracted_artifact_id"] is None
    workflow = workflow_repository.get_workflow(task, owner_id=owner)
    stop_task_run(task_id=task, owner_id=owner, job_id=saved.id, expected_revision=workflow.workflow_revision)
    workflow = workflow_repository.get_workflow(task, owner_id=owner)
    extract.side_effect = AssertionError("Manual recovery must never call AI")
    response = await api.manually_complete_question_preparation(task, saved.id,
        api.ManualQuestionPreparationRequest(expected_workflow_revision=workflow.workflow_revision),
        current=SimpleNamespace(id=owner))
    assert response["status"] == "ready_for_review"
    rows = task_facade.get_task(task_id=task, owner_id=owner, full=True)["problem_data"]
    assert [value["number"] for value in rows.values()] == ["1", "2"]
    assert all(value["stem"] == "A" * 4_500 for value in rows.values())
    assert extract.await_count == 2


@pytest.mark.asyncio
async def test_interrupted_batch_restores_uncompacted_units_without_a_model(monkeypatch):
    from backend.services.task_execution import stop_task_run

    owner, task, operation, pipeline = await setup(monkeypatch)
    source_rows = inc._rows([row(i) for i in range(1, 35)])
    extract = AsyncMock(return_value=source_rows)
    monkeypatch.setattr(inc, "_extract_problems_call", extract)
    # Cancel only when every admitted job is waiting on the mock provider.
    # Cancelling the first one sooner can leave sibling heartbeat threads
    # writing to SQLite while the next test replaces the database file.
    batch_waiting = asyncio.Barrier(min(pipeline.concurrency, len(source_rows)) + 1)

    async def wait_for_response(*args, **kwargs):
        await batch_waiting.wait()
        await asyncio.Future()

    monkeypatch.setattr(inc, "generate_missing_question_materials", wait_for_response)
    runner = asyncio.create_task(pipeline.run())
    try:
        await asyncio.wait_for(batch_waiting.wait(), 10)
        saved = workflow_repository.get_operation(operation.operation_id, owner_id=owner)
        assert saved.checkpoint["incremental_view_from_units"] is True
        assert saved.checkpoint["questions_extracted_artifact_id"] is None
    finally:
        runner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await runner
    workflow = workflow_repository.get_workflow(task, owner_id=owner)
    stop_task_run(task_id=task, owner_id=owner, job_id=operation.operation_id,
                  expected_revision=workflow.workflow_revision)
    workflow = workflow_repository.get_workflow(task, owner_id=owner)
    response = await api.manually_complete_question_preparation(task, operation.operation_id,
        api.ManualQuestionPreparationRequest(expected_workflow_revision=workflow.workflow_revision),
        current=SimpleNamespace(id=owner))
    assert response["status"] == "ready_for_review"
    recovered = task_facade.get_task(task_id=task, owner_id=owner, full=True)["problem_data"]
    assert [item["stem"] for item in recovered.values()] == [item["stem"] for item in source_rows.values()]
    assert extract.await_count == 1


@pytest.mark.asyncio
async def test_source_gap_without_proven_boundaries_saves_text_but_cannot_generate(monkeypatch):
    from backend.domain.errors import RecognitionError
    owner, _, operation, pipeline = await setup(monkeypatch)
    async def read(source, **kwargs):
        draft, text, payload = source
        return draft, text, {**payload, "source_error": "recognition_response_invalid",
            "recognition": {"coverage": {"processed_pages": [7, 9], "failed_pages": [8]}}}
    pipeline.read_source = read
    monkeypatch.setattr(inc, "_extract_problems_call", AsyncMock(return_value=inc._rows([row(1)])))
    generate = AsyncMock(side_effect=AssertionError("An unbounded partial source cannot unlock generation"))
    monkeypatch.setattr(inc, "generate_missing_question_materials", generate)
    with pytest.raises(RecognitionError):
        await pipeline.run()
    _, rows = persisted(owner, operation)
    assert rows["q1"]["stem"] == "Explain item 1."
    assert any(issue["code"] == "recognition_partial" for issue in rows["q1"]["preparation_issues"])
    assert not rows["q1"].get("reference_answer") and not rows["q1"].get("criterion")
    generate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("ambiguous_reply", [False, True])
async def test_partial_stem_reread_only_requests_the_unfinished_question(monkeypatch, ambiguous_reply):
    text = "Shared conditions.\nQuestion 1: Compute the limit and explain why.\nQuestion 2: Solve x+1=0."
    _, _, _, pipeline = await setup(monkeypatch, text=text)
    sibling = row(2, stem="Solve x+1=0.", criterion="Original rule.")
    fixed = row(1, stem="Compute the limit and explain why.")
    extract = AsyncMock(side_effect=[
        inc._rows([{**row(1, stem="Compute the limit"), "source_incomplete": True}, sibling]),
        *([inc._rows([fixed, row(1, stem="Different proposed completion.")])] if ambiguous_reply else []),
        inc._rows([fixed, row(2, stem="Find the x that makes x+1 equal zero.")]),
    ])
    monkeypatch.setattr(inc, "_extract_problems_call", extract)
    draft = pipeline.sources[0][0]
    key = pipeline._chunk_key(draft, text, 0, "")
    rows = await pipeline._extract_chunk(key, draft, text, None, "", ("1", "2"), ())
    assert [(r["number"], r["stem"]) for r in rows.values()] == [("1", fixed["stem"]), ("2", sibling["stem"])]
    assert rows["q2"]["criterion"] == "Original rule."
    assert extract.await_count == (3 if ambiguous_reply else 2)
    prompt = extract.await_args_list[1]
    assert "Shared conditions." in prompt.args[0] and "Question 1:" in prompt.args[0]
    assert "Question 2:" not in prompt.args[0]
    assert "1" in prompt.kwargs["repair_reason"]



@pytest.mark.parametrize("source,excluded", [
    ("Exercises in prose without unambiguous headings.", {"2"}),
    ("Question 1: First.\nQuestion 2: Algebra.\nQuestion 2: Geometry.", set()),
    ("Question 1: Use the result of question 2 below.\nQuestion 2: Algebra.", {"2"}),
])
def test_stem_repair_keeps_ambiguous_source_and_respects_repeated_labels(source, excluded):
    fragment = row(1)
    fragment["preparation_issues"] = [inc._issue("q1", "stem", "recognition_partial", "blocking", [])]
    text, reason, verified = inc._stem_repair_request(source, inc._rows([fragment, row(2)]))
    assert text == source and "1" in reason and verified == excluded


@pytest.mark.asyncio
@pytest.mark.parametrize("use_default", [True, False])
async def test_printed_points_reach_generation_and_saved_review(monkeypatch, use_default):
    from backend.agents import ingest_agent
    from backend.models import QuestionScorePolicy
    from backend.tests.part_rubric_fixtures import freeze_reply

    stem = "Explain item one. (8 points)"
    owner, task, operation, pipeline = await setup(monkeypatch, text="1. " + stem)
    if use_default:
        pipeline.policy = QuestionScorePolicy()
    reply = {"problems": [{**row(1, stem=stem), "printed_max_score": 8}]}
    extract = AsyncMock(return_value=SimpleNamespace(content=json.dumps(reply)))
    monkeypatch.setattr(ingest_agent, "ainvoke_with_retry", extract)
    expected = 8 if use_default else 10

    def candidates(data, targets, *_args, **_kwargs):
        assert data["q1"]["max_score"] == expected
        return freeze_reply(data["q1"], [generated(t["target"], "Verified material.") for t in targets])

    generate = AsyncMock(side_effect=candidates)
    monkeypatch.setattr(inc, "generate_missing_question_materials", generate)
    if use_default:
        await pipeline.run()
    else:
        await api.run_durable_question_preparation(operation)
    extract.assert_awaited_once()
    generate.assert_awaited_once()
    finished, rows = persisted(owner, operation)
    assert rows["q1"]["max_score"] == expected
    assert rows["q1"]["max_score_source"] == ("question_stem" if use_default else "uniform")
    assert rows["q1"]["rubric_draft"]
    issues = [i for i in rows["q1"]["preparation_issues"] if i["field"] == "max_score"]
    if use_default:
        assert not issues
    else:
        assert finished.status == "done", finished.error_code
        saved = task_facade.get_task(task_id=task, owner_id=owner, full=True)["problem_data"]["q1"]
        assert [i for i in saved["preparation_issues"] if i["field"] == "max_score"] == issues
        assert [i["code"] for i in issues] == ["max_score_conflict"]
        assert issues[0]["details"] == {"stem_max_score": 8, "teacher_max_score": 10}
        confirmed = task_facade.update_problem(task_id=task, owner_id=owner, q_id="q1",
                                               patch={"review_status": "confirmed"})["problem"]
        assert confirmed["max_score"] == 10 and confirmed["max_score_review_status"] == "confirmed"
        assert not any(i["field"] == "max_score" and i["status"] == "open" for i in confirmed["preparation_issues"])


@pytest.mark.asyncio
async def test_saved_per_question_plan_keeps_conflicts_bound_to_each_number(monkeypatch):
    from backend.models import QuestionScorePolicy
    from backend.services.teacher_score_constraints import explicit_teacher_scores
    _, _, _, pipeline = await setup(monkeypatch)
    note = "第2题8分，其余题目均为12分"
    pipeline.policy = QuestionScorePolicy(mode="per_question", per_question_text=note)
    pipeline.outline = explicit_teacher_scores(note)
    key = "extract:" + pipeline.sources[0][0].source_token + ":0"
    pipeline.units[key] = inc._rows([row(1, stem="(7分) 求解。"), row(2, stem="(12分) 证明。")])
    base = list(pipeline.project(generated=False).values())
    assert not base[0].get("max_score_source") and base[1]["max_score"] == 8
    pipeline.units[pipeline._score_plan_key(base)] = inc._rows([
        dict(max_score=points, max_score_source="per_question_text", max_score_review_status="needs_review")
        for points in (12, 8)])
    for q_id, row_data in pipeline.project().items():
        issue, = [i for i in row_data["preparation_issues"] if i["field"] == "max_score"]
        assert issue["q_id"] == q_id and issue["code"] == "max_score_conflict"
        assert issue["details"] == ({"stem_max_score": 7, "teacher_max_score": 12} if q_id == "q1"
                                    else {"stem_max_score": 12, "teacher_max_score": 8})


@pytest.mark.parametrize("mode", ["default_10", "uniform", "per_question"])
def test_only_unmatched_scores_require_review_in_incremental_projection(mode):
    from backend.models import QuestionScorePolicy
    options = {"uniform_max_score": 8} if mode == "uniform" else {"per_question_text": "Q2 is 8 points"} if mode == "per_question" else {}
    policy = QuestionScorePolicy(mode=mode, **options)
    source = SimpleNamespace(role="problem", filename="source.pdf", source_token="paper", extraction_hint="")
    op = SimpleNamespace(owner_id="owner", assignment_id="task", operation_id="op", attempt=1,
                         input_hash="hash", checkpoint_data={}, artifact_refs=[])
    pipeline = inc.IncrementalQuestionPreparation(operation=op, sources=[(source, "", {})],
        provider=None, provider_id="fixture", reporter=AsyncMock(), score_policy=policy, read_source=None)
    pipeline.units["extract:paper:0"] = {"q1": row(1)}
    if mode == "per_question":
        base = pipeline._scorable_rows(pipeline._project_base().values())
        pipeline.units[pipeline._score_plan_key(base)] = {
            "q1": dict(max_score=10, max_score_source="default_10", max_score_review_status="needs_review")}
    first = pipeline.project()["q1"]
    warnings = [issue for issue in first["preparation_issues"] if issue["field"] == "max_score"]
    assert first["max_score"] == (8 if mode == "uniform" else 10)
    assert first["max_score_review_status"] == ("needs_review" if mode == "per_question" else "confirmed")
    assert [item["code"] for item in warnings] == (["max_score_not_found"] if mode == "per_question" else [])
    assert warnings == [issue for issue in pipeline.project()["q1"]["preparation_issues"] if issue["field"] == "max_score"]


@pytest.mark.asyncio
@pytest.mark.parametrize("later_claims_complete", [True, False])
async def test_stem_retry_keeps_source_verified_progress_after_a_shorter_reply(monkeypatch, later_claims_complete):
    opening = "Let G be a finite group."
    condition = "Assume x has odd order."
    closing = "Find the order of x squared."
    source = f"Question 1: {opening} {condition} {closing}"
    owner, _, operation, pipeline = await setup(monkeypatch, text=source)
    def fragment(text, partial=True):
        return inc._rows([{**row(1, stem=text), "source_incomplete": partial}])
    extract = AsyncMock(side_effect=[
        fragment(f"{opening} {condition}"),
        fragment(f"{condition} {closing}"),
        fragment(condition, partial=not later_claims_complete),
    ])
    monkeypatch.setattr(inc, "_extract_problems_call", extract)
    with pytest.raises(ValidationError):
        await pipeline.run()
    _, saved = persisted(owner, operation)
    assert saved["q1"]["stem"] == f"{opening} {condition} {closing}"
    assert inc._incomplete_stem(saved["q1"])
    assert extract.await_count == 3


@pytest.mark.parametrize(("old", "new", "source", "expected"), [
    ("A B", "B C", "Question 1: A B C", "A B C"),
    ("B C", "A B", "Question 1: A B C", "A B C"),
    ("A B", "A", "Question 1: A B", "A B"),
    ("A", "A B", "Question 1: A B", None),
    ("A B", "B C", "Question 1: A B\nQuestion 2: B C", None),
    ("A B", "B C", "Question 1: A B C\nQuestion 1: A B C", None),
    ("A B", "B C", "Question 1: A B C and A B C", None),
    ("aba", "bab", "Question 1: ababa", None),
    ("wrong B", "B C", "Question 1: A B C", None),
    ("A", "C", "Question 1: A hidden C", None),
])
def test_source_backed_stem_respects_literal_bounds(old, new, source, expected):
    assert inc._source_backed_stem(old, new, source, "1") == expected


@pytest.mark.asyncio
async def test_major_question_jobs_do_not_share_the_source_calls(monkeypatch):
    from backend.tests.part_rubric_fixtures import freeze_reply
    from backend.tools.structured_llm import llm_attempt_budget, _attempt_budget

    _, _, _, pipeline = await setup(monkeypatch)
    rows = inc._rows([row(str(i), reference_answer="A verified derivation.") for i in (1, 2, 3)])
    await pipeline.finish("extract:" + pipeline.sources[0][0].source_token + ":0:a", rows)
    calls = []

    async def generate(data, targets, *args, **kwargs):
        scope = _attempt_budget.get()
        calls.append(scope.used)
        scope.used += 1
        return freeze_reply(data["q1"], [generated(t["target"], "A valid rule.") for t in targets])

    monkeypatch.setattr(inc, "generate_missing_question_materials", generate)
    with llm_attempt_budget(independent=True):
        _attempt_budget.get().used = 2
        await pipeline.schedule_ready()
        await inc.gather_work(*list(pipeline.jobs.values()))
    assert calls == [0, 0, 0]
