"""Mounted teacher edits -> frozen database revisions -> real synthetic source -> persisted grades."""
import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from fastapi.testclient import TestClient

from backend.auth import create_token
from backend.db import assignment_repository, grading_repository, workflow_repository
from backend.db.provider_repository import upsert_provider_config
from backend.main import create_app
from backend.models import ProviderConfig, TaskGradingSetup
from backend.services import grading_runs, programming_runs, task_facade
from backend.skills import programming
from backend.tests.test_task_background_workflows import _seed_task


@pytest.mark.parametrize("io_mode", ["function", "stdin"])
def test_teacher_edit_is_used_by_every_expert_and_execution_is_durable(monkeypatch, io_mode):
    exercise_saved_grading_flow(monkeypatch, io_mode=io_mode)


@pytest.mark.asyncio
@pytest.mark.parametrize("basis", ["prepared", "legacy", "edited"])
async def test_failed_student_retries_with_class_tests_and_fresh_execution(monkeypatch, basis):
    from backend.db.models import AssignmentQuestionRecord
    from backend.db.session import session_scope
    from backend.domain.errors import VersionConflict
    from backend.models import TestCase
    from backend.tools.code_interpreter import ExecutionReport, TestResult
    from backend.tools.oci_grading_runner import IsolatedRunnerUnavailable

    legacy_suite = basis == "legacy"
    owner, task = _seed_task()
    positive = TestCase(io_mode="function", function_name="add", function_args=[2, 3], expected_return="5",
                        source="llm_generated")
    negative = positive.model_copy(update={"function_args": [-2, 3], "expected_return": "1"})
    stem = "Implement the Python function:\ndef add(a, b):\na and b are integers."
    rubric = "Award correctness according to the teacher's rule."
    reference = "Return a + b."
    task_facade._replace_draft_questions(task, owner, {"q1": {
        "q_id": "q1", "number": "1", "stem": stem, "type": "编程题", "criterion": rubric,
        "reference_answer": reference, "max_score": 10, "test_cases": [positive.model_dump(mode="json")],
    }}, "prepared.json")
    same_code = "def add(a,b): return abs(a) + b"

    def revision():
        return workflow_repository.get_live_workflow(task, owner_id=owner).workflow_revision

    task_facade._commit_imported_submissions(task_id=task, owner_id=owner,
        course_id=assignment_repository.get_assignment(task, actor_id=owner).course_id,
        students=[{"stu_id": name, "stu_name": name, "source_id": "", "identity_status": "matched",
                   "identity_match_method": "filename", "stu_ans": [{"q_id": "q1", "number": "1",
                       "type": "编程题", "content": same_code, "flag": []}]} for name in ("A", "B")],
        expected_workflow_revision=revision(), submission_file_name="constructed.txt")
    provider = upsert_provider_config(owner, ProviderConfig(provider_type="openai", model="fixture",
        api_key="test-no-network"), master_key=os.environ["SMARTAI_PROVIDER_ENCRYPTION_KEY"])
    replacement = upsert_provider_config(owner, ProviderConfig(provider_type="openai", model="replacement",
        api_key="test-no-network"), master_key=os.environ["SMARTAI_PROVIDER_ENCRYPTION_KEY"])
    models = {row.id: SimpleNamespace(provider_id=row.id, model=row.model) for row in (provider, replacement)}
    def select(ids, **_):
        selected, = [models[key] for key in ids]
        return SimpleNamespace(count=lambda: 1, list_available=lambda: [selected],
                               get=models.get, pick_default=lambda: selected)

    registry = SimpleNamespace(select=select, is_shared=lambda _: False)
    setup = TaskGradingSetup(selected_provider_ids=[provider.id], primary_provider_id=provider.id, knowledge_scope="none")
    workflow_repository.update_workflow(task, owner_id=owner, grading_setup=setup.model_dump(mode="json"))
    monkeypatch.setattr(grading_runs, "_registry_for", lambda _: registry)
    monkeypatch.setattr(task_facade, "_registry_for_owner", lambda _: registry)
    monkeypatch.setattr(grading_runs.settings, "e2e_fake_provider", False)
    monkeypatch.setattr(programming.kb_tool, "retrieve_for_grading", AsyncMock(return_value=[]))
    generated = AsyncMock(side_effect=[([positive], None), ([negative], None)])
    monkeypatch.setattr(programming, "_generate_test_cases", generated)
    observed = []

    async def execute(code, cases, **limits):
        assert code == same_code
        observed.append(tuple((case.function_args, case.expected_return) for case in cases))
        if len(observed) == 2:
            raise IsolatedRunnerUnavailable()
        rows = []
        for case in cases:
            a, b = case.function_args
            output = str(abs(a) + b)
            rows.append(TestResult(test=case, passed=output == case.expected_return, actual_output=output,
                                   error="", duration_ms=1))
        total_passed = sum(row.passed for row in rows)
        return ExecutionReport(passed_count=total_passed, total_count=len(rows),
            pass_rate=total_passed / len(rows), results=rows, summary="fixture")

    async def score(_provider, *, user_prompt, output_model, validate_output, **kwargs):
        import json
        assert rubric in user_prompt and reference in user_prompt
        execution = json.loads(user_prompt)["execution"]["generated_tests"]
        points = 10 if execution["total"] and execution["passed"] == execution["total"] else 0
        result = output_model.model_validate({"score": points, "max_score": 10, "confidence": 1,
            "comment": "Evaluated using the original question materials.",
            "steps": [{"step_no": 1, "desc": "sum", "is_correct": bool(points), "score": points}]})
        validate_output(result)
        return result, SimpleNamespace(content=result.model_dump_json(), duration_ms=1)

    model_calls = AsyncMock(side_effect=score)
    monkeypatch.setattr(programming, "run_sandbox", execute)
    monkeypatch.setattr(programming, "structured_llm_call", model_calls)
    first = task_facade.start_task_grading(task_id=task, owner_id=owner, expected_workflow_revision=revision(),
                                           request_id="class-first")["job_id"]
    if legacy_suite:
        question, = assignment_repository.get_questions_by_assignment(task)
        with session_scope() as session:
            session.get(AssignmentQuestionRecord, question.id).test_cases = []
            stored = session.get(workflow_repository.GradingRunSetupRecord, first)
            original = dict(stored.input_manifest)
            original.pop("question_basis_frozen", None)
            original["questions"] = [{**original["questions"][0], "test_cases": []}]
            stored.input_manifest = original
    with monkeypatch.context() as historical:
        if legacy_suite:
            from backend.services.grading_checkpoints import GradingCheckpoints
            original_init = GradingCheckpoints.__init__

            def legacy_checkpoint(self, **kwargs):
                original_init(self, **{**kwargs, "prepared_questions_only": False})

            historical.setattr(GradingCheckpoints, "__init__", legacy_checkpoint)
        await grading_runs.process_run(run_id=first, worker_id="class-first-worker")
    first_results = grading_repository.list_results_for_run(first)
    success, = [row for row in first_results if row.ai_score is not None]
    failed, = [row for row in first_results if row.ai_score is None]
    assert failed.ai_expert_results[0]["error_kind"] == "programming_execution_unavailable"

    if basis == "edited":
        question, = assignment_repository.get_questions_by_assignment(task)
        with session_scope() as session:
            row = session.get(AssignmentQuestionRecord, question.id)
            row.test_cases = [negative.model_dump(mode="json")]
            row.version += 1
        with pytest.raises(VersionConflict, match="Grading inputs changed"):
            task_facade.start_task_grading(task_id=task, owner_id=owner, expected_workflow_revision=revision(),
                request_id="class-edited-basis", retry_scope="failed_only")
        assert grading_repository.get_run(first).status == "partial_failed"
        assert model_calls.await_count == 1 and len(observed) == 2
        return

    retry = task_facade.start_task_grading(task_id=task, owner_id=owner, expected_workflow_revision=revision(),
        request_id="class-failed-student", retry_scope="failed_only", retry_provider_id=replacement.id)["job_id"]
    manifest = workflow_repository.get_run_setup(retry).input_manifest
    assert {artifact["kind"] for artifact in manifest["programming_artifacts"].values()} == {programming_runs.PREPARED}
    assert manifest["reused_experts"] == []
    await grading_runs.process_run(run_id=retry, worker_id="class-retry-worker")
    final = {row.student_id: row for row in grading_repository.list_results_for_run(retry)}
    assert final[success.student_id].ai_score == final[failed.student_id].ai_score == 10
    assert observed == [(([2, 3], "5"),)] * 3
    assert generated.await_count == int(legacy_suite)
    assert model_calls.await_count == 2
    assert [call.args[0].provider_id for call in model_calls.await_args_list] == [provider.id, replacement.id]
    historical = next(row for row in grading_repository.list_results_for_run(first) if row.student_id == failed.student_id)
    assert historical.ai_score is None and historical.ai_expert_results == failed.ai_expert_results
    executions = grading_repository.list_events(retry, actor_id=owner, messages=(programming_runs.COMPLETED,))
    new, = executions
    assert new["payload"]["value"]["identity"]["student"] == failed.student_id
    # Both the inherited success and the newly executed retry retain their
    # own case details, even though only the question basis is reusable work.
    for result in final.values():
        detail = task_facade.task_programming_cases(task_id=task, result_id=result.id,
                                                    owner_id=owner, include_hidden=True)["programming_judge"]
        assert detail is not None
        assert detail["evidence_id"] == result.ai_expert_results[0]["programming_evidence"]["evidence_id"]
        assert [case["verdict"] for case in detail["cases"]] == ["AC"]


def exercise_saved_grading_flow(monkeypatch, *, io_mode, native_filename=None):
    """Save a teacher edit, grade it and return the row read back from SQLite."""
    owner, task = _seed_task(with_question=True)
    client = TestClient(create_app())
    headers = {"Authorization": "Bearer " + create_token(owner, "teacher")}
    path = f"/tasks/{task}/problems/q1"
    def revision():
        return workflow_repository.get_live_workflow(task, owner_id=owner).workflow_revision
    old = {"source": "teacher", "visibility": "hidden" if io_mode == "function" else "example", "io_mode": io_mode, "input": "2、3", "expected_output": "5"}
    if io_mode == "function":
        old.update(function_name="add", function_args=[2, 3], expected_return="5")
        stem = "实现 def add(a,b):"
        reference = "def add(a, b): return a + b"
        source = "from operator import add as helper\ndef unrelated(x): return 17\ndef add(a,b): return helper(a,b)\n"
    else:
        assert io_mode == "stdin"
        stem = "编写程序，从标准输入读入两个以空格分隔的整数，在标准输出打印和。"
        reference = "print(sum(map(int, input().split())))"
        source = "a, b = map(int, input().split())\nprint(a + b)\n"
    flags = []
    if native_filename:
        from backend.services.programming_submission_mapping import source_answers
        source = ('#include <cstdio>\nint main(){int a,b; if(std::scanf("%d%d",&a,&b)==2) std::printf("%d\\n",a+b);}'
                  if native_filename.endswith(".cc") else
                  '#include <stdio.h>\nint main(void){int a,b; if(scanf("%d%d",&a,&b)==2) printf("%d\\n",a+b);}')
        answer, = source_answers(native_filename, source, {"q1":{"type":"编程题","stem":stem}}, {"q1"})
        flags = answer["flag"]
    save = client.put(path, headers=headers, json={"type":"编程题", "stem":stem,
        "reference_answer": "Add the two integers.", "solution_code": reference,
        "criterion":"Return the sum of the two arguments (10 points).", "review_status":"edited",
        "programming_scoring": {"test_points": 0, "input_rules": ""},
        "test_cases":[old], "expected_workflow_revision":revision()})
    assert save.status_code == 200, save.text
    edit = {**old, "input":"3、4", "expected_output":"7"}
    edited = client.put(path, headers=headers, json={"test_cases":[edit],"expected_workflow_revision":revision()})
    assert edited.status_code == 200, edited.text
    stored = client.get(f"/tasks/{task}", headers=headers).json()["problem_data"]["q1"]["test_cases"][0]
    assert (stored["input"], stored["expected_output"]) == ("3、4", "7")
    if io_mode == "function":
        assert stored["function_args"] == [3, 4] and stored["expected_return"] == "7"
    else:
        assert stored.get("function_name") is None
    task_facade._commit_imported_submissions(task_id=task, owner_id=owner,
        course_id=assignment_repository.get_assignment(task,actor_id=owner).course_id,
        students=[{"stu_id":"constructed","stu_name":"Constructed", "source_id":"","identity_status":"matched",
            "identity_match_method":"filename","stu_ans":[{"q_id":"q1","number":"1","type":"编程题",
            "content":source,"flag":flags}]}], expected_workflow_revision=revision(),submission_file_name="constructed.txt")
    provider = upsert_provider_config(owner, ProviderConfig(provider_type="openai", model="fixture",
        api_key="test-no-network"),master_key=os.environ["SMARTAI_PROVIDER_ENCRYPTION_KEY"])
    setup = TaskGradingSetup(selected_provider_ids=[provider.id],primary_provider_id=provider.id,
                             multi_sample_n=2,knowledge_scope="none")
    workflow_repository.update_workflow(task,owner_id=owner,grading_setup=setup.model_dump(mode="json"),
                                        grading_setup_fingerprint="confirmed")
    selected = SimpleNamespace(provider_id="fixture",model="fixture")
    registry = SimpleNamespace(select=lambda *a,**k:registry, count=lambda:1,
        list_available=lambda:[selected],get=lambda key:selected,pick_default=lambda:selected)
    monkeypatch.setattr(grading_runs,"_registry_for",lambda _:registry)
    monkeypatch.setattr(grading_runs.settings,"e2e_fake_provider",False)
    monkeypatch.setattr(programming.kb_tool,"retrieve_for_grading",AsyncMock(return_value=[]))
    dispatch = programming.run_sandbox
    checkpoints = []

    async def observe_dispatch(code, cases, *, on_case_complete=None, **limits):
        if on_case_complete is None:
            return await dispatch(code, cases, **limits)
        async def checkpoint(row):
            await on_case_complete(row)
            checkpoints.append((row.case_id, row.case_index, row.execution_id))

        return await dispatch(code, cases, on_case_complete=checkpoint, **limits)

    executed = AsyncMock(side_effect=observe_dispatch)
    executed.supports_case_checkpoints = dispatch.supports_case_checkpoints
    monkeypatch.setattr(programming,"run_sandbox",executed)
    generation = AsyncMock(side_effect=AssertionError("saved cases must not be regenerated"))
    monkeypatch.setattr(programming,"_generate_test_cases",generation)
    async def fixed_score(*args,**kwargs):
        result = kwargs["output_model"].model_validate({"score":10,"max_score":10,"confidence":1,
            "comment":"Both arguments are added.","steps":[{"step_no":1,"desc":"sum",
            "is_correct":True,"score":10}],"logs":""})
        return result,SimpleNamespace(content=result.model_dump_json(),duration_ms=1)
    scoring = AsyncMock(side_effect=fixed_score)
    monkeypatch.setattr(programming,"structured_llm_call",scoring)
    job = task_facade.start_task_grading(task_id=task,owner_id=owner,expected_workflow_revision=revision(),
                                         request_id="programming-save-to-execution")["job_id"]
    asyncio.run(grading_runs.process_run(run_id=job,worker_id="programming-fixture"))
    result = task_facade.task_results(task_id=task,owner_id=owner)
    assert result["grading_run_status"] == "completed", result
    assert result["results"][0]["corrections"][0]["score"] == 10
    assert [call.args[0] for call in executed.await_args_list] == [reference, source]
    assert generation.await_count == 0 and scoring.await_count == 2
    activity = grading_runs.get_run(run_id=job, actor_id=owner, role="teacher")["events"]
    assert activity
    assert not {e["message"] for e in activity}.intersection({
        programming_runs.PREPARED, programming_runs.STARTED, programming_runs.COMPLETED,
    })
    events = grading_repository.list_events(job,actor_id=owner,messages=(programming_runs.COMPLETED,))
    assert len(events) == 1
    evidence = events[0]["payload"]["value"]
    assert evidence["identity"]["source_sha256"] == programming_runs.source_hash(source)
    row, = evidence["rows"]
    assert checkpoints == [(row["case_id"], row["case_index"], row["execution_id"])]
    assert row["passed"] and row["executed"]
    if io_mode == "function":
        assert (row["actual_output"], row["return_value"], row["stdout"]) == ("7", "7", "")
    else:
        assert executed.call_args.args[1][0].input == "3 4"
        assert (row["actual_output"], row["return_value"], row["stdout"]) == ("7\n", None, "7\n")
    url = f"/tasks/{task}/result"
    teacher_payload = client.get(url, headers=headers)
    assert teacher_payload.status_code == 200, teacher_payload.text
    correction, = teacher_payload.json()["results"][0]["corrections"]
    assert correction["programming_judge_available"] and "programming_judge" not in correction
    detail_url = f"{url}/{correction['result_id']}/programming-cases"
    def forbid_class_read(*args, **kwargs):
        pytest.fail("expanding one correction must not retrieve the class")
    monkeypatch.setattr(grading_repository, "list_results_for_run", forbid_class_read)
    monkeypatch.setattr(grading_repository, "list_events", forbid_class_read)
    monkeypatch.setattr(task_facade, "get_task", forbid_class_read)
    detail = client.get(detail_url, headers=headers)
    assert detail.status_code == 200, detail.text
    judge = detail.json()["programming_judge"]
    case, = judge["cases"]
    assert judge["total_count"] == 1 and case["verdict"] == "AC"
    assert case["expected"] == "7" and case["actual"] == row["actual_output"]
    assert case["visibility"] == old["visibility"]
    assert ("stdout" in case) == (io_mode == "function")
    assert client.get(f"{url}/unknown-result/programming-cases", headers=headers).status_code == 404
    from backend.auth import get_task_user
    from backend.models import User
    monkeypatch.setitem(client.app.dependency_overrides, get_task_user,
                        lambda: User(id=owner, username="limited-demo", auth_scope="frontier_demo"))
    guest = client.get(detail_url, headers=headers).json()["programming_judge"]
    assert (guest == judge if io_mode == "stdin" else guest is None)
    monkeypatch.setitem(client.app.dependency_overrides, get_task_user,
                        lambda: User(id="other-owner", username="unrelated"))
    assert client.get(detail_url, headers=headers).status_code == 404
    monkeypatch.setitem(client.app.dependency_overrides, get_task_user,
                        lambda: User(id=owner, username="student", role="student"))
    assert client.get(detail_url, headers=headers).status_code == 403
    return row
