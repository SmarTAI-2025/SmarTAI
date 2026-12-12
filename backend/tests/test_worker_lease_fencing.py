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
