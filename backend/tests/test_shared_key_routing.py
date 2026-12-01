"""Exercise the production guard, scheduler, SDK auth, and both quota dimensions."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest
from langchain_core.messages import HumanMessage
from openai import AsyncOpenAI
from sqlalchemy import select

from backend.config import settings
from backend.db.model_quota_models import SharedModelChargeRecord
from backend.db.session import session_scope
from backend.db.shared_key_models import SharedKey, SharedKeyPool
from backend.llm.registry import ExpertRegistry, SharedPoolLimitError
from backend.security import encrypt_secret
from backend.services.shared_keys import RouteChanged, select_route
from backend.services.shared_weekly_budget import finish, reserve
from backend.tests.test_admin_business_config import client
from backend.tests.test_provider_response_deadlines import scheduler
from backend.tests.test_shared_weekly_budget import usage


@pytest.fixture
def managed(client, monkeypatch):
    monkeypatch.setattr(settings, "openai_api_key", "")
    monkeypatch.setattr(settings, "shared_pool_enabled", True)
    monkeypatch.setattr(settings, "shared_pool_quota_mode", "weekly_usd")
    # Exercise guards captured by a legacy worker before migration. The new
    # teacher registry publishes only explicit offers, covered in managed tests.
    from backend.models import ProviderConfig
    from backend.services import shared_connections
    from backend.services.shared_keys import pool_identity
    def legacy_snapshot(owner=None):
        key = pool_identity()
        return [ProviderConfig(provider_type="openai", model="gpt-6-luna", api_key=key)] if key else []
    monkeypatch.setattr(shared_connections, "published_configs", legacy_snapshot)
    with session_scope() as session:
        session.add(SharedKeyPool(id="openai", mode="sequential", version=1))
        for position, identity in enumerate(("a", "b")):
            encrypted = encrypt_secret("test-only-" + identity, master_key=settings.provider_encryption_key,
                                       associated_data=f"shared-key/{identity}")
            session.add(SharedKey(id=identity, label=identity, enabled=True, position=position,
                                  ciphertext=encrypted.ciphertext, nonce=encrypted.nonce, limit_cents=1))


def test_cross_owner_holds_cutoff_unknown_idempotent_settlement(managed):
    route = select_route()
    def attempt(owner):
        try:
            charge, maximum = reserve(owner, "gpt-6.1-sol", 0, key_route=route)
            return owner, charge, maximum
        except RouteChanged:
            return None
    with ThreadPoolExecutor(2) as executor:
        winners = list(filter(None, executor.map(attempt, ("teacher", "other"))))
    assert len(winners) == 1
    owner, charge, maximum = winners[0]
    assert maximum == 1000
    finish(owner, charge)
    assert select_route().id == "b"
    finish(owner, charge, usage=usage())
    finish(owner, charge, usage=usage())
    assert select_route().id == "a"
    with session_scope() as session:
        row = session.get(SharedKey, "a")
        assert (row.spent_nano_usd, row.held_nano_usd) == (2770000, 0)


@pytest.mark.asyncio
async def test_round_robin_actual_sdk_authorization_and_no_fallback(managed, monkeypatch):
    with session_scope() as session:
        session.get(SharedKeyPool, "openai").mode = "round_robin"
    wire = []
    def handler(request):
        wire.append((request.url.path, request.headers["authorization"]))
        if request.url.path.endswith("/input_tokens"):
            return httpx.Response(200, json={"object": "response.input_tokens", "input_tokens": 1000})
        return httpx.Response(200, json={"id": "resp_fixture", "object": "response", "created_at": 1,
            "status": "completed", "model": "gpt-6-luna", "service_tier": "default", "usage": usage(),
            "output": [{"id": "msg", "type": "message", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "text": "ok", "annotations": []}]}]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        sdk = AsyncOpenAI(api_key="never-send-this", http_client=http)
        async def transport(self):
            return SimpleNamespace(root_async_client=sdk)
        from backend.llm.providers import OpenAIProvider
        monkeypatch.setattr(OpenAIProvider, "_get_client", transport)
        guards = [ExpertRegistry(shared_owner_id=owner).get("openai:gpt-6-luna") for owner in ("teacher", "other")]
        responses = await asyncio.gather(*(guard.ainvoke([HumanMessage(content="sample")], max_output_tokens=256)
                                           for guard in guards))
        assert [response.content for response in responses] == ["ok", "ok"]
        for suffix in ("/input_tokens", "/responses"):
            assert sorted(auth for path, auth in wire if path.endswith(suffix)) == ["Bearer test-only-a", "Bearer test-only-b"]
        with session_scope() as session:
            charges = session.scalars(select(SharedModelChargeRecord)).all()
            assert {(row.owner_id, row.shared_key_id) for row in charges} == {("teacher", "a"), ("other", "b")}
            for row in session.scalars(select(SharedKey)):
                row.enabled = False
        monkeypatch.setattr(settings, "openai_api_key", "never-resurrect-this")
        with pytest.raises(SharedPoolLimitError):
            await guards[0].ainvoke([HumanMessage(content="test")])
        assert len(wire) == 4
        assert not ExpertRegistry(shared_owner_id="teacher").uses_shared_pool()


def test_disabled_or_rotated_during_count_cannot_reserve(managed):
    route = select_route()
    with session_scope() as session:
        session.get(SharedKeyPool, "openai").version += 1
        session.get(SharedKey, route.id).enabled = False
    with pytest.raises(RouteChanged):
        reserve("teacher", "gpt-6-luna", 1000, key_route=route)
    assert select_route().id == "b"


@pytest.mark.asyncio
async def test_sequential_exact_input_crosses_key_threshold_without_paid_replay(managed, monkeypatch):
    # The first key still has funds but cannot pay for this particular input.
    with session_scope() as session:
        session.get(SharedKey, "a").spent_nano_usd = 9_999_999
    from backend.llm.providers import OpenAIProvider
    calls = []
    class SDK:
        def with_options(self, *, api_key, **options):
            async def count(**payload):
                calls.append((api_key, "count"))
                return SimpleNamespace(input_tokens=1000)
            async def create(**payload):
                calls.append((api_key, "create"))
                return SimpleNamespace(id="test", model="gpt-6-luna", service_tier="default",
                    usage=SimpleNamespace(model_dump=lambda: usage()), status="completed",
                    output_text="ok", output=[])
            return SimpleNamespace(responses=SimpleNamespace(input_tokens=SimpleNamespace(count=count), create=create))
    async def transport(self):
        return SimpleNamespace(root_async_client=SDK())
    monkeypatch.setattr(OpenAIProvider, "_get_client", transport)
    guard = ExpertRegistry(shared_owner_id="teacher").get("openai:gpt-6-luna")
    await guard.ainvoke([HumanMessage(content="sample")], max_output_tokens=200)
    assert calls == [("test-only-a", "count"), ("test-only-b", "count"), ("test-only-b", "create")]
    with session_scope() as session:
        ledger = session.scalars(select(SharedModelChargeRecord)).one()
        assert (ledger.shared_key_id, ledger.state) == ("b", "settled")


def test_noncredential_admin_edits_keep_confirmation_fingerprint(managed):
    from backend.services.shared_keys import pool_identity
    before = pool_identity()
    with session_scope() as session:
        pool = session.get(SharedKeyPool, "openai")
        pool.version += 1
        pool.mode = "round_robin"
        row = session.get(SharedKey, "a")
        row.limit_cents, row.position, row.label = 100, 3, "renamed"
    assert pool_identity() == before
    with session_scope() as session:
        session.get(SharedKey, "a").enabled = False
    assert pool_identity() != before


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["disable", "delete", "replace"])
async def test_admin_change_after_authorization_before_generation(managed, monkeypatch, action):
    from backend.llm.providers import OpenAIProvider
    from backend.llm.request_timeouts import response_timeout_scope
    wire = []
    def handler(request):
        wire.append((request.headers["authorization"], request.url.path))
        if request.url.path.endswith("input_tokens"):
            return httpx.Response(200, json={"object": "response.input_tokens", "input_tokens": 1000})
        return httpx.Response(200, json={"id": "fixture", "object": "response", "created_at": 1,
            "status": "completed", "model": "gpt-6-luna", "service_tier": "default", "usage": usage(),
            "output": [{"id": "m", "type": "message", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "text": "ok", "annotations": []}]}]})
    async def change_before_dispatch():
        with session_scope() as session:
            session.get(SharedKeyPool, "openai").version += 1
            row = session.get(SharedKey, "a")
            if action == "disable":
                row.enabled = False
            elif action == "delete":
                session.delete(row)
            else:
                encrypted = encrypt_secret("replacement", master_key=settings.provider_encryption_key,
                                           associated_data="shared-key/a")
                row.ciphertext, row.nonce = encrypted.ciphertext, encrypted.nonce
    sends = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        sdk = AsyncOpenAI(api_key="unused", http_client=http)
        async def transport(self):
            return SimpleNamespace(root_async_client=sdk)
        monkeypatch.setattr(OpenAIProvider, "_get_client", transport)
        guard = ExpertRegistry(shared_owner_id="teacher").get("openai:gpt-6-luna")
        with response_timeout_scope(10, response_only=True, before_send=change_before_dispatch,
                                    on_send=lambda: sends.append(True)) as scope:
            await guard.ainvoke([HumanMessage(content="sample")], max_output_tokens=256)
            assert scope.attempt_count == 1 and not scope.submission_may_exist
    replacement = "Bearer replacement" if action == "replace" else "Bearer test-only-b"
    assert wire == [("Bearer test-only-a", "/v1/responses/input_tokens"),
                    (replacement, "/v1/responses/input_tokens"), (replacement, "/v1/responses")]
    assert sends == [True]
    with session_scope() as session:
        states = sorted(row.state for row in session.scalars(select(SharedModelChargeRecord)))
        assert states == ["released", "settled"]
        assert all(row.held_nano_usd == 0 for row in session.scalars(select(SharedKey)))


def test_adopting_deployment_key_requires_explicit_publication(client, monkeypatch):
    monkeypatch.setattr(settings, "shared_pool_enabled", True)
    monkeypatch.setattr(settings, "shared_pool_quota_mode", "weekly_usd")
    monkeypatch.setattr(settings, "openai_api_key", "test-deployment")
    assert not ExpertRegistry(shared_owner_id="teacher").list_available()
    with session_scope() as session:
        session.add(SharedKeyPool(id="openai", version=1, mode="round_robin"))
        session.add(SharedKey(id="environment", label="renamed", position=0, limit_cents=2, enabled=True))
    assert not ExpertRegistry(shared_owner_id="teacher").list_available()
    assert select_route().id == "environment"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage, status, code, switch", [
    ("input_tokens", 402, "billing_hard_limit_reached", True),
    ("responses", 429, "insufficient_quota", True),
    ("responses", 429, "rate_limit_exceeded", False),
    ("responses", 500, "insufficient_quota", False),
    ("responses", None, None, False),
])
async def test_only_definite_credit_rejection_advances(managed, scheduler, monkeypatch, failure_stage, status, code, switch):
    from openai import APIError
    from backend.llm.providers import OpenAIProvider
    from backend.services.shared_keys import pool_identity
    identity = pool_identity()
    wire = []
    def handler(request):
        stage = request.url.path.split("/")[-1]
        key = request.headers["authorization"].split("-")[-1]
        wire.append((key, stage))
        if key == "a" and stage == failure_stage:
            if status is None:
                raise httpx.ReadTimeout("synthetic")
            return httpx.Response(status, json={"error": {"code": code, "message": "synthetic"}})
        if stage == "input_tokens":
            return httpx.Response(200, json={"object": "response.input_tokens", "input_tokens": 1000})
        return httpx.Response(200, json={"id": "resp", "object": "response", "created_at": 1,
            "status": "completed", "model": "gpt-6-luna", "service_tier": "default", "usage": usage(),
            "output": []})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        sdk = AsyncOpenAI(api_key="unused", http_client=http)
        async def transport(self):
            return SimpleNamespace(root_async_client=sdk)
        monkeypatch.setattr(OpenAIProvider, "_get_client", transport)
        guard = ExpertRegistry(shared_owner_id="teacher").get("openai:gpt-6-luna")
        call = guard.ainvoke([HumanMessage(content="sample")], max_output_tokens=256)
        if switch:
            await call
        else:
            with pytest.raises(APIError):
                await call
    with session_scope() as session:
        first = session.get(SharedKey, "a")
        assert first.upstream_exhausted is switch
        assert first.spent_nano_usd == 0
        if status in {402, 429}:
            assert first.held_nano_usd == 0
        else:
            assert first.held_nano_usd > 0
        charges = list(session.scalars(select(SharedModelChargeRecord)))
        assert sum(row.state == "settled" for row in charges) == int(switch)
    assert [stage for key, stage in wire if key == "b"] == (["input_tokens", "responses"] if switch else [])
    assert select_route().id == ("b" if switch else "a")
    assert pool_identity() == identity


def test_late_upstream_error_cannot_suspend_replacement(managed):
    from backend.services.shared_keys import mark_upstream_exhausted
    route = select_route()
    with session_scope() as session:
        session.get(SharedKeyPool, "openai").version += 1
        row = session.get(SharedKey, route.id)
        encrypted = encrypt_secret("new-key", master_key=settings.provider_encryption_key, associated_data="shared-key/a")
        row.ciphertext, row.nonce = encrypted.ciphertext, encrypted.nonce
    mark_upstream_exhausted(route)
    assert select_route().secret == "new-key"


@pytest.mark.parametrize("rejected", [True, False])
def test_closure_drops_personal_ledger_and_reconciles_key_once(managed, client, monkeypatch, tmp_path, rejected):
    from backend.api.admin_accounts import router
    from backend.db.models import UserRecord
    from backend.db.shared_key_models import ClosedAccountKeyHold
    from backend.services.account_closure import process_one_closure
    from backend.services.model_quota import ModelQuotaError
    from backend.storage.local import LocalStorage
    from backend.tests.test_admin_business_config import headers
    client.app.include_router(router)
    monkeypatch.setattr("backend.services.account_closure.get_storage", lambda: LocalStorage(tmp_path))
    route = select_route()
    charge, _ = reserve("teacher", "gpt-6-luna", 1000, key_route=route)
    response = client.post("/admin/users/teacher/closure", headers=headers(), json={
        "mode": "normal", "reason": "test", "confirm_username": "teacher"})
    assert response.status_code == 202
    assert process_one_closure(raise_errors=True)
    with session_scope() as session:
        assert session.get(UserRecord, "teacher") is None and session.get(SharedModelChargeRecord, charge) is None
        hold = session.scalars(select(ClosedAccountKeyHold)).one()
        assert hold.id != charge and hold.key_id == "a"
        held = hold.reserved_nano_usd
    with pytest.raises(ModelQuotaError):
        finish("other", charge, rejected=True)
    with pytest.raises(ModelQuotaError):
        finish("teacher", charge)  # An ambiguous outcome keeps the full anonymous hold.
    with session_scope() as session:
        assert session.get(SharedKey, "a").held_nano_usd == held > 0
    for _ in range(2):
        with pytest.raises(ModelQuotaError, match="model_quota_owner_unavailable"):
            finish("teacher", charge, usage=None if rejected else usage(), rejected=rejected)
    with session_scope() as session:
        assert session.scalars(select(ClosedAccountKeyHold)).first() is None
        key = session.get(SharedKey, "a")
        assert (key.held_nano_usd, key.spent_nano_usd) == (0, 0 if rejected else 139500)
