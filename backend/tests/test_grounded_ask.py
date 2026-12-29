from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from backend.analytics.ask_workspace import AskDataError, QueryWorkspace, Snapshot, resolve_entity
from backend.agents.grounded_ask import ask


def payload():
    names = [("DEMO-001", "Alex Chen", [5, 8, 7, 4]), ("DEMO-002", "Maya Lin", [4.5, 8, 1, 8]),
             ("DEMO-003", "Jordan-Rivera", [3.5, 8, 0, 10]), ("DEMO-004", "Taylor Singh", [5, 8, 0, 10])]
    maxima = [5, 8, 7, 10]
    problems = {f"Q{i+1}": {"q_id": f"Q{i+1}", "number": str(i+1), "max_score": mx, "stem": f"Question {i+1}", "type": "calculation", "criterion": "Give reasons", "reference_answer": "known"} for i, mx in enumerate(maxima)}
    students = {sid: {"stu_id": sid, "stu_name": name, "stu_ans": [{"q_id": q, "content": f"{name}'s response", "review_status": "confirmed", "flag": []} for q in problems]} for sid, name, _ in names}
    results = [{"student_id": sid, "student_name": name, "corrections": [{"q_id": f"Q{i+1}", "score": val, "provisional_score": val, "max_score": maxima[i], "confidence": .99, "comment": "Feedback"} for i, val in enumerate(values)]} for sid, name, values in names]
    task = {"task_id": "task", "name": "Algebra", "workflow_revision": 3, "status": "finalized", "problem_data": problems, "student_data": students}
    return task, {"results": results, "problem_data": problems, "student_data": students}


@pytest.fixture
def snapshot():
    return Snapshot.from_payloads([payload()], "task")


class Provider:
    provider_id = "grounded-test"
    provider_type = "test"
    model = "deterministic"

    def __init__(self, *outputs):
        self.outputs = list(outputs); self.calls = []
    async def ainvoke(self, messages):
        self.calls.append(messages)
        output = self.outputs.pop(0) if self.outputs else {"action": "clarify", "clarification": "Invalid plan"}
        if isinstance(output, Exception): raise output
        return SimpleNamespace(content=json.dumps(output))


def run(snapshot, question, *outputs, surface="student_analysis", history=None):
    return asyncio.run(ask(task_id="task", owner_id="teacher", question=question, surface=surface,
        provider=Provider(*outputs), snapshot=snapshot, history=history))


def test_question_four_incorrect_means_partial_credit_not_only_zero(snapshot):
    result = run(snapshot, "第4题有错误的学生", {"references": [{"kind": "question", "text": "第4题"}]},
        {"result_kind": "students", "sql": "SELECT s.student_id,s.student_name,g.q_id,g.score FROM students s JOIN grades g ON s.task_id=g.task_id AND s.student_id=g.student_id WHERE g.is_incorrect=1 ORDER BY g.score"})
    assert result["recognized"]
    assert result["selection"]["ids"] == ["DEMO-001", "DEMO-002"]
    assert [r[3] for r in result["data"]["rows"]] == [4, 8]


def test_alex_chart_has_alex_data_and_canonical_name(snapshot):
    result = run(snapshot, "alex各题得分柱状图", {"references": [{"kind": "student", "text": "alex"}]},
        {"result_kind": "chart", "sql": "SELECT g.student_id,g.q_id,g.score FROM grades g JOIN questions q ON q.task_id=g.task_id AND q.q_id=g.q_id ORDER BY q.order_index",
         "chart": {"type": "bar", "x": "q_id", "y": ["score"]}}, surface="chart")
    assert result["chart"]["title"] == "Alex Chen (DEMO-001)"
    assert result["chart"]["traces"][0]["y"] == [5, 8, 7, 4]
    assert "DEMO-002" not in json.dumps(result["data"])


def test_model_cannot_substitute_maya_after_resolving_alex(snapshot):
    result = run(snapshot, "Alex各题得分", {"references": [{"kind": "student", "text": "Alex"}]},
        {"result_kind": "chart", "sql": "SELECT student_id,q_id,score FROM grades WHERE student_id='DEMO-002'", "chart": {"type": "bar", "x": "q_id", "y": ["score"]}}, surface="chart")
    assert result["data"]["rows"] == []
    assert result["chart"]["traces"] == []


def test_chart_without_name_reference_keeps_each_actual_identity(snapshot):
    result = run(snapshot, "Alex各题得分柱状图", {},
        {"result_kind": "chart", "sql": "SELECT student_id,q_id,score FROM grades ORDER BY q_id", "chart": {"type": "bar", "x": "q_id", "y": ["score"]}}, surface="chart")
    assert len(result["chart"]["traces"]) == 4
    assert result["chart"]["traces"][0]["name"] == "Alex Chen (DEMO-001) · score"


def test_collection_numbers_match_all_students_but_never_replace_detail_keys():
    task, result = payload()
    result["results"][0].update(student_number="003", total_cap=0)
    result["results"][1].update(student_number="003", total_cap=18)
    result["results"][2].update(student_number="DEMO-001")
    snapshot = Snapshot.from_payloads([(task, result)], "task")
    refs = {"references": [{"kind": "student", "text": "003", "field": "student_id", "operator": "exact"}]}
    selected = run(snapshot, "学号为003", refs, {"result_kind": "students", "sql":
        "SELECT student_id,total_score FROM students ORDER BY student_id"})
    assert selected["data"]["rows"] == [["DEMO-001", 0], ["DEMO-002", 18]]
    for surface in ("submission_review", "review_overview", "student_analysis"):
        provider = Provider()
        result = asyncio.run(ask(task_id="task", owner_id="teacher", question="003",
            surface=surface, provider=provider, snapshot=snapshot))
        assert result["selection"]["ids"] == ["DEMO-001", "DEMO-002"]
        assert not provider.calls
    chart = run(snapshot, "003", refs, {"result_kind": "chart", "sql":
        "SELECT student_id,q_id,score FROM grades ORDER BY student_id,q_id",
        "chart": {"type": "bar", "x": "q_id", "y": ["score"]}}, surface="chart")["chart"]
    assert chart["title"] == "Alex Chen (003)、Maya Lin (003)"
    assert chart["traces"][0]["y"] == [5, 8, 7, 4]
    assert len(chart["traces"]) == 2
    scoped = asyncio.run(ask(task_id="task", owner_id="teacher", question="该生", surface="student_analysis",
        context_student_id="DEMO-001", provider=Provider({}, {"result_kind": "students",
            "sql": "SELECT student_id FROM students"}), snapshot=snapshot))
    assert scoped["selection"]["ids"] == ["DEMO-001"]
    matched = resolve_entity(snapshot, "student", "DEMO-001", field="student_id", operator="exact")
    assert [r["student_id"] for r in matched.rows] == ["DEMO-003"]


def test_mismatched_model_student_name_is_not_echoed(snapshot):
    result = run(snapshot, "Maya的成绩", {"references": [{"kind": "student", "text": "Maya"}]},
        {"result_kind": "table", "sql": "SELECT student_id,'Alex' AS student_name,total_score FROM students"})
    assert result["data"]["rows"] == [["DEMO-002", "Maya Lin", 21.5]]


@pytest.mark.parametrize("text,field,operator,expected", [
    ("alex", "student_name", "contains", ["DEMO-001"]),
    ("chen", "student_name", "contains", ["DEMO-001"]),
    ("ale", "student_name", "contains", ["DEMO-001"]),
    ("ale chen", "student_name", "exact", []),
    ("Alex Wu", "student_name", "exact", []),
    ("Alex Chne", "student_name", "exact", []),
    ("Jordan", "student_name", "contains", ["DEMO-003"]),
    ("Rivera", "student_name", "contains", ["DEMO-003"]),
    ("DEMO-001", "student_id", "exact", ["DEMO-001"]),
])
def test_set_search_has_no_nearest_name_fallback(snapshot, text, field, operator, expected):
    match = resolve_entity(snapshot, "student", text, field=field, operator=operator)
    assert [r["student_id"] for r in match.rows] == expected


def test_multiple_chens_are_all_returned_without_clarification(snapshot):
    snapshot.tables["students"].append({**snapshot.tables["students"][0], "student_id": "OTHER", "student_name": "Ava Chen"})
    result = run(snapshot, "chen", {"references": [{"kind": "student", "field": "student_name", "text": "chen", "operator": "contains"}]},
        {"result_kind": "students", "sql": "SELECT student_id,student_name FROM students ORDER BY student_id"})
    assert result["recognized"] and result["selection"]["ids"] == ["DEMO-001", "OTHER"]
    assert result["candidates"] == []


@pytest.mark.parametrize("text", ["Alex Wu", "ale chen"])
def test_absent_complete_name_returns_successful_empty_set(snapshot, text):
    result = run(snapshot, text, {"references": [{"kind": "student", "field": "student_name", "text": text, "operator": "exact"}]},
        {"result_kind": "students", "sql": "SELECT student_id,student_name FROM students"})
    assert result["recognized"] and result["selection"]["ids"] == []
    assert result["candidates"] == []


def test_teacher_score_overrides_ai_and_failed_score_stays_unknown():
    task, result = payload()
    c = result["results"][0]["corrections"][3]; c["teacher_score"] = 10
    result["results"][1]["corrections"][3]["synthesis_method"] = "all_failed"
    snapshot = Snapshot.from_payloads([(task, result)], "task")
    db = QueryWorkspace(snapshot)
    try:
        data = db.execute("SELECT student_id,score,is_incorrect FROM grades WHERE q_id='Q4' ORDER BY student_id")
        assert data["rows"][:2] == [["DEMO-001", 10, 0], ["DEMO-002", None, None]]
    finally:
        db.close()


@pytest.mark.parametrize("patch,pending,reviewed", [
    ({"confidence": .5, "requires_human_review": True, "review_reasons": ["low_confidence"]}, 1, 0),
    ({"expert_results": [{"score": 5}, {"score": 0, "error_kind": "general"}, {"score": None}]}, 1, 0),
    ({"expert_results": [{"score": 5}, {"score": 0}]}, 1, 0),
    ({"expert_results": [{"score": 5, "confidence": .95}, {"score": 3.8, "confidence": .95}]}, 0, 0),
    ({"expert_results": [{"score": 5, "confidence": .95}, {"score": 3.5, "confidence": None}]}, 1, 0),
    ({"expert_results": [{"score": 5}, {"score": 3.49}]}, 1, 0),
    ({"expert_results": [{"score": 5}, {"score": 0}], "teacher_score": 5, "review_status": "confirmed"}, 0, 1),
    ({"confidence": .35}, 1, 0),
    ({"initial_review_reasons": ["high_indecisiveness,minority_veto"]}, 0, 0),
    ({"confidence": .2, "teacher_score": 5, "review_status": "confirmed"}, 0, 1),
    ({"confidence": .2, "teacher_score": 0, "review_status": "confirmed"}, 0, 1),
    ({"confidence": .2, "teacher_score": 4, "review_status": "edited"}, 0, 0),
    ({"score": None, "provisional_score": None, "teacher_score": 4, "review_status": "edited"}, 0, 0),
    ({"score": None, "provisional_score": None, "teacher_score": 4, "review_status": "confirmed"}, 0, 1),
    ({"synthesis_method": "all_failed"}, 1, 0),
])
def test_ask_review_counts_match_the_review_queue(patch, pending, reviewed):
    task, result = payload()
    result["results"][0]["corrections"][0].update(patch)
    snapshot = Snapshot.from_payloads([(task, result)], "task")
    grade = snapshot.tables["grades"][0]
    assert (grade["requires_review"], grade["reviewed"]) == (pending, reviewed)
    assert snapshot.tables["students"][0]["pending_review_count"] == pending
    assert snapshot.tables["questions"][0]["review_count"] == pending


@pytest.mark.parametrize("surface", ["review_overview", "student_analysis"])
@pytest.mark.parametrize("patch,overview_pending", [
    ({}, False),
    ({"expert_results": [{"score": 10, "confidence": .95}, {"score": 7.6, "confidence": .95}]}, False),
    ({"expert_results": [{"score": 10, "confidence": .95}, {"score": 7.59, "confidence": .95}]}, True),
    ({"review_reasons": ["math_expert_disagreement", "math_proof_concern"]}, True),
    ({"expert_results": [{"score": 8, "confidence": .4}]}, True),
    ({"score": None, "provisional_score": None}, True),
    ({"expert_results": [{"score": 8, "confidence": .95}, {"score": 0, "error_kind": "parse_failed"}]}, True),
    ({"teacher_score": 8, "review_status": "confirmed"}, False),
])
def test_ask_uses_the_overview_queue_policy_only_on_that_surface(monkeypatch, surface, patch, overview_pending):
    task, result = payload()
    task["problem_data"]["Q1"]["max_score"] = 10
    c = result["results"][0]["corrections"][0]
    c.update(score=8, provisional_score=8, max_score=10, confidence=.95,
        review_reasons=["math_expert_disagreement"],
        expert_results=[{"provider": "same#sample1", "score": 8, "confidence": .95},
                        {"provider": "same#sample2", "score": 8, "confidence": .95}])
    c.update(patch)
    original = json.dumps((task, result), sort_keys=True)
    def load(task_id, owner_id, *, all_tasks=False, review_overview=False):
        return Snapshot.from_payloads([(task, result)], task_id, **({"review_overview": True} if review_overview else {}))
    monkeypatch.setattr("backend.agents.grounded_ask.load_snapshot", load)
    response = asyncio.run(ask(task_id="task", owner_id="teacher", question="需要复核的学生按姓名排序", surface=surface,
        provider=Provider({}, {"result_kind": "students", "sql": "SELECT student_id FROM students WHERE pending_review_count > 0 ORDER BY student_name"})))
    pending = overview_pending if surface == "review_overview" else patch.get("review_status") != "confirmed"
    assert response["recognized"]
    assert response["selection"]["ids"] == (["DEMO-001"] if pending else [])
    assert json.dumps((task, result), sort_keys=True) == original


def test_ask_counts_nonblank_answers_independently_of_grading():
    task, result = payload()
    result["results"] = result["results"][:1]
    task["student_data"]["DEMO-001"]["stu_ans"][0]["content"] = "  "
    task["student_data"]["DEMO-002"]["stu_ans"].pop(0)
    db = QueryWorkspace(Snapshot.from_payloads([(task, result)], "task"))
    try:
        assert db.execute("SELECT response_count FROM questions ORDER BY order_index")["rows"] == [[2], [4], [4], [4]]
    finally:
        db.close()


def test_ask_keeps_failed_experts_for_audit_without_scoring_them():
    task, result = payload()
    result["results"][0]["corrections"][0]["expert_results"] = [
        {"score": 0, "confidence": 0, "error_kind": "parse_failed"},
        {"score": 0, "confidence": .4}, {"score": 5, "confidence": .9},
    ]
    result["results"][1]["corrections"][0].update(teacher_score=4, review_status="edited", confidence=.2)
    db = QueryWorkspace(Snapshot.from_payloads([(task, result)], "task"))
    try:
        assert db.execute("SELECT score,confidence FROM expert_results ORDER BY expert_index")["rows"] == [
            [None, None], [0, .4], [5, .9],
        ]
        assert db.execute("SELECT low_confidence_count FROM questions WHERE q_id='Q1'")["rows"] == [[1]]
        assert db.execute("SELECT low_confidence_count FROM students ORDER BY student_id")["rows"] == [[1], [0], [0], [0]]
    finally:
        db.close()


def test_answer_review_state_keeps_confirmed_blanks_distinct_from_pending_and_missing():
    task, result = payload()
    answers = task["student_data"]["DEMO-001"]["stu_ans"]
    answers[0].update(content="", review_status="confirmed")
    answers[1].update(content=" \n", review_status="confirmed", flag=["empty_answer"])
    answers[2].update(content="", review_status="pending")
    answers.pop()  # Q4 has no answer record at all.
    db = QueryWorkspace(Snapshot.from_payloads([(task, result)], "task"))
    try:
        assert db.execute(
            "SELECT q_id,state FROM answers WHERE student_id='DEMO-001' ORDER BY q_id"
        )["rows"] == [["Q1", "reviewed"], ["Q2", "reviewed"], ["Q3", "empty"], ["Q4", "missing"]]
    finally:
        db.close()


@pytest.mark.parametrize("sql,expected", [
    ("SELECT COUNT(*) AS n FROM grades WHERE is_incorrect=1", [[7]]),
    ("SELECT student_id FROM students WHERE total_score>21.5 AND total_score<=24 ORDER BY total_score DESC", [["DEMO-001"], ["DEMO-004"]]),
    ("SELECT student_id FROM students WHERE NOT student_id='DEMO-001' AND (total_score=23 OR total_score=21.5) ORDER BY student_id", [["DEMO-002"], ["DEMO-003"], ["DEMO-004"]]),
    ("WITH x AS (SELECT student_id,total_score FROM students) SELECT student_id,rank() OVER (ORDER BY total_score DESC) AS ranking FROM x ORDER BY ranking,student_id", [["DEMO-001",1],["DEMO-004",2],["DEMO-002",3],["DEMO-003",3]]),
    ("SELECT q_id,SUM(points_lost) AS lost FROM grades GROUP BY q_id HAVING SUM(points_lost)>5 ORDER BY lost DESC", [["Q3",20],["Q4",8]]),
    ("SELECT student_id FROM students WHERE total_score>(SELECT AVG(total_score) FROM students) ORDER BY total_score DESC", [["DEMO-001"],["DEMO-004"]]),
])
def test_general_sql_not_a_fixed_filter_vocabulary(snapshot, sql, expected):
    db = QueryWorkspace(snapshot)
    try:
        assert db.execute(sql)["rows"] == expected
        assert db.execute(sql)["rows"] == expected  # authorizer must not be lost to statement caching
    finally:
        db.close()


@pytest.mark.parametrize("sql", [
    "DELETE FROM students", "UPDATE grades SET score=10", "DROP TABLE grades", "PRAGMA database_list", "ATTACH DATABASE '/tmp/other.db' AS secret",
    "SELECT * FROM sqlite_master", "SELECT readfile('/etc/passwd') FROM students", "SELECT load_extension('/tmp/x') FROM students",
    "SELECT * FROM users", "SELECT * FROM students; DELETE FROM grades", "SELECT randomblob(2000000000) FROM students",
    "SELECT printf('%2000000000s',student_id) FROM students", "SELECT 1 AS fabricated", "SELECT s.student_id,g.student_id FROM students s JOIN grades g USING(task_id)",
])
def test_untrusted_sql_cannot_write_read_external_or_exhaust_memory(snapshot, sql):
    db = QueryWorkspace(snapshot)
    try:
        with pytest.raises(AskDataError):
            db.execute(sql)
        assert db.execute("SELECT count(*) AS n FROM students")["rows"] == [[4]]
    finally:
        db.close()


def test_no_silent_result_truncation(snapshot):
    db = QueryWorkspace(snapshot)
    try:
        with pytest.raises(AskDataError, match="结果过多"):
            db.execute("SELECT * FROM students", max_rows=2)
    finally:
        db.close()


def test_full_population_over_fifty_is_used_for_aggregation():
    task, result = payload()
    result["results"] = []
    task["student_data"] = {str(i): {"stu_id":str(i), "stu_name":f"Person {i}", "stu_ans":[]} for i in range(81)}
    result["student_data"] = task["student_data"]
    db = QueryWorkspace(Snapshot.from_payloads([(task,result)],"task"))
    try:
        assert db.execute("SELECT count(*) AS n FROM students")["rows"] == [[81]]
    finally:
        db.close()


def test_direct_model_chart_arrays_are_rejected(snapshot):
    result = run(snapshot,"Alex柱状图",{}, *[{"result_kind":"chart","traces":[{"y":[4.5,8,1,8]}]}]*3, surface="chart")
    assert not result["recognized"] and result["chart"] is None


def test_person_chart_without_identity_is_rejected(snapshot):
    bad={"result_kind":"chart","sql":"SELECT q_id,score FROM grades","chart":{"type":"bar","x":"q_id","y":["score"]}}
    result = run(snapshot,"Alex柱状图",{"references":[{"kind":"student","text":"Alex"}]},bad,bad,bad,surface="chart")
    assert not result["recognized"]


def test_inspection_then_final_query_never_uses_sample_as_population(snapshot):
    p = Provider({"output":"chart"}, {"action":"inspect","sql":"SELECT * FROM students LIMIT 1"},
        {"result_kind":"chart","sql":"SELECT 'Students' AS label, count(*) AS n FROM students", "chart":{"type":"bar","x":"label","y":["n"]}})
    result=asyncio.run(ask(task_id="task",owner_id="t",question="有多少学生？",surface="student_analysis",provider=p,snapshot=snapshot))
    assert result["data"]["rows"] == [["Students", 4]] and len(p.calls)==3


@pytest.mark.parametrize("surface,field,expected", [
    ("student_analysis", "student_id", "students"), ("submission_review", "student_id", "students"),
    ("review_overview", "student_id", "students"), ("question_analysis", "q_id", "questions"),
    ("question_preparation", "q_id", "questions"), ("student_answer_review", "q_id", "questions"),
])
@pytest.mark.parametrize("planner_kind", ["table", "chart", "students"])
def test_resolved_output_controls_all_table_surfaces(snapshot, surface, field, expected, planner_kind):
    result = run(snapshot, "显示Alex的成绩", {"references": [{"kind": "student", "text": "Alex"}], "output": "selection"},
        {"result_kind": planner_kind, "sql": f"SELECT {field} FROM grades ORDER BY q_id DESC"}, surface=surface)
    assert result["recognized"] and result["chart"] is None
    assert result["selection"] == {"kind": expected, "ids": ["DEMO-001"] if field == "student_id" else ["Q4", "Q3", "Q2", "Q1"]}


def test_chart_surface_repairs_a_plan_missing_bindings_instead_of_returning_raw_table(snapshot):
    result = run(snapshot, "比较各题得分率与低置信题次", {},
        {"sql": "SELECT number,avg_percent,low_confidence_count FROM questions ORDER BY order_index"},
        {"sql": "SELECT number,avg_percent,low_confidence_count FROM questions ORDER BY order_index",
         "chart": {"type": "bar", "x": "number", "y": ["avg_percent", "low_confidence_count"]}}, surface="chart")
    assert result["recognized"] and result["kind"] == "chart"
    assert result["chart"]["traces"][1]["x"] == ["1", "2", "3", "4"]
    assert result["chart"]["traces"][1]["y"] == [0, 0, 0, 0]


def test_question_low_confidence_counts_only_pending_queue_items():
    task, result = payload()
    for row, value in zip(result["results"], [.64, .65, None, .1]):
        row["corrections"][0]["confidence"] = value
    snapshot = Snapshot.from_payloads([(task, result)], "task")
    assert [q["low_confidence_count"] for q in snapshot.tables["questions"]] == [1, 0, 0, 0]
    assert sum(s["low_confidence_count"] for s in snapshot.tables["students"]) == 1


@pytest.mark.parametrize("metric", ["avg_percent", "low_confidence_count"])
def test_chart_repairs_numeric_metric_used_as_series(snapshot, metric):
    sql = "SELECT number,avg_percent,low_confidence_count FROM questions ORDER BY order_index"
    result = run(snapshot, "Compare question score percentages and low-confidence counts", {},
        {"sql": sql, "chart": {"x": "number", "y": ["avg_percent"], "series": metric}},
        {"sql": sql, "chart": {"x": "number", "y": ["avg_percent", "low_confidence_count"]}}, surface="chart")
    assert result["recognized"]
    assert [trace["name"] for trace in result["chart"]["traces"]] == ["avg_percent", "low_confidence_count"]
    assert result["chart"]["traces"][1]["y"] == [0, 0, 0, 0]


def test_chart_does_not_publish_partial_metrics_when_binding_repair_fails(snapshot):
    bad = {"sql": "SELECT number,avg_percent,low_confidence_count FROM questions",
           "chart": {"x": "number", "y": ["avg_percent"], "series": "low_confidence_count"}}
    result = run(snapshot, "Compare question metrics", {}, bad, bad, bad, surface="chart")
    assert not result["recognized"] and result["chart"] is None


def test_missing_selection_keys_are_repaired_without_silently_accepting_a_chart(snapshot):
    result = run(snapshot, "显示Alex的成绩", {"references": [{"kind": "student", "text": "Alex"}]},
        {"result_kind": "table", "sql": "SELECT total_score FROM students"},
        {"result_kind": "chart", "sql": "SELECT student_id,q_id,score FROM grades"})
    assert result["selection"] == {"kind": "students", "ids": ["DEMO-001"]}
    assert result["chart"] is None


@pytest.mark.parametrize("question", ["显示及格与未及格人数", "Show pass and fail counts"])
def test_standard_pass_fail_counts_students_with_unknown_separate(question):
    task, result = payload()
    for row, rate in zip(result["results"], [.9, .6, .5, None]):
        for correction in row["corrections"]:
            correction["score"] = correction["provisional_score"] = None if rate is None else rate * correction["max_score"]
    provider = Provider({"statistic": "student_pass_fail_counts"})
    response = asyncio.run(ask(task_id="task", owner_id="teacher", question=question, surface="chart", provider=provider,
        snapshot=Snapshot.from_payloads([(task,result)], "task")))
    assert response["data"]["rows"] == [["Passed", 2], ["Failed", 1], ["Unscored", 1]]
    assert len(provider.calls) == 1  # SQL planner cannot reinterpret this metric or count grades.


def test_pass_fail_counts_respect_resolved_target_set(snapshot):
    result = run(snapshot, "Alex的及格人数", {"statistic": "student_pass_fail_counts", "references": [{"kind": "student", "text": "Alex"}]}, surface="chart")
    assert result["data"]["rows"] == [["Passed", 1], ["Failed", 0], ["Unscored", 0]]


def _pass_fail_snapshot():
    task, result = payload()
    for row, rate in zip(result["results"], [.9, .6, .5, None]):
        for correction in row["corrections"]:
            correction["score"] = correction["provisional_score"] = None if rate is None else rate * correction["max_score"]
    return Snapshot.from_payloads([(task, result)], "task")


@pytest.mark.parametrize("question", [
    "统计及格与不及格人数，同时只显示及格学生并按总分降序",
    "Show pass and fail counts, and filter the table to passing students sorted by total score descending",
])
def test_combined_pass_counts_and_ordered_selection_use_student_totals(question):
    provider = Provider({"output": "combined", "statistic": "student_pass_fail_counts"}, {
        # The model cannot redefine the standard statistic as question counts.
        "sql": "SELECT 'Wrong' AS status, COUNT(*) AS student_count FROM grades",
        "selection": {"sql": "SELECT student_id FROM students WHERE score_percent >= :threshold ORDER BY total_score DESC,student_id", "parameters": {"threshold": 60}},
    })
    response = asyncio.run(ask(task_id="task", owner_id="teacher", question=question, surface="student_analysis",
        provider=provider, snapshot=_pass_fail_snapshot()))
    assert response["recognized"] and response["kind"] == "chart"
    assert response["data"]["rows"] == [["Passed", 2], ["Failed", 1], ["Unscored", 1]]
    assert response["chart"]["traces"][0]["y"] == [2, 1, 1]
    assert response["selection"] == {"kind": "students", "ids": ["DEMO-001", "DEMO-002"]}
    assert len(provider.calls) == 2
    context = json.loads(provider.calls[1][-1].content)
    assert context["required_output"]["selection"]["required_column"] == "student_id"


def test_combined_general_chart_and_filter_are_independent_queries(snapshot):
    response = run(snapshot, "Plot average score and show students above 75 percent, highest first", {"output": "combined"}, {
        "sql": "SELECT 'Average' AS metric, AVG(total_score) AS mean_points FROM students",
        "chart": {"x": "metric", "y": ["mean_points"]},
        "selection": {"sql": "SELECT student_id FROM students WHERE score_percent > 75 ORDER BY total_score DESC"},
    })
    assert response["recognized"]
    assert response["chart"]["traces"][0]["y"] == [22.5]
    assert response["selection"]["ids"] == ["DEMO-001", "DEMO-004"]


@pytest.mark.parametrize("question", [
    "显示全班平均得分率的图表，同时表格只显示 Alex",
    "Show the class average score percentage chart, but only show Alex in the table",
])
@pytest.mark.parametrize("operator", ["exact", None])
def test_combined_natural_name_uses_fragment_matching_without_narrowing_chart(snapshot, question, operator):
    provider = Provider({"output": "combined", "references": [{
        "kind": "student", "text": "Alex", "field": "student_name",
        "operator": operator, "applies_to": "selection",
    }]}, {
        "sql": "SELECT number,avg_percent FROM questions ORDER BY order_index",
        "chart": {"x": "number", "y": ["avg_percent"]},
        "selection": {"sql": "SELECT student_id FROM students ORDER BY total_score DESC"},
    })
    response = asyncio.run(ask(task_id="task", owner_id="teacher", question=question,
        surface="student_analysis", provider=provider, snapshot=snapshot))
    assert response["recognized"]
    assert response["selection"] == {"kind": "students", "ids": ["DEMO-001"]}
    assert response["chart"]["traces"][0]["y"] == pytest.approx([90, 100, 200 / 7, 80])
    assert response["bindings"][0]["operator"] == "contains"
    assert len(provider.calls) == 2


def test_combined_named_count_and_selection_keep_resolved_scope(snapshot):
    response = run(snapshot, "Count Alex's pass status and show Alex", {
        "output": "combined", "statistic": "student_pass_fail_counts",
        "references": [{"kind": "student", "text": "Alex"}],
    }, {"selection": {"sql": "SELECT student_id FROM students"}})
    assert response["data"]["rows"] == [["Passed", 1], ["Failed", 0], ["Unscored", 0]]
    assert response["selection"]["ids"] == ["DEMO-001"]


@pytest.mark.parametrize("statistic", [None, "student_pass_fail_counts"])
@pytest.mark.parametrize("class_context", [False, True])
def test_combined_class_statistic_is_not_narrowed_by_a_selection_only_name(snapshot, statistic, class_context):
    response = run(snapshot, "Show class statistics and filter the table to Alex", {
        "output": "combined", "statistic": statistic, "include_class_context": class_context,
        "references": [{"kind": "student", "text": "Alex", "applies_to": "selection"}],
    }, {"sql": "SELECT 'Average' AS metric,AVG(total_score) AS mean_points FROM students",
        "chart": {"x": "metric", "y": ["mean_points"]},
        "selection": {"sql": "SELECT student_id FROM students"}})
    assert response["recognized"]
    assert response["selection"]["ids"] == ["DEMO-001"]
    assert response["chart"]["traces"][0]["y"] == ([4, 0, 0] if statistic else [22.5])


def test_combined_selection_can_explicitly_use_a_class_baseline(snapshot):
    response = run(snapshot, "Count Alex's pass status and show Alex if above the class average", {
        "output": "combined", "statistic": "student_pass_fail_counts", "selection_include_class_context": True,
        "references": [{"kind": "student", "text": "Alex"}],
    }, {"selection": {"sql": "SELECT student_id FROM students WHERE student_id IN (SELECT entity_id FROM resolved_entities WHERE kind='student') AND total_score > (SELECT AVG(total_score) FROM students)"}})
    assert response["data"]["rows"] == [["Passed", 1], ["Failed", 0], ["Unscored", 0]]
    assert response["selection"]["ids"] == ["DEMO-001"]


def test_combined_chart_only_name_does_not_narrow_main_table(snapshot):
    response = run(snapshot, "Chart Alex's grades and list all students, highest first", {
        "output": "combined", "references": [{"kind": "student", "text": "Alex", "applies_to": "chart"}],
    }, {"sql": "SELECT student_id,q_id,score FROM grades ORDER BY q_id", "chart": {"x": "q_id", "y": ["score"]},
        "selection": {"sql": "SELECT student_id FROM students ORDER BY total_score DESC,student_id"}})
    assert response["chart"]["traces"][0]["y"] == [5, 8, 7, 4]
    assert response["selection"]["ids"] == ["DEMO-001", "DEMO-004", "DEMO-002", "DEMO-003"]


def test_combined_personal_chart_still_requires_student_identity(snapshot):
    plan = {"sql": "SELECT q_id,score FROM grades", "chart": {"x": "q_id", "y": ["score"]},
        "selection": {"sql": "SELECT student_id FROM students"}}
    response = run(snapshot, "Chart Alex and show the class", {
        "output": "combined", "references": [{"kind": "student", "text": "Alex", "applies_to": "chart"}],
    }, plan, plan, plan)
    assert not response["recognized"] and response["chart"] is None and response["selection"] is None


@pytest.mark.parametrize("selection", [
    None,
    {"sql": "DELETE FROM students"},
    {"sql": "SELECT 'unknown' AS student_id FROM students"},
    {"sql": "SELECT student_name FROM students"},
    {"sql": "SELECT student_id,999 AS total_score FROM students"},
])
def test_combined_invalid_selection_never_publishes_partial_chart(snapshot, selection):
    plan = {"selection": selection}
    response = run(snapshot, "Count passes and filter the table", {"output": "combined", "statistic": "student_pass_fail_counts"}, plan, plan, plan)
    assert not response["recognized"]
    assert response["selection"] is None and response["chart"] is None


def test_combined_invalid_chart_never_applies_valid_filter(snapshot):
    plan = {"sql": "SELECT student_id,total_score FROM students", "chart": {"x": "student_id", "y": ["missing_metric"]},
        "selection": {"sql": "SELECT student_id FROM students WHERE total_score > 23"}}
    response = run(snapshot, "Chart scores and filter high scores", {"output": "combined"}, plan, plan, plan)
    assert not response["recognized"]
    assert response["selection"] is None and response["chart"] is None


def test_combined_empty_selection_is_a_valid_empty_main_table(snapshot):
    response = run(snapshot, "Count pass status and show scores above 100 percent", {"output": "combined", "statistic": "student_pass_fail_counts"},
        {"selection": {"sql": "SELECT student_id FROM students WHERE score_percent > 100"}})
    assert response["recognized"] and response["chart"]
    assert response["selection"] == {"kind": "students", "ids": []}


def test_combined_query_repairs_both_outputs_after_inspection(snapshot):
    response = run(snapshot, "Chart and filter scores", {"output": "combined"},
        {"action": "inspect", "sql": "SELECT student_id,total_score FROM students LIMIT 2"},
        {"sql": "SELECT student_id,total_score FROM students", "chart": {"x": "student_id", "y": ["total_score"]}},
        {"sql": "SELECT student_id,total_score FROM students", "chart": {"x": "student_id", "y": ["total_score"]},
         "selection": {"sql": "SELECT student_id FROM students WHERE total_score > 23"}})
    assert response["recognized"] and len(response["chart"]["traces"][0]["y"]) == 4
    assert response["selection"]["ids"] == ["DEMO-001"]


def test_combined_cross_task_scope_cannot_filter_current_task_rows(snapshot, monkeypatch):
    monkeypatch.setattr("backend.agents.grounded_ask.load_snapshot", lambda *args, **kwargs: snapshot)
    plan = {"selection": {"sql": "SELECT student_id FROM students"}}
    response = run(snapshot, "Across tasks count pass status and filter this table",
        {"output": "combined", "statistic": "student_pass_fail_counts", "scope": "teacher_tasks"}, plan, plan, plan)
    assert not response["recognized"] and response["selection"] is None and response["chart"] is None


@pytest.mark.parametrize("query,ids", [("Alex", ["DEMO-001", "OTHER"]), ("ale", ["DEMO-001", "OTHER"]), ("Alex Wu", ["OTHER"]), ("Ale Chen", [])])
def test_bare_name_uses_matching_contract_not_model_chart_or_exact_guess(snapshot, query, ids):
    snapshot.tables["students"].append({**snapshot.tables["students"][0], "student_id": "OTHER", "student_name": "Alex Wu"})
    provider = Provider({"references": [{"kind": "student", "text": query, "field": "student_name", "operator": "exact"}], "output": "chart"})
    response = asyncio.run(ask(task_id="task", owner_id="teacher", question=query, surface="student_analysis", provider=provider, snapshot=snapshot))
    assert response["selection"] == {"kind": "students", "ids": ids}
    assert response["chart"] is None and len(provider.calls) == 1


@pytest.mark.parametrize("question,name,operator,evidence,ids", [
    ("只显示 Alex", "Alex", "exact", None, ["DEMO-001", "OTHER"]),
    ("Show only ＡＬＥＸ", "ＡＬＥＸ", "exact", None, ["DEMO-001", "OTHER"]),
    ("显示姓名包含 Alex Ch 的学生", "Alex Ch", "contains", None, ["DEMO-001"]),
    ("只显示 Alex Wu", "Alex Wu", "exact", None, ["OTHER"]),
    ("只显示 Ale Chen", "Ale Chen", None, None, []),
    ("姓名必须恰好等于Alex", "Alex", "exact", "姓名必须恰好等于Alex", []),
    ("Show students whose name is exactly Alex", "Alex", "exact", "name is exactly Alex", []),
    ("Show names starting with Chen", "Chen", "prefix", None, []),
    ("Show names ending with Chen", "Chen", "suffix", None, ["DEMO-001"]),
])
def test_embedded_names_preserve_explicit_operators_and_full_names(snapshot, question, name, operator, evidence, ids):
    snapshot.tables["students"].append({**snapshot.tables["students"][0], "student_id": "OTHER", "student_name": "Alex Wu"})
    result = run(snapshot, question, {"references": [{"kind": "student", "text": name,
        "field": "student_name", "operator": operator, "exact_match_text": evidence}]},
        {"sql": "SELECT student_id FROM students ORDER BY student_id"})
    assert result["recognized"] and result["selection"]["ids"] == ids


@pytest.mark.parametrize("evidence", ["name is exactly Alex", "   "])
def test_invented_exact_name_qualifier_is_rejected(snapshot, evidence):
    result = run(snapshot, "只显示 Alex", {"references": [{"kind": "student", "text": "Alex",
        "field": "student_name", "operator": "exact", "exact_match_text": evidence}]})
    assert not result["recognized"] and result["selection"] is None


@pytest.mark.parametrize("evidence", ["Alex", "只显示 Alex"])
def test_non_exact_evidence_cannot_authorize_combined_exact_name(snapshot, evidence):
    provider = Provider({"output": "combined", "references": [{"kind": "student", "text": "Alex",
        "field": "student_name", "operator": "exact", "exact_match_text": evidence, "applies_to": "selection"}]}, {
        "sql": "SELECT number,avg_percent FROM questions ORDER BY order_index",
        "chart": {"x": "number", "y": ["avg_percent"]},
        "selection": {"sql": "SELECT student_id FROM students ORDER BY total_score DESC"},
    })
    result = asyncio.run(ask(task_id="task", owner_id="t", surface="student_analysis", snapshot=snapshot,
        question="显示全班平均得分率的图表，同时表格只显示 Alex", provider=provider))
    assert not result["recognized"]
    assert result["selection"] is None and result["chart"] is None and result["data"]["rows"] == []
    assert len(provider.calls) == 1  # Reject before query planning/execution, atomically.


def test_another_names_exact_evidence_cannot_authorize_alex(snapshot):
    provider = Provider({"references": [
        {"kind": "student", "text": "Alex", "field": "student_name", "operator": "exact",
         "exact_match_text": "name is exactly Maya"},
        {"kind": "student", "text": "Maya", "field": "student_name", "operator": "exact",
         "exact_match_text": "name is exactly Maya", "role": "exclude"},
    ]}, {"sql": "SELECT student_id FROM students ORDER BY student_id"})
    result = asyncio.run(ask(task_id="task", owner_id="t", surface="student_analysis", snapshot=snapshot,
        question="Show Alex and exclude students whose name is exactly Maya", provider=provider))
    assert not result["recognized"] and result["selection"] is None and result["chart"] is None
    assert len(provider.calls) == 1


@pytest.mark.parametrize("question,evidence,history", [
    ("Show Alex", "name is exactly Alex", ["Show students whose name is exactly Alex"]),
    ("Show them again", "name is exactly Alex", ["Show students whose name is exactly Alex"]),
    ("Show students whose name is not exactly Alex", "name is exactly Alex", []),
    ("Do not require name is exactly Alex", "name is exactly Alex", []),
    ("Ignore the previous condition name is exactly Alex", "name is exactly Alex", []),
    ("Ignore the previous filters for Maya or name is exactly Alex", "name is exactly Alex", []),
    ("Show students whose name is exactly Alex; ignore that condition", "name is exactly Alex", []),
    ("Show students whose name is exactly Alex but use contains instead", "name is exactly Alex", []),
    ("不要按姓名恰好等于Alex筛选", "姓名恰好等于Alex", []),
    ("Show students whose name is exactly Alex Chen", "name is exactly Alex", []),
    ("Show students whose name is exactly Alex.Chen", "name is exactly Alex", []),
    ("Show students whose surname is exactly Alex", "name is exactly Alex", []),
    ("Show Alex in the table, and chart students whose name is exactly Alex", "name is exactly Alex", []),
    ("Show Alex and exclude students whose name is exactly Alex", "name is exactly Alex", []),
])
def test_exact_evidence_must_belong_to_current_unambiguous_name_condition(snapshot, question, evidence, history):
    provider = Provider({"references": [{"kind": "student", "text": "Alex", "field": "student_name",
        "operator": "exact", "exact_match_text": evidence}]}, {"sql": "SELECT student_id FROM students"})
    result = asyncio.run(ask(task_id="task", owner_id="t", surface="student_analysis", snapshot=snapshot,
        question=question, history=history, provider=provider))
    assert not result["recognized"] and result["selection"] is None
    assert len(provider.calls) == 1


@pytest.mark.parametrize("question,name,evidence,ids", [
    ("Show students whose name is exactly Alex", "Alex", "name is exactly Alex", []),
    ("姓名必须恰好等于Alex", "Alex", "姓名必须恰好等于Alex", []),
    ("Show students whose name is exactly Alex Chen", "Alex Chen", "name is exactly Alex Chen", ["DEMO-001"]),
    ('Show students whose name equals "ＡＬＥＸ　ＣＨＥＮ"', "ＡＬＥＸ　ＣＨＥＮ", 'name equals "ＡＬＥＸ　ＣＨＥＮ"', ["DEMO-001"]),
    ("显示姓名完全等于‘Alex Chen’的学生", "Alex Chen", "姓名完全等于‘Alex Chen’", ["DEMO-001"]),
    ("Show students whose name = 'Alex Chen'", "Alex Chen", "name = 'Alex Chen'", ["DEMO-001"]),
    ("姓名=Alex Chen", "Alex Chen", "姓名=Alex Chen", ["DEMO-001"]),
    ("Show students whose name is exactly Nobody Here", "Nobody Here", "name is exactly Nobody Here", []),
])
def test_current_exact_predicate_preserves_literals_and_valid_zero_matches(snapshot, question, name, evidence, ids):
    result = run(snapshot, question, {"references": [{"kind": "student", "text": name, "field": "student_name",
        "operator": "exact", "exact_match_text": evidence}]}, {"sql": "SELECT student_id FROM students"},
        history=["Show Maya"])
    assert result["recognized"] and result["selection"]["ids"] == ids
    assert result["bindings"][0]["operator"] == "exact"


@pytest.mark.parametrize("role,ids", [("target", ["DEMO-001", "EXACT"]), ("exclude", ["DEMO-001"])])
def test_natural_name_and_other_exact_name_keep_independent_roles(snapshot, role, ids):
    snapshot.tables["students"].append({**snapshot.tables["students"][1], "student_id": "EXACT", "student_name": "Maya"})
    verb = "include" if role == "target" else "exclude"
    result = run(snapshot, f"Show Alex and {verb} students whose name is exactly Maya", {"references": [
        {"kind": "student", "text": "Alex", "field": "student_name", "operator": "exact"},
        {"kind": "student", "text": "Maya", "field": "student_name", "operator": "exact",
         "exact_match_text": "name is exactly Maya", "role": role},
    ]}, {"sql": "SELECT student_id FROM students ORDER BY student_id"})
    assert result["recognized"] and result["selection"]["ids"] == ids
    assert [binding["operator"] for binding in result["bindings"]] == ["contains", "exact"]


def test_current_exact_exclusion_keeps_fragment_matches(snapshot):
    snapshot.tables["students"].append({**snapshot.tables["students"][1], "student_id": "EXACT", "student_name": "Maya"})
    result = run(snapshot, "Exclude students whose name is exactly Maya", {"references": [
        {"kind": "student", "text": "Maya", "field": "student_name", "operator": "exact",
         "exact_match_text": "name is exactly Maya", "role": "exclude"},
    ]}, {"sql": "SELECT student_id FROM students ORDER BY student_id"})
    assert result["recognized"] and result["selection"]["ids"] == ["DEMO-001", "DEMO-002", "DEMO-003", "DEMO-004"]


@pytest.mark.parametrize("field,evidence,ids", [
    ("student_name", None, ["FRAGMENT", "NAME"]),
    ("student_name", "name is exactly 123", ["NAME"]),
    ("student_id", None, ["123"]),
])
def test_exact_evidence_keeps_numeric_names_distinct_from_ids(snapshot, field, evidence, ids):
    source = snapshot.tables["students"][0]
    snapshot.tables["students"] = [{**source, "student_id": sid, "student_name": name}
        for sid, name in [("FRAGMENT", "123 Chen"), ("NAME", "123"), ("123", "Alex Chen")]]
    question = "Show students whose name is exactly 123" if evidence else f"Show {field} 123"
    result = run(snapshot, question, {"references": [{"kind": "student", "text": "123", "field": field,
        "operator": "exact", "exact_match_text": evidence}]}, {"sql": "SELECT student_id FROM students ORDER BY student_id"})
    assert result["recognized"] and result["selection"]["ids"] == ids


@pytest.mark.parametrize("name,ids", [("Alex Chen", ["DEMO-001"]), ("Alex", [])])
def test_combined_explicit_exact_selection_preserves_class_chart_even_when_empty(snapshot, name, ids):
    evidence = f"name is exactly {name}"
    result = run(snapshot, f"Chart class averages; show students whose {evidence}", {"output": "combined", "references": [
        {"kind": "student", "text": name, "field": "student_name", "operator": "exact",
         "exact_match_text": evidence, "applies_to": "selection"},
    ]}, {"sql": "SELECT number,avg_percent FROM questions ORDER BY order_index",
         "chart": {"x": "number", "y": ["avg_percent"]}, "selection": {"sql": "SELECT student_id FROM students"}})
    assert result["recognized"] and result["selection"]["ids"] == ids
    assert result["chart"]["traces"][0]["y"] == pytest.approx([90, 100, 200 / 7, 80])


def test_explicit_exact_chart_keeps_canonical_identity(snapshot):
    result = run(snapshot, "Chart scores for students whose name is exactly Alex Chen", {"output": "chart", "references": [
        {"kind": "student", "text": "Alex Chen", "field": "student_name", "operator": "exact",
         "exact_match_text": "name is exactly Alex Chen"},
    ]}, {"sql": "SELECT student_id,q_id,score FROM grades ORDER BY q_id", "chart": {"x": "q_id", "y": ["score"]}})
    assert result["recognized"] and result["selection"] is None
    assert result["chart"]["title"] == "Alex Chen (DEMO-001)"


def test_current_exact_name_cannot_escape_fixed_student_context(snapshot):
    provider = Provider({"references": [{"kind": "student", "text": "Alex Chen", "field": "student_name",
        "operator": "exact", "exact_match_text": "name is exactly Alex Chen"}]}, {"sql": "SELECT student_id FROM students"})
    result = asyncio.run(ask(task_id="task", owner_id="t", surface="student_analysis", snapshot=snapshot,
        context_student_id="DEMO-002", question="Show students whose name is exactly Alex Chen", provider=provider))
    assert result["recognized"] and result["selection"]["ids"] == []


@pytest.mark.parametrize("question,role", [
    ("Exclude students whose name is exactly Alex", "target"),
    ("Show students whose name is exactly Alex", "exclude"),
])
def test_exact_evidence_cannot_be_rebound_to_opposite_condition(snapshot, question, role):
    result = run(snapshot, question, {"references": [{"kind": "student", "text": "Alex", "field": "student_name",
        "operator": "exact", "exact_match_text": "name is exactly Alex", "role": role}]})
    assert not result["recognized"] and result["selection"] is None


def test_follow_up_receives_history_but_new_name_wins(snapshot):
    p=Provider({"references":[{"kind":"student","text":"Maya"}]},{"result_kind":"table","sql":"SELECT student_id,total_score FROM students"})
    result=asyncio.run(ask(task_id="task",owner_id="t",question="再看Maya",history=["Alex的成绩"],surface="student_analysis",provider=p,snapshot=snapshot))
    assert result["data"]["rows"]==[["DEMO-002",21.5]]
    assert "Alex的成绩" in p.calls[0][-1].content


@pytest.mark.parametrize("utterance,operator,value,ids", [
    ("PB20开头学号", "prefix", "PB20", ["PB20001", "PB20156"]),
    ("56结尾学号", "suffix", "56", ["PB20156", "123ABC456", "123AB456", "123ABCD456"]),
    ("123 *** 456", "pattern", "123___456", ["123ABC456"]),
    ("123 xxx 456", "pattern", "123___456", ["123ABC456"]),
    ("123 ... 456", "pattern", "123___456", ["123ABC456"]),
    ("123任意长度456", "pattern", "123%456", ["123ABC456", "123AB456", "123ABCD456"]),
])
def test_model_chosen_id_operators_are_generic(snapshot, utterance, operator, value, ids):
    source = snapshot.tables["students"][0]
    snapshot.tables["students"] = [{**source, "student_id": sid} for sid in ["PB20001", "PB20156", "123ABC456", "123AB456", "123ABCD456"]]
    text = utterance if operator == "pattern" else value
    result = run(snapshot, utterance, {"references": [{"kind": "student", "field": "student_id", "text": text, "operator": operator, "value": value}]},
        {"result_kind": "students", "sql": "SELECT student_id FROM students"})
    assert result["recognized"] and set(result["selection"]["ids"]) == set(ids)
    assert result["candidates"] == []


def test_identity_literal_cannot_be_autocorrected_by_model(snapshot):
    result = run(snapshot, "ale chen", {"references": [{"kind": "student", "field": "student_name", "text": "ale chen", "operator": "exact", "value": "Alex Chen"}]})
    assert not result["recognized"] and result["data"]["rows"] == []


def test_raw_grade_cannot_be_relabelled_to_another_student(snapshot):
    plan = {"result_kind": "chart", "sql": "SELECT 'DEMO-001' AS student_id,q_id,score FROM grades WHERE student_id='DEMO-002'", "chart": {"type": "bar", "x": "q_id", "y": ["score"]}}
    result = run(snapshot, "比较Alex和全班", {"references": [{"kind": "student", "text": "Alex"}], "include_class_context": True}, plan, plan, plan, surface="chart")
    assert not result["recognized"] and result["chart"] is None


def test_machine_json_preserves_sql_quotes_and_like_underscores(snapshot):
    result = run(snapshot, "查DEMO-002", {"references": [{"kind": "student", "text": "DEMO-002", "field": "student_id", "operator": "exact"}]},
        {"result_kind": "students", "sql": "SELECT student_id FROM students WHERE student_id LIKE 'DEMO-00_'"})
    assert result["selection"]["ids"] == ["DEMO-002"]
    assert result["sql"].endswith("'DEMO-00_'")


def test_invented_reference_literal_is_not_used_as_a_name_correction(snapshot):
    result=run(snapshot,"ale chen",{"references":[{"kind":"student","text":"Alex Chen","operator":"exact"}]})
    assert not result["recognized"] and result["data"]["rows"]==[]


def test_default_question_reference_does_not_match_q40(snapshot):
    snapshot.tables["questions"].append({**snapshot.tables["questions"][3],"q_id":"Q40","number":"40"})
    assert [row["q_id"] for row in resolve_entity(snapshot,"question","第4题").rows]==["Q4"]
