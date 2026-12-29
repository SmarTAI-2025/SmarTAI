"""Lease-fenced, per-expert checkpoints; no provider calls during stop/review."""
from contextvars import ContextVar
import logging
import hashlib
import json
import time

from sqlalchemy import select
from sqlalchemy.exc import DataError, IntegrityError
from pydantic import ValidationError

from backend.llm.output_text import storable_json

from backend.db import grading_repository as repository
from backend.db.models import AssignmentQuestionRecord, GradeResultRecord, GradingRunEventRecord, GradingRunSubmissionRecord, ProviderConfigRecord
from backend.db.workflow_repository import GradingRunSetupRecord
from backend.domain.education import QuestionDTO
from backend.models import Correction, ExpertResult, ProblemInfo, TaskGradingSetup, is_programming_question_type
from backend.services.math_grading_context import (
    ENGINE_EVENT, MATH_GRADING_ENGINE_VERSION, PLAN_EVENT, expert_matches_plan,
    matching_math_plans, plans_from_snapshots, problem_from_question, uses_math_grading,
)

logger = logging.getLogger(__name__)
_current = ContextVar("grading_checkpoints", default=None)
EVENT = "grading_expert_checkpoint"
MATH_TRACE_EVENT = "grading_math_final_trace"


class CheckpointWriteError(RuntimeError):
    """A storage failure must not be mistaken for a model's grading failure."""


def current_checkpoints():
    return _current.get()


def checkpoint_key(item):
    return (item["student_id"], item["q_id"], item["provider_id"], item["sample_index"])


def _index_experts(items):
    """Normalize historical receipts individually so one bad row cannot block retry."""
    indexed = {}
    for item in items:
        try:
            key = checkpoint_key(item)
            indexed[key] = storable_json(item)
        except (KeyError, ValueError, TypeError):
            continue
    return indexed


def _successful_snapshot(item):
    from backend.agents.multi_expert import _is_successful_expert
    try:
        expert = ExpertResult.model_validate(item["result"])
    except (KeyError, TypeError, ValidationError):
        return False
    return _is_successful_expert(expert)


def saved_experts(run_id, *, events=None):
    """Include inherited successes so repeated stops retain the same paid work."""
    from backend.db import workflow_repository
    setup = workflow_repository.get_run_setup(run_id)
    if events is None:
        events = repository.list_events(run_id)
    manifest = (setup.input_manifest if setup else {}) or {}
    saved = _index_experts(manifest.get("reused_experts", []))
    saved.update(_index_experts(event["payload"] for event in events if event["message"] == EVENT))
    math_qids = {q["q_id"] for q in manifest.get("questions", []) if uses_math_grading(q.get("type", ""))}
    plans = plans_from_snapshots(manifest, events, for_grading=True)
    if manifest.get("questions") and all("assignment_id" in q for q in manifest["questions"]):
        plans = matching_math_plans(
            [QuestionDTO.model_validate(q) for q in manifest["questions"]], plans,
        )
    return [item for item in saved.values()
            if expert_matches_plan(item, math_qids, plans) and _successful_snapshot(item)]


def saved_math_plans(run_id, *, questions=None):
    from backend.db import workflow_repository

    setup = workflow_repository.get_run_setup(run_id)
    plans = plans_from_snapshots(
        (setup.input_manifest if setup else {}) or {}, repository.list_events(run_id), for_grading=True,
    )
    return matching_math_plans(questions, plans) if questions is not None else plans


def _review_question_fingerprint(question):
    """Teacher judgments survive model changes, not changes to the graded work."""
    from backend.services.math_rubric_plan import _question_input

    source = _question_input(question)
    payload = {
        "question_id": question.id,
        # Human decisions depend on source content, not the AI interpreter's
        # implementation version. Old AI remains fenced independently.
        "rubric_input": {key: value for key, value in source.items()
                         if key not in {"schema_version", "interpretation_version"}},
        "test_cases": question.test_cases,
        "solution_code": (question.source or {}).get("presentation", {}).get("solution_code"),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def matching_teacher_review(manifest, *, student_id, revision_id, question):
    for item in manifest.get("teacher_review_overrides", []):
        if (item.get("student_id") == student_id
                and item.get("submission_revision_id") == revision_id
                and item.get("question_id") == question.id
                and item.get("q_id") == question.q_id
                and item.get("question_fingerprint") == _review_question_fingerprint(question)):
            return item.get("teacher_review")
    return None


def teacher_review_snapshots(previous_manifest, results, *, questions, revision_ids):
    """Carry human overrides separately from version-fenced AI checkpoints."""
    current = {question.id: question for question in questions}
    snapshots = {}
    for item in previous_manifest.get("teacher_review_overrides", []):
        question = current.get(item.get("question_id"))
        if question is not None and item.get("submission_revision_id") in revision_ids:
            review = matching_teacher_review(previous_manifest, student_id=item.get("student_id"),
                revision_id=item["submission_revision_id"], question=question)
            if review:
                snapshots[(item["submission_revision_id"], question.id)] = item
    previous = {item["id"]: QuestionDTO.model_validate(item)
                for item in previous_manifest.get("questions", []) if "assignment_id" in item}
    for result in results:
        question, old_question = current.get(result.question_id), previous.get(result.question_id)
        if (not result.teacher_review or question is None or old_question is None
                or result.submission_revision_id not in revision_ids
                or _review_question_fingerprint(old_question) != _review_question_fingerprint(question)):
            continue
        snapshots[(result.submission_revision_id, question.id)] = {
            "student_id": result.student_id, "submission_revision_id": result.submission_revision_id,
            "question_id": question.id, "q_id": question.q_id,
            "question_fingerprint": _review_question_fingerprint(question),
            "teacher_review": result.teacher_review,
        }
    return list(snapshots.values())


class GradingCheckpoints:
    def __init__(self, *, run_id, worker_id, questions, frozen_revisions, prepared_questions_only=False):
        self.run_id, self.worker_id = run_id, worker_id
        self.questions = {q.q_id: q for q in questions}
        self.revisions = {student: revision.id for revision, student in frozen_revisions}
        from backend.db import workflow_repository
        setup = workflow_repository.get_run_setup(run_id)
        self.grading_setup = setup.setup if setup else None
        self.manifest = (setup.input_manifest if setup else {}) or {}
        self.prepared_questions_only = prepared_questions_only or bool(self.manifest.get("question_basis_frozen"))
        self.math_plan_locks = {}
        self.math_plans = saved_math_plans(run_id, questions=questions)
        math_qids = {q.q_id for q in questions if uses_math_grading(q.type)}
        self.saved = {checkpoint_key(item): item for item in saved_experts(run_id)
                      if expert_matches_plan(item, math_qids, self.math_plans)}

    def teacher_review_for(self, result):
        return matching_teacher_review(self.manifest, student_id=result.student_id,
            revision_id=result.submission_revision_id, question=self.questions[result.q_id])

    def math_plan_lock(self, q_id):
        # The leased worker freezes exactly one plan even if adapter entry
        # points prepare the same question concurrently in this run.
        import asyncio
        return self.math_plan_locks.setdefault(q_id, asyncio.Lock())

    def get_math_plan(self, problem):
        from backend.services.math_rubric_plan import math_rubric_fingerprint

        plan = self.math_plans.get(problem.q_id)
        if (plan is not None and plan.input_fingerprint == math_rubric_fingerprint(problem)
                and plan.max_score == problem.max_score):
            return plan.model_copy(deep=True)
        return None

    def save_math_plan(self, problem, plan):
        from backend.services.math_rubric_plan import math_rubric_fingerprint

        if (plan.input_fingerprint != math_rubric_fingerprint(problem)
                or plan.max_score != problem.max_score):
            raise CheckpointWriteError("math_plan_input_mismatch")
        if self.manifest.get("collection_task"):
            from backend.services.collection_basis import require_material
            require_material(self.manifest, "math_plan", problem.q_id, plan.model_dump(mode="json"))
        existing = self.math_plans.get(problem.q_id)
        if existing is not None:
            if existing.plan_id != plan.plan_id:
                raise CheckpointWriteError("math_plan_already_frozen")
            return
        try:
            repository.record_event(
                self.run_id, worker_id=self.worker_id, level="info", message=PLAN_EVENT,
                payload={"engine_version": MATH_GRADING_ENGINE_VERSION, "q_id": problem.q_id,
                         "plan": plan.model_dump(mode="json")},
            )
        except Exception as exc:
            raise CheckpointWriteError("math_plan_checkpoint_failed") from exc
        self.math_plans[problem.q_id] = plan.model_copy(deep=True)

    async def seed_activity(self, observer, registry, setup):
        """Count completed reused pairs without inventing a new model call/ETA."""
        if setup is None:
            return
        from backend.services.execution_control import provider_key
        from backend.progress.grading_activity import public_models
        providers = {key: registry.get(key) for key in setup.selected_provider_ids}
        sample_count = setup.multi_sample_n if len(providers) == 1 else 1
        completed_results = repository.list_results_for_run(self.run_id)
        # Completed results keep their original experts when a retry switches models.
        observer.configure([(provider, index) for provider in providers.values()
                            for index in range(sample_count)], completed_pairs=len(completed_results))
        inherited = {
            (row["submission_revision_id"], row["q_id"]) for row in self.manifest.get("reused_results", [])
        } if self.manifest.get("fresh_failed_retry") else set()
        completed_pairs = set()
        for result in completed_results:
            completed_pairs.add((result.student_id, result.q_id))
            if inherited and (result.submission_revision_id, result.q_id) in inherited:
                continue  # Historical model outcomes are not new request activity.
            for expert in result.ai_expert_results:
                provider = providers.get(expert.get("provider_id"))
                if provider is not None:
                    model = observer.models[provider_key(provider)]
                    model["total"] += 1
                    kind = expert.get("error_kind")
                    model["cancelled" if kind == "operation_cancelled" else "failed" if kind else "succeeded"] += 1
        from backend.agents.multi_expert import _is_successful_expert
        for item in self.saved.values():
            provider = providers.get(item["provider_id"])
            if (provider is not None and (item["student_id"], item["q_id"]) not in completed_pairs
                    and _is_successful_expert(ExpertResult.model_validate(item["result"]))):
                observer.models[provider_key(provider)]["succeeded"] += 1
        await observer.reporter.publish_grading_activity({
            "model_progress": public_models(list(observer.models.values()))})

    async def run(self, awaitable):
        token = _current.set(self)
        try:
            return await awaitable
        finally:
            _current.reset(token)

    def get(self, student_id, q_id, provider_id, sample_index):
        from backend.agents.multi_expert import _is_successful_expert
        item = self.saved.get((student_id, q_id, provider_id, sample_index))
        if item and not expert_matches_plan(
            item, {qid for qid, q in self.questions.items() if uses_math_grading(q.type)}, self.math_plans,
        ):
            return None
        result = ExpertResult.model_validate(item["result"]) if item else None
        return result if result is not None and _is_successful_expert(result) else None

    def save_expert(self, student_id, q_id, provider_id, sample_index, result):
        item = dict(student_id=student_id, q_id=q_id, provider_id=provider_id,
                    sample_index=sample_index, result=storable_json(result.model_dump(mode="python")))
        if uses_math_grading(self.questions[q_id].type):
            plan = self.math_plans.get(q_id)
            if plan is None:
                # Direct skill invocations use the same deterministic rubric
                # fallback. Freeze it too; never infer rules from the result.
                from backend.services.math_grading_context import get_math_plan
                from backend.services.math_rubric_plan import fallback_math_rubric_plan
                problem = problem_from_question(self.questions[q_id])
                plan = get_math_plan(problem) or fallback_math_rubric_plan(problem, grading_setup=self.grading_setup)
                self.save_math_plan(problem, plan)
            item.update(math_grading_engine_version=MATH_GRADING_ENGINE_VERSION, math_plan_id=plan.plan_id)
        try:
            repository.record_event(self.run_id, worker_id=self.worker_id, level="info",
                                    message=EVENT, payload=item)
        except Exception as exc:
            raise CheckpointWriteError("expert_checkpoint_failed") from exc
        self.saved[checkpoint_key(item)] = item

    def save_correction(self, student_id, correction):
        from backend.services.grading_adapter import correction_to_result
        from backend.skills.math_grading import read_math_trace

        result = correction_to_result(run_id=self.run_id,
            revision_id=self.revisions[student_id], question=self.questions[correction.q_id],
            student_id=student_id, correction=correction)
        traces = [
            {"provider_id": expert.provider_id, "provider": expert.provider,
             "math_plan_id": trace.get("plan_id"), "trace": trace}
            for expert in correction.expert_results
            if (trace := read_math_trace(expert)) is not None
        ]
        try:
            checkpoint_event = None
            if traces:
                # Expert checkpoints precede arbitration. Final evidence and
                # its reviewed score must become visible in one transaction.
                checkpoint_event = (
                    MATH_TRACE_EVENT,
                    {"math_grading_engine_version": MATH_GRADING_ENGINE_VERSION,
                     "student_id": student_id, "q_id": correction.q_id,
                     "score": correction.score, "synthesis_method": correction.synthesis_method,
                     "experts": traces},
                )
            repository.upsert_result(self.run_id, worker_id=self.worker_id, grade_result=result,
                                     inherited_review=self.teacher_review_for(result),
                                     checkpoint_event=checkpoint_event)
        except Exception as exc:
            raise CheckpointWriteError("question_checkpoint_failed") from exc


def persist_paused_results(session, run, *, only_saved=False, deadline_at=None):
    """Build review rows from durable checkpoints under the run lock.

    A stop or manual handoff also needs rows for ungraded pairs. A generic
    failure only materializes saved work for the teacher's progress view.
    """
    from backend.agents.multi_expert import (
        _expert_to_correction, _is_successful_expert, _project_programming_result, _weighted_average_fallback,
    )
    from backend.services.grading_adapter import correction_to_result
    from backend.services.programming_partial_review import apply_partial_review, review_inputs
    from backend.services.programming_runs import AUXILIARY, auxiliary_for_handoff

    auxiliary = None
    if deadline_at is not None:
        from backend.db.session import bound_database_wait
        bound_database_wait(session, deadline_at - time.time())
    failed = run.status in {"failed", "partial_failed"}
    setup = session.get(GradingRunSetupRecord, run.id)
    if setup is None:
        return
    manifest = setup.input_manifest or {}
    config = TaskGradingSetup.model_validate(setup.setup)
    saved = _index_experts(manifest.get("reused_experts", []))
    events = list(session.scalars(select(GradingRunEventRecord).where(
        GradingRunEventRecord.grading_run_id == run.id,
        GradingRunEventRecord.message.in_((EVENT, ENGINE_EVENT, PLAN_EVENT, AUXILIARY)),
    ).order_by(GradingRunEventRecord.sequence)))
    saved.update(_index_experts(event.payload for event in events if event.message == EVENT))
    plans = plans_from_snapshots(manifest, [
        {"message": event.message, "payload": event.payload} for event in events
    ], for_grading=True)
    math_qids = {q["q_id"] for q in manifest.get("questions", []) if uses_math_grading(q.get("type", ""))}
    saved = {key: item for key, item in saved.items() if expert_matches_plan(item, math_qids, plans)}
    existing = {(row.submission_revision_id, row.question_id) for row in session.scalars(
        select(GradeResultRecord).where(GradeResultRecord.grading_run_id == run.id))}
    # A queued retry can be stopped before the worker imports its completed rows.
    # Validated results were checked against the prior run before they were frozen.
    validated_inherited = manifest.get("reused_results_validated", False)
    inherited = {(item["submission_revision_id"], item["question_id"]): item
                 for item in manifest.get("reused_results", [])
                 if validated_inherited or item.get("q_id") not in math_qids or item.get("q_id") in plans}
    if only_saved and not (saved or inherited or manifest.get("teacher_review_overrides")):
        return
    samples = [(provider, index) for provider in config.selected_provider_ids
               for index in (range(1, config.multi_sample_n + 1)
                   if len(config.selected_provider_ids) == 1 and config.multi_sample_n > 1 else [0])]
    labels = {provider_id: display_name or model for provider_id, display_name, model in session.execute(
        select(ProviderConfigRecord.id, ProviderConfigRecord.display_name, ProviderConfigRecord.model).where(
            ProviderConfigRecord.owner_id == run.teacher_id,
            ProviderConfigRecord.id.in_(config.selected_provider_ids),
        ))}
    now = time.time()

    def restore(frozen, raw):
        nonlocal auxiliary
        if "assignment_id" in raw:
            question = QuestionDTO.model_validate(raw)
        else:
            # Old manifests froze ids/versions. Stopping remains possible,
            # but never fabricate a result from a changed question.
            from backend.db.assignment_repository import _question_to_dto
            record = session.get(AssignmentQuestionRecord, raw.get("id"))
            if record is None or record.assignment_id != run.assignment_id or record.version != raw.get("version"):
                return
            question = _question_to_dto(record)
        pair = (frozen.submission_revision_id, question.id)
        if pair in existing:
            return
        question_plans = matching_math_plans([question], plans)
        experts = []
        for provider, index in samples:
            item = saved.get((frozen.student_id, question.q_id, provider, index))
            if item and not expert_matches_plan(
                item, {question.q_id} if uses_math_grading(question.type) else set(), question_plans,
            ):
                item = None
            experts.append(ExpertResult.model_validate(item["result"]) if item else ExpertResult(
                provider=labels.get(provider, provider) + (f"#sample{index}" if index else ""), provider_id=provider,
                score=0, max_score=question.max_score, confidence=0,
                comment="尚未完成批改", error_kind="not_completed" if failed else "operation_cancelled"))
        successes = [item for item in experts if _is_successful_expert(item)]
        preserved = inherited.get(pair)
        if not validated_inherited and uses_math_grading(question.type) and question.q_id not in question_plans:
            preserved = None
        review = (preserved or {}).get("teacher_review") or matching_teacher_review(
            manifest, student_id=frozen.student_id, revision_id=frozen.submission_revision_id,
            question=question)
        if only_saved and not (successes or preserved or review):
            return
        if successes:
            problem = ProblemInfo(q_id=question.q_id, number=question.number, type=question.type,
                                  stem=question.stem, criterion=question.criterion, max_score=question.max_score)
            correction = _weighted_average_fallback(problem, successes, grading_setup=config)
            if len(successes) == 1:
                correction = _expert_to_correction(question.q_id, question.type, successes[0],
                    synthesis_method="degraded_to_single" if len(samples) > 1 else "single")
        else:
            correction = Correction(q_id=question.q_id, type=question.type, score=0,
                max_score=question.max_score, confidence=0,
                comment="尚未完成批改" if failed else "已暂停，尚未批改", steps=[],
                synthesis_method="all_failed" if failed else "paused")
        correction.expert_results = experts
        if successes and is_programming_question_type(question.type):
            correction = _project_programming_result(correction, config.feedback_language)
            inputs = review_inputs(correction, frozen.student_id)
            if inputs:
                if auxiliary is None:
                    auxiliary = auxiliary_for_handoff(run, manifest, events)
                apply_partial_review(correction, inputs, auxiliary.get(inputs[0]), config.feedback_language)
        correction.requires_human_review = True
        correction.review_reasons = list(dict.fromkeys([*correction.review_reasons,
            "grading_incomplete" if failed else "grading_paused",
            *(["partial_experts"] if successes and len(successes) < len(experts) else [])]))
        result = correction_to_result(run_id=run.id, revision_id=frozen.submission_revision_id,
            question=question, student_id=frozen.student_id, correction=correction)
        if preserved:
            from backend.domain.education import GradeResultDTO
            result = GradeResultDTO.model_validate(preserved)
        record = GradeResultRecord(id=repository._new_result_id(), grading_run_id=run.id,
            submission_revision_id=frozen.submission_revision_id, question_id=question.id,
            student_id=frozen.student_id, q_id=question.q_id,
            ai_score=result.ai_score, ai_max_score=result.ai_max_score, ai_comment=result.ai_comment,
            ai_steps=result.ai_steps, ai_confidence=result.ai_confidence,
            ai_expert_results=result.ai_expert_results, ai_synthesis_method=result.ai_synthesis_method,
            requires_review=result.requires_review, review_reasons=result.review_reasons,
            initial_requires_review=result.initial_requires_review,
            initial_review_reasons=result.initial_review_reasons, result_status=result.result_status,
            created_at=now, updated_at=now)
        session.add(record)
        if review:
            from backend.db.models import TeacherReviewRecord
            repository._apply_teacher_review_state(record, review["new_score"], review.get("confirmed"))
            session.add(TeacherReviewRecord(id=repository._new_review_id(), grade_result_id=record.id,
                teacher_id=run.teacher_id, previous_score=result.ai_score, previous_comment=result.ai_comment,
                new_score=review["new_score"], new_comment=review.get("new_comment", ""),
                comment=review.get("new_comment", ""), confirmed=bool(review.get("confirmed")),
                review_sequence=1, created_at=now))

    for frozen in session.scalars(select(GradingRunSubmissionRecord).where(
        GradingRunSubmissionRecord.grading_run_id == run.id)):
        for raw in manifest.get("questions", []):
            if deadline_at is not None and time.time() >= deadline_at:
                return  # The remaining receipts can still be restored on explicit retry.
            if (frozen.submission_revision_id, raw.get("id")) in existing:
                continue
            try:
                with session.begin_nested():
                    restore(frozen, raw)
            except (DataError, IntegrityError, ValidationError, KeyError, TypeError, ValueError) as exc:
                logger.warning("Skipped incompatible grading receipt; run=%s type=%s",
                               run.id, type(exc).__name__)
