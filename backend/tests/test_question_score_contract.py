from __future__ import annotations

from backend.tests.rubric_fixtures import review_compiler  # noqa: F401

import base64
import io
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import BackgroundTasks, HTTPException, UploadFile
from pydantic import ValidationError as PydanticValidationError
from starlette.datastructures import Headers

from backend.api.task_preparation import (
    MAX_SOURCE_BYTES,
    RetryQuestionPreparationRequest,
    StartQuestionPreparationRequest,
    _read_source,
    _source_role_ocr_purpose,
    _validate_source_upload,
    preflight_problem_source,
    question_preparation_capabilities,
    retry_question_preparation,
)
from backend.models import QuestionScorePolicy
from backend.services.question_preparation_artifacts import BasePreparationPayloadV1
from backend.services.question_structure import annotate_major_question_structures
from backend.skills.question_score import (
    InterpretedQuestionScore,
    InterpretedQuestionScorePlan,
    resolve_question_score_policy,
)


from backend.tests.test_file_processing import _valid_png_1x1

PNG_1X1 = _valid_png_1x1()


def _problems():
    return {
        "q1": {"q_id": "q1", "number": "1", "stem": "First question"},
        "q2": {"q_id": "q2", "number": "2", "stem": "Second question"},
    }


def test_question_preparation_request_defaults_to_reviewable_ten_points():
    request = StartQuestionPreparationRequest(
        source_tokens=["source-1"],
        expected_workflow_revision=0,
    )

    assert request.score_policy == QuestionScorePolicy()
    assert request.score_policy.mode == "default_10"


@pytest.mark.asyncio
async def test_failed_question_preparation_reuses_sources_with_frozen_model(
    monkeypatch,
):
    workflow = SimpleNamespace(
        workflow_revision=8,
        last_failed_job_id="failed-question-job",
    )
    failed = SimpleNamespace(
        id="failed-question-job",
        assignment_id="question-task",
        operation_type="question_preparation",
        status="error",
        error_code="provider_timeout",
        checkpoint={},
        payload={
            "question_preparation_version": 2,
            "source_tokens": ["prepared-source-1"],
            "base_workflow_revision": 7,
            "requested_workflow_revision": 7,
            "replace_confirmed": False,
            "score_policy": {"mode": "default_10"},
            "recognition_provider_id": "provider-original",
        },
    )
    monkeypatch.setattr(
        "backend.api.task_preparation.workflow_repository.get_live_workflow",
        lambda *_args, **_kwargs: workflow,
    )
    monkeypatch.setattr(
        "backend.api.task_preparation.workflow_repository.get_operation",
        lambda *_args, **_kwargs: failed,
    )
    captured = {}

    async def fake_start(**kwargs):
        captured.update(kwargs)
        return {"status": "started", "job_id": "retry-job"}

    monkeypatch.setattr(
        "backend.api.task_preparation._start_question_preparation",
        fake_start,
    )

    response = await retry_question_preparation(
        task_id="question-task",
        job_id="failed-question-job",
        request=RetryQuestionPreparationRequest(
            recognition_provider_id="provider-original",
            expected_workflow_revision=8,
        ),
        background_tasks=BackgroundTasks(),
        current=SimpleNamespace(id="question-owner"),
        registry=MagicMock(),
    )

    assert response == {
        "status": "started",
        "job_id": "retry-job",
        "reused_prepared_sources": True,
    }
    assert captured["allow_prepared_source_reuse"] is True
    assert captured["request"].source_tokens == ["prepared-source-1"]
    assert captured["request"].recognition_provider_id == "provider-original"
    assert captured["request"].expected_workflow_revision == 8
    assert captured["input_workflow_revision"] == 7
    assert captured["retry_source_contract"] == failed.payload


@pytest.mark.parametrize(
    "payload",
    [
        {"mode": "uniform"},
        {"mode": "uniform", "uniform_max_score": 0},
        {"mode": "per_question"},
        {"mode": "default_10", "uniform_max_score": 5},
        {"mode": "per_question", "per_question_text": "   "},
    ],
)
def test_question_score_policy_rejects_ambiguous_or_invalid_config(payload):
    with pytest.raises(PydanticValidationError):
        QuestionScorePolicy.model_validate(payload)


@pytest.mark.asyncio
async def test_default_and_uniform_score_policies_do_not_call_provider():
    provider = MagicMock()

    default = await resolve_question_score_policy(
        _problems(), QuestionScorePolicy(), provider
    )
    uniform = await resolve_question_score_policy(
        _problems(),
        QuestionScorePolicy(mode="uniform", uniform_max_score=5),
        provider,
    )

    assert {row.max_score for row in default.values()} == {10}
    assert {row.source for row in default.values()} == {"default_10"}
    assert {row.review_status for row in default.values()} == {"confirmed"}
    assert {row.issue_code for row in default.values()} == {None}
    assert {row.max_score for row in uniform.values()} == {5}
    assert {row.source for row in uniform.values()} == {"uniform"}
    assert {row.review_status for row in uniform.values()} == {"confirmed"}
    provider.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("number, stem, expected", [
    ("1", "（８．５分）求极限。(1) 计算（3分）", 8.5),
    ("2", "## **第二题**【本题满分：12分】证明结论。", 12),
    ("1.2", "Problem 1.2: [7.25 pts] Find x.", 7.25),
    ("3", "3. (5 points) Explain.", 5),
    ("4", "4、共15分 求解。", 15),
    ("4", "第4题15分\n求解。", 15),
    ("1", "3分 线外投篮。", None),
    ("1", "3分，换成秒是多少？", None),
    ("1", "5分\t求解。", 5),
    ("1", "8 pts | Solve.", 8),
    ("1", "Worth 8 points Solve.", 8),
    ("1", "Points: 8 Solve.", 8),
    ("1", "8 pts total Solve.", 8),
    ("1", "3 points A, B and C form a triangle.", None),
    ("1", "8 points A block slides on ice. Find its speed.", None),
    ("1", "8 points each. Answer the following.", None),
    ("1", "(8 points) Each answer must be justified.", 8),
    ("1", "(2 points) per item. Answer all five items below.", None),
    ("1", "[2 pts.] PER question.", None),
    ("1", "(2 points) for each item.", None),
    ("1", "(2 points) for each item\n(a) A\n(b) B", None),
    ("1", "(2 points) for each correct answer. Answer all five items below.", None),
    ("1", "(2 points) for each correct answer, 5 items.", None),
    ("1", "[2 pts] FOR EVERY CORRECT RESPONSE.", None),
    ("1", "(2 marks) for each answer.", None),
    ("1", "(8 marks) For each of the following, explain your reasoning.", 8),
    ("1", "(8 points) For each item, show your work.", 8),
    ("1", "(8 points) For each correct statement, explain why it holds.", 8),
    ("1", "(2 marks) each. Choose five.", None),
    ("1", "（2分）每项，共五项。", None),
    ("1", "(8 points) Each item must be justified.", 8),
    ("1", "（2分）/小题。回答五个小题。", None),
    ("2", "Question 2 – 6 pts.\nSolve.", 6),
    ("1", "(2 pts each) Choose two.", None),
    ("1", "Point A lies on the circle.", None),
    ("1", "(8分] 括号不完整。", None),
    ("1", "第2题（20分）解答。", None),
    ("1", "(1) (3分) 第一问 (2) (4分) 第二问", None),
    ("1", "求解。\n(a) 证明（3分） (b) 验算（4分）", None),
    ("1", "15分钟后还有多少水？", None),
    ("1", "（0分）无效", None),
    ("1", "(-2 points) Deduction", None),
    ("1", "[10001 points] Invalid", None),
    ("1", "（3.125分）精度超限", None),
])
async def test_only_explicit_major_heading_points_replace_the_default(number, stem, expected):
    rows = {"q1": dict(number=number, stem=stem, max_score=99, criterion="满分20分"), "q2": _problems()["q2"]}
    scores = await resolve_question_score_policy(rows, QuestionScorePolicy(), None)
    assert scores["q1"].max_score == (expected or 10)
    assert scores["q1"].source == ("question_stem" if expected else "default_10")
    assert scores["q1"].review_status == "confirmed" and not scores["q1"].issue_code
    assert scores["q2"].max_score == 10 and scores["q2"].source == "default_10"


@pytest.mark.asyncio
@pytest.mark.parametrize("annotation", [
    "8 points", "8 PT", "8 pt.", "8Pts", "8 PTS.", "8 mark", "8 marks",
    "8 point(s)", "8 pt(s)", "8 pts total", "Worth 8 points", "Points: 8", "Score: 8",
])
async def test_english_heading_scores_with_and_without_brackets(annotation):
    rows = {"q1": dict(number="1", stem=f"Question 1: {annotation}\nSolve for x."),
            "q2": dict(number="2", stem=f"({annotation}) Prove the claim.")}
    scores = await resolve_question_score_policy(rows, QuestionScorePolicy(), None)
    assert [s.max_score for s in scores.values()] == [8, 8]


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [True, False])
async def test_extraction_uses_model_total_or_null_without_an_extra_call(monkeypatch, partial):
    from unittest.mock import AsyncMock
    from backend.agents import ingest_agent

    cases = [
        ("3 points determine a plane. Explain under what conditions.", None),
        ("（8分）证明结论。", 8),
        ("7.5 pts Solve.", 7.5),
        ("(6 points) Uncertain.", None),
        ("[4 pts] Invalid reply.", 0),
        ("(8 points) Invalid reply.", 10001),
        ("(1 pt) Invalid reply.", True),
        ("(5 points) Invalid reply.", {"score": 5}),
        ("(2 points) per item. Answer all five items below.", None),
        ("(2 points) for each correct answer.", None),
    ]
    items = [dict(q_id=f"q{i}", number=str(i), stem=stem, printed_max_score=score,
                  criterion="", type="概念题") for i, (stem, score) in enumerate(cases, 1)]
    source = "\n".join(f"Question {item['number']}: {item['stem']}" for item in items)
    source = source.replace("Question 2: ", "Question 2:\n")
    call = AsyncMock(return_value=SimpleNamespace(content=json.dumps({"problems": items})))
    monkeypatch.setattr(ingest_agent, "ainvoke_with_retry", call)
    problems = await ingest_agent._extract_problems_call(
        source, SimpleNamespace(provider_id="test"), partial_source=partial,
    )
    call.assert_awaited_once()
    assert "printed_max_score" in call.await_args.args[1][0].content
    for item in problems.values():
        item.pop("source_incomplete", None)
        assert "printed_score_verified" not in item
    restored = BasePreparationPayloadV1(problem_data=annotate_major_question_structures(problems)).problem_data
    assert restored["q4"]["printed_max_score"] is None
    defaults = await resolve_question_score_policy(restored, QuestionScorePolicy(), None)
    assert [r.max_score for r in defaults.values()] == [10, 8, 7.5, 10, 10, 10, 10, 10, 10, 10]
    teacher = await resolve_question_score_policy(restored, QuestionScorePolicy(mode="uniform", uniform_max_score=10), None)
    assert [key for key, r in teacher.items() if r.issue_code] == ["q2", "q3"]
    assert all(r.max_score == 10 for r in teacher.values())
    call.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [True, False])
@pytest.mark.parametrize("qualified", [True, False])
@pytest.mark.parametrize("order", [(0, 1, 2), (1, 0), (1,)])
async def test_repeated_numbers_keep_their_own_extracted_total(monkeypatch, partial, qualified, order):
    from unittest.mock import AsyncMock
    from backend.agents import ingest_agent

    source = ("Section A\nQuestion 1: (4 points) Find x.\n"
              "Section B\nQuestion 1: (8 pts) Find y.\n"
              "Section C\nQuestion 1: Find z.")
    items = [
        dict(q_id=f"q{i}", number=f"Section {section} / 1" if qualified else "1",
             stem=stem, printed_max_score=score, criterion="", type="计算题")
        for i, (section, stem, score) in enumerate([
            ("A", "(4 points) Find x.", 4), ("B", "(8 pts) Find y.", 8),
            ("C", "Find z.", None),  # Cannot borrow another section's score.
        ], 1)
    ]
    reply = {"problems": [items[i] for i in order]}
    call = AsyncMock(return_value=SimpleNamespace(content=json.dumps(reply)))
    monkeypatch.setattr(ingest_agent, "ainvoke_with_retry", call)
    rows = await ingest_agent._extract_problems_call(source, SimpleNamespace(provider_id="test"), partial_source=partial)
    defaults = await resolve_question_score_policy(rows, QuestionScorePolicy(), None)
    assert [r.max_score for r in defaults.values()] == [(4, 8, 10)[i] for i in order]
    teacher = await resolve_question_score_policy(rows, QuestionScorePolicy(mode="uniform", uniform_max_score=4), None)
    assert [r.stem_max_score for r in teacher.values()] == [(None, 8, None)[i] for i in order]
    call.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [True, False])
async def test_major_totals_survive_multiline_stems_subpart_numbers_and_page_footers(monkeypatch, partial):
    from unittest.mock import AsyncMock
    from backend.agents import ingest_agent

    source = "一、计算各式\n4. A\n5. B\n6. C\n"
    items = [dict(q_id="q1", number="一", stem=source, criterion="", printed_max_score=None)]
    for i, (number, score) in enumerate(zip("四五六", [15, 15, 8]), 4):
        heading = f"{number}、({score} 分) 求函数"
        source += f"{heading} f(x) 的极限。\n第 {i} 页, 共 6 页\n"
        items.append(dict(q_id=f"q{len(items) + 1}", number=number, stem=f"{heading}\n$f(x)$ 的极限。",
                          criterion="", printed_max_score=score))
    call = AsyncMock(return_value=SimpleNamespace(content=json.dumps({"problems": items})))
    monkeypatch.setattr(ingest_agent, "ainvoke_with_retry", call)
    rows = await ingest_agent._extract_problems_call(source, SimpleNamespace(provider_id="test"), partial_source=partial)
    for row in rows.values():
        row.pop("source_incomplete", None)
    snapshot = BasePreparationPayloadV1(problem_data=annotate_major_question_structures(rows)).model_dump_json()
    restored = BasePreparationPayloadV1.model_validate_json(snapshot).problem_data
    defaults = await resolve_question_score_policy(restored, QuestionScorePolicy(), None)
    assert [r.max_score for r in defaults.values()] == [10, 15, 15, 8]
    teacher = await resolve_question_score_policy(restored, QuestionScorePolicy(mode="uniform", uniform_max_score=10), None)
    assert [r.stem_max_score for r in teacher.values()] == [None, 15, 15, 8]
    assert all(r.max_score == 10 for r in teacher.values())
    call.assert_awaited_once()


@pytest.mark.asyncio
async def test_legacy_score_decisions_and_ocr_still_restore_without_model_field():
    rows = {
        "q1": dict(q_id="q1", number="1", stem="7 pts Solve.", criterion="", printed_score_verified=True),
        "q2": dict(q_id="q2", number="2", stem="(5 pts) Ambiguous.", criterion="", printed_score_verified=False),
        "q3": dict(q_id="q3", number="3", stem="(8 pts) Solve.", criterion=""),
    }
    rows = annotate_major_question_structures(rows)
    restored = BasePreparationPayloadV1(problem_data=rows).problem_data
    assert restored == rows
    scores = await resolve_question_score_policy(restored, QuestionScorePolicy(), None)
    assert [r.max_score for r in scores.values()] == [7, 10, 8]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["default_10", "uniform", "per_question"])
@pytest.mark.parametrize("rate", ["per item. Answer all five items below.", "for each correct answer"])
async def test_ocr_prose_is_not_a_score_or_a_teacher_conflict(mode, rate):
    from backend.agents.question_preparation_agent import prepare_ocr_question_packages
    from backend.progress.tracker import ProgressReporter

    text = ("Question 1: 3 points determine a plane. Explain under what conditions.\n"
            "2. 3分线外投篮，命中率是多少？\n"
            f"Question 3: (2 points) {rate}\n(a) A\n(b) B\n(c) C\n(d) D\n(e) E\n"
            "4. (8 points) Explain why.")
    options = {"uniform_max_score": 10} if mode == "uniform" else (
        {"per_question_text": "第1–4题每题10分"} if mode == "per_question" else {})
    rows = await prepare_ocr_question_packages(
        [(SimpleNamespace(role="problem", filename="paper.md"), text)],
        provider_id="ocr", reporter=ProgressReporter("ocr-prose"), score_policy=QuestionScorePolicy(mode=mode, **options),
    )
    for key in ("q1", "q2", "q3"):
        assert rows[key]["max_score"] == 10
        assert rows[key]["max_score_source"] == ("per_question_text" if mode == "per_question" else mode)
        assert not any(i["field"] == "max_score" for i in rows[key]["preparation_issues"])
    assert rows["q4"]["max_score"] == (8 if mode == "default_10" else 10)
    assert [i["code"] for i in rows["q4"]["preparation_issues"] if i["field"] == "max_score"] == (
        [] if mode == "default_10" else ["max_score_conflict"])


@pytest.mark.asyncio
async def test_ocr_english_scores_with_no_separator_after_question_number():
    from backend.agents.question_preparation_agent import prepare_ocr_question_packages
    from backend.progress.tracker import ProgressReporter

    text = ("Question 1 (1 point) Explain.\nProblem 2.1 [2.5 pts.] Calculate.\n"
            "Q3 5 PT\nSolve.\n4. Explain.\nQuestion 12 points to another example.\n"
            "Question 5 (2 points) per item. Answer all five items below.")
    rows = await prepare_ocr_question_packages(
        [(SimpleNamespace(role="problem", filename="paper.md"), text)],
        provider_id="ocr", reporter=ProgressReporter("english-ocr-scores"), score_policy=QuestionScorePolicy(),
    )
    assert [(r["number"], r["max_score"]) for r in rows.values()] == [("1", 1), ("2.1", 2.5), ("3", 5), ("4", 10), ("5", 10)]


@pytest.mark.asyncio
@pytest.mark.parametrize("policy, expected, conflict", [
    (QuestionScorePolicy(), 8, False),
    (QuestionScorePolicy(mode="uniform", uniform_max_score=8), 8, False),
    (QuestionScorePolicy(mode="uniform", uniform_max_score=10), 10, True),
    (QuestionScorePolicy(mode="per_question", per_question_text="第1题12分，第2题5分"), 12, True),
])
async def test_ocr_score_precedence_and_public_review(policy, expected, conflict):
    from backend.agents.question_preparation_agent import prepare_ocr_question_packages
    from backend.progress.tracker import ProgressReporter
    from backend.services.question_preparation_diagnostics import preparation_review, public_preparation_review

    source = SimpleNamespace(role="problem", filename="paper.md")
    rows = await prepare_ocr_question_packages(
        [(source, "1. （8分）解方程。\n2. 证明结论。")],
        provider_id="ocr", reporter=ProgressReporter("ocr-scores"), score_policy=policy,
    )
    assert rows["q1"]["max_score"] == expected
    assert rows["q2"]["max_score"] == (policy.uniform_max_score or (5 if policy.mode == "per_question" else 10))
    assert rows["q1"]["rubric_point_summary"]["major_max_score"] == str(expected)
    review = public_preparation_review(preparation_review(rows))
    warnings = [i for r in review for i in r["issues"] if i["field"] == "max_score"]
    assert len(warnings) == int(conflict)
    if conflict:
        assert warnings[0]["code"] == "max_score_conflict" and warnings[0]["severity"] == "warning"
        assert warnings[0]["details"] == {"stem_max_score": 8, "teacher_max_score": expected}


@pytest.mark.asyncio
async def test_per_question_policy_keeps_matches_and_flags_unmatched(monkeypatch):
    async def structured_call(*_args, **_kwargs):
        return (
            InterpretedQuestionScorePlan(scores=[
                InterpretedQuestionScore(q_id="q1", max_score=5),
                InterpretedQuestionScore(q_id="unknown", max_score=99),
            ]),
            SimpleNamespace(content="{}"),
        )

    monkeypatch.setattr(
        "backend.skills.question_score.structured_llm_call", structured_call
    )

    resolved = await resolve_question_score_policy(
        _problems(),
        QuestionScorePolicy(
            mode="per_question",
            per_question_text="第一题 5 分，第二题未说明。",
        ),
        MagicMock(),
    )

    assert resolved["q1"].max_score == 5
    assert resolved["q1"].source == "per_question_text"
    assert resolved["q1"].review_status == "needs_review"
    assert resolved["q2"].max_score == 10
    assert resolved["q2"].source == "default_10"
    assert resolved["q2"].issue_code == "max_score_not_found"


def _seed_question_task(owner_id: str, task_id: str):
    from backend.db import assignment_repository, workflow_repository
    from backend.db.models import AssignmentRecord, CourseRecord, UserRecord
    from backend.db.session import session_scope

    with session_scope() as session:
        session.add(UserRecord(
            id=owner_id,
            username=owner_id,
            password_hash="hash",
            role="teacher",
            is_active=True,
        ))
        session.flush()
        session.add(CourseRecord(
            id=f"{task_id}-course",
            name="Course",
            teacher_id=owner_id,
        ))
        session.flush()
        session.add(AssignmentRecord(
            id=task_id,
            course_id=f"{task_id}-course",
            teacher_id=owner_id,
            name="Assignment",
            status="draft",
            version=1,
        ))
    workflow_repository.ensure_workflow(assignment_id=task_id, owner_id=owner_id)
    assignment_repository.add_question(
        assignment_id=task_id,
        teacher_id=owner_id,
        q_id="q1",
        order_index=0, number="1",
        type="概念题",
        stem="Question",
        criterion="Reasoning 100%",
        max_score=10,
        source={
            "presentation": {
                "review_status": "needs_review",
                "max_score_source": "default_10",
                "max_score_review_status": "needs_review",
                "preparation_issues": [{
                    "field": "max_score",
                    "code": "default_max_score_requires_review",
                }],
            }
        },
    )


def test_task_problem_contract_serializes_and_edits_authoritative_max_score():
    from backend.services import task_facade

    owner_id = "score-owner"
    task_id = "score-task"
    _seed_question_task(owner_id, task_id)

    before = task_facade.get_task(task_id=task_id, owner_id=owner_id, full=True)
    assert before["problem_data"]["q1"]["max_score"] == 10
    assert before["problem_data"]["q1"]["max_score_source"] == "default_10"
    assert before["problem_data"]["q1"]["max_score_review_status"] == "confirmed"
    assert before["problem_data"]["q1"]["review_status"] == "needs_review"
    assert before["problem_data"]["q1"]["preparation_issues"] == []

    response = task_facade.update_problem(
        task_id=task_id,
        owner_id=owner_id,
        q_id="q1",
        patch={"max_score": 5},
    )

    problem = response["problem"]
    assert problem["max_score"] == 5
    assert problem["max_score_source"] == "teacher_edited"
    assert problem["max_score_review_status"] == "confirmed"
    assert not [
        issue
        for issue in problem["preparation_issues"]
        if issue.get("field") == "max_score"
    ]


def test_question_preparation_capabilities_keep_teacher_images_but_ocr_default_off():
    owner_id = "score-capability-owner"
    task_id = "score-capability-task"
    _seed_question_task(owner_id, task_id)
    registry = MagicMock()
    registry.pick_vision.return_value = MagicMock()

    capabilities = question_preparation_capabilities(
        task_id,
        current=SimpleNamespace(id=owner_id),
        registry=registry,
    )

    assert ".jpg" in capabilities["source_roles"]["problem"]["accepted_extensions"]
    assert ".webp" in capabilities["source_roles"]["rubric"]["accepted_extensions"]
    assert ".jpg" in capabilities["source_roles"]["programming_tests"]["accepted_extensions"]
    assert capabilities["source_roles"]["rubric"]["allow_vision"] is False
    assert capabilities["source_roles"]["programming_tests"]["allow_vision"] is False
    assert capabilities["reader"]["material_ocr_opt_in_supported"] is True
    assert capabilities["reader"]["material_ocr_default_enabled"] is False
    assert capabilities["reader"]["images"] is True


def test_question_preparation_capabilities_keep_images_selectable_without_vision():
    owner_id = "score-no-vision-owner"
    task_id = "score-no-vision-task"
    _seed_question_task(owner_id, task_id)
    registry = MagicMock()
    registry.pick_vision.return_value = None

    capabilities = question_preparation_capabilities(
        task_id,
        current=SimpleNamespace(id=owner_id),
        registry=registry,
    )

    for role in ("problem", "reference_answer", "rubric", "programming_tests"):
        assert ".png" in capabilities["source_roles"][role]["accepted_extensions"]
    assert ".json" in capabilities["source_roles"]["programming_tests"]["accepted_extensions"]
    assert capabilities["reader"]["ocr"] is False
    assert capabilities["reader"]["images"] is False
    assert capabilities["reader"]["scanned_pdf"] is False


@pytest.mark.parametrize(
    ("role", "filename", "content_type", "has_vision", "error_code"),
    [
        ("problem", "questions.png", "image/png", True, None),
        ("reference_answer", "answers.webp", "image/webp", True, None),
        ("reference_answer", "answers.png", "image/png", True, None),
        ("rubric", "rubric.jpg", "image/jpeg", True, None),
        ("problem", "questions.png", "image/png", False, None),
        ("programming_tests", "cases.png", "image/png", True, None),
        ("programming_tests", "cases.json", "application/json", False, None),
        ("rubric", "rubric.json", "application/json", True, "source_type_not_allowed"),
    ],
)
def test_source_upload_role_extension_matrix(
    role, filename, content_type, has_vision, error_code
):
    upload = UploadFile(
        file=io.BytesIO(b"payload"),
        filename=filename,
        headers=Headers({"content-type": content_type}),
    )

    if error_code is None:
        assert _validate_source_upload(
            upload, role=role, has_vision=has_vision
        ) == f".{filename.rsplit('.', 1)[1]}"
        return

    with pytest.raises(HTTPException) as exc:
        _validate_source_upload(upload, role=role, has_vision=has_vision)
    assert exc.value.detail["code"] == error_code


def test_source_upload_rejects_declared_mime_mismatch():
    upload = UploadFile(
        file=io.BytesIO(b"payload"),
        filename="questions.png",
        headers=Headers({"content-type": "text/plain"}),
    )

    with pytest.raises(HTTPException) as exc:
        _validate_source_upload(upload, role="problem", has_vision=True)

    assert exc.value.status_code == 415
    assert exc.value.detail["code"] == "source_mime_type_not_allowed"


class _FakeVisionProvider:
    provider_id = "vision-provider"
    provider_type = "test"
    supports_vision = True
    model = "vision-model"

    def __init__(self):
        self.calls = []

    async def ainvoke_vision(self, prompt, images, **kwargs):
        from backend.llm.request_timeouts import current_response_scope
        scope = current_response_scope()
        if scope is None:
            return await self._response(prompt, images, **kwargs)
        return await scope.run_response(lambda: self._response(prompt, images, **kwargs))

    async def _response(self, prompt, images, **kwargs):
        self.calls.append({"prompt": prompt, "images": images})
        return SimpleNamespace(
            content="Question 1: OCR result",
            provider=self.provider_id,
            model=self.model,
            duration_ms=1,
            input_tokens=5,
            output_tokens=5,
            finish_reason="stop",
        )


class _VisionRegistry:
    def __init__(self):
        self.provider = _FakeVisionProvider()

    def pick_default(self):
        return self.provider

    def pick_vision(self, _preferred=None):
        return self.provider

    def list_configs(self):
        return [{"provider_id": self.provider.provider_id, "enabled": True}]

    def get(self, provider_id):
        return self.provider if provider_id == self.provider.provider_id else None


@pytest.mark.parametrize(
    ("role", "filename", "prompt_fragment"),
    [
        ("problem", "questions.png", "problem statements"),
        ("reference_answer", "answers.png", "reference"),
    ],
)
@pytest.mark.asyncio
async def test_source_image_uses_role_specific_normalized_vision_ocr_path(
    role, filename, prompt_fragment
):
    registry = _VisionRegistry()
    _seed_question_task("ocr-owner", "ocr-task")
    from PIL import Image
    image = io.BytesIO()
    Image.new("RGB", (40, 60), "white").save(image, "PNG")
    upload = UploadFile(
        file=io.BytesIO(image.getvalue()),
        filename=filename,
        headers=Headers({"content-type": "image/png"}),
    )

    text, descriptor = await _read_source(
        file=upload,
        library_material_id=None,
        stored_file_id=None,
        inline_text=None,
        owner_id="ocr-owner",
        task_id="ocr-task",
        registry=registry,
        role=role,
    )

    assert text == "Question 1: OCR result"
    assert descriptor["filename"] == filename
    assert len(registry.provider.calls) == 1
    assert registry.provider.calls[0]["images"][0].media_type == "image/png"
    assert prompt_fragment in registry.provider.calls[0]["prompt"]


def test_scanned_programming_test_document_uses_test_case_ocr_prompt():
    assert _source_role_ocr_purpose("programming_tests") == "test_cases"


@pytest.mark.asyncio
async def test_missing_provider_stops_preflight_before_reading_or_creating_operation(monkeypatch):
    owner_id = "preflight-no-vision-owner"
    task_id = "preflight-no-vision-task"
    _seed_question_task(owner_id, task_id)
    stream = io.BytesIO(b"fake image bytes")
    upload = UploadFile(
        file=stream,
        filename="questions.png",
        headers=Headers({"content-type": "image/png"}),
    )
    registry = MagicMock()
    registry.uses_shared_pool.return_value = True
    registry.pick_default_id.return_value = None
    registry.pick_default.return_value = None
    registry.pick_vision.return_value = None
    create_operation = MagicMock(side_effect=AssertionError("must not enqueue"))
    monkeypatch.setattr(
        "backend.api.task_preparation.workflow_repository.create_operation",
        create_operation,
    )

    response = await preflight_problem_source(
        task_id=task_id,
        file=upload,
        library_material_id=None,
        inline_text=None,
        structure_mode="organized",
        role="problem",
        extraction_hint="",
        save_to_library=False,
        recognition_provider_id=None,
        current=SimpleNamespace(id=owner_id),
        registry=registry,
    )

    assert response.status_code == 422
    assert json.loads(response.body)["error"]["code"] == "no_provider_configured"
    assert stream.tell() == 0
    create_operation.assert_not_called()


@pytest.mark.asyncio
async def test_vision_off_scanned_pdf_returns_stable_preflight_error():
    from backend.domain.errors import RecognitionError
    from backend.services.stage_provider_routing import StageProviderRoute
    _seed_question_task("scan-owner", "scan-task")
    fitz = pytest.importorskip("fitz")
    document = fitz.open()
    document.new_page(width=300, height=200)
    upload = UploadFile(
        file=io.BytesIO(document.tobytes()),
        filename="scanned.pdf",
        headers=Headers({"content-type": "application/pdf"}),
    )
    document.close()
    registry = MagicMock()
    registry.pick_default.return_value = None
    registry.pick_vision.return_value = None

    with pytest.raises(RecognitionError) as exc:
        await _read_source(
            file=upload,
            library_material_id=None,
            inline_text=None,
            owner_id="scan-owner",
            task_id="scan-task",
            route=StageProviderRoute(route_id="no-vision", kind="llm", provider=None),
            registry=registry,
            role="problem",
        )

    assert exc.value.code == "ocr_empty_result"  # A verified blank page is not a missing vision service.


@pytest.mark.asyncio
async def test_selected_text_model_preserves_question_image_for_model_switch(
):
    owner_id = "question-owner"
    task_id = "question-task"
    _seed_question_task(owner_id, task_id)
    upload = UploadFile(
        file=io.BytesIO(PNG_1X1),
        filename="questions.png",
        headers=Headers({"content-type": "image/png"}),
    )
    provider = SimpleNamespace(
        provider_id="text-provider",
        supports_vision=False,
    )
    registry = MagicMock()
    registry.pick_default_id.return_value = "text-provider"
    registry.pick_default.return_value = provider
    registry.pick_vision.return_value = None
    registry.get.return_value = provider
    registry.list_configs.return_value = [{
        "provider_id": "text-provider",
        "provider_type": "openai",
        "model": "text-model",
        "enabled": True,
        "is_default": True,
        "is_shared": False,
        "scope": "owner",
    }]

    with pytest.raises(HTTPException) as exc:
        await preflight_problem_source(
            task_id=task_id,
            file=upload,
            library_material_id=None,
            stored_file_id=None,
            inline_text=None,
            structure_mode="organized",
            role="problem",
            extraction_hint="",
            save_to_library=False,
            recognition_provider_id="text-provider",
            current=SimpleNamespace(id=owner_id),
            registry=registry,
        )

    assert exc.value.status_code == 422
    stored_file_id = exc.value.detail.get("stored_file_id")
    assert isinstance(stored_file_id, str)
    assert exc.value.detail == {
        "code": "provider_vision_not_supported",
        "role": "problem",
        "filename": "questions.png",
        "recovery": "choose_another_provider",
        "stored_file_id": stored_file_id,
    }
    from backend.db import file_repository
    from backend.storage import get_storage

    stored = file_repository.get_file(file_id=stored_file_id, owner_id=owner_id)
    assert stored is not None
    assert stored.assignment_id == task_id
    assert stored.kind == "problem_source"
    with get_storage().open(stored.storage_key) as stream:
        assert stream.read() == PNG_1X1


@pytest.mark.asyncio
async def test_oversized_question_source_reports_the_exact_limit():
    from backend.services.stage_provider_routing import StageProviderRoute
    upload = UploadFile(
        file=io.BytesIO(b"x" * (MAX_SOURCE_BYTES + 1)),
        filename="questions.txt",
        headers=Headers({"content-type": "text/plain"}),
    )
    registry = MagicMock()
    registry.pick_default.return_value = MagicMock()
    registry.pick_vision.return_value = None

    with pytest.raises(HTTPException) as exc:
        await _read_source(
            file=upload,
            library_material_id=None,
            inline_text=None,
            owner_id="size-owner",
            task_id="size-task",
            route=StageProviderRoute(route_id="no-vision", kind="llm", provider=None),
            registry=registry,
            role="problem",
        )

    assert exc.value.status_code == 413
    assert exc.value.detail == {
        "code": "source_too_large",
        "max_bytes": MAX_SOURCE_BYTES,
    }


def test_confirming_question_preserves_the_default_max_score(review_compiler):
    from backend.services import task_facade

    owner_id = "confirm-score-owner"
    task_id = "confirm-score-task"
    _seed_question_task(owner_id, task_id)

    response = task_facade.update_problem(
        task_id=task_id,
        owner_id=owner_id,
        q_id="q1",
        patch={"review_status": "confirmed"},
    )

    assert response["problem"]["max_score"] == 10
    assert response["problem"]["max_score_source"] == "default_10"
    assert response["problem"]["max_score_review_status"] == "confirmed"


@pytest.mark.parametrize(
    "blocking_issue", [False, True], ids=["warning-can-confirm", "blocking-cannot-confirm"],
)
def test_question_review_acknowledges_recognition_without_changing_content_or_submissions(review_compiler, blocking_issue):
    from sqlalchemy import select
    from backend.db import assignment_repository
    from backend.db.models import AssignmentQuestionRecord
    from backend.db.session import session_scope
    from backend.services import task_facade

    from backend.domain.errors import ValidationError

    owner_id, task_id = "question-review-owner", "question-review-task"
    _seed_question_task(owner_id, task_id)
    assignment = assignment_repository.get_assignment(task_id, actor_id=owner_id)
    task_facade._commit_imported_submissions(
        task_id=task_id, owner_id=owner_id, course_id=assignment.course_id,
        students=[{"stu_id": "S001", "stu_name": "Student", "source_filename": "answer.txt",
                   "stu_ans": [{"q_id": "q1", "content": "Original student answer"}]}],
        expected_workflow_revision=0, submission_file_name="answer.txt",
    )
    with session_scope() as session:
        question = session.scalar(select(AssignmentQuestionRecord).where(
            AssignmentQuestionRecord.assignment_id == task_id,
        ))
        source = dict(question.source)
        presentation = dict(source["presentation"])
        presentation["preparation_issues"] = [
            {"issue_id": "ocr", "field": "stem", "code": "low_confidence", "status": "open", "severity": "warning",
             "details": {"confidence": .4, "confidence_scope": "question"}},
        ]
        if blocking_issue:
            presentation["preparation_issues"].append({
                "issue_id": "broken", "field": "programming_tests",
                "code": "invalid_test_case", "status": "open", "severity": "blocking",
            })
        question.source = {**source, "presentation": presentation}
    before = task_facade.get_task(task_id=task_id, owner_id=owner_id, full=True)
    if blocking_issue:
        with pytest.raises(ValidationError) as rejected:
            task_facade.update_problem(
                task_id=task_id, owner_id=owner_id, q_id="q1",
                patch={"review_status": "confirmed"},
                expected_revision=before["workflow_revision"],
            )
        assert rejected.value.code == "question_review_blocked"
        after = task_facade.get_task(task_id=task_id, owner_id=owner_id, full=True)
        for field in ("problem_data", "student_data", "status", "workflow_revision"):
            assert after[field] == before[field]
        return
    response = task_facade.update_problem(
        task_id=task_id, owner_id=owner_id, q_id="q1",
        patch={"review_status": "confirmed"}, expected_revision=before["workflow_revision"],
    )
    after = task_facade.get_task(task_id=task_id, owner_id=owner_id, full=True)
    assert after["student_data"] == before["student_data"]
    assert after["status"] == before["status"] == "submissions_ready"
    assert response["problem"]["stem"] == before["problem_data"]["q1"]["stem"]
    assert response["problem"]["review_status"] == "confirmed"
    assert {issue["issue_id"]: issue["status"] for issue in response["problem"]["preparation_issues"]} == {
        "ocr": "acknowledged",
    }


def test_question_confirmation_rejects_stale_revision_without_changing_review():
    from backend.domain.errors import VersionConflict
    from backend.services import task_facade

    owner_id, task_id = "question-stale-owner", "question-stale-task"
    _seed_question_task(owner_id, task_id)
    with pytest.raises(VersionConflict):
        task_facade.update_problem(
            task_id=task_id, owner_id=owner_id, q_id="q1",
            patch={"review_status": "confirmed"}, expected_revision=999,
        )
    after = task_facade.get_task(task_id=task_id, owner_id=owner_id, full=True)
    assert after["workflow_revision"] == 0
    assert after["problem_data"]["q1"]["review_status"] == "needs_review"
