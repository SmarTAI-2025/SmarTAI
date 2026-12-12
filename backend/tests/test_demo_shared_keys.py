"""Exercise the private editor and the actual Demo provider against local HTTP fixtures."""
import asyncio
import json

import httpx
import pytest
from langchain_core.messages import HumanMessage
from sqlalchemy import select

from backend.config import settings
from backend.db.frontier_demo_models import FrontierDemoDailyUsageRecord
from backend.db.model_quota_models import SharedModelChargeRecord
from backend.db.models import AdminAuditLogRecord
from backend.db.session import session_scope
from backend.db.shared_key_models import SharedKey
from backend.llm import registry
from backend.llm.endpoint_policy import ProviderEndpointError
from backend.llm.managed_shared import ManagedSharedProvider
from backend.llm.providers import ProviderRequestError, VisionImage, build_provider
from backend.llm.registry import build_frontier_demo_registry
from backend.llm.request_timeouts import response_timeout_scope
from backend.services.shared_keys import DEMO_PRICE_VERSION, credential, inventory
from backend.tests.test_admin_shared_keys import PATH, change, keys  # noqa: F401
from backend.tests.test_admin_business_config import client, headers  # noqa: F401
from backend.tests.test_frontier_demo_session import FakeProvider, enabled, issue  # noqa: F401
from backend.tests.test_provider_response_deadlines import scheduler  # noqa: F401

DEMO_PATH = PATH + "?scope=demo"
MESSAGES = [HumanMessage(content="Synthetic Demo input")]
GOOGLE = "generativelanguage.googleapis.com"
RELAY = "gemini-relay.example"
MODEL = "gemini-3.5-flash-lite"
PUBLIC = "Gemini Demo"
TARIFF = {"input_rate": 10, "cached_rate": 2, "write_rate": 10, "output_rate": 20}
SUCCESS = {"modelVersion": MODEL, "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 20, "totalTokenCount": 30},
           "candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}]}


@pytest.fixture
def editor(keys, enabled, monkeypatch):
    monkeypatch.setattr(registry, "build_provider", lambda config: build_provider(config) if config.shared_model_id else FakeProvider(config))
    def view():
        response = keys.get(DEMO_PATH, headers=headers())
        assert response.status_code == 200
        return response.json()

    def write(action, **command):
        response = keys.post(DEMO_PATH, headers=headers(),
                             json={"expected_version": view()["version"], "command": {"action": action, **command}})
        assert response.status_code == 200, response.text
        return view()

    return view, write


def _add(write, connection, secret):
    return write("add", connection_id=connection, label=secret[-1], secret=secret, limit_cents=None)["keys"][-1]["id"]


def _publish(write, connection, key, **overrides):
    return write("publish", **{"connection_id": connection, "key_id": key, "model": MODEL,
                               "public_name": PUBLIC, "tariff": TARIFF, **overrides})


@pytest.fixture
def two_routes(editor, monkeypatch):
    from backend.api import experts

    view, write = editor
    monkeypatch.setattr(settings, "custom_provider_endpoints_enabled", True)
    monkeypatch.setattr(experts, "resolve_public_endpoint", lambda address: None)
    official = write("create_connection", label="Google", provider_type="gemini")["connections"][0]["id"]
    relay = write("create_connection", label="Relay", provider_type="gemini",
                  base_url=f"https://{RELAY}")["connections"][1]["id"]
    first, second = _add(write, official, "demo-key-a"), _add(write, relay, "demo-key-b")
    _publish(write, official, first)
    _publish(write, relay, second)
    return first, second


def test_demo_private_crud_isolated_and_legacy_key_never_reappears(keys, enabled, editor, monkeypatch):
    view, write = editor
    monkeypatch.setattr(settings, "shared_pool_quota_mode", "weekly_usd")
    platform = change(keys, {"action": "create_connection", "label": "Formal", "provider_type": "gemini"}, 0)
    assert platform.status_code == 200
    platform_id = keys.get(PATH, headers=headers()).json()["connections"][0]["id"]
    formal = change(keys, {"action": "add", "connection_id": platform_id, "label": "formal",
                           "secret": "formal-secret", "limit_cents": 500}, 1)
    assert formal.status_code == 200

    for client, expected in [(keys, 403), (enabled, 404)]:
        assert client.get(DEMO_PATH, headers=headers("teacher")).status_code == expected
    demo = issue(enabled)
    old = build_frontier_demo_registry(demo["user"]["id"]).pick_default()
    assert old.config.api_key == settings.gemini_api_key
    connection = write("create_connection", label="Demo", provider_type="gemini")["connections"][0]["id"]
    assert view()["demo_managed"] is False
    assert build_frontier_demo_registry(demo["user"]["id"]).pick_default().config.api_key == settings.gemini_api_key

    def invalid(**command):
        return keys.post(DEMO_PATH, headers=headers(),
                         json={"expected_version": view()["version"], "command": command}).status_code

    assert invalid(action="add", label="Cross", connection_id=platform_id, secret="demo-key-a", limit_cents=None) == 404
    assert invalid(action="reset_billing", id=keys.get(PATH, headers=headers()).json()["keys"][0]["id"]) == 404
    assert invalid(action="remove_connection", connection_id=platform_id) == 404
    assert change(keys, {"action": "remove_connection", "connection_id": connection}, 2).status_code == 404

    monkeypatch.setattr(settings, "shared_pool_quota_mode", "daily_estimated")
    row_id = _add(write, connection, "demo-key-a")
    assert view()["demo_managed"] is False
    write("set_enabled", id=row_id, enabled=False)
    _publish(write, connection, row_id)
    assert view()["demo_managed"] is False
    write("set_enabled", id=row_id, enabled=True)
    assert view()["demo_managed"] is True
    assert build_frontier_demo_registry(demo["user"]["id"]).pick_default().model == PUBLIC
    write("edit", id=row_id, label="replacement", limit_cents=None, secret="demo-key-z")
    with session_scope() as db:
        assert credential(db.get(SharedKey, row_id)) == "demo-key-z"
        assert [row.label for row in inventory(db)] == ["formal"]
        log = str([(row.action, row.before_state, row.after_state) for row in db.scalars(select(AdminAuditLogRecord))])
    assert "demo_key_edit" in log
    assert all(secret not in str(view()) + log for secret in ("demo-key-a", "demo-key-z", "formal-secret"))
    write("remove", id=row_id)
    write("remove_connection", connection_id=connection)
    assert view()["keys"] == [] and view()["demo_managed"] is True
    assert enabled.post("/auth/frontier-demo-session").json()["detail"]["code"] == "frontier_demo_provider_unavailable"
    with pytest.raises(ProviderRequestError, match="provider_capacity_unavailable"):
        asyncio.run(old.ainvoke(MESSAGES))
    assert old._provider.calls == 0


@pytest.mark.parametrize(("vendor", "model"), [("gemini", MODEL), ("openai", "gpt-6-luna")])
def test_copy_is_a_versioned_snapshot_and_can_be_edited_or_deleted(keys, enabled, editor, monkeypatch, vendor, model):
    view, write = editor
    monkeypatch.setattr(settings, "shared_pool_enabled", True)
    monkeypatch.setattr(settings, "shared_pool_quota_mode", "weekly_usd")
    monkeypatch.setattr(settings, "custom_provider_endpoints_enabled", True)
    from backend.api import experts
    monkeypatch.setattr(experts, "resolve_public_endpoint", lambda address: None)

    def platform_view():
        return keys.get(PATH, headers=headers()).json()

    def platform_write(action, **fields):
        state = platform_view()
        result = change(keys, {"action": action, **fields}, state["version"])
        assert result.status_code == 200, result.text
        return platform_view()

    conn = platform_write("create_connection", label="Formal", provider_type=vendor,
                          base_url=f"https://{RELAY}")["connections"][0]["id"]
    key = platform_write("add", connection_id=conn, label="Formal Key", secret="formal-only-secret",
                         limit_cents=10)["keys"][0]["id"]
    formal = _publish(platform_write, conn, key, model=model)
    original_offer = formal["keys"][0]["models"][0]
    stale = keys.post(DEMO_PATH, headers=headers(), json={"expected_version": 0, "command": {
        "action": "copy_model", "offer_id": original_offer["id"], "source_version": formal["version"] - 1,
    }})
    assert stale.status_code == 409
    assert view()["keys"] == []
    copied = write("copy_model", offer_id=view()["copy_sources"][0]["id"], source_version=formal["version"])
    copied_row = copied["keys"][0]
    copied_offer = copied_row["models"][0]
    assert copied_offer["id"] != original_offer["id"]
    assert copied_offer["tariff"] == original_offer["tariff"]
    assert copied_offer["public_name"] == original_offer["public_name"]
    assert copied_offer["model"] == model
    assert copied["connections"][0]["endpoint_identity"] == formal["connections"][0]["endpoint_identity"]
    assert copied_row["connection_id"] != conn and copied_row["id"] != key
    assert copied_row["limit_cents"] is None
    assert "formal-only-secret" not in str(copied)
    with session_scope() as db:
        original_key, copy_key = db.get(SharedKey, key), db.get(SharedKey, copied_row["id"])
        assert credential(copy_key) == credential(original_key)
        assert copy_key.ciphertext != original_key.ciphertext

    # Rename/reprice the Demo copy, then update its destination and credential.
    _publish(write, copied_row["connection_id"], copied_row["id"], offer_id=copied_offer["id"],
             public_name="Demo Only", tariff={**TARIFF, "output_rate": 33}, model=model)
    new_address = write("create_connection", label="Replacement", provider_type=vendor,
                        base_url="https://new-relay.example")["connections"][-1]["id"]
    rejected = keys.post(DEMO_PATH, headers=headers(), json={"expected_version": view()["version"], "command": {
        "action": "edit", "id": copied_row["id"], "label": "Demo", "limit_cents": None, "connection_id": new_address,
    }})
    assert rejected.status_code == 422
    write("edit", id=copied_row["id"], label="Demo", limit_cents=None, connection_id=new_address, secret="demo-only-secret")
    monkeypatch.setattr(settings, "shared_pool_enabled", False)
    demo = issue(enabled)
    models = enabled.get("/experts/available", headers={"Authorization": "Bearer " + demo["token"]}).json()
    assert [row["display_name"] for row in models] == ["Demo Only"]
    assert models[0]["base_url"] is None
    with session_scope() as db:
        assert credential(db.get(SharedKey, copied_row["id"])) == "demo-only-secret"
        assert credential(db.get(SharedKey, key)) == "formal-only-secret"
    write("unpublish", id=copied_offer["id"], key_id=copied_row["id"])
    write("remove", id=copied_row["id"])
    monkeypatch.setattr(settings, "shared_pool_enabled", True)
    assert platform_view() == formal


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "body", "switches"), [
    (400, {"error": {"details": [{"reason": "API_KEY_INVALID"}]}}, True),
    (402, {}, True),
    (429, {"error": {"message": "daily quota exceeded"}}, True),
    (403, {"error": {"code": "content_filter"}}, False),
    (502, {}, False),
])
async def test_ordered_failover_only_when_an_attempt_was_rejected(
    enabled, two_routes, monkeypatch, scheduler, status, body, switches,
):
    owner = issue(enabled)["user"]["id"]
    provider = build_frontier_demo_registry(owner).pick_default()
    calls = []

    def respond(request):
        if request.url.path.endswith(":countTokens"):
            return httpx.Response(200, json={"totalTokens": 10})
        calls.append((request.url.host, request.headers["x-goog-api-key"]))
        assert request.url.path == f"/v1beta/models/{MODEL}:generateContent"
        assert json.loads(request.content)["contents"][0]["parts"][0]["text"] == MESSAGES[0].content
        if request.url.host == GOOGLE:
            return httpx.Response(status, json=body)
        return httpx.Response(200, json=SUCCESS)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        async def transport(self):
            return http
        monkeypatch.setattr(ManagedSharedProvider, "_relay_client", transport)
        with response_timeout_scope(10, response_only=True) as scope:
            if switches:
                assert (await provider.ainvoke(MESSAGES)).content == "ok"
                assert scope.attempt_count == 2
            else:
                with pytest.raises(ProviderRequestError):
                    await provider.ainvoke(MESSAGES)
                assert scope.attempt_count == 1
        assert calls == [(GOOGLE, "demo-key-a"), *([(RELAY, "demo-key-b")] if switches else [])]
    with session_scope() as db:
        assert db.scalar(select(FrontierDemoDailyUsageRecord)).requests == 1
        charges = list(db.scalars(select(SharedModelChargeRecord).order_by(SharedModelChargeRecord.created_at)))
        assert {row.price_version for row in charges} == {DEMO_PRICE_VERSION}
        assert [row.state for row in charges] == (["released", "settled"] if switches else ["unknown" if status == 502 else "released"])
        if switches:
            assert charges[-1].shared_key_id == two_routes[1]
            assert charges[-1].cost_nano_usd == 500
            assert db.get(SharedKey, two_routes[1]).spent_nano_usd == 500


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["sequential", "round_robin"])
async def test_parallel_demo_sessions_share_load_and_recheck_key_rotation(
    enabled, editor, two_routes, monkeypatch, scheduler, mode,
):
    _, write = editor
    write("mode", mode=mode)
    monkeypatch.setattr(settings, "max_concurrent_llm_per_endpoint", 1)
    first, second = [build_frontier_demo_registry(issue(enabled)["user"]["id"]).pick_default() for _ in range(2)]
    arrived = asyncio.Event()
    drained = asyncio.Event()
    calls = []

    async def respond(request):
        if request.url.path.endswith(":countTokens"):
            return httpx.Response(200, json={"totalTokens": 10})
        calls.append((request.url.host, request.headers["x-goog-api-key"]))
        if len(calls) == 1:
            arrived.set()
            await drained.wait()
        else:
            parts = json.loads(request.content)["contents"][0]["parts"]
            assert parts[1]["inlineData"]["mimeType"] == "image/png"
            drained.set()
        return httpx.Response(200, json=SUCCESS)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        async def transport(self):
            return http
        monkeypatch.setattr(ManagedSharedProvider, "_relay_client", transport)
        async with asyncio.timeout(5):
            pending = asyncio.create_task(first.ainvoke(MESSAGES))
            try:
                await arrived.wait()
                assert (await second.ainvoke_vision("Synthetic image", [VisionImage(b"image", "image/png", "a.png")])).content == "ok"
                assert (await pending).content == "ok"
            finally:
                drained.set()
                await pending
        assert calls == [(GOOGLE, "demo-key-a"), (RELAY, "demo-key-b")]
        write("set_enabled", id=two_routes[0], enabled=False)
        write("edit", id=two_routes[1], label="rotated", limit_cents=None, secret="demo-key-c")
        assert (await first.ainvoke_vision("Rotated", [VisionImage(b"image", "image/png", "a.png")])).content == "ok"
        assert calls[-1] == (RELAY, "demo-key-c")


@pytest.mark.asyncio
async def test_key_disabled_during_authorization_is_never_sent(enabled, editor, two_routes, monkeypatch, scheduler):
    _, write = editor
    provider = build_frontier_demo_registry(issue(enabled)["user"]["id"]).pick_default()
    sent = []

    async def before_send():
        await asyncio.to_thread(write, "set_enabled", id=two_routes[0], enabled=False)

    def respond(request):
        if request.url.path.endswith(":countTokens"):
            return httpx.Response(200, json={"totalTokens": 10})
        sent.append(request.headers["x-goog-api-key"])
        return httpx.Response(200, json=SUCCESS)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        async def transport(self):
            return http
        monkeypatch.setattr(ManagedSharedProvider, "_relay_client", transport)
        with response_timeout_scope(10, response_only=True, before_send=before_send) as scope:
            assert (await provider.ainvoke(MESSAGES)).content == "ok"
            assert scope.attempt_count == 1
    assert sent == ["demo-key-b"]


@pytest.mark.asyncio
async def test_relay_setup_failure_switches_to_the_next_demo_key(enabled, editor, two_routes, monkeypatch, scheduler):
    _, write = editor
    write("reorder", ids=list(reversed(two_routes)))
    provider = build_frontier_demo_registry(issue(enabled)["user"]["id"]).pick_default()
    sent = []

    def respond(request):
        if request.url.path.endswith(":countTokens"):
            return httpx.Response(200, json={"totalTokens": 10})
        sent.append(request.headers["x-goog-api-key"])
        return httpx.Response(200, json=SUCCESS)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        async def transport(self):
            if RELAY in self._target_url:
                raise ProviderEndpointError("provider_endpoint_dns_failed")
            return http
        monkeypatch.setattr(ManagedSharedProvider, "_relay_client", transport)
        with response_timeout_scope(10, response_only=True) as scope:
            assert (await provider.ainvoke(MESSAGES)).content == "ok"
            assert scope.attempt_count == 1
    assert sent == ["demo-key-a"]


def test_demo_reset_only_restarts_the_selected_key(editor, two_routes, enabled):
    from backend.services.shared_keys import DEMO_POOL_ID, select_route
    from backend.services.shared_weekly_budget import finish, reserve
    from backend.tests.test_shared_weekly_budget import usage

    view, write = editor
    first, second = two_routes
    owner = issue(enabled)["user"]["id"]
    config = build_frontier_demo_registry(owner).pick_default().config

    def start(rejected_ids=()):
        route = select_route(config=config, scope=DEMO_POOL_ID, rejected_ids=rejected_ids)
        return reserve(owner, MODEL, 1000, key_route=route)[0]

    finish(owner, start(), usage=usage())
    previous = start()
    finish(owner, start([first]), usage=usage())
    start([first])
    before, other = view()["keys"]
    assert before["spent_usd"] > 0 and before["held_usd"] > 0 and other["id"] == second
    updated = write("reset_billing", id=first)["keys"]
    assert updated == [dict(before, spent_usd=0, held_usd=0), other]
    finish(owner, previous, usage=usage())
    assert view()["keys"] == updated
    finish(owner, start(), usage=usage())
    assert view()["keys"] == [dict(before, held_usd=0), other]
