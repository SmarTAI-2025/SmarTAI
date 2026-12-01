"""Money, week boundaries and exclusive routing using fake official responses."""
from datetime import datetime

import pytest
from sqlalchemy import select

from backend.db.model_quota_models import SharedModelChargeRecord
from backend.db.session import session_scope
from backend.domain.errors import RecognitionError
from backend.llm.registry import SharedPoolLimitError
from backend.services.model_quota import ModelQuotaError
from backend.services.shared_weekly_budget import actual_charge, reserve, finish, week_window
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
