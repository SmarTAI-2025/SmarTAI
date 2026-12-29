"""Grading-run lifecycle: adapter, lease, recovery, review, release (Task 7).

Drives the grading_adapter and grading_runs service with a fake ``grade_batch``
result so the lifecycle is deterministic without an LLM. Covers:

* idempotent run creation + one active run per assignment;
* frozen submission revisions captured at run creation;
* atomic lease claim, heartbeat by current owner only, expired-lease reclaim;
* late worker rejection via the lease-owner terminal-write predicate;
* result normalization (successful Correction → graded; soft warnings →
  scored needs_review; hard failures → failed with no fabricated zero);
* partial failure; teacher-only review; immutable AI fields;
* release blocking while failures are unresolved;
* student visibility only after release.
"""
from __future__ import annotations

import asyncio

import pytest

from backend.db import (
    assignment_repository,
    course_repository,
    grading_repository,
    submission_repository,
)
from backend.domain import education
from backend.domain.errors import (
    DuplicateActiveRun,
    InvalidTransition,
    LeaseLost,
    NotFound,
    ResultNotReleasable,
    ValidationError,
    VersionConflict,
)
from backend.services import grading_adapter, grading_runs
from backend.tools.structured_llm import PermanentLLMError, RateLimitError


# ─── fixtures: teacher + course + enrolled student + published assignment ─────


@pytest.fixture
def setup_assignment():
    import uuid as _uuid
    from backend.db.session import session_scope
    from backend.db.models import UserRecord

    suffix = _uuid.uuid4().hex[:8]
    teacher_id = f"gr-teacher-{suffix}"
    student_id = f"gr-student-{suffix}"
    with session_scope() as session:
        session.add(UserRecord(id=teacher_id, username=teacher_id, password_hash="h",
                               role="teacher", is_active=True))
        session.add(UserRecord(id=student_id, username=student_id, password_hash="h",
                               role="student", is_active=True))
    course = course_repository.create_course(teacher_id=teacher_id, name="C")
    course_repository.enroll(course_id=course.id, student_id=student_id)
    asg = assignment_repository.create_assignment(
        teacher_id=teacher_id, course_id=course.id, name="A"
    )
    assignment_repository.add_question(
        assignment_id=asg.id, teacher_id=teacher_id, q_id="q1", order_index=0,
        type="concept", stem="1+1?", max_score=10.0,
    )
    assignment_repository.publish(assignment_id=asg.id, teacher_id=teacher_id, expected_version=1)
    sub = submission_repository.create_submission(assignment_id=asg.id, student_id=student_id)
    questions = assignment_repository.get_questions_by_assignment(assignment_id=asg.id)
    q = questions[0]
    submission_repository.add_revision(
        submission_id=sub.id, student_id=student_id,
        source=education.SubmissionRevisionSource.ONLINE.value,
        answers=[{"question_id": q.id, "q_id": q.q_id, "type": q.type, "content": "2"}],
    )
    return {"assignment_id": asg.id, "teacher_id": teacher_id, "student_id": student_id,
            "submission_id": sub.id, "question_id": q.id, "q_id": q.q_id}


def test_create_run_is_idempotent_and_blocks_second_active(setup_assignment):
    run = grading_runs.create_run(
        teacher_id=setup_assignment["teacher_id"], assignment_id=setup_assignment["assignment_id"]
    )
    assert run.status == education.GradingRunStatus.QUEUED.value
    assert run.total_submissions == 1
    # A second active run for the same assignment is rejected.
    with pytest.raises(DuplicateActiveRun):
        grading_runs.create_run(
            teacher_id=setup_assignment["teacher_id"], assignment_id=setup_assignment["assignment_id"]
        )


def test_run_freezes_submission_revisions_at_creation(setup_assignment):
    run = grading_runs.create_run(
        teacher_id=setup_assignment["teacher_id"], assignment_id=setup_assignment["assignment_id"]
    )
    frozen = grading_repository.list_frozen_submissions(run_id=run.id)
    assert len(frozen) == 1
    first = frozen[0]
    # The frozen record carries the revision id and the student that owns it.
    assert getattr(first, "submission_revision_id", None) or getattr(first, "id", None)
    assert getattr(first, "student_id", None) == setup_assignment["student_id"]


def test_lease_claim_heartbeat_and_late_worker_rejection(setup_assignment):
    run = grading_runs.create_run(
        teacher_id=setup_assignment["teacher_id"], assignment_id=setup_assignment["assignment_id"]
    )
    claimed = grading_repository.claim_lease(run_id=run.id, worker_id="w1", lease_seconds=60)
    assert claimed.lease_owner == "w1"
    assert claimed.status == education.GradingRunStatus.RUNNING.value
    # Heartbeat by current owner extends.
    assert grading_repository.heartbeat(run_id=run.id, worker_id="w1", lease_seconds=60) is True
    # A late/different worker cannot heartbeat.
    with pytest.raises(LeaseLost):
        grading_repository.heartbeat(run_id=run.id, worker_id="w2", lease_seconds=60)


def test_terminal_write_requires_lease_owner_and_running(setup_assignment):
    run = grading_runs.create_run(
        teacher_id=setup_assignment["teacher_id"], assignment_id=setup_assignment["assignment_id"]
    )
    grading_repository.claim_lease(run_id=run.id, worker_id="w1", lease_seconds=60)
    with pytest.raises(LeaseLost):
        grading_repository.mark_completed(run_id=run.id, worker_id="w2", completed=1, failed=0)
    grading_repository.mark_completed(run_id=run.id, worker_id="w1", completed=1, failed=0)


def test_adapter_maps_successful_correction_to_graded_result(setup_assignment):
    """A successful Correction normalizes to a graded GradeResult (not zero)."""
    from backend.models import Correction, StepScore

    corrections = {
        setup_assignment["student_id"]: [
            Correction(
                q_id="q1", type="concept", score=8.0, max_score=10.0, confidence=0.9,
                comment="good", steps=[StepScore(step_no=1, desc="s1", is_correct=True, score=8.0)],
            )
        ]
    }
    results = grading_adapter.normalize_results(
        assignment_id=setup_assignment["assignment_id"],
        run_id="run-x",
        student_ids=[setup_assignment["student_id"]],
        questions=assignment_repository.get_questions_by_assignment(
            assignment_id=setup_assignment["assignment_id"]
        ),
        frozen_revisions={
            setup_assignment["student_id"]: submission_repository.get_current_revision_for_run(
                submission_id=setup_assignment["submission_id"]
            )
        },
        corrections=corrections,
    )
    assert len(results) == 1
    r = results[0]
    assert r.result_status == education.GradeResultStatus.GRADED.value
    assert r.ai_score == 8.0
    assert r.requires_review is False


def test_adapter_marks_hard_failure_as_failed_not_zero(setup_assignment):
    """confidence == 0 (skill failure) is a failed result, never a real 0."""
    from backend.models import Correction

    corrections = {
        setup_assignment["student_id"]: [
            Correction(
                q_id="q1", type="concept", score=0.0, max_score=10.0, confidence=0.0,
                comment="all_failed", steps=[], synthesis_method="all_failed",
            )
        ]
    }
    results = grading_adapter.normalize_results(
        assignment_id=setup_assignment["assignment_id"], run_id="run-x",
        student_ids=[setup_assignment["student_id"]],
        questions=assignment_repository.get_questions_by_assignment(
            assignment_id=setup_assignment["assignment_id"]
        ),
        frozen_revisions={
            setup_assignment["student_id"]: submission_repository.get_current_revision_for_run(
                submission_id=setup_assignment["submission_id"]
            )
        },
        corrections=corrections,
    )
    assert results[0].result_status == education.GradeResultStatus.FAILED.value
    assert results[0].ai_score is None
    assert results[0].requires_review is True
    assert results[0].review_reasons == ["llm_failed"]


def test_adapter_preserves_human_review_signal_and_question_max(setup_assignment):
    from backend.models import Correction

    correction = Correction(
        q_id="q1", type="concept", score=8.0, max_score=10.0, confidence=0.9,
        comment="check", steps=[], requires_human_review=True,
        review_reasons=["high_indecisiveness", "minority_veto"],
    )
    result = grading_adapter.correction_to_result(
        run_id="run-x", revision_id="rev-x",
        question=assignment_repository.get_questions_by_assignment(
            assignment_id=setup_assignment["assignment_id"]
        )[0],
        student_id=setup_assignment["student_id"], correction=correction,
    )
    assert result.result_status == education.GradeResultStatus.NEEDS_REVIEW.value
    assert result.ai_score == 8.0
    assert result.ai_max_score == 10.0
    assert result.review_reasons == ["high_indecisiveness", "minority_veto"]
    assert result.initial_review_reasons == [
        "high_indecisiveness",
        "minority_veto",
    ]


def test_task_facade_keeps_null_distinct_from_real_zero():
    from backend.services.task_facade import _serialize_correction

    hard_failure = education.GradeResultDTO(
        id="failed",
        grading_run_id="run",
        submission_revision_id="revision",
        question_id="question",
        student_id="student",
        q_id="q1",
        ai_score=None,
        ai_max_score=10.0,
        requires_review=True,
        review_reasons=["llm_failed", "low_confidence"],
        result_status=education.GradeResultStatus.FAILED.value,
        effective_score=None,
        created_at=0,
        updated_at=0,
    )
    failed_payload = _serialize_correction(hard_failure)
    assert failed_payload["score"] is None
    assert failed_payload["provisional_score"] is None
    assert failed_payload["review_reasons"] == ["llm_failed", "low_confidence"]

    real_zero = hard_failure.model_copy(update={
        "id": "zero",
        "ai_score": 0.0,
        "requires_review": False,
        "review_reasons": [],
        "initial_requires_review": False,
        "initial_review_reasons": [],
        "result_status": education.GradeResultStatus.GRADED.value,
        "effective_score": 0.0,
    })
    zero_payload = _serialize_correction(real_zero)
    assert zero_payload["score"] == 0.0
    assert zero_payload["provisional_score"] == 0.0


@pytest.mark.parametrize(
    ("ai_score", "ai_max_score", "status", "expected_error"),
    [
        (11.0, 10.0, education.GradeResultStatus.GRADED.value,
         "result_score_out_of_range"),
        (4.0, 5.0, education.GradeResultStatus.GRADED.value,
         "result_max_score_mismatch"),
        (0.0, 10.0, education.GradeResultStatus.FAILED.value,
         "failed_result_must_not_have_score"),
        (None, 10.0, education.GradeResultStatus.NEEDS_REVIEW.value,
         "soft_review_result_requires_score"),
    ],
)
def test_repository_rejects_non_authoritative_result_rows(
    setup_assignment, ai_score, ai_max_score, status, expected_error,
):
    run = grading_runs.create_run(
        teacher_id=setup_assignment["teacher_id"],
        assignment_id=setup_assignment["assignment_id"],
    )
    grading_repository.claim_lease(
        run_id=run.id,
        worker_id="score-invariant-worker",
        lease_seconds=60,
    )
    revision_id = grading_repository.list_frozen_submissions(run_id=run.id)[0].id
    result = education.GradeResultDTO(
        id="",
        grading_run_id=run.id,
        submission_revision_id=revision_id,
        question_id=setup_assignment["question_id"],
        student_id=setup_assignment["student_id"],
        q_id="q1",
        ai_score=ai_score,
        ai_max_score=ai_max_score,
        requires_review=status != education.GradeResultStatus.GRADED.value,
        review_reasons=(
            ["llm_failed"]
            if status == education.GradeResultStatus.FAILED.value
            else []
        ),
        result_status=status,
        created_at=0,
        updated_at=0,
    )
    with pytest.raises(ValidationError, match=expected_error):
        grading_repository.upsert_result(
            run.id,
            worker_id="score-invariant-worker",
            grade_result=result,
        )


def test_adapter_normalizes_untrusted_model_scale(setup_assignment):
    from backend.models import Correction, StepScore

    correction = Correction(
        q_id="q1", type="concept", score=80.0, max_score=100.0, confidence=0.9,
        comment="scaled", steps=[
            StepScore(step_no=1, desc="reasoning", is_correct=True, score=60.0),
            StepScore(step_no=2, desc="answer", is_correct=True, score=20.0),
        ],
    )
    result = grading_adapter.correction_to_result(
        run_id="run-x", revision_id="rev-x",
        question=assignment_repository.get_questions_by_assignment(
            assignment_id=setup_assignment["assignment_id"]
        )[0],
        student_id=setup_assignment["student_id"], correction=correction,
    )
    assert result.result_status == education.GradeResultStatus.GRADED.value
    assert result.ai_score == 8.0
    assert result.ai_max_score == 10.0
    assert [step["score"] for step in result.ai_steps] == [6.0, 2.0]


def test_adapter_keeps_high_confidence_degraded_single_graded(setup_assignment):
    """2026-08-28 policy: one confident model is enough. A degraded run whose
    surviving sample is confident is a publishable GRADED result — model
    capabilities are uneven (Qwen cannot grade some items, DeepSeek only big
    ones), so the weaker sibling's failure must not force teacher review."""
    from backend.models import Correction

    correction = Correction(
        q_id="q1", type="concept", score=7.0, max_score=10.0, confidence=0.85,
        comment="one expert succeeded", steps=[], synthesis_method="degraded_to_single",
    )
    result = grading_adapter.correction_to_result(
        run_id="run-x", revision_id="rev-x",
        question=assignment_repository.get_questions_by_assignment(
            assignment_id=setup_assignment["assignment_id"]
        )[0],
        student_id=setup_assignment["student_id"], correction=correction,
    )
    assert result.result_status == education.GradeResultStatus.GRADED.value
    assert result.ai_score == 7.0
    assert result.requires_review is False
    assert result.review_reasons == []


def test_adapter_flags_low_confidence_degraded_single_for_review(setup_assignment):
    """The same degraded run with a low-confidence survivor still needs
    review — the flag travels on the Correction from run_multi_expert."""
    from backend.models import Correction

    correction = Correction(
        q_id="q1", type="concept", score=7.0, max_score=10.0, confidence=0.4,
        comment="one expert succeeded", steps=[], synthesis_method="degraded_to_single",
        requires_human_review=True, review_reasons=["degraded_to_single"],
    )
    result = grading_adapter.correction_to_result(
        run_id="run-x", revision_id="rev-x",
        question=assignment_repository.get_questions_by_assignment(
            assignment_id=setup_assignment["assignment_id"]
        )[0],
        student_id=setup_assignment["student_id"], correction=correction,
    )
    assert result.result_status == education.GradeResultStatus.NEEDS_REVIEW.value
    assert result.ai_score == 7.0
    assert result.requires_review is True
    assert result.review_reasons == ["degraded_to_single"]


def test_adapter_preserves_real_zero_during_soft_review(setup_assignment):
    from backend.models import Correction

    correction = Correction(
        q_id="q1", type="concept", score=0.0, max_score=10.0, confidence=0.4,
        comment="review", steps=[], requires_human_review=True,
        review_reasons=["low_confidence"],
    )
    result = grading_adapter.correction_to_result(
        run_id="run-x", revision_id="rev-x",
        question=assignment_repository.get_questions_by_assignment(
            assignment_id=setup_assignment["assignment_id"]
        )[0],
        student_id=setup_assignment["student_id"], correction=correction,
    )
    assert result.ai_score == 0.0
    assert result.requires_review is True
    assert result.review_reasons == ["low_confidence"]


def test_persisted_ai_fields_are_immutable_after_review(setup_assignment):
    run = grading_runs.create_run(
        teacher_id=setup_assignment["teacher_id"], assignment_id=setup_assignment["assignment_id"]
    )
    grading_runs.persist_results(
        run_id=run.id, worker_id=setup_assignment["teacher_id"],
        results=[
            education.GradeResultDTO(
                id="", grading_run_id=run.id,
                submission_revision_id=grading_repository.list_frozen_submissions(run_id=run.id)[0].id,
                question_id=setup_assignment["question_id"], student_id=setup_assignment["student_id"],
                q_id="q1", ai_score=7.0, ai_max_score=10.0, ai_comment="ai",
                result_status=education.GradeResultStatus.NEEDS_REVIEW.value,
                requires_review=True,
                review_reasons=["low_confidence", "minority_veto"],
                created_at=0, updated_at=0,
            )
        ],
    )
    grading_repository.claim_lease(run_id=run.id, worker_id=setup_assignment["teacher_id"], lease_seconds=60)
    grading_repository.mark_completed(run_id=run.id, worker_id=setup_assignment["teacher_id"], completed=1, failed=0)

    # Teacher review adjusts the display score but the AI original stays immutable.
    results = grading_repository.list_results_for_run(run_id=run.id)
    rid = results[0].id
    review = grading_repository.add_teacher_review(
        grade_result_id=rid, teacher_id=setup_assignment["teacher_id"], new_score=9.0, new_comment="teacher override"
    )
    assert review.new_score == 9.0
    after = grading_repository.list_results_for_run(run_id=run.id)[0]
    assert after.ai_score == 7.0  # immutable AI original
    assert after.initial_requires_review is True
    assert after.initial_review_reasons == ["low_confidence", "minority_veto"]
    assert after.requires_review is False
    assert after.review_reasons == []
    latest = grading_repository.latest_teacher_review(grade_result_id=rid)
    assert latest is not None and latest.new_score == 9.0


def test_later_serialized_review_wins_when_clock_moves_backward(
    setup_assignment, monkeypatch,
):
    """The later committed decision wins even if its wall clock is earlier.

    Each call commits separately. Production PostgreSQL serializes concurrent
    callers on the run row, so commit order receives sequences 1 then 2.
    """
    from sqlalchemy import select

    from backend.db.models import GradeResultRecord, TeacherReviewRecord
    from backend.db.session import session_scope

    run = grading_runs.create_run(
        teacher_id=setup_assignment["teacher_id"],
        assignment_id=setup_assignment["assignment_id"],
    )
    grading_runs.persist_results(
        run_id=run.id,
        worker_id=setup_assignment["teacher_id"],
        results=[
            education.GradeResultDTO(
                id="",
                grading_run_id=run.id,
                submission_revision_id=(
                    grading_repository.list_frozen_submissions(run_id=run.id)[0].id
                ),
                question_id=setup_assignment["question_id"],
                student_id=setup_assignment["student_id"],
                q_id="q1",
                ai_score=8.0,
                ai_max_score=10.0,
                requires_review=True,
                review_reasons=["low_confidence"],
                result_status=education.GradeResultStatus.NEEDS_REVIEW.value,
                created_at=0,
                updated_at=0,
            )
        ],
    )
    grading_repository.mark_completed(
        run.id,
        worker_id=setup_assignment["teacher_id"],
        completed=1,
        failed=0,
    )
    result_id = grading_repository.list_results_for_run(run_id=run.id)[0].id

    timestamps = iter((200.0, 100.0))
    monkeypatch.setattr(grading_repository.time, "time", lambda: next(timestamps))
    first = grading_repository.add_teacher_review(
        grade_result_id=result_id,
        teacher_id=setup_assignment["teacher_id"],
        new_score=6.0,
        new_comment="first committed decision",
        confirm=False,
    )
    second = grading_repository.add_teacher_review(
        grade_result_id=result_id,
        teacher_id=setup_assignment["teacher_id"],
        new_score=9.0,
        new_comment="later committed decision",
        confirm=True,
    )

    assert first.created_at == 200.0
    assert second.created_at == 100.0
    latest = grading_repository.latest_teacher_review(grade_result_id=result_id)
    assert latest is not None
    assert latest.id == second.id
    assert latest.new_score == 9.0
    effective = grading_repository.list_results_for_run(run_id=run.id)[0]
    assert effective.effective_score == 9.0
    assert effective.initial_requires_review is True
    assert effective.initial_review_reasons == ["low_confidence"]

    with session_scope() as session:
        rows = session.scalars(
            select(TeacherReviewRecord)
            .where(TeacherReviewRecord.grade_result_id == result_id)
            .order_by(TeacherReviewRecord.review_sequence)
        ).all()
        result = session.get(GradeResultRecord, result_id)
        assert result is not None
        assert [(row.id, row.review_sequence) for row in rows] == [
            (first.id, 1),
            (second.id, 2),
        ]
        assert result.initial_requires_review is True
        assert result.initial_review_reasons == ["low_confidence"]


def test_release_blocked_while_failures_unresolved(setup_assignment):
    run = grading_runs.create_run(
        teacher_id=setup_assignment["teacher_id"], assignment_id=setup_assignment["assignment_id"]
    )
    grading_runs.persist_results(
        run_id=run.id, worker_id=setup_assignment["teacher_id"],
        results=[
            education.GradeResultDTO(
                id="", grading_run_id=run.id,
                submission_revision_id=grading_repository.list_frozen_submissions(run_id=run.id)[0].id,
                question_id=setup_assignment["question_id"], student_id=setup_assignment["student_id"],
                q_id="q1", ai_score=None, ai_max_score=10.0,
                result_status=education.GradeResultStatus.FAILED.value,
                requires_review=True, review_reasons=["exception"],
                created_at=0, updated_at=0,
            )
        ],
    )
    grading_repository.claim_lease(run_id=run.id, worker_id=setup_assignment["teacher_id"], lease_seconds=60)
    grading_repository.mark_completed(run_id=run.id, worker_id=setup_assignment["teacher_id"], completed=0, failed=1)
    with pytest.raises(ResultNotReleasable):
        grading_runs.release(teacher_id=setup_assignment["teacher_id"], run_id=run.id)


def test_release_uses_scored_soft_review_without_teacher_action(setup_assignment):
    run = grading_runs.create_run(
        teacher_id=setup_assignment["teacher_id"], assignment_id=setup_assignment["assignment_id"]
    )
    revision_id = grading_repository.list_frozen_submissions(run_id=run.id)[0].id
    grading_runs.persist_results(
        run_id=run.id, worker_id=setup_assignment["teacher_id"],
        results=[
            education.GradeResultDTO(
                id="", grading_run_id=run.id, submission_revision_id=revision_id,
                question_id=setup_assignment["question_id"], student_id=setup_assignment["student_id"],
                q_id="q1", ai_score=0.0, ai_max_score=10.0,
                result_status=education.GradeResultStatus.NEEDS_REVIEW.value,
                requires_review=True, review_reasons=["low_confidence"],
                created_at=0, updated_at=0,
            )
        ],
    )
    grading_repository.claim_lease(run_id=run.id, worker_id=setup_assignment["teacher_id"], lease_seconds=60)
    grading_repository.mark_completed(run_id=run.id, worker_id=setup_assignment["teacher_id"], completed=1, failed=0)
    # A valid AI zero is still a real score. The warning stays in the review
    # queue, but no per-item teacher confirmation is required for release.
    released = grading_runs.release(teacher_id=setup_assignment["teacher_id"], run_id=run.id)
    assert released.released_at is not None
    seen = grading_runs.student_results(
        student_id=setup_assignment["student_id"],
        assignment_id=setup_assignment["assignment_id"],
    )
    assert len(seen) == 1
    assert seen[0].ai_score == 0.0
    assert seen[0].effective_score == 0.0
    review_queue = grading_runs.list_review_queue(
        assignment_id=setup_assignment["assignment_id"],
        teacher_id=setup_assignment["teacher_id"],
    )
    assert [row.id for row in review_queue] == [seen[0].id]

    # The normalized result API must use the same effective-score semantics:
    # the warning stays countable as review work while the real zero remains a
    # score in totals instead of being dropped as a falsy value.
    from types import SimpleNamespace

    from backend.api.results import _summary, per_question_aggregates

    summary = _summary(
        setup_assignment["assignment_id"],
        setup_assignment["teacher_id"],
    )
    assert summary["graded_count"] == 1
    assert summary["needs_review_count"] == 1
    assert summary["students"] == [{
        "student_id": setup_assignment["student_id"],
        "total": 0.0,
    }]
    assert per_question_aggregates(
        setup_assignment["assignment_id"],
        current=SimpleNamespace(id=setup_assignment["teacher_id"]),
    ) == [{
        "q_id": "q1",
        "count": 1,
        "max_score": 10.0,
        "mean": 0.0,
        "min": 0.0,
        "max": 0.0,
    }]


def test_student_visibility_only_after_release(setup_assignment):
    run = grading_runs.create_run(
        teacher_id=setup_assignment["teacher_id"], assignment_id=setup_assignment["assignment_id"]
    )
    revision_id = grading_repository.list_frozen_submissions(run_id=run.id)[0].id
    grading_runs.persist_results(
        run_id=run.id, worker_id=setup_assignment["teacher_id"],
        results=[
            education.GradeResultDTO(
                id="", grading_run_id=run.id, submission_revision_id=revision_id,
                question_id=setup_assignment["question_id"], student_id=setup_assignment["student_id"],
                q_id="q1", ai_score=8.0, ai_max_score=10.0,
                result_status=education.GradeResultStatus.GRADED.value,
                created_at=0, updated_at=0,
            )
        ],
    )
    grading_repository.claim_lease(run_id=run.id, worker_id=setup_assignment["teacher_id"], lease_seconds=60)
    grading_repository.mark_completed(run_id=run.id, worker_id=setup_assignment["teacher_id"], completed=1, failed=0)
    # Before release: student sees nothing.
    assert grading_runs.student_results(student_id=setup_assignment["student_id"], assignment_id=setup_assignment["assignment_id"]) == []
    grading_runs.release(teacher_id=setup_assignment["teacher_id"], run_id=run.id)
    # After release: student sees the released result.
    seen = grading_runs.student_results(student_id=setup_assignment["student_id"], assignment_id=setup_assignment["assignment_id"])
    assert len(seen) == 1
    assert seen[0].ai_score == 8.0
    # A later submission is input to a future run. It must not hide the result
    # already published from this run.
    submission_repository.add_revision(
        submission_id=setup_assignment["submission_id"],
        student_id=setup_assignment["student_id"],
        source=education.SubmissionRevisionSource.ONLINE.value,
        answers=[{
            "question_id": setup_assignment["question_id"],
            "q_id": setup_assignment["q_id"],
            "type": "concept",
            "content": "updated after release",
        }],
    )
    still_visible = grading_runs.student_results(
        student_id=setup_assignment["student_id"],
        assignment_id=setup_assignment["assignment_id"],
    )
    assert len(still_visible) == 1
    assert still_visible[0].id == seen[0].id
    with pytest.raises(InvalidTransition):
        grading_repository.add_teacher_review(
            grade_result_id=seen[0].id,
            teacher_id=setup_assignment["teacher_id"],
            new_score=9.0,
            new_comment="too late",
        )


def test_expired_lease_recovery_lets_new_worker_claim(setup_assignment):
    run = grading_runs.create_run(
        teacher_id=setup_assignment["teacher_id"], assignment_id=setup_assignment["assignment_id"]
    )
    grading_repository.claim_lease(run_id=run.id, worker_id="w-dead", lease_seconds=1)
    import time as _time
    from backend.db.session import session_scope
    from backend.db.models import GradingRunRecord
    with session_scope() as session:
        row = session.get(GradingRunRecord, run.id)
        assert row is not None
        row.lease_expiry = _time.time() - 10
    assert run.id in grading_runs.poll_queued_runs()
    reclaimed = grading_repository.claim_lease(run_id=run.id, worker_id="w-new", lease_seconds=60)
    assert reclaimed.lease_owner == "w-new"


def test_teacher_review_resolves_failure_and_validates_score(setup_assignment):
    run = grading_runs.create_run(
        teacher_id=setup_assignment["teacher_id"], assignment_id=setup_assignment["assignment_id"]
    )
    grading_repository.claim_lease(run_id=run.id, worker_id="w1", lease_seconds=60)
    revision = submission_repository.get_current_revision_for_run(
        submission_id=setup_assignment["submission_id"]
    )
    result = grading_adapter.correction_to_result(
        run_id=run.id,
        revision_id=revision.id,
        question=assignment_repository.get_questions_by_assignment(
            assignment_id=setup_assignment["assignment_id"]
        )[0],
        student_id=setup_assignment["student_id"],
        correction=None,
    )
    persisted = grading_repository.upsert_result(run.id, worker_id="w1", grade_result=result)
    # Review is only allowed on a terminal, unreleased run — close the run first
    # so the review invariant (completed/partial_failed, not released) is met.
    grading_repository.mark_completed(run_id=run.id, worker_id="w1", completed=1, failed=0)
    with pytest.raises(ValidationError):
        grading_runs.add_teacher_review(
            grade_result_id=persisted.id,
            teacher_id=setup_assignment["teacher_id"],
            new_score=11,
        )
    review = grading_runs.add_teacher_review(
        grade_result_id=persisted.id,
        teacher_id=setup_assignment["teacher_id"],
        new_score=7,
        new_comment="manual",
    )
    assert review.new_score == 7
    resolved = grading_repository.list_results_for_run(run.id)[0]
    assert resolved.result_status == education.GradeResultStatus.GRADED.value
    assert resolved.requires_review is False
    assert resolved.ai_score is None
    released = grading_runs.release(
        teacher_id=setup_assignment["teacher_id"],
        run_id=run.id,
    )
    assert released.released_at is not None
    visible = grading_runs.student_results(
        student_id=setup_assignment["student_id"],
        assignment_id=setup_assignment["assignment_id"],
    )
    assert len(visible) == 1
    assert visible[0].effective_score == 7.0


def test_teacher_review_rejected_while_run_still_running(setup_assignment):
    """Review must not land while a run is still running: grading could still
    mutate results, so resolving would race the worker."""
    run = grading_runs.create_run(
        teacher_id=setup_assignment["teacher_id"], assignment_id=setup_assignment["assignment_id"]
    )
    grading_repository.claim_lease(run_id=run.id, worker_id="w1", lease_seconds=60)
    revision = submission_repository.get_current_revision_for_run(
        submission_id=setup_assignment["submission_id"]
    )
    result = grading_adapter.correction_to_result(
        run_id=run.id,
        revision_id=revision.id,
        question=assignment_repository.get_questions_by_assignment(
            assignment_id=setup_assignment["assignment_id"]
        )[0],
        student_id=setup_assignment["student_id"],
        correction=None,
    )
    persisted = grading_repository.upsert_result(run.id, worker_id="w1", grade_result=result)
    from backend.domain.errors import InvalidTransition
    with pytest.raises(InvalidTransition):
        grading_runs.add_teacher_review(
            grade_result_id=persisted.id,
            teacher_id=setup_assignment["teacher_id"],
            new_score=7,
        )


def test_result_write_requires_live_worker_lease_and_frozen_membership(setup_assignment):
    run = grading_runs.create_run(
        teacher_id=setup_assignment["teacher_id"], assignment_id=setup_assignment["assignment_id"]
    )
    grading_repository.claim_lease(run_id=run.id, worker_id="w1", lease_seconds=60)
    revision = submission_repository.get_current_revision_for_run(
        submission_id=setup_assignment["submission_id"]
    )
    question = assignment_repository.get_questions_by_assignment(
        assignment_id=setup_assignment["assignment_id"]
    )[0]
    result = grading_adapter.correction_to_result(
        run_id=run.id, revision_id=revision.id, question=question,
        student_id=setup_assignment["student_id"], correction=None,
    )
    with pytest.raises(LeaseLost):
        grading_repository.upsert_result(run.id, worker_id="w2", grade_result=result)
    grading_repository.upsert_result(run.id, worker_id="w1", grade_result=result)
    with pytest.raises(VersionConflict):
        grading_repository.upsert_result(run.id, worker_id="w1", grade_result=result)

    with pytest.raises(LeaseLost):
        grading_repository.upsert_result(run.id, worker_id="w2", grade_result=result)


def test_release_rechecks_unresolved_results_in_same_transaction(setup_assignment):
    run = grading_runs.create_run(
        teacher_id=setup_assignment["teacher_id"], assignment_id=setup_assignment["assignment_id"]
    )
    grading_repository.claim_lease(run_id=run.id, worker_id="w1", lease_seconds=60)
    revision = submission_repository.get_current_revision_for_run(
        submission_id=setup_assignment["submission_id"]
    )
    question = assignment_repository.get_questions_by_assignment(
        assignment_id=setup_assignment["assignment_id"]
    )[0]
    result = grading_adapter.correction_to_result(
        run_id=run.id, revision_id=revision.id, question=question,
        student_id=setup_assignment["student_id"], correction=None,
    )
    grading_repository.upsert_result(run.id, worker_id="w1", grade_result=result)
    grading_repository.mark_completed(run.id, worker_id="w1", completed=1, failed=1)
    with pytest.raises(ResultNotReleasable):
        grading_runs.release(teacher_id=setup_assignment["teacher_id"], run_id=run.id)


def test_release_blocks_when_expected_result_matrix_is_incomplete(setup_assignment):
    run = grading_runs.create_run(
        teacher_id=setup_assignment["teacher_id"],
        assignment_id=setup_assignment["assignment_id"],
    )
    grading_repository.claim_lease(
        run_id=run.id, worker_id="w-incomplete", lease_seconds=60,
    )
    grading_repository.mark_completed(
        run_id=run.id, worker_id="w-incomplete", completed=1, failed=0,
    )

    with pytest.raises(ResultNotReleasable) as exc_info:
        grading_runs.release(
            teacher_id=setup_assignment["teacher_id"], run_id=run.id,
        )
    assert exc_info.value.code == "incomplete_result_matrix"


def _freeze_current_math_plan(run_id, question, worker_id):
    """A recoverable current-engine result was graded under a persisted plan."""
    from backend.services.grading_checkpoints import GradingCheckpoints
    from backend.services.math_grading_context import ensure_run_math_version, problem_from_question
    from backend.services.math_rubric_plan import fallback_math_rubric_plan

    ensure_run_math_version(
        run_id=run_id, worker_id=worker_id, questions=[question], frozen_setup=None,
    )
    checkpoints = GradingCheckpoints(
        run_id=run_id, worker_id=worker_id, questions=[question], frozen_revisions=[],
    )
    problem = problem_from_question(question)
    checkpoints.save_math_plan(problem, fallback_math_rubric_plan(problem))


def test_reclaimed_worker_recomputes_counters_from_existing_results(
    setup_assignment, monkeypatch,
):
    import time as _time

    from backend.db.models import GradingRunRecord
    from backend.db.session import session_scope

    run = grading_runs.create_run(
        teacher_id=setup_assignment["teacher_id"],
        assignment_id=setup_assignment["assignment_id"],
    )
    grading_repository.claim_lease(
        run_id=run.id, worker_id="w-dead", lease_seconds=60,
    )
    revision = submission_repository.get_current_revision_for_run(
        submission_id=setup_assignment["submission_id"]
    )
    question = assignment_repository.get_questions_by_assignment(
        assignment_id=setup_assignment["assignment_id"]
    )[0]
    _freeze_current_math_plan(run.id, question, "w-dead")
    result = grading_adapter.correction_to_result(
        run_id=run.id, revision_id=revision.id, question=question,
        student_id=setup_assignment["student_id"],
        correction=__import__("backend.models", fromlist=["Correction"]).Correction(
            q_id=question.q_id, type=question.type, score=8.0,
            max_score=question.max_score, confidence=1, comment="ok", steps=[],
        ),
    )
    grading_repository.upsert_result(
        run.id, worker_id="w-dead", grade_result=result,
    )
    with session_scope() as session:
        record = session.get(GradingRunRecord, run.id)
        assert record is not None
        record.lease_expiry = _time.time() - 1

    async def replay_existing_result(**_kwargs):
        return [grading_adapter.AdapterOutcome(
            student_id=setup_assignment["student_id"], results=[result],
        )]

    class _Registry:
        @staticmethod
        def count():
            return 1

    monkeypatch.setattr(grading_adapter, "run_grading", replay_existing_result)
    asyncio.run(grading_runs.process_run(
        run_id=run.id, worker_id="w-reclaimed", registry=_Registry(),
    ))

    recovered = grading_repository.get_run(run.id)
    assert recovered.status == education.GradingRunStatus.COMPLETED.value
    assert recovered.completed_submissions == 1
    assert recovered.failed_submissions == 0


def test_reclaimed_pass_starts_fresh_progress_reporter(setup_assignment, monkeypatch):
    """A reclaimed pass must not accumulate on the previous pass's counter.

    Regression: a live run graded twice (lease-expiry reclaim) shared one
    in-memory reporter and ended with completed_units = 2 × total
    (progress bar past 100%, "running" pinned to 0 mid-run).
    """
    import time as _time

    from backend.db.models import GradingRunRecord
    from backend.db.session import session_scope
    from backend.progress.tracker import get_or_create_reporter

    run = grading_runs.create_run(
        teacher_id=setup_assignment["teacher_id"],
        assignment_id=setup_assignment["assignment_id"],
    )
    grading_repository.claim_lease(
        run_id=run.id, worker_id="w-dead", lease_seconds=60,
    )
    revision = submission_repository.get_current_revision_for_run(
        submission_id=setup_assignment["submission_id"]
    )
    question = assignment_repository.get_questions_by_assignment(
        assignment_id=setup_assignment["assignment_id"]
    )[0]
    _freeze_current_math_plan(run.id, question, "w-dead")
    result = grading_adapter.correction_to_result(
        run_id=run.id, revision_id=revision.id, question=question,
        student_id=setup_assignment["student_id"],
        correction=__import__("backend.models", fromlist=["Correction"]).Correction(
            q_id=question.q_id, type=question.type, score=8.0,
            max_score=question.max_score, confidence=1, comment="ok", steps=[],
        ),
    )
    grading_repository.upsert_result(
        run.id, worker_id="w-dead", grade_result=result,
    )
    with session_scope() as session:
        record = session.get(GradingRunRecord, run.id)
        record.lease_expiry = _time.time() - 1

    async def replay_and_count(**kwargs):
        # The recovered immutable result is already counted. The adapter must
        # skip it instead of issuing and counting the same model work again.
        assert kwargs["reused_pairs"] == {(revision.id, question.q_id)}
        assert (await kwargs["reporter"].snapshot()).completed_units == 1
        return []

    class _Registry:
        @staticmethod
        def count():
            return 1

    monkeypatch.setattr(grading_adapter, "run_grading", replay_and_count)

    async def exercise():
        # Stale residue from the interrupted first pass (completed=1), the
        # same run_id, same process — what a crash/reclaim leaves behind.
        stale = get_or_create_reporter(run.id, total_students=1, total_questions=1)
        await stale.increment_completed()
        await grading_runs.process_run(
            run_id=run.id, worker_id="w-reclaimed", registry=_Registry(),
        )

    asyncio.run(exercise())

    progress_events = [
        event for event in grading_repository.list_events(run_id=run.id)
        if event["message"] == "grading_progress"
    ]
    assert progress_events, "pass persisted no grading_progress events"
    last = progress_events[-1]["payload"]
    # Exactly 1 durable unit, not stale progress + restored progress.
    assert last["completed_units"] == 1
    assert last["active_units"] == 0
    recovered = grading_repository.get_run(run.id)
    assert recovered.status == education.GradingRunStatus.COMPLETED.value
    assert recovered.completed_submissions == 1


def test_process_run_removes_reporter_on_terminal(setup_assignment, monkeypatch):
    """A terminal run leaves no live reporter (page shows durable active: [])."""
    from backend.progress.tracker import get_reporter

    run = grading_runs.create_run(
        teacher_id=setup_assignment["teacher_id"],
        assignment_id=setup_assignment["assignment_id"],
    )
    revision = submission_repository.get_current_revision_for_run(
        submission_id=setup_assignment["submission_id"]
    )
    question = assignment_repository.get_questions_by_assignment(
        assignment_id=setup_assignment["assignment_id"]
    )[0]
    result = grading_adapter.correction_to_result(
        run_id=run.id, revision_id=revision.id, question=question,
        student_id=setup_assignment["student_id"],
        correction=__import__("backend.models", fromlist=["Correction"]).Correction(
            q_id=question.q_id, type=question.type, score=8.0,
            max_score=question.max_score, confidence=1, comment="ok", steps=[],
        ),
    )

    async def replay_existing_result(**_kwargs):
        return [grading_adapter.AdapterOutcome(
            student_id=setup_assignment["student_id"], results=[result],
        )]

    class _Registry:
        @staticmethod
        def count():
            return 1

    monkeypatch.setattr(grading_adapter, "run_grading", replay_existing_result)

    asyncio.run(grading_runs.process_run(
        run_id=run.id, worker_id="w-terminal", registry=_Registry(),
    ))

    assert get_reporter(run.id) is None
    assert grading_repository.get_run(run.id).status == \
        education.GradingRunStatus.COMPLETED.value


def test_explicit_e2e_provider_does_not_require_persisted_provider_config(
    setup_assignment, monkeypatch,
):
    run = grading_runs.create_run(
        teacher_id=setup_assignment["teacher_id"],
        assignment_id=setup_assignment["assignment_id"],
    )

    class _EmptyRegistry:
        @staticmethod
        def count():
            return 0

    monkeypatch.setattr(grading_runs.settings, "e2e_fake_provider", True)
    monkeypatch.setattr(grading_runs.settings, "e2e_fail_qid", "")
    asyncio.run(grading_runs.process_run(
        run_id=run.id, worker_id="w-e2e", registry=_EmptyRegistry(),
    ))

    completed = grading_repository.get_run(run.id)
    assert completed.status == education.GradingRunStatus.COMPLETED.value
    assert completed.completed_submissions == 1
    assert completed.failed_submissions == 0


@pytest.mark.parametrize(
    ("failure", "expected_code"),
    [
        (TimeoutError("provider timed out"), "provider_timeout"),
        (RateLimitError("429 Too Many Requests"), "provider_rate_limited"),
        (ConnectionError("provider unreachable"), "provider_unreachable"),
        (PermanentLLMError("401 invalid api key"), "provider_auth_failed"),
        (NotFound("grading_run_teacher"), "grading_failed"),
        (
            ValidationError(
                "Provider configuration changed.",
                code="grading_provider_configuration_changed",
            ),
            "grading_provider_configuration_changed",
        ),
        (RuntimeError("unexpected internal failure"), "grading_failed"),
    ],
)
def test_failed_run_persists_and_projects_the_classified_reason(
    setup_assignment, monkeypatch, failure, expected_code,
):
    from backend.services import task_facade

    run = grading_runs.create_run(
        teacher_id=setup_assignment["teacher_id"],
        assignment_id=setup_assignment["assignment_id"],
    )

    class _Registry:
        @staticmethod
        def count():
            return 1

    async def fail_grading(**_kwargs):
        raise failure

    monkeypatch.setattr(grading_adapter, "run_grading", fail_grading)

    with pytest.raises(type(failure)):
        asyncio.run(grading_runs.process_run(
            run_id=run.id, worker_id="w-classified", registry=_Registry(),
        ))

    failed = grading_repository.get_run(run.id)
    assert failed.status == education.GradingRunStatus.FAILED.value
    assert failed.error_message == expected_code
    assert grading_repository.list_events(run_id=run.id)[-1]["payload"]["code"] == expected_code

    progress = task_facade._grading_progress(run.id, setup_assignment["teacher_id"])
    assert progress["error_detail"] == expected_code

    # A failed run is terminal too — no live reporter may linger.
    from backend.progress.tracker import get_reporter
    assert get_reporter(run.id) is None
    task = task_facade.get_task(
        task_id=setup_assignment["assignment_id"],
        owner_id=setup_assignment["teacher_id"],
        full=False,
    )
    assert task["status"] == "error"
    assert task["error"] == expected_code
    assert task["last_failed_job_id"] == run.id
    assert task_facade.task_results(
        task_id=setup_assignment["assignment_id"],
        owner_id=setup_assignment["teacher_id"],
    )["error"] == expected_code


def test_adapter_marks_missing_student_batch_output_as_hard_failure(setup_assignment, monkeypatch):
    async def empty_batch(**_kwargs):
        return []

    monkeypatch.setattr(grading_adapter, "grade_batch", empty_batch)
    revision = submission_repository.get_current_revision_for_run(
        submission_id=setup_assignment["submission_id"]
    )
    questions = assignment_repository.get_questions_by_assignment(
        assignment_id=setup_assignment["assignment_id"]
    )
    outcomes = asyncio.run(grading_adapter.run_grading(
        run_id="run-missing", assignment_id=setup_assignment["assignment_id"],
        teacher_id=setup_assignment["teacher_id"], questions=questions,
        frozen_revisions=[(revision, setup_assignment["student_id"])],
        registry=None,
    ))
    assert len(outcomes) == 1
    result = outcomes[0].results[0]
    assert result.result_status == education.GradeResultStatus.FAILED.value
    assert result.ai_score is None
    assert result.review_reasons == ["missing_student_result"]


def test_task_tombstone_hides_direct_grading_reads_and_rejects_review_release(
    setup_assignment,
):
    """Child grading rows stay internal while storage cleanup is pending."""
    import time as _time

    from sqlalchemy import select

    from backend.api import grading_runs as grading_api
    from backend.api import results as results_api
    from backend.db.models import AssignmentRecord, GradingRunRecord, TeacherReviewRecord
    from backend.db.session import session_scope
    from backend.domain.errors import NotFound
    from backend.models import User

    teacher_id = setup_assignment["teacher_id"]
    run = grading_runs.create_run(
        teacher_id=teacher_id,
        assignment_id=setup_assignment["assignment_id"],
    )
    worker_id = "tombstone-read-worker"
    grading_repository.claim_lease(
        run.id, worker_id=worker_id, lease_seconds=60,
    )
    revision_id = grading_repository.list_frozen_submissions(run.id)[0].id
    grading_repository.upsert_result(
        run.id,
        worker_id=worker_id,
        grade_result=education.GradeResultDTO(
            id="",
            grading_run_id=run.id,
            submission_revision_id=revision_id,
            question_id=setup_assignment["question_id"],
            student_id=setup_assignment["student_id"],
            q_id=setup_assignment["q_id"],
            ai_score=7.0,
            ai_max_score=10.0,
            ai_comment="AI",
            result_status=education.GradeResultStatus.NEEDS_REVIEW.value,
            requires_review=True,
            review_reasons=["low_confidence"],
            created_at=0,
            updated_at=0,
        ),
    )
    grading_repository.mark_completed(
        run.id, worker_id=worker_id, completed=1, failed=0,
    )
    result_id = grading_repository.list_results_for_run(run.id)[0].id
    grading_repository.add_teacher_review(
        result_id,
        teacher_id=teacher_id,
        new_score=8.0,
        new_comment="checked",
    )

    with session_scope() as session:
        assignment = session.get(
            AssignmentRecord, setup_assignment["assignment_id"]
        )
        assert assignment is not None
        assignment.deletion_requested_at = _time.time()

    with pytest.raises(NotFound):
        grading_repository.get_run(run.id, actor_id=teacher_id)
    assert grading_repository.list_runs_for_assignment(
        setup_assignment["assignment_id"], actor_id=teacher_id
    ) == []
    with pytest.raises(NotFound):
        grading_repository.list_results_for_run(run.id)
    with pytest.raises(NotFound):
        grading_repository.list_events(run.id, actor_id=teacher_id)
    with pytest.raises(NotFound):
        grading_repository.list_frozen_submissions(run.id)
    assert grading_repository.list_results_for_review(
        setup_assignment["assignment_id"]
    ) == []
    assert grading_repository.latest_teacher_review(result_id) is None
    assert grading_repository.has_review_queue_items(run.id) is False
    assert grading_repository.has_unresolved_failures(run.id) is False
    assert grading_repository.is_released(run.id) is False
    assert grading_runs.student_results(
        student_id=setup_assignment["student_id"],
        assignment_id=setup_assignment["assignment_id"],
    ) == []
    with pytest.raises(NotFound):
        grading_runs.resolve_review(
            grade_result_id=result_id, teacher_id=teacher_id
        )
    with pytest.raises(NotFound):
        grading_repository.add_teacher_review(
            result_id,
            teacher_id=teacher_id,
            new_score=9.0,
            new_comment="must not persist",
        )
    with pytest.raises(NotFound):
        grading_repository.release(run.id, teacher_id=teacher_id)

    current = User(id=teacher_id, username=teacher_id, role="teacher")
    assert grading_api.get_run(run.id, current=current).status_code == 404
    assert grading_api.list_runs(
        setup_assignment["assignment_id"], current=current
    ) == []
    assert grading_api.review_queue(
        setup_assignment["assignment_id"], current=current
    ).status_code == 404
    assert grading_api.add_review(
        result_id,
        grading_api.ReviewRequest(new_score=9.0),
        current=current,
    ).status_code == 404
    assert grading_api.release_run(run.id, current=current).status_code == 404
    assert results_api.teacher_summary(
        setup_assignment["assignment_id"], current=current
    ).status_code == 404
    student = User(
        id=setup_assignment["student_id"],
        username=setup_assignment["student_id"],
        role="student",
    )
    assert results_api.student_result(
        setup_assignment["assignment_id"], current=student
    ).status_code == 404

    with session_scope() as session:
        persisted_run = session.get(GradingRunRecord, run.id)
        assert persisted_run is not None
        assert persisted_run.released_at is None
        reviews = session.scalars(
            select(TeacherReviewRecord).where(
                TeacherReviewRecord.grade_result_id == result_id
            )
        ).all()
        assert len(reviews) == 1


def test_task_tombstone_fences_direct_grading_mutations(setup_assignment):
    import time as _time

    from sqlalchemy import select

    from backend.db.models import AssignmentRecord, GradeResultRecord, GradingRunRecord
    from backend.db.session import session_scope
    from backend.domain.errors import LeaseLost, NotFound

    teacher_id = setup_assignment["teacher_id"]
    run = grading_runs.create_run(
        teacher_id=teacher_id,
        assignment_id=setup_assignment["assignment_id"],
    )
    worker_id = "tombstone-write-worker"
    grading_repository.claim_lease(
        run.id, worker_id=worker_id, lease_seconds=60,
    )
    revision_id = grading_repository.list_frozen_submissions(run.id)[0].id
    with session_scope() as session:
        assignment = session.get(
            AssignmentRecord, setup_assignment["assignment_id"]
        )
        assert assignment is not None
        assignment.deletion_requested_at = _time.time()

    result = education.GradeResultDTO(
        id="",
        grading_run_id=run.id,
        submission_revision_id=revision_id,
        question_id=setup_assignment["question_id"],
        student_id=setup_assignment["student_id"],
        q_id=setup_assignment["q_id"],
        ai_score=7.0,
        ai_max_score=10.0,
        result_status=education.GradeResultStatus.GRADED.value,
        created_at=0,
        updated_at=0,
    )
    with pytest.raises(LeaseLost):
        grading_repository.upsert_result(
            run.id, worker_id=worker_id, grade_result=result,
        )
    with pytest.raises(LeaseLost):
        grading_repository.mark_completed(
            run.id, worker_id=worker_id, completed=1, failed=0,
        )
    with pytest.raises(NotFound):
        grading_repository.record_event(
            run.id, level="info", message="must_not_persist"
        )
    with pytest.raises(NotFound):
        grading_repository.cancel(run.id, teacher_id=teacher_id)
    assert run.id not in grading_runs.poll_queued_runs()

    with session_scope() as session:
        persisted = session.get(GradingRunRecord, run.id)
        assert persisted is not None
        assert persisted.status == education.GradingRunStatus.RUNNING.value
        assert session.scalar(
            select(GradeResultRecord.id).where(
                GradeResultRecord.grading_run_id == run.id
            )
        ) is None


def test_heartbeat_tombstone_cancels_inflight_provider_work(
    setup_assignment, monkeypatch,
):
    from threading import Event
    import time as _time

    from backend.db.models import AssignmentRecord, GradingRunRecord
    from backend.db.session import session_scope
    from backend.domain.errors import LeaseLost

    run = grading_runs.create_run(
        teacher_id=setup_assignment["teacher_id"],
        assignment_id=setup_assignment["assignment_id"],
    )
    provider_cancelled = {"value": False}
    provider_started = Event()

    class _Registry:
        @staticmethod
        def count():
            return 1

    async def blocked_provider(**_kwargs):
        provider_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            provider_cancelled["value"] = True
            raise

    def tombstoned_heartbeat(*_args, **_kwargs):
        if not provider_started.is_set():
            return
        with session_scope() as session:
            assignment = session.get(
                AssignmentRecord, setup_assignment["assignment_id"]
            )
            assert assignment is not None
            assignment.deletion_requested_at = _time.time()
        raise LeaseLost("task_deleted")

    monkeypatch.setattr(grading_runs.settings, "grading_heartbeat_seconds", 0)
    monkeypatch.setattr(grading_adapter, "run_grading", blocked_provider)
    monkeypatch.setattr(
        grading_repository, "heartbeat", tombstoned_heartbeat
    )

    with pytest.raises(LeaseLost, match="task_deleted"):
        asyncio.run(grading_runs.process_run(
            run_id=run.id,
            worker_id="heartbeat-tombstone-worker",
            registry=_Registry(),
        ))
    assert provider_cancelled["value"] is True
    with session_scope() as session:
        persisted = session.get(GradingRunRecord, run.id)
        assert persisted is not None
        assert persisted.status == education.GradingRunStatus.RUNNING.value


def test_review_queues_follow_current_run_without_losing_history(setup_assignment):
    from types import SimpleNamespace
    from backend.api import grading_runs as grading_api, results as results_api
    from backend.db import workflow_repository

    teacher = SimpleNamespace(id=setup_assignment["teacher_id"])
    task = setup_assignment["assignment_id"]

    def grade(status):
        run = grading_runs.create_run(teacher_id=teacher.id, assignment_id=task)
        revision, = grading_repository.list_frozen_submissions(run.id)
        failed = status == "failed"
        grading_runs.persist_results(run_id=run.id, worker_id="worker", results=[
            education.GradeResultDTO(
                id="", grading_run_id=run.id, submission_revision_id=revision.id,
                question_id=setup_assignment["question_id"], student_id=revision.student_id,
                q_id="q1", ai_score=None if failed else 8, ai_max_score=10,
                result_status=status, requires_review=status != "graded", created_at=0, updated_at=0,
            )
        ])
        grading_repository.mark_completed(run.id, worker_id="worker", completed=1, failed=int(failed))
        return run.id

    def check(*expected):
        for api in (grading_api, results_api):
            assert [r["grading_run_id"] for r in api.review_queue(task, current=teacher)] == list(expected)

    first = grade("failed")
    check(first)
    second = grade("needs_review")
    check(second)
    grading_runs.release(teacher_id=teacher.id, run_id=second)
    grade("graded")
    check()
    student = SimpleNamespace(id=setup_assignment["student_id"])
    published, = results_api.student_result(task, current=student)
    assert published["result_status"] == "needs_review"
    workflow_repository.ensure_workflow(assignment_id=task, owner_id=teacher.id)
    workflow_repository.update_workflow(task, owner_id=teacher.id, grading_job_id=second)
    check(second)
    workflow_repository.update_workflow(task, owner_id=teacher.id, grading_job_id=None, presentation_status="problems_ready")
    check()
    assert results_api.student_result(task, current=student) == []
    assert grading_repository.list_results_for_run(first)[0].result_status == "failed"


def test_student_results_use_only_latest_released_run(setup_assignment):
    teacher_id = setup_assignment["teacher_id"]
    assignment_id = setup_assignment["assignment_id"]
    revision = submission_repository.get_current_revision_for_run(
        submission_id=setup_assignment["submission_id"]
    )
    question = assignment_repository.get_questions_by_assignment(assignment_id=assignment_id)[0]
    for score in (4.0, 9.0):
        run = grading_runs.create_run(teacher_id=teacher_id, assignment_id=assignment_id)
        grading_repository.claim_lease(run_id=run.id, worker_id=f"w-{score}", lease_seconds=60)
        result = grading_adapter.correction_to_result(
            run_id=run.id, revision_id=revision.id, question=question,
            student_id=setup_assignment["student_id"],
            correction=__import__("backend.models", fromlist=["Correction"]).Correction(
                q_id="q1", type="concept", score=score, max_score=10, confidence=1,
                comment=str(score), steps=[],
            ),
        )
        grading_repository.upsert_result(run.id, worker_id=f"w-{score}", grade_result=result)
        grading_repository.mark_completed(run.id, worker_id=f"w-{score}", completed=1, failed=0)
        grading_runs.release(teacher_id=teacher_id, run_id=run.id)
    rows = grading_runs.student_results(
        student_id=setup_assignment["student_id"], assignment_id=assignment_id
    )
    assert len(rows) == 1
    assert rows[0].ai_score == 9.0
