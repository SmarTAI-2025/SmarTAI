from datetime import datetime

from backend.api.admin import router as account_router
from backend.db.model_quota_models import ModelDailyUsageRecord
from backend.db.models import UserRecord
from backend.db.session import session_scope
from backend.services.shared_weekly_budget import reserve, finish
from backend.tests.test_admin_business_config import client, headers, save
from backend.tests.test_shared_weekly_budget import usage


def test_shared_report_dates_states_tokens_and_other_owner(client, monkeypatch):
    from backend.tests.shared_pool_fixtures import seed_model
    _, route = seed_model(monkeypatch)
    start = datetime.fromisoformat("2026-11-15T16:00:00+00:00")
    last = datetime.fromisoformat("2026-11-16T15:59:59.999999+00:00")
    end = datetime.fromisoformat("2026-11-16T16:00:00+00:00")

    def admit(owner, when):
        return reserve(owner, "fixture", 1000, key_route=route, max_output_tokens=100, now=when)[0]

    # Both surrounding calendar days and this same-day request by another
    # teacher must be excluded. Later settlement belongs to the admission day.
    measured = usage()
    measured["input_tokens_details"]["cache_write_tokens_details"] = {"ttl_30m_tokens": 200, "ttl_12h_tokens": 100}
    for when, owner in [(datetime.fromisoformat("2026-11-15T15:59:59+00:00"), "teacher"),
                        (end, "teacher"), (start, "other"), (start, "teacher")]:
        finish(owner, admit(owner, when), usage=measured, response_id="private-response", now=end)
    admit("teacher", last)
    finish("teacher", admit("teacher", start))
    finish("teacher", admit("teacher", start), rejected=True)
    with session_scope() as session:
        for owner, scope, day, count in [
            ("teacher", "shared", "2026-11-15", 3), ("teacher", "shared", "2026-11-16", 4),
            ("teacher", "history", "2026-11-15", 100), ("other", "shared", "2026-11-16", 100),
            ("teacher", "shared", "2026-11-17", 100),
        ]:
            session.add(ModelDailyUsageRecord(owner_id=owner, scope=scope, day=day,
                        requests=count, estimated_input_tokens=count * 10, last_admitted_at=0))
    path = "/admin/business-config/users/teacher/shared-usage"
    params = {"start_date": "2026-11-16", "end_date": "2026-11-16"}
    result = client.get(path, headers=headers(), params=params)
    assert result.status_code == 200, result.text
    assert result.json() == {
        "requests": {"settled": 1, "reserved": 1, "released": 1, "unknown": 1},
        "settled_usd": "0.0001395", "pending_usd": "0.000175", "unknown_usd": "0.000175",
        "input_tokens": 1000, "output_tokens": 100,
        "cached_tokens": 200, "cache_write_tokens": 300, "reasoning_tokens": 50,
        "cache_write_by_lifetime": {"30m": 200, "12h": 100},
        "legacy_utc_days": {"start": "2026-11-15", "end": "2026-11-16", "requests": 7, "estimated_input_tokens": 70},
    }
    assert client.get(path, params=params).status_code == 401
    assert client.get(path, headers=headers("teacher"), params=params).status_code == 403
    assert client.get(path.replace("teacher", "missing"), headers=headers(), params=params).status_code == 404
    assert client.get(path, headers=headers(), params={**params, "end_date": "2026-11-15"}).status_code == 422
    empty = client.get(path, headers=headers(), params={"start_date": "2020-01-01", "end_date": "2020-01-01"})
    assert empty.json()["settled_usd"] == "0"
    assert not any(empty.json()["requests"].values())


def test_admin_search_returns_literal_partial_name_or_email(client):
    client.app.include_router(account_router)
    with session_scope() as session:
        teacher = session.get(UserRecord, "teacher")
        teacher.username = "Demo_Example"
        teacher.email = "finance%check@example.edu"

    def ids(search):
        result = client.get("/admin/users", params={"search": search, "page": 1}, headers=headers())
        assert result.status_code == 200
        return [row["id"] for row in result.json()["items"]]
    for term in ["o_Exa", "NCE%Ch", "_", "%"]:
        assert ids(term) == ["teacher"]
    assert ids("missing") == []

def test_demo_cannot_receive_formal_pool_spend_or_limit(client):
    from backend.services.frontier_demo import USER_PREFIX
    guest = USER_PREFIX + "test"
    with session_scope() as session:
        session.add(UserRecord(id=guest, username=guest, role="teacher", password_hash=""))
    path = f"/admin/business-config/users/{guest}"
    report = client.get(path + "/shared-usage", params={"start_date": "2026-11-16", "end_date": "2026-11-16"}, headers=headers())
    assert report.status_code == 409
    assert report.json()["detail"]["code"] == "demo_shared_usage_unattributed"
    config = client.get(path, headers=headers()).json()
    assert config["shared_quota_applicable"] is False and "model_usage" not in config
    assert not any(k.startswith("shared_pool_") for k in config["fields"])
    for key, value, error in [
        ("shared_pool_weekly_limit_cents", 0, "demo_uses_global_daily_quota"),
        ("shared_pool_valid_through", "2027-01-01", "demo_uses_global_daily_quota"),
        ("shared_pool_daily_request_limit", 0, "invalid_business_configuration"),
        ("shared_pool_daily_estimated_token_limit", 0, "invalid_business_configuration"),
    ]:
        rejected = save(client, {key: value, "knowledge_storage_quota_bytes": 20}, user=guest)
        assert rejected.status_code == 422
        assert rejected.json()["detail"]["code"] == error
    assert client.get(path, headers=headers()).json()["version"] == 0
    assert save(client, {"knowledge_storage_quota_bytes": 20}, user=guest).status_code == 200
