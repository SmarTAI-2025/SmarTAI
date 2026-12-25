"""Tests for band-deduction scoring mode and loopback model allowlist."""
from __future__ import annotations

import asyncio
import json
import types
import uuid

import pytest

from backend.db import (
    assignment_repository,
    course_repository,
    grading_repository,
    submission_repository,
    workflow_repository,
)
from backend.db.session import session_scope
from backend.db.models import UserRecord
from backend.domain import education
from backend.models import TaskGradingSetup
from backend.services import band_deduction as bd
from backend.services import grading_adapter, grading_runs


def test_task_grading_setup_defaults_to_standard_and_roundtrips_band():
    base = TaskGradingSetup(
        selected_provider_ids=["p1"], primary_provider_id="p1",
    )
    assert base.scoring_mode == "standard"
    assert base.model_dump(mode="json")["scoring_mode"] == "standard"
    band = TaskGradingSetup.model_validate({
        **base.model_dump(mode="json"), "scoring_mode": "band_deduction", "knowledge_scope": "none",
    })
    assert band.scoring_mode == "band_deduction"
    assert TaskGradingSetup.model_validate(band.model_dump(mode="json")).scoring_mode == "band_deduction"


def test_compute_unit_deduction_rules():
    # missing -> 0.8
    d, _ = bd.compute_unit_deduction({"located": False, "findings": []})
    assert d == 0.8
    # protected scopes ignored when downstream none
    d, _ = bd.compute_unit_deduction({
        "located": True,
        "findings": [
            {"repair_scope": "isolated_substitution", "downstream_effect": "none", "root_cause_group": "a"},
            {"repair_scope": "none", "downstream_effect": "none", "root_cause_group": "b"},
        ],
    })
    assert d == 0.0
    # root-cause dedup + cap at 0.8 + snap to grid
    d, groups = bd.compute_unit_deduction({
        "located": True,
        "findings": [
            {"repair_scope": "linked_local_changes", "downstream_effect": "local", "root_cause_group": "r1"},
            {"repair_scope": "bounded_section_rewrite", "downstream_effect": "local", "root_cause_group": "r1"},
            {"repair_scope": "bounded_section_rewrite", "downstream_effect": "local", "root_cause_group": "r2"},
            {"repair_scope": "central_route_rebuild", "downstream_effect": "none", "root_cause_group": "r3"},
        ],
    })
    assert d == 0.8
    assert len(groups) == 3
    # two independent local changes -> 0.4
    d, _ = bd.compute_unit_deduction({
        "located": True,
        "findings": [
            {"repair_scope": "linked_local_changes", "root_cause_group": "x"},
            {"repair_scope": "linked_local_changes", "root_cause_group": "y"},
        ],
    })
    assert d == 0.4


def test_p30_linear_and_total_score_formula():
    vals = [0.2, 0.4, 0.8, 1.2, 1.8, 2.2, 4.6, 4.6]
    assert round(bd.percentile_linear(vals, 30), 4) == 0.84
    assert bd.compute_base_score(vals) == 10.84
    assert bd.total_score_from_deduction(1.8, 10.84) == 9.04
    assert bd.total_score_from_deduction(20.0, 10.84) == 0.0


def test_allocate_total_score_exact_sum_caps_and_fixed():
    for target in (10.0, 9.84, 8.63, 7.06, 0.13, 0.0, 3.33):
        for mx in ([0.5] * 20, [0.3] * 10 + [0.7] * 10, [1.0] * 10):
            a = bd.allocate_total_score(target, mx)
            assert abs(sum(a) - round(target, 2)) < 1e-6
            assert all(-1e-9 <= v <= m + 1e-9 for v, m in zip(a, mx))
    a = bd.allocate_total_score(6.0, [1.0] * 10, fixed={0: 0.8, 1: 0.6})
    assert abs(sum(a) - 6.0) < 1e-6 and a[0] == 0.8 and a[1] == 0.6


def test_extract_json_object_handles_fences_and_prose():
    assert bd.extract_json_object('```json\n{"located": true, "findings": []}\n```')["located"] is True
    assert bd.extract_json_object('前置说明 {"a": 1, "b": "{x}"} 后记') == {"a": 1, "b": "{x}"}


def test_local_llm_allowlist(monkeypatch):
    from backend.llm import endpoint_policy as ep

    monkeypatch.delenv("SMARTAI_LOCAL_LLM_BASE_URLS", raising=False)
    with pytest.raises(Exception):
        ep.canonicalize_provider_base_url("http://127.0.0.1:18080/v1")
    monkeypatch.setenv("SMARTAI_LOCAL_LLM_BASE_URLS", "http://127.0.0.1:18080/v1/")
    assert ep.canonicalize_provider_base_url("http://127.0.0.1:18080/v1") == "http://127.0.0.1:18080/v1"
    resolved = ep.resolve_public_endpoint("http://127.0.0.1:18080/v1")
    assert resolved.addresses == ("127.0.0.1",)
    # non-allowlisted loopback port still rejected
    with pytest.raises(Exception):
        ep.canonicalize_provider_base_url("http://127.0.0.1:18081/v1")
    # non-loopback host in env list is ignored
    monkeypatch.setenv("SMARTAI_LOCAL_LLM_BASE_URLS", "http://192.168.1.5:18080/v1")
    with pytest.raises(Exception):
        ep.canonicalize_provider_base_url("http://192.168.1.5:18080/v1")


@pytest.fixture
def band_assignment():
    suffix = uuid.uuid4().hex[:8]
    teacher_id = f"band-teacher-{suffix}"
    student_ids = [f"band-stu-{suffix}-{i}" for i in range(3)]
    with session_scope() as session:
        session.add(UserRecord(id=teacher_id, username=teacher_id, password_hash="h", role="teacher", is_active=True))
        for sid in student_ids:
            session.add(UserRecord(id=sid, username=sid, password_hash="h", role="student", is_active=True))
    course = course_repository.create_course(teacher_id=teacher_id, name="BandC")
    for sid in student_ids:
        course_repository.enroll(course_id=course.id, student_id=sid)
    asg = assignment_repository.create_assignment(teacher_id=teacher_id, course_id=course.id, name="BandA")
    qids = []
    for i, label in enumerate(["1.1(1)", "1.1(2)", "1.2"]):
        q = assignment_repository.add_question(
            assignment_id=asg.id, teacher_id=teacher_id, q_id=label, order_index=i,
            type="proof", stem=f"stem {label}", number=label, max_score=[3.33, 3.33, 3.34][i],
            reference_answer="ref",
        )
        qids.append(label)
    assignment_repository.publish(assignment_id=asg.id, teacher_id=teacher_id, expected_version=1)
    workflow_repository.ensure_workflow(assignment_id=asg.id, owner_id=teacher_id)
    for sid in student_ids:
        sub = submission_repository.create_submission(assignment_id=asg.id, student_id=sid)
        questions = assignment_repository.get_questions_by_assignment(assignment_id=asg.id)
        submission_repository.add_revision(
            submission_id=sub.id, student_id=sid,
            source=education.SubmissionRevisionSource.ONLINE.value,
            answers=[{"question_id": q.id, "q_id": q.q_id, "type": q.type, "content": f"ans {q.q_id} of {sid}"} for q in questions],
        )
    return {"assignment_id": asg.id, "teacher_id": teacher_id, "student_ids": student_ids, "qids": qids}


class _FakeProvider:
    def __init__(self, fn):
        self.fn = fn
        self.calls = []

    async def ainvoke(self, messages, *, max_output_tokens=None):
        prompt = messages[-1].content
        self.calls.append(prompt)
        return types.SimpleNamespace(content=json.dumps(self.fn(prompt), ensure_ascii=False))


class _FakeRegistry:
    def __init__(self, provider):
        self._p = provider

    def get(self, provider_id=None):
        return self._p


def _run_once(band_assignment, monkeypatch, provider_fn, sid_offset=0):
    run = grading_runs.create_run(teacher_id=band_assignment["teacher_id"], assignment_id=band_assignment["assignment_id"])
    grading_repository.claim_lease(run_id=run.id, worker_id="w-band", lease_seconds=300)
    frozen = grading_repository.list_frozen_submissions(run_id=run.id)
    frozen_revisions = [
        (submission_repository.get_revision(revision_id=f.id, actor_id=band_assignment["teacher_id"]), f.student_id)
        for f in frozen
    ]
    questions = assignment_repository.get_questions_by_assignment(assignment_id=band_assignment["assignment_id"])
    setup = TaskGradingSetup(
        selected_provider_ids=["fake"], primary_provider_id="fake",
        knowledge_scope="none", scoring_mode="band_deduction",
    )
    outcomes = asyncio.run(grading_adapter.run_grading(
        run_id=run.id, assignment_id=band_assignment["assignment_id"], teacher_id=band_assignment["teacher_id"],
        questions=questions, frozen_revisions=frozen_revisions, registry=_FakeRegistry(_FakeProvider(provider_fn)),
        grading_setup=setup,
    ))
    for o in outcomes:
        for res in o.results:
            grading_repository.upsert_result(run_id=run.id, worker_id="w-band", grade_result=res)
    counts = grading_repository.persisted_result_counters(run.id)
    grading_repository.mark_completed(run_id=run.id, worker_id="w-band", completed=counts[0], failed=counts[1])
    return run.id


def test_band_end_to_end_and_adjust_base_score_preserves_manual(band_assignment, monkeypatch):
    monkeypatch.setenv("SMARTAI_BAND_CONCURRENCY", "4")
    # student 0: all clean; student 1: one 0.4; student 2: two 0.4 -> D = [0, 0.4, 0.8]
    def provider_fn(prompt):
        sid_tag = next(s for s in band_assignment["student_ids"] if s in prompt)
        label = prompt.split("【题目编号】")[1].splitlines()[0].strip()
        idx = band_assignment["student_ids"].index(sid_tag)
        if idx == 1 and label == "1.2":
            return {"located": True, "student_summary": "one err", "findings": [{"repair_scope": "bounded_section_rewrite", "root_cause_group": "r1", "math_fact_wrong": True}]}
        if idx == 2 and label in ("1.1(1)", "1.1(2)"):
            return {"located": True, "student_summary": "err", "findings": [{"repair_scope": "bounded_section_rewrite", "root_cause_group": "r1", "math_fact_wrong": True}]}
        return {"located": True, "student_summary": "ok", "findings": []}

    run1_id = _run_once(band_assignment, monkeypatch, provider_fn)
    state = bd.get_band_state(band_assignment["assignment_id"])
    # D values: stu0=0, stu1=0.4, stu2=0.8 -> P30 linear pos=0.6 -> 0 + 0.6*(0.4-0) = 0.24 -> B = 10.24
    assert state["base_score"] == 10.24
    results = list_results_for_run_safe(run1_id)
    totals = _effective_totals(results)
    assert abs(totals[band_assignment["student_ids"][0]] - 10.0) < 1e-6
    assert abs(totals[band_assignment["student_ids"][1]] - round(10.24 - 0.4, 2)) < 1e-6

    # manual review on one result must survive B adjustment
    manual_res = next(r for r in results if r.student_id == band_assignment["student_ids"][2])
    grading_repository.add_teacher_review(
        manual_res.id, teacher_id=band_assignment["teacher_id"],
        new_score=2.5, new_comment="助教手工调整", confirm=True,
    )
    out = bd.adjust_base_score(assignment_id=band_assignment["assignment_id"], new_base_score=11.2, actor_id=band_assignment["teacher_id"])
    assert out["base_score"] == 11.2
    results_after = list_results_for_run_safe(run1_id)
    manual_after = next(r for r in results_after if r.id == manual_res.id)
    assert manual_after.effective_score == 2.5
    totals_after = _effective_totals(results_after)
    assert abs(totals_after[band_assignment["student_ids"][0]] - 10.0) < 1e-6  # capped at 10

    # second run reuses B instead of recomputing P30
    run2_id = _run_once(band_assignment, monkeypatch, provider_fn)
    state2 = bd.get_band_state(band_assignment["assignment_id"])
    assert state2["base_score"] == 11.2
    assert state2["runs"][run2_id]["student_base_scores"][band_assignment["student_ids"][0]] == 11.2


def list_results_for_run_safe(run_id):
    return grading_repository.list_results_for_run(run_id)


def _effective_totals(results):
    totals = {}
    for r in results:
        totals[r.student_id] = totals.get(r.student_id, 0.0) + float(r.effective_score or 0.0)
    return totals
