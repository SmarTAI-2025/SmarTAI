"""End-to-end administration, publication, dispatch and metering with a controlled upstream."""
from copy import deepcopy
from datetime import datetime
from io import BytesIO
from random import Random
import asyncio
import json

import httpx
import pytest
from langchain_core.messages import HumanMessage
from PIL import Image

from backend.config import settings
from backend.db.models import SharedProviderImageRecord
from backend.db.model_quota_models import SharedModelChargeRecord
from backend.db.session import session_scope
from backend.db.shared_image_repository import shared_image_fingerprint, shared_text_evidence
from backend.llm.managed_shared import ManagedSharedProvider, normalized_usage
from backend.llm.providers import VisionImage
from backend.llm.registry import ExpertRegistry, SharedPoolLimitError
from backend.services.model_quota import ModelQuotaError
from backend.services.shared_weekly_budget import actual_charge, weekly_usage
from backend.tests.test_admin_business_config import client, headers, save
from backend.tests.test_admin_shared_keys import keys, PATH, change
from backend.tests.test_provider_response_deadlines import scheduler  # noqa: F401

PRICE = dict(input_rate=100, cached_rate=20, write_rate=150, output_rate=500)


@pytest.fixture
def admin(keys, monkeypatch):
    monkeypatch.setattr(settings, "shared_pool_enabled", True)
    def view():
        return keys.get(PATH, headers=headers()).json()
    def write(action, **data):
        result = change(keys, {"action": action, **data}, view()["version"])
        assert result.status_code == 200, result.text
        return view()
    return view, write


def add(admin, provider="openai", label="private", count=1):
    view, write = admin
    result = write("create_connection", label=label, provider_type=provider)
    conn = next(c for c in result["connections"] if c["label"] == label)
    ids = []
    for i in range(count):
        name = label + str(i)
        state = write("add", connection_id=conn["id"], label=name, secret="synthetic-" + name, limit_cents=None)
        ids.append(next(k["id"] for k in state["keys"] if k["label"] == name))
    return conn["id"], ids


def publish(admin, conn, key, model="gpt-5.2", effort=None, public="Shared model", *, tariff=PRICE):
    view, write = admin
    state = write("publish", connection_id=conn, key_id=key, model=model,
                  public_name=public, reasoning_effort=effort, tariff=tariff)
    return next(m["id"] for c in state["connections"] if c["id"] == conn for m in c["models"]
                if m["model"] == model and m["reasoning_effort"] == effort)


def registry():
    return ExpertRegistry(shared_owner_id="teacher")


def options():
    return registry().list_configs()


def test_four_decimal_tariff_is_saved_reserved_and_settled(admin, keys):
    from backend.db.shared_key_models import SharedKey
    from backend.services.shared_keys import NANO_PER_CENT, select_route
    from backend.services.shared_weekly_budget import finish, reserve
    from backend.tests.test_shared_weekly_budget import usage

    view, write = admin
    connection, (key,) = add(admin)
    tariff = dict(input_rate=90, cached_rate=9, write_rate=112.5, output_rate=450.1)
    command = dict(action="publish", connection_id=connection, key_id=key, model="gpt-5.2",
                   public_name="Shared model", tariff=tariff)
    bad = change(keys, {**command, "tariff": {**tariff, "write_rate": 112.55}}, view()["version"])
    assert bad.status_code == 422
    published = write(**command)["connections"][0]["models"][0]
    assert published["tariff"] == {**tariff, "served_model": None}
    route = select_route(config=registry().get(published["id"]).config)

    with session_scope() as session:
        row = session.get(SharedKey, key)
        row.limit_cents = 1
        row.spent_nano_usd = NANO_PER_CENT - 8327

    charge, output_budget = reserve("teacher", "gpt-5.2", 2, key_route=route, max_output_tokens=32)
    assert output_budget == 18
    with session_scope() as session:
        assert session.get(SharedModelChargeRecord, charge).reserved_nano_usd == 8327
    finish("teacher", charge, usage=usage(inputs=2, outputs=0, cached=0, written=2))
    with session_scope() as session:
        assert session.get(SharedModelChargeRecord, charge).cost_nano_usd == 225
        assert session.get(SharedKey, key).held_nano_usd == 0

    charge, _ = reserve("teacher", "gpt-5.2", None, key_route=route, max_output_tokens=3)
    with session_scope() as session:
        assert session.get(SharedModelChargeRecord, charge).reserved_nano_usd == 1351
    finish("teacher", charge, usage=usage(inputs=1, outputs=1, cached=0, written=1))
    with session_scope() as session:
        assert session.get(SharedModelChargeRecord, charge).cost_nano_usd == 563
        assert session.get(SharedKey, key).held_nano_usd == 0


def test_tiered_tariff_is_saved_and_constrains_output_using_the_frozen_price(admin, keys):
    from backend.db.shared_key_models import SharedKey
    from backend.services.shared_keys import NANO_PER_CENT, select_route
    from backend.services.shared_weekly_budget import finish, reserve
    from backend.tests.test_shared_weekly_budget import usage

    view, write = admin
    connection, (key,) = add(admin)
    low = {**PRICE, "write_rate": 112.5, "output_rate": 10, "max_input_tokens": 20, "max_output_tokens": 16,
           "cache_write_rates": {"30m": 112.5, "12h": 225}, "request_fee_nano_usd": 7}
    fee = {**PRICE, "output_rate": 1000, "context_tiers": [low]}
    command = dict(action="publish", connection_id=connection, key_id=key, model="gpt-5.2", public_name="Shared model")
    for unmatched in (PRICE, low):
        bad = change(keys, {**command, "tariff": {**fee, "context_tiers": [low, unmatched]}}, view()["version"])
        assert bad.status_code == 422
    published = write(**command, tariff=fee)["connections"][0]["models"][0]
    assert published["tariff"] == {**fee, "served_model": None}
    route = select_route(config=registry().get(published["id"]).config)
    with session_scope() as session:
        row = session.get(SharedKey, key)
        row.limit_cents = 1
        row.spent_nano_usd = NANO_PER_CENT - 10_000

    charge, max_output = reserve("teacher", "gpt-5.2", 2, key_route=route, max_output_tokens=20)
    assert max_output == 16
    with session_scope() as session:
        assert session.get(SharedModelChargeRecord, charge).reserved_nano_usd == 617
    write(**command, tariff={**fee, "context_tiers": [{**low, "request_fee_nano_usd": 9999}]})
    measured = usage(inputs=2, outputs=16, cached=0, written=2)
    measured["input_tokens_details"]["cache_write_tokens_details"] = {"ttl_30m_tokens": 1, "ttl_12h_tokens": 1}
    finish("teacher", charge, usage=measured)
    with session_scope() as session:
        row = session.get(SharedModelChargeRecord, charge)
        assert row.cost_nano_usd == 505
        assert session.get(SharedKey, key).held_nano_usd == 0


@pytest.mark.parametrize(("input_count", "split_cost", "aggregate_cost"), [
    (272_000, 24_481_170, 24_481_022), (272_001, 48_961_620, 48_961_320),
])
def test_relay_gpt_cache_lifetimes_and_long_context(input_count, split_cost, aggregate_cost):
    model = "gpt-6-luna"
    short = dict(input_rate=90, cached_rate=9, write_rate=100.5, output_rate=450,
                 max_input_tokens=272_000, cache_write_rates={"30m": 112.5, "12h": 225})
    tariff = dict(input_rate=180, cached_rate=18, write_rate=200, output_rate=675,
                  context_tiers=[short], cache_write_rates={"30m": 225, "12h": 450})
    details = {"cached_tokens": 10, "cache_write_tokens": 3,
               "cache_write_tokens_details": {"ttl_30m_tokens": 2, "ttl_12h_tokens": 1}}
    body = {"model": model + "-2026-11-16", "usage": {"prompt_tokens": input_count,
            "completion_tokens": 4, "total_tokens": input_count + 4, "prompt_tokens_details": details}}
    measured = normalized_usage("openai_chat_completions", body, model, tariff)
    cost, facts = actual_charge(model, measured, tariff)
    assert cost == split_cost
    assert facts["cache_write_tokens_details"] == {"ttl_30m_tokens": 2, "ttl_12h_tokens": 1}

    del details["cache_write_tokens_details"]
    measured = normalized_usage("openai_chat_completions", body, model, tariff)
    cost, facts = actual_charge(model, measured, tariff)
    assert cost == aggregate_cost
    assert facts["cache_write_tokens"] == 3
    assert "cache_write_tokens_details" not in facts

    details["cache_write_tokens_details"] = {"ttl_30m_tokens": 2}
    with pytest.raises(ModelQuotaError, match="shared_pool_usage_unavailable"):
        normalized_usage("openai_chat_completions", body, model, tariff)


@pytest.mark.parametrize(("protocol", "usage_fields"), [
    ("anthropic_messages", {
        "input_tokens": 6, "output_tokens": 5, "cache_read_input_tokens": 4,
        "cache_creation_input_tokens": 3, "cache_creation": {"ephemeral_5m_input_tokens": 1, "ephemeral_1h_input_tokens": 2},
    }),
    ("openai_chat_completions", {
        "prompt_tokens": 13, "completion_tokens": 5, "total_tokens": 18,
        "prompt_tokens_details": {"cached_tokens": 4, "cache_creation_input_tokens": 3, "cache_write_tokens": 3,
                                  "cache_creation": {"ephemeral_5m_input_tokens": 1, "ephemeral_1h_input_tokens": 2}},
    }),
])
def test_ephemeral_writes_on_native_and_compatible_messages(protocol, usage_fields):
    tariff = {**PRICE, "cache_write_rates": {"5m": 125, "1h": 200}}
    measured = normalized_usage(protocol, {"model": "m", "usage": usage_fields}, "m", tariff)
    cost, facts = actual_charge("m", measured, tariff)
    assert cost == 3705
    assert facts["cache_write_tokens"] == 3 and facts["input_tokens"] == 13
    assert facts["cache_write_tokens_details"] == {"ttl_5m_tokens": 1, "ttl_1h_tokens": 2}

    aggregate = deepcopy(usage_fields)
    details = aggregate.get("prompt_tokens_details", aggregate)
    del details["cache_creation"]
    measured = normalized_usage(protocol, {"model": "m", "usage": aggregate}, "m", tariff)
    cost, facts = actual_charge("m", measured, tariff)
    assert cost == 3630 and facts["cache_write_tokens"] == 3
    assert "cache_write_tokens_details" not in facts


def test_disagreeing_cache_write_counts_cannot_be_settled():
    details = {"cached_tokens": 4, "cache_creation_input_tokens": 2, "cache_write_tokens": 3,
               "cache_creation": {"ephemeral_5m_input_tokens": 1, "ephemeral_1h_input_tokens": 2}}
    body = {"model": "m", "usage": {"prompt_tokens": 13, "completion_tokens": 5, "total_tokens": 18,
            "prompt_tokens_details": details}}
    with pytest.raises(ModelQuotaError, match="shared_pool_usage_unavailable"):
        normalized_usage("openai_chat_completions", body, "m", PRICE)


def test_gemini_tier_includes_cached_prompt_and_reasoning_in_the_thresholds():
    tier = {**PRICE, "max_input_tokens": 32, "max_output_tokens": 16}
    tariff = {**PRICE, "input_rate": 1000, "context_tiers": [tier]}
    body = {"modelVersion": "m", "usageMetadata": {"promptTokenCount": 32, "cachedContentTokenCount": 2,
            "candidatesTokenCount": 12, "thoughtsTokenCount": 4, "totalTokenCount": 48}}
    measured = normalized_usage("gemini_generate_content", body, "m", tariff)
    assert actual_charge("m", measured, tariff)[0] == 11040
    body["usageMetadata"].update(thoughtsTokenCount=5, totalTokenCount=49)
    measured = normalized_usage("gemini_generate_content", body, "m", tariff)
    assert actual_charge("m", measured, tariff)[0] == 38540


def test_exact_key_offers_and_privacy(admin):
    view, write = admin
    conn, (first, second) = add(admin, count=2)
    assert options() == []
    a = publish(admin, conn, first)
    b = publish(admin, conn, second, effort="high")
    assert [r["provider_id"] for r in options()] == [a]
    public = json.dumps(options())
    for secret in ("synthetic-", "private", "api.openai.com", "gpt-5.2", "openai_chat", conn):
        assert secret not in public
    write("mode", mode="round_robin")
    assert {r["provider_id"] for r in options()} == {a, b}
    other, (third,) = add(admin, label="elsewhere")
    c = publish(admin, other, third)
    reg = registry()
    assert len({shared_text_evidence("teacher", reg.get(i).config).provider_type for i in (a,b,c)}) == 3
    write("set_offer", id=first, model_id=a, enabled=False)
    write("set_enabled", id=third, enabled=False)
    assert [r["provider_id"] for r in options()] == [b]
    write("remove", id=second)
    assert options() == []
    with session_scope() as session:
        w = weekly_usage(session, "teacher")
        assert w["remaining_usd"] == w["limit_usd"] == 0


def test_multiple_models_on_one_key_and_dispatch_kill_switch(admin, monkeypatch):
    from backend.services.shared_keys import check_dispatch_route, select_route

    _, write = admin
    connection, (key,) = add(admin)
    first = publish(admin, connection, key, public="First")
    second = publish(admin, connection, key, model="gpt-4.1", public="Second")
    assert {o["provider_id"] for o in options()} == {first, second}
    write("set_offer", id=key, model_id=second, enabled=False)
    assert [o["provider_id"] for o in options()] == [first]
    route = select_route(config=registry().get(first).config)
    monkeypatch.setattr(settings, "shared_pool_enabled", False)
    with pytest.raises(ModelQuotaError, match="shared_pool_disabled"):
        check_dispatch_route(route)


def test_expiry_inheritance_and_last_microsecond(admin, client):
    conn, (key,) = add(admin)
    publish(admin, conn, key)
    assert save(client, {"shared_pool_valid_through":"2026-11-30"}).status_code == 200
    def allowance(time):
        with session_scope() as session:
            return weekly_usage(session, "teacher", now=datetime.fromisoformat(time))["remaining_usd"]
    assert allowance("2026-11-30T15:59:59.999999+00:00") == 5
    assert allowance("2026-11-30T16:00:00+00:00") == 0
    assert save(client, {"shared_pool_valid_through": ""}, user="teacher").status_code == 200
    assert allowance("2026-12-01T00:00:00+00:00") == 5
    assert save(client, {"shared_pool_valid_through": None}, user="teacher").status_code == 200
    assert allowance("2026-12-01T00:00:00+00:00") == 0


@pytest.mark.parametrize("provider,model,effort,body,expected", [
    ("openai","gpt-5.2","high", {"choices":[{"message":{"content":"OK"},"finish_reason":"stop"}],
        "usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15,
                 "prompt_tokens_details":{"cached_tokens":4}}}, 3180),
    ("anthropic","claude-sonnet-5","high", {"content":[{"type":"text","text":"OK"}],"stop_reason":"end_turn",
        "usage":{"input_tokens":6,"cache_read_input_tokens":4,"cache_creation_input_tokens":3,"output_tokens":5}},3630),
    ("gemini","gemini-3.8-flash","low", {"candidates":[{"content":{"parts":[{"text":"OK"}]},"finishReason":"STOP"}],
        "usageMetadata":{"promptTokenCount":10,"cachedContentTokenCount":4,"thoughtsTokenCount":5,
                         "candidatesTokenCount":2,"totalTokenCount":17}},4180),
])
@pytest.mark.asyncio
async def test_real_protocol_rotation_and_settlement(admin, monkeypatch, scheduler, provider, model, effort, body, expected):
    from sqlalchemy import select
    view, write = admin
    conn, (a,b) = add(admin, provider=provider, count=2)
    identity = publish(admin,conn,a,model,effort)
    write("set_offer", id=b, model_id=identity, enabled=True)
    write("mode", mode="round_robin")
    calls, counts = [], []
    async def upstream(request):
        if request.url.path.endswith(("/input_tokens", "/count_tokens", ":countTokens")):
            payload = json.loads(request.content)
            if provider == "openai":
                assert payload["input"] == [{"role":"user","content":"hello"}]
            elif provider == "anthropic":
                assert payload["messages"][0]["content"][0]["text"] == "hello" and "max_tokens" not in payload
            else:
                assert payload["generateContentRequest"]["contents"][0]["parts"] == [{"text":"hello"}]
            counts.append(request.url.path)
            return httpx.Response(200, json={"totalTokens" if provider == "gemini" else "input_tokens": 10})
        headers = request.headers
        calls.append((headers.get("authorization") or headers.get("x-api-key") or headers.get("x-goog-api-key"),
                      json.loads(request.content)))
        name = "modelVersion" if provider == "gemini" else "model"
        return httpx.Response(200,json={**body, name:model})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        async def transport(self):
            return http
        monkeypatch.setattr(ManagedSharedProvider, "_relay_client", transport)
        for owner in ("teacher", "other"):
            p = ExpertRegistry(shared_owner_id=owner).get(identity)
            response = await p.ainvoke([HumanMessage(content="hello")])
            assert response.content == "OK" and response.model == "Shared model"
        assert calls[0][0] != calls[1][0]
        payload = calls[0][1]
        if provider == "gemini":
            assert payload["generationConfig"] == {"thinkingConfig":{"thinkingLevel":"LOW"}}
        elif provider == "anthropic":
            assert payload["output_config"] == {"effort":"high"}
        else:
            assert payload["reasoning_effort"] == "high"
            assert "max_completion_tokens" not in payload
        with session_scope() as session:
            charges = session.scalars(select(SharedModelChargeRecord)).all()
            assert {r.cost_nano_usd for r in charges} == {expected}
            assert {r.shared_key_id for r in charges} == {a,b}
        write("set_offer", id=b, model_id=identity, enabled=False)
        write("remove", id=a)
        with pytest.raises(SharedPoolLimitError):
            await p.ainvoke([HumanMessage(content="stale")])
        assert len(counts) == len(calls) == 2


@pytest.mark.parametrize("usage", [{}, {"prompt_tokens":False,"completion_tokens":3,"total_tokens":3},
                                 {"prompt_tokens":4,"completion_tokens":3,"total_tokens":6},
                                 {"prompt_tokens":4,"completion_tokens":3,"total_tokens":7,"prompt_cache_hit_tokens":5}])
def test_unknown_usage_is_not_free(usage):
    with pytest.raises(ModelQuotaError):
        facts = normalized_usage("openai_chat_completions", {"model":"m","usage":usage}, "m", PRICE)
        actual_charge("m",facts,PRICE)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "incomplete_response", "cancel_in_queue"])
async def test_generation_timing_matches_charge_and_transport(admin, scheduler, monkeypatch, caplog, outcome):
    from contextlib import asynccontextmanager
    import httpcore
    from sqlalchemy import select
    from backend.llm import shared_request_timing, shared_token_count
    from backend.services.workflow_deadlines import processing_budget, QUESTION_STEM_SAVE_OPERATION

    conn, (key,) = add(admin)
    identity = publish(admin, conn, key)
    now = 0
    monkeypatch.setattr(shared_request_timing, "monotonic", lambda: now)
    caplog.set_level("INFO", logger=shared_request_timing.__name__)
    lease = scheduler.lease

    @asynccontextmanager
    async def delayed_lease(**kwargs):
        nonlocal now
        now += 450
        if outcome == "cancel_in_queue":
            raise asyncio.CancelledError
        async with lease(**kwargs):
            yield

    monkeypatch.setattr(scheduler, "lease", delayed_lease)
    async def no_count(*args):
        return None
    monkeypatch.setattr(shared_token_count, "count_free_input", no_count)
    body = json.dumps({"model": "gpt-5.2", "choices": [{"message": {"content": "private answer"}}],
                       "usage": {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4,
                                 "prompt_tokens_details": {"cached_tokens": 0}}}).encode()

    # Exercise HTTPX and httpcore's actual write/body events without a network call.
    class Stream(httpcore.AsyncMockStream):
        async def read(self, *args, **kwargs):
            nonlocal now
            now += 10
            return await super().read(*args, **kwargs)

    class Network(httpcore.AsyncMockBackend):
        async def connect_tcp(self, *args, **kwargs):
            nonlocal now
            now += 3
            headers = f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n".encode()
            return Stream([headers, body if outcome == "success" else b""])

    transport = httpx.AsyncHTTPTransport()
    transport._pool = httpcore.AsyncConnectionPool(network_backend=Network([]))
    async with httpx.AsyncClient(transport=transport) as http:
        async def client(self):
            return http
        monkeypatch.setattr(ManagedSharedProvider, "_relay_client", client)
        async with processing_budget("test-save-job", kind=QUESTION_STEM_SAVE_OPERATION):
            call = registry().get(identity).ainvoke([HumanMessage(content="private question")])
            if outcome == "cancel_in_queue":
                with pytest.raises(asyncio.CancelledError):
                    await call
            elif outcome == "incomplete_response":
                with pytest.raises(SharedPoolLimitError):
                    await call
            else:
                assert (await call).content == "private answer"
    with session_scope() as session:
        charge = session.scalars(select(SharedModelChargeRecord)).one()
        charge_id = charge.id
        assert charge.state == {"success": "settled", "incomplete_response": "unknown",
                                "cancel_in_queue": "released"}[outcome]
    messages = [r.getMessage() for r in caplog.records if r.name == shared_request_timing.__name__]
    fields = [dict(item.split("=", 1) for item in message.split()[1:]) for message in messages]
    phases = ["reserved", "capacity_wait_started"]
    if outcome == "cancel_in_queue":
        phases.append("cancelled")
    else:
        phases += ["capacity_acquired", "http_started", "request_body_sent"]
        phases += (["response_received", "finished"] if outcome == "success"
                   else ["http_response_incomplete", "failed"])
    assert [entry["phase"] for entry in fields] == phases
    assert {entry["charge_id"] for entry in fields} == {charge_id}
    assert {entry["job_id"] for entry in fields} == {"test-save-job"}
    assert all(int(entry["unix_ms"]) > 0 for entry in fields)
    assert float(fields[2]["previous_ms"]) == 450_000
    if outcome != "cancel_in_queue":
        sent, received_or_failed = fields[4:6]
        assert float(sent["previous_ms"]) == 3_000
        assert float(received_or_failed["previous_ms"]) == 20_000
    if outcome == "success":
        assert received_or_failed["http_status"] == "200"
    assert all(value not in " ".join(messages) for value in ("private", "synthetic-", "Authorization"))


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["http11", "http2"])
async def test_only_completed_generation_upload_marks_request_sent(caplog, protocol):
    from types import SimpleNamespace
    from backend.llm import shared_request_timing

    caplog.set_level("INFO", logger=shared_request_timing.__name__)
    timing = shared_request_timing.SharedRequestTiming("test-charge")
    for method, last_event in [(b"CONNECT", "complete"), (b"POST", "failed")]:
        await timing.trace(f"{protocol}.send_request_body.started", {"request": SimpleNamespace(method=method)})
        await timing.trace(f"{protocol}.send_request_body.{last_event}", {})
    assert "request_body_sent" not in caplog.text
    await timing.trace(f"{protocol}.send_request_body.started", {"request": SimpleNamespace(method=b"POST")})
    await timing.trace(f"{protocol}.send_request_body.complete", {})
    assert "phase=request_body_sent" in caplog.text


@pytest.mark.parametrize(("requested", "returned", "configured", "valid"), [
    ("gpt-6.1-terra", "gpt-6.1-terra-2026-10-26", None, True),
    ("gpt-6.1-terra", "gpt-6.1-terra", None, True),
    ("gpt-6.1-terra", "gpt-6.1-terra-mini-2026-10-26", None, False),
    ("gpt-6.1-terra", "gpt-6.1-terra-2026-02-30", None, False),
    ("gpt-6.1-terra", "gpt-6.1-terra-20261026", None, False),
    ("gpt-6.1-terra", None, None, False),
    ("gpt-6.1-terra-2026-10-26", "gpt-6.1-terra-2026-11-02", None, False),
    ("gpt-6.1-terra-2026-10-26", "gpt-6.1-terra-2026-10-26-2026-11-02", None, False),
    ("gpt-6.1-terra", "gpt-6.1-terra-2026-11-02", "gpt-6.1-terra-2026-10-26", False),
    ("gpt-6.1-terra", "published-route-2", "published-route-2", True),
    ("relay", "relay-2026-10-26", None, False),
])
def test_shared_chat_receipt_model_identity(requested, returned, configured, valid):
    tariff = {**PRICE, "served_model": configured}
    receipt = {"model": returned, "usage": {"prompt_tokens": 10, "completion_tokens": 5,
        "total_tokens": 15, "prompt_tokens_details": {"cached_tokens": 4}}}
    if valid:
        facts = normalized_usage("openai_chat_completions", receipt, requested, tariff)
        assert actual_charge(requested, facts, tariff)[0] == 3180
    else:
        with pytest.raises(ModelQuotaError, match="shared_pool_usage_unavailable"):
            normalized_usage("openai_chat_completions", receipt, requested, tariff)


@pytest.mark.asyncio
@pytest.mark.parametrize("input_kind", ["text", "image"])
async def test_dated_gpt_receipt_settles_through_the_shared_byok_transport(admin, monkeypatch, scheduler, input_kind):
    from sqlalchemy import select
    from backend.db.shared_key_models import SharedKey
    from backend.llm import shared_token_count
    from backend.llm.providers import SafeRelayProvider

    async def no_free_count(*args, **kwargs):
        return None

    monkeypatch.setattr(shared_token_count, "count_free_input", no_free_count)
    connection, (key,) = add(admin, provider="openai")
    model = "gpt-6.1-terra"
    tariff = dict(input_rate=900, cached_rate=45, write_rate=1125, output_rate=4500,
                  cache_write_rates={"30m": 1125, "12h": 2250})
    identity = publish(admin, connection, key, model=model, tariff=tariff)
    body = {
        "id": "chatcmpl-test",
        "model": f"{model}-2026-10-26",
        "choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 2673, "completion_tokens": 4, "total_tokens": 2677,
                  "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 2670}},
    }

    def upstream(request):
        payload = json.loads(request.content)
        assert payload["model"] == model
        if input_kind == "image":
            assert any(block["type"] == "image_url" for block in payload["messages"][0]["content"])
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        async def local_transport(self):
            return http
        monkeypatch.setattr(SafeRelayProvider, "_relay_client", local_transport)

        provider = registry().get(identity)
        if input_kind == "image":
            stream = BytesIO()
            Image.new("RGB", (8, 8), "white").save(stream, format="PNG")
            result = await provider.ainvoke_vision("Reply with OK.", [VisionImage(data=stream.getvalue(), media_type="image/png")])
        else:
            result = await provider.ainvoke([HumanMessage(content="Reply with OK.")])
        assert result.content == "OK"
        assert result.model == "Shared model"
        assert (result.input_tokens, result.output_tokens) == (2673, 4)

    with session_scope() as session:
        row = session.scalars(select(SharedModelChargeRecord)).one()
        assert row.state == "settled" and row.cost_nano_usd == 3_024_450
        assert row.response_id == "chatcmpl-test"
        assert row.usage["cache_write_tokens"] == 2670
        assert "cache_write_tokens_details" not in row.usage
        key_row = session.get(SharedKey, key)
        assert key_row.spent_nano_usd == row.cost_nano_usd and key_row.held_nano_usd == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("purpose,scope", [("problems", "assignment_source"), ("submissions", "submission_source")])
async def test_shared_ocr_sends_despite_legacy_image_rejection_and_settles_once(admin, scheduler, monkeypatch, purpose, scope):
    from sqlalchemy import select
    from backend.recognition.budget import RecognitionBudget
    from backend.recognition.runtime import RecognitionCapacity, run_initial_read
    from backend.skills.recognition_reader import LLMRecognitionEngine
    from backend.tests.test_recognition_response_deadlines import arguments, new_policy
    from backend.tests.test_recognition_timeout_policy import read_request

    connection, (key,) = add(admin)
    identity = publish(admin, connection, key)
    # A published model may still have an old rejection on a pre-migration database.
    fingerprint = shared_image_fingerprint(registry().get(identity).config)
    with session_scope() as session:
        session.add(SharedProviderImageRecord(owner_id="teacher", provider_type=identity, fingerprint=fingerprint,
                                              status="unsupported", updated_at=1))
    engine = LLMRecognitionEngine(registry().get(identity), route_id=identity, fingerprint="frozen")
    source = read_request().source.model_copy(update={"scope": scope, "owner_id": "teacher"})
    request = new_policy(read_request(source=source, purpose=purpose), engine)
    budget = RecognitionBudget(source, request.policy, engine.capabilities)
    capacity = RecognitionCapacity()

    def upstream(req):
        if req.url.path.endswith("/input_tokens"):
            return httpx.Response(200, json={"input_tokens": 10})
        assert "data:image/png;base64," in req.content.decode()
        assert scheduler.active == 1
        return httpx.Response(200, json={
            "model": "gpt-5.2", "choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15,
                      "prompt_tokens_details": {"cached_tokens": 4}},
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        async def transport(self):
            return http
        monkeypatch.setattr(ManagedSharedProvider, "_relay_client", transport)
        async with capacity.lease("teacher"), capacity.lease("teacher"), asyncio.timeout(5):
            result = await run_initial_read(**arguments(request, engine, budget, capacity))
    assert result.candidate.text == "OK"
    with session_scope() as session:
        charge = session.scalars(select(SharedModelChargeRecord)).one()
        assert charge.owner_id == "teacher" and charge.state == "settled" and charge.cost_nano_usd > 0


@pytest.mark.parametrize("environment", ["development", "test", "production"])
@pytest.mark.parametrize("quota_mode", ["daily_estimated", "weekly_usd"])
def test_retired_environment_and_old_requests_never_create_models(admin, keys, monkeypatch, environment, quota_mode):
    monkeypatch.setenv("OPENAI_API_KEY", "ignored-env")
    monkeypatch.setenv("SMARTAI_OPENAI_API_KEY", "ignored-prefixed-env")
    monkeypatch.setattr(settings, "runtime_environment", environment)
    monkeypatch.setattr(settings, "shared_pool_quota_mode", quota_mode)
    view, _ = admin
    assert view()["connections"] == view()["keys"] == options() == []
    assert change(keys, {"action":"add","secret":"unused","label":"old","limit_cents":1}, 0).status_code == 422
    assert registry().get("openai:gpt-6-luna") is None
    assert keys.get("/admin/shared-keys", headers=headers()).status_code == 404


@pytest.mark.asyncio
async def test_uncertain_payment_never_resends(admin, scheduler, monkeypatch, caplog):
    from sqlalchemy import select
    caplog.set_level("INFO", logger="backend.llm.shared_request_timing")
    view, write = admin
    conn, (key, spare) = add(admin, count=2)
    identity = publish(admin, conn, key)
    write("set_offer", id=spare, model_id=identity, enabled=True)
    sent = []
    async def upstream(request):
        if request.url.path.endswith("/input_tokens"):
            return httpx.Response(200, json={"input_tokens": 2})
        sent.append(request.url.path)
        return httpx.Response(200,json={"model":"gpt-5.2","choices":[{"message":{"content":"OK"}}]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        async def transport(self):
            return http
        monkeypatch.setattr(ManagedSharedProvider,"_relay_client",transport)
        p = registry().get(identity)
        with pytest.raises(SharedPoolLimitError,match="usage_unavailable"):
            await p.ainvoke([HumanMessage(content="test")])
        assert len(sent) == 1
    with session_scope() as s:
        charge = s.scalars(select(SharedModelChargeRecord)).one()
        assert charge.state == "unknown" and charge.cost_nano_usd is None and charge.reserved_nano_usd > 0
        timing = [r.getMessage() for r in caplog.records if r.name == "backend.llm.shared_request_timing"]
        assert all(f"charge_id={charge.id} " in line for line in timing)
        assert "phase=response_received " in timing[-2] and "http_status=200" in timing[-2]
        assert "phase=failed " in timing[-1]


@pytest.mark.asyncio
async def test_shared_vision_does_not_treat_image_bytes_as_input_tokens(admin, scheduler, monkeypatch):
    from sqlalchemy import select

    _, write = admin
    conn, (key,) = add(admin)
    tariff = PRICE
    state = write("publish", connection_id=conn, key_id=key, model="gpt-5.2",
                  public_name="Shared vision", reasoning_effort=None, tariff=tariff)
    model_id = state["connections"][0]["models"][0]["id"]
    image = Image.frombytes("RGB", (512, 512), Random(4).randbytes(512 * 512 * 3))
    jpeg = BytesIO()
    image.save(jpeg, "JPEG", quality=85)
    assert len(jpeg.getvalue()) > 150 * 1024
    sent = []

    async def upstream(request):
        if request.url.path.endswith("/input_tokens"):
            blocks = json.loads(request.content)["input"][0]["content"]
            assert any(b.get("image_url", "").startswith("data:image/jpeg;base64,") for b in blocks)
            return httpx.Response(200, json={"input_tokens": 512})
        sent.append(len(request.content))
        payload = json.loads(request.content)
        blocks = payload["messages"][0]["content"]
        assert any(block.get("image_url", {}).get("url", "").startswith("data:image/jpeg;base64,") for block in blocks)
        return httpx.Response(200, json={
            "model": "gpt-5.2", "choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 512, "completion_tokens": 5, "total_tokens": 517,
                      "prompt_tokens_details": {"cached_tokens": 0}},
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        async def transport(self):
            return client

        monkeypatch.setattr(ManagedSharedProvider, "_relay_client", transport)
        provider = registry().get(model_id)
        images = [VisionImage(jpeg.getvalue(), "image/jpeg")]
        async def send():
            return await provider.ainvoke_vision("Read this page.", images, max_output_tokens=32)

        assert (await send()).content == "OK"
        wire_size, = sent
        assert wire_size > 128_000

    with session_scope() as db:
        charges = db.scalars(select(SharedModelChargeRecord)).all()
        assert len(charges) == 1
        assert all(c.state == "settled" and c.usage["input_tokens"] == 512 for c in charges)
        assert all(c.reserved_nano_usd == 512 * 150 + 32 * 500 for c in charges)


def test_relay_catalogs_are_scoped_to_each_key(admin, monkeypatch):
    from backend.api import experts
    from backend.llm.model_discovery import ModelCatalog
    from backend.llm.endpoint_policy import is_user_defined_provider_endpoint
    from backend.services.shared_keys import select_route
    view, write = admin
    monkeypatch.setattr(settings,"custom_provider_endpoints_enabled",True)
    monkeypatch.setattr(experts,"resolve_public_endpoint",lambda _: None)
    catalogs = {"access-a":[{"id":"duplicate","reasoning_efforts":["low"]}],
                "access-b":[{"id":"duplicate","reasoning_efforts":["high"]}]}
    monkeypatch.setattr(experts,"_discovery",lambda owner,typ,base,wire,key: ModelCatalog(catalogs[key],"ready"))
    state = write("create_connection",provider_type="openai",label="private relay",base_url="https://openrouter.ai/api/v1")
    conn = next(c["id"] for c in state["connections"] if c["label"]=="private relay")
    for secret in catalogs:
        state = write("add",connection_id=conn,label=secret,secret=secret,limit_cents=1000)
        key = next(k["id"] for k in state["keys"] if k["label"]==secret)
        state = write("refresh_models",connection_id=conn,key_id=key)
        assert next(k for k in state["keys"] if k["id"]==key)["catalog"] == catalogs[secret]
        publish(admin,conn,key,"duplicate",catalogs[secret][0]["reasoning_efforts"][0])
    write("mode",mode="round_robin")
    ps = registry().list_available()
    assert len(ps)==2
    for p in ps:
        assert is_user_defined_provider_endpoint(p.config.provider_type,p.config.base_url,p.config.wire_protocol)
        route = select_route(config=p.config)
        assert catalogs[route.secret][0]["reasoning_efforts"] == [p.config.reasoning_effort]
        _, payload = p._provider._request_parts([HumanMessage(content="OK")], max_output_tokens=256)
        assert payload["reasoning"] == {"effort":p.config.reasoning_effort}


@pytest.mark.asyncio
@pytest.mark.parametrize("status,code,advances", [
    (429, "insufficient_quota", True), (429, "rate_limit_exceeded", False),
    (401, "invalid_api_key", False), (503, "insufficient_quota", False),
])
async def test_only_confirmed_credit_exhaustion_uses_next_key(admin, scheduler, monkeypatch, status, code, advances):
    from backend.llm.providers import ProviderRequestError
    from sqlalchemy import select

    view, write = admin
    conn, (first, other, spare) = add(admin, count=3)
    model_id = publish(admin, conn, first)
    publish(admin, conn, other, model="gpt-5.2", effort="low", public="Other reasoning preset")
    write("set_offer", id=spare, model_id=model_id, enabled=True)
    keys = []

    async def upstream(request):
        if request.url.path.endswith("/input_tokens"):
            return httpx.Response(200, json={"input_tokens": 2})
        keys.append(request.headers["authorization"])
        if len(keys) == 1:
            return httpx.Response(status, json={"error": {"code":code}})
        return httpx.Response(200, json={"model":"gpt-5.2", "choices":[{"message":{"content":"OK"},"finish_reason":"stop"}],
            "usage":{"prompt_tokens":2,"completion_tokens":1,"total_tokens":3,"prompt_tokens_details":{"cached_tokens":0}}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        async def transport(self):
            return http
        monkeypatch.setattr(ManagedSharedProvider, "_relay_client", transport)
        call = registry().get(model_id).ainvoke([HumanMessage(content="Q")])
        if advances:
            assert (await call).content == "OK"
            assert len(set(keys)) == 2
            assert (await registry().get(model_id).ainvoke([HumanMessage(content="Q")])).content == "OK"
            assert keys[2] == keys[0]
        else:
            with pytest.raises((ProviderRequestError, SharedPoolLimitError)):
                await call
            assert len(keys) == 1
    assert not next(k for k in view()["keys"] if k["id"] == first)["upstream_exhausted"]
    with session_scope() as s:
        states = {r.state for r in s.scalars(select(SharedModelChargeRecord))}
    assert states == ({"released", "settled"} if advances else {"unknown"} if status >= 500 else {"released"})


@pytest.mark.asyncio
async def test_delete_after_send_erases_secret_and_settles_exactly_once(admin, scheduler, monkeypatch):
    import asyncio
    from sqlalchemy import select
    from backend.db.shared_key_models import SharedKey
    view, write = admin
    conn, (key,) = add(admin)
    identity = publish(admin, conn, key)
    started, released = asyncio.Event(), asyncio.Event()
    async def upstream(request):
        if request.url.path.endswith("/input_tokens"):
            return httpx.Response(200, json={"input_tokens": 1})
        started.set()
        await released.wait()
        return httpx.Response(200, json={"model":"gpt-5.2", "choices":[{"message":{"content":"OK"},"finish_reason":"stop"}],
            "usage":{"prompt_tokens":2,"completion_tokens":1,"total_tokens":3,"prompt_tokens_details":{"cached_tokens":0}}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        async def transport(self):
            return http
        monkeypatch.setattr(ManagedSharedProvider, "_relay_client", transport)
        pending = asyncio.create_task(registry().get(identity).ainvoke([HumanMessage(content="Q")]))
        try:
            await asyncio.wait_for(started.wait(), 3)
            assert write("remove", id=key)["keys"] == []
            assert registry().get(identity) is None
            with session_scope() as s:
                detached = s.get(SharedKey, key)
                assert detached.connection_id is detached.ciphertext is detached.nonce is None
                assert detached.held_nano_usd > 0
        finally:
            released.set()
            await pending
    with session_scope() as s:
        detached = s.get(SharedKey, key)
        assert detached.spent_nano_usd == 700 and detached.held_nano_usd == 0
        assert s.scalars(select(SharedModelChargeRecord)).one().cost_nano_usd == 700

@pytest.mark.asyncio
@pytest.mark.parametrize(("count_status", "probe"), [(200, "text"), (404, "text"), (None, "text"), (None, "image")])
async def test_positive_balance_and_truthful_overdraft(admin, client, monkeypatch, scheduler, count_status, probe):
    from backend.db.shared_key_models import SharedKey
    from backend.services.shared_keys import available

    # The native counter can refuse an unaffordable input before generation.
    # DeepSeek and a model without a count operation can finish the final call.
    monkeypatch.setattr(settings, "custom_provider_verification_cooldown_seconds", 0)
    provider = "deepseek" if count_status is None else "openai"
    _, write = admin
    conn, (key,) = add(admin, provider=provider)
    write("edit", id=key, label="fixture", limit_cents=1)
    model_id = publish(admin, conn, key)
    assert save(client, {"shared_pool_weekly_limit_cents": 1}).status_code == 200
    wrapper = registry().get(model_id)
    paths = []

    async def upstream(request):
        paths.append(request.url.path)
        if request.url.path.endswith("/input_tokens"):
            assert count_status is not None
            return httpx.Response(count_status, json={"input_tokens": 1_100_000})
        payload = json.loads(request.content)
        assert payload["model"] == "gpt-5.2"
        if count_status != 200:
            assert (payload.get("max_completion_tokens") or payload.get("max_tokens")) == 256
        return httpx.Response(200, json={"model":"gpt-5.2",
            "choices":[{"message":{"content":"OK"}, "finish_reason":"stop"}],
            "usage":{"prompt_tokens":200_000,"completion_tokens":5,"total_tokens":200_005,
                     "prompt_tokens_details":{"cached_tokens":0}}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        async def transport(self):
            return http
        monkeypatch.setattr(ManagedSharedProvider, "_relay_client", transport)
        if count_status == 200:
            with pytest.raises(SharedPoolLimitError, match="weekly_limit_reached"):
                await wrapper.ainvoke([HumanMessage(content="Q")])
            assert paths == ["/v1/responses/input_tokens"]
            # The same count above main's historic 922,000 threshold passes
            # as soon as both monetary balances can afford it.
            assert save(client, {"shared_pool_weekly_limit_cents":100}).status_code == 200
            write("edit", id=key, label="fixture", limit_cents=100)
            assert (await wrapper.ainvoke([HumanMessage(content="Q")])).content == "OK"
            return
        from backend.api import experts
        from backend.models import User
        owner = User(id="teacher", username="teacher")
        verify = experts.verify_provider_image if probe == "image" else experts.verify_provider
        result = await verify(model_id, owner, registry())
        assert result["provider_id"] == model_id
        if probe == "image":
            with session_scope() as session:
                assert session.get(SharedProviderImageRecord, (owner.id, model_id)) is None
        assert len(paths) == (1 if count_status is None else 2)
        with session_scope() as session:
            balance = weekly_usage(session, "teacher")
            assert not balance["available"] and balance["remaining_usd"] == pytest.approx(-0.0100025)
            assert balance["spent_usd"] == pytest.approx(0.0200025)
            assert available(session.get(SharedKey, key)) == -10_002_500
        assert options() == []
        prior = paths.copy()
        with pytest.raises(SharedPoolLimitError):
            await wrapper.ainvoke([HumanMessage(content="next")])
        assert paths == prior

@pytest.mark.parametrize(("key_limit_cents", "fixed_fee"), [(1, 0), (11, 50_000_000)])
def test_inflight_uncounted_call_rechecks_shared_key_after_another_owner_overdraws(
        admin, key_limit_cents, fixed_fee):
    from backend.services.shared_keys import RouteChanged, select_route
    from backend.services.shared_weekly_budget import reserve, finish, check_owner_dispatch
    from backend.tests.test_shared_weekly_budget import usage

    _, write = admin
    conn, (key,) = add(admin)
    write("edit", id=key, label="shared", limit_cents=key_limit_cents)
    published = write("publish", connection_id=conn, key_id=key, model="gpt-5.2",
                      public_name="Shared model", tariff={**PRICE, "request_fee_nano_usd": fixed_fee})
    identity = published["connections"][0]["models"][0]["id"]
    route = select_route(config=registry().get(identity).config)
    first, _ = reserve("teacher", "gpt-5.2", None, max_output_tokens=32, key_route=route)
    second, _ = reserve("other", "gpt-5.2", None, max_output_tokens=32, key_route=route)
    check_owner_dispatch("teacher", first)
    paid = usage(200_000, 5, 0, 0)
    finish("teacher", first, usage=paid)
    finish("teacher", first, usage=paid)
    with pytest.raises(RouteChanged):
        check_owner_dispatch("other", second)
    finish("other", second, rejected=True)
    if not fixed_fee:
        assert options() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("owner_cents", "key_cents", "tiered", "error"), [
    (1, 5, False, "shared_pool_weekly_limit_reached"),
    (5, 1, True, "shared_pool_billing_unavailable"),
    (5, 5, True, None),
])
async def test_uncounted_call_requires_funds_for_fixed_fee(
        admin, client, scheduler, monkeypatch, owner_cents, key_cents, tiered, error):
    from sqlalchemy import select
    from backend.db.shared_key_models import SharedKey

    model = "deepseek-flash"
    _, write = admin
    conn, (key,) = add(admin, provider="deepseek")
    write("edit", id=key, label="fixture", limit_cents=key_cents)
    free = dict(input_rate=0, cached_rate=0, write_rate=0, output_rate=0)
    fixed_fee = 50_000_000
    if tiered:
        tariff = {**free, "context_tiers": [{**free, "max_input_tokens": 2, "request_fee_nano_usd": fixed_fee}]}
    else:
        tariff = {**free, "request_fee_nano_usd": fixed_fee}
    state = write("publish", connection_id=conn, key_id=key, model=model, public_name="Shared model", tariff=tariff)
    identity = state["connections"][0]["models"][0]["id"]
    assert save(client, {"shared_pool_weekly_limit_cents": owner_cents}).status_code == 200
    wrapper = registry().get(identity)
    holds_at_send = []

    async def upstream(request):
        assert request.url.path.endswith("/chat/completions")
        with session_scope() as session:
            holds_at_send.append(session.scalars(select(SharedModelChargeRecord)).one().reserved_nano_usd)
        return httpx.Response(200, json={"model": model,
            "choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        async def transport(self):
            return http
        monkeypatch.setattr(ManagedSharedProvider, "_relay_client", transport)
        if error:
            with pytest.raises(SharedPoolLimitError, match=error):
                await wrapper.ainvoke([HumanMessage(content="Q")])
        else:
            assert (await wrapper.ainvoke([HumanMessage(content="Q")])).content == "OK"

    with session_scope() as session:
        charges = list(session.scalars(select(SharedModelChargeRecord)))
        ledger = session.get(SharedKey, key)
        assert ledger.held_nano_usd == 0
        if error:
            assert charges == holds_at_send == []
            assert ledger.spent_nano_usd == 0
        else:
            assert holds_at_send == [fixed_fee]
            assert [charge.cost_nano_usd for charge in charges] == [fixed_fee]
            assert ledger.spent_nano_usd == fixed_fee


@pytest.mark.asyncio
async def test_uncounted_call_preserves_the_ordinary_output_request(admin, monkeypatch, scheduler):
    conn, (key,) = add(admin, provider="deepseek")
    identity = publish(admin, conn, key, model="deepseek-flash")
    outputs = []

    async def upstream(request):
        assert request.url.path.endswith("/chat/completions")
        body = json.loads(request.content)
        outputs.append(body.get("max_tokens"))
        return httpx.Response(200, json={"model":body["model"],"choices":[{"message":{"content":"OK"}}],
            "usage":{"prompt_tokens":2,"completion_tokens":1,"total_tokens":3,
                     "prompt_tokens_details":{"cached_tokens":0}}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        async def transport(self):
            return client
        monkeypatch.setattr(ManagedSharedProvider, "_relay_client", transport)
        provider = registry().get(identity)
        for output in (None, 128):
            assert (await provider.ainvoke([HumanMessage(content="Q")], max_output_tokens=output)).content == "OK"
    assert outputs == [None, 128]
