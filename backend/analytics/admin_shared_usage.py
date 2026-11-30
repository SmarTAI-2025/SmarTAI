"""Read-only shared API costs, by original admission time in Singapore."""
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.db.model_quota_models import ModelDailyUsageRecord as Daily
from backend.db.model_quota_models import SharedModelChargeRecord as Charge
from backend.services.shared_weekly_budget import NANO_USD, SGT


def _usd(nanodollars):
    return format(Decimal(nanodollars) / NANO_USD, "f")


def shared_usage_report(session: Session, owner_id: str, start_date: date, end_date: date):
    start = datetime.combine(start_date, time.min, SGT)
    end = datetime.combine(end_date + timedelta(days=1), time.min, SGT)
    first_week = start_date - timedelta(days=start_date.weekday())
    last_week = end_date - timedelta(days=end_date.weekday())
    rows = session.execute(
        select(Charge.state, func.count(), func.sum(Charge.cost_nano_usd),
               func.sum(Charge.reserved_nano_usd),
               func.sum(Charge.usage["input_tokens"].as_integer()),
               func.sum(Charge.usage["output_tokens"].as_integer()))
        .where(Charge.owner_id == owner_id,
               Charge.week.between(first_week.isoformat(), last_week.isoformat()),
               Charge.created_at >= start.timestamp(), Charge.created_at < end.timestamp())
        .group_by(Charge.state)
    )
    counts = dict.fromkeys(("settled", "reserved", "unknown", "released"), 0)
    settled = pending = unknown = inputs = outputs = 0
    for state, count, cost, held, input_tokens, output_tokens in rows:
        counts[state] = count
        if state == "settled":
            settled, inputs, outputs = cost, int(input_tokens or 0), int(output_tokens or 0)
        elif state == "reserved":
            pending = held
        elif state == "unknown":
            unknown = held

    # The legacy table stores UTC-day counters, with no individual timestamps
    # or settled prices. Keep those units explicit when a boundary cuts a day.
    first_utc = start.astimezone(timezone.utc).date().isoformat()
    last_utc = (end - timedelta(microseconds=1)).astimezone(timezone.utc).date().isoformat()
    legacy_requests, legacy_tokens = session.execute(
        select(func.sum(Daily.requests), func.sum(Daily.estimated_input_tokens))
        .where(Daily.owner_id == owner_id, Daily.scope == "shared",
               Daily.day.between(first_utc, last_utc))
    ).one()
    return {
        "requests": counts, "settled_usd": _usd(settled), "pending_usd": _usd(pending),
        "unknown_usd": _usd(unknown), "input_tokens": inputs, "output_tokens": outputs,
        "legacy_utc_days": {"start": first_utc, "end": last_utc,
                            "requests": int(legacy_requests or 0),
                            "estimated_input_tokens": int(legacy_tokens or 0)},
    }
