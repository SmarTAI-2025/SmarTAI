"""Teacher source protection and edit direction at the public save endpoints."""
import json

import pytest

from backend.db import assignment_repository
from backend.services.math_grading_context import problem_from_question
from backend.services.question_material_edits import answer_sections, missing_answer_parts, semantic_text_edits
from backend.services.rubric_drafts import saved_draft
from backend.tests.test_question_stem_save import (
    Provider, current, edit, response, run_once, status, submit, worker,
)


def criterion_reply(rule):
    values = json.loads(response(rule=rule))
    return json.dumps({"candidates": [row for row in values["candidates"] if row["target"] == "criterion"]})


@pytest.mark.asyncio
@pytest.mark.parametrize("answer,rubric", [(False, False), (True, False), (False, True), (True, True)])
@pytest.mark.parametrize("background", [False, True], ids=["put", "worker"])
async def test_type_edit_updates_only_the_affected_materials(edit, monkeypatch, answer, rubric, background):
    _, task, revision, client = edit
    original = current(edit)
    updated_answer = "Six equal groups of seven contain 42 objects."
    updated_rule = "Award full credit for explaining equal groups."
    targets = [field for field, needed in (("reference_answer", answer), ("criterion", rubric)) if needed]
    candidates = json.loads(response(updated_answer, updated_rule))["candidates"]
    replies = [json.dumps({"answer": answer, "rubric": rubric, "execution": False})]
    if targets:
        replies.append(json.dumps({"candidates": [item for item in candidates if item["target"] in targets]}))
    provider = Provider(replies)
    running = worker(monkeypatch, provider)
    path = f"/tasks/{task}/problems/q1"
    if background:
        data = {"field": "type", "value": "concept", "expected_workflow_revision": revision}
        receipt = client.post(path + "/material-save", json=data)
        assert receipt.status_code == 202 and receipt.json()["type"] == "concept"
        assert client.post(path + "/material-save", json=data).json()["id"] == receipt.json()["id"]
        await run_once(running)
        assert status(edit)["status"] == "done", status(edit)
    else:
        result = client.put(path, json={"type": "concept", "expected_workflow_revision": revision})
        assert result.status_code == 200, result.text
    assert len(provider.calls) == (2 if targets else 1)
    assessment = json.loads(provider.calls[0][1].content)
    assert assessment["edited_fields"] == {"type": "概念题"}
    assert assessment["previous"]["type"] == "计算题" and assessment["previous"]["stem"] == original.stem
    if targets:
        generation = json.loads(provider.calls[1][1].content.split("\n", 1)[1])
        assert [item["target"] for item in generation["requested_targets"]] == targets
        assert generation["known_problems"][0]["type"] == "概念题"
        if not answer:
            assert generation["known_problems"][0]["existing_reference_answer"] == original.reference_answer
        if not rubric:
            assert generation["known_problems"][0]["existing_criterion"] == original.criterion
    saved = current(edit)
    assert saved.type == "概念题" and saved.version == original.version + 1
    assert saved.source["presentation"]["review_status"] == "edited"
    assert saved.reference_answer == (updated_answer if answer else original.reference_answer)
    if rubric:
        assert updated_rule in saved.criterion
        assert saved_draft(problem_from_question(saved)).plan.adopted_material.reference_answer == saved.reference_answer
    else:
        assert saved.criterion == original.criterion


@pytest.mark.asyncio
async def test_switching_to_and_from_programming_uses_the_new_types_scoring_rules(edit, monkeypatch):
    owner, task, revision, client = edit
    assignment_repository.update_question(task, teacher_id=owner, q_id="q1", expected_version=current(edit).version,
        stem="Implement square(x) for an integer x.")
    answer = "Multiply x by itself.\n```python\ndef square(x): return x*x\n```"
    provider = Provider(['{"answer":true,"rubric":true,"execution":false}',
                         response(answer, "Return the square of x.", test_points=4)])
    data = {"field": "type", "value": "programming", "expected_workflow_revision": revision}
    assert client.post(f"/tasks/{task}/problems/q1/material-save", json=data).status_code == 202
    await run_once(worker(monkeypatch, provider))
    assert status(edit)["status"] == "done", status(edit)
    saved = current(edit)
    draft = saved_draft(problem_from_question(saved))
    assert saved.reference_answer == answer and saved.type == "编程题"
    assert [step.total_pts for step in draft.plan.part_rubric.parts[0].steps if step.test_suite] == [4]
    assert "test_suite" in provider.calls[-1][0].content
    provider = Provider(['{"answer":false,"rubric":true,"execution":false}', criterion_reply("Explain squaring x.")])
    data.update(value="concept", expected_workflow_revision=status(edit)["workflow_revision"])
    assert client.post(f"/tasks/{task}/problems/q1/material-save", json=data).status_code == 202
    await run_once(worker(monkeypatch, provider))
    assert status(edit)["status"] == "done", status(edit)
    saved = current(edit)
    draft = saved_draft(problem_from_question(saved))
    assert saved.type == "概念题" and saved.reference_answer == answer
    assert not any(step.test_suite for step in draft.plan.part_rubric.parts[0].steps)
    assert "required_programming_test_points" not in provider.calls[-1][1].content


@pytest.mark.asyncio
async def test_type_change_supplements_a_teacher_answer_without_replacing_it(edit, monkeypatch):
    owner, task, revision, client = edit
    original = "42"
    assignment_repository.update_question(task, teacher_id=owner, q_id="q1", expected_version=current(edit).version,
        reference_answer=original, source={"presentation": {"ai_completion_provenance": {"criterion": {}}}})
    supplement = "Six groups of seven contain 42 objects."
    candidate = json.loads(response(answer=supplement))["candidates"][0]
    provider = Provider(['{"answer":true,"rubric":false,"execution":false}', json.dumps({"candidates": [candidate]})])
    running = worker(monkeypatch, provider)
    data = {"field": "type", "value": "concept", "expected_workflow_revision": revision}
    assert client.post(f"/tasks/{task}/problems/q1/material-save", json=data).status_code == 202
    await run_once(running)
    assert status(edit)["status"] == "done", status(edit)
    saved = current(edit)
    assert saved.reference_answer == original + "\n\n" + supplement
    assert saved.source["presentation"]["teacher_material_supplements"]["reference_answer"]["original"] == original
    assert "additional solution material" in provider.calls[1][1].content


@pytest.mark.asyncio
async def test_type_change_reinterprets_the_supplied_criterion_and_preserves_teacher_text(edit, monkeypatch):
    owner, task, revision, client = edit
    original = current(edit)
    assignment_repository.update_question(task, teacher_id=owner, q_id="q1", expected_version=original.version,
                                          source={"presentation": {}})
    rule = "Recognize 42 as the product of six groups of seven."
    provider = Provider(['{"answer":false,"rubric":true,"execution":false}', criterion_reply(rule)])
    running = worker(monkeypatch, provider)
    assert client.post(f"/tasks/{task}/problems/q1/material-save", json={
        "field": "type", "value": "concept", "expected_workflow_revision": revision,
    }).status_code == 202
    await run_once(running)
    assert status(edit)["status"] == "done", status(edit)
    saved = current(edit)
    assert (saved.criterion, saved.reference_answer) == (original.criterion, original.reference_answer)
    draft = saved_draft(problem_from_question(saved))
    assert draft.plan.part_rubric.parts[0].steps[0].criterion == rule
    assert "criterion" not in saved.source["presentation"].get("ai_completion_provenance", {})


@pytest.mark.asyncio
async def test_type_assessment_failure_keeps_the_original_and_can_retry(edit, monkeypatch):
    _, task, revision, client = edit
    original = current(edit)
    path = f"/tasks/{task}/problems/q1/material-save"
    data = {"field": "type", "value": "concept", "expected_workflow_revision": revision}
    assert client.post(path, json={**data, "value": "unknown"}).status_code == 422
    receipt = client.post(path, json=data).json()
    await run_once(worker(monkeypatch, None))
    assert status(edit)["error_code"] == "no_provider_configured" and status(edit)["type"] == "concept"
    assert current(edit) == original
    retry = client.post(path, json={**data, "retry_of": receipt["id"]})
    assert retry.status_code == 202
    await run_once(worker(monkeypatch, Provider(['{"answer":false,"rubric":false,"execution":false}'])))
    assert current(edit).type == "概念题"


def test_same_type_alias_saves_without_a_model(edit, monkeypatch):
    _, task, revision, client = edit
    worker(monkeypatch, None)
    original = current(edit)
    result = client.put(f"/tasks/{task}/problems/q1", json={"type": "calculation", "expected_workflow_revision": revision})
    assert result.status_code == 200, result.text
    saved = current(edit)
    assert (saved.type, saved.criterion, saved.reference_answer) == (original.type, original.criterion, original.reference_answer)


@pytest.mark.asyncio
@pytest.mark.parametrize("uncertain_charge", [False, True])
async def test_unusable_wording_assessment_runs_normal_material_checks_only_after_a_known_response(edit, monkeypatch, uncertain_charge):
    from backend.tools.structured_llm import StructuredOutputInvalidError
    from backend.services import question_material_edits

    async def invalid_assessment(*args, **kwargs):
        error = StructuredOutputInvalidError("Invalid impact response")
        error.submission_may_exist = uncertain_charge
        raise error
    monkeypatch.setattr(question_material_edits, "structured_llm_call", invalid_assessment)
    provider = Provider([response(answer="Six groups of seven make 42.", rule="Award credit for explaining the groups.")])
    submit(edit, stem="Calculate 6 × 7 and explain the groups.")
    await run_once(worker(monkeypatch, provider))
    if uncertain_charge:
        assert status(edit)["error_code"] == "provider_submit_uncertain"
        assert not provider.calls
        return
    assert status(edit)["status"] == "done"
    updated = current(edit)
    assert "explain the groups" in updated.stem and "explaining" in updated.criterion
    assert updated.reference_answer == "Six groups of seven make 42."


@pytest.mark.asyncio
async def test_display_edit_does_not_resolve_a_provider_or_replace_materials(edit, monkeypatch):
    owner, task, _, _ = edit
    assignment_repository.update_question(task, teacher_id=owner, q_id="q1", expected_version=current(edit).version,
                                          stem="计算六乘七的结果")
    before = current(edit)
    submit(edit, stem=before.stem + "。")
    await run_once(worker(monkeypatch, None))
    assert status(edit)["status"] == "done", status(edit)
    after = current(edit)
    assert after.stem == before.stem + "。"
    assert (after.reference_answer, after.criterion) == (before.reference_answer, before.criterion)


@pytest.mark.asyncio
async def test_teacher_answer_is_never_a_regeneration_target(edit, monkeypatch):
    owner, task, _, _ = edit
    teacher = "Six groups of seven contain 42 items."
    assignment_repository.update_question(task, teacher_id=owner, q_id="q1", expected_version=current(edit).version,
        reference_answer=teacher, source={"presentation": {
            "material_provenance": {"reference_answer": {"authority": "uploaded_reference"}},
            "ai_completion_provenance": {"criterion": {"source_kind": "ai_generated"}}}})
    provider = Provider(['{"answer":false,"rubric":true,"execution":false}',
                         criterion_reply("Give credit for multiplication and 42.")])
    submit(edit, stem="Calculate 6 × 7 and explain the multiplication.")
    await run_once(worker(monkeypatch, provider))
    assert status(edit)["status"] == "done", status(edit)
    question = current(edit)
    assert question.reference_answer == teacher and len(provider.calls) == 2
    targets = json.loads(provider.calls[-1][1].content.split("\n", 1)[1])["requested_targets"]
    assert [item["target"] for item in targets] == ["criterion"]
    assert "reference_answer" not in question.source["presentation"]["ai_completion_provenance"]
    assert saved_draft(problem_from_question(question)).plan.adopted_material.reference_answer == teacher


@pytest.mark.asyncio
async def test_manual_answer_updates_only_generated_rubric_without_an_existing_draft(edit, monkeypatch):
    _, task, version, client = edit
    before = current(edit)
    teacher = "Count six groups of seven. There are 42 objects."
    payload = {"field": "reference_answer", "value": teacher, "expected_workflow_revision": version}
    url = f"/tasks/{task}/problems/q1/material-save"
    receipt = client.post(url, json=payload)
    assert receipt.status_code == 202
    assert client.post(url, json=payload).json()["id"] == receipt.json()["id"]
    assert status(edit)["reference_answer"] == teacher
    provider = Provider([criterion_reply("Award credit for six groups and a final count of 42.")])
    await run_once(worker(monkeypatch, provider))
    assert status(edit)["status"] == "done", status(edit)
    question = current(edit)
    assert question.stem == before.stem and question.reference_answer == teacher
    assert "six groups" in question.criterion and len(provider.calls) == 1
    assert "reference_answer" not in question.source["presentation"]["ai_completion_provenance"]


def test_missing_parts_preserve_existing_teacher_solution():
    structure = {"subparts": [{"label": "(a)"}, {"label": "(b)"}]}
    teacher = "(a) Original method and result."
    assert missing_answer_parts(teacher, structure) == ("(b)",)
    sections = answer_sections("(a) A different solution.\n(b) New result.", structure)
    assert sections["(b)"] == "(b) New result."


@pytest.mark.parametrize("old,new", [("n", "n!"), ("3.5", "35"), ("x < 2", "x ≤ 2"),
    ('Print "a." exactly.', 'Print "a" exactly.'), ("Print 'a  b'", "Print 'a b'"), ("`n!`", "`n`")])
def test_semantic_tokens_survive_display_comparison(old, new):
    assert semantic_text_edits({"stem": old}, {"stem": new}) == {"stem"}


@pytest.mark.parametrize("old,new", [
    ("设甲为 4，计算甲!", "设甲为 4，计算甲"),
    ("写出甲乙!", "写出甲乙"),
    ("Read a regex pattern:\nfoo.", "Read a regex pattern:\nfoo"),
    (r'打印 "he said \"two  spaces\""', r'打印 "he said \"two spaces\""'),
])
def test_math_and_literal_punctuation_requires_material_review(old, new):
    assert semantic_text_edits({"stem": old}, {"stem": new}) == {"stem"}


def test_punctuation_around_a_preserved_program_does_not_change_meaning():
    code = "\n```python\nprint('x!')\n```"
    assert not semantic_text_edits({"stem": "运行下面程序" + code}, {"stem": "运行下面程序。" + code})
    assert semantic_text_edits({"stem": code}, {"stem": code.replace("x!", "x")})


@pytest.mark.asyncio
async def test_triple_edit_is_atomic_and_full_task_uses_the_new_reference_with_no_initial_cases(edit, monkeypatch):
    from backend.models import TestCase
    from backend.services import grading_adapter, task_facade
    from backend.services.programming_materials import material_problem, resolve_generated_outputs
    from backend.services.programming_runs import _reference
    from backend.tests.test_programming_question_edit import DOUBLE, TRIPLE, provider_for

    owner, task, revision, client = edit
    stem = "Implement scale(x). The input x is an integer. Return x * 2."
    answer = "Return x * 3."
    assignment_repository.update_question(task, teacher_id=owner, q_id="q1", expected_version=current(edit).version,
        type="编程题", stem=stem, reference_answer="Return x * 2.", source={"presentation": {
            "solution_code": DOUBLE, "material_provenance": {"solution_code": {"source_kind": "uploaded_code"}},
            "ai_completion_provenance": {"reference_answer": {"source_kind": "ai_generated"}}}})
    saved = client.put(f"/tasks/{task}/problems/q1", json={"expected_workflow_revision": revision,
        "criterion": "Returns the correct value: 10 points.", "programming_scoring": {"test_points": 0, "input_rules": ""}})
    assert saved.status_code == 200, saved.text
    edit = owner, task, saved.json()["workflow_revision"], client
    policy = current(edit).criterion
    replies = provider_for({"reference_answer": answer}, {"solution_code": TRIPLE}).responses
    provider = Provider(replies)
    submit(edit, stem=stem.replace("* 2", "* 3"))
    await run_once(worker(monkeypatch, provider))
    assert status(edit)["status"] == "done", status(edit)
    question = current(edit)
    assert question.reference_answer == answer and question.criterion == policy
    assert not question.test_cases and len(provider.calls) == 2
    full = task_facade.get_task(task_id=task, owner_id=owner)["problem_data"]["q1"]
    assert full["solution_code"] == DOUBLE and full["programming_reference_binding"]["generated_code"] == TRIPLE
    assert _reference(material_problem(full)) == TRIPLE
    grading = grading_adapter.build_problem_store([question])["q1"]
    descriptor = grading["_math_rubric_source"]["presentation"]["programming_reference_binding"]
    assert descriptor == full["programming_reference_binding"]
    probes = [TestCase(io_mode="function", function_args=[i]) for i in range(10)]
    assert (await resolve_generated_outputs(full, probes))[4].expected_return == "12"


def test_changed_prose_in_whole_form_updates_echoed_ai_materials(edit, monkeypatch):
    _, task, version, client = edit
    before = current(edit)
    provider = Provider([response()])
    worker(monkeypatch, provider)
    saved = client.put(f"/tasks/{task}/problems/q1", json={
        "stem": "Calculate 6 × 8.", "reference_answer": before.reference_answer, "criterion": before.criterion,
        "expected_workflow_revision": version})
    assert saved.status_code == 200, saved.text
    assert "48" in current(edit).criterion and current(edit).reference_answer == "6 × 8 = 48."
    assert len(provider.calls) == 1


def test_clients_cannot_choose_the_reference_or_the_semantic_impact(edit):
    _, task, revision, client = edit
    before = current(edit)
    for key, value in (("programming_reference_binding", {"field": "solution_code"}),
                       ("reuse_scoring_rules", True), ("programming_semantic_fields", [])):
        rejected = client.put(f"/tasks/{task}/problems/q1", json={
            "expected_workflow_revision": revision, "reference_answer": "4", key: value})
        assert rejected.status_code == 422
    assert current(edit) == before


def test_ordinary_given_program_and_input_are_rebound_to_edited_text():
    from backend.domain.code_output import bind_code_output, rebind_edited_code_output
    from backend.tests.test_code_output_grading import source_question
    stem, candidate = source_question("blank")
    before = bind_code_output(candidate, stem=stem, document=stem)
    after = rebind_edited_code_output(before.model_dump(), stem.replace("* 2", "* 3").replace("Input: 3", "Input: 4"), original_stem=stem)
    assert "* 3" in after.source.code and after.source.stdin == "4"
    assert rebind_edited_code_output(before.model_dump(), stem + "\nInput: 5", original_stem=stem).source is None


@pytest.mark.asyncio
@pytest.mark.parametrize("edit_kind", ["new_program", "ambiguous_input", "teacher_answer"])
async def test_output_edit_publishes_only_current_or_teacher_answer(edit, monkeypatch, edit_kind):
    from backend.domain.code_output import bind_code_output
    from backend.tests.test_code_output_grading import source_question, stub_oci, PROGRAM
    owner, task, _, _ = edit
    stem, source = source_question("blank")
    descriptor = bind_code_output(source, stem=stem, document=stem)
    provenance = {"criterion": {"source_kind": "ai_generated"}}
    if edit_kind != "teacher_answer":
        provenance["reference_answer"] = {"source_kind": "ai_generated"}
    assignment_repository.update_question(task, teacher_id=owner, q_id="q1", expected_version=current(edit).version,
        type="推理题", stem=stem, reference_answer="7", criterion="Identify the printed value.",
        source={"presentation": {"code_output": descriptor.model_dump(), "ai_completion_provenance": provenance}})
    changed = PROGRAM.replace("2 + 1", "3 + 1")
    new_stem = stem + "\nInput: 4" if edit_kind == "ambiguous_input" else stem.replace(PROGRAM, changed)
    runner = stub_oci(monkeypatch, program=changed, stdout="10\n")
    provider = Provider([criterion_reply("Identify the printed value.")])
    submit(edit, stem=new_stem)
    await run_once(worker(monkeypatch, provider))
    assert status(edit)["status"] == "done", status(edit)
    result = current(edit)
    assert result.reference_answer == {"new_program": "```text\n10\n```", "ambiguous_input": "",
                                       "teacher_answer": "7"}[edit_kind]
    if edit_kind == "new_program":
        presentation = result.source["presentation"]
        assert presentation["ai_completion_provenance"]["reference_answer"]["source_kind"] == "ai_generated"
        assert presentation["rubric_draft"]["plan"]["adopted_material"]["reference_answer"] == result.reference_answer
        runner.assert_awaited_once()
    else:
        runner.assert_not_awaited()


@pytest.mark.asyncio
async def test_teacher_result_receives_only_the_requested_missing_derivation(edit, monkeypatch):
    owner, task, _, _ = edit
    assignment_repository.update_question(task, teacher_id=owner, q_id="q1", expected_version=current(edit).version,
        reference_answer="42", source={"presentation": {"ai_completion_provenance": {"criterion": {}}}})
    new_stem = "Calculate 6 × 7. Show your work."
    explanation = "Adding six groups of seven gives forty-two."
    provider = Provider(['{"answer":true,"rubric":true,"execution":false}',
                         response(explanation, "Award credit for adding six groups of seven.")])
    submit(edit, stem=new_stem)
    await run_once(worker(monkeypatch, provider))
    assert status(edit)["status"] == "done", status(edit)
    after = current(edit)
    assert after.reference_answer == "42\n\n" + explanation
    assert after.source["presentation"]["teacher_material_supplements"]["reference_answer"]["original"] == "42"
    assert "reference_answer" not in after.source["presentation"]["ai_completion_provenance"]
    assert "only the missing derivation" in provider.calls[-1][1].content


def test_edited_program_input_and_grading_form_stay_bound_to_the_whole_question():
    from backend.domain.code_output import bind_code_output, rebind_edited_code_output
    from backend.tests.test_code_output_grading import source_question
    old, candidate = source_question("blank", input_quote="Input:\n3\n4", stdin="3\n4")
    previous = bind_code_output(candidate, stem=old, document=old)
    def rebind(stem):
        return rebind_edited_code_output(previous.model_dump(), stem, original_stem=old).source
    assert rebind(old + "\n5").stdin == "3\n4\n5"
    assert rebind(old.replace("3\n4", "3\n5")).stdin == "3\n5"
    assert rebind(old + "\nInput: 5") is None
    changed = old.replace("given program?", "given program? Explain how the program reaches the output.")
    assert rebind(changed) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("matched", [False, True], ids=["obsolete-blank", "current-explanation"])
async def test_display_edit_preserves_only_the_original_grading_form(edit, monkeypatch, matched):
    from backend.domain.code_output import bind_code_output, stem_digest
    from backend.tests.test_code_output_grading import source_question

    owner, task, _, _ = edit
    actual_stem, _ = source_question("explanation")
    previous_stem, candidate = source_question("explanation" if matched else "blank")
    descriptor = bind_code_output(candidate, stem=previous_stem, document=previous_stem)
    assignment_repository.update_question(
        task, teacher_id=owner, q_id="q1", expected_version=current(edit).version,
        type="推理题", stem=actual_stem, source={"presentation": {"code_output": descriptor.model_dump()}},
    )
    edited_stem = actual_stem.replace("reaches the output.", "reaches the output")
    assert not semantic_text_edits({"stem": actual_stem}, {"stem": edited_stem})
    submit(edit, stem=edited_stem)
    await run_once(worker(monkeypatch, None))
    assert status(edit)["status"] == "done", status(edit)
    saved = current(edit).source["presentation"]["code_output"]
    assert saved["stem_sha256"] == stem_digest(edited_stem)
    assert saved["source"] == (candidate if matched else None)
