"""Offline private transport, process supervision and single-host admission."""
import asyncio
import os
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient

from backend.config import settings
from backend.services import host_budget, worker_runtime
from backend.tests.test_postgres_integration import pg_database  # noqa: F401
from backend.tests.test_workflow_worker import _seed_operation


@pytest.fixture(autouse=True)
def external(monkeypatch, request):
    if os.name != "posix":
        pytest.skip("The isolated consumer requires POSIX locks and Unix sockets")
    if os.getenv("SMARTAI_TEST_POSTGRES_URL"):
        request.getfixturevalue("pg_database")
    monkeypatch.setattr(settings, "worker_mode", "external")


def test_api_never_claims_and_embedded_rollback(monkeypatch):
    from backend.main import create_app
    from backend.worker_main import serve
    with TestClient(create_app()) as client:
        assert client.get("/health").status_code == 200
        assert not hasattr(client.app.state, "worker_group")
    monkeypatch.setattr(settings, "worker_mode", "embedded")
    with pytest.raises(RuntimeError, match="external"):
        asyncio.run(serve())
    with TestClient(create_app()) as client:
        assert len(client.app.state.worker_group.tasks) == 4


@pytest.mark.asyncio
async def test_unexpected_poller_exit_stops_process_and_drains_siblings(monkeypatch):
    from backend import worker_main
    group = worker_runtime.WorkerGroup()

    async def ended():
        return None

    monkeypatch.setattr(group.storage, "run_forever", ended)
    monkeypatch.setattr(worker_runtime, "WorkerGroup", lambda: group)
    monkeypatch.setattr(worker_main, "_notify", lambda _: None)
    with pytest.raises(RuntimeError, match="unexpectedly"):
        await asyncio.wait_for(worker_main.consume(asyncio.Event()), 5)
    assert group.tasks == [] and group.workflow.is_stopping and group.ingestion.stopped


def test_relay_covers_upload_routes_but_not_management_or_progress():
    import re
    from backend.api import knowledge, materials, task_preparation, tasks
    from backend.services.worker_http import heavy

    def forwarded(method, path):
        return heavy({"type": "http", "method": method, "path": path})

    uploads = []
    for module in (tasks, task_preparation, materials, knowledge):
        for route in module.router.routes:
            if route.body_field and route.body_field.field_info.media_type == "multipart/form-data":
                path = re.sub(r"\{[^}]+\}", "example", route.path)
                uploads.append(path)
                assert forwarded("POST", path)
    assert len(uploads) >= 8
    assert forwarded("POST", "/experts/id/verify-image")
    assert not forwarded("GET", "/tasks/id")
    assert not forwarded("POST", "/tasks/id/stop")
    assert not forwarded("POST", "/api/admin/maintenance")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX host leases")
def test_weighted_budget_released_on_sigkill_and_torn_write(tmp_path):
    from backend.llm.host_capacity import HostCapacity
    directory = tmp_path / "capacity"
    code = """
import sys
from backend.llm.host_capacity import HostCapacity
cap = HostCapacity(sys.argv[1])
lease = cap.try_reserve_bytes("media", 70, lambda: 100)
assert lease
print('held', flush=True)
sys.stdin.read()
"""
    process = subprocess.Popen([sys.executable, "-c", code, str(directory)],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert process.stdout.readline().strip() == "held"
        capacity = HostCapacity(directory)
        assert capacity.try_reserve_bytes("model", 31, lambda: 100) is None
        assert capacity.try_reserve_bytes("media", 20, lambda: 100, limit=1) is None
        with capacity.try_reserve_bytes("model", 30, lambda: 100):
            assert capacity.try_reserve_bytes("model", 1, lambda: 100) is None
    finally:
        process.kill()
        process.wait(timeout=5)
    (directory / "model-peak-0.lock").write_bytes(b"[")
    with capacity.try_reserve_bytes("media", 100, lambda: 100):
        assert capacity.try_reserve_bytes("model", 1, lambda: 100) is None
    capacity.close()


def test_ancestor_limit_and_production_guard(tmp_path, monkeypatch):
    proc, root = tmp_path / "proc", tmp_path / "cg"
    (proc / "self").mkdir(parents=True)
    (proc / "self/cgroup").write_text("0::/slice/consumer")
    (root / "slice/consumer").mkdir(parents=True)
    (root / "cgroup.controllers").write_text("memory cpu")
    for path in [root / "slice", root / "slice/consumer"]:
        (path / "memory.high").write_text("max")
        (path / "memory.max").write_text("max")
    (root / "slice/memory.max").write_text("800")
    (root / "slice/memory.current").write_text("720")
    assert host_budget.cgroup_room(proc, root) == (80, 800)
    with pytest.raises(RuntimeError, match="dedicated"):
        host_budget.cgroup_room(proc, root, require_leaf=True)
    monkeypatch.setattr(settings, "runtime_environment", "production")
    monkeypatch.setattr(settings, "database_heavy", False)
    with pytest.raises(RuntimeError):
        host_budget.check_worker_limits()


@pytest.mark.asyncio
async def test_heavy_request_uses_private_socket_and_preserves_auth(monkeypatch):
    import httpx
    from backend.main import create_app
    from backend.services.worker_http import local_listener
    from backend.auth import create_token

    monkeypatch.setattr(host_budget, "headroom", lambda: 1024**3)

    app = create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as client:
        path = "/tasks/task/source-files/file/content"
        assert (await client.get(path)).status_code == 503
        assert (await client.get("/health")).status_code == 200
        async with local_listener(None):
            assert (await client.get(path)).status_code == 401
            owner, task, _ = _seed_operation()
            token = create_token(owner, "teacher")
            authorized = await client.get(f"/tasks/{task}/source-files/missing/content",
                                          headers={"Authorization": f"Bearer {token}"})
            assert authorized.status_code == 404
            assert (await client.post("/tasks/task/parse_submissions",
                                      files={"file": ("demo.txt", b"sample")})).status_code == 401
        from backend.services import worker_http
        observed = []

        def echo(_):
            async def worker(scope, receive, send):
                from starlette.requests import Request
                from starlette.responses import Response
                request = Request(scope, receive)
                observed.append((request.headers.get("authorization"), request.query_params["a"],
                                 request.headers.get("x-forwarded-for"), await request.body()))
                await Response(b"content", headers={"Cache-Control": "no-store"})(scope, receive, send)
            return worker

        monkeypatch.setattr(worker_http, "worker_app", echo)
        async with local_listener(None):
            response = await client.post("/tasks/task/parse_submissions?a=1%202", content=b"upload",
                                         headers={"Authorization": "Bearer fake", "X-Forwarded-For": "wrong"})
            assert response.content == b"content" and response.headers["cache-control"] == "no-store"
        assert observed == [("Bearer fake", "1 2", None, b"upload")]


@pytest.mark.asyncio
async def test_interrupted_request_is_sent_only_once():
    import httpx
    from backend.main import create_app
    from backend.services import worker_http
    calls = []

    async def disconnect(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        calls.append(1)
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_unix_server(disconnect, path=worker_http.socket_path())
    async with server, httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://api") as client:
        response = await client.post("/knowledge/search", json={"query": "sample"})
        assert response.status_code == 502 and response.json()["detail"]["code"] == "worker_response_interrupted"
        assert calls == [1]
    worker_http.socket_path().unlink(missing_ok=True)


def test_external_postgres_pool_has_a_hard_limit(monkeypatch):
    from backend.db import session
    monkeypatch.setattr(settings, "database_heavy", True)
    # Construct an offline engine, leaving the fixture's own engine untouched.
    monkeypatch.setattr(session, "_engine", None)
    monkeypatch.setattr(session, "_session_factory", None)
    monkeypatch.setattr(session, "_database_url", "")
    engine = session.configure_database("postgresql+psycopg:///offline_example")
    try:
        assert engine.pool.size() == 8 and engine.pool._max_overflow == 0
        assert engine.pool.timeout() == 3
    finally:
        engine.dispose()


def test_missing_metrics_cannot_grant_memory(monkeypatch):
    from backend.llm import concurrency
    monkeypatch.setattr(settings, "runtime_environment", "production")
    monkeypatch.setattr(concurrency, "read_memory", lambda: None)
    assert host_budget.try_reserve("model", 1) is None
