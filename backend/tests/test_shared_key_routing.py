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
from backend.tests.test_shared_weekly_budget import usage


@pytest.fixture
def managed(client, monkeypatch):
    monkeypatch.setattr(settings, "openai_api_key", "")
    monkeypatch.setattr(settings, "shared_pool_enabled", True)
    monkeypatch.setattr(settings, "shared_pool_quota_mode", "weekly_usd")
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
