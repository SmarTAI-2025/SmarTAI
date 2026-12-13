"""Stop between samples, resume across workers, and hand unfinished work to review."""
import asyncio
from types import SimpleNamespace

import pytest

from backend.db import grading_repository as grades, workflow_repository as workflows
from backend.db import submission_repository
from backend.domain.errors import VersionConflict, ResultNotReleasable
from backend.models import ExpertResult, ProblemInfo, StudentAnswerInfo, TaskGradingSetup
from backend.services import grading_runs, task_facade
from backend.services.grading_checkpoints import GradingCheckpoints, CheckpointWriteError
from backend.services.task_execution import stop_task_run, continue_manual_grading
from backend.tests.test_postgres_integration import pg_database  # noqa: F401
from backend.tests.test_task_grading_retry import case, start  # noqa: F401


@pytest.fixture(autouse=True)
def migrated_postgres_when_selected(request):
    import os
    if os.environ.get("SMARTAI_TEST_POSTGRES_URL") == os.environ["SMARTAI_DATABASE_URL"]:
        request.getfixturevalue("pg_database")


def prepare(case, run_id, worker="checkpoint-test"):
    grades.claim_lease(run_id, worker_id=worker, lease_seconds=120)
    setup = workflows.get_run_setup(run_id)
    questions = grading_runs._questions_for_run(assignment_id=case[0], frozen_setup=setup)
    frozen = grades.list_frozen_submissions(run_id)
    revisions = [(submission_repository.get_revision(revision_id=row.id, actor_id=case[1]), row.student_id)
                 for row in frozen]
    return GradingCheckpoints(run_id=run_id, worker_id=worker, questions=questions,
                             frozen_revisions=revisions), questions, revisions, setup


def stop(case, run_id):
    return stop_task_run(task_id=case[0], owner_id=case[1], job_id=run_id,
        expected_revision=workflows.get_live_workflow(case[0], owner_id=case[1]).workflow_revision)


@pytest.mark.parametrize(("previous_provider", "succeeded", "total"), [("original", 1, 2), ("other", 0, 1)])
def test_retry_model_progress_counts_only_its_own_work(case, monkeypatch, previous_provider, succeeded, total):
    from backend.progress.grading_activity import GradingActivity
    from backend.progress.tracker import ProgressReporter

    run_id = start(case, "progress-denominator")["job_id"]
    checkpoints, _, revisions, setup = prepare(case, run_id)
    config = TaskGradingSetup.model_validate(setup.setup)
    provider_id = config.selected_provider_ids[0]
    provider = SimpleNamespace(provider_id=provider_id)
    registry = SimpleNamespace(get=lambda key: provider)
    completed = SimpleNamespace(student_id=revisions[0][1], q_id="q1", ai_expert_results=[
        {"provider_id": provider_id if previous_provider == "original" else "previous-model"},
    ])
    monkeypatch.setattr(grades, "list_results_for_run", lambda _: [completed])
    activity = GradingActivity(ProgressReporter(run_id, 1, 2), 2)

    asyncio.run(checkpoints.seed_activity(activity, registry, config))

    model, = activity.models.values()
    assert (model["succeeded"], model["total"]) == (succeeded, total)


@pytest.mark.parametrize("programming", [False, True])
def test_failed_progress_only_counts_required_review_results(case, monkeypatch, programming):
    from backend.tests.test_task_grading_retry import finish
    from backend.db.models import GradingRunRecord
    from backend.db.session import session_scope
    from copy import deepcopy
    run_id = start(case, "required-only-diagnostics")["job_id"]
    finish(case, run_id, monkeypatch)
    original = grades.list_results_for_run(run_id, include_missing=True)
    red = next(row for row in original if row.effective_score is None)
    advisory = deepcopy(next(row for row in original if row.effective_score is not None))
    advisory.requires_review = True
    advisory.review_reasons = ["low_confidence", "math_alternative_method", "partial_experts"]
    rows = [advisory] * 30 + [red] * 25
    if programming:
        red.effective_score = red.ai_score = 8
        red.ai_synthesis_method = "single"
        red.review_reasons = ["programming_code_review_only"]
        red.ai_expert_results = []
    monkeypatch.setattr(grades, "list_results_for_run", lambda *args, **kwargs: rows)
    with session_scope() as session:
        session.get(GradingRunRecord, run_id).status = "partial_failed"
    progress = task_facade._grading_progress(run_id, case[1])
    assert progress["grading_review_summary"] == {"affected": 25, "missing_scores": 0 if programming else 25}
    assert len(progress["grading_review"]) == 20
    assert all(row["q_id"] == red.q_id for row in progress["grading_review"])



def test_failed_progress_uses_current_student_presentation_without_changing_result(case, monkeypatch):
    from backend.tests.test_task_grading_retry import finish
    run_id = start(case, "displayed-diagnostics")["job_id"]
    finish(case, run_id, monkeypatch)
    failed = next(row for row in grades.list_results_for_run(run_id) if row.effective_score is None)
    internal_id = failed.student_id
    for display_id, name in [("S2026001", "示例学生"), ("S2026002", "校正姓名")]:
        workflows.upsert_student_presentation(assignment_id=case[0], student_id=internal_id,
            display_student_id=display_id, display_name=name, identity_status="matched")
        task = task_facade.get_task(task_id=case[0], owner_id=case[1])
        progress = task_facade._grading_progress(run_id, case[1])
        row = progress["grading_review"][0]
        assert row["student_id"] == display_id
        assert task["student_data"][row["student_id"]]["stu_name"] == name
        assert progress["grading_review_summary"] == {"affected": 1, "missing_scores": 1}
    assert all(row.student_id == internal_id for row in grades.list_results_for_run(run_id))


def retry(case, key):
    return task_facade.start_task_grading(task_id=case[0], owner_id=case[1], request_id=key,
        expected_workflow_revision=workflows.get_live_workflow(case[0], owner_id=case[1]).workflow_revision,
        retry_scope="failed_only")["job_id"]


def test_progress_reads_one_snapshot_without_materializing_final_traces(case, monkeypatch):
    from backend.domain.errors import NotFound
    run_id = start(case, "progress-memory")["job_id"]
    checkpoints, _, revisions, setup = prepare(case, run_id)
    checkpoints.save_expert(revisions[0][1], "q1", setup.setup["selected_provider_ids"][0], 0,
        ExpertResult(provider="model", score=8, max_score=10, confidence=.9, comment="Saved"))
    trace = {"private_evidence": "synthetic" * 10000}
    grades.record_event(run_id, level="info", message="grading_math_final_trace", payload=trace)
    original = grades.list_events
    full = original(run_id, actor_id=case[1])
    projected = original(run_id, actor_id=case[1], omit_payloads=("grading_math_final_trace",))
    assert full[-1]["payload"] == trace and projected[-1]["payload"] == {}
    assert projected[:-1] == full[:-1]
    assert projected[-1]["sequence"] == full[-1]["sequence"]
    assert original(run_id, after_sequence=full[-2]["sequence"], limit=1,
        omit_payloads=("grading_math_final_trace",)) == [projected[-1]]
    with pytest.raises(NotFound):
        original(run_id, actor_id="other-owner", omit_payloads=("grading_math_final_trace",))
    calls = []
    def counted(*args, **kwargs):
        calls.append(kwargs)
        return original(*args, **kwargs)
    monkeypatch.setattr(grades, "list_events", counted)
    progress = task_facade._grading_progress(run_id, case[1])
    assert progress["saved_units"] == progress["fully_saved_units"] == 1
    assert progress["activity_cursor"] == full[-1]["sequence"]
    assert len(calls) == 1 and calls[0]["actor_id"] == case[1]
    # The expanded activity feed must use the same SQL payload omission, without
    # skipping the trace's sequence or changing the next-page cursor.
    calls.clear()
    history = task_facade.grading_activity_history(task_id=case[0], owner_id=case[1],
        run_id=run_id, after=full[-2]["sequence"], limit=1)
    assert history == {"run_id": run_id, "events": [], "cursor": full[-1]["sequence"], "has_more": False}
    assert calls[0].get("omit_payloads") == (
        "grading_math_final_trace", "grading_expert_checkpoint", "grading_math_rubric_plan")


@pytest.mark.parametrize("multi_sample", [False, True])
def test_progress_counts_complete_initial_sets_not_independent_model_totals(case, multi_sample):
    from backend.db.provider_repository import upsert_provider_config
    from backend.models import ProviderConfig, Correction
    flow = workflows.get_live_workflow(case[0], owner_id=case[1])
    first = flow.grading_setup["selected_provider_ids"][0]
    config = {**flow.grading_setup, "aggregation_method": "weighted_average"}
    if multi_sample:
        config["multi_sample_n"] = 2
        slots = [(first, 1), (first, 2)]
    else:
        second = upsert_provider_config(case[1], ProviderConfig(provider_type="openai",
            api_key="synthetic-key", model="second-model", base_url="https://api.openai.com/v1"),
            master_key="test-suite-provider-master-key-0123456789abcdef").id
        config["selected_provider_ids"] = [first, second]
        slots = [(first, 0), (second, 0)]
    workflows.update_workflow(case[0], owner_id=case[1], grading_setup=config)
    run_id = start(case, "progress-initial-sets")["job_id"]
    checkpoints, _, revisions, _ = prepare(case, run_id)
    student = revisions[0][1]
    def save(qid, slot, error=None):
        provider, index = slot
        checkpoints.save_expert(student, qid, provider, index, ExpertResult(
            provider=provider, provider_id=provider, score=0, max_score=10,
            confidence=0, comment="Valid zero unless explicitly failed", error_kind=error))
    save("q1", slots[0])
    save("q2", slots[1])
    assert task_facade._grading_progress(run_id, case[1])["fully_saved_units"] == 0
    save("q1", slots[1])
    save("q2", slots[0], "transient_llm")
    progress = task_facade._grading_progress(run_id, case[1])
    assert (progress["saved_units"], progress["fully_saved_units"], progress["pending_finalization_units"]) == (2, 1, 1)
    stop(case, run_id)
    assert task_facade._grading_progress(run_id, case[1])["pending_finalization_units"] == 1
    resumed = retry(case, "progress-initial-resume")
    restored, _, _, _ = prepare(case, resumed, "resumed-progress-worker")
    assert task_facade._grading_progress(resumed, case[1])["fully_saved_units"] == 1
    restored.save_correction(student, Correction(q_id="q1", type="concept", score=0,
        max_score=10, confidence=.9, comment="Finalized", steps=[], synthesis_method="weighted_average"))
    assert task_facade._grading_progress(resumed, case[1])["pending_finalization_units"] == 0


@pytest.mark.parametrize("all_votes_saved", [False, True])
def test_restart_recovers_saved_expert_without_replaying_and_retry_reuses_it(case, monkeypatch, all_votes_saved):
    import time

    from backend.db.models import GradingRunRecord
    from backend.db.session import session_scope
    from backend.services import grading_adapter
    from backend.agents import multi_expert

    run_id = start(case, "expert-saved-before-restart")["job_id"]
    checkpoints, _, revisions, setup = prepare(case, run_id, "dead-worker")
    student_id = revisions[0][1]
    provider_id = setup.setup["selected_provider_ids"][0]
    checkpoints.save_expert(student_id, "q1", provider_id, 0, ExpertResult(
        provider="Saved model", provider_id=provider_id, score=0,
        max_score=10, confidence=.9, comment="Valid zero",
    ))
    if all_votes_saved:
        checkpoints.save_expert(student_id, "q2", provider_id, 0, ExpertResult(
            provider="Saved model", provider_id=provider_id, score=8,
            max_score=10, confidence=.9, comment="Awaiting finalization",
        ))
    with session_scope() as session:
        session.get(GradingRunRecord, run_id).lease_expiry = time.time() - 1

    def forbidden(*_args, **_kwargs):
        pytest.fail("interrupt recovery must not call a model")

    with monkeypatch.context() as recovery:
        recovery.setattr(grading_adapter, "run_grading", forbidden)
        asyncio.run(grading_runs.process_run(run_id=run_id, worker_id="replacement"))
        asyncio.run(grading_runs.process_run(run_id=run_id, worker_id="duplicate-replacement"))
    assert sum(event["message"] == "run_interrupted" for event in grades.list_events(run_id)) == 1

    with pytest.raises(CheckpointWriteError):
        checkpoints.save_expert(student_id, "q2", provider_id, 0, ExpertResult(
            provider="Saved model", score=8, max_score=10, confidence=.9, comment="Late call",
        ))
    run = grades.get_run(run_id)
    assert run.status == "failed" and run.error_message == "grading_execution_interrupted"
    rows = {row.q_id: row for row in grades.list_results_for_run(run_id)}
    assert rows["q1"].effective_score == 0
    assert "grading_incomplete" in rows["q1"].initial_review_reasons
    assert rows["q2"].effective_score == (8 if all_votes_saved else None)
    progress = task_facade._grading_progress(run_id, case[1])
    assert progress["grading_review_summary"]["missing_scores"] == (0 if all_votes_saved else 1)
    assert progress["pending_finalization_units"] == (2 if all_votes_saved else 1)

    retry_id = retry(case, "explicit-retry-after-restart")
    assert retry_id != run_id
    manifest = workflows.get_run_setup(retry_id).input_manifest
    assert manifest["reused_results"] == []
    assert manifest["reused_experts"] == []
    calls = []
    class Skill:
        name = "test-skill"
        def __init__(self, *args, **kwargs):
            pass
        async def grade(self, problem, answer, student_id):
            calls.append(problem.q_id)
            return ExpertResult(provider="model", provider_id=provider_id, score=8,
                max_score=10, confidence=.9, comment="Recovered")
    provider = SimpleNamespace(provider_id=provider_id, model="model")
    registry = grading_runs._registry_for(case[1])
    registry.list_available = lambda: [provider]
    registry.get = lambda _id: provider
    monkeypatch.setattr(grading_runs, "_registry_for", lambda _owner: registry)
    monkeypatch.setattr(multi_expert, "get_skill_for_type", lambda _type: Skill)
    asyncio.run(grading_runs.process_run(run_id=retry_id, worker_id="retry-worker"))
    assert sorted(calls) == ["q1", "q2"]
    rows = grades.list_results_for_run(retry_id)
    assert {row.q_id: row.effective_score for row in rows} == {"q1": 8, "q2": 8}
    assert all("grading_incomplete" not in row.initial_review_reasons for row in rows)


def test_failed_run_exposes_saved_vote_before_teacher_retries(case):
    run_id = start(case, "failure-after-paid-vote")["job_id"]
    checkpoints, _, revisions, setup = prepare(case, run_id)
    provider = setup.setup["selected_provider_ids"][0]
    checkpoints.save_expert(revisions[0][1], "q1", provider, 0, ExpertResult(
        provider=provider, provider_id=provider, score=0, max_score=10,
        confidence=.9, comment="Valid zero before the grading deadline",
    ))
    grades.mark_failed(run_id, worker_id="checkpoint-test", error_message="grading_wall_time_limit_reached")

    rows = {row.q_id: row for row in grades.list_results_for_run(run_id, include_missing=True)}
    assert rows["q1"].effective_score == 0
    assert rows["q1"].ai_comment == "Valid zero before the grading deadline"
    assert "grading_incomplete" in rows["q1"].initial_review_reasons
    assert rows["q2"].effective_score is None
    assert task_facade._grading_progress(run_id, case[1])["grading_review_summary"]["missing_scores"] == 1

    retry_id = retry(case, "retry-after-deadline")
    manifest = workflows.get_run_setup(retry_id).input_manifest
    assert manifest["reused_results"] == []
    assert manifest["reused_experts"] == []


def test_stop_and_switch_grading_model_keeps_finalized_scores(case, monkeypatch):
    from backend.db.provider_repository import upsert_provider_config
    from backend.models import Correction, ProviderConfig
    from backend.tests.test_task_grading_retry import REAL_REGISTRY_FOR, finish

    task_id, owner = case
    master_key = "test-suite-provider-master-key-0123456789abcdef"
    monkeypatch.setattr(grading_runs.settings, "provider_encryption_key", master_key)
    monkeypatch.setattr(grading_runs, "_registry_for", REAL_REGISTRY_FOR)
    replacement = upsert_provider_config(owner, ProviderConfig(
        provider_type="openai", api_key="synthetic-key", model="replacement",
        base_url="https://api.openai.com/v1",
    ), master_key=master_key).id

    run_id = start(case, "before-stop")["job_id"]
    checkpoints, _, revisions, setup = prepare(case, run_id)
    student_id = revisions[0][1]
    original = setup.setup["primary_provider_id"]
    checkpoints.save_expert(student_id, "q1", original, 0, ExpertResult(
        provider="original-model", provider_id=original, score=7, max_score=10,
        confidence=.95, comment="Original expert explanation", steps=[],
    ))
    checkpoints.save_correction(student_id, Correction(
        q_id="q1", type="concept", score=7, max_score=10,
        confidence=.95, synthesis_method="single", comment="Completed before stopping", steps=[],
    ))
    assert stop(case, run_id)["status"] == "stopped"
    paused = task_facade.get_task(task_id=task_id, owner_id=owner)
    assert paused["status"] == "grading_paused"
    stored = {row.q_id: row for row in grades.list_results_for_run(run_id)}
    assert stored["q1"].effective_score == 7 and stored["q2"].effective_score is None
    resumed = task_facade.start_task_grading(task_id=task_id, owner_id=owner,
        expected_workflow_revision=paused["workflow_revision"], request_id="continue-with-replacement",
        retry_scope="failed_only", retry_provider_id=replacement)["job_id"]
    call = finish(case, resumed, monkeypatch, failed=(), score=9)
    assert [config["provider_id"] for config in call["registry"].list_configs()] == [replacement]
    assert call["question_ids_by_student"] == {student_id: {"q2"}}
    projected = task_facade.task_results(task_id=task_id, owner_id=owner)
    rows = {row["q_id"]: row for row in projected["results"][0]["corrections"]}
    assert rows["q1"]["score"] == 7 and rows["q1"]["comment"] == "Completed before stopping"
    assert rows["q1"]["primary_provider_id"] == setup.setup["primary_provider_id"]
    assert rows["q2"]["score"] == 9


def test_stop_preserves_each_sample_and_resume_only_calls_missing_samples(case, monkeypatch):
    flow = workflows.get_live_workflow(case[0], owner_id=case[1])
    config = {**flow.grading_setup, "multi_sample_n": 3, "aggregation_method": "weighted_average"}
    workflows.update_workflow(case[0], owner_id=case[1], grading_setup=config)
    run_id = start(case, "sample-start")["job_id"]
    checkpoints, questions, revisions, _ = prepare(case, run_id)
    provider_id = config["selected_provider_ids"][0]
    student_id = revisions[0][1]
    expert = ExpertResult(provider="model#sample1", provider_id=provider_id, score=8,
                          max_score=10, confidence=.9, comment="Completed sample", steps=[])
    checkpoints.save_expert(student_id, "q1", provider_id, 1, expert)
    checkpoints.save_expert(student_id, "q1", provider_id, 2, expert.model_copy(update={
        "error_kind": "transient_llm", "score": 0, "comment": "Network timeout"}))
    stop(case, run_id)
    rows = {row.q_id: row for row in grades.list_results_for_run(run_id)}
    assert rows["q1"].ai_score == 8
    assert rows["q1"].ai_synthesis_method == "degraded_to_single"
    assert [e["error_kind"] for e in rows["q1"].ai_expert_results] == [None, "transient_llm", "operation_cancelled"]
    assert rows["q2"].ai_score is None
    assert task_facade._grading_progress(run_id, case[1])["saved_units"] == 1
    with pytest.raises(CheckpointWriteError):
        checkpoints.save_expert(student_id, "q2", provider_id, 1, expert)
    resumed = retry(case, "sample-resume")
    resumed_checkpoints, _, _, _ = prepare(case, resumed, "second-worker")
    # Stopping the new worker before any new model response must keep inherited work.
    stop(case, resumed)
    paused = next(row for row in grades.list_results_for_run(resumed) if row.q_id == "q1")
    assert [e["error_kind"] for e in paused.ai_expert_results] == [None, "operation_cancelled", "operation_cancelled"]
    third = retry(case, "sample-resume-again")
    third_checkpoints, _, _, _ = prepare(case, third, "third-worker")
    provider = SimpleNamespace(provider_id=provider_id, model="model")
    registry = SimpleNamespace(list_available=lambda: [provider], get=lambda key: provider)
    calls = []
    class Skill:
        name = "checkpoint-test"
        def __init__(self, *args, **kwargs):
            pass
        async def grade(self, problem, answer, student_id):
            calls.append(problem.q_id)
            return expert.model_copy(update={"provider": "model", "score": 10})
    from backend.agents import multi_expert, grading_agent
    monkeypatch.setattr(multi_expert, "get_skill_for_type", lambda _type: Skill)
    question = questions[0]
    from backend.progress.tracker import ProgressReporter
    from backend.progress.grading_activity import GradingActivity
    from backend.services.execution_control import provider_key
    reporter = ProgressReporter(third, 1, 2)
    reporter.grading_activity = GradingActivity(reporter, 2)
    asyncio.run(third_checkpoints.seed_activity(reporter.grading_activity, registry, TaskGradingSetup.model_validate(config)))
    model = reporter.grading_activity.models[provider_key(provider)]
    assert model["succeeded"] == 1 and model["completion_times"] == []
    result = asyncio.run(third_checkpoints.run(grading_agent._grade_and_save_answer(
        problem=ProblemInfo(q_id="q1", number="1", type=question.type, stem=question.stem,
                            criterion=question.criterion, max_score=10),
        answer=StudentAnswerInfo(q_id="q1", number="1", type=question.type, content="answer"),
        student_id=student_id, registry=registry, multi_sample_n=3, reporter=reporter,
        aggregation_method="weighted_average", grading_setup=TaskGradingSetup.model_validate(config))))
    assert calls == ["q1", "q1"]  # Successful sample 1 is never sent again.
    assert model["succeeded"] == 3 and len(model["completion_times"]) == 2
    assert result.synthesis_method == "multi_sample"
    assert len(grades.list_results_for_run(third)) == 1  # Saved before batch completion.
    stop(case, third)
    assert len(grades.list_results_for_run(third)) == 2


def test_manual_handoff_requires_only_missing_score_to_be_filled_and_confirmed(case):
    run_id = start(case, "manual-start")["job_id"]
    checkpoints, _, revisions, setup = prepare(case, run_id)
    student = revisions[0][1]
    provider = setup.setup["selected_provider_ids"][0]
    checkpoints.save_expert(student, "q1", provider, 0,
        ExpertResult(provider=provider, provider_id=provider, score=8, confidence=.9, comment="Saved"))
    stop(case, run_id)
    revision = workflows.get_live_workflow(case[0], owner_id=case[1]).workflow_revision
    with pytest.raises(VersionConflict):
        continue_manual_grading(task_id=case[0], owner_id=case[1], job_id=run_id, expected_revision=revision - 1)
    continue_manual_grading(task_id=case[0], owner_id=case[1], job_id=run_id, expected_revision=revision)
    assert task_facade.finalization(task_id=case[0], owner_id=case[1])["remaining_review_count"] == 1
    assert len(task_facade.task_results(task_id=case[0], owner_id=case[1])["results"][0]["corrections"]) == 2
    rows = sorted(grades.list_results_for_run(run_id), key=lambda row: row.q_id, reverse=True)
    with pytest.raises(ResultNotReleasable, match="unresolved_failures"):
        grades.release(run_id, teacher_id=case[1])
    missing = next(row for row in rows if row.q_id == "q2")
    grades.add_teacher_review(missing.id, teacher_id=case[1], new_score=8,
                              new_comment="Manually checked", confirm=True)
    grades.release(run_id, teacher_id=case[1])
    finalization = task_facade.finalization(task_id=case[0], owner_id=case[1])
    assert finalization["ready_for_confirmation"]
    assert finalization["required_review_count"] == finalization["confirmed_required_count"] == 1


@pytest.mark.parametrize("status", ["cancelled", "failed", "partial_failed"])
@pytest.mark.parametrize("sample_count", [1, 3])
def test_handoff_recovers_expert_checkpoint_before_question_aggregation(case, status, sample_count):
    from backend.db.models import GradingRunRecord
    from backend.db.session import session_scope
    flow = workflows.get_live_workflow(case[0], owner_id=case[1])
    workflows.update_workflow(case[0], owner_id=case[1], grading_setup={**flow.grading_setup,
        "multi_sample_n": sample_count, "aggregation_method": "weighted_average"})
    run_id = start(case, "expert-before-aggregate")["job_id"]
    checkpoints, _, revisions, setup = prepare(case, run_id)
    provider = setup.setup["selected_provider_ids"][0]
    checkpoints.save_expert(revisions[0][1], "q1", provider, 1 if sample_count > 1 else 0,
        ExpertResult(provider=provider, provider_id=provider, score=0, confidence=.9,
            comment="Valid zero score, already completed", steps=[]))
    assert grades.list_results_for_run(run_id) == []
    # Terminate without the stop-time aggregation: handoff itself must recover.
    with session_scope() as session:
        run = session.get(GradingRunRecord, run_id)
        run.status, run.lease_owner, run.lease_expires_at = status, None, None
        workflow = session.get(workflows.AssignmentWorkflowRecord, case[0])
        workflow.active_job_id, workflow.active_operation = None, None
        workflow.presentation_status, workflow.last_failed_job_id = "error", run_id
    continue_manual_grading(task_id=case[0], owner_id=case[1], job_id=run_id,
        expected_revision=workflows.get_live_workflow(case[0], owner_id=case[1]).workflow_revision)
    rows = {row.q_id: row for row in grades.list_results_for_run(run_id)}
    assert rows["q1"].ai_score == 0 and rows["q1"].ai_comment == "Valid zero score, already completed"
    assert rows["q2"].ai_score is None
    assert task_facade.finalization(task_id=case[0], owner_id=case[1])["remaining_review_count"] == 1
    if sample_count > 1:
        assert "partial_experts" in rows["q1"].review_reasons
        assert [item["error_kind"] for item in rows["q1"].ai_expert_results] == [None] + [
            "operation_cancelled" if status == "cancelled" else "not_completed"] * 2


def test_stopping_restores_later_disputed_programming_sample_before_publication(case):
    from backend.db.models import AssignmentQuestionRecord
    from backend.db.session import session_scope
    from backend.models import ProgrammingEvidence, ProgrammingTestCounts
    from sqlalchemy import select
    with session_scope() as session:
        question = session.scalar(select(AssignmentQuestionRecord).where(
            AssignmentQuestionRecord.assignment_id == case[0], AssignmentQuestionRecord.q_id == "q1"))
        question.type = "programming"
        question.test_cases = [{"input": "1", "expected_output": "1"}]
    flow = workflows.get_live_workflow(case[0], owner_id=case[1])
    workflows.update_workflow(case[0], owner_id=case[1], grading_setup={
        **flow.grading_setup, "multi_sample_n": 2, "aggregation_method": "weighted_average"})
    run_id = start(case, "stop-disputed-programming")["job_id"]
    checkpoints, _, revisions, setup = prepare(case, run_id)
    provider = setup.setup["selected_provider_ids"][0]
    for index, score in [(1, 10), (2, 8)]:
        facts = ProgrammingEvidence(score_status="final", execution_status="executed", mapping_status="valid",
            teacher_tests=ProgrammingTestCounts(passed=5, total=5), primary_reason="none", requires_human_review=False,
            safe_summary="教师用例通过 5/5", evidence_id="frozen-run")
        checkpoints.save_expert(revisions[0][1], "q1", provider, index, ExpertResult(
            provider=provider, provider_id=provider, score=score, max_score=10, confidence=.9,
            comment="Checkpoint opinion", programming_evidence=facts))
    stop(case, run_id)
    rows = {r.q_id: r for r in grades.list_results_for_run(run_id)}
    disputed = rows["q1"]
    assert disputed.ai_score == 9 and disputed.ai_comment.startswith("教师用例通过 5/5")
    assert "programming_teacher_tests_passed_deduction" in disputed.initial_review_reasons
    assert [e["programming_evidence"]["score_status"] for e in disputed.ai_expert_results] == ["final", "provisional"]
    assert task_facade._correction_review_blocks_finalization(disputed)


def test_changed_model_config_does_not_mix_old_partial_votes(case, monkeypatch):
    run_id = start(case, "before-config-change")["job_id"]
    checkpoints, _, revisions, setup = prepare(case, run_id)
    provider = setup.setup["selected_provider_ids"][0]
    checkpoints.save_expert(revisions[0][1], "q1", provider, 0,
        ExpertResult(provider=provider, provider_id=provider, score=0, confidence=0, comment="A valid zero"))
    stop(case, run_id)
    monkeypatch.setattr("backend.services.grading_input_security.provider_configuration_fingerprint",
                        lambda **kwargs: "changed-model")
    resumed = retry(case, "after-config-change")
    assert workflows.get_run_setup(resumed).input_manifest["reused_experts"] == []


def test_old_stopped_run_without_saved_matrix_can_continue_manually(case):
    from sqlalchemy import delete
    from backend.db.models import GradeResultRecord
    from backend.db.session import session_scope
    run_id = start(case, "legacy-pause")["job_id"]
    stop(case, run_id)
    # Simulate the pre-checkpoint version: paused metadata, no persisted grades.
    with session_scope() as session:
        session.execute(delete(GradeResultRecord).where(GradeResultRecord.grading_run_id == run_id))
    continue_manual_grading(task_id=case[0], owner_id=case[1], job_id=run_id,
        expected_revision=workflows.get_live_workflow(case[0], owner_id=case[1]).workflow_revision)
    rows = grades.list_results_for_run(run_id)
    assert len(rows) == 2 and all(row.ai_score is None for row in rows)
    assert task_facade.finalization(task_id=case[0], owner_id=case[1])["remaining_review_count"] == 2


def test_live_stop_after_one_sample_survives_before_whole_question_completes(case, monkeypatch):
    flow = workflows.get_live_workflow(case[0], owner_id=case[1])
    config = {**flow.grading_setup, "multi_sample_n": 3, "aggregation_method": "weighted_average"}
    workflows.update_workflow(case[0], owner_id=case[1], grading_setup=config)
    run_id = start(case, "live-stop")["job_id"]
    provider_id = config["selected_provider_ids"][0]
    provider = SimpleNamespace(provider_id=provider_id, model="test-model")
    registry = SimpleNamespace(list_available=lambda: [provider], get=lambda key: provider,
                               count=lambda: 1, select=lambda *args, **kwargs: registry)
    from backend.agents import multi_expert
    from backend.services.execution_control import cancel_local

    async def scenario():
        saved = asyncio.Event()
        started = []
        class Skill:
            name = "paused-model"
            def __init__(self, *args, **kwargs):
                pass
            async def grade(self, problem, answer, student_id):
                started.append(problem.q_id)
                if len(started) == 1:
                    return ExpertResult(provider=provider_id, score=7, confidence=.9, comment="Saved")
                await asyncio.Event().wait()
        monkeypatch.setattr(multi_expert, "get_skill_for_type", lambda _type: Skill)
        original_save = GradingCheckpoints.save_expert
        def save(self, *args):
            original_save(self, *args)
            saved.set()
        monkeypatch.setattr(GradingCheckpoints, "save_expert", save)
        worker = asyncio.create_task(grading_runs.process_run(run_id=run_id, worker_id="live-worker", registry=registry))
        await asyncio.wait_for(saved.wait(), timeout=3)
        stop(case, run_id)
        cancel_local(run_id)
        await asyncio.wait_for(worker, timeout=3)
        rows = grades.list_results_for_run(run_id)
        assert len(rows) == 2
        assert sum(row.ai_score is not None for row in rows) == 1
        assert sum(e.get("error_kind") == "operation_cancelled" for row in rows for e in row.ai_expert_results) == 5
        assert task_facade._grading_progress(run_id, case[1])["completed_units"] == 0
    asyncio.run(scenario())


@pytest.mark.parametrize("value", [0, 8])
@pytest.mark.parametrize("saved_count", [1, 2])
def test_paused_valid_scores_release_without_teacher_confirmation(case, value, saved_count):
    flow = workflows.get_live_workflow(case[0], owner_id=case[1])
    config = {**flow.grading_setup, "multi_sample_n": 2, "aggregation_method": "weighted_average"}
    workflows.update_workflow(case[0], owner_id=case[1], grading_setup=config)
    run_id = start(case, "release-valid-paused")["job_id"]
    checkpoints, questions, revisions, _ = prepare(case, run_id)
    provider = config["selected_provider_ids"][0]
    for question in questions:
        for sample in range(1, saved_count + 1):
            checkpoints.save_expert(revisions[0][1], question.q_id, provider, sample,
                ExpertResult(provider=provider, provider_id=provider, score=value, confidence=0,
                             comment="A valid score with uncertain confidence"))
    stop(case, run_id)
    assert grades.get_run(run_id).status == "cancelled"
    continue_manual_grading(task_id=case[0], owner_id=case[1], job_id=run_id,
        expected_revision=workflows.get_live_workflow(case[0], owner_id=case[1]).workflow_revision)
    final = task_facade.finalization(task_id=case[0], owner_id=case[1])
    assert final["remaining_review_count"] == 0 and final["ready_for_confirmation"]
    assert all(row.ai_score == value and not row.teacher_review for row in grades.list_results_for_run(run_id))
    assert grades.release(run_id, teacher_id=case[1]).released_at is not None


def test_manual_handoff_cannot_revive_an_old_grade_over_a_new_failure(case):
    run = start(case, "before-question-replacement")["job_id"]
    stop(case, run)
    current = workflows.update_workflow(case[0], owner_id=case[1], presentation_status="error",
        extract_job_id="new", last_failed_job_id="new", error_code="question_targets_incomplete")
    with pytest.raises(VersionConflict):
        continue_manual_grading(task_id=case[0], owner_id=case[1], job_id=run, expected_revision=current.workflow_revision)
    assert grades.get_run(run, actor_id=case[1]).status == "cancelled"
    assert workflows.get_workflow(case[0], owner_id=case[1]).last_failed_job_id == "new"


@pytest.mark.parametrize("status", ["cancelled", "failed", "partial_failed"])
def test_failed_grading_manual_handoff_survives_task_reads_and_teacher_edit(case, status):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.api import tasks
    from backend.db.models import GradingRunRecord
    from backend.db.session import session_scope
    app = FastAPI()
    app.include_router(tasks.router)
    app.dependency_overrides[tasks.require_teacher] = lambda: SimpleNamespace(id=case[1])
    client = TestClient(app)
    run_id = start(case, "failed-manual")["job_id"]
    if status == "partial_failed":
        checkpoints, _, revisions, setup = prepare(case, run_id)
        provider = setup.setup["selected_provider_ids"][0]
        checkpoints.save_expert(revisions[0][1], "q1", provider, 0,
            ExpertResult(provider=provider, provider_id=provider, score=8, confidence=.9, comment="Saved"))
    stop(case, run_id)
    if status != "cancelled":
        with session_scope() as session:
            row = session.get(GradingRunRecord, run_id)
            row.status, row.error_message = status, "provider_unavailable"
            flow = session.get(workflows.AssignmentWorkflowRecord, case[0])
            # Match terminal worker projection, including partial_failed's null marker.
            flow.presentation_status = "error" if status == "failed" else "graded"
            flow.last_failed_job_id = run_id if status == "failed" else None
            flow.error_code = None
    url = f"/tasks/{case[0]}"
    before = client.get(url).json()
    assert before["status"] == ("grading_paused" if status == "cancelled" else "error")
    response = client.post(url + "/continue", json={"job_id": run_id, "manual": True,
        "expected_workflow_revision": before["workflow_revision"]})
    assert response.status_code == 200 and response.json()["status"] == "manual_review"
    remaining = 1 if status == "partial_failed" else 2
    for _ in range(2):  # Fresh requests / polling must not resurrect the old failure.
        for data in (client.get(url).json(), client.get(url + "/state").json(),
                     client.get("/tasks/").json()[case[0]]):
            assert data["status"] == "graded", data
            assert data["error"] is None and data["last_failed_job_id"] is None
        assert client.get(url + "/finalization").json()["remaining_review_count"] == remaining
    results = client.get(url + "/result").json()["results"]
    assert len(results[0]["corrections"]) == 2
    student = results[0]["student_id"]
    for q_id in (["q2"] if status == "partial_failed" else ["q1", "q2"]):
        current = client.get(url).json()
        edited = client.put(url + f"/reviews/{student}/{q_id}", json={
            "teacher_score": 0, "teacher_comment": "Manually checked", "confirm": True,
            "expected_workflow_revision": current["workflow_revision"]})
        assert edited.status_code == 200, edited.text
        assert client.get(url).json()["status"] == "graded"
    assert client.get(url + "/finalization").json()["remaining_review_count"] == 0
    # A new run must not inherit the earlier manual handoff and hide its failure.
    next_run = start(case, "new-failure-after-manual")["job_id"]
    stop(case, next_run)
    assert client.get(url).json()["status"] == "grading_paused"

@pytest.mark.parametrize("replacement", [None, 0, 7])
def test_release_api_requires_valid_score_but_not_confirmation(replacement):
    from backend.api.grading_runs import release_run
    from backend.db.models import GradeResultRecord
    from backend.db.session import session_scope
    from backend.tests.test_task_finalization_contract import _prepared_task
    seeded = _prepared_task()
    args = {"task_id": seeded["task_id"], "owner_id": seeded["owner_id"]}
    with session_scope() as session:
        row = session.get(GradeResultRecord, seeded["required_result_id"])
        row.ai_score = None
        row.result_status = "graded"  # Old persisted status alone is not score evidence.
    if replacement is not None:
        grades.add_teacher_review(seeded["required_result_id"], teacher_id=seeded["owner_id"],
            new_score=replacement, new_comment="Unconfirmed replacement", confirm=False)
    assert task_facade.finalization(**args)["remaining_review_count"] == (1 if replacement is None else 0)
    assert task_facade.task_results(**args)["results"]  # Review data remains readable.
    if replacement is None:
        blocked = release_run(seeded["run_id"], current=SimpleNamespace(id=seeded["owner_id"]))
        assert blocked.status_code == 409
        assert grades.get_run(seeded["run_id"]).released_at is None
        grades.add_teacher_review(seeded["required_result_id"], teacher_id=seeded["owner_id"],
            new_score=7, new_comment="Saved repair", confirm=False)
    assert task_facade.finalization(**args)["remaining_review_count"] == 0
    released = release_run(seeded["run_id"], current=SimpleNamespace(id=seeded["owner_id"]))
    assert released["released_at"] is not None


@pytest.mark.parametrize("missing_all", [False, True])
def test_missing_frozen_grades_are_required_readable_and_teacher_repairable(missing_all):
    from backend.db.models import GradeResultRecord
    from backend.db.session import session_scope
    from backend.tests.test_task_finalization_contract import _prepared_task
    seeded = _prepared_task()
    args = {"task_id": seeded["task_id"], "owner_id": seeded["owner_id"]}
    missing_ids = [seeded["required_result_id"]] + ([seeded["optional_result_id"]] if missing_all else [])
    with session_scope() as session:
        for result_id in missing_ids:
            session.delete(session.get(GradeResultRecord, result_id))
    before = task_facade.finalization(**args)
    assert before["remaining_review_count"] == len(missing_ids) and not before["ready_for_confirmation"]
    results = task_facade.task_results(**args)["results"]
    pending = [row for student in results for row in student["corrections"] if "missing_correction" in row["review_reasons"]]
    assert len(pending) == len(missing_ids) and all(row["score"] is None for row in pending)
    assert len(grades.list_results_for_run(seeded["run_id"])) == 2 - len(missing_ids)  # GET has no write.
    with pytest.raises(ResultNotReleasable):
        grades.release(seeded["run_id"], teacher_id=seeded["owner_id"])
    for index, missing in enumerate(pending):
        current = task_facade.finalization(**args)
        task_facade.update_correction_review(**args, display_student_id=seeded["student_id"],
            q_id=missing["q_id"], teacher_score=0, teacher_comment="Teacher supplied score", confirm=False,
            expected_revision=current["workflow_revision"])
        remaining = len(pending) - index - 1
        assert task_facade.finalization(**args)["remaining_review_count"] == remaining
        if remaining:
            with pytest.raises(ResultNotReleasable):
                grades.release(seeded["run_id"], teacher_id=seeded["owner_id"])
    assert task_facade.finalization(**args)["remaining_review_count"] == 0
    assert grades.release(seeded["run_id"], teacher_id=seeded["owner_id"]).released_at is not None


@pytest.mark.parametrize("damaged", ["nul", "invalid_score"])
def test_one_bad_legacy_receipt_cannot_hide_sibling_or_block_failed_only_retry(case, damaged):
    """Use real JSON receipt rows; PostgreSQL TEXT rejects the decoded NUL."""
    from sqlalchemy import select
    from backend.db.models import GradingRunEventRecord
    from backend.db.session import session_scope

    run_id = start(case, "legacy-receipt")["job_id"]
    checkpoints, _, revisions, setup = prepare(case, run_id)
    provider = setup.setup["selected_provider_ids"][0]
    for qid in ("q1", "q2"):
        checkpoints.save_expert(revisions[0][1], qid, provider, 0,
            ExpertResult(provider="model", provider_id=provider, score=8, max_score=10,
                        confidence=.9, comment="saved before interruption"))
    with session_scope() as session:
        events = session.scalars(select(GradingRunEventRecord).where(
            GradingRunEventRecord.grading_run_id == run_id,
            GradingRunEventRecord.message == "grading_expert_checkpoint"))
        first = next(row for row in events if row.payload["q_id"] == "q1")
        bad = {"comment": "left\0right"} if damaged == "nul" else {"score": "unreadable"}
        first.payload = {**first.payload, "result": {**first.payload["result"], **bad}}

    grades.mark_failed(run_id, worker_id="checkpoint-test", error_message="grading_persistence_failed")
    terminal = grades.get_run(run_id)
    assert terminal.status == "failed"
    assert (terminal.completed_submissions, terminal.failed_submissions) == ((1, 0) if damaged == "nul" else (0, 1))
    assert workflows.get_live_workflow(case[0], owner_id=case[1]).active_job_id is None
    rows = {item.q_id: item for item in grades.list_results_for_run(run_id)}
    assert rows["q2"].ai_score == 8
    if damaged == "nul":
        assert rows["q1"].ai_comment == "left\ufffdright"
    else:
        assert "q1" not in rows
    child = retry(case, "manual-gaps")
    votes = workflows.get_run_setup(child).input_manifest["reused_experts"]
    assert votes == []


def test_overdue_run_with_live_lease_is_terminal_before_capacity_returns(case):
    import time
    from backend.db.models import GradingRunRecord
    from backend.db.session import session_scope
    run_id = start(case, "watchdog")["job_id"]
    prepare(case, run_id)
    with session_scope() as session:
        session.get(GradingRunRecord, run_id).started_at = time.time() - 5401
    grades.expire_overdue_runs()
    assert grades.get_run(run_id).error_message == "grading_wall_time_limit_reached"
    assert workflows.get_live_workflow(case[0], owner_id=case[1]).active_job_id is None
    assert retry(case, "after-overdue") != run_id


def test_postgres_rejects_one_result_without_rolling_back_sibling_or_terminal_state(case):
    from sqlalchemy import text
    from backend.db.session import get_engine, session_scope
    if get_engine().dialect.name != "postgresql":
        pytest.skip("exercises PostgreSQL transaction abort and savepoint recovery")
    run_id = start(case, "savepoint")["job_id"]
    checkpoints, _, revisions, setup = prepare(case, run_id)
    provider = setup.setup["selected_provider_ids"][0]
    for qid in ("q1", "q2"):
        checkpoints.save_expert(revisions[0][1], qid, provider, 0, ExpertResult(
            provider="model", provider_id=provider, score=8, max_score=10, confidence=.9, comment=qid))
    with session_scope() as session:
        session.execute(text("ALTER TABLE grade_results ADD CHECK (q_id <> 'q1')"))
    grades.mark_failed(run_id, worker_id="checkpoint-test", error_message="grading_persistence_failed")
    assert grades.get_run(run_id).status == "failed"
    assert workflows.get_live_workflow(case[0], owner_id=case[1]).active_job_id is None
    assert [row.q_id for row in grades.list_results_for_run(run_id)] == ["q2"]
    child = retry(case, "retry-after-savepoint-failure")
    manifest = workflows.get_run_setup(child).input_manifest
    assert manifest["reused_experts"] == []
