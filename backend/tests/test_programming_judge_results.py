from copy import deepcopy
from types import SimpleNamespace

import pytest

from backend.models import TestCase
from backend.services import programming_runs as runs
from backend.db import grading_repository
from backend.services.programming_judge_results import programming_judge, programming_overview


def saved(stored, kind, key, value):
    stored[key] = {"assignment": "assignment", "owner": "owner", "kind": kind, "key": key,
                   "origin_run": "original-run", "version": runs.VERSION, "digest": runs.digest(value), "value": value}


def bundle():
    cases = [TestCase(title="Example", input="1\n", expected_output="0", visibility="example"),
             TestCase(title="Blank", input="x", expected_output="1", visibility="hidden"),
             TestCase(io_mode="function", function_name="f", function_args=[2], function_kwargs={"y": 4},
                      expected_return="False", visibility="hidden"),
             TestCase(io_mode="function", function_name="f", expected_return="None", visibility="hidden")]
    data = [case.model_dump(mode="json") for case in cases]
    plan = {"q_id": "q4", "source_positions": [1, 2, 3, 4], "cases": data, "suite_hash": runs.digest(data)}
    ids = [runs.digest(["plan", index, case]) for index, case in enumerate(data)]
    identity = {"plan": "plan", "assignment": "assignment", "student": "student", "revision": "rev", "q_id": "q4",
                "cases_sha256": plan["suite_hash"]}
    observations = [{"passed": True, "exit_reason": "success", "stdout": "0\n", "return_value": None},
                    {"passed": False, "exit_reason": "wrong_answer", "stdout": "", "return_value": None},
                    {"passed": True, "exit_reason": "success", "stdout": "debug\n", "return_value": "False"},
                    {"passed": False, "exit_reason": "syntax_error", "stdout": "", "return_value": None}]
    for index, row in enumerate(observations):
        row.update(case_index=index, case_id=f"case-{index+1}", executed=True)
    evidence_id = runs.digest(["original-run", identity, observations])
    completed = {"identity": identity, "rows": observations, "case_ids": ids, "evidence_id": evidence_id,
                 "summary": {"passed_count": 2, "total_count": 4}}
    records = {}
    saved(records, runs.PREPARED, "plan", plan)
    saved(records, runs.COMPLETED, runs.digest(identity), completed)
    expert = {"comment": "", "steps": [], "programming_evidence": {"evidence_id": evidence_id, "execution_status": "executed",
              "teacher_tests": {"passed": 2, "total": 4}, "generated_tests": {"passed": 0, "total": 0},
              "failure_counts": {"wrong_answer": 1, "syntax_error": 1}}}
    result = SimpleNamespace(id="result", student_id="student", submission_revision_id="rev", q_id="q4", ai_expert_results=[expert])
    return result, records


def judge_for(monkeypatch, result, records, *, include_hidden=True):
    refs = {key: {name: row[name] for name in ("origin_run", "kind", "digest")} for key, row in records.items()}
    monkeypatch.setattr(grading_repository, "programming_receipt_refs", lambda run: refs)
    def lookup(sources, kind, *, owner_id, assignment_id, key=None, evidence_id=None):
        return [(row["origin_run"], row) for row in records.values()
                if row["origin_run"] in sources and row["kind"] == kind and row["assignment"] == assignment_id
                and row["owner"] == owner_id and (key == row["key"] or
                    (evidence_id and evidence_id == row["value"].get("evidence_id")))]
    monkeypatch.setattr(grading_repository, "programming_receipt", lookup)
    return programming_judge("retry-run", result, "owner", "assignment", include_hidden=include_hidden)


def test_teacher_sees_frozen_channels_and_guest_sees_examples_only(monkeypatch):
    result, records = bundle()
    judge = judge_for(monkeypatch, result, records)
    rows = judge["cases"]
    assert [r["verdict"] for r in rows] == ["AC", "WA", "AC", "CE"]
    assert [r["actual"] for r in rows] == ["0\n", "", "False", None]
    assert rows[2]["stdout"] == "debug\n" and rows[2]["function_kwargs"] == {"y": 4}
    assert rows[3]["expected"] == "None" and rows[3]["exit_reason"] == "syntax_error"
    guest = judge_for(monkeypatch, result, records, include_hidden=False)
    assert len(guest["cases"]) == 1 and guest["total_count"] == 4
    assert guest["cases"][0]["title"] == "Example"
    assert "stdout" not in rows[0] and "stdout" not in rows[1]


def test_receipts_keep_source_numbers_in_execution_order_after_deduplication(monkeypatch):
    result, records = bundle()
    # A later teacher case can replace an earlier generated input in place.
    plan = records["plan"]["value"]
    plan["source_positions"] = [5, 2, 3, 4]
    saved(records, runs.PREPARED, "plan", plan)
    rows = judge_for(monkeypatch, result, records)["cases"]
    assert [(r["case_number"], r["verdict"]) for r in rows] == [(5, "AC"), (2, "WA"), (3, "AC"), (4, "CE")]
    plan["source_positions"][0] = 2
    saved(records, runs.PREPARED, "plan", plan)
    assert judge_for(monkeypatch, result, records) is None


@pytest.mark.parametrize("damage", ["owner", "case_hash", "other_student", "different_revision", "plan_receipt", "missed_row"])
def test_ambiguous_or_unverified_history_keeps_the_existing_summary(monkeypatch, damage):
    result, records = bundle()
    if damage == "other_student":
        result.student_id = "another"
    elif damage == "different_revision":
        result.submission_revision_id = "previous"
    elif damage == "owner":
        records["plan"]["owner"] = "other"
    elif damage == "plan_receipt":
        del records["plan"]
    else:
        saved_row = next(r for r in records.values() if r["kind"] == runs.COMPLETED)
        if damage == "case_hash":
            records["plan"]["value"]["cases"][0]["expected_output"] = "unverified"
        else:
            saved_row["value"]["rows"].pop()
    assert judge_for(monkeypatch, result, records) is None


def test_read_model_compacts_only_verified_machine_awards_without_changing_scores(monkeypatch):
    result, records = bundle()
    judge = judge_for(monkeypatch, result, records)
    original = "Tests passed 2/4; awarded 3/6 points. Failed cases: Case 2 (mismatch), Case 4 (Python syntax error)."
    awards = [{"item_id": f"case-{r['case_number']}", "is_correct": r["passed"], "points": 1.5 if r["passed"] else 0}
              for r in judge["cases"]]
    step = {"item_id": "custom", "desc": original, "score": 3, "awards": awards}
    other = {"item_id": "implementation", "desc": "Preserve the teacher's finding.", "score": 2}
    expert = {**result.ai_expert_results[0], "steps": [step, other], "comment": original}
    correction = {"result_id": "saved-result", "comment": original, "steps": [step, other], "expert_results": [expert], "score": 5}
    before = deepcopy(correction)
    rendered = programming_overview(correction)
    short = "Of 4 test cases, 2 passed, 1 returned an incorrect answer, and 1 failed compilation or syntax checks."
    chinese = "4 个测试样例中，2 个通过，1 个答案错误，1 个未通过编译或语法检查。"
    chinese_result = programming_overview(correction, language="zh")
    assert chinese_result["steps"][0]["desc"] == chinese_result["expert_results"][0]["steps"][0]["desc"] == chinese
    assert rendered["steps"][0]["programming_test_summary"] == {"en": short, "zh": chinese}
    assert "programming_judge" not in chinese_result and chinese_result["programming_judge_available"]
    for row in [rendered, rendered["expert_results"][0]]:
        assert row["comment"] == short and row["steps"][0]["programming_test_suite"] is True
        assert row["steps"][0]["desc"] == short and row["steps"][0]["awards"] == awards
        assert row["steps"][1] == other
    assert rendered["score"] == 5 and correction == before


@pytest.mark.parametrize("reason,verdict", [("runtime_error", "RE"), ("timeout", "TLE"), ("output_limit", "OLE"),
                                           ("memory_limit", "MLE"), ("pid_limit", "PLE")])
def test_partial_stdout_before_failure_remains_actual_output(monkeypatch, reason, verdict):
    result, records = bundle()
    record = next(row for row in records.values() if row["kind"] == runs.COMPLETED)
    value = record["value"]
    row = value["rows"][1]
    row.update(exit_reason=reason, stdout="starting\n", stdout_truncated=reason == "output_limit")
    value["evidence_id"] = runs.digest([record["origin_run"], value["identity"], value["rows"]])
    record["digest"] = runs.digest(value)
    result.ai_expert_results[0]["programming_evidence"]["evidence_id"] = value["evidence_id"]
    case = judge_for(monkeypatch, result, records)["cases"][1]
    assert case["verdict"] == verdict and case["actual"] == "starting\n" and "stdout" not in case
    assert case["stdout_truncated"] == (reason == "output_limit")
