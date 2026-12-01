"""Atomic weekly USD reservations, settled only from official OpenAI usage.

Prices verified 2026-11-16: developers.openai.com/api/docs/models/{model}.
Standard/global processing, 30-minute cache writes; no hosted tools. Reasoning
is already included in output tokens. Integer nanodollars avoid money rounding.
Legacy daily admission is intentionally independent of this service.
"""
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import case, func, select, text

from backend.db.model_quota_models import SharedModelChargeRecord as Charge
from backend.db.models import UserRecord
from backend.db.shared_key_models import ClosedAccountKeyHold, SharedKeyPool
from backend.db.session import get_session
from backend.services.shared_keys import POOL_ID, apply_key_cost, bounded_output, closed_hold_id, reserve_key, settle_key
from backend.services.business_config import read_business_config
from backend.services.model_quota import ModelQuotaError

NANO_USD = 1_000_000_000
PRICE_VERSION = "openai-standard-20261116"
SGT = ZoneInfo("Asia/Singapore")
# Nanodollars per token: ordinary input, cached input, cache write, output.
PRICES = {
    "gpt-6-luna": (100, 10, 125, 500),
    "gpt-6.1-terra": (1000, 50, 1250, 5000),
    "gpt-6.1-sol": (2000, 100, 2500, 10000),
}


def week_window(now=None):
    now = (now or datetime.now(timezone.utc)).astimezone(SGT)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=now.weekday())
    return start.date().isoformat(), (start + timedelta(days=7)).isoformat()


def _number(value):
    if type(value) is not int or value < 0:
        raise ModelQuotaError("shared_pool_usage_unavailable")
    return value


def rates(model, input_tokens):
    if model not in PRICES:
        raise ModelQuotaError("shared_pool_billing_unavailable")
    price = PRICES[model]
    # The long-context rate applies to the entire request, not the excess.
    return tuple(p * 2 for p in price[:3]) + (price[3] * 3 // 2,) if input_tokens > 272000 else price


def _charge_rates(model, inputs, tariff):
    if tariff is None:
        return rates(model, inputs)
    return tuple(tariff[k] for k in ("input_rate", "cached_rate", "write_rate", "output_rate"))


def actual_charge(model, usage, tariff=None):
    """No tokenizer/character fallback; missing or inconsistent usage is unknown."""
    if not isinstance(usage, dict) or not isinstance(usage.get("input_tokens_details"), dict):
        raise ModelQuotaError("shared_pool_usage_unavailable")
    inputs, outputs, total = (_number(usage.get(k)) for k in ("input_tokens", "output_tokens", "total_tokens"))
    details = usage["input_tokens_details"]
    cached, written = (_number(details.get(k)) for k in ("cached_tokens", "cache_write_tokens"))
    if total != inputs + outputs or cached + written > inputs:
        raise ModelQuotaError("shared_pool_usage_unavailable")
    split = details.get("cache_write_tokens_details")
    if split is not None and (not isinstance(split, dict) or
            _number(split.get("ttl_30m_tokens")) != written or _number(split.get("ttl_12h_tokens")) != 0):
        raise ModelQuotaError("shared_pool_usage_unavailable")
    output_details = usage.get("output_tokens_details")
    reasoning = _number(output_details.get("reasoning_tokens")) if isinstance(output_details, dict) else None
    if reasoning is not None and reasoning > outputs:
        raise ModelQuotaError("shared_pool_usage_unavailable")
    ordinary_rate, cached_rate, write_rate, output_rate = _charge_rates(model, inputs, tariff)
    cost = (inputs - cached - written) * ordinary_rate + cached * cached_rate + written * write_rate + outputs * output_rate
    # Persist counters only, never arbitrary upstream metadata or content.
    facts = {"input_tokens": inputs, "output_tokens": outputs, "total_tokens": total,
             "cached_tokens": cached, "cache_write_tokens": written, "reasoning_tokens": reasoning}
    return cost, facts


def _lock_owner(session, owner, *, require_active=True):
    if session.bind.dialect.name == "sqlite":
        session.execute(text("BEGIN IMMEDIATE"))
    row = session.scalar(select(UserRecord).where(UserRecord.id == owner).with_for_update())
    if require_active and (row is None or not row.is_active):
        raise ModelQuotaError("model_quota_owner_unavailable")
    return row


def _totals(session, owner, week):
    spent, pending, requests, unknown, unknown_amount = session.execute(select(
        func.coalesce(func.sum(case((Charge.state == "settled", Charge.cost_nano_usd), else_=0)), 0),
        func.coalesce(func.sum(case((Charge.state.in_(("reserved", "unknown")), Charge.reserved_nano_usd), else_=0)), 0),
        func.count(Charge.id),
        func.coalesce(func.sum(case((Charge.state == "unknown", 1), else_=0)), 0),
        func.coalesce(func.sum(case((Charge.state == "unknown", Charge.reserved_nano_usd), else_=0)), 0),
    ).where(Charge.owner_id == owner, Charge.week == week)).one()
    return int(spent), int(pending), int(requests), int(unknown), int(unknown_amount)


def _limit(config, now=None):
    through = config.values.get("shared_pool_valid_through")
    if through and (now or datetime.now(timezone.utc)).astimezone(SGT).date().isoformat() > through:
        return 0
    return int(config.values["shared_pool_weekly_limit_cents"]) * (NANO_USD // 100)


def reserve(owner, model, input_tokens, *, max_output_tokens=128000, now=None, key_route=None):
    """Reserve the worst priced input and bounded output before sending."""
    inputs = _number(input_tokens)
    maximum = _number(max_output_tokens)
    tariff = key_route.tariff if key_route else None
    if inputs > (tariff["max_input"] if tariff else 922000) or not 16 <= maximum <= (tariff["max_output"] if tariff else 128000):
        raise ModelQuotaError("shared_pool_request_too_large")
    rate = _charge_rates(model, inputs, tariff)
    input_hold = inputs * max(rate[:3])
    week, _ = week_window(now)
    with get_session() as session:
        try:
            _lock_owner(session, owner)
            limit = _limit(read_business_config(session, owner), now)
            if limit <= 0:
                raise ModelQuotaError("shared_pool_weekly_limit_reached")
            spent, pending, _, _, unknown_amount = _totals(session, owner, week)
            remaining = limit - spent - pending
            maximum = bounded_output(maximum, remaining - input_hold, rate[3])
            if maximum < 16:
                if pending and limit - spent >= input_hold + 16 * rate[3]:
                    # Unknown holds stay reserved. Wait if ordinary in-flight
                    # calls could free enough balance without touching them.
                    can_wait = limit - spent - unknown_amount >= input_hold + 16 * rate[3]
                    raise ModelQuotaError("shared_pool_budget_pending" if can_wait else "shared_pool_usage_unavailable")
                raise ModelQuotaError("shared_pool_weekly_limit_reached")
            maximum = reserve_key(session, key_route, input_hold, rate[3], maximum)
            charge_id = uuid4().hex
            session.add(Charge(id=charge_id, owner_id=owner, week=week, model=model, shared_key_id=key_route.id if key_route else None,
                state="reserved", reserved_nano_usd=input_hold + maximum * rate[3],
                tariff=tariff, price_version="platform-contract-v1" if tariff else PRICE_VERSION, created_at=(now or datetime.now(timezone.utc)).timestamp()))
            session.commit()
            return charge_id, maximum
        except BaseException:
            session.rollback()
            raise


def _finish_after_closure(session, owner, charge_id, usage, rejected):
    if usage is None and not rejected:
        return
    session.get(SharedKeyPool, POOL_ID, with_for_update=True)
    hold = session.get(ClosedAccountKeyHold, closed_hold_id(owner, charge_id))
    if hold:
        cost = 0 if rejected else actual_charge(hold.model, usage, hold.tariff)[0]
        apply_key_cost(session, hold.key_id, hold.reserved_nano_usd, cost)
        session.delete(hold)


def finish(owner, charge_id, *, usage=None, response_id=None, rejected=False, now=None):
    """Idempotent settlement; interruptions keep a durable hold across restarts."""
    with get_session() as session:
        try:
            # Disabling an account blocks new admissions, not settlement of
            # requests already sent while the account was active.
            if _lock_owner(session, owner, require_active=False) is None:
                _finish_after_closure(session, owner, charge_id, usage, rejected)
                session.commit()
                raise ModelQuotaError("model_quota_owner_unavailable")
            row = session.scalar(select(Charge).where(Charge.id == charge_id, Charge.owner_id == owner))
            if row is None:
                raise ModelQuotaError("shared_pool_usage_unavailable")
            if row.state in ("settled", "released"):
                return
            if isinstance(response_id, str):
                row.response_id = response_id[:128]
            row.settled_at = (now or datetime.now(timezone.utc)).timestamp()
            error = None
            if rejected:
                row.state = "released"
            elif usage is None:
                row.state = "unknown"
            else:
                try:
                    cost, facts = actual_charge(row.model, usage, row.tariff)
                    row.cost_nano_usd, row.usage, row.state = cost, facts, "settled"
                    if cost > row.reserved_nano_usd:
                        error = ModelQuotaError("shared_pool_usage_unavailable")
                except ModelQuotaError as exc:
                    row.state, error = "unknown", exc
            settle_key(session, row)
            session.commit()
            if error:
                raise error
        except BaseException:
            session.rollback()
            raise


def current_remaining(session, owner, now=None):
    week, _ = week_window(now)
    spent, pending, *_ = _totals(session, owner, week)
    return max(0, _limit(read_business_config(session, owner), now) - spent - pending)


def check_owner_dispatch(owner, charge_id):
    with get_session() as session:
        charge = session.get(Charge, charge_id)
        week, _ = week_window()
        user = session.get(UserRecord, owner)
        if not user or not user.is_active or not charge or charge.owner_id != owner or charge.week != week or charge.state != "reserved":
            raise ModelQuotaError("model_quota_owner_unavailable")
        limit = _limit(read_business_config(session, owner))
        spent, held, *_ = _totals(session, owner, week)
        if limit <= 0 or spent + held > limit:
            raise ModelQuotaError("shared_pool_weekly_limit_reached")


def weekly_usage(session, owner, *, config=None, now=None):
    week, resets = week_window(now)
    limit = _limit(config or read_business_config(session, owner), now)
    spent, pending, requests, unknown, _ = _totals(session, owner, week)
    from backend.services.shared_connections import active_offers
    usable = bool(active_offers(session, remaining=max(0, limit-spent-pending)))
    return {"available": usable, "valid_through": (config or read_business_config(session, owner)).values.get("shared_pool_valid_through") or None,
            "week": week, "timezone": "Asia/Singapore", "resets_at": resets,
            "limit_usd": limit / NANO_USD if usable else 0, "spent_usd": spent / NANO_USD,
            "reserved_usd": pending / NANO_USD, "remaining_usd": max(0, limit-spent-pending) / NANO_USD if usable else 0,
            "requests": requests, "unknown_requests": unknown}
