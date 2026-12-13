import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend.auth import create_token
from backend.db import assignment_repository, workflow_repository
from backend.main import create_app
from backend.services import question_stem_save, task_facade
from backend.services.math_grading_context import problem_from_question
from backend.services.rubric_drafts import saved_draft
from backend.services.workflow_worker import WorkflowWorker
from backend.tests.test_question_material_format_repair import Provider
from backend.tests.test_task_background_workflows import _seed_task


OLD_STEM = "Calculate 6 × 7."
NEW_STEM = "Calculate 6 × 8."
ANSWER = "6 × 8 = 48."
RULE = "Give full credit for the result 48."


def response(answer=ANSWER, rule=RULE, test_points=0):
    steps = [{"id": "result", "criterion": rule, "total_pts": 10 - test_points}]
    if test_points:
        steps.append({"id": "tests", "criterion": "Pass the functional tests.",
                      "total_pts": test_points, "test_suite": True})
    return json.dumps({"candidates": [
        {"target_id": "q1:reference_answer", "q_id": "q1", "target": "reference_answer",
         "text_value": answer},
        {"target_id": "q1:criterion", "q_id": "q1", "target": "criterion",
         "rubric_definition": {"part_rubric": {"total_pts": 10, "parts": [
             {"id": "p1", "label": None, "total_pts": 10,
              "steps": steps,
              "alternative": {"deduct_per_error": 1}},
         ]}}},
    ]})


@pytest.fixture
def edit():
    owner, task = _seed_task()
    assignment_repository.add_question(
        task, teacher_id=owner, q_id="q1", order_index=0, number="1",
        type="计算题", stem=OLD_STEM, criterion="Give full credit for 42.",
        max_score=10, reference_answer="6 × 7 = 42.",
        source={"presentation": {"ai_completion_provenance": {
            "reference_answer": {"source_kind": "ai_generated"},
            "criterion": {"source_kind": "ai_generated"},
        }}},
    )
    workflow = workflow_repository.update_workflow(task, owner_id=owner, presentation_status="problems_ready")
    client = TestClient(create_app(), headers={"Authorization": "Bearer " + create_token(owner, "teacher")})
    return owner, task, workflow.workflow_revision, client


def current(edit):
    owner, task, _, _ = edit
    return assignment_repository.list_questions(task, teacher_id=owner)[0]


def submit(edit, **extra):
    _, task, revision, client = edit
    result = client.post(f"/tasks/{task}/problems/q1/stem-save", json={
        "stem": NEW_STEM, "expected_workflow_revision": revision, **extra,
    })
    assert result.status_code == 202, result.text
    return result.json()


def status(edit):
    _, task, _, client = edit
    result = client.get(f"/tasks/{task}/question-stem-saves")
    assert result.status_code == 200, result.text
    return result.json()[0]


def worker(monkeypatch, provider):
    monkeypatch.setattr(task_facade, "_registry_for_owner", lambda owner: None)
    monkeypatch.setattr(question_stem_save, "resolve_stage_provider_route", lambda **_: SimpleNamespace(provider=provider))
    return WorkflowWorker(handlers={question_stem_save.QUESTION_STEM_SAVE_OPERATION: question_stem_save.run})


async def run_once(worker):
    assert await worker.poll_once() == 1
    await asyncio.wait_for(asyncio.gather(*worker._in_flight), 5)


@pytest.mark.asyncio
@pytest.mark.parametrize(("route", "patch"), [
    ("stem-save", {"stem": NEW_STEM}),
    ("material-save", {"field": "reference_answer", "value": ANSWER}),
])
async def test_manual_save_wakes_idle_worker_on_commit(edit, monkeypatch, route, patch):
    import httpx
    _, task, revision, client = edit
    idle, handled = asyncio.Event(), asyncio.Event()

    async def handle(ctx):
        await ctx.complete(status="done", summary={})
        handled.set()

    runner = WorkflowWorker(handlers={question_stem_save.QUESTION_STEM_SAVE_OPERATION: handle}, poll_seconds=600)
    poll = runner.poll_once
    async def poll_once():
        result = await poll()
        idle.set()
        return result
    monkeypatch.setattr(runner, "poll_once", poll_once)
    client.app.state.workflow_worker = runner
    loop = asyncio.create_task(runner.run_forever())
    try:
        await asyncio.wait_for(idle.wait(), 5)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app), base_url="http://test") as api:
            response = await api.post(f"/tasks/{task}/problems/q1/{route}", headers=client.headers,
                                      json={**patch, "expected_workflow_revision": revision})
        assert response.status_code == 202
        await asyncio.wait_for(handled.wait(), 5)
    finally:
        runner.stop()
        await asyncio.wait_for(loop, 5)
        await runner.shutdown()


@pytest.mark.asyncio
async def test_saves_all_fields_once_after_duplicate_and_reloaded_status(edit, monkeypatch):
    began = asyncio.Event()
    release = asyncio.Event()

    class SlowProvider(Provider):
        async def ainvoke(self, messages):
            began.set()
            await release.wait()
            return await super().ainvoke(messages)

    provider = SlowProvider([response()])
    running = worker(monkeypatch, provider)
    publish = task_facade.publish_linked_question_edit
    loop = asyncio.get_running_loop()

    def publish_from_thread(*args, run_async):
        async def check_rubric_bridge():
            from backend.llm.concurrency import _review_save
            assert asyncio.get_running_loop() is loop and _review_save.get()
        run_async(check_rubric_bridge)
        return publish(*args, run_async=run_async)

    monkeypatch.setattr(task_facade, "publish_linked_question_edit", publish_from_thread)
    original = current(edit)
    receipt = submit(edit)
    assert receipt["status"] == "pending"
    assert submit(edit)["id"] == receipt["id"]
    assert await running.poll_once() == 1
    await asyncio.wait_for(began.wait(), 5)
    assert status(edit)["status"] == "running"
    assert current(edit) == original
    assert submit(edit)["id"] == receipt["id"]
    release.set()
    await asyncio.wait_for(asyncio.gather(*running._in_flight), 5)
    saved = status(edit)
    assert saved["status"] == "done", saved
    assert "stem" not in saved
    assert submit(edit) == saved
    assert await running.poll_once() == 0
    assert len(provider.calls) == 1
    after = current(edit)
    draft = saved_draft(problem_from_question(after))
    assert after.version == original.version + 1
    assert after.stem == NEW_STEM
    assert after.reference_answer == ANSWER
    assert RULE in after.criterion and "42" not in after.criterion
    assert draft is not None
    assert draft.plan.original_criterion == after.criterion
    assert draft.plan.effective_criterion == after.criterion
    assert draft.plan.adopted_material.reference_answer == ANSWER
    assert draft.plan.part_rubric.parts[0].steps[0].criterion == RULE
    owner, task, _, _ = edit
    visible = task_facade.get_task(task_id=task, owner_id=owner)["problem_data"]["q1"]
    assert visible["criterion"] == after.criterion and visible["reference_answer"] == ANSWER
    assert "48" in visible["effective_criterion"]


@pytest.mark.asyncio
async def test_failure_leaves_all_fields_and_explicit_retry_is_idempotent(edit, monkeypatch):
    original = current(edit)
    receipt = submit(edit)
    await run_once(worker(monkeypatch, None))
    failed = status(edit)
    assert failed["status"] == "error" and failed["stem"] == NEW_STEM
    assert failed["error_code"] == "no_provider_configured"
    assert current(edit) == original
    assert submit(edit) == failed
    retry = submit(edit, retry_of=receipt["id"])
    assert retry["id"] != receipt["id"]
    assert submit(edit, retry_of=receipt["id"]) == retry
    await run_once(worker(monkeypatch, Provider([response()])))
    assert status(edit)["status"] == "done"


@pytest.mark.asyncio
async def test_linked_save_clears_preparation_failure_only_after_valid_rules(edit, monkeypatch):
    owner, task, _, client = edit
    question = current(edit)
    source = question.source
    source["presentation"]["preparation_issues"] = [{
        "issue_id": "check-formula", "q_id": "q1", "field": "stem", "code": "recognition_needs_review",
        "status": "open", "severity": "warning", "details": {"reason": "conflicting_printed_formula"},
    }, {
        "issue_id": "check-rubric-source", "q_id": "q1", "field": "rubric", "code": "low_confidence",
        "status": "open", "severity": "warning", "details": {"confidence": 0.3},
    }, {
        "issue_id": "failed-rubric", "q_id": "q1", "field": "rubric", "code": "generation_failed",
        "status": "open", "severity": "blocking", "source_tokens": [],
        "details": {"target": "criterion", "reason": "invalid_structured_rubric"},
    }, {
        "issue_id": "failed-answer", "q_id": "q1", "field": "answer", "code": "generation_failed",
        "status": "open", "severity": "warning", "source_tokens": [], "details": {"target": "reference_answer"},
    }, {
        "issue_id": "review-source", "q_id": "q1", "field": "source", "code": "low_confidence",
        "status": "open", "severity": "warning", "source_tokens": [], "details": {"confidence": 0.4},
    }]
    assignment_repository.update_question(task, teacher_id=owner, q_id="q1",
        expected_version=question.version, reference_answer=ANSWER, source=source)
    assert "question_review_blocked" in task_facade._question_review_blockers([current(edit)])
    receipt = submit(edit)
    await run_once(worker(monkeypatch, None))
    assert status(edit)["status"] == "error"
    assert "question_review_blocked" in task_facade._question_review_blockers([current(edit)])
    submit(edit, retry_of=receipt["id"])
    await run_once(worker(monkeypatch, Provider([response()])))
    assert status(edit)["status"] == "done"
    assert saved_draft(problem_from_question(current(edit))) is not None
    visible = client.get(f"/tasks/{task}").json()["problem_data"]["q1"]
    assert visible["rubric_confirmation_required"] is False
    statuses = {issue["issue_id"]: issue["status"] for issue in visible["preparation_issues"]}
    assert statuses["check-formula"] == "resolved"
    assert statuses["check-rubric-source"] == "open"
    assert visible["review_status"] == "edited"
    assert any(i["issue_id"] == "review-source" and i["status"] == "open" for i in visible["preparation_issues"])
    assert not any(i["issue_id"] in {"failed-rubric", "failed-answer"} and i["status"] == "open"
                   for i in visible["preparation_issues"])
    assert task_facade._question_review_blockers([current(edit)]) == []


@pytest.mark.asyncio
async def test_concurrent_teacher_edit_prevents_late_model_overwrite(edit, monkeypatch):
    owner, task, revision, _ = edit
    original = current(edit)
    submit(edit)

    class ConcurrentProvider(Provider):
        async def ainvoke(self, messages):
            task_facade.update_problem(task_id=task, owner_id=owner, q_id="q1",
                                       patch={"number": "2"}, expected_revision=revision)
            return await super().ainvoke(messages)

    await run_once(worker(monkeypatch, ConcurrentProvider([response()])))
    failed = status(edit)
    assert failed["status"] == "error" and failed["error_code"] == "stale_revision"
    after = current(edit)
    assert after.number == "2"
    assert (after.stem, after.reference_answer, after.criterion) == (
        original.stem, original.reference_answer, original.criterion,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("repair_succeeds", "direct"), [(True, False), (False, False), (True, True)])
async def test_display_math_edit_repairs_rejected_rubric_before_publication(edit, monkeypatch, repair_succeeds, direct):
    owner, task, revision, client = edit
    stem = "按增长率由小至大的顺序排列下列各函数：\n" + (
        "$$\n" + r"n,\quad n^{3/2}," + "\n$$\n$$\n"
        + r"\frac{n}{\log_n 2},\quad n\log_2 n." + "\n$$"
    )
    old = stem.replace(r"\log_n 2", r"\log_2 n")
    assignment_repository.update_question(task, teacher_id=owner, q_id="q1",
        expected_version=current(edit).version, type="推理题", stem=old)
    original = current(edit)
    reference = r"$n < \frac{n}{\log_n 2}=n\log_2 n < n^{3/2}$"
    initial = response(reference, "Place the quotient below n.")
    corrected = json.loads(response(reference, "Recognize the tied growth rates above n."))["candidates"][1]
    reason = "The quotient grows faster than n and ties with n log n."

    def verdict(accepted):
        return json.dumps({"parts": [{"part_id": "p1", "verdict": "consistent" if accepted else "inconsistent",
                                     "reason": "Correct." if accepted else reason, "bundled_steps": []}]})

    class SaveProvider(Provider):
        async def ainvoke(self, messages):
            from backend.llm.concurrency import _review_save
            assert _review_save.get(), "Every generation, review and repair belongs to the teacher save"
            return await super().ainvoke(messages)

    provider = SaveProvider([initial, verdict(False), json.dumps({"candidates": [corrected]}), verdict(repair_succeeds)])
    runner = worker(monkeypatch, provider)
    if direct:
        saved = client.put(f"/tasks/{task}/problems/q1", json={"stem": stem, "expected_workflow_revision": revision})
        assert saved.status_code == 200, saved.text
    else:
        submit(edit, stem=stem)
        await run_once(runner)
        assert status(edit)["status"] == ("done" if repair_succeeds else "error"), status(edit)
    assert len(provider.calls) == 4
    generation = json.loads(provider.calls[0][1].content.split("\n", 1)[1])
    groups = [["n"], [r"\frac{n}{\log_n 2}", r"n\log_2 n"], ["n^{3/2}"]]
    assert generation["known_problems"][0]["source_growth_order"] == groups
    assert json.loads(provider.calls[1][1].content)["source"]["source_growth_order"] == groups
    repair = json.loads(provider.calls[2][1].content.split("\n", 1)[1])
    assert [row["target"] for row in repair["requested_targets"]] == ["criterion"]
    assert reason in repair["validation_feedback"]["q1:criterion"]
    assert repair["known_problems"][0]["existing_reference_answer"] == reference
    if repair_succeeds:
        updated = current(edit)
        assert updated.stem == stem and updated.reference_answer == reference
        assert "Recognize the tied growth rates" in updated.criterion
        assert saved_draft(problem_from_question(updated)).plan.adopted_material.reference_answer == reference
        assert updated.source["presentation"]["review_status"] == "edited"
    else:
        assert status(edit)["error_code"] == "question_rubric_review_failed"
        assert status(edit)["stem"] == stem
        assert current(edit) == original


@pytest.mark.asyncio
async def test_log_base_correction_rebuilds_both_materials(edit, monkeypatch):
    owner, task, _, _ = edit
    stem = r"按增长率由小到大排列：$n^{2/3}$, $n$, $n/\log_n 2$, $n\log_2 n$, $n^{3/2}$。"
    assignment_repository.update_question(task, teacher_id=owner, q_id="q1",
        expected_version=current(edit).version, stem=stem.replace(r"\log_n 2", r"\log_2 n"))
    answer = r"$n^{2/3}<n<n/\log_n 2=n\log_2 n<n^{3/2}$。"
    rule = r"将 $n/\log_n 2$ 和 $n\log_2 n$ 并列在 $n$ 与 $n^{3/2}$ 之间。"
    provider = Provider([response(answer, rule)])
    submit(edit, stem=stem)
    await run_once(worker(monkeypatch, provider))
    assert status(edit)["status"] == "done"
    assert "source_growth_order" in provider.calls[0][1].content
    updated = current(edit)
    assert updated.reference_answer == answer and rule in updated.criterion
    assert r"n/\log_2 n" not in updated.criterion + updated.reference_answer


@pytest.mark.asyncio
async def test_regeneration_keeps_teacher_alternative_deduction(edit, monkeypatch):
    owner, task, _, client = edit
    submit(edit)
    await run_once(worker(monkeypatch, Provider([response()])))
    rule = task_facade.update_problem(task_id=task, owner_id=owner, q_id="q1", patch={
        "alternative_rule_edits": {"p1": "其他正确解法给满分，每个独立错误扣 2 分。"},
    })
    edit = owner, task, rule["workflow_revision"], client
    submit(edit, stem="Calculate 6 × 9.")
    await run_once(worker(monkeypatch, Provider([response("6 × 9 = 54.", "Give full credit for 54.")])))
    assert status(edit)["status"] == "done", status(edit)
    draft = saved_draft(problem_from_question(current(edit)))
    assert draft is not None
    assert draft.plan.part_rubric.parts[0].alternative.deduct_per_error == 2
    assert "54" in draft.plan.original_criterion


@pytest.mark.asyncio
@pytest.mark.parametrize("test_points", [0, 6])
async def test_programming_regeneration_preserves_teacher_test_budget(edit, monkeypatch, test_points):
    owner, task, _, client = edit
    assignment_repository.update_question(task, teacher_id=owner, q_id="q1",
        expected_version=current(edit).version, type="编程题", stem="Implement square(x) for integer x.")
    saved = task_facade.update_problem(task_id=task, owner_id=owner, q_id="q1", patch={
        "criterion": f"Returns the correct value: {10 - test_points} points.",
        "programming_scoring": {"test_points": test_points, "input_rules": "Input x is an integer."},
    })
    edit = owner, task, saved["workflow_revision"], client
    stem = "Implement cube(x) for integer x. Return x ** 3."
    answer = "Return x * x * x.\n```python\ndef cube(x): return x ** 3\n```"
    from backend.tests.test_programming_question_edit import provider_for
    generated = list(provider_for({"reference_answer": answer}).responses)
    if test_points:
        tests = [{"io_mode": "function", "function_args": [i]} for i in range(10)]
        generated.extend(provider_for({"test_cases": tests}).responses)
        generated.append(json.dumps({"checks": [{"position": i + 1, "verdict": "allowed",
            "source_quote": "for integer x", "reason": "The argument is an integer."} for i in range(10)]}))
    provider = Provider(generated)
    submit(edit, stem=stem)
    await run_once(worker(monkeypatch, provider))
    assert status(edit)["status"] == "done", status(edit)
    after = current(edit)
    draft = saved_draft(problem_from_question(after))
    assert draft is not None and draft.programming_scoring.test_points == test_points
    assert draft.programming_scoring.input_rules == "Input x is an integer."
    assert answer == after.reference_answer and after.criterion == f"Returns the correct value: {10 - test_points} points."
    request = json.loads(provider.calls[0][1].content.split("\n", 1)[1])
    assert [row["target"] for row in request["requested_targets"]] == ["reference_answer"]
    assert "Rubric definition schema" not in provider.calls[0][0].content
    assert len(after.test_cases or []) == (10 if test_points else 0)
    assert "functional tests" not in after.criterion


def test_another_teacher_cannot_start_or_read_the_saved_draft(edit):
    _, task, revision, _ = edit
    stranger, _ = _seed_task()
    client = TestClient(create_app(), headers={"Authorization": "Bearer " + create_token(stranger, "teacher")})
    submit(edit)
    assert client.get(f"/tasks/{task}/question-stem-saves").status_code == 404
    assert client.post(f"/tasks/{task}/problems/q1/stem-save", json={
        "stem": NEW_STEM, "expected_workflow_revision": revision,
    }).status_code == 404


@pytest.mark.asyncio
async def test_worker_reclaims_interrupted_edit_once_without_manual_retry(edit, monkeypatch):
    import time
    from sqlalchemy import update
    from backend.db import workflow_repository as repo
    from backend.db.session import session_scope

    began = asyncio.Event()
    class Interrupted(Provider):
        async def ainvoke(self, messages):
            began.set()
            await asyncio.Event().wait()

    receipt = submit(edit)
    first = worker(monkeypatch, Interrupted([]))
    assert await first.poll_once() == 1
    await asyncio.wait_for(began.wait(), 5)
    await first.shutdown()
    with session_scope() as session:
        op = repo.WorkflowOperationRecord
        session.execute(update(op).where(op.id == receipt["id"]).values(lease_expires_at=time.time() - 5))
    provider = Provider([response()])
    second = worker(monkeypatch, provider)
    await run_once(second)
    assert status(edit)["id"] == receipt["id"]
    assert await second.poll_once() == 0
    assert status(edit)["status"] == "done" and len(provider.calls) == 1


@pytest.mark.asyncio
async def test_worker_keeps_intermediate_subpart_score_and_blocks_only_progression(edit, monkeypatch):
    owner, task, _, _ = edit
    stem = "(a)（4分）求 x。\n(b) 求 y。[6 pts]"
    assignment_repository.update_question(task, teacher_id=owner, q_id="q1", expected_version=current(edit).version,
        stem=stem, criterion="(a) 4 分\n(b) 6 分", reference_answer="(a) x=1\n(b) y=2")
    provider = Provider([])
    submit(edit, stem=stem.replace("4分", "5分"))
    await run_once(worker(monkeypatch, provider))
    assert status(edit)["status"] == "done"
    assert not provider.calls
    assert current(edit).criterion == "(a) 5 分\n(b) 6 分"
    assert task_facade._question_review_blockers([current(edit)])
    task_facade.update_problem(task_id=task, owner_id=owner, q_id="q1", patch={"max_score": 11})
    assert not task_facade._question_review_blockers([current(edit)])
    assert [item.points for item in saved_draft(problem_from_question(current(edit))).plan.routes[0].items] == [5, 6]


@pytest.mark.asyncio
async def test_return_to_failed_text_after_another_failed_edit(edit, monkeypatch):
    original = current(edit)
    first = submit(edit)
    await run_once(worker(monkeypatch, None))
    second = submit(edit, stem="Calculate 6 × 9.", retry_of=first["id"])
    await run_once(worker(monkeypatch, None))
    assert status(edit)["status"] == "error" and current(edit) == original
    third = submit(edit, retry_of=second["id"])
    assert third["id"] not in {first["id"], second["id"]}
    assert submit(edit, retry_of=second["id"]) == third
    await run_once(worker(monkeypatch, Provider([response()])))
    assert status(edit)["status"] == "done" and current(edit).stem == NEW_STEM
