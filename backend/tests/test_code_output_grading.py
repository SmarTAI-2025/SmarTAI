"""Ordinary question admission, deterministic stdout scoring, and leased reuse."""

import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.agents import ingest_agent
from backend.agents.question_preparation_agent import requested_major_question_materials
from backend.config import settings
from backend.db import assignment_repository, grading_repository, workflow_repository
from backend.db.provider_repository import upsert_provider_config
from backend.domain.code_output import bind_code_output
from backend.llm.providers import LLMResponse
from backend.models import ProviderConfig, TaskGradingSetup
from backend.services import grading_runs, task_facade
from backend.services.programming_runs import QUESTION_OUTPUT
from backend.services.question_preparation_artifacts import ArtifactProblemV1
from backend.services.question_structure import annotate_major_question_structures
from backend.services.rubric_drafts import RubricDefinition, generated_rubric
from backend.skills import math_grading
from backend.tests.test_task_background_workflows import _seed_task
from backend.tools import oci_grading_runner
from backend.tools.code_interpreter import TestResult as RunResult
from backend.models import TestCase as Case


PROGRAM = "n = int(input())\nprint(n * 2 + 1)\n"


def source_question(form, *, code=PROGRAM, input_quote="Input: 3", stdin="3", language="python"):
    prompt = "What is printed by the given program?"
    if form == "explanation":
        prompt += " Explain how the program reaches the output."
    options = {"A": "6", "B": "7"} if form == "choice" else {}
    stem = f"{prompt}\n```{language}\n{code}```\n{input_quote}"
    if options:
        stem += "\n" + "\n".join(f"{label}. `{text}`" for label, text in options.items())
    candidate = dict(form=form, language=language, code=code, stdin=stdin,
                     input_quote=input_quote, choices=options)
    return stem, candidate


async def recognize(monkeypatch, source, candidate, *, partial=True, question_type="推理题", expected_calls=1):
    reply = {"problems": [
        {"q_id": "q1", "number": "1", "type": question_type, "stem": source,
         "criterion": "", "code_output_candidate": candidate, "recognition_confidence": 1}
    ]}
    llm = AsyncMock(return_value=SimpleNamespace(content=json.dumps(reply)))
    monkeypatch.setattr(ingest_agent, "ainvoke_with_retry", llm)
    result = await ingest_agent._extract_problems_call(
        source, SimpleNamespace(provider_id="fixture"), partial_source=partial
    )
    assert llm.await_count == expected_calls
    for row in result.values():
        assert not row.pop("source_incomplete", False)
    return annotate_major_question_structures(result)


def rubric_definition(problem, form):
    maximum = problem["max_score"]
    if form == "explanation":
        steps = [
            {"id": "trace", "criterion": "Trace the multiplication before the addition", "total_pts": 6},
            {"id": "stdout", "criterion": "Report the actual printed output", "total_pts": 4, "code_output": True},
        ]
    else:
        steps = [{"id": "stdout", "criterion": "Identify the actual printed output", "total_pts": maximum}]
    return RubricDefinition(part_rubric={
        "id": "q1", "label": "1", "stem": problem["stem"], "total_pts": maximum,
        "parts": [{"id": "p1", "total_pts": maximum, "steps": steps, "alternative": {"deduct_per_error": 1}}],
    })


def confirmed_problem(problem, criterion, draft):
    return {**problem, "criterion": criterion, "rubric_draft": draft,
            "ai_completion_provenance": {"criterion": {"source_kind": "ai_generated"}},
            "review_status": "confirmed", "max_score_review_status": "confirmed"}


def reviewed_problem(problem, form):
    criterion, draft = generated_rubric(problem, rubric_definition(problem, form), language="en")
    return confirmed_problem(problem, criterion, draft.model_dump(mode="json"))


async def generate_problem(monkeypatch, questions, form, *, definition=None, stdout="7\n", allow_partial=True):
    targets = requested_major_question_materials(questions)
    reference, target = targets
    assert [reference["target"], target["target"]] == ["reference_answer", "criterion"]
    question = questions["q1"]
    execution = stub_oci(monkeypatch, stdout=stdout, program=question["code_output"]["source"]["code"])
    reply = {"candidates": [{**target, "rubric_definition":
                           (definition or rubric_definition(question, form)).model_dump(mode="json", exclude_unset=True)}]}
    if form == "explanation":
        reply["candidates"].append({**reference, "text_value": "所以程序打印 6。"})
    call = AsyncMock(return_value=SimpleNamespace(content=json.dumps(reply), duration_ms=1))
    monkeypatch.setattr(ingest_agent, "ainvoke_with_retry", call)
    feedback = {}
    drafts = await ingest_agent.generate_missing_question_materials(
        questions, targets, 1, SimpleNamespace(provider_id="fixture"),
        generation_language="en", allow_partial=allow_partial, repair_feedback=feedback,
    )
    assert len(drafts) == 2, feedback
    call.assert_awaited_once()
    execution.assert_awaited_once()
    result = {item.target: item for item in drafts}
    reference_text = result["reference_answer"].text_value
    request = json.loads(call.await_args.args[1][-1].content.split("\n", 1)[1])
    assert [t["target"] for t in request["requested_targets"]] == ["criterion"]
    assert f"```text\n{stdout}```" in reference_text
    if form == "explanation":
        assert reference_text == f"```text\n{stdout}```"
    draft = result["criterion"]
    return confirmed_problem({**question, "reference_answer": reference_text}, draft.text_value, draft.rubric_draft)


def stub_oci(monkeypatch, *, stdout="7\n", program=PROGRAM):
    monkeypatch.setattr(settings, "program_runner_mode", "oci")
    monkeypatch.setattr(settings, "runtime_environment", "production")

    async def execute(code, stdin, **limits):
        assert code == program
        assert stdin == "3"
        assert limits["timeout"] == 5.0 and limits["memory_mb"] == 256
        assert limits["max_output_chars"] == 8192 and limits["function_call"] is None
        return RunResult(Case(input=stdin), True, stdout, "", 1,
                         execution_id="synthetic-run", request_digest="a" * 64,
                         exit_reason="success", isolation_mode="oci_container")

    dispatched = AsyncMock(side_effect=execute)
    monkeypatch.setattr(oci_grading_runner, "run_python_oci", dispatched)
    return dispatched


def explanation_response(answer):
    reasoning = "Multiplication gives 6." in answer
    proof_line = next((f"student:{i}" for i, line in enumerate(answer.splitlines(), 1)
                       if "Multiplication gives 6." in line), "student:1")
    # Both verdicts are deliberately wrong. The runner owns this row.
    return {
            "confidence": 1, "comment": "Evaluate the multiplication trace.",
            "part_decisions": [{
                "part_id": "p1", "target_quote": "part:p1",
                "student_quote": proof_line,
                "relevance": "partial" if reasoning else "incorrect",
                "method": "reference", "progress": "The trace was checked.",
                "inferences": [
                    {"step_ids": ["trace"], "evidence": proof_line if reasoning else "",
                     "reasoning": "The trace is shown." if reasoning else "The multiplication step is missing.",
                     "result": "written" if reasoning else "gap"},
                    {"step_ids": ["stdout"], "evidence": "student:1",
                     "reasoning": "Conflicting model verdict", "result": "gap" if "Output: 7" in answer else "written"},
                ],
            }],
    }


def stub_process_grading(monkeypatch, fail_answers=()):
    async def grade(_provider, *, user_prompt, output_model, validate_output, **kwargs):
        answer = json.loads(user_prompt.split("\nINPUT DATA:\n")[1])["student_answer"]
        if answer in fail_answers:
            raise RuntimeError("synthetic provider failure")
        result = output_model.model_validate(explanation_response(answer))
        validate_output(result)
        return result, SimpleNamespace(content=result.model_dump_json(), duration_ms=1)

    called = AsyncMock(side_effect=grade)
    monkeypatch.setattr(math_grading, "structured_llm_call", called)
    monkeypatch.setattr(math_grading.kb_tool, "retrieve_for_grading", AsyncMock(return_value=[]))
    return called


def registry_for(provider):
    registry = SimpleNamespace(count=lambda: 1, list_available=lambda: [provider],
                               get=lambda _: provider, pick_default=lambda: provider)
    registry.select = lambda *args, **kwargs: registry
    return registry


def task_with_problem(problem, responses, *, answer_flags=()):
    owner, task = _seed_task()
    task_facade._replace_draft_questions(task, owner, {"q1": problem}, "synthetic.md")
    provider = upsert_provider_config(owner, ProviderConfig(provider_type="openai", model="fixture",
        api_key="fixture-no-network"), master_key=os.environ["SMARTAI_PROVIDER_ENCRYPTION_KEY"])
    setup = TaskGradingSetup(selected_provider_ids=[provider.id], primary_provider_id=provider.id,
                             knowledge_scope="none", feedback_language="en")
    workflow_repository.update_workflow(task, owner_id=owner, grading_setup=setup.model_dump(mode="json"),
                                        grading_setup_fingerprint="confirmed")
    task_facade._commit_imported_submissions(task_id=task, owner_id=owner,
        course_id=assignment_repository.get_assignment(task, actor_id=owner).course_id,
        students=[{"stu_id": str(i), "stu_name": f"Student {i}", "source_id": "",
                   "identity_status": "matched", "identity_match_method": "filename",
                   "stu_ans": [{"q_id": "q1", "number": "1", "type": "推理题", "content": answer, "flag": list(answer_flags)}]}
                  for i, answer in enumerate(responses, 1)],
        expected_workflow_revision=workflow_repository.get_live_workflow(task, owner_id=owner).workflow_revision,
        submission_file_name="synthetic.txt")
    return owner, task, provider


def start(owner, task, *, request_id="stdout-first", retry_scope="full_batch"):
    return task_facade.start_task_grading(task_id=task, owner_id=owner,
        expected_workflow_revision=workflow_repository.get_live_workflow(task, owner_id=owner).workflow_revision,
        request_id=request_id, retry_scope=retry_scope)["job_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("form,answers,expected", [
    ("choice", ["答案：B", "A"], [10, 0]),
    ("blank", ["`7`", "6"], [1.24, 0]),
    ("explanation", ["Output: 7\nMultiplication gives 6.", "Output: 6\nMultiplication gives 6.", "Output: 7"],
     [10, 6, 4]),
])
async def test_question_preparation_to_saved_grades(monkeypatch, form, answers, expected):
    stem, candidate = source_question(form)
    questions = await recognize(monkeypatch, stem, candidate)
    extracted = questions["q1"]
    extracted["max_score"] = expected[0]
    assert ArtifactProblemV1.model_validate(extracted).model_dump()["code_output"] == extracted["code_output"]
    problem = await generate_problem(monkeypatch, questions, form)
    owner, task, provider = task_with_problem(problem, answers)
    stored, = assignment_repository.list_questions(task, teacher_id=owner)
    assert stored.source["presentation"]["code_output"] == extracted["code_output"]
    assert stored.type == "推理题" and not stored.test_cases
    assert stored.reference_answer == problem["reference_answer"]
    if form == "choice":
        assert stored.reference_answer.startswith("B\n")
    registry = registry_for(SimpleNamespace(provider_id=provider.id, model="fixture"))
    dispatched = stub_oci(monkeypatch)
    scored = stub_process_grading(monkeypatch)
    revision = workflow_repository.get_live_workflow(task, owner_id=owner).workflow_revision
    run_id = start(owner, task)
    await grading_runs.process_run(run_id=run_id, worker_id="synthetic-stdout", registry=registry)
    identities = workflow_repository.list_student_presentations(task)
    rows = sorted(grading_repository.list_results_for_run(run_id),
                  key=lambda row: identities[row.student_id].display_student_id)
    assert [row.ai_score for row in rows] == expected
    assert scored.await_count == (len(answers) if form == "explanation" else 0)
    assert sum(step["score"] for step in rows[0].ai_steps) == expected[0]
    if form == "explanation":
        assert {step["item_id"]: step["score"] for step in rows[1].ai_steps} == {"trace": 6, "stdout": 0}
    dispatched.assert_awaited_once()
    event, = grading_repository.list_events(run_id, actor_id=owner, messages=(QUESTION_OUTPUT,))
    assert event["payload"]["value"] == {
        "q_id": "q1", "stdout": "7\n", "isolation_mode": "oci_container", "request_digest": "a" * 64,
        "execution_id": "synthetic-run", "duration_ms": 1,
    }
    assert QUESTION_OUTPUT not in {row["message"] for row in grading_runs.get_run(
        run_id=run_id, actor_id=owner, role="teacher")["events"]}
    repeated = task_facade.start_task_grading(task_id=task, owner_id=owner,
        expected_workflow_revision=revision, request_id="stdout-first")
    assert repeated["job_id"] == run_id


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["missing", "rewritten_input", "edited_stem", "runner_disabled", "runtime", "truncated",
                                      "unavailable", "ambiguous_choice"])
async def test_unverified_output_has_no_grade_or_model_fallback(monkeypatch, failure):
    stem, candidate = source_question("choice")
    if failure == "missing":
        candidate = {}
    elif failure == "rewritten_input":
        candidate["stdin"] = "30"
    recognized = await recognize(monkeypatch, stem, candidate, partial=False,
                                 expected_calls=2 if failure == "rewritten_input" else 1)
    problem = reviewed_problem(recognized["q1"], "choice")
    if failure == "edited_stem":
        changed = annotate_major_question_structures({"q1": {**problem,
            "stem": stem.replace("Input: 3", "Input: 4"), "criterion": "", "rubric_draft": None}})
        problem = reviewed_problem(changed["q1"], "choice")
    dispatched = stub_oci(monkeypatch)
    if failure == "runner_disabled":
        monkeypatch.setattr(settings, "program_runner_mode", "disabled")
    elif failure == "runtime":
        dispatched.side_effect = None
        dispatched.return_value = RunResult(Case(), False, "7\n", "", 0, exit_reason="runtime_error",
                                             isolation_mode="oci_container", execution_id="rt", request_digest="a" * 64)
    elif failure == "truncated":
        dispatched.side_effect = None
        dispatched.return_value = RunResult(Case(), True, "7\n", "", 0, exit_reason="success", stdout_truncated=True,
                                             isolation_mode="oci_container", execution_id="rt", request_digest="a" * 64)
    elif failure == "unavailable":
        dispatched.side_effect = oci_grading_runner.IsolatedRunnerUnavailable()
    elif failure == "ambiguous_choice":
        stem, candidate = source_question("choice")
        stem = stem.replace("A. `6`", "A. `7`")
        candidate["choices"]["A"] = "7"
        problem = reviewed_problem((await recognize(monkeypatch, stem, candidate))["q1"], "choice")
    scored = stub_process_grading(monkeypatch)
    owner, task, provider = task_with_problem(problem, ["B", "B"])
    run_id = start(owner, task)
    await grading_runs.process_run(run_id=run_id, worker_id="synthetic-stdout",
        registry=registry_for(SimpleNamespace(provider_id=provider.id, model="fixture")))
    rows = grading_repository.list_results_for_run(run_id)
    assert len(rows) == 2
    assert all(row.ai_score is None and "code_output_unavailable" in row.review_reasons for row in rows)
    observed = grading_repository.list_events(run_id, actor_id=owner, messages=(QUESTION_OUTPUT,))
    assert len(observed) == (1 if failure == "ambiguous_choice" else 0)
    assert dispatched.await_count == (1 if failure in {"runtime", "truncated", "unavailable", "ambiguous_choice"} else 0)
    scored.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["choice", "blank", "explanation"])
async def test_recognized_blank_grades_as_zero_with_confidence_metadata(monkeypatch, form):
    stem, candidate = source_question(form)
    problem = reviewed_problem((await recognize(monkeypatch, stem, candidate))["q1"], form)
    owner, task, provider = task_with_problem(problem, [""], answer_flags=["answer_recognition_confidence:1.0"])
    dispatched = stub_oci(monkeypatch)
    scored = stub_process_grading(monkeypatch)
    run_id = start(owner, task)
    await grading_runs.process_run(run_id=run_id, worker_id="synthetic-blank",
        registry=registry_for(SimpleNamespace(provider_id=provider.id, model="fixture")))
    result, = grading_repository.list_results_for_run(run_id)
    assert result.ai_score == 0 and result.result_status == "graded"
    assert result.ai_comment == "No response was submitted."
    assert not result.review_reasons
    dispatched.assert_not_awaited()
    scored.assert_not_awaited()


@pytest.mark.asyncio
async def test_output_grading_still_rejects_unread_blank_with_confidence_metadata():
    from backend.agents.multi_expert import _grade_code_output
    from backend.models import ProblemInfo, StudentAnswerInfo

    problem = ProblemInfo(q_id="q1", number="1", type="推理题",
                          stem="Program output", criterion="", max_score=10)
    answer = StudentAnswerInfo(q_id="q1", number="1", type="推理题", content="",
                               flag=["answer_recognition_confidence:1.0", "recognition_failed"])
    result = await _grade_code_output(problem=problem, answer=answer)
    assert result.synthesis_method == "code_output_unavailable"
    assert result.requires_human_review


@pytest.mark.asyncio
async def test_failed_explanation_retry_keeps_verified_program_output_and_calls_model_again(monkeypatch):
    import httpx
    from backend.llm.providers import SafeRelayProvider

    stem, candidate = source_question("explanation")
    problem = reviewed_problem((await recognize(monkeypatch, stem, candidate))["q1"], "explanation")
    answers = ["Output: 7\nMultiplication gives 6.", "Output: 6\nMultiplication gives 6."]
    owner, task, provider = task_with_problem(problem, answers)
    relay = SafeRelayProvider(ProviderConfig(provider_type="openai", model="fixture",
        api_key="fixture-no-network", wire_protocol="openai_chat_completions"))
    registry = registry_for(relay)
    dispatched = stub_oci(monkeypatch)
    monkeypatch.setattr(math_grading.kb_tool, "retrieve_for_grading", AsyncMock(return_value=[]))
    received = []

    async def upstream(request):
        body = json.loads(request.content)
        assert body["model"] == "fixture"
        prompt = body["messages"][-1]["content"]
        assert "previous_attempt_failure" not in prompt
        answer = json.loads(prompt.split("\nINPUT DATA:\n")[1])["student_answer"]
        received.append(answer)
        if answer == answers[1] and received.count(answer) == 1:
            return httpx.Response(400, json={"error": {"message": "previous_attempt_failure"}})
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop",
            "message": {"content": json.dumps(explanation_response(answer))}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        monkeypatch.setattr(relay, "_relay_client", AsyncMock(return_value=client))
        run_id = start(owner, task)
        await grading_runs.process_run(run_id=run_id, worker_id="synthetic-stdout", registry=registry)
        assert sorted((row.ai_score for row in grading_repository.list_results_for_run(run_id)), key=str) == [10, None]
        assert sorted(received) == sorted(answers)
        retry = start(owner, task, request_id="stdout-failed-only", retry_scope="failed_only")
        await grading_runs.process_run(run_id=retry, worker_id="synthetic-stdout-retry", registry=registry)
        assert received[2:] == [answers[1]]
    assert sorted(row.ai_score for row in grading_repository.list_results_for_run(retry)) == [6, 10]
    dispatched.assert_awaited_once()
    assert not grading_repository.list_events(retry, actor_id=owner, messages=(QUESTION_OUTPUT,))
    manifest = workflow_repository.get_run_setup(retry).input_manifest
    ref, = manifest["programming_artifacts"].values()
    assert ref["origin_run"] == run_id and ref["kind"] == QUESTION_OUTPUT


def test_source_requires_exact_code_and_input_boundaries():
    stem, candidate = source_question("blank", input_quote="Input:  30", stdin=" 30")
    assert bind_code_output(candidate, stem=stem, document=stem).source.stdin == " 30"
    assert bind_code_output({**candidate, "stdin": " 3", "input_quote": "Input:  3"},
                            stem=stem, document=stem).source is None
    changed = stem.replace(PROGRAM, PROGRAM.replace("2 + 1", "4 + 1"))
    assert bind_code_output(candidate, stem=stem, document=changed).source is None
    assert bind_code_output(candidate, stem=stem, document=stem, incomplete=True).source is None
    inline, quoted = source_question("blank", input_quote="If the input is `30`, what does it print?", stdin="30")
    assert bind_code_output(quoted, stem=inline, document=inline).source.stdin == "30"


@pytest.mark.asyncio
async def test_incidental_code_does_not_change_grading(monkeypatch):
    stem, candidate = source_question("blank")
    questions = await recognize(monkeypatch, stem, candidate, question_type="概念题")
    assert "code_output" not in questions["q1"]
    assert {item["target"] for item in requested_major_question_materials(questions)} == {"criterion", "reference_answer"}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["verified", "ambiguous", "disabled", "teacher"])
async def test_incremental_output_answer_is_saved_or_flagged(monkeypatch, mode):
    from backend.agents import incremental_question_preparation as incremental
    from backend.tests.test_incremental_question_preparation import setup, persisted
    stem, candidate = source_question("choice")
    question = (await recognize(monkeypatch, stem, candidate))["q1"]
    question["criterion"] = "Award full credit for selecting the correct option."
    if mode == "teacher":
        question["reference_answer"] = "Teacher's worked answer."
        question["material_provenance"] = {"reference_answer": {"authority": "uploaded_reference"}}
        assert all(t["target"] != "reference_answer" for t in requested_major_question_materials({"q1": question}))
    owner, _, operation, pipeline = await setup(monkeypatch)
    monkeypatch.setattr(incremental, "_extract_problems_call", AsyncMock(return_value={"q1": question}))
    runner = stub_oci(monkeypatch, stdout="9\n" if mode == "ambiguous" else "7\n")
    if mode == "disabled":
        monkeypatch.setattr(settings, "program_runner_mode", "disabled")
    model = AsyncMock(side_effect=AssertionError("No model prediction is allowed for this answer"))
    monkeypatch.setattr(ingest_agent, "ainvoke_with_retry", model)
    await pipeline.run()
    _, rows = persisted(owner, operation)
    result = rows["q1"]
    assert result["criterion"] == question["criterion"]
    warnings = [i for i in result["preparation_issues"] if i["field"] == "answer"]
    if mode in {"ambiguous", "disabled"}:
        assert not result.get("reference_answer") and len(warnings) == 1
        assert warnings[0]["severity"] == "warning" and warnings[0]["details"]["reason"] == "code_output_unavailable"
    else:
        assert not warnings
        assert result["reference_answer"] == (question["reference_answer"] if mode == "teacher" else "B\n\n```text\n7\n```")
    if mode in {"disabled", "teacher"}:
        runner.assert_not_awaited()
    else:
        runner.assert_awaited_once()
    model.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_blank_answer_can_be_completed_without_changing_the_grading_rules(monkeypatch):
    from backend.api import task_preparation as api
    from backend.services.math_grading_context import problem_from_question
    from backend.services.rubric_drafts import saved_draft
    from backend.tests.test_auxiliary_operation_recovery import _claim_auxiliary_operation
    from backend.tests.test_question_preparation_recovery import _RecoveryRegistry
    from backend.tests.test_task_background_workflows import _BackgroundTasks
    stem, candidate = source_question("choice")
    problem = reviewed_problem((await recognize(monkeypatch, stem, candidate))["q1"], "choice")
    owner, task = _seed_task()
    task_facade._replace_draft_questions(task, owner, {"q1": problem}, "synthetic.md")
    original, = assignment_repository.list_questions(task, teacher_id=owner)
    prior = saved_draft(problem_from_question(original))
    registry = _RecoveryRegistry()
    monkeypatch.setattr(task_facade, "_registry_for_owner", lambda _: registry)
    workflow_repository.update_workflow(task, owner_id=owner, question_recognition_provider_id="test-provider")
    receipt = await api.confirm_ai_completion(task_id=task, request=api.ConfirmAICompletionRequest(
        target_ids=["q1:reference_answer"],
        expected_workflow_revision=workflow_repository.get_workflow(task, owner_id=owner).workflow_revision),
        background_tasks=_BackgroundTasks(), current=SimpleNamespace(id=owner), registry=registry)
    runner = stub_oci(monkeypatch)
    model = AsyncMock(side_effect=AssertionError("Unexpected model call"))
    monkeypatch.setattr(ingest_agent, "ainvoke_with_retry", model)
    await api.run_durable_ai_completion(_claim_auxiliary_operation(owner, receipt["job_id"]))
    assert workflow_repository.get_operation(receipt["job_id"], owner_id=owner).status == "done"
    saved, = assignment_repository.list_questions(task, teacher_id=owner)
    assert saved.reference_answer.startswith("B\n") and saved.criterion == original.criterion
    updated = saved_draft(problem_from_question(saved))
    assert updated.plan.part_rubric == prior.plan.part_rubric
    assert updated.plan.adopted_material.reference_answer == saved.reference_answer
    runner.assert_awaited_once()
    model.assert_not_awaited()


@pytest.mark.asyncio
async def test_strict_generation_ignores_unsolicited_explanation_in_the_frozen_rubric(monkeypatch):
    stem, source = source_question("explanation")
    questions = await recognize(monkeypatch, stem, source)
    problem = await generate_problem(monkeypatch, questions, "explanation", allow_partial=False)
    assert problem["rubric_draft"]["plan"]["adopted_material"]["reference_answer"] == "```text\n7\n```"


@pytest.mark.asyncio
async def test_auxiliary_worker_recovers_verified_answer_before_retrying_the_rubric(monkeypatch):
    import asyncio
    from backend.api import task_preparation as api
    from backend.tests.test_auxiliary_operation_recovery import _claim_auxiliary_operation
    from backend.tests.test_question_preparation_recovery import _RecoveryRegistry
    from backend.tests.test_task_background_workflows import _BackgroundTasks

    stem, candidate = source_question("explanation")
    problem = (await recognize(monkeypatch, stem, candidate))["q1"]
    owner, task = _seed_task()
    task_facade._replace_draft_questions(task, owner, {"q1": problem}, "synthetic.md")
    registry = _RecoveryRegistry()
    monkeypatch.setattr(task_facade, "_registry_for_owner", lambda _: registry)
    queued = await api.confirm_ai_completion(task_id=task, request=api.ConfirmAICompletionRequest(
        target_ids=["q1:reference_answer", "q1:criterion"],
        expected_workflow_revision=workflow_repository.get_workflow(task, owner_id=owner).workflow_revision),
        background_tasks=_BackgroundTasks(), current=SimpleNamespace(id=owner), registry=registry)
    runner = stub_oci(monkeypatch)
    definition = rubric_definition(problem, "explanation")
    attempts = []

    async def model(_provider, messages):
        targets = json.loads(messages[-1].content.split("\n", 1)[1])["requested_targets"]
        attempts.append([t["target_id"] for t in targets])
        if len(attempts) == 1:
            raise asyncio.CancelledError
        return LLMResponse(content=json.dumps({"candidates": [
            {**targets[0], "rubric_definition": definition.model_dump(mode="json", exclude_unset=True)},
            {"q_id": "q1", "target": "reference_answer", "target_id": "q1:reference_answer", "text_value": "所以程序打印 6。"},
        ]}), provider="fixture", model="fixture", duration_ms=1)

    monkeypatch.setattr(ingest_agent, "ainvoke_with_retry", model)
    first = _claim_auxiliary_operation(owner, queued["job_id"], worker_id="first")
    with pytest.raises(asyncio.CancelledError):
        await api.run_durable_ai_completion(first)
    workflow_repository.release_operation(first.operation_id, owner_id=owner, worker_id="first", lease_token=first.lease_token)
    await api.run_durable_ai_completion(_claim_auxiliary_operation(owner, queued["job_id"]))
    finished = workflow_repository.get_operation(queued["job_id"], owner_id=owner)
    assert finished.status == "done", finished.error_code
    saved, = assignment_repository.list_questions(task, teacher_id=owner)
    assert saved.reference_answer == "```text\n7\n```" and saved.criterion
    assert attempts == [["q1:criterion"], ["q1:criterion"]]
    runner.assert_awaited_once()


@pytest.mark.asyncio
async def test_unreadable_rubric_preserves_choice_before_first_model_request(monkeypatch):
    from backend.agents import incremental_question_preparation as incremental
    from backend.tests.test_incremental_question_preparation import setup, persisted
    stem, candidate = source_question("choice")
    extracted = await recognize(monkeypatch, stem, candidate)
    owner, _, operation, pipeline = await setup(monkeypatch)
    monkeypatch.setattr(incremental, "_extract_problems_call", AsyncMock(return_value=extracted))
    runner = stub_oci(monkeypatch)
    snapshots = []

    async def malformed(_provider, messages):
        saved = workflow_repository.get_operation(operation.operation_id, owner_id=owner)
        snapshots.append(any(k.endswith(":reference_answer") for k in saved.checkpoint["incremental_unit_artifacts"]))
        return LLMResponse(content="invalid rubric JSON", provider="fixture", model="fixture", duration_ms=1)

    monkeypatch.setattr(ingest_agent, "ainvoke_with_retry", malformed)
    await pipeline.run()
    saved, rows = persisted(owner, operation)
    assert rows["q1"]["reference_answer"] == "B\n\n```text\n7\n```"
    assert not rows["q1"]["criterion"]
    issues = rows["q1"]["preparation_issues"]
    assert any(i["field"] == "rubric" and i["severity"] == "blocking" for i in issues)
    assert not any(i["field"] == "answer" for i in issues)
    assert len(snapshots) >= 3 and all(snapshots)
    assert saved.checkpoint["preparation_counts"]["reference_answers"] == 1
    runner.assert_awaited_once()


@pytest.mark.asyncio
async def test_new_worker_retries_only_rubric_after_choice_was_saved(monkeypatch):
    from backend.agents import incremental_question_preparation as incremental
    from backend.api import task_preparation as api
    from backend.tests.test_incremental_question_preparation import setup, persisted
    from backend.tests.test_question_preparation_recovery import _RecoveryRegistry, _claim

    stem, candidate = source_question("choice")
    extracted = await recognize(monkeypatch, stem, candidate)
    owner, task, operation, pipeline = await setup(monkeypatch)
    extract = AsyncMock(return_value=extracted)
    monkeypatch.setattr(incremental, "_extract_problems_call", extract)
    runner = stub_oci(monkeypatch)
    attempts = []

    async def rubric(_provider, messages):
        request = json.loads(messages[-1].content.split("\n", 1)[1])
        targets = request["requested_targets"]
        attempts.append([t["target_id"] for t in targets])
        if len(attempts) == 1:
            raise ConnectionError("Rubric request interrupted")
        definition = rubric_definition(extracted["q1"], "choice")
        reply = {"candidates": [{**targets[0], "rubric_definition": definition.model_dump(mode="json", exclude_unset=True)}]}
        return LLMResponse(content=json.dumps(reply), provider="fixture", model="fixture", duration_ms=1)

    monkeypatch.setattr(ingest_agent, "ainvoke_with_retry", rubric)
    with pytest.raises(ConnectionError):
        await pipeline.run()
    _, partial = persisted(owner, operation)
    reference = partial["q1"]["reference_answer"]
    assert reference == "B\n\n```text\n7\n```" and not partial["q1"]["criterion"]
    task_facade._fail_operation(task, owner, operation.operation_id, operation.attempt,
        "provider_upstream_unavailable", expected_lease_token=operation.lease_token)
    workflow = workflow_repository.get_workflow(task, owner_id=owner)
    retry = await api.retry_question_preparation(task_id=task, job_id=operation.operation_id,
        request=api.RetryQuestionPreparationRequest(expected_workflow_revision=workflow.workflow_revision),
        background_tasks=None, current=SimpleNamespace(id=owner), registry=_RecoveryRegistry())
    retried = _claim(owner, retry["job_id"], "retry")
    await api.run_durable_question_preparation(retried)
    finished, rows = persisted(owner, retried)
    assert finished.status == "done", finished.error_code
    assert rows["q1"]["reference_answer"] == reference and rows["q1"]["criterion"]
    assert rows["q1"]["rubric_draft"]["plan"]["adopted_material"]["reference_answer"] == reference
    assert attempts == [["q1:criterion"], ["q1:criterion"]]
    extract.assert_awaited_once()
    runner.assert_awaited_once()


async def grade_fixture(monkeypatch, problem, answers, *, stdout, program=PROGRAM):
    dispatched = stub_oci(monkeypatch, stdout=stdout, program=program)
    scored = stub_process_grading(monkeypatch)
    owner, task, provider = task_with_problem(problem, answers)
    run_id = start(owner, task)
    await grading_runs.process_run(run_id=run_id, worker_id="synthetic-stdout",
        registry=registry_for(SimpleNamespace(provider_id=provider.id, model="fixture")))
    identities = workflow_repository.list_student_presentations(task)
    rows = sorted(grading_repository.list_results_for_run(run_id),
                  key=lambda row: int(identities[row.student_id].display_student_id))
    dispatched.assert_awaited_once()
    assert all("code_output_unavailable" in row.review_reasons for row in rows if row.ai_score is None)
    return rows, scored


@pytest.mark.asyncio
@pytest.mark.parametrize(("stdout", "answers", "expected"), [
    ("2 3\n", ["Question 1\n2 3", "Q1\n`2 3`", "Question 2\n2 3",
               "Question 1\n2   3", "Question 1\n2,3", "Question 1\n"], [10, 10, 0, 0, 0, 0]),
    ("Question 1\n2 3\n", ["Question 1\n2 3", "2 3"], [10, 0]),
])
async def test_only_matching_document_heading_can_prefix_the_literal_output(monkeypatch, stdout, answers, expected):
    stem, candidate = source_question("blank")
    question = (await recognize(monkeypatch, stem, candidate))["q1"]
    rows, _ = await grade_fixture(monkeypatch, reviewed_problem(question, "blank"), answers, stdout=stdout)
    assert [row.ai_score for row in rows] == expected


@pytest.mark.asyncio
async def test_choice_with_content_markings_and_conflicting_selection(monkeypatch):
    stem, candidate = source_question("choice")
    question = (await recognize(monkeypatch, stem, candidate))["q1"]
    rows, scored = await grade_fixture(monkeypatch, reviewed_problem(question, "choice"), [
        "B", "B. 7", "b. 七", "选项：ｂ. SEVEN", "B. ７", "seven", "笔迹无法辨认\n(b)",
        "B and A", "b, a", "B. 6", "A. 7", "B. 77", "B seven", "B six",
        "B\n不相关涂写", "A. 6", "", "B. 7 A. 6", "B\nA stray line of notes.", "B a note",
    ], stdout="7\n")
    assert [row.ai_score for row in rows] == [10]*7 + [0, 0, None, None, None, 10, None, 10, 0, 0, 0, 10, 10]
    scored.assert_not_awaited()


@pytest.mark.asyncio
async def test_correct_option_is_bound_to_printed_text_before_reading_student_aliases(monkeypatch):
    stem, candidate = source_question("choice")
    stem = stem.replace("A. `6`", "A. `7.0`")
    candidate["choices"]["A"] = "7.0"
    question = (await recognize(monkeypatch, stem, candidate))["q1"]
    rows, scored = await grade_fixture(monkeypatch, reviewed_problem(question, "choice"), [
        "B", "A", "b. 七", "B. seven", "7", "7.0", "B. 7.0", "A. 7", "七", "B. 7.5",
    ], stdout="7\n")
    assert [row.ai_score for row in rows] == [10, 0, 10, 10, 10, 0, None, None, None, None]
    scored.assert_not_awaited()


@pytest.mark.asyncio
async def test_option_discussed_in_an_explanation_is_not_an_additional_selection(monkeypatch):
    stem, candidate = source_question("choice")
    question = (await recognize(monkeypatch, stem, candidate))["q1"]
    rows, scored = await grade_fixture(monkeypatch, reviewed_problem(question, "choice"), [
        "答案：B\nA 是错误选项",
        "A 是错误选项\n答案：B",
        "答案：B，A 是错误选项",
        "答案：B\n（A）是错误选项",
        "答案：B\n选项 A 不正确",
        "答案：B\nOption A is incorrect.",
        "答案：B\nA is not the correct answer (A).",
        "答案：B\n说明：先检查（A），它不是答案。",
        "答案：B\nA",
        "B 和 A",
        "B. 7\nA. 6",
    ], stdout="7\n")
    assert [row.ai_score for row in rows] == [10] * 8 + [0, 0, 0]
    scored.assert_not_awaited()


@pytest.mark.asyncio
async def test_numeric_option_labels_accept_each_number_notation(monkeypatch):
    stem, candidate = source_question("choice")
    stem = stem.replace("A. `6`", "1. `6`").replace("B. `7`", "2. `7`")
    candidate["choices"] = {"1": "6", "2": "7"}
    question = (await recognize(monkeypatch, stem, candidate))["q1"]
    rows, _ = await grade_fixture(monkeypatch, reviewed_problem(question, "choice"), [
        "2", "二", "TWO", "２. 7", "二. 七", "1", "one", "1. 七", "one and two",
    ], stdout="7\n")
    assert [row.ai_score for row in rows] == [10, 10, 10, 10, 10, 0, 0, None, 0]


@pytest.mark.asyncio
@pytest.mark.parametrize("subset_award", ["2 points", "full credit", "0 points"])
async def test_multiple_choice_applies_the_frozen_missing_option_award(monkeypatch, subset_award):
    program = PROGRAM + "print(8)\n"
    stem, candidate = source_question("choice", code=program)
    stem = stem.replace("What is printed by the given program?", "Which values appear in the output? Select all that apply.")
    stem = stem.replace("A. `6`", "A. `7.0`") + "\nC. `8`"
    candidate["choices"].update(A="7.0", C="8")
    questions = await recognize(monkeypatch, stem, candidate)
    definition = rubric_definition(questions["q1"], "choice").model_dump()
    definition["part_rubric"]["parts"][0]["steps"][0]["criterion"] = (
        f"All correct options: full credit; Any wrong option: 0 points; Partial selection: {subset_award}"
    )
    problem = await generate_problem(monkeypatch, questions, "choice", definition=RubricDefinition.model_validate(definition),
                                     stdout="7\n8\n")
    assert problem["reference_answer"].startswith("B, C\n")
    rows, scored = await grade_fixture(monkeypatch, problem, [
        "BC", "b and c", "b, c", "Ｂ. 七\nｃ. Eight", "B", "C",
        "ABC", "A and B", "B\nA", "B. 8", "",
    ], stdout="7\n8\n", program=program)
    partial = 10 if subset_award == "full credit" else int(subset_award[0])
    assert [row.ai_score for row in rows] == [10]*4 + [partial, partial, 0, 0, 0, None, 0]
    scored.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("multi", [False, True])
async def test_explanation_compares_the_full_stdout_block(monkeypatch, multi):
    program = PROGRAM + "print(8)\n" if multi else PROGRAM
    stem, candidate = source_question("explanation", code=program)
    question = (await recognize(monkeypatch, stem, candidate))["q1"]
    correct = "7\n8" if multi else "7"
    wrong = "7\n9" if multi else "6"
    answers = [
        f"Output: {correct}\nMultiplication gives 6.",
        f"Output:\n{correct}\nMultiplication gives 6.",
        f"Multiplication gives 6.\n输出：\n{correct}",
        f"Output:\n```text\n{correct}\n```\nMultiplication gives 6.",
        f"Output:\n{wrong}\nExplanation: Multiplication gives 6.",
        f"Output:\n{correct}\n9\nMultiplication gives 6.",
        f"Output:\n{correct}\nundecidable note\nMultiplication gives 6.",
        f"Output: {correct}\nOutput: {wrong}\nMultiplication gives 6.",
        "Output:\nExplanation: Multiplication gives 6.",
    ]
    rows, scored = await grade_fixture(monkeypatch, reviewed_problem(question, "explanation"), answers,
                                       stdout=correct + "\n", program=program)
    assert [row.ai_score for row in rows] == [10, 10, 10, 10, 6, 6, None, None, None]
    assert scored.await_count == 6
    assert {step["item_id"]: step["score"] for step in rows[2].ai_steps} == {"trace": 6, "stdout": 4}


@pytest.mark.asyncio
@pytest.mark.parametrize("form,answers", [("choice", ["B", "A"]), ("blank", ["7", "6"])])
async def test_redundant_output_marker_on_single_objective_step_does_not_block_grading(monkeypatch, form, answers):
    stem, candidate = source_question(form)
    questions = await recognize(monkeypatch, stem, candidate)
    question = questions["q1"]
    definition = rubric_definition(question, form).model_dump()
    definition["part_rubric"]["parts"][0]["steps"][0]["code_output"] = True
    if form == "choice":
        definition["part_rubric"]["parts"][0]["steps"][0]["criterion"] = "Select A (6)."
    problem = await generate_problem(monkeypatch, questions, form, definition=RubricDefinition.model_validate(definition))
    assert "Select A (6)" not in problem["criterion"]
    rows, scored = await grade_fixture(monkeypatch, problem, answers, stdout="7\n")
    assert [row.ai_score for row in rows] == [10, 0]
    scored.assert_not_awaited()


@pytest.mark.asyncio
async def test_two_blanks_keep_frozen_teacher_awards_and_never_shift_missing_values(monkeypatch):
    program = PROGRAM + "print(8)\n"
    stem, candidate = source_question("blank", code=program)
    stem = stem.replace("What is printed by the given program?", "依次填写两个空。第一空____，第二空____。")
    question = (await recognize(monkeypatch, stem, candidate))["q1"]
    question["criterion"] = "第一空4分；第二空6分。"
    definition = rubric_definition(question, "blank").model_dump()
    part = definition["part_rubric"]["parts"][0]
    with pytest.raises(ValueError, match="exactly 2 independent point steps"):
        generated_rubric({**question, "criterion": ""}, RubricDefinition.model_validate(definition))
    part["steps"] = [
        {"id": "blank1", "total_pts": 4, "criterion": "第一空正确", "source_quote": "第一空4分"},
        {"id": "blank2", "total_pts": 6, "criterion": "第二空正确", "source_quote": "第二空6分"},
    ]
    part["steps"].reverse()
    with pytest.raises(ValueError, match="must refer only to blank 1"):
        generated_rubric(question, RubricDefinition.model_validate(definition))
    part["steps"].reverse()
    criterion, draft = generated_rubric(question, RubricDefinition.model_validate(definition))
    problem = confirmed_problem(question, criterion, draft.model_dump(mode="json"))
    problem["ai_completion_provenance"] = {}
    rows, scored = await grade_fixture(monkeypatch, problem, [
        "7 9", "7\n9", "0 8", "7 8", "7\n8", "7", "8", "7 9 8", "__ 8", "",
    ], stdout="7\n8\n", program=program)
    assert [row.ai_score for row in rows] == [4, 4, 6, 10, 10, None, None, None, 6, 0]
    assert [(step["item_id"], step["score"]) for step in rows[0].ai_steps] == [("blank1", 4), ("blank2", 0)]
    scored.assert_not_awaited()


@pytest.mark.asyncio
async def test_one_blank_keeps_a_multiline_output_as_one_answer(monkeypatch):
    program = PROGRAM + "print(8)\n"
    stem, candidate = source_question("blank", code=program)
    stem = stem.replace("What is printed by the given program?", "Write the exact output in one blank: ____.")
    question = (await recognize(monkeypatch, stem, candidate))["q1"]
    rows, _ = await grade_fixture(monkeypatch, reviewed_problem(question, "blank"),
                                   ["7\n8", "7 8", "7\n9"], stdout="7\n8\n", program=program)
    assert [row.ai_score for row in rows] == [10, 0, 0]


@pytest.mark.asyncio
async def test_teacher_multi_selection_policy_is_one_funded_step(monkeypatch):
    program = PROGRAM + "print(8, 9)\n"
    stem, candidate = source_question("choice", code=program)
    stem = stem.replace("What is printed by the given program?", "Select all printed values.") + "\nC. `8`"
    candidate["choices"]["C"] = "8"
    question = (await recognize(monkeypatch, stem, candidate))["q1"]
    question["criterion"] = "全部选对满分；错选0分；少选但没有错误选项得四分。"
    criterion, draft = generated_rubric(question, rubric_definition(question, "choice"))
    assert criterion == question["criterion"]
    step, = draft.plan.part_rubric.parts[0].steps
    assert step.code_output and step.total_pts == 10 and step.criterion == criterion
    problem = confirmed_problem(question, criterion, draft.model_dump(mode="json"))
    problem["ai_completion_provenance"] = {}
    rows, scored = await grade_fixture(monkeypatch, problem, ["B", "BC", "AB", ""],
                                      stdout="7\n8 9\n", program=program)
    assert [row.ai_score for row in rows] == [4, 10, 0, 0]
    scored.assert_not_awaited()


@pytest.mark.asyncio
async def test_objective_retry_preserves_verified_output_and_accepted_results(monkeypatch):
    stem, candidate = source_question("choice")
    question = (await recognize(monkeypatch, stem, candidate))["q1"]
    owner, task, provider = task_with_problem(reviewed_problem(question, "choice"), ["B. 7", "B. 6"])
    registry = registry_for(SimpleNamespace(provider_id=provider.id, model="fixture"))
    dispatched = stub_oci(monkeypatch)
    first = start(owner, task)
    await grading_runs.process_run(run_id=first, worker_id="stdout-first", registry=registry)
    assert sorted((row.ai_score for row in grading_repository.list_results_for_run(first)), key=str) == [10, None]
    retry = start(owner, task, request_id="stdout-retry", retry_scope="failed_only")
    await grading_runs.process_run(run_id=retry, worker_id="stdout-retry", registry=registry)
    assert sorted((row.ai_score for row in grading_repository.list_results_for_run(retry)), key=str) == [10, None]
    dispatched.assert_awaited_once()


def test_annotated_selection_keeps_commas_in_the_selected_literal():
    choices = {"A": "6", "B": "7, 8", "C": "8"}
    from backend.services.code_output_answers import submitted_choices

    assert submitted_choices("B. 7, 8", choices) == {"B"}
    assert submitted_choices("B. 7, 8; A", choices) == {"A", "B"}
    assert submitted_choices("B annotation, A", choices) == {"A", "B"}
    assert submitted_choices("B和A", choices) == {"A", "B"}
    assert submitted_choices("答案是 b", choices) == {"B"}
    assert submitted_choices("正确选项为 B", choices) == {"B"}
    assert submitted_choices("The correct answer is B", choices) == {"B"}
    from backend.services.code_output_answers import CodeOutputUnavailable
    with pytest.raises(CodeOutputUnavailable):
        submitted_choices("B or A", choices)
    assert submitted_choices("A stray note.\n`B`", choices) == {"B"}


def test_explanation_labels_inside_an_explicit_output_block_are_literal():
    from backend.services.code_output_answers import explanation_stdout

    result, evidence = explanation_stdout(
        "Output:\n```text\nOutput: 7\nExplanation: 8\n```\nExplanation: here is the trace.",
        "Output: 7\nExplanation: 8\n",
    )
    assert result == "Output: 7\nExplanation: 8\n"
    assert evidence == "student:3"
    assert explanation_stdout("Output: Explanation: 8", "Explanation: 8\n")[0] == "Explanation: 8"


def test_number_spellings_preserve_scalar_option_identity():
    from backend.services.code_output_answers import submitted_choices

    choices = {"A": "22", "B": "-27", "C": "123"}
    assert submitted_choices("A. twenty-two", choices) == {"A"}
    assert submitted_choices("B. negative twenty seven", choices) == {"B"}
    assert submitted_choices("C. one hundred and twenty-three", choices) == {"C"}
    assert submitted_choices("C. 一百二十三", choices) == {"C"}


@pytest.mark.asyncio
async def test_four_blanks_follow_order_and_ignore_answer_line_wrapping(monkeypatch):
    program = "input()\nprint('1 2')\nprint('3 4')\n"
    stem, candidate = source_question("blank", code=program)
    stem = stem.replace("What is printed by the given program?", "Fill in four blanks in order: ___ ___ ___ ___.")
    questions = await recognize(monkeypatch, stem, candidate)
    definition = rubric_definition(questions["q1"], "blank").model_dump()
    definition["part_rubric"]["parts"][0]["steps"] = [
        {"id": f"blank{i}", "criterion": f"Blank {i}", "total_pts": i} for i in range(1, 5)
    ]
    problem = await generate_problem(monkeypatch, questions, "blank", definition=RubricDefinition.model_validate(definition),
                                     stdout="1 2\n3 4\n")
    rows, _ = await grade_fixture(monkeypatch, problem, ["1 2 3 4", "1 x\n3 4", "1 3 4"],
                                   stdout="1 2\n3 4\n", program=program)
    assert [row.ai_score for row in rows] == [10, 8, None]
    assert [(step["item_id"], step["score"]) for step in rows[1].ai_steps] == [
        ("blank1", 1), ("blank2", 0), ("blank3", 3), ("blank4", 4),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["choice", "blank", "explanation"])
async def test_recognition_retains_source_line_endings_and_markdown_delimiters(monkeypatch, form):
    stem, candidate = source_question(form, input_quote="Input: `3`")
    model = {**candidate, "code": candidate["code"].rstrip("\n"), "input_quote": "Input: 3", "stdin": "3\n"}
    recognized = (await recognize(monkeypatch, stem, model))["q1"]["code_output"]
    assert recognized["source"] == candidate


def test_recognized_output_recovers_only_with_one_complete_source_question_and_explicit_form():
    from backend.domain.code_output import bind_recognized_code_output

    bare_stem, source = source_question("blank", input_quote="Input: `3`")
    stem = "**Question 2. Output prediction**\n" + bare_stem
    doc = "**Question 1. Other work**\nExplain.\n\n" + stem + "\n\n**Question 3. Next**\nExplain."
    candidate = {**source, "stdin": "3\n", "input_quote": "Input: 3"}
    def bound(c=candidate, s=stem, d=doc, n="2", partial=False):
        return bind_recognized_code_output(c, stem=s, document=d, number=n, incomplete=partial).source

    assert bound().model_dump() == source
    assert bound({"form": "blank"}).model_dump() == source
    assert bound({}) is None
    assert bound({**candidate, "form": "unknown"}) is None
    assert bound({**candidate, "form": "choice"}) is None
    assert bound({**candidate, "code": "print(0)"}) is None
    assert bound({**candidate, "stdin": "4"}) is None
    assert bound({**candidate, "stdin": " 3"}) is None
    assert bound({**candidate, "input_quote": "Input: 4"}) is None
    assert bound({**candidate, "language": "cpp"}) is None
    assert bound({**candidate, "choices": {"A": "0"}}) is None
    assert bound(n="1") is None
    assert bound(d=doc + "\n" + stem) is None
    assert bound(d=doc.replace("Input: `3`", "Input: 3")) is None
    assert bound(d=doc.replace("Input: `3`", "Input: `3`\nInput: 9")) is None
    assert bound(s=stem+"\nInput: 9", d=stem+"\nInput: 9") is None
    assert bound(s=stem+"\n```python\nprint(9)\n```", d=stem+"\n```python\nprint(9)\n```") is None
    assert bound(partial=True) is None

    choices, chosen = source_question("choice", input_quote="Input: `3`")
    chosen["input_quote"] = "Input: 3"
    assert bind_recognized_code_output({**chosen, "choices": {"A": "7", "B": "6"}},
                                       stem=choices, document=choices, number="1").source is None
    duplicate = choices + "\nA. `6`"
    assert bind_recognized_code_output(chosen, stem=duplicate, document=duplicate, number="1").source is None


@pytest.mark.asyncio
@pytest.mark.parametrize("repaired", [True, False])
async def test_source_conflict_gets_a_real_scoped_transcription_before_review(monkeypatch, repaired):
    stem, gold = source_question("choice")
    conflicting = {**gold, "stdin": "different"}
    first = {"problems": [{"q_id": "q1", "number": "1", "type": "推理题", "stem": stem, "criterion": "",
                           "code_output_candidate": conflicting}]}
    reply = SimpleNamespace(content=json.dumps(first))
    reread = SimpleNamespace(content=json.dumps(gold if repaired else conflicting))
    invoke = AsyncMock(side_effect=[reply, reread])
    monkeypatch.setattr(ingest_agent, "ainvoke_with_retry", invoke)
    rows = await ingest_agent._extract_problems_call(stem, SimpleNamespace(provider_id="fixture"), partial_source=True)
    assert invoke.await_count == 2
    sent = invoke.await_args_list[1].args[1]
    assert stem in sent[-1].content
    assert "different" not in sent[-1].content
    assert (rows["q1"]["code_output"]["source"] is not None) is repaired
    if repaired:
        assert rows["q1"]["code_output"]["source"]["stdin"] == "3"


@pytest.mark.asyncio
@pytest.mark.parametrize("rejection", ["provider_content_blocked", "provider_daily_quota_exceeded"])
async def test_question_recheck_respects_rejection_scope(rejection):
    from backend.agents.question_preparation_agent import _SubmissionSafeProvider
    from backend.llm.providers import ProviderRequestError
    from backend.tools.structured_llm import DailyQuotaError, llm_attempt_budget

    stem, gold = source_question("choice")
    questions = [
        {"number": str(n), "type": "推理题", "stem": f"Question {n}. {stem}",
         "code_output_candidate": {**gold, "stdin": "different"}}
        for n in (1, 2)
    ]
    original = "\n\n".join(q["stem"] for q in questions)
    invoke = AsyncMock(side_effect=[
        SimpleNamespace(content=json.dumps({"problems": questions})),
        ProviderRequestError(rejection, status_code=422 if rejection == "provider_content_blocked" else 429),
        SimpleNamespace(content=json.dumps(gold)),
    ])
    provider = _SubmissionSafeProvider(SimpleNamespace(provider_id="fixture", ainvoke=invoke))
    with llm_attempt_budget():
        if rejection == "provider_daily_quota_exceeded":
            with pytest.raises(DailyQuotaError):
                await ingest_agent._extract_problems_call(original, provider, partial_source=True)
            assert invoke.await_count == 2
            return
        rows = await ingest_agent._extract_problems_call(original, provider, partial_source=True)
    assert invoke.await_count == 3
    assert questions[1]["stem"] in invoke.await_args.args[0][-1].content
    assert [q["stem"] for q in questions] == [q["stem"] for q in rows.values()]
    assert rows["q1"]["code_output"]["source"] is None
    assert rows["q2"]["code_output"]["source"] == gold


@pytest.mark.parametrize("answer,actual,line", [
    ("Question 3  \nIt prints -2. I subtract the odd values and add the even values.  \nThe totals are -5, -1, -4, and -2.", "-2", 2),
    ("Question 3\nOutput: $-2$\nSubtract odd numbers and add even numbers.\nRunning totals: $-5$, $-1$, $-4$, $-2$.", "-2", 2),
    ("Question 3\nIt prints 7.0. I add the values.", "7.0", 2),
])
def test_unambiguous_numeric_output_in_student_explanation(answer, actual, line):
    from backend.services.code_output_answers import explanation_stdout
    assert explanation_stdout(answer, "-2\n", question_number="Q3") == (actual, f"student:{line}")


def test_conflicting_answer_claim_and_literal_dollars_are_preserved():
    from backend.services.code_output_answers import CodeOutputUnavailable, explanation_stdout
    with pytest.raises(CodeOutputUnavailable):
        explanation_stdout("It prints 3. It prints 4.", "3\n")
    assert explanation_stdout("Output: $-2$", "$-2$\n")[0] == "$-2$"


@pytest.mark.asyncio
@pytest.mark.parametrize("criterion, earned", [
    ("a line beginning Output: and reporting 7", False),
    ("Writes the exact final output as `7` on a line beginning `Output:`.", False),
    ("Report the printed output value.", True),
    ("Writes the exact output on a line beginning `Output:` as `7` (i.e. `Output: 7`).", False),
    ("The response identifies the final output as 7 on a line beginning with 'Output:'.", False),
    ("Writes the exact output line `Output: 7` (the final running total after processing 2).", False),
    ("Writes the exact final output as Output: 7.", False),
    ("Writes the exact final output as `Output: 7`.", False),
    ("Writes the exact final output as Output: 7 or in prose.", True),
    ("Writes the final value, for example Output: 7.", True),
    ("Writes the exact output line `Output: 7` or reports the result in prose.", True),
    ("One possible output line is `Output: 7`.", True),
    ("A line beginning Output: is optional.", True),
])
async def test_earned_output_value_obeys_explicit_frozen_line_format(monkeypatch, criterion, earned):
    stem, candidate = source_question("explanation")
    parsed = (await recognize(monkeypatch, stem, candidate))["q1"]
    definition = rubric_definition(parsed, "explanation")
    step = definition.part_rubric.parts[0].steps[-1]
    changed = step.model_copy(update={"criterion": criterion})
    part = definition.part_rubric.parts[0]
    updated = part.model_copy(update={"steps": (*part.steps[:-1], changed)})
    rules = definition.part_rubric.model_copy(update={"parts": (updated,)})
    question = await generate_problem(monkeypatch, {"q1": parsed}, "explanation",
                                      definition=definition.model_copy(update={"part_rubric": rules}))
    answers = ["It prints 7. Multiplication gives 6.", "Output: $7$\nMultiplication gives 6."]
    owner, task, provider = task_with_problem(question, answers)
    stub_oci(monkeypatch)
    stub_process_grading(monkeypatch)
    run_id = start(owner, task)
    await grading_runs.process_run(run_id=run_id, worker_id="format",
        registry=registry_for(SimpleNamespace(provider_id=provider.id, model="fixture")))
    rows = grading_repository.list_results_for_run(run_id)
    assert sorted(r.ai_score for r in rows) == ([6, 10] if not earned else [10, 10])
    if not earned:
        missing = next(r for r in rows if r.ai_score == 6)
        output = next(s for s in missing.ai_steps if s["item_id"] == "stdout")
        assert "Output:" in output["desc"] and output["score"] == 0


def test_frozen_output_allocation_checks_the_original_teacher_quote_before_its_paraphrase():
    from backend.services.code_output_answers import explanation_stdout
    from backend.services.code_output_grading import _result_step, output_step
    from backend.services.part_rubric import PartRubric

    student = "Question 3\nIt prints -2. I subtract the odd values and add the even values."
    value, line = explanation_stdout(student, "-2\n", question_number="3")
    assert value == "-2" and line == "student:2"
    for source_quote, earned in [
        ("2 points for a line beginning Output: and reporting -2", False),
        ("2 points for reporting -2, with or without a label.", True),
    ]:
        rules = PartRubric.model_validate({
            "id": "q3", "label": "3", "stem": "Trace the given program.", "total_pts": 10,
            "parts": [{"id": "p1", "total_pts": 10, "steps": [
                {"id": "output", "code_output": True, "criterion": "Report the value.",
                 "source_quote": source_quote, "total_pts": 2},
                {"id": "explanation", "criterion": "Trace the loop.", "total_pts": 8},
            ], "alternative": {"deduct_per_error": 1}}],
        })
        with output_step(SimpleNamespace(part_rubric=rules, plan_id="p"), correct=True,
                         evidence=line, language="en", answer=student):
            assert _result_step.get()[3:5] == (earned, line)


@pytest.mark.asyncio
@pytest.mark.parametrize("criterion", [
    "State the correct final output on a line beginning with 'Output:'.",
    "Provide the correct output value of -2.",
    "写出程序的最终输出。",
])
async def test_unflagged_but_unambiguous_stdout_keeps_its_budget(monkeypatch, criterion):
    stem, source = source_question("explanation")
    question = (await recognize(monkeypatch, stem, source))["q1"]
    payload = rubric_definition(question, "explanation").model_dump()
    steps = payload["part_rubric"]["parts"][0]["steps"]
    steps[1].update(code_output=False, criterion=criterion)
    _, draft = generated_rubric(question, RubricDefinition.model_validate(payload))
    bound = draft.plan.part_rubric.parts[0].steps
    assert [(step.id, step.total_pts, step.code_output) for step in bound] == [
        ("trace", 6, False), ("stdout", 4, True)]
    assert bound[1].follow_through_pts == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("description", ["Explain why this output follows.", "Provide the correct output."])
async def test_competing_or_ambiguous_explanation_steps_request_targeted_repair(monkeypatch, description):
    stem, source = source_question("explanation")
    question = (await recognize(monkeypatch, stem, source))["q1"]
    payload = rubric_definition(question, "explanation").model_dump()
    for step in payload["part_rubric"]["parts"][0]["steps"]:
        step.update(code_output=False, criterion=description)
    with pytest.raises(ValueError, match="exactly one independent final stdout step"):
        generated_rubric(question, RubricDefinition.model_validate(payload))
