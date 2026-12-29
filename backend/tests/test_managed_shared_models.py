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
from backend.models import ProviderConfig
from backend.services.shared_connections import public_model_id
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


def publish(admin, conn, key, model="gpt-5.2", effort=None, public="Shared model", *, tariff=PRICE, allow_user_effort=False):
    _, write = admin
    write("publish", connection_id=conn, key_id=key, model=model,
          public_name=public, reasoning_effort=effort, tariff=tariff, allow_user_effort=allow_user_effort)
    return public_model_id(public)


def key_models(state, key_id):
    return next(key["models"] for key in state["keys"] if key["id"] == key_id)


def registry():
    return ExpertRegistry(shared_owner_id="teacher")


def options():
    return [item for item in registry().list_configs() if item["provider_id"] == item["shared_model_group_id"]]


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
    published = key_models(write(**command), key)[0]
    assert published["tariff"] == {**tariff, "served_model": None}
    route = select_route(config=registry().get(public_model_id(published["public_name"])).config)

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
    published = key_models(write(**command, tariff=fee), key)[0]
    assert published["tariff"] == {**fee, "served_model": None}
    route = select_route(config=registry().get(public_model_id(published["public_name"])).config)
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
    write("unpublish", id=published["id"], key_id=key)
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


@pytest.mark.parametrize("prompt_tokens", [1200, 200])
def test_gemini_compatible_receipts_with_explicit_cache_split_use_total_input(prompt_tokens):
    model = "gemini-4-hydrogen"
    tariff = {**PRICE, "input_rate": 1500, "cached_rate": 75, "write_rate": 0, "output_rate": 7500}
    body = {"model": model, "usage": {
        "prompt_tokens": prompt_tokens, "completion_tokens": 50, "total_tokens": 1250,
        "prompt_cache_miss_tokens": 200, "prompt_tokens_details": {"cached_tokens": 1000},
        "completion_tokens_details": {"reasoning_tokens": 30},
    }}
    receipt = normalized_usage("openai_chat_completions", body, model, tariff, provider_type="gemini")
    cost, facts = actual_charge(model, receipt, tariff)
    assert cost == 750_000
    assert facts["input_tokens"] == 1200 and facts["cached_tokens"] == 1000
    assert facts["cache_write_tokens"] == 0


@pytest.mark.parametrize(("provider_type", "fields"), [
    ("openai", {"prompt_cache_miss_tokens": 200}),
    ("gemini", {}),
    ("gemini", {"prompt_cache_miss_tokens": 199}),
    ("gemini", {"prompt_cache_miss_tokens": 200, "total_tokens": 1249}),
    ("gemini", {"prompt_cache_miss_tokens": 200, "prompt_cache_hit_tokens": 999}),
    ("gemini", {"prompt_cache_miss_tokens": 200, "prompt_tokens_details": {"cached_tokens": 1000, "cache_write_tokens": 2}}),
])
def test_ambiguous_or_conflicting_compatible_cache_usage_stays_unknown(provider_type, fields):
    body = {"model": "m", "usage": {
        "prompt_tokens": 200, "completion_tokens": 50, "total_tokens": 1250,
        "prompt_tokens_details": {"cached_tokens": 1000}, **fields,
    }}
    with pytest.raises(ModelQuotaError, match="shared_pool_usage_unavailable"):
        receipt = normalized_usage("openai_chat_completions", body, "m", PRICE, provider_type=provider_type)
        actual_charge("m", receipt, PRICE)


def test_native_hydrogen_with_cache_reads_settles_with_zero_write_rate():
    model = "gemini-4-hydrogen"
    tariff = {**PRICE, "input_rate": 1500, "cached_rate": 75, "write_rate": 0, "output_rate": 7500}
    body = {"modelVersion": model, "usageMetadata": {
        "promptTokenCount": 1200, "cachedContentTokenCount": 1000, "candidatesTokenCount": 20,
        "thoughtsTokenCount": 30, "totalTokenCount": 1250,
    }}
    receipt = normalized_usage("gemini_generate_content", body, model, tariff)
    cost, facts = actual_charge(model, receipt, tariff)
    assert cost == 750_000 and facts["cache_write_tokens"] == 0


def test_exact_key_offers_and_privacy(admin, keys):
    view, write = admin
    conn, (first, second) = add(admin, count=2)
    assert options() == []
    identity = publish(admin, conn, first)
    first_offer, = key_models(view(), first)
    assert key_models(view(), second) == []
    foreign_edit = change(keys, {"action": "set_offer", "id": second,
                                "model_id": first_offer["id"], "enabled": True}, view()["version"])
    assert foreign_edit.status_code == 422
    foreign_remove = change(keys, {"action": "unpublish", "id": first_offer["id"],
                                  "key_id": second}, view()["version"])
    assert foreign_remove.status_code == 404

    second_price = {**PRICE, "output_rate": 2000, "request_fee_nano_usd": 500}
    assert publish(admin, conn, second, tariff=second_price) == identity
    second_offer, = key_models(view(), second)
    assert first_offer["id"] != second_offer["id"]
    first_price = {**PRICE, "output_rate": 900, "served_model": "receipt-a"}
    publish(admin, conn, first, tariff=first_price)
    assert key_models(view(), second) == [second_offer]
    assert key_models(view(), first)[0]["tariff"] == first_price

    unique = publish(admin, conn, second, model="gpt-4.1", public="Second only")
    assert key_models(view(), first)[0]["model"] == "gpt-5.2"
    assert len(key_models(view(), first)) == 1
    assert {row["provider_id"] for row in options()} == {identity, unique}
    public = json.dumps(options())
    for secret in ("synthetic-", "private", "api.openai.com", "gpt-5.2", "gpt-4.1", "openai_chat", conn):
        assert secret not in public

    write("set_offer", id=first, model_id=first_offer["id"], enabled=False)
    assert {row["provider_id"] for row in options()} == {identity, unique}
    publish(admin, conn, first, tariff=PRICE)
    assert not key_models(view(), first)[0]["enabled"]
    write("edit", id=second, label="Rotated", secret="replacement", limit_cents=None)
    assert not any(offer["enabled"] for offer in key_models(view(), second))
    assert len(key_models(view(), second)) == 2
    assert options() == []
    with session_scope() as session:
        w = weekly_usage(session, "teacher")
        assert w["remaining_usd"] == w["limit_usd"] == 0


def test_multiple_models_on_one_key_and_dispatch_kill_switch(admin, monkeypatch):
    from backend.services.shared_keys import check_dispatch_route, select_route

    view, write = admin
    connection, (key,) = add(admin)
    first = publish(admin, connection, key, public="First")
    second = publish(admin, connection, key, model="gpt-4.1", public="Second")
    assert {o["provider_id"] for o in options()} == {first, second}
    write("set_offer", id=key, model_id=next(m["id"] for m in key_models(view(), key) if m["public_name"] == "Second"), enabled=False)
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
    publish(admin, conn, b, model, effort, tariff={k: v * 2 for k, v in PRICE.items()})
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
            assert {r.shared_key_id: r.cost_nano_usd for r in charges} == {a: expected, b: expected * 2}
        write("set_offer", id=b, model_id=key_models(view(), b)[0]["id"], enabled=False)
        write("remove", id=a)
        with pytest.raises(SharedPoolLimitError):
            await p.ainvoke([HumanMessage(content="stale")])
        assert len(counts) == len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["round_robin", "key_budget", "upstream_quota", "connection_failure"])
async def test_same_public_model_across_endpoints_routes_and_bills_each_offer(
        admin, monkeypatch, scheduler, scenario):
    from sqlalchemy import select
    from backend.db.shared_key_models import SharedKey
    from backend.services.grading_input_security import provider_configuration_fingerprint

    view, write = admin
    first_conn, (first,) = add(admin, label="primary")
    second_conn, (second,) = add(admin, provider="anthropic", label="backup")
    first_price = {**PRICE, "request_fee_nano_usd": 50_000_000}
    second_price = {**PRICE, "input_rate": 300, "output_rate": 700, "served_model": "verified-backup"}
    identity = publish(admin, first_conn, first, "gpt-5.2", "medium", tariff=first_price)
    assert publish(admin, second_conn, second, "claude-sonnet-5", "high", tariff=second_price) == identity
    assert [(row["provider_id"], row["display_name"], row["reasoning_effort"]) for row in options()] == [
        (identity, "Shared model", None),
    ]
    if scenario == "key_budget":
        write("edit", id=first, label="primary", limit_cents=1)
        write("edit", id=second, label="backup", limit_cents=1)
    if scenario == "round_robin":
        distinct = publish(admin, second_conn, second, "claude-sonnet-5", "low", public="Separate model")
        assert {row["provider_id"] for row in options()} == {identity, distinct}
        write("mode", mode="round_robin")
    selected = registry().get(identity)
    fingerprint = provider_configuration_fingerprint(owner_id="teacher", selected_provider_ids=[identity])
    calls = []

    async def upstream(request):
        payload = json.loads(request.content)
        if request.url.host == "api.openai.com":
            assert request.headers["authorization"] == "Bearer synthetic-primary0"
            assert payload["model"] == "gpt-5.2"
            if request.url.path.endswith("/input_tokens"):
                return httpx.Response(200, json={"input_tokens": 2})
            assert payload["reasoning_effort"] == "medium"
            calls.append(first)
            if scenario == "upstream_quota":
                return httpx.Response(429, json={"error": {"code": "insufficient_quota"}})
            if scenario == "connection_failure":
                raise httpx.ConnectError("controlled unavailable destination", request=request)
            return httpx.Response(200, json={
                "model": "gpt-5.2", "choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3,
                          "prompt_tokens_details": {"cached_tokens": 0}},
            })
        assert request.url.host == "api.anthropic.com"
        assert request.headers["x-api-key"] == "synthetic-backup0"
        assert "authorization" not in request.headers
        assert payload["model"] == "claude-sonnet-5"
        if request.url.path.endswith("/count_tokens"):
            return httpx.Response(200, json={"input_tokens": 3})
        assert payload["output_config"] == {"effort": "high"}
        calls.append(second)
        return httpx.Response(200, json={
            "model": "verified-backup", "content": [{"type": "text", "text": "OK"}],
            "stop_reason": "end_turn", "usage": {"input_tokens": 3, "output_tokens": 2},
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        async def transport(self):
            return http

        monkeypatch.setattr(ManagedSharedProvider, "_relay_client", transport)
        messages = [HumanMessage(content="hello")]
        if scenario == "round_robin":
            responses = await asyncio.gather(selected.ainvoke(messages), selected.ainvoke(messages))
            assert sorted(calls) == sorted([first, second])
        else:
            responses = [await selected.ainvoke(messages)]
            assert calls[-1] == second
            assert (first in calls) == (scenario != "key_budget")
        assert all(response.model == "Shared model" and response.content == "OK" for response in responses)

    with session_scope() as session:
        charges = {charge.shared_key_id: charge for charge in session.scalars(select(SharedModelChargeRecord))}
        assert charges[second].model == "claude-sonnet-5"
        assert charges[second].tariff["served_model"] == "verified-backup"
        assert charges[second].cost_nano_usd == 3 * 300 + 2 * 700
        if scenario == "round_robin":
            assert charges[first].cost_nano_usd == 50_000_000 + 2 * 100 + 500
        elif scenario == "key_budget":
            assert first not in charges
        else:
            assert charges[first].state == "released"
        assert all(session.get(SharedKey, key).held_nano_usd == 0 for key in (first, second))
    write("unpublish", id=key_models(view(), first)[0]["id"], key_id=first)
    assert key_models(view(), first) == []
    assert any(model["public_name"] == "Shared model" for model in key_models(view(), second))
    assert identity in {row["provider_id"] for row in options()}
    assert provider_configuration_fingerprint(owner_id="teacher", selected_provider_ids=[identity]) == fingerprint


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", ["rpm", "concurrency", "cooldown"])
async def test_sequential_shared_keys_serve_two_users_when_primary_is_busy(admin, monkeypatch, scheduler, limit):
    from sqlalchemy import select
    from backend.llm.concurrency import quota_key
    from backend.llm.providers import endpoint_key
    from backend.services.shared_keys import select_route

    conn, (first, second) = add(admin, count=2)
    identity = publish(admin, conn, first)
    publish(admin, conn, second, "gpt-4.1")
    selected = registry().get(identity)
    other_user = ExpertRegistry(shared_owner_id="other").get(identity)
    first_route = select_route(config=selected.config)
    first_config = first_route.config.model_copy(update={"api_key": first_route.secret})
    first_quota_key = quota_key(first_config, endpoint_key(first_config))
    first_started = asyncio.Event()
    finish_first = asyncio.Event()
    seen = []
    counts = []

    if limit == "rpm":
        monkeypatch.setattr(scheduler.host_capacity, "try_start",
                            lambda key, *args, **kwargs: key != first_quota_key or not first_started.is_set(),
                            raising=False)
    elif limit == "concurrency":
        scheduler.budget(first_quota_key, 0).ceiling = 1

    async def upstream(request):
        if request.url.path.endswith("/input_tokens"):
            counts.append(json.loads(request.content)["model"])
            return httpx.Response(200, json={"input_tokens": 2})
        model = json.loads(request.content)["model"]
        seen.append(model)
        if model == "gpt-5.2":
            first_started.set()
            await finish_first.wait()
        return httpx.Response(200, json={
            "model": model, "choices": [{"message": {"content": "OK"}}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3,
                      "prompt_tokens_details": {"cached_tokens": 0}},
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        async def transport(self):
            return http

        monkeypatch.setattr(ManagedSharedProvider, "_relay_client", transport)
        messages = [HumanMessage(content="question")]
        primary_call = asyncio.create_task(selected.ainvoke(messages))
        try:
            await asyncio.wait_for(first_started.wait(), 3)
            if limit == "cooldown":
                await scheduler.record_rate_limit(first_quota_key, 0, 60)
            result = await asyncio.wait_for(other_user.ainvoke(messages), 3)
            assert result.model == "Shared model"
            assert not primary_call.done()
        finally:
            finish_first.set()
            await asyncio.wait_for(primary_call, 3)
    assert seen == ["gpt-5.2", "gpt-4.1"]
    if limit == "cooldown":
        assert counts == seen
    with session_scope() as session:
        settled = session.scalars(select(SharedModelChargeRecord).where(SharedModelChargeRecord.state == "settled"))
        assert {(charge.owner_id, charge.shared_key_id) for charge in settled} == {("teacher", first), ("other", second)}
    assert scheduler.active == 0 and not scheduler.queue


def test_old_saved_model_id_remains_selectable_without_becoming_a_second_option(admin):
    import hashlib

    from backend.api.tasks import _project_saved_model_ids
    from backend.db.shared_key_models import SharedModel
    from backend.models import TaskGradingSetup
    from backend.services.grading_input_security import _shared_provider_row
    from backend.services.stage_provider_routing import resolve_stage_provider_route

    connection, (key,) = add(admin)
    identity = publish(admin, connection, key)
    legacy_id = "sm_" + "1" * 24
    with session_scope() as session:
        session.add(SharedModel(id=legacy_id, connection_id=connection, model="gpt-5.2", public_name="Shared model",
                                tariff={**PRICE, "output_rate": 9999}))
    reg = registry()
    assert [option["provider_id"] for option in reg.list_configs()] == [identity]
    assert reg.select([legacy_id], primary_provider_id=legacy_id).pick_default_id() == legacy_id
    original_setup = TaskGradingSetup(selected_provider_ids=[legacy_id], primary_provider_id=legacy_id)
    projected = _project_saved_model_ids(original_setup)
    assert projected.primary_provider_id == identity and projected.selected_provider_ids == [identity]
    assert original_setup.primary_provider_id == legacy_id
    assert resolve_stage_provider_route(owner_id="teacher", registry=reg, requested_route_id=legacy_id).provider
    assert _shared_provider_row(legacy_id)["secret_digest"] == hashlib.sha256(
        ("managed-route-" + legacy_id).encode()).hexdigest()
    from backend.services.shared_keys import select_route

    assert select_route(config=reg.get(legacy_id).config).tariff["output_rate"] == PRICE["output_rate"]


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
@pytest.mark.parametrize("invalid_choices", [[], [None]])
async def test_settled_malformed_response_is_not_an_unknown_charge(admin, scheduler, monkeypatch, invalid_choices):
    from sqlalchemy import select
    from backend.db.shared_key_models import SharedKey
    from backend.llm.request_timeouts import response_timeout_scope
    from backend.services.background_errors import classify_background_error
    from backend.skills.base import classify_skill_error
    from backend.tools.structured_llm import PermanentLLMError, ainvoke_with_retry

    conn, (key, spare) = add(admin, count=2)
    identity = publish(admin, conn, key)
    publish(admin, conn, spare)
    sent = []

    async def upstream(request):
        if request.url.path.endswith("/input_tokens"):
            return httpx.Response(200, json={"input_tokens": 2})
        sent.append(request.url.path)
        choices = invalid_choices if len(sent) == 1 else [{"message": {"content": "OK"}}]
        return httpx.Response(200, json={"model": "gpt-5.2", "choices": choices,
            "usage": {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4,
                      "prompt_tokens_details": {"cached_tokens": 0}}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        async def transport(self):
            return http
        monkeypatch.setattr(ManagedSharedProvider, "_relay_client", transport)
        provider = registry().get(identity)
        with response_timeout_scope(30, response_only=True) as scope:
            with pytest.raises(PermanentLLMError) as caught:
                await ainvoke_with_retry(provider, [HumanMessage(content="first")])
            assert scope.attempt_count == 1 and not scope.submission_may_exist
            assert not scope.last_attempt_rejected
        assert len(sent) == 1
        assert classify_background_error(caught.value, "workflow_failed") == "provider_response_invalid"
        assert classify_skill_error(caught.value)[0] == "parse_failed"
        assert (await ainvoke_with_retry(provider, [HumanMessage(content="second")])).content == "OK"
        assert len(sent) == 2
    with session_scope() as session:
        rows = list(session.scalars(select(SharedModelChargeRecord)))
        assert sorted((row.state, row.cost_nano_usd) for row in rows if row.state != "released") == [
            ("settled", 1200), ("settled", 1200)]
        assert all(not row.cost_nano_usd for row in rows if row.state == "released")
        assert sum(session.get(SharedKey, k).spent_nano_usd for k in (key, spare)) == 2400


@pytest.mark.asyncio
async def test_uncertain_payment_never_resends(admin, scheduler, monkeypatch, caplog):
    from sqlalchemy import select
    caplog.set_level("INFO", logger="backend.llm.shared_request_timing")
    view, write = admin
    conn, (key, spare) = add(admin, count=2)
    identity = publish(admin, conn, key)
    publish(admin, conn, spare)
    sent = []
    async def upstream(request):
        if request.url.path.endswith("/input_tokens"):
            return httpx.Response(200, json={"input_tokens": 2})
        sent.append(request.url.path)
        return httpx.Response(200,json={"id":"pending-receipt","model":"gpt-5.2","choices":[{"message":{"content":"OK"}}]})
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
        assert charge.response_id == "pending-receipt"
        timing = [r.getMessage() for r in caplog.records if r.name == "backend.llm.shared_request_timing"]
        assert all(f"charge_id={charge.id} " in line for line in timing)
        assert "phase=response_received " in timing[-2] and "http_status=200" in timing[-2]
        assert "phase=failed " in timing[-1]


@pytest.mark.asyncio
async def test_shared_vision_does_not_treat_image_bytes_as_input_tokens(admin, scheduler, monkeypatch):
    from sqlalchemy import select

    conn, (key,) = add(admin)
    model_id = publish(admin, conn, key, public="Shared vision")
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
        publish(admin, conn, key, "duplicate", catalogs[secret][0]["reasoning_efforts"][0], public=secret)
    write("mode",mode="round_robin")
    ps = registry().list_available()
    assert len(ps)==2
    for p in ps:
        assert is_user_defined_provider_endpoint(p.config.provider_type,p.config.base_url,p.config.wire_protocol)
        route = select_route(config=p.config)
        assert p.config.reasoning_effort is None
        assert catalogs[route.secret][0]["reasoning_efforts"] == [route.config.reasoning_effort]
        selected = ManagedSharedProvider(route.config.model_copy(update={"api_key": route.secret}))
        _, payload = selected._request_parts([HumanMessage(content="OK")], max_output_tokens=256)
        assert payload["reasoning"] == {"effort": route.config.reasoning_effort}


def test_admin_connection_probe_reports_failure_without_revoking_key(admin, keys, monkeypatch):
    from backend.api import experts
    from backend.llm.model_discovery import ModelCatalog

    view, write = admin
    connection, (key,) = add(admin)
    identity = publish(admin, connection, key)
    catalog = [{"id": "gpt-5.2", "reasoning_efforts": ["low", "high"]}]
    discovery = ModelCatalog(catalog, "ready")
    monkeypatch.setattr(experts, "_discovery", lambda *_: discovery)
    command = {"action": "refresh_models", "connection_id": connection, "key_id": key}

    ready = change(keys, command, view()["version"]).json()
    assert ready["catalog_status"] == "ready"
    previous = view()["keys"][0]["catalog"]
    discovery = ModelCatalog([], "timeout")
    assert change(keys, command, ready["version"]).json() == {"version": ready["version"], "catalog_status": "timeout"}
    assert view()["keys"][0]["catalog"] == previous
    assert options()[0]["provider_id"] == identity

    write("set_enabled", id=key, enabled=False)
    discovery = ModelCatalog(catalog, "ready")
    assert change(keys, command, view()["version"]).json()["catalog_status"] == "ready"
    assert not view()["keys"][0]["enabled"]
    assert options() == []


def test_teacher_effort_choices_are_only_from_unlocked_official_offers(admin, keys, monkeypatch):
    from backend.api import experts
    from backend.llm.model_discovery import ModelCatalog
    from backend.services.shared_keys import select_route

    view, write = admin
    monkeypatch.setattr(settings, "custom_provider_endpoints_enabled", True)
    monkeypatch.setattr(experts, "resolve_public_endpoint", lambda _: None)
    monkeypatch.setattr(experts, "_discovery", lambda *_: ModelCatalog(
        [{"id": "relay-model", "reasoning_efforts": ["low", "high"]}], "ready",
    ))
    state = write("create_connection", provider_type="openai", label="relay", base_url="https://openrouter.ai/api/v1")
    relay_conn = next(conn["id"] for conn in state["connections"] if conn["label"] == "relay")
    state = write("add", connection_id=relay_conn, label="relay", secret="synthetic-relay", limit_cents=None)
    relay_key = next(key["id"] for key in state["keys"] if key["label"] == "relay")
    write("refresh_models", connection_id=relay_conn, key_id=relay_key)
    identity = publish(admin, relay_conn, relay_key, model="relay-model", effort="low")
    rejected = change(keys, {
        "action": "publish", "connection_id": relay_conn, "key_id": relay_key, "model": "relay-model",
        "public_name": "Shared model", "allow_user_effort": True, "tariff": PRICE,
    }, view()["version"])
    assert rejected.status_code == 422

    official_conn, (official_key,) = add(admin, label="official")
    publish(admin, official_conn, official_key, allow_user_effort=True, tariff={**PRICE, "output_rate": 2500})
    level = public_model_id("Shared model", "high")
    reg = registry()
    assert reg.pick_default_id() == identity
    assert [model.provider_id for model in reg.list_available()] == [identity]
    actual_default = select_route(config=reg.get(identity).config)
    assert actual_default.id == relay_key and actual_default.config.reasoning_effort == "low"
    write("reorder_model", public_name="Shared model", key_ids=[relay_key, official_key])
    actual_high = select_route(config=reg.get(level).config)
    assert actual_high.id == official_key and actual_high.config.reasoning_effort == "high"
    assert actual_high.tariff["output_rate"] == 2500

    for effort_policy in ("high", None):
        write("publish", connection_id=official_conn, key_id=official_key, model="gpt-5.2",
              public_name="Shared model", reasoning_effort=effort_policy, tariff=PRICE,
              offer_id=key_models(view(), official_key)[0]["id"], allow_user_effort=False)
        assert [row["provider_id"] for row in registry().list_configs()] == [identity]
        assert registry().get(level) is None
    write("set_enabled", id=relay_key, enabled=False)
    actual = select_route(config=registry().get(identity).config)
    assert actual.id == official_key and actual.config.reasoning_effort is None


def test_admin_model_priorities_are_independent_and_use_current_membership(admin, keys):
    from backend.services.shared_keys import select_route

    view, write = admin
    connection, (first, second, new_key) = add(admin, count=3)
    for key in (first, second):
        publish(admin, connection, key, public="Preparation")
        publish(admin, connection, key, public="Grading")
    write("mode", mode="round_robin")
    write("reorder_model", public_name="Preparation", key_ids=[second, first])
    write("reorder_model", public_name="Grading", key_ids=[first, second])
    publish(admin, connection, new_key, public="Preparation")
    write("reorder", ids=[new_key, second, first])

    def groups():
        return {row["public_name"]: row for row in view()["published_models"]}

    def order(name):
        return [source["key_id"] for source in groups()[name]["sources"]]

    def choose(name):
        return select_route(config=registry().get(public_model_id(name)).config).id

    assert order("Preparation") == [second, first, new_key]
    assert order("Grading") == [first, second]
    assert [choose("Preparation"), choose("Preparation"), choose("Grading")] == [second, second, first]
    assert {row["display_name"] for row in options()} == {"Preparation", "Grading"}
    assert change(keys, {"action": "reorder_model", "public_name": "Grading",
                         "key_ids": [first, new_key]}, view()["version"]).status_code == 409
    assert change(keys, {"action": "reorder_model", "public_name": "Grading",
                         "key_ids": [first, first, second]}, view()["version"]).status_code == 409
    write("set_enabled", id=second, enabled=False)
    assert not groups()["Preparation"]["sources"][0]["available"]
    assert choose("Preparation") == first
    write("set_enabled", id=second, enabled=True)
    assert choose("Preparation") == second
    offer = next(model for model in key_models(view(), second) if model["public_name"] == "Preparation")
    write("unpublish", id=offer["id"], key_id=second)
    publish(admin, connection, second, public="Preparation")
    assert order("Preparation") == [first, new_key, second]
    write("reorder_model", public_name="Preparation", key_ids=None)
    assert not groups()["Preparation"]["custom_order"]
    assert [choose("Preparation"), choose("Preparation")] == [new_key, second]
    assert order("Grading") == [first, second]


@pytest.mark.parametrize(("model", "supports_none"), [
    ("gpt-6-luna", True), ("gpt-6-sol", True), ("gpt-6.1-terra", True),
    ("gpt-6-astra", False), ("gpt-6.1-sol", False), ("gpt-6.2-astra", False), ("gpt-6.2-sol", False),
    ("gpt-5.6", True), ("gpt-5.6-sol", True), ("gpt-5.6-terra", True), ("gpt-5.6-luna", True),
])
def test_official_openai_picker_levels_use_responses(admin, model, supports_none):
    conn, (key,) = add(admin)
    publish(admin, conn, key, model, allow_user_effort=True)
    reg = registry()
    messages = [HumanMessage(content="hello")]
    for effort in ["low", "medium", "high", "xhigh", "max", "none"]:
        provider = reg.get(public_model_id("Shared model", effort))
        if effort == "none" and not supports_none:
            assert provider is None
        else:
            selected = ManagedSharedProvider(provider.config)
            _, body = selected._request_parts(messages, max_output_tokens=1024)
            assert selected._target_url == "https://api.openai.com/v1/responses"
            assert body == {"model": model, "input": [{"role": "user", "content": "hello"}],
                            "store": False, "reasoning": {"effort": effort}, "max_output_tokens": 1024}

    default = ManagedSharedProvider(reg.get(public_model_id("Shared model")).config)
    assert default._target_url.endswith("/chat/completions")
    assert {"reasoning", "reasoning_effort"}.isdisjoint(default._request_parts(messages)[1])


@pytest.mark.parametrize(("provider", "model", "effort", "fields"), [
    ("openai", "gpt-5.4", "high", {"reasoning_effort": "high"}),
    ("anthropic", "claude-opus-4-8", "xhigh", {
        "output_config": {"effort": "xhigh"}, "thinking": {"type": "adaptive"},
    }),
    ("gemini", "gemini-2.5-flash-lite", "none", {"generationConfig": {"thinkingConfig": {"thinkingBudget": 0}}}),
    ("xai", "grok-4.3", "medium", {"reasoning_effort": "medium"}),
    ("deepseek", "deepseek-v4-pro", "none", {"thinking": {"type": "disabled"}}),
    ("deepseek", "deepseek-flash", "max", {"thinking": {"type": "enabled"}, "reasoning_effort": "max"}),
    ("zhipu", "glm-5.4", "max", {"reasoning_effort": "max"}),
    ("moonshot", "kimi-k3.1-pro", "max", {"reasoning_effort": "max"}),
    ("qwen", "qwen3.8-flash", "none", {"enable_thinking": False}),
    ("minimax", "MiniMax-M3", "none", {"thinking": {"type": "disabled"}}),
    ("doubao", "doubao-seed-2-1-pro-260915", "none", {"thinking": {"type": "disabled"}}),
    ("tencent", "hy3", "none", {"reasoning_effort": "no_think"}),
    ("tencent", "glm-5.2", "none", {"thinking": {"type": "disabled"}}),
])
def test_shared_official_effort_and_default_payloads(admin, provider, model, effort, fields):
    conn, (key,) = add(admin, provider=provider)
    identity = publish(admin, conn, key, model, allow_user_effort=True)
    reg = registry()
    messages = [HumanMessage(content="fixture")]
    configured = ManagedSharedProvider(reg.get(public_model_id("Shared model", effort)).config)
    _, body = configured._request_parts(messages)
    default = ManagedSharedProvider(reg.get(identity).config)
    _, default_body = default._request_parts(messages)
    assert body == {**default_body, **fields}
    assert "thinkingConfig" not in default_body.get("generationConfig", {})


def test_shared_relay_with_official_spelling_keeps_its_own_payload():
    relay = ManagedSharedProvider(ProviderConfig(
        api_key="fixture", provider_type="openai", model="gpt-6.2-sol", reasoning_effort="high",
        base_url="https://openrouter.ai/api/v1", wire_protocol="openai_chat_completions",
    ))
    _, body = relay._request_parts([HumanMessage(content="fixture")])
    assert relay._target_url == "https://openrouter.ai/api/v1/chat/completions"
    assert body["reasoning"] == {"effort": "high"}
    assert "messages" in body and "input" not in body


def test_admin_can_repair_a_saved_effort_no_longer_supported(admin, keys):
    from backend.db.shared_key_models import SharedKey, SharedKeyModelOffer

    view, write = admin
    conn, (key,) = add(admin, provider="xai")
    identity = publish(admin, conn, key, "grok-4.3", "medium")
    model_id = key_models(view(), key)[0]["id"]
    with session_scope() as session:
        offer = session.get(SharedKeyModelOffer, model_id)
        offer.reasoning_effort = "high"
        row = session.get(SharedKey, key)
        row.catalog_status = "ready"
        row.models = [{"id": "grok-4.3", "reasoning_efforts": ["low", "medium", "high"]}]

    saved = key_models(view(), key)[0]
    assert saved["effort_unavailable"] and not saved["unavailable"]
    assert view()["keys"][0]["catalog"][0]["reasoning_efforts"] == ["low", "medium"]
    assert registry().get(identity) is None
    write("set_offer", id=key, model_id=model_id, enabled=False)
    assert change(keys, {"action": "set_offer", "id": key, "model_id": model_id, "enabled": True},
                  view()["version"]).status_code == 422
    write("publish", connection_id=conn, key_id=key, offer_id=model_id, model="grok-4.3",
          public_name="Shared model", allow_user_effort=True, tariff=PRICE)
    write("set_offer", id=key, model_id=model_id, enabled=True)
    assert not key_models(view(), key)[0]["effort_unavailable"]
    assert registry().get(identity) is not None
    assert registry().get(public_model_id("Shared model", "medium")) is not None
    assert registry().get(public_model_id("Shared model", "high")) is None


@pytest.mark.parametrize("effort", ["none", "max"])
@pytest.mark.asyncio
async def test_luna_visual_request_uses_responses_and_retries_a_fresh_invocation(admin, scheduler, monkeypatch, caplog, effort):
    from sqlalchemy import select
    from backend.api import experts
    from backend.llm.model_discovery import ModelCatalog
    from backend.llm.providers import ProviderRequestError

    view, write = admin
    monkeypatch.setattr(settings, "custom_provider_endpoints_enabled", True)
    monkeypatch.setattr(experts, "resolve_public_endpoint", lambda _: None)
    monkeypatch.setattr(experts, "_discovery", lambda *_: ModelCatalog(
        [{"id": "synthetic-relay-model", "reasoning_efforts": []}], "ready"))
    state = write("create_connection", label="relay", provider_type="openai", base_url="https://relay.example/v1")
    conn = next(row["id"] for row in state["connections"] if row["label"] == "relay")
    state = write("add", connection_id=conn, label="relay", secret="synthetic-relay", limit_cents=None)
    relay_key = next(key["id"] for key in state["keys"] if key["label"] == "relay")
    write("refresh_models", connection_id=conn, key_id=relay_key)
    publish(admin, conn, relay_key, "synthetic-relay-model", public="Luna")
    official_conn, (official_key,) = add(admin, label="official")
    publish(admin, official_conn, official_key, "gpt-6-luna", public="Luna", allow_user_effort=True)
    write("reorder_model", public_name="Luna", key_ids=[relay_key, official_key])
    calls = []
    counts = []

    async def upstream(request):
        assert request.url.host == "api.openai.com"
        assert request.headers["authorization"] == "Bearer synthetic-official0"
        payload = json.loads(request.content)
        assert payload["model"] == "gpt-6-luna"
        assert payload["input"][0]["content"][1] == {
            "type": "input_image", "image_url": "data:image/png;base64,AA==", "detail": "auto",
        }
        if request.url.path == "/v1/responses/input_tokens":
            counts.append(payload["input"])
            return httpx.Response(200, json={"input_tokens": 100})
        assert request.url.path == "/v1/responses"
        calls.append(payload)
        assert payload == {"model": "gpt-6-luna", "input": counts[-1], "store": False,
                           "reasoning": {"effort": effort}, "max_output_tokens": 4096}
        if len(calls) == 1:
            return httpx.Response(400, json={"error": {
                "code": "invalid_value", "param": "input[0].PRIVATE_FIELD", "message": "PRIVATE_PROVIDER_ERROR",
            }})
        return httpx.Response(200, json={
            "id": "resp_synthetic", "model": "gpt-6-luna", "status": "completed",
            "output": [{"type": "reasoning", "summary": [{"text": "ignored"}]},
                       {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "OK"}]}],
            "usage": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120,
                      "input_tokens_details": {"cached_tokens": 10, "cache_write_tokens": 5},
                      "output_tokens_details": {"reasoning_tokens": 9}},
        })

    caplog.set_level("INFO", logger="backend.llm.shared_request_timing")
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        async def transport(self):
            return http

        monkeypatch.setattr(ManagedSharedProvider, "_relay_client", transport)
        provider = registry().get(public_model_id("Luna", effort))
        messages = [HumanMessage(content=[
            {"type": "text", "text": "Read this"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
        ])]
        with pytest.raises(ProviderRequestError, match="provider_request_rejected"):
            await provider.ainvoke(messages, max_output_tokens=4096)
        result = await provider.ainvoke(messages, max_output_tokens=4096)
    assert result.content == "OK" and result.model == "Luna" and result.finish_reason == "stop"
    assert len(counts) == len(calls) == 2
    assert "field=input code=invalid_value" in caplog.text
    assert "PRIVATE_" not in caplog.text
    with session_scope() as session:
        charges = session.scalars(select(SharedModelChargeRecord).order_by(SharedModelChargeRecord.created_at)).all()
        assert {row.shared_key_id for row in charges} == {official_key}
        assert [row.state for row in charges] == ["released", "settled"]
        assert charges[1].cost_nano_usd == 85 * 100 + 10 * 20 + 5 * 150 + 20 * 500
        assert charges[1].usage["reasoning_tokens"] == 9


@pytest.mark.asyncio
@pytest.mark.parametrize("status,code,advances", [
    (429, "insufficient_quota", True), (429, "rate_limit_exceeded", True),
    (401, "invalid_api_key", True), (403, "team_model_access_denied", True),
    (400, "unsupported_parameter", True), (400, "content_policy_violation", False),
    (503, "insufficient_quota", False),
])
async def test_only_confirmed_rejection_uses_next_key(admin, scheduler, monkeypatch, status, code, advances):
    from backend.llm.providers import ProviderRequestError
    from backend.tests.test_automatic_model_scheduling import FakeClock
    from sqlalchemy import select

    clock = FakeClock()
    scheduler.clock = clock

    view, write = admin
    conn, (first, other, spare) = add(admin, count=3)
    model_id = publish(admin, conn, first)
    publish(admin, conn, other, model="gpt-5.2", effort="low", public="Other reasoning preset")
    publish(admin, conn, spare)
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
            assert (await asyncio.wait_for(call, 5)).content == "OK"
            assert len(set(keys)) == 2
            if code == "rate_limit_exceeded":
                next_call = asyncio.create_task(registry().get(model_id).ainvoke([HumanMessage(content="Q")]))
                try:
                    async with asyncio.timeout(3):
                        while not any(not waiter.avoid_route_wait for waiter in scheduler.queue):
                            await asyncio.sleep(.01)
                    clock.advance(2, scheduler)
                    assert (await asyncio.wait_for(next_call, 3)).content == "OK"
                    assert keys[2] == keys[1]
                finally:
                    if not next_call.done():
                        next_call.cancel()
                        await asyncio.gather(next_call, return_exceptions=True)
                clock.advance(120, scheduler)
                assert (await asyncio.wait_for(registry().get(model_id).ainvoke([HumanMessage(content="Q")]), 5)).content == "OK"
                assert keys[3] == keys[0]
            else:
                clock.advance(2, scheduler)
                assert (await asyncio.wait_for(registry().get(model_id).ainvoke([HumanMessage(content="Q")]), 5)).content == "OK"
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
    counted_input = 1_100_000

    async def upstream(request):
        paths.append(request.url.path)
        if request.url.path.endswith("/input_tokens"):
            assert count_status is not None
            return httpx.Response(count_status, json={"input_tokens": counted_input})
        payload = json.loads(request.content)
        assert payload["model"] == "gpt-5.2"
        if count_status != 200:
            assert (payload.get("max_completion_tokens") or payload.get("max_tokens")) == 256
        used = min(counted_input, 200_000)
        return httpx.Response(200, json={"model":"gpt-5.2",
            "choices":[{"message":{"content":"OK"}, "finish_reason":"stop"}],
            "usage":{"prompt_tokens":used,"completion_tokens":5,"total_tokens":used + 5,
                     "prompt_tokens_details":{"cached_tokens":0}}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        async def transport(self):
            return http
        monkeypatch.setattr(ManagedSharedProvider, "_relay_client", transport)
        if count_status == 200:
            with pytest.raises(SharedPoolLimitError, match="shared_pool_request_too_large"):
                await wrapper.ainvoke([HumanMessage(content="Q")])
            assert paths == ["/v1/responses/input_tokens"]
            # A smaller independent input can still be sent on this allowance.
            counted_input = 10
            assert (await wrapper.ainvoke([HumanMessage(content="short")])).content == "OK"
            assert paths[1:] == ["/v1/responses/input_tokens", "/v1/chat/completions"]
            # The same count above main's historic 922,000 threshold passes
            # as soon as both monetary balances can afford it.
            counted_input = 1_100_000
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
    identity = publish(admin, conn, key, tariff={**PRICE, "request_fee_nano_usd": fixed_fee})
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
    identity = publish(admin, conn, key, model, tariff=tariff)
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
