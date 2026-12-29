"""Reserve recurring USD balances and settle from protocol usage and frozen tariffs."""
from datetime import datetime, timedelta, timezone
from math import ceil
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import case, func, select, text

from backend.db.model_quota_models import SharedModelChargeRecord as Charge
from backend.db.models import UserRecord
from backend.db.shared_key_models import ClosedAccountKeyHold, SharedKey, SharedKeyPool
from backend.db.session import get_session
from backend.services.frontier_demo import USER_PREFIX, active_demo_user
from backend.services.shared_keys import (
    DEMO_POOL_ID, DEMO_PRICE_VERSION, POOL_ID, RouteChanged, apply_key_cost, closed_hold_id, reserve_key, settle_key,
)
from backend.services.business_config import read_business_config
from backend.services.model_quota import ModelQuotaError
from backend.services.shared_tariffs import (
    CACHE_WRITE_LIFETIMES, exact_rate, maximum_request_fee, rates_for, reservation_price,
)

NANO_USD = 1_000_000_000
SGT = ZoneInfo("Asia/Singapore")
# Settlement only for pre-migration obligations without a frozen tariff.
# New reservations always require an explicitly published model and contract.
_HISTORICAL_SETTLEMENT_PRICES = {
    "gpt-6-luna": (100, 10, 125, 500),
    "gpt-6.1-terra": (1000, 50, 1250, 5000),
    "gpt-6.1-sol": (2000, 100, 2500, 10000),
}


def quota_window(period, now):
    start = now.astimezone(SGT).replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "daily":
        return start, start + timedelta(days=1)
    if period == "monthly":
        start = start.replace(day=1)
        return start, (start + timedelta(days=32)).replace(day=1)
    start -= timedelta(days=start.weekday())
    return start, start + timedelta(days=7)


def week_window(now=None):
    start, end = quota_window("weekly", now or datetime.now(timezone.utc))
    return start.date().isoformat(), end.isoformat()


def _number(value):
    if type(value) is not int or value < 0:
        raise ModelQuotaError("shared_pool_usage_unavailable")
    return value


def _historical_settlement_rates(model, input_tokens):
    if model not in _HISTORICAL_SETTLEMENT_PRICES:
        raise ModelQuotaError("shared_pool_billing_unavailable")
    price = _HISTORICAL_SETTLEMENT_PRICES[model]
    # The long-context rate applies to the entire request, not the excess.
    return tuple(p * 2 for p in price[:3]) + (price[3] * 3 // 2,) if input_tokens > 272000 else price


def _cache_write_cost(details, written, prices, *, historical):
    default_price = exact_rate(prices["write_rate"])
    prices_by_lifetime = prices.get("cache_write_rates", {})
    split = details.get("cache_write_tokens_details")
    if split is None:
        # An aggregate receipt uses this tier's general write rate.
        return written * default_price, {}

    fields = {f"ttl_{lifetime}_tokens": lifetime for lifetime in CACHE_WRITE_LIFETIMES}
    if not isinstance(split, dict) or split.keys() - fields.keys():
        raise ModelQuotaError("shared_pool_usage_unavailable")
    counts = {key: _number(value) for key, value in split.items()}
    if sum(counts.values()) != written or (historical and any(
            count for key, count in counts.items() if key != "ttl_30m_tokens")):
        raise ModelQuotaError("shared_pool_usage_unavailable")
    cost = sum(count * exact_rate(prices_by_lifetime.get(fields[key], default_price))
               for key, count in counts.items())
    return cost, counts


def actual_charge(model, usage, tariff=None):
    """No tokenizer/character fallback; missing or inconsistent usage is unknown."""
    if not isinstance(usage, dict) or not isinstance(usage.get("input_tokens_details"), dict):
        raise ModelQuotaError("shared_pool_usage_unavailable")
    inputs, outputs, total = (_number(usage.get(k)) for k in ("input_tokens", "output_tokens", "total_tokens"))
    details = usage["input_tokens_details"]
    cached, written = (_number(details.get(k)) for k in ("cached_tokens", "cache_write_tokens"))
    if total != inputs + outputs or cached + written > inputs:
        raise ModelQuotaError("shared_pool_usage_unavailable")
    output_details = usage.get("output_tokens_details")
    reasoning = _number(output_details.get("reasoning_tokens")) if isinstance(output_details, dict) else None
    if reasoning is not None and reasoning > outputs:
        raise ModelQuotaError("shared_pool_usage_unavailable")
    if tariff is None:
        historical = _historical_settlement_rates(model, inputs)
        prices = dict(zip(("input_rate", "cached_rate", "write_rate", "output_rate"), historical))
    else:
        prices = rates_for(tariff, inputs, outputs)
    write_cost, write_counts = _cache_write_cost(details, written, prices, historical=tariff is None)
    cost = (
        (inputs - cached - written) * exact_rate(prices["input_rate"])
        + cached * exact_rate(prices["cached_rate"])
        + write_cost
        + outputs * exact_rate(prices["output_rate"])
        + prices.get("request_fee_nano_usd", 0)
    )
    # Persist counters only, never arbitrary upstream metadata or content.
    facts = {"input_tokens": inputs, "output_tokens": outputs, "total_tokens": total,
             "cached_tokens": cached, "cache_write_tokens": written, "reasoning_tokens": reasoning}
    if write_counts:
        facts["cache_write_tokens_details"] = write_counts
    # Round the total once to the smallest unit the ledger can store.
    return ceil(cost), facts


def _lock_owner(session, owner, *, require_active=True):
    if session.bind.dialect.name == "sqlite":
        session.execute(text("BEGIN IMMEDIATE"))
    row = session.scalar(select(UserRecord).where(UserRecord.id == owner).with_for_update())
    if require_active and (row is None or not row.is_active):
        raise ModelQuotaError("model_quota_owner_unavailable")
    return row


def _totals(session, owner, window):
    start, end = window
    # Keep the original Monday bucket and its index; the timestamp defines
    # which charges count if an administrator changes the allowance period.
    first_week, _ = week_window(start)
    last_week, _ = week_window(end - timedelta(microseconds=1))
    spent, pending, requests, unknown, unknown_amount = session.execute(select(
        func.coalesce(func.sum(case((Charge.state == "settled", Charge.cost_nano_usd), else_=0)), 0),
        func.coalesce(func.sum(case((Charge.state.in_(("reserved", "unknown")), Charge.reserved_nano_usd), else_=0)), 0),
        func.count(Charge.id),
        func.coalesce(func.sum(case((Charge.state == "unknown", 1), else_=0)), 0),
        func.coalesce(func.sum(case((Charge.state == "unknown", Charge.reserved_nano_usd), else_=0)), 0),
    ).where(
        Charge.owner_id == owner,
        Charge.week.between(first_week, last_week),
        Charge.created_at >= start.timestamp(),
        Charge.created_at < end.timestamp(),
    )).one()
    return int(spent), int(pending), int(requests), int(unknown), int(unknown_amount)


def _limit(config, now=None):
    through = config.values.get("shared_pool_valid_through")
    if through and (now or datetime.now(timezone.utc)).astimezone(SGT).date().isoformat() > through:
        return 0
    return int(config.values["shared_pool_weekly_limit_cents"]) * (NANO_USD // 100)


def _platform_funds(session, owner, moment, minimum, *, input_counted):
    config = read_business_config(session, owner)
    window = quota_window(config.values["shared_pool_quota_period"], moment)
    limit = _limit(config, moment)
    if limit <= 0:
        raise ModelQuotaError("shared_pool_weekly_limit_reached")
    spent, pending, _, _, unknown_amount = _totals(session, owner, window)
    remaining = limit - spent - pending
    if remaining < minimum:
        if pending and limit - spent >= minimum:
            # Only in-flight calls can free enough without touching unknown holds.
            can_wait = limit - spent - unknown_amount >= minimum
            raise ModelQuotaError("shared_pool_budget_pending" if can_wait else "shared_pool_usage_unavailable")
        # A counted input's minimum is specific to this request. It cannot
        # establish that the entire allowance is exhausted for other pages.
        if input_counted and spent < limit:
            raise ModelQuotaError("shared_pool_request_too_large")
        raise ModelQuotaError("shared_pool_weekly_limit_reached")
    return remaining


def reserve(owner, model, input_tokens, *, key_route, max_output_tokens=32768, now=None):
    """Reserve the worst priced input and bounded output before sending."""
    inputs = None if input_tokens is None else _number(input_tokens)
    maximum = _number(max_output_tokens)
    if not key_route or not key_route.model_id or not key_route.tariff:
        raise ModelQuotaError("shared_pool_billing_unavailable")
    tariff = key_route.tariff
    if not maximum:
        raise ModelQuotaError("shared_pool_request_too_large")
    price = reservation_price(tariff, inputs, maximum)
    minimum = price.minimum
    with get_session() as session:
        try:
            user = _lock_owner(session, owner)
            moment = now or datetime.now(timezone.utc)
            week, _ = week_window(moment)
            demo = key_route.scope == DEMO_POOL_ID
            if demo and not active_demo_user(user, moment.timestamp()):
                raise ModelQuotaError("model_quota_owner_unavailable")
            # Demo admission already consumes the visitor quota. Apply only the
            # selected Demo Key's USD cap here, independently of teacher limits.
            remaining = 2**63 - 1 if demo else _platform_funds(
                session, owner, moment, minimum, input_counted=price.input_counted)
            maximum, hold = reserve_key(session, key_route, price, minimum, remaining)
            charge_id = uuid4().hex
            session.add(Charge(id=charge_id, owner_id=owner, week=week, model=model, shared_key_id=key_route.id,
                state="reserved", reserved_nano_usd=hold,
                tariff=tariff, price_version=DEMO_PRICE_VERSION if demo else "platform-contract-v1",
                created_at=moment.timestamp()))
            session.commit()
            return charge_id, maximum
        except BaseException:
            session.rollback()
            raise


def _finish_after_closure(session, owner, charge_id, usage, rejected):
    if usage is None and not rejected:
        return
    scope = DEMO_POOL_ID if owner.startswith(USER_PREFIX) else POOL_ID
    session.get(SharedKeyPool, scope, with_for_update=True)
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
    moment = now or datetime.now(timezone.utc)
    config = read_business_config(session, owner)
    window = quota_window(config.values["shared_pool_quota_period"], moment)
    spent, pending, *_ = _totals(session, owner, window)
    return max(0, _limit(config, moment) - spent - pending)


def check_count_eligibility(owner, *, now=None):
    with get_session() as session:
        moment = now or datetime.now(timezone.utc)
        config = read_business_config(session, owner)
        window = quota_window(config.values["shared_pool_quota_period"], moment)
        spent, *_ = _totals(session, owner, window)
        if spent >= _limit(config, moment):
            raise ModelQuotaError("shared_pool_weekly_limit_reached")


def check_owner_dispatch(owner, charge_id, *, now=None):
    with get_session() as session:
        charge = session.get(Charge, charge_id)
        user = session.get(UserRecord, owner)
        if not user or not user.is_active or not charge or charge.owner_id != owner or charge.state != "reserved":
            raise ModelQuotaError("model_quota_owner_unavailable")
        moment = now or datetime.now(timezone.utc)
        demo = charge.price_version == DEMO_PRICE_VERSION
        if demo:
            if not active_demo_user(user, moment.timestamp()):
                raise ModelQuotaError("model_quota_owner_unavailable")
        else:
            config = read_business_config(session, owner)
            window = quota_window(config.values["shared_pool_quota_period"], moment)
            start, end = window
            if not start.timestamp() <= charge.created_at < end.timestamp():
                # This dispatch has not started. Retry with a hold in the current period.
                raise RouteChanged()
        if not charge.shared_key_id:
            # A reset invalidates queued holds. Reselect and reserve before sending.
            raise RouteChanged()
        key = session.get(SharedKey, charge.shared_key_id)
        if key is None:
            raise RouteChanged()
        if key.limit_cents is not None:
            key_limit = key.limit_cents * (NANO_USD // 100)
            if key.spent_nano_usd >= key_limit or (
                key.spent_nano_usd + key.held_nano_usd > key_limit and maximum_request_fee(charge.tariff or {})
            ):
                # Another owner's settlement may invalidate this Key's holds.
                raise RouteChanged()
        if demo:
            return
        limit = _limit(config, moment)
        spent, held, *_ = _totals(session, owner, window)
        if limit <= 0 or spent >= limit or spent + held > limit:
            raise ModelQuotaError("shared_pool_weekly_limit_reached")


def weekly_usage(session, owner, *, config=None, now=None):
    moment = now or datetime.now(timezone.utc)
    config = config or read_business_config(session, owner)
    period = config.values["shared_pool_quota_period"]
    window = quota_window(period, moment)
    week, _ = week_window(moment)
    limit = _limit(config, moment)
    spent, pending, requests, unknown, _ = _totals(session, owner, window)
    from backend.services.shared_connections import active_offers
    balance = limit - spent - pending
    usable = bool(active_offers(session, remaining=balance))
    # Expiry disables access; it does not retroactively turn prior spending into debt.
    configured_limit = int(config.values["shared_pool_weekly_limit_cents"]) * (NANO_USD // 100)
    overdrawn = min(0, configured_limit - spent)
    return {"available": usable, "valid_through": config.values.get("shared_pool_valid_through") or None,
            "week": week, "quota_period": period, "timezone": "Asia/Singapore", "resets_at": window[1].isoformat(),
            "limit_usd": limit / NANO_USD if usable else 0, "spent_usd": spent / NANO_USD,
            "reserved_usd": pending / NANO_USD, "remaining_usd": (balance if usable else overdrawn) / NANO_USD,
            "requests": requests, "unknown_requests": unknown}
