import asyncio
import time
import uuid
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.config import settings
from backend.db import grading_repository as grades, workflow_repository as flows
from backend.db.models import AssignmentRecord, GradingRunRecord
from backend.db.session import session_scope
from backend.domain.errors import InvalidTransition, LeaseLost, NotFound, VersionConflict
from backend.llm.providers import ProviderRequestError
from backend.progress.tracker import get_or_create_reporter, remove_reporter
from backend.services.execution_control import cancel_local, current_execution, run_controlled
from backend.services.task_execution import continue_auxiliary_run, stop_task_run
from backend.services.task_facade import task_state
from backend.tests.test_workflow_worker import _seed_operation, _make_worker, _drain
from backend.tools import structured_llm as llm


def another_task(owner, original, kind="submission_recognition"):
    task_id = uuid.uuid4().hex
    with session_scope() as session:
        course_id = session.get(AssignmentRecord, original).course_id
        session.add(AssignmentRecord(id=task_id, course_id=course_id, teacher_id=owner,
                                     name="Queued task", status="draft", version=1))
    flows.ensure_workflow(assignment_id=task_id, owner_id=owner)
    op, _ = flows.create_operation(assignment_id=task_id, owner_id=owner,
                                   operation_type=kind, input_hash=uuid.uuid4().hex)
    return task_id, op


def activate(owner, task, op):
    return flows.update_workflow(task, owner_id=owner, active_job_id=op.id,
                                active_operation=op.operation_type, presentation_status="extracting_problems")


def claim(owner, op):
    return flows.claim_operation(op.id, owner_id=owner, worker_id="execution-test", lease_seconds=60)


def seed_grade(owner, task):
    run_id = uuid.uuid4().hex
    with session_scope() as session:
        session.add(GradingRunRecord(id=run_id, assignment_id=task, teacher_id=owner, status="queued"))
    return run_id


def seed_queued_workload(kind):
    if kind == "grading":
        owner, task, _ = _seed_operation("test_placeholder")
        return owner, task, grades.create_run(task, teacher_id=owner, total_submissions=1).id
    owner, task, op = _seed_operation(kind)
    activate(owner, task, op)
    return owner, task, op.id


def claim_workload(kind, owner, job_id):
    if kind == "grading":
        return grades.claim_lease(job_id, worker_id="grader", lease_seconds=60)
    return flows.claim_operation(job_id, owner_id=owner, worker_id="execution-test", lease_seconds=60)


@pytest.mark.parametrize("first_kind,second_kind", [
    ("question_preparation", "grading"),
    ("grading", "submission_recognition"),
])
def test_earlier_workload_gets_next_shared_slot(monkeypatch, first_kind, second_kind):
    monkeypatch.setattr(settings, "workload_max_in_flight", 2)
    holder, holder_task, holder_id = seed_queued_workload("problem_extraction")
    claim_workload("problem_extraction", holder, holder_id)
    first_owner, _, first_id = seed_queued_workload(first_kind)
    second_owner, _, second_id = seed_queued_workload(second_kind)

    with pytest.raises(LeaseLost, match="earlier queued workload"):
        claim_workload(second_kind, second_owner, second_id)
    assert claim_workload(first_kind, first_owner, first_id).status == "running"
    with pytest.raises(LeaseLost, match="slots are occupied"):
        claim_workload(second_kind, second_owner, second_id)

    revision = flows.get_workflow(holder_task, owner_id=holder).workflow_revision
    stop_task_run(task_id=holder_task, owner_id=holder, job_id=holder_id, expected_revision=revision)
    assert claim_workload(second_kind, second_owner, second_id).status == "running"


def test_older_workload_of_busy_owner_does_not_block_other_lane(monkeypatch):
    monkeypatch.setattr(settings, "workload_max_in_flight", 2)
    busy_owner, busy_task, active_run = seed_queued_workload("grading")
    claim_workload("grading", busy_owner, active_run)
    waiting_task, waiting_op = another_task(busy_owner, busy_task)
    activate(busy_owner, waiting_task, waiting_op)
    free_owner, _, free_run = seed_queued_workload("grading")
    assert claim_workload("grading", free_owner, free_run).status == "running"


@pytest.mark.asyncio
async def test_review_edits_run_with_full_bulk_slots_without_occupying_one(monkeypatch):
    from backend.db.execution_admission import QUESTION_STEM_SAVE_OPERATION as save
    monkeypatch.setattr(settings, "workload_max_in_flight", 1)
    owner, task, _ = seed_queued_workload("question_preparation")
    bulk_release, save_release = asyncio.Event(), asyncio.Event()

    async def hold(ctx):
        await (save_release if ctx.operation_type == save else bulk_release).wait()
        await ctx.complete(status="done", summary={})

    worker = _make_worker({"question_preparation": hold, save: hold}, max_in_flight=1)
    try:
        assert await worker.poll_once() == 1
        another_task(owner, task, save)
        another_task(owner, task, save)
        assert await worker.poll_once() == 2
        assert worker.in_flight_count == 3
        bulk_release.set()
        await _drain(worker, remaining=2)
        # Same owner, different assignment. Two pending model saves cost zero bulk slots.
        next_task, queued = another_task(owner, task, "question_preparation")
        activate(owner, next_task, queued)
        assert await worker.poll_once() == 1
        await _drain(worker, remaining=2)
        assert flows.get_operation(queued.id, owner_id=owner).status == "done"
    finally:
        save_release.set()
        bulk_release.set()
        await worker.shutdown()


def test_saves_sharing_one_assignment_revision_are_claimed_in_order():
    from backend.db.execution_admission import QUESTION_STEM_SAVE_OPERATION as save
    owner, task, first = _seed_operation(save)
    second, _ = flows.create_operation(assignment_id=task, owner_id=owner,
                                       operation_type=save, input_hash="another-field")
    assert [op.id for op in flows.list_claimable_operations([save])] == [first.id]
    with pytest.raises(LeaseLost):
        claim(owner, second)
    active = claim(owner, first)
    assert flows.list_claimable_operations([save]) == []
    flows.update_operation(first.id, owner_id=owner, expected_attempt=active.attempt,
                           expected_lease_token=active.lease_token, status="done")
    assert claim(owner, second).status == "running"


def test_resumed_operation_uses_new_queue_position():
    owner, task, op = _seed_operation("material_import")
    workflow = activate(owner, task, op)
    stop_task_run(task_id=task, owner_id=owner, job_id=op.id, expected_revision=workflow.workflow_revision)
    grader, _, run_id = seed_queued_workload("grading")
    revision = flows.get_workflow(task, owner_id=owner).workflow_revision
    continue_auxiliary_run(task_id=task, owner_id=owner, job_id=op.id, expected_revision=revision)

    with pytest.raises(LeaseLost, match="earlier queued workload"):
        claim(owner, op)
    assert claim_workload("grading", grader, run_id).status == "running"
    assert claim(owner, op).attempt == op.attempt + 1


def test_deleted_or_unpublished_workflow_operations_do_not_hold_shared_priority():
    _seed_operation("question_preparation")
    _, deleted_task, _ = seed_queued_workload("submission_recognition")
    with session_scope() as session:
        session.get(AssignmentRecord, deleted_task).deletion_requested_at = time.time()
    grader, _, run_id = seed_queued_workload("grading")
    assert claim_workload("grading", grader, run_id).status == "running"


def test_one_user_cannot_overlap_recognition_and_grading_but_other_users_can(monkeypatch):
    monkeypatch.setattr(settings, "workload_max_in_flight", 2)
    owner, task, op = _seed_operation()
    other, other_task, other_op = _seed_operation()
    activate(owner, task, op)
    claim(owner, op)
    queued_task, queued = another_task(owner, task)
    activate(owner, queued_task, queued)
    run_id = seed_grade(owner, queued_task)
    with pytest.raises(LeaseLost, match="Another task"):
        grades.claim_lease(run_id, worker_id="grader", lease_seconds=60)
    with pytest.raises(LeaseLost, match="Another task"):
        claim(owner, queued)
    assert task_state(task_id=queued_task, owner_id=owner)["queue_reason"] == "user_busy"
    assert queued.id not in {row.id for row in flows.list_claimable_operations(["submission_recognition"])}
    claim(other, other_op)
    third, third_task, third_op = _seed_operation()
    activate(third, third_task, third_op)
    assert task_state(task_id=third_task, owner_id=third)["queue_reason"] == "server_busy"
    with pytest.raises(LeaseLost, match="slots"):
        claim(third, third_op)


@pytest.mark.parametrize("running", [False, True])
def test_stop_preserves_inputs_fences_late_writes_and_continues_at_end_of_queue(running):
    owner, task, op = _seed_operation("material_import")
    flows.update_operation(op.id, owner_id=owner, expected_attempt=op.attempt,
                           payload={"source_token": "saved-source", "provider_id": "saved-provider"})
    workflow = activate(owner, task, op)
    leased = claim(owner, op) if running else None
    result = stop_task_run(task_id=task, owner_id=owner, job_id=op.id, expected_revision=workflow.workflow_revision)
    assert result["status"] == "stopped"
    stopped = flows.get_operation(op.id, owner_id=owner)
    assert stopped.payload["source_token"] == "saved-source"
    assert stopped.error_code == "operation_cancelled" and stopped.lease_owner is None
    if leased:
        with pytest.raises((LeaseLost, InvalidTransition)):
            flows.update_operation(op.id, owner_id=owner, expected_attempt=leased.attempt,
                                   expected_lease_token=leased.lease_token, status="done")
    _, queued = another_task(owner, task, "material_import")
    revision = flows.get_workflow(task, owner_id=owner).workflow_revision
    assert continue_auxiliary_run(task_id=task, owner_id=owner, job_id=op.id, expected_revision=revision)["status"] == "started"
    resumed = flows.get_operation(op.id, owner_id=owner)
    assert resumed.attempt == op.attempt + 1
    assert resumed.payload["provider_id"] == "saved-provider"
    assert not resumed.checkpoint and not resumed.progress.get("error_detail")
    order = [row.id for row in flows.list_claimable_operations(["material_import"])]
    assert order.index(queued.id) < order.index(op.id)
    resumed_claim = claim(owner, resumed)
    flows.update_operation(op.id, owner_id=owner, expected_attempt=resumed_claim.attempt,
                           expected_lease_token=resumed_claim.lease_token, progress={"phase": "running"})
    # An old page cannot stop the resumed attempt using its stale revision.
    with pytest.raises(VersionConflict):
        stop_task_run(task_id=task, owner_id=owner, job_id=op.id, expected_revision=workflow.workflow_revision)


def test_stop_is_owner_scoped_and_idempotent():
    owner, task, op = _seed_operation()
    workflow = activate(owner, task, op)
    with pytest.raises(NotFound):
        stop_task_run(task_id=task, owner_id="someone-else", job_id=op.id, expected_revision=workflow.workflow_revision)
    stop_task_run(task_id=task, owner_id=owner, job_id=op.id, expected_revision=workflow.workflow_revision)
    assert stop_task_run(task_id=task, owner_id=owner, job_id=op.id, expected_revision=workflow.workflow_revision)["status"] == "stopped"


@pytest.mark.asyncio
async def test_late_stop_and_resume_responses_cannot_cancel_or_clear_the_new_claim(monkeypatch):
    from backend.api import tasks
    from backend.progress.tracker import get_reporter

    owner, task, op = _seed_operation("ai_completion")
    original = activate(owner, task, op)
    current = SimpleNamespace(id=owner)
    claim(owner, op)
    old = get_or_create_reporter(op.id)
    call = asyncio.to_thread
    workers = []
    entered, release = asyncio.Event(), asyncio.Event()
    sent = []

    async def resumed(new):
        get_or_create_reporter(op.id)
        entered.set()
        await release.wait()
        sent.append("new attempt")
        flows.update_operation(op.id, owner_id=owner, expected_attempt=new.attempt,
                               expected_lease_token=new.lease_token, status="done")

    async def interleave(fn, *args, **kwargs):
        result = await call(fn, *args, **kwargs)
        # Both database changes have committed before the original tab wakes.
        if fn is stop_task_run:
            rev = flows.get_workflow(task, owner_id=owner).workflow_revision
            request = tasks.ContinueTaskRunRequest(job_id=op.id, expected_workflow_revision=rev)
            assert (await tasks.continue_stopped_auxiliary_task(task, request, current))["status"] == "started"
        elif fn is continue_auxiliary_run:
            new = claim(owner, op)
            workers.append(asyncio.create_task(run_controlled(op.id, lambda: False, resumed(new), lease_id=new.lease_token)))
            await asyncio.wait_for(entered.wait(), 5)
        return result

    monkeypatch.setattr(asyncio, "to_thread", interleave)
    try:
        request = tasks.StopTaskRunRequest(job_id=op.id, expected_workflow_revision=original.workflow_revision)
        assert (await tasks.stop_task_run(task, request, current))["status"] == "stopped"
        release.set()
        await asyncio.gather(*workers, return_exceptions=True)
        assert sent == ["new attempt"]
        assert flows.get_operation(op.id, owner_id=owner).status == "done"
        assert get_reporter(op.id) is not None and get_reporter(op.id) is not old
    finally:
        release.set()
        await asyncio.gather(*workers, return_exceptions=True)
        remove_reporter(op.id)


def test_workload_limit_is_configurable_from_aws_environment(monkeypatch):
    from backend.config import Settings
    monkeypatch.setenv("SMARTAI_WORKLOAD_MAX_IN_FLIGHT", "5")
    assert Settings(_env_file=None).workload_max_in_flight == 5


def test_continue_reuses_saved_auxiliary_results_from_before_stop(monkeypatch):
    from types import SimpleNamespace
    from backend.api import task_preparation
    owner, task, op = _seed_operation("ai_completion")
    workflow = activate(owner, task, op)
    stop_task_run(task_id=task, owner_id=owner, job_id=op.id, expected_revision=workflow.workflow_revision)
    revision = flows.get_workflow(task, owner_id=owner).workflow_revision
    continue_auxiliary_run(task_id=task, owner_id=owner, job_id=op.id, expected_revision=revision)
    resumed = flows.get_operation(op.id, owner_id=owner)
    artifact = SimpleNamespace(kind="ai_completion_result", created_at=1,
                               original_name=f"{op.id}-attempt-{op.attempt}-ai-candidates.json")
    monkeypatch.setattr(task_preparation.file_repository, "list_files", lambda **kwargs: [artifact])
    context = SimpleNamespace(operation_id=resumed.id, owner_id=owner, assignment_id=task,
                              attempt=resumed.attempt, payload=resumed.payload)
    assert task_preparation._find_auxiliary_result_artifact(operation=context, kind="ai_completion_result", stage="ai-candidates") is artifact


def test_upstream_outage_is_not_a_rate_limit_and_retry_after_headers_are_honored():
    from types import SimpleNamespace
    error = ProviderRequestError("provider_upstream_unavailable", status_code=503)
    assert type(llm._classify_exception(error)) is llm.TransientLLMError
    error = ProviderRequestError("provider_rate_limited", status_code=429)
    error.response = SimpleNamespace(headers={"retry-after": "120"})
    assert llm._classify_exception(error).retry_after == 120


def test_cancelled_grading_is_terminal_and_releases_owner():
    owner, task, op = _seed_operation()
    run_id = seed_grade(owner, task)
    workflow = flows.update_workflow(task, owner_id=owner, active_job_id=run_id,
        active_operation="grading", grading_job_id=run_id, presentation_status="grading")
    grades.claim_lease(run_id, worker_id="grader", lease_seconds=60)
    with pytest.raises(LeaseLost):
        claim(owner, op)
    stop_task_run(task_id=task, owner_id=owner, job_id=run_id, expected_revision=workflow.workflow_revision)
    assert grades.get_run(run_id).status == "cancelled"
    state = task_state(task_id=task, owner_id=owner)
    assert state["status"] == "grading_paused"
    assert state["error"] is None
    claim(owner, op)


class LimitedProvider:
    model = "test-model"
    provider_id = "test-provider"
    def __init__(self, error=None):
        self.calls = 0
        self.error = error or ProviderRequestError("provider_rate_limited", status_code=429)
    async def ainvoke(self, messages):
        self.calls += 1
        raise self.error


class ParallelProvider:
    provider_id = model = "offline-parallel"

    def __init__(self, *, persistent=()):
        self.calls = Counter()
        self.persistent = persistent

    async def ainvoke(self, label):
        self.calls[label] += 1
        if self.calls[label] == 1 or label in self.persistent:
            raise ProviderRequestError("provider_rate_limited", status_code=429)
        return label

    async def ainvoke_vision(self, prompt, images, *, max_output_tokens):
        return await self.ainvoke(prompt)


@pytest.mark.asyncio
@pytest.mark.parametrize("vision", [False, True], ids=["text", "vision"])
async def test_parallel_first_refusals_each_get_their_own_retry(monkeypatch, vision):
    provider = ParallelProvider()
    barrier = asyncio.Barrier(3)
    async def sleep(seconds):
        assert 65 <= seconds <= 67
        await barrier.wait()
    retry = llm._invoke_with_rate_retry if vision else llm._ainvoke_with_retry
    monkeypatch.setattr(retry.retry, "sleep", sleep)

    async def call(label):
        if vision:
            return await llm.ainvoke_vision_with_rate_retry(provider, label, [], max_output_tokens=10)
        return await llm.ainvoke_with_retry(provider, label)

    async def job():
        labels = ["a", "b", "c"]
        assert await asyncio.gather(*(call(label) for label in labels)) == labels
        assert provider.calls == {"a": 2, "b": 2, "c": 2}
        assert not current_execution().blocked and not current_execution().waits
    await asyncio.wait_for(run_controlled("parallel-recovery", lambda: False, job()), 5)


@pytest.mark.asyncio
async def test_one_call_exhausting_three_429s_wakes_siblings_without_another_send(monkeypatch):
    provider = ParallelProvider(persistent={"leader"})
    waiting = asyncio.Event()
    original_sleep = llm._invoke_with_rate_retry.retry.sleep

    async def sleep(seconds):
        if asyncio.current_task().get_name() == "sleeping-sibling":
            waiting.set()
            await original_sleep(seconds)
        # Advance the leader's two sleeps without waiting on wall time.
    monkeypatch.setattr(llm._invoke_with_rate_retry.retry, "sleep", sleep)

    async def call(label):
        return await llm.ainvoke_vision_with_rate_retry(provider, label, [], max_output_tokens=10)

    async def job():
        sibling = asyncio.create_task(call("sibling"), name="sleeping-sibling")
        try:
            await waiting.wait()
            with pytest.raises(llm.RateLimitError):
                await call("leader")
            with pytest.raises(ProviderRequestError, match="provider_rate_limited"):
                await sibling
            with pytest.raises(ProviderRequestError, match="provider_rate_limited"):
                await call("later")
            assert provider.calls == {"leader": 3, "sibling": 1}
            other = ParallelProvider()
            other.provider_id = "independent-model"
            assert await llm.ainvoke_with_rate_retry(other, "other") == "other"
        finally:
            sibling.cancel()
            await asyncio.gather(sibling, return_exceptions=True)
    await asyncio.wait_for(run_controlled("parallel-exhaustion", lambda: False, job()), 5)


@pytest.mark.asyncio
@pytest.mark.parametrize("errors", [
    [ProviderRequestError("unavailable", status_code=503)] * 2
        + [ProviderRequestError("provider_rate_limited", status_code=429)],
    [ProviderRequestError("provider_rate_limited")] * 3,
])
async def test_call_stopping_without_three_429s_does_not_block_siblings(monkeypatch, errors):
    provider = LimitedProvider()
    provider.ainvoke = AsyncMock(side_effect=[*errors, "ok"])
    monkeypatch.setattr(llm._ainvoke_with_retry.retry, "sleep", AsyncMock())
    async def job():
        with pytest.raises(llm.RateLimitError):
            await llm.ainvoke_with_retry(provider, [])
        assert await llm.ainvoke_with_retry(provider, []) == "ok"
    await run_controlled("other-stop", lambda: False, job())


@pytest.mark.asyncio
async def test_late_429_does_not_replace_confirmed_daily_quota():
    provider = LimitedProvider()
    async def job():
        control = current_execution()
        control.block(provider, "provider_daily_quota_exceeded")
        control.block(provider, "provider_rate_limited")
        with pytest.raises(ProviderRequestError, match="provider_daily_quota_exceeded"):
            await control.check(provider)
    await run_controlled("quota-race", lambda: False, job())


@pytest.mark.asyncio
async def test_stale_cancelled_handler_cannot_remove_resumed_progress():
    from backend.progress.tracker import get_reporter
    ready, finish = asyncio.Event(), asyncio.Event()
    async def old_handler():
        get_or_create_reporter("same-job")
        ready.set()
        await finish.wait()
        remove_reporter("same-job")
    old = asyncio.create_task(run_controlled("same-job", lambda: False, old_handler()))
    await ready.wait()
    async def resumed_handler():
        remove_reporter("same-job")
        replacement = get_or_create_reporter("same-job")
        finish.set()
        await old
        assert get_reporter("same-job") is replacement
        remove_reporter("same-job")
    await run_controlled("same-job", lambda: False, resumed_handler())


@pytest.mark.asyncio
async def test_three_attempts_even_with_old_env_then_block_later_stages_and_reset_on_manual_retry(monkeypatch):
    monkeypatch.setattr(settings, "llm_max_retries", 9)
    monkeypatch.setattr(settings, "llm_rate_limit_max_retries", 6)
    sleep = AsyncMock()
    monkeypatch.setattr(llm._ainvoke_with_retry.retry, "sleep", sleep)
    provider = LimitedProvider()
    async def job():
        with pytest.raises(llm.RateLimitError):
            await llm.ainvoke_with_retry(provider, [])
        with pytest.raises(ProviderRequestError):
            await llm.ainvoke_with_retry(provider, [])
    await run_controlled("first", lambda: False, job())
    assert provider.calls == 3 and sleep.await_count == 2
    assert all(65 <= float(call.args[0]) <= 67 for call in sleep.await_args_list)
    await run_controlled("manual-retry", lambda: False, job())
    assert provider.calls == 6


@pytest.mark.asyncio
@pytest.mark.parametrize("detail,code", [("insufficient_quota", "provider_quota_exceeded"),
                                       ("requests per day quota exceeded", "provider_daily_quota_exceeded")])
async def test_explicit_exhaustion_never_sleeps(monkeypatch, detail, code):
    sleep = AsyncMock()
    monkeypatch.setattr(llm._ainvoke_with_retry.retry, "sleep", sleep)
    error = ProviderRequestError(detail, status_code=429)
    provider = LimitedProvider(error)
    with pytest.raises(llm.PermanentLLMError, match=code):
        await llm.ainvoke_with_retry(provider, [])
    assert provider.calls == 1 and sleep.await_count == 0


@pytest.mark.asyncio
async def test_long_retry_after_is_honored_three_times(monkeypatch):
    error = ProviderRequestError("provider_rate_limited", status_code=429)
    error.retry_after = 86400
    provider = LimitedProvider(error)
    sleep = AsyncMock()
    monkeypatch.setattr(llm._ainvoke_with_retry.retry, "sleep", sleep)
    with pytest.raises(llm.RateLimitError):
        await llm.ainvoke_with_retry(provider, [])
    assert provider.calls == 4 and sleep.await_count == 3
    assert all(call.args[0] >= 86400 for call in sleep.await_args_list)


@pytest.mark.asyncio
async def test_stop_during_backoff_persists_wait_and_never_sends_second_attempt(monkeypatch):
    owner, task, op = _seed_operation()
    workflow = activate(owner, task, op)
    waiting = asyncio.Event()
    provider = LimitedProvider()
    async def sleep(_seconds):
        waiting.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(llm._ainvoke_with_retry.retry, "sleep", sleep)
    async def handler(ctx):
        get_or_create_reporter(ctx.operation_id)
        await llm.ainvoke_with_retry(provider, [])
    worker = _make_worker({"problem_extraction": handler})
    try:
        assert await worker.poll_once() == 1
        await asyncio.wait_for(waiting.wait(), 2)
        durable = flows.get_operation(op.id, owner_id=owner).progress
        assert durable["model_waits"][0]["attempt"] == 2
        assert durable["model_waits"][0]["max_attempts"] == 4
        stop_task_run(task_id=task, owner_id=owner, job_id=op.id, expected_revision=workflow.workflow_revision)
        cancel_local(op.id)
        await _drain(worker)
        assert provider.calls == 1
    finally:
        await worker.shutdown()
        remove_reporter(op.id)


@pytest.mark.asyncio
async def test_grading_worker_dispatches_two_runs_and_keeps_running_after_one_stop(monkeypatch):
    from backend.services import grading_runs
    monkeypatch.setattr(settings, "max_concurrent_jobs", 2)
    monkeypatch.setattr(settings, "workload_max_in_flight", 2)
    started, released = [], set()
    monkeypatch.setattr(grading_runs, "poll_queued_runs", lambda: [r for r in ("a", "b", "c") if r not in released])
    async def process_run(*, run_id, **kwargs):
        started.append(run_id)
        while run_id not in released:
            await asyncio.sleep(.01)
    monkeypatch.setattr(grading_runs, "process_run", process_run)
    worker = asyncio.create_task(grading_runs.worker_loop(worker_id="test", poll_seconds=.01))
    try:
        for _ in range(100):
            if len(started) == 2: break
            await asyncio.sleep(.01)
        assert started == ["a", "b"]
        released.add("a")
        for _ in range(100):
            if "c" in started: break
            await asyncio.sleep(.01)
        assert started == ["a", "b", "c"] and not worker.done()
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_two_models_publish_waits_together_and_resume_independently():
    from backend.services.execution_control import current_execution
    job_id = "two-independent-cooldowns"
    reporter = get_or_create_reporter(job_id)
    a = SimpleNamespace(provider_id="model-a", model="Model A")
    b = SimpleNamespace(provider_id="model-b", model="Model B")
    ready_a, ready_b, finish_a, finish_b = (asyncio.Event() for _ in range(4))
    async def wait(provider, seconds, ready, finish):
        control = current_execution()
        await control.waiting(provider, 2, 3, seconds)
        ready.set()
        await finish.wait()
        await control.finish_wait(provider)
    async def job():
        calls = [asyncio.create_task(wait(a, 65, ready_a, finish_a)),
                 asyncio.create_task(wait(b, 95, ready_b, finish_b))]
        try:
            await ready_a.wait()
            await ready_b.wait()
            snapshot = await reporter.snapshot()
            assert {w.model for w in snapshot.model_waits} == {"Model A", "Model B"}
            finish_a.set()
            await calls[0]
            assert [w.model for w in (await reporter.snapshot()).model_waits] == ["Model B"]
            finish_b.set()
            await calls[1]
            assert not (await reporter.snapshot()).model_waits
        finally:
            for task in calls:
                task.cancel()
            await asyncio.gather(*calls, return_exceptions=True)
    try:
        await run_controlled(job_id, lambda: False, job())
    finally:
        remove_reporter(job_id)
