"""A replacement must fence its predecessor without consuming model retries."""
import asyncio
import os
import time
from types import SimpleNamespace

import pytest

from backend.db import grading_repository as grades, workflow_repository as flows
from backend.db.models import GradingRunRecord
from backend.db.session import session_scope
from backend.domain.errors import LeaseLost
from backend.services import grading_runs
from backend.services.execution_control import current_execution
from backend.tests.test_postgres_integration import pg_database  # noqa: F401
from backend.tests.test_task_grading_retry import case  # noqa: F401
from backend.tests.test_task_execution_control import activate, seed_grade
from backend.tests.test_workflow_worker import _seed_operation, _make_worker, _expire_lease, _drain


@pytest.fixture(autouse=True)
def database(request):
    if os.getenv("SMARTAI_TEST_POSTGRES_URL"):
        request.getfixturevalue("pg_database")


@pytest.mark.asyncio
@pytest.mark.parametrize("replace", [False, True])
async def test_same_attempt_fences_expired_lease_before_more_calls(replace):
    owner, task, op = _seed_operation("submission_recognition")
    activate(owner, task, op)
    admitted = []
    blocked = []

    async def handler(ctx):
        control = current_execution()
        await control.check(None)
        admitted.append(ctx.lease_token)
        _expire_lease(op.id)
        if replace:
            flows.claim_operation(op.id, owner_id=owner, worker_id="same-worker", lease_seconds=60)
        try:
            await control.check(None)
        except asyncio.CancelledError:
            blocked.append(True)
            raise
        admitted.append(ctx.lease_token)

    worker = _make_worker({"submission_recognition": handler}, worker_id="same-worker")
    assert await worker.poll_once() == 1
    await _drain(worker)
    row = flows.get_operation(op.id, owner_id=owner)
    assert len(admitted) == 1 and blocked == [True]
    assert row.attempt == op.attempt and row.status == "running"
    assert (row.lease_token != admitted[0]) == replace


def expire_grading(run):
    with session_scope() as session:
        session.get(GradingRunRecord, run).lease_expiry = time.time() - 1


@pytest.mark.asyncio
@pytest.mark.parametrize("replace", [False, True])
async def test_grading_progress_and_model_admission_require_current_lease(monkeypatch, replace):
    owner, task, _ = _seed_operation("other")
    run = seed_grade(owner, task)
    admitted = []

    async def simulate(*, reporter, **kwargs):
        await current_execution().check(None)
        admitted.append("before")
        expire_grading(run)
        if replace:
            grades.claim_lease(run, worker_id="replacement", lease_seconds=60)
        with pytest.raises(LeaseLost):
            reporter._event_sink(SimpleNamespace(level="info"), {"progress": "stale"})
        await current_execution().check(None)
        admitted.append("after")
        return []

    monkeypatch.setattr(grading_runs.grading_adapter, "run_grading", simulate)
    await grading_runs.process_run(run_id=run, worker_id="original", registry=SimpleNamespace(count=lambda: 1))
    assert admitted == ["before"]
    row = grades.get_run(run_id=run)
    assert row.status == "running"
    assert row.lease_owner == ("replacement" if replace else "original")


@pytest.mark.asyncio
async def test_reused_poller_name_does_not_restore_old_write_authority(monkeypatch):
    owner, task, _ = _seed_operation("other")
    run = seed_grade(owner, task)
    claims = []
    ready = asyncio.Event()

    async def simulate(*, run_id, worker_id, registry):
        grades.claim_lease(run_id, worker_id=worker_id, lease_seconds=60, allow_owned=False)
        claims.append(worker_id)
        if len(claims) == 1:
            expire_grading(run)
        else:
            ready.set()

    monkeypatch.setattr(grading_runs, "process_run", simulate)
    poller = asyncio.create_task(grading_runs.worker_loop(worker_id="w" * 128, poll_seconds=.01))
    try:
        await asyncio.wait_for(ready.wait(), timeout=5)
    finally:
        poller.cancel()
        await asyncio.gather(poller, return_exceptions=True)
    first, second = claims
    assert first != second and max(map(len, claims)) <= 128
    with pytest.raises(LeaseLost):
        grades.heartbeat(run_id=run, worker_id=first, lease_seconds=60)
    with pytest.raises(LeaseLost):
        grades.mark_completed(run_id=run, worker_id=first, completed=1, failed=0)
    assert grades.heartbeat(run_id=run, worker_id=second, lease_seconds=60)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["queued", "responding"])
@pytest.mark.parametrize("response_only", [False, True])
async def test_reclaim_during_model_admission_fences_the_actual_send(monkeypatch, stage, response_only):
    from langchain_core.messages import HumanMessage
    from backend.llm.concurrency import ModelScheduler
    from backend.llm.request_timeouts import response_timeout_scope
    from backend.models import ProviderConfig
    from backend.progress import recognition_activity
    from backend.tests.test_automatic_model_scheduling import FakeHost, RecordingProvider, call

    owner, task, op = _seed_operation("submission_recognition")
    activate(owner, task, op)
    host = FakeHost(capacity=1)
    scheduler = ModelScheduler(host_capacity=host, memory_reader=lambda: None)
    monkeypatch.setattr(asyncio.get_running_loop(), "_smartai_model_scheduler", scheduler, raising=False)
    provider = RecordingProvider(ProviderConfig(
        provider_type="openai", model="offline", api_key="fixture", rpm=0,
    ), time.monotonic, [])
    authorizations = []
    replacements = []

    def replace():
        _expire_lease(op.id)
        replacements.append(flows.claim_operation(
            op.id, owner_id=owner, worker_id="replacement", lease_seconds=60,
        ).lease_token)

    report = recognition_activity.report_provider_state

    async def publish(provider, state, **kwargs):
        if stage == "responding" and state == "responding":
            replace()
        await report(provider, state, **kwargs)

    async def authorize():
        authorizations.append(True)

    async def handler(ctx):
        with response_timeout_scope(5, response_only=response_only, before_send=authorize):
            await provider.ainvoke([HumanMessage(content="offline")])

    monkeypatch.setattr(recognition_activity, "report_provider_state", publish)
    worker = _make_worker({"submission_recognition": handler})
    blocker = await scheduler.acquire(**call())
    try:
        assert await worker.poll_once() == 1
        async with asyncio.timeout(5):
            while not scheduler.queue:
                await asyncio.sleep(.005)
        if stage == "queued":
            replace()
    finally:
        blocker.release()
    await _drain(worker)
    row = flows.get_operation(op.id, owner_id=owner)
    assert row.status == "running" and replacements == [row.lease_token]
    assert not provider.starts and not authorizations
    assert not scheduler.queue and host.active == scheduler.active == 0


@pytest.mark.asyncio
async def test_task_state_ignores_late_grading_counts_before_and_after_rejected_write(case, monkeypatch):
    from backend.progress.tracker import get_reporter
    from backend.services import task_facade
    from backend.tests.test_task_grading_retry import start

    task, owner = case
    run = start(case, "lease-projection")["job_id"]
    observed = []

    async def snapshot():
        state = await task_facade.async_task_state(task_id=task, owner_id=owner)
        observed.append(state["progress"]["completed_units"])

    async def simulate(*, reporter, **kwargs):
        await reporter.set_completed_units(1)
        await snapshot()
        expire_grading(run)
        await snapshot()
        grades.claim_lease(run, worker_id="replacement", lease_seconds=60)
        await snapshot()
        await reporter.increment_completed()
        assert get_reporter(run) is None
        await snapshot()
        await current_execution().check(None)
        pytest.fail("a stale grading worker continued")

    monkeypatch.setattr(grading_runs.grading_adapter, "run_grading", simulate)
    await grading_runs.process_run(run_id=run, worker_id="old")
    assert observed == [1, 0, 0, 0]
    assert grades.get_run(run).lease_owner == "replacement"


@pytest.mark.asyncio
async def test_recognition_replacement_has_separate_progress_and_old_task_cannot_touch_it():
    from backend.progress.tracker import get_or_create_reporter, get_reporter, remove_reporter
    from backend.services import task_facade
    from backend.services.execution_control import run_controlled

    owner, task, op = _seed_operation("submission_recognition")
    activate(owner, task, op)
    active, release = asyncio.Event(), asyncio.Event()
    counts = []
    errors = []

    async def snapshot():
        state = await task_facade.async_task_state(task_id=task, owner_id=owner)
        counts.append((state.get("progress") or {}).get("completed_units", 0))

    async def replace():
        reporter = get_or_create_reporter(op.id)
        active.set()
        await release.wait()

    async def handler(ctx):
        old = get_or_create_reporter(op.id)
        await old.set_completed_units(1)
        await snapshot()
        _expire_lease(op.id)
        new = flows.claim_operation(op.id, owner_id=owner, worker_id="new", lease_seconds=60)
        await snapshot()
        other = asyncio.create_task(run_controlled(op.id, lambda: False, replace(), lease_id=new.lease_token))
        try:
            await asyncio.wait_for(active.wait(), 2)
            if get_reporter(op.id) is not None:
                errors.append("stale lookup")
            with pytest.raises(LeaseLost):
                get_or_create_reporter(op.id)
            remove_reporter(op.id)
            counts.append("fenced")
        finally:
            release.set()
            await other

    try:
        worker = _make_worker({"submission_recognition": handler})
        assert await worker.poll_once() == 1
        await _drain(worker)
        assert not errors and counts == [1, 0, "fenced"]
        assert (await get_reporter(op.id).snapshot()).completed_units == 0
    finally:
        remove_reporter(op.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("takeover", [False, True])
async def test_baidu_ocr_checks_the_current_claim_after_token_wait(takeover):
    import httpx
    from backend.tools import baidu_unlimited_ocr as baidu

    owner, task, op = _seed_operation("submission_recognition")
    activate(owner, task, op)
    tokens, submits, replacements, outcomes = [], [], [], []

    def mock_ocr(request):
        if str(request.url).startswith(baidu.TOKEN_ENDPOINT):
            tokens.append(True)
            if takeover:
                _expire_lease(op.id)
                replacements.append(flows.claim_operation(
                    op.id, owner_id=owner, worker_id="replacement", lease_seconds=60,
                ).lease_token)
            return httpx.Response(200, json={"access_token": "offline", "expires_in": 3600})
        if str(request.url).startswith(baidu.QUERY_ENDPOINT):
            return httpx.Response(200, json={"result": {"status": "failed"}})
        submits.append(True)
        return httpx.Response(200, json={"result": {"task_id": "offline"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(mock_ocr)) as http:
        client = baidu.BaiduUnlimitedOCRClient(api_key="fixture", secret_key="fixture", http_client=http)

        async def handler(ctx):
            try:
                await client.recognize_document(b"%PDF-offline", "test.pdf")
            except baidu.BaiduUnlimitedOCRError as exc:
                outcomes.append(exc.code)
                await ctx.complete(status="done", summary={})

        worker = _make_worker({"submission_recognition": handler})
        assert await worker.poll_once() == 1
        await _drain(worker)
    row = flows.get_operation(op.id, owner_id=owner)
    assert tokens == [True]
    assert submits == ([] if takeover else [True])
    if takeover:
        assert row.status == "running" and replacements == [row.lease_token]
    else:
        assert row.status == "done" and outcomes == ["provider_task_failed"]


@pytest.mark.asyncio
async def test_baidu_ocr_fails_closed_on_unavailable_claim_check(monkeypatch):
    import httpx
    from backend.services.execution_control import run_controlled
    from backend.tools import baidu_unlimited_ocr as baidu

    def unavailable():
        raise RuntimeError("offline")

    async def token():
        return "offline"

    requests = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(requests.append)) as http:
        client = baidu.BaiduUnlimitedOCRClient(api_key="fixture", secret_key="fixture", http_client=http)
        monkeypatch.setattr(client, "_get_access_token", token)
        with pytest.raises(baidu.BaiduUnlimitedOCRError) as failure:
            await run_controlled(
                "offline", unavailable, client.recognize_document(b"%PDF-offline", "test.pdf"), lease_id="claim",
            )
    assert failure.value.code == "provider_capacity_unavailable"
    assert not failure.value.submission_may_exist and not requests


@pytest.mark.asyncio
async def test_local_workflow_reclaim_wakes_a_waiting_handler():
    owner, task, op = _seed_operation("submission_recognition")
    activate(owner, task, op)
    ready, stopped, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    controls = []

    async def wait_for_reply(ctx):
        controls.append(current_execution())
        ready.set()
        try:
            await release.wait()
        finally:
            stopped.set()

    async def resume(ctx):
        await current_execution().check(None)
        await ctx.complete(status="done", summary={"resumed": True})

    first = _make_worker({"submission_recognition": wait_for_reply})
    second = _make_worker({"submission_recognition": resume})
    try:
        assert await first.poll_once() == 1
        await asyncio.wait_for(ready.wait(), 3)
        # An unsuccessful claim cannot cancel the current owner.
        row = flows.get_operation(op.id, owner_id=owner)
        assert await second._dispatch_rows([row]) == 0
        assert not controls[0].stopped
        _expire_lease(op.id)
        assert await second.poll_once() == 1
        assert controls[0].stopped
        await asyncio.wait_for(stopped.wait(), 3)
        await _drain(second)
        assert flows.get_operation(op.id, owner_id=owner).status == "done"
    finally:
        release.set()
        await _drain(first)
        await _drain(second)


@pytest.mark.asyncio
async def test_local_grading_reclaim_stops_before_marking_interrupted(case, monkeypatch):
    from backend.tests.test_task_grading_retry import start

    run = start(case, "local-recovery")["job_id"]
    ready, release = asyncio.Event(), asyncio.Event()
    controls, seen = [], []
    mark = grades.mark_failed

    async def wait_for_reply(**kwargs):
        controls.append(current_execution())
        ready.set()
        await release.wait()
        return []

    def mark_failed(**kwargs):
        seen.append(controls[0].stopped)
        return mark(**kwargs)

    monkeypatch.setattr(grading_runs.grading_adapter, "run_grading", wait_for_reply)
    monkeypatch.setattr(grades, "mark_failed", mark_failed)
    first = asyncio.create_task(grading_runs.process_run(run_id=run, worker_id="first"))
    try:
        await asyncio.wait_for(ready.wait(), 3)
        await grading_runs.process_run(run_id=run, worker_id="contender")
        assert not controls[0].stopped and not seen
        expire_grading(run)
        await grading_runs.process_run(run_id=run, worker_id="second")
        assert seen == [True]
        assert grades.get_run(run).error_message == grades.GRADING_INTERRUPTED
        assert len(controls) == 1
    finally:
        release.set()
        await asyncio.gather(first, return_exceptions=True)


@pytest.mark.asyncio
async def test_delayed_local_stop_cannot_cancel_the_next_claim():
    from backend.services.execution_control import cancel_replaced_local, local_claim_id, run_controlled

    async def live():
        assert local_claim_id("same-job") == "current"
        cancel_replaced_local("same-job", "previous")
        cancel_replaced_local("same-job", None)
        await asyncio.sleep(0)
        assert not current_execution().stopped

    await run_controlled("same-job", lambda: False, live(), lease_id="current")


def test_workflow_claim_read_is_scoped_and_omits_large_json():
    from sqlalchemy import event
    from backend.db.session import get_engine

    owner, _, op = _seed_operation("submission_recognition")
    claimed = flows.claim_operation(op.id, owner_id=owner, worker_id="worker", lease_seconds=60)
    queries = []

    def capture(conn, cursor, statement, *args):
        if "workflow_operations" in statement.lower():
            queries.append(statement.lower())

    engine = get_engine()
    event.listen(engine, "before_cursor_execute", capture)
    try:
        assert flows.operation_claim_active(
            op.id, owner_id=owner, attempt=claimed.attempt, lease_token=claimed.lease_token,
        )
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert len(queries) == 1
    assert not any(name in queries[0] for name in ("payload", "checkpoint", "progress", "artifact_refs"))
    for actor, attempt in [("other", claimed.attempt), (owner, claimed.attempt + 1)]:
        assert not flows.operation_claim_active(
            op.id, owner_id=actor, attempt=attempt, lease_token=claimed.lease_token,
        )
