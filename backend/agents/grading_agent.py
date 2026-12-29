"""
GradingAgent: the top-level entry point for grading a student's submission.

Responsibilities:
  - Iterate over a student's answers
  - Dispatch each answer to the right skill (via MultiExpertAgent)
  - Run concurrently across questions
  - Report progress through ProgressReporter

This replaces the giant if/elif dispatch in backend/routers/ai_grading.py.
"""
from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Dict, Any, List, Optional, TYPE_CHECKING

from backend.services.submission_work_budget import gather_work
from backend.config import settings as _settings
from backend.models import Correction, ProblemInfo, StudentAnswerInfo, TaskGradingSetup
from backend.llm.registry import ExpertRegistry
from backend.agents.multi_expert import (
    AllExpertsFailed,
    dominant_error_kind,
    run_multi_expert,
)
from backend.skills.base import format_deterministic_feedback
from backend.services.grading_checkpoints import CheckpointWriteError, current_checkpoints

if TYPE_CHECKING:
    from backend.progress.tracker import ProgressReporter

# Import all skills to trigger their @register_skill registrations
from backend.skills import concept, calculation, proof, programming  # noqa: F401

logger = logging.getLogger(__name__)


def _apply_low_confidence_policy(
    correction: Correction,
    grading_setup: Optional[TaskGradingSetup],
) -> Correction:
    """Apply the shared policy, independent of legacy saved slider values."""
    from backend.domain.confidence_policy import confidence_needs_attention, confidence_value

    other_reasons = [reason for reason in correction.review_reasons if reason not in {"low_confidence", "confidence_unavailable"}]
    if correction.review_reasons and not other_reasons:
        correction.requires_human_review = False
    correction.review_reasons = other_reasons
    valid_experts = [expert for expert in correction.expert_results
                     if not expert.error_kind and 0 <= expert.score <= expert.max_score]
    if (any(confidence_needs_attention(expert.confidence) for expert in valid_experts)
            if valid_experts else confidence_needs_attention(correction.confidence)):
        correction.review_reasons.append("low_confidence")
    if (any(confidence_value(expert.confidence) is None for expert in valid_experts)
            if valid_experts else confidence_value(correction.confidence) is None):
        correction.review_reasons.append("confidence_unavailable")
    return correction


def _grading_failure_feedback(
    kind: str,
    grading_setup: Optional[TaskGradingSetup],
) -> str:
    """Return a stable, C-01-aware message for a deterministic failure path."""

    from backend.llm.provider_limits import SHARED_WEEKLY_FAILURES
    if kind in SHARED_WEEKLY_FAILURES:
        zh, en, zh_next, en_next = SHARED_WEEKLY_FAILURES[kind]
        return format_deterministic_feedback(
            grading_setup,
            zh_message="该题未完成批改：" + zh, en_message="This item remains ungraded: " + en,
            zh_detail="本次失败未产生有效评分。", en_detail="This attempt did not produce a valid score.",
            zh_suggestion=zh_next, en_suggestion=en_next,
            legacy_message="该题未完成批改：" + zh + zh_next,
        )
    messages = {
        "mixed": {
            "zh_message": "本题未获得有效评分，失败原因有多种。请查看专家明细。",
            "en_message": "No valid score was returned. Attempts failed for different reasons. See the expert details.",
            "legacy_message": "本题未获得有效评分，失败原因有多种。请查看专家明细。",
        },
        "zero_quota": {
            "zh_message": "该题未完成批改，该模型当前无可用配额。",
            "en_message": "This item remains ungraded: the model currently has no available quota.",
            "zh_detail": "服务商明确返回配额为0，系统不会自动重试。",
            "en_detail": "The provider explicitly reported a zero quota limit. Automatic retries have stopped.",
            "zh_suggestion": "请检查服务商项目与模型权限，调整后主动重试或更换模型。",
            "en_suggestion": "Check the provider project and model access, then retry after updating them or choose another model.",
            "legacy_message": "该模型当前无可用配额：服务商明确返回配额为0。请检查服务商项目与模型权限，调整后主动重试或更换模型。",
        },
        "daily_quota_exhausted": {
            "zh_message": "该题未完成批改，模型服务商明确报告日额度已用完。",
            "en_message": "This item remains ungraded: the provider explicitly reported an exhausted daily quota.",
            "zh_detail": "系统不会自动跨天等待。",
            "en_detail": "The system will not queue an automatic retry for the next day.",
            "zh_suggestion": "请到服务商官网查看用量，或返回修改模型配置。",
            "en_suggestion": "Check usage in the provider console, or return to change the model configuration.",
            "legacy_message": "模型服务商明确报告日额度已用完；系统不会自动跨天等待。请到官网查看用量，或返回修改模型配置。",
        },
        "quota_exhausted": {
            "zh_message": "该题因所有 AI 专家达到 API 调用配额而暂未批改。",
            "en_message": "This item was not graded because all AI experts reached their API quota.",
            "zh_detail": "服务商未说明限制周期，无法确定是请求频率、Token 用量还是日额度。",
            "en_detail": "The provider did not identify the limit window; it may concern request frequency, tokens, or a daily quota.",
            "zh_suggestion": "请稍候重试，或在模型设置中核对该专家的 RPM 是否符合服务商额度。",
            "en_suggestion": "Retry later, or check that this expert's RPM matches the provider allowance.",
            "legacy_message": (
                "该题暂未批改完成 — 模型服务商触发限流，未说明限制周期。\n"
                "可重试失败项；若反复超限，请到服务商官网查看请求频率、Token 用量和日额度。"
            ),
        },
        "transient_llm": {
            "zh_message": "该题因所有 AI 专家均发生网络或超时错误而暂未批改。",
            "en_message": "This item was not graded because every AI expert encountered a network or timeout error.",
            "zh_detail": "本次失败未产生有效评分。",
            "en_detail": "This attempt did not produce a valid score.",
            "zh_suggestion": "请稍后重试；如反复出现，请检查代理或网络配置。",
            "en_suggestion": "Retry later; if the issue persists, check the proxy and network configuration.",
            "legacy_message": (
                "🌐 该题暂未批改完成 — 所有 AI 专家都出现了网络或超时错误。\n"
                "请稍后重试；如反复出现，请检查代理 / 网络配置。"
            ),
        },
        "grading_evidence_invalid": {
            "zh_message": "有模型返回的评分依据未通过校验，本题未产生有效分数。",
            "en_message": "A model returned scoring evidence that failed validation. This item has no valid score.",
            "zh_suggestion": "请重试失败项，或对照作答人工评分。",
            "en_suggestion": "Retry the failed item or review the answer and score it manually.",
            "legacy_message": "模型的评分依据未通过校验。请重试失败项，或对照作答人工评分。",
        },
        "parse_failed": {
            "zh_message": "该题因所有 AI 专家的返回内容均无法解析而暂未批改。",
            "en_message": "This item was not graded because none of the AI expert responses could be parsed.",
            "zh_detail": "本次失败未产生有效评分。",
            "en_detail": "This attempt did not produce a valid score.",
            "zh_suggestion": "请稍后重试，或在模型设置中更换更稳定的模型。",
            "en_suggestion": "Retry later, or choose a more reliable model in model settings.",
            "legacy_message": (
                "⚠ 该题暂未批改完成 — 所有 AI 专家返回的内容均无法解析。\n"
                "请稍后重试，或在 BYOK 设置里更换一个更稳定的模型。"
            ),
        },
        "general": {
            "zh_message": "所有 AI 专家均未能完成该题批改。",
            "en_message": "None of the AI experts could complete grading for this item.",
            "zh_detail": "本次失败未产生有效评分。",
            "en_detail": "This attempt did not produce a valid score.",
            "zh_suggestion": "请检查模型配置后重新批改。",
            "en_suggestion": "Check the model configuration and grade this item again.",
            "legacy_message": "⚠ 所有 AI 专家批改失败 — 请检查 BYOK 配置后重新批改。",
        },
        "unknown": {
            "zh_message": "该题批改时发生未知错误。",
            "en_message": "An unexpected error occurred while grading this item.",
            "zh_detail": "本次失败未产生有效评分。",
            "en_detail": "This attempt did not produce a valid score.",
            "zh_suggestion": "请稍后重试；如反复出现，请检查模型配置。",
            "en_suggestion": "Retry later; if the issue persists, check the model configuration.",
            "legacy_message": "⚠ 该题批改时发生未知错误，请稍后重试。",
        },
    }
    return format_deterministic_feedback(
        grading_setup,
        **messages.get(kind, messages["unknown"]),
    )


async def grade_student(
    *,
    student_data: Dict[str, Any],
    problem_store: Dict[str, Dict[str, Any]],
    registry: ExpertRegistry,
    reporter: Optional["ProgressReporter"] = None,
    language: str = "en",
    task_id: Optional[str] = None,
    multi_sample_n: Optional[int] = None,
    aggregation_method: Optional[str] = None,
    grading_setup: Optional[TaskGradingSetup] = None,
) -> Dict[str, Any]:
    """
    Grade all answers from a single student submission.

    Args:
        student_data: {"stu_id": ..., "stu_name": ..., "stu_ans": [...]}
        problem_store: Keyed by q_id, values are ProblemInfo-compatible dicts.
        registry: ExpertRegistry with at least one provider.
        reporter: Optional progress reporter.
        task_id: Optional task scope for KB retrieval. Threaded down to skills.
        multi_sample_n: Per-call override for `settings.multi_sample_n`. None
            (default) → use the global setting. Threaded down to
            `run_multi_expert` so a teacher can opt into multi-sampling on a
            single important task without changing the global default. Ignored
            when ≥ 2 providers are configured (variance comes from the experts
            themselves).

    Returns:
        {
            "student_id": str,
            "student_name": str,
            "corrections": List[Correction],
        }
    """
    student_id = student_data.get("stu_id", "")
    student_name = student_data.get("stu_name", f"Student {student_id}")
    answers_raw = student_data.get("stu_ans", [])

    if not student_id:
        raise ValueError("student_data missing stu_id")

    logger.info(f"grade_student: {student_id} ({student_name}), {len(answers_raw)} answers")

    # Build problem/answer objects
    tasks = []
    for ans_raw in answers_raw:
        q_id = ans_raw.get("q_id")
        problem_raw = problem_store.get(q_id)
        if problem_raw is None:
            logger.warning("Question missing from grading input; q_id=%s", q_id)
            continue

        try:
            problem = ProblemInfo(**problem_raw)
            problem._math_rubric_source = dict(problem_raw.get("_math_rubric_source") or {})
        except Exception as e:
            logger.error(
                "Invalid problem data for q_id=%s; exception_type=%s",
                q_id,
                type(e).__name__,
            )
            continue

        try:
            answer = StudentAnswerInfo(
                q_id=ans_raw.get("q_id", ""),
                number=ans_raw.get("number", ""),
                type=ans_raw.get("type", problem.type),
                content=ans_raw.get("content", ""),
                flag=ans_raw.get("flag", []),
            )
        except Exception as e:
            logger.error(
                "Invalid answer data for q_id=%s; exception_type=%s",
                q_id,
                type(e).__name__,
            )
            continue

        tasks.append(_grade_and_save_answer(
            problem=problem,
            answer=answer,
            student_id=student_id,
            registry=registry,
            reporter=reporter,
            language=language,
            task_id=task_id,
            multi_sample_n=multi_sample_n,
            aggregation_method=aggregation_method,
            grading_setup=grading_setup,
        ))

    # Run all questions for this student concurrently
    corrections = await gather_work(*tasks, return_exceptions=True)

    final_corrections: List[Correction] = []
    for c in corrections:
        if isinstance(c, (CheckpointWriteError, asyncio.CancelledError)):
            raise c
        if isinstance(c, Exception):
            logger.error(
                "Per-question grading task failed; exception_type=%s",
                type(c).__name__,
            )
            continue
        final_corrections.append(c)

    return {
        "student_id": student_id,
        "student_name": student_name,
        "corrections": final_corrections,
        "student_answers": answers_raw,
    }


# Failure kinds where one more full attempt can plausibly succeed (network /
# timeout / quota bursts on a flaky relay).  parse_failed / general are
# treated as deterministic for this purpose — retrying just repeats the work.
_RETRYABLE_ERROR_KINDS = frozenset({"transient_llm", "quota_exhausted"})


def _retry_delay_seconds(attempt: int) -> float:
    """Backoff before a question-level retry: 2s, 4s, 8s, … capped at 30s."""
    base = min(30.0, 2.0 * (2 ** (max(1, attempt) - 1)))
    return base + random.uniform(0.0, 0.5)


def _is_retryable_full_failure(correction: Correction) -> bool:
    """True when a produced Correction is a full transient failure.

    Covers the single-expert fast path, where a blank expert result does NOT
    raise AllExpertsFailed but returns a 0-confidence Correction tagged with
    the failure kind.  Only then is a question-level retry worthwhile.
    """
    if not correction.expert_results or any(not expert.error_kind for expert in correction.expert_results):
        return False
    return dominant_error_kind(correction.expert_results) in _RETRYABLE_ERROR_KINDS


async def _grade_and_save_answer(**kwargs):
    correction = await _grade_single_answer(**kwargs)
    checkpoints = current_checkpoints()
    if checkpoints:
        checkpoints.save_correction(kwargs["student_id"], correction)
    return correction


async def _grade_single_answer(
    *,
    problem: ProblemInfo,
    answer: StudentAnswerInfo,
    student_id: str,
    registry: ExpertRegistry,
    reporter: Optional["ProgressReporter"] = None,
    language: str = "en",
    task_id: Optional[str] = None,
    multi_sample_n: Optional[int] = None,
    aggregation_method: Optional[str] = None,
    grading_setup: Optional[TaskGradingSetup] = None,
) -> Correction:
    """Grade a single (problem, answer) pair. Wraps MultiExpertAgent.

    When the WHOLE question fails transiently — every expert hit a
    network/timeout/quota error (the campus-relay hang pattern) — the
    question is re-attempted up to ``settings.grading_item_max_retries``
    extra times with backoff, so one burst of relay failures does not
    leave the item as "暂未批改" until a teacher re-runs grading.  The
    per-LLM-call tenacity retry already runs inside each attempt.
    """
    max_attempts = 1 + max(0, int(getattr(_settings, "grading_item_max_retries", 0) or 0))
    from backend.services.execution_control import current_execution
    if current_execution() is not None:
        # Durable jobs use the provider's bounded retry budget. Do not multiply
        # it by replaying whole questions after that budget has been spent.
        max_attempts = 1
    for attempt in range(1, max_attempts + 1):
        try:
            t0 = time.perf_counter()
            correction = await run_multi_expert(
                problem=problem,
                answer=answer,
                student_id=student_id,
                registry=registry,
                reporter=reporter,
                language=language,
                task_id=task_id,
                multi_sample_n=multi_sample_n,
                aggregation_method=aggregation_method,
                grading_setup=grading_setup,
            )
            duration = (time.perf_counter() - t0) * 1000
            logger.info(
                f"Graded {student_id}/{problem.q_id} [{problem.type}] "
                f"score={correction.score}/{correction.max_score} "
                f"confidence={correction.confidence} in {duration:.0f}ms"
            )
            if (
                _is_retryable_full_failure(correction)
                and attempt < max_attempts
            ):
                delay = _retry_delay_seconds(attempt)
                logger.warning(
                    "Grading %s/%s failed transiently (single-expert blank "
                    "result); retrying question (attempt %d/%d) in %.1fs",
                    student_id, problem.q_id, attempt, max_attempts, delay,
                )
                await asyncio.sleep(delay)
                continue
            if reporter:
                await reporter.increment_completed()
            return _apply_low_confidence_policy(correction, grading_setup)
        except CheckpointWriteError:
            raise
        except AllExpertsFailed as e:
            if (
                e.dominant_kind in _RETRYABLE_ERROR_KINDS
                and attempt < max_attempts
            ):
                delay = _retry_delay_seconds(attempt)
                logger.warning(
                    "All experts failed transiently for %s/%s "
                    "(dominant_kind=%s); retrying question "
                    "(attempt %d/%d) in %.1fs",
                    student_id, problem.q_id, e.dominant_kind,
                    attempt, max_attempts, delay,
                )
                await asyncio.sleep(delay)
                continue
            # Every expert returned a blank/failed result. Produce a Correction
            # with policy-aware fallback feedback + synthesis_method that the frontend
            # can render distinctly. We deliberately do NOT splice the raw English
            # error text (e.g. "Quota exceeded for metric: …") into the comment —
            # teachers should see actionable guidance, not stack traces. The raw
            # per-expert reasons remain in `expert_results` for ops triage.
            logger.error(
                "All experts failed for grading item; dominant_kind=%s",
                e.dominant_kind,
            )
            # Retry priority is not a diagnosis shared by every expert or sample.
            mixed = len({failure.error_kind for failure in e.failures}) > 1
            feedback_kind = "mixed" if mixed else e.dominant_kind
            synthesis_method = "quota_exhausted" if feedback_kind == "quota_exhausted" else "all_failed"
            if feedback_kind == "parse_failed" and any(
                failure.provider_failure and failure.provider_failure.code == "grading_evidence_invalid"
                for failure in e.failures
            ):
                feedback_kind = "grading_evidence_invalid"
            comment = _grading_failure_feedback(feedback_kind, grading_setup)
            reasons = []
            for failure in e.failures:
                if not mixed and failure.programming_evidence and failure.error_kind == e.dominant_kind:
                    comment = failure.comment
                    reasons = [failure.programming_evidence.primary_reason]
                    break
            if reporter:
                await reporter.increment_completed()
            return _apply_low_confidence_policy(Correction(
                q_id=problem.q_id,
                type=problem.type,
                score=0.0,
                max_score=problem.max_score,
                confidence=0.0,
                comment=comment,
                steps=[],
                expert_results=e.failures,
                requires_human_review=bool(reasons), review_reasons=reasons,
                synthesis_method=synthesis_method,
            ), grading_setup)
        except Exception as e:
            from backend.skills.math_grading import _critical_failure
            if _critical_failure(e):
                # Both fan-in layers already propagate this marker. A storage
                # or lease failure must reach the run, not become an AI vote.
                raise CheckpointWriteError("grading_critical_failure") from e
            logger.error(
                "Error grading student/q_id; exception_type=%s",
                type(e).__name__,
            )
            # Return a zero-score Correction so the batch doesn't silently drop.
            # Keep the comment friendly — raw stack traces don't belong in a batch.
            return _apply_low_confidence_policy(Correction(
                q_id=problem.q_id,
                type=problem.type,
                score=0.0,
                max_score=problem.max_score,
                confidence=0.0,
                comment=_grading_failure_feedback("unknown", grading_setup),
                steps=[],
                synthesis_method="all_failed",
            ), grading_setup)


async def grade_batch(
    question_ids_by_student: dict[str, set[str]] | None = None,
    **kwargs,
) -> List[Dict[str, Any]]:
    """Freeze one rubric per question before any student or expert fan-out."""
    from backend.services.math_grading_context import math_plans_context, prepare_math_plans
    student_store, problem_store = kwargs["student_store"], kwargs["problem_store"]
    pending = {
        answer.get("q_id")
        for student in student_store.values() if student.get("stu_id")
        for answer in student.get("stu_ans", [])
        if (question_ids_by_student is None or
            answer.get("q_id") in question_ids_by_student.get(student["stu_id"], set()))
    }
    pending_store = {key: value for key, value in problem_store.items() if key in pending}
    if not pending_store:
        return await _grade_batch_frozen(question_ids_by_student, **kwargs)
    plans = await prepare_math_plans(
        pending_store, kwargs["registry"], grading_setup=kwargs.get("grading_setup"),
        reporter=kwargs.get("reporter"),
    )
    from contextlib import nullcontext
    from backend.domain.code_output import code_output_data
    from backend.models import is_programming_question_type
    from backend.services.programming_runs import prepare_pending, programming_run
    has_programming = any(is_programming_question_type(raw.get("type") if isinstance(raw, dict) else raw.type)
                          for raw in pending_store.values())
    uses_sandbox = has_programming or any(code_output_data(raw) for raw in pending_store.values())
    context = programming_run(kwargs["registry"], kwargs.get("grading_setup")) if uses_sandbox else nullcontext()
    with math_plans_context(plans), context as programming_state:
        if has_programming:
            await prepare_pending(programming_state, pending_store, student_store, question_ids_by_student, kwargs.get("reporter"))
        return await _grade_batch_frozen(question_ids_by_student, **kwargs)


async def _grade_batch_frozen(
    question_ids_by_student: dict[str, set[str]] | None = None,
    *,
    student_store: Dict[str, Dict[str, Any]],
    problem_store: Dict[str, Dict[str, Any]],
    registry: ExpertRegistry,
    reporter: Optional["ProgressReporter"] = None,
    language: str = "en",
    task_id: Optional[str] = None,
    multi_sample_n: Optional[int] = None,
    aggregation_method: Optional[str] = None,
    grading_setup: Optional[TaskGradingSetup] = None,
) -> List[Dict[str, Any]]:
    """
    Grade all students in student_store concurrently.
    Returns a list of per-student results.

    `task_id` flows down to each skill so KB retrieval can scope to the
    current task. Pass None for ad-hoc / legacy calls.

    `multi_sample_n` is a per-call override for `settings.multi_sample_n` (the
    number of independent samples drawn in single-provider mode). Threaded
    through grade_student → _grade_single_answer → run_multi_expert. None means
    "use the global setting". Ignored when ≥ 2 providers are configured.
    """
    if reporter:
        from backend.progress.grading_activity import GradingActivity
        checkpoints = current_checkpoints()
        reporter.grading_activity = GradingActivity(reporter,
            len(checkpoints.questions) * len(checkpoints.revisions) if checkpoints else sum(
            1 for sd in student_store.values() if sd.get("stu_id")
            for answer in sd.get("stu_ans", [])
            if answer.get("q_id") in problem_store and (question_ids_by_student is None
                or answer.get("q_id") in question_ids_by_student.get(sd["stu_id"], set()))
        ))
        if checkpoints:
            await checkpoints.seed_activity(reporter.grading_activity, registry, grading_setup)
        await reporter.set_phase("grading")
        await reporter.set_totals(
            students=len(student_store),
            questions=len(problem_store),
        )

    tasks = [
        grade_student(
            student_data=sd if question_ids_by_student is None else {
                **sd, "stu_ans": [answer for answer in sd.get("stu_ans", [])
                                  if answer.get("q_id") in question_ids_by_student.get(sd["stu_id"], set())],
            },
            problem_store={qid: problem for qid, problem in problem_store.items()
                           if question_ids_by_student is None or qid in question_ids_by_student.get(sd["stu_id"], set())},
            registry=registry,
            reporter=reporter,
            language=language,
            task_id=task_id,
            multi_sample_n=multi_sample_n,
            aggregation_method=aggregation_method,
            grading_setup=grading_setup,
        )
        for sd in student_store.values()
        if sd.get("stu_id") and (question_ids_by_student is None or question_ids_by_student.get(sd["stu_id"]))
    ]

    results = await gather_work(*tasks, return_exceptions=True)
    final: List[Dict[str, Any]] = []
    for r in results:
        if isinstance(r, (CheckpointWriteError, asyncio.CancelledError)):
            raise r
        if isinstance(r, Exception):
            logger.error(
                "Student grading task failed; exception_type=%s",
                type(r).__name__,
            )
            continue
        final.append(r)

    if reporter:
        await reporter.set_phase("done")

    return final
