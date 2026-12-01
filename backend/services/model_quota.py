"""Daily Task Ask admission and teacher quota summaries."""
from datetime import datetime, timedelta, timezone
from sqlalchemy import func, select, text
from backend.config import settings
from backend.db.model_quota_models import ModelDailyUsageRecord
from backend.db.models import UserRecord
from backend.db.session import get_session
from backend.services.business_config import read_business_config

class ModelQuotaError(RuntimeError):
    retryable = False

def utc_now():
    return datetime.now(timezone.utc)

def admit_model_call(owner_id: str, scope: str, *, now=None):
    """Admit one history query against its UTC day limit and persistent cooldown."""
    if scope != "history":
        raise ValueError("Unrecognized daily quota scope")
    moment = (now or utc_now()).astimezone(timezone.utc)
    day = moment.date().isoformat()
    with get_session() as session:
        if session.bind.dialect.name == "sqlite":
            session.execute(text("BEGIN IMMEDIATE"))
        owner = session.scalar(select(UserRecord).where(UserRecord.id == owner_id).with_for_update())
        if owner is None:
            raise ModelQuotaError("model_quota_owner_unavailable")
        limit = int(read_business_config(session, owner_id).values["history_query_llm_daily_limit"])
        row = session.get(ModelDailyUsageRecord, (owner_id, scope, day))
        if limit >= 0 and (row.requests if row else 0) >= limit:
            raise ModelQuotaError("history_query_daily_limit_reached")
        last = session.scalar(select(func.max(ModelDailyUsageRecord.last_admitted_at)).where(
            ModelDailyUsageRecord.owner_id == owner_id, ModelDailyUsageRecord.scope == scope))
        if last is not None and moment.timestamp() - last < max(0, settings.history_query_llm_cooldown_seconds):
            raise ModelQuotaError("history_query_cooldown")
        if row is None:
            row = ModelDailyUsageRecord(owner_id=owner_id, scope=scope, day=day, requests=0,
                                        estimated_input_tokens=0, sol_requests=0, sol_estimated_input_tokens=0)
            session.add(row)
        row.requests += 1
        row.last_admitted_at = moment.timestamp()
        session.commit()

def model_usage(session, owner_id: str, *, config=None, now=None):
    moment = (now or utc_now()).astimezone(timezone.utc)
    config = config or read_business_config(session, owner_id)
    day = moment.date().isoformat()
    history = session.get(ModelDailyUsageRecord, (owner_id, "history", day))
    requests = history.requests if history else 0
    limit = int(config.values["history_query_llm_daily_limit"])
    from backend.services.shared_weekly_budget import weekly_usage
    return {
        "day": day, "timezone": "UTC",
        "resets_at": datetime.combine(moment.date() + timedelta(days=1), datetime.min.time(), timezone.utc).isoformat(),
        "history_enabled": settings.history_query_llm_enabled,
        "history": {"requests": requests, "request_limit": limit,
                    "estimated_input_tokens": history.estimated_input_tokens if history else 0, "estimated_token_limit": -1,
                    "remaining_requests": None if limit < 0 else max(0, limit - requests)},
        "shared_pool_enabled": settings.shared_pool_enabled and settings.shared_pool_quota_mode == "weekly_usd",
        "shared_quota_mode": "weekly_usd",
        "shared_weekly": weekly_usage(session, owner_id, config=config, now=moment),
    }
