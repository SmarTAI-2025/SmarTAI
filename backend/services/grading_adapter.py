"""Adapter between the normalized education domain and the existing grading
algorithm (``grade_batch``).

This module only *translates* shapes — it never changes prompts, skills, or
scoring. It builds the ``problem_store`` / ``student_store`` dicts that
``grade_batch`` expects from normalized question and revision rows, supplies
the frozen grading-run knowledge scope through the existing ``task_id``
parameter, and maps each returned
``Correction`` into a ``GradeResultDTO``.

Failure semantics (no publishable failure placeholder):
* explicit all-failed, quota or paused outcomes without a valid expert have no score;
* a valid score, including zero-confidence or partial-expert results, is advisory;
* a missing correction/student result blocks release until it is scored;
* an exception raised by grade_batch fails the run rather than inventing zero.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from backend.agents.grading_agent import grade_batch
from backend.domain import education
from backend.domain.errors import DomainError
from backend.models import Correction, TaskGradingSetup, is_programming_question_type
from backend.config import settings
from backend.llm.output_text import storable_text
from backend.services.grading_scores import round_ai_score
from backend.skills.base import (
    InvalidScoreScale,
    normalize_expert_result,
    normalize_score_scale,
)


# Synthesis methods that prove no expert produced a publishable score.
_HARD_FAILURE_METHODS = frozenset({"all_failed", "quota_exhausted", "code_output_unavailable"})


def _stable_review_reasons(*groups: list[str] | tuple[str, ...]) -> list[str]:
    reasons: list[str] = []
    for group in groups:
        for raw in group:
            for part in str(raw).split(","):
                reason = part.strip()
                if reason and reason not in reasons:
                    reasons.append(reason)
    return reasons


@dataclass
class AdapterOutcome:
    """One per-student batch outcome, ready to persist as GradeResult rows."""
    student_id: str
    results: list[education.GradeResultDTO]


def build_problem_store(questions: list[education.QuestionDTO]) -> dict[str, dict[str, Any]]:
    """Map normalized questions to the ProblemInfo-compatible dict keyed by q_id.

    Forward the prepared test cases and reference answer from the frozen question.
    """
    store: dict[str, dict[str, Any]] = {}
    for q in questions:
        store[q.q_id] = {
            "q_id": q.q_id,
            "number": q.number or str(q.order_index + 1),
            "type": q.type,
            "stem": q.stem,
            "criterion": q.criterion,
            "reference_answer": q.reference_answer,
            "test_cases": q.test_cases,
            "max_score": q.max_score,
            # Private orchestration metadata, consumed before public DTO
            # conversion; preserve teacher/AI provenance in the plan hash.
            "_math_rubric_source": q.source or {},
            "_math_question_id": q.id,
            "_math_question_version": q.version,
        }
        if is_programming_question_type(q.type):
            store[q.q_id]["solution_code"] = ((q.source or {}).get("presentation") or {}).get("solution_code")
    return store


def build_student_store(
    frozen_revisions: list[tuple[education.SubmissionRevisionDTO, str]],
) -> dict[str, dict[str, Any]]:
    """Build the student_store dict from frozen (revision, student_id) pairs.

    Each student's answers are pulled from the *frozen* revision captured at run
    creation, so a regrade of a later revision cannot retroactively change what
    this run grades.
    """
    store: dict[str, dict[str, Any]] = {}
    for revision, student_id in frozen_revisions:
        stu_ans = [
            {"q_id": a.q_id, "number": a.number, "type": a.type,
             "content": a.content, "flag": list(a.flag or [])}
            for a in revision.answers
        ]
        store[student_id] = {
            "stu_id": student_id,
            "stu_name": student_id,
            "stu_ans": stu_ans,
        }
    return store


def correction_to_result(
    *, run_id: str, revision_id: str, question: education.QuestionDTO,
    student_id: str, correction: Correction | None,
) -> education.GradeResultDTO:
    """Map a single Correction (or its absence) to a GradeResultDTO.

    A real graded answer keeps its score, including at confidence zero.
    Explicit failures and missing corrections block release until scored.
    """
    q_id = question.q_id
    if correction is None:
        return education.GradeResultDTO(
            id="", grading_run_id=run_id, submission_revision_id=revision_id,
            question_id=question.id, student_id=student_id, q_id=q_id,
            ai_score=None, ai_max_score=question.max_score, ai_comment="",
            ai_steps=[], ai_confidence=None, ai_expert_results=[],
            ai_synthesis_method=None, requires_review=True,
            review_reasons=["missing_correction"],
            result_status=education.GradeResultStatus.FAILED.value,
            created_at=0, updated_at=0,
        )

    method = correction.synthesis_method
    has_valid_expert = any(not expert.error_kind for expert in correction.expert_results)
    hard_failure = method in (_HARD_FAILURE_METHODS | {"paused"}) and not has_valid_expert
    invalid_scale = False
    try:
        normalized_score, normalized_steps = normalize_score_scale(
            score=correction.score,
            reported_max_score=correction.max_score,
            authoritative_max_score=question.max_score,
            steps=correction.steps,
        )
    except InvalidScoreScale:
        normalized_score, normalized_steps = 0.0, []
        invalid_scale = True
        hard_failure = True

    review_reasons = _stable_review_reasons(
        list(correction.review_reasons or [])
    )
    soft_review = correction.requires_human_review or bool(review_reasons)
    needs_review = hard_failure or soft_review
    if invalid_scale:
        primary_reasons = ["invalid_score_scale"]
    elif hard_failure and (method == "code_output_unavailable" or (
        review_reasons and any(e.programming_evidence for e in correction.expert_results)
    )):
        primary_reasons = []  # Keep the actual execution failure instead of attributing it to the model.
    elif hard_failure:
        primary_reasons = [
            "grading_paused" if method == "paused" else "quota_exhausted" if method == "quota_exhausted" else "llm_failed"
        ]
    else:
        primary_reasons = []
    review_reasons = _stable_review_reasons(primary_reasons, review_reasons)
    if hard_failure:
        result_status = education.GradeResultStatus.FAILED.value
    elif needs_review:
        result_status = education.GradeResultStatus.NEEDS_REVIEW.value
    else:
        result_status = education.GradeResultStatus.GRADED.value

    normalized_experts = []
    for expert in correction.expert_results:
        try:
            normalized_experts.append(normalize_expert_result(expert, question.max_score))
        except InvalidScoreScale:
            normalized_experts.append(expert.model_copy(update={
                "score": 0.0,
                "max_score": question.max_score,
                "confidence": 0.0,
                "steps": [],
                "error_kind": "parse_failed",
            }))

    from backend.skills.math_grading import read_math_trace

    public_experts = []
    for expert in normalized_experts:
        payload = expert.model_dump()
        if expert.programming_evidence or read_math_trace(expert) is not None:
            # The full graph stays in private checkpoints. Keep the existing
            # public field and all scored evidence without mutating the vote.
            payload["raw_output"] = None
        public_experts.append(payload)

    return education.GradeResultDTO(
        id="", grading_run_id=run_id, submission_revision_id=revision_id,
        question_id=question.id, student_id=student_id, q_id=q_id,
        ai_score=None if hard_failure else round_ai_score(normalized_score, question.max_score, normalized_steps),
        ai_max_score=question.max_score,
        ai_comment=storable_text(correction.comment or ""),
        ai_steps=[s.model_dump() for s in normalized_steps],
        ai_confidence=None if method == "paused" else correction.confidence,
        ai_expert_results=public_experts,
        ai_synthesis_method=method,
        requires_review=needs_review,
        review_reasons=review_reasons,
        result_status=result_status,
        created_at=0, updated_at=0,
    )


def normalize_results(
    *, assignment_id: str, run_id: str, student_ids: list[str],
    questions: list[education.QuestionDTO],
    frozen_revisions: dict[str, education.SubmissionRevisionDTO | None],
    corrections: dict[str, list[Correction]],
) -> list[education.GradeResultDTO]:
    """Pure shape mapping from per-student Corrections to GradeResultDTOs.

    This is the testable, LLM-free core of the adapter: given the corrections a
    (real or fake) grading pass produced, build the normalized result rows. The
    live ``run_grading`` wraps ``grade_batch`` and feeds its output here; tests
    call this directly with a fake correction set so the lifecycle is
    deterministic without touching the algorithm.
    """
    q_by_id = {q.q_id: q for q in questions}
    out: list[education.GradeResultDTO] = []
    for student_id in student_ids:
        revision = frozen_revisions.get(student_id)
        if revision is None:
            continue
        student_corrections = {c.q_id: c for c in corrections.get(student_id, [])}
        for q in questions:
            out.append(correction_to_result(
                run_id=run_id, revision_id=revision.id, question=q,
                student_id=student_id, correction=student_corrections.get(q.q_id),
            ))
    return out


async def run_grading(
    *, run_id: str, assignment_id: str, teacher_id: str,
    questions: list[education.QuestionDTO],
    frozen_revisions: list[tuple[education.SubmissionRevisionDTO, str]],
    registry, language: str = "en", reporter=None,
    grading_setup: TaskGradingSetup | None = None,
    reused_pairs: set[tuple[str, str]] | None = None,
) -> list[AdapterOutcome]:
    """Run the unchanged algorithm over normalized inputs and return per-student
    outcomes. A façade run reads only the knowledge ids frozen at run creation;
    a normalized caller without setup keeps the assignment scope.

    Raises on a batch-level failure (the caller marks the run failed); per-
    question failures are mapped to ``needs_review`` results, not dropped.
    """
    if grading_setup is not None and getattr(grading_setup, "scoring_mode", "standard") == "band_deduction":
        from backend.services.band_deduction import run_band_deduction_grading

        return await run_band_deduction_grading(
            run_id=run_id, assignment_id=assignment_id, teacher_id=teacher_id,
            questions=questions, frozen_revisions=frozen_revisions, registry=registry,
            reporter=reporter, grading_setup=grading_setup, reused_pairs=reused_pairs,
        )
    selected = {sid: {q.q_id for q in questions if (rev.id, q.q_id) not in (reused_pairs or set())}
                for rev, sid in frozen_revisions} if reused_pairs is not None else None
    selection_options = {"question_ids_by_student": selected} if selected is not None else {}
    problem_store = build_problem_store(questions)
    student_store = build_student_store(frozen_revisions)
    if not student_store or not problem_store:
        return []
    knowledge_task_id = (
        None
        if grading_setup is not None and grading_setup.knowledge_scope == "none"
        else (
            f"grading-run:{run_id}"
            if grading_setup is not None
            else assignment_id
        )
    )
    from backend.services.math_grading_context import math_plans_context, prepare_math_plans

    needed_qids = {
        answer["q_id"]
        for student_id, student in student_store.items()
        for answer in student["stu_ans"]
        if answer["q_id"] in problem_store
        and (selected is None or answer["q_id"] in selected.get(student_id, set()))
    }
    plans = await prepare_math_plans(
        {qid: raw for qid, raw in problem_store.items() if qid in needed_qids},
        None if settings.e2e_fake_provider else registry,
        grading_setup=grading_setup, reporter=reporter,
    ) if needed_qids else {}
    if settings.e2e_fake_provider:
        from backend.testing.fake_provider import FakeProvider, fake_grade_batch

        raw_results = await fake_grade_batch(
            **selection_options,
            student_store=student_store,
            problem_store=problem_store,
            provider=FakeProvider(fail_qids={settings.e2e_fail_qid} if settings.e2e_fail_qid else set()),
            language=language,
            task_id=knowledge_task_id,
        )
    else:
        with math_plans_context(plans):
            raw_results = await grade_batch(
                **selection_options,
                student_store=student_store, problem_store=problem_store, registry=registry,
                reporter=reporter, language=language, task_id=knowledge_task_id,
                multi_sample_n=grading_setup.multi_sample_n if grading_setup else None,
                aggregation_method=grading_setup.aggregation_method if grading_setup else None,
                grading_setup=grading_setup,
            )
    revision_by_student = {sid: rev for rev, sid in frozen_revisions}
    raw_by_student = {raw.get("student_id", ""): raw for raw in raw_results}
    outcomes: list[AdapterOutcome] = []
    for student_id, revision in revision_by_student.items():
        raw = raw_by_student.get(student_id)
        corrections = {c.q_id: c for c in (raw or {}).get("corrections", [])}
        results = []
        for q in questions:
            if (revision.id, q.q_id) in (reused_pairs or set()):
                continue
            normalized = correction_to_result(
                run_id=run_id, revision_id=revision.id, question=q,
                student_id=student_id, correction=corrections.get(q.q_id),
            )
            if raw is None:
                normalized.requires_review = True
                normalized.review_reasons = ["missing_student_result"]
                normalized.initial_requires_review = True
                normalized.initial_review_reasons = ["missing_student_result"]
                normalized.result_status = education.GradeResultStatus.FAILED.value
                normalized.ai_score = None
            results.append(normalized)
        outcomes.append(AdapterOutcome(student_id=student_id, results=results))
    return outcomes
