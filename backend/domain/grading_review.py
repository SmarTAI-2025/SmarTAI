"""Shared grading review policy for report exports and result queries.

The frontend queue is checked against the same contract cases in CI.
"""
from __future__ import annotations

import math
import re
from typing import Any

from backend.domain.confidence_policy import confidence_needs_attention, confidence_value
from backend.services.grading_scores import round_ai_score

EXPERT_DISAGREEMENT_THRESHOLD = 0.12


def expert_disagreement_signal(scores: list[float], maximum: float) -> tuple[float | None, bool]:
    """Population standard deviation / full marks; the only disagreement rule."""
    if len(scores) < 2 or not math.isfinite(maximum) or maximum <= 0:
        return None, False
    mean = sum(scores) / len(scores)
    normalized_std = (sum((value - mean) ** 2 for value in scores) / len(scores)) ** .5 / maximum
    # Avoid flagging an exact 12% boundary due to floating-point noise.
    return normalized_std, normalized_std > EXPERT_DISAGREEMENT_THRESHOLD + math.ulp(1.0)


def question_label_key(value: str) -> list[int | str]:
    return [int(part) if part.isdecimal() else part.casefold() for part in re.split(r"(\d+)", value)]


def number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


TEACHER_CASE_SCORE_REASONS = ("programming_teacher_tests_passed_deduction", "programming_teacher_tests_failed_full_credit")
PROGRAMMING_REVIEW_REASONS = ("programming_partial_evidence_conflict", *TEACHER_CASE_SCORE_REASONS, "programming_code_review_only")


def programming_interface_only(failure_counts, passed_count: int) -> bool:
    return passed_count == 0 and bool(failure_counts) and set(failure_counts) <= {"target_function_missing", "signature_mismatch"}


def teacher_case_score_review_reason(evidence, score, maximum) -> str | None:
    """Compare an actual teacher-run observation with a normalized, publishable vote."""
    if (not isinstance(evidence, dict) or evidence.get("contract") != "smartai.programming_evidence"
            or evidence.get("score_status") not in {"final", "provisional"}
            or evidence.get("execution_status") != "executed" or evidence.get("mapping_status") != "valid"):
        return None
    tests = evidence.get("teacher_tests")
    if not isinstance(tests, dict):
        return None
    total, passed = tests.get("total"), tests.get("passed")
    score, maximum = number(score), number(maximum)
    if (type(total) is not int or type(passed) is not int or not 0 <= passed <= total or total == 0
            or score is None or maximum is None or not 0 <= score <= maximum or maximum <= 0):
        return None
    published = round_ai_score(score, maximum)
    if passed == total and score < maximum and not math.isclose(score, maximum, rel_tol=1e-12):
        return "programming_teacher_tests_passed_deduction"
    if passed < total and (score == maximum or published == maximum):
        return "programming_teacher_tests_failed_full_credit"
    return None


def programming_evidence_review_reason(evidence: dict) -> str | None:
    if (evidence.get("partial_check") or {}).get("status") == "confirmed":
        return "programming_partial_evidence_conflict"
    if evidence.get("score_review_reason") in TEACHER_CASE_SCORE_REASONS:
        return evidence["score_review_reason"]
    if evidence.get("execution_status") != "executed":
        return "programming_code_review_only"
    return None


def programming_review_reason(reasons, experts) -> str | None:
    """Read the frozen programming review requirement, including restored expert votes."""
    restored = set(reasons or ())
    for expert in experts or ():
        evidence = expert.get("programming_evidence") if isinstance(expert, dict) else None
        if (isinstance(evidence, dict) and not expert.get("error_kind")
                and evidence.get("contract") == "smartai.programming_evidence"
                and evidence.get("score_status") == "provisional"
                and (reason := programming_evidence_review_reason(evidence))):
            restored.add(reason)
    return next((reason for reason in PROGRAMMING_REVIEW_REASONS if reason in restored), None)


def teacher_resolved_score(ai_score, teacher_score, maximum, confirmed, steps=()) -> bool:
    """Compare with the same AI precision used to persist and display this vote."""
    value = number(teacher_score)
    if value is None or not 0 <= value <= maximum:
        return False
    return confirmed is True or value != round_ai_score(number(ai_score), maximum, steps)


def teacher_resolved_review(reason, ai_score, teacher_score, maximum, confirmed, steps=(), *, saved=False) -> bool:
    """A saved math review handles the item without pretending its score changed."""
    if reason == "math_method_review_incomplete":
        value = number(teacher_score)
        return value is not None and 0 <= value <= maximum and (confirmed is True or saved)
    return teacher_resolved_score(ai_score, teacher_score, maximum, confirmed, steps)


def result_programming_review_reason(result) -> str | None:
    return programming_review_reason(
        [*(getattr(result, "initial_review_reasons", None) or ()), *(getattr(result, "review_reasons", None) or ())],
        getattr(result, "ai_expert_results", None),
    )


def score_review_reason(reasons, experts) -> str | None:
    """Reuse teacher confirmation for a changed method with unfinished review."""
    if "math_method_review_incomplete" in (reasons or ()):
        return "math_method_review_incomplete"
    return programming_review_reason(reasons, experts)


def result_score_review_reason(result) -> str | None:
    return score_review_reason(
        [*(getattr(result, "initial_review_reasons", None) or ()), *(getattr(result, "review_reasons", None) or ())],
        getattr(result, "ai_expert_results", None),
    )


def score(correction: dict) -> float | None:
    teacher = number(correction.get("teacher_score"))
    if teacher is not None:
        return teacher
    reasons = {part.strip() for reason in [*(correction.get("review_reasons") or []),
                                          *(correction.get("initial_review_reasons") or [])]
               for part in reason.split(",")}
    maximum = number(correction.get("max_score"))
    valid_expert = any(not expert.get("error_kind") and number(expert.get("score")) is not None
                       and maximum is not None and 0 <= expert["score"] <= maximum
                       for expert in correction.get("expert_results") or [])
    if reasons.intersection({"invalid_score_scale", "missing_correction", "missing_student_result"}) or (
        not valid_expert and (correction.get("synthesis_method") in {"all_failed", "quota_exhausted", "paused"}
                             or reasons.intersection({"llm_failed", "quota_exhausted"}))
    ):
        return None
    current = number(correction.get("score"))
    return current if current is not None else number(correction.get("provisional_score"))


def overview_review_state(correction: dict) -> tuple[bool, bool]:
    """Overview queue: score spread supplies disagreement, not detailed flags."""
    reasons = [part.strip() for reason in [*(correction.get("review_reasons") or []),
                                          *(correction.get("initial_review_reasons") or [])]
               for part in reason.split(",") if part.strip() != "math_expert_disagreement"]
    return review_state({**correction, "review_reasons": reasons, "initial_review_reasons": []})


def review_state(correction: dict) -> tuple[bool, bool]:
    """Match the grading review queue (resultsModel.correctionReviewAttention)."""
    maximum = number(correction.get("max_score"))

    def valid(value):
        value = number(value)
        return value is not None and maximum is not None and maximum > 0 and 0 <= value <= maximum

    confirmed = correction.get("review_status") == "confirmed"
    blocked = not valid(score(correction))
    reviewed = number(correction.get("teacher_score")) is not None and confirmed and not blocked
    saved = valid(correction.get("teacher_score")) and correction.get("review_status") in {"edited", "confirmed"}
    conf = number(correction.get("confidence"))
    expert_scores = [
        number(expert.get("score"))
        for expert in correction.get("expert_results") or []
        if not expert.get("error_kind") and valid(expert.get("score"))
    ]
    _, disagreement = expert_disagreement_signal(expert_scores, maximum or 0)
    experts = correction.get("expert_results") or []
    low_confidence = any(confidence_needs_attention(expert.get("confidence"))
                         for expert in experts if not expert.get("error_kind") and valid(expert.get("score")))
    unknown_confidence = (any(confidence_value(expert.get("confidence")) is None
                              for expert in experts if not expert.get("error_kind") and valid(expert.get("score")))
                          if expert_scores else confidence_value(conf) is None)
    partial = bool(expert_scores) and len(expert_scores) < len(experts)
    reasons = {part.strip() for reason in [*(correction.get("review_reasons") or []),
                                          *(correction.get("initial_review_reasons") or [])]
               for part in reason.split(",")}
    score_reason = score_review_reason(reasons, experts)
    score_pending = score_reason and not teacher_resolved_review(
        score_reason, correction.get("provisional_score"), correction.get("teacher_score"), maximum or 0, confirmed,
        correction.get("steps"), saved=saved,
    )
    pending = blocked or bool(score_pending) or (not saved and (low_confidence or unknown_confidence or (not expert_scores and confidence_needs_attention(conf))
                                            or disagreement or partial or bool(reasons & {
                                                "partial_experts", "degraded_to_single", "math_scoring_uncertainty",
                                                "math_expert_disagreement", "math_verification_conflict",
                                                "math_proof_concern", "math_model_review", "math_alternative_method",
                                                "programming_extra_boundary", "programming_interface_only",
                                            })))
    return pending, reviewed

