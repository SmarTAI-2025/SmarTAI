"""Money, week boundaries and exclusive routing using fake official responses."""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from backend.db.model_quota_models import SharedModelChargeRecord
from backend.db.session import session_scope
from backend.domain.errors import RecognitionError
from backend.llm.registry import SharedPoolLimitError
from backend.services.model_quota import ModelQuotaError
from backend.services.shared_keys import RouteChanged
from backend.services.shared_weekly_budget import (
    actual_charge, check_count_eligibility, check_owner_dispatch, current_remaining,
    finish, reserve, week_window, weekly_usage,
)
from backend.tests.test_admin_business_config import client, save
from backend.tests.test_provider_response_deadlines import scheduler  # noqa: F401


def usage(inputs=1000, outputs=100, cached=200, written=300):
    return {"input_tokens": inputs, "output_tokens": outputs, "total_tokens": inputs+outputs,
            "input_tokens_details": {"cached_tokens": cached, "cache_write_tokens": written},
            "output_tokens_details": {"reasoning_tokens": outputs//2}}


def rows():
    with session_scope() as session:
        return list(session.scalars(select(SharedModelChargeRecord)))


@pytest.mark.parametrize("model,cost", [("gpt-6-luna",139500), ("gpt-6.1-terra",1385000), ("gpt-6.1-sol",2770000)])
def test_real_usage_prices_cache_and_reasoning_once(model, cost):
    actual, facts = actual_charge(model, usage())
    assert actual == cost
    assert facts["reasoning_tokens"] == 50
    assert actual_charge(model, usage(300000,100,0,0))[0] > actual_charge(model, usage(272000,100,0,0))[0]


def test_week_boundary_is_monday_midnight_singapore():
    assert week_window(datetime.fromisoformat("2026-11-15T15:59:59+00:00")) == ("2026-11-09", "2026-11-16T00:00:00+08:00")
    assert week_window(datetime.fromisoformat("2026-11-15T16:00:00+00:00")) == ("2026-11-16", "2026-11-23T00:00:00+08:00")


def test_cache_split_long_context_and_malformed_usage():
    value=usage(300000,100,10000,20000)
    value["input_tokens_details"]["cache_write_tokens_details"]={"ttl_30m_tokens":20000,"ttl_12h_tokens":0}
    assert actual_charge("gpt-6.1-sol",value)[0] == 1_183_500_000
    value["input_tokens_details"]["cache_write_tokens_details"]["ttl_12h_tokens"]=1
    with pytest.raises(ModelQuotaError):actual_charge("gpt-6.1-sol",value)


def test_weekly_errors_survive_background_and_recognition_boundaries():
    from backend.services.background_errors import classify_background_error,is_retryable_background_error
    from backend.domain.errors import RecognitionError
    from backend.api.experts import _verification_http_status
    for code in ("shared_pool_weekly_limit_reached","shared_pool_budget_pending","shared_pool_usage_unavailable","shared_pool_billing_unavailable","shared_pool_request_too_large"):
        error=SharedPoolLimitError(code)
        assert classify_background_error(error,"fallback") == code
        assert not is_retryable_background_error(code)
        assert RecognitionError(code).code == code
        assert _verification_http_status(code) in (422,429,503)


@pytest.fixture
def current_route(client, monkeypatch):
    from backend.tests.shared_pool_fixtures import seed_model
    _, route = seed_model(monkeypatch)
    return route


@pytest.mark.parametrize(("period", "before_reset", "reset"), [
    ("daily", "2026-11-25T15:59:59+00:00", "2026-11-26T00:00:00+08:00"),
    ("weekly", "2026-11-29T15:59:59+00:00", "2026-11-30T00:00:00+08:00"),
    ("monthly", "2027-02-28T15:59:59+00:00", "2027-03-01T00:00:00+08:00"),
])
def test_real_admission_and_summary_use_the_effective_period(current_route, client, period, before_reset, reset):
    before = datetime.fromisoformat(before_reset)
    after = datetime.fromisoformat(reset)
    assert save(client, {"shared_pool_quota_period": period, "shared_pool_weekly_limit_cents": 1},
                user="teacher").status_code == 200

    pending, _ = reserve("teacher", "fixture", 100, now=before, key_route=current_route, max_output_tokens=256)
    settled, _ = reserve("teacher", "fixture", None, now=before, key_route=current_route)
    check_owner_dispatch("teacher", pending, now=before)
    finish("teacher", settled, usage=usage(1000, 20000), now=before)
    with pytest.raises(ModelQuotaError, match="shared_pool_weekly_limit_reached"):
        reserve("teacher", "fixture", None, now=before, key_route=current_route)
    with pytest.raises(ModelQuotaError, match="shared_pool_weekly_limit_reached"):
        check_count_eligibility("teacher", now=before)
    with session_scope() as session:
        summary = weekly_usage(session, "teacher", now=before)
        assert summary["quota_period"] == period
        assert summary["resets_at"] == reset
        assert summary["spent_usd"] > 0.01
        assert current_remaining(session, "teacher", now=before) == 0
        assert current_remaining(session, "teacher", now=after) == 10_000_000

    with pytest.raises(RouteChanged):
        check_owner_dispatch("teacher", pending, now=after)
    check_count_eligibility("teacher", now=after)
    finish("teacher", pending, usage=usage(), now=after)
    reserve("teacher", "fixture", None, now=after, key_route=current_route)
    with session_scope() as session:
        summary = weekly_usage(session, "teacher", now=after)
        assert summary["spent_usd"] == 0 and summary["requests"] == 1


def test_switching_period_reuses_charges_by_original_admission_time(current_route, client):
    moment = datetime.fromisoformat("2026-12-02T11:00:00+08:00")
    for when in (moment - timedelta(days=2), moment - timedelta(days=1), moment):
        charge, _ = reserve("teacher", "fixture", None, now=when, key_route=current_route)
        finish("teacher", charge, usage=usage(), now=moment)

    for period, count in (("monthly", 2), ("daily", 1), (None, 3)):
        assert save(client, {"shared_pool_quota_period": period}).status_code == 200
        with session_scope() as session:
            summary = weekly_usage(session, "teacher", now=moment)
            assert summary["quota_period"] == (period or "weekly")
            assert summary["requests"] == count
            assert summary["spent_usd"] == pytest.approx(count * 139500 / 1e9)


@pytest.mark.asyncio
@pytest.mark.parametrize(("period", "reset"), [
    ("daily", "2026-12-03T00:00:00+08:00"),
    ("weekly", "2026-12-07T00:00:00+08:00"),
    ("monthly", "2027-01-01T00:00:00+08:00"),
])
@pytest.mark.parametrize("stage", ["queued", "already_sent", "exhausted"])
async def test_shared_dispatch_across_period_reset(current_route, client, monkeypatch, scheduler, period, reset, stage):
    import httpx
    from langchain_core.messages import HumanMessage
    from backend.db.shared_key_models import SharedKey
    from backend.llm import shared_token_count
    from backend.llm.managed_shared import ManagedSharedProvider
    from backend.llm.registry import ExpertRegistry
    from backend.llm.request_timeouts import response_timeout_scope
    from backend.services import shared_weekly_budget

    boundary = datetime.fromisoformat(reset)
    before, after = boundary - timedelta(seconds=1), boundary + timedelta(seconds=1)
    moment = before
    assert save(client, {"shared_pool_quota_period": period, "shared_pool_weekly_limit_cents": 1},
                user="teacher").status_code == 200

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment.astimezone(tz) if tz is not None else moment.replace(tzinfo=None)

    async def count_input(*args):
        return 10

    monkeypatch.setattr(shared_weekly_budget, "datetime", Clock)
    monkeypatch.setattr(shared_token_count, "count_free_input", count_input)
    invoke_response = ManagedSharedProvider._invoke_response

    async def dispatch_after_queue(self, invoke, **kwargs):
        nonlocal moment
        if moment == before and stage != "already_sent":
            moment = after
            if stage == "exhausted":
                charge, _ = reserve("teacher", "fixture", None, key_route=current_route, max_output_tokens=256)
                finish("teacher", charge, usage=usage(1000, 20000))
        return await invoke_response(self, invoke, **kwargs)

    sends = []

    def upstream(request):
        nonlocal moment
        assert request.url.path.endswith("/chat/completions")
        sends.append(moment)
        moment = after
        return httpx.Response(200, json={
            "model": "fixture", "choices": [{"message": {"content": "OK"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12,
                      "prompt_tokens_details": {"cached_tokens": 0}},
        })

    monkeypatch.setattr(ManagedSharedProvider, "_invoke_response", dispatch_after_queue)
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        async def transport(self):
            return http

        monkeypatch.setattr(ManagedSharedProvider, "_relay_client", transport)
        provider = ExpertRegistry(shared_owner_id="teacher").get(current_route.config.shared_model_id)
        with response_timeout_scope(30, response_only=True) as scope:
            if stage == "exhausted":
                with pytest.raises(SharedPoolLimitError, match="shared_pool_weekly_limit_reached"):
                    await provider.ainvoke([HumanMessage(content="Question")], max_output_tokens=256)
                assert scope.attempt_count == 0
                assert sends == []
            else:
                result = await provider.ainvoke([HumanMessage(content="Question")], max_output_tokens=256)
                assert result.content == "OK"
                assert scope.attempt_count == 1
                assert sends == [before if stage == "already_sent" else after]

    expected = [(before.timestamp(), "settled")] if stage == "already_sent" else [
        (before.timestamp(), "released"), (after.timestamp(), "settled"),
    ]
    assert sorted((row.created_at, row.state) for row in rows()) == expected
    with session_scope() as session:
        assert session.get(SharedKey, current_route.id).held_nano_usd == 0


def test_pending_settlement_is_idempotent_and_keeps_original_week(current_route):
    before = datetime.fromisoformat("2026-11-15T23:59:59+08:00")
    after = datetime.fromisoformat("2026-11-16T00:00:01+08:00")
    charge, _ = reserve("teacher", "fixture", 1000, now=before, key_route=current_route)
    finish("teacher", charge)
    assert rows()[0].state == "unknown"
    finish("teacher", charge, usage=usage(), now=after)
    finish("teacher", charge, rejected=True)
    assert rows()[0].cost_nano_usd == 139500 and rows()[0].week == "2026-11-09"


@pytest.mark.parametrize("bad", [None, {}, {"input_tokens": 1000}, usage(cached=800, written=800)])
def test_incomplete_usage_keeps_original_obligation(current_route, bad):
    charge, _ = reserve("teacher", "fixture", 1000, key_route=current_route)
    if bad is None:
        finish("teacher", charge)
    else:
        with pytest.raises(ModelQuotaError):
            finish("teacher", charge, usage=bad)
    assert rows()[0].state == "unknown" and rows()[0].cost_nano_usd is None
