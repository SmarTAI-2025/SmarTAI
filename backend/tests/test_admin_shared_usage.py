from datetime import datetime

from backend.api.admin import router as account_router
from backend.db.model_quota_models import ModelDailyUsageRecord
from backend.db.models import UserRecord
from backend.db.session import session_scope
from backend.services.shared_weekly_budget import reserve, finish
from backend.tests.test_admin_business_config import client, headers
from backend.tests.test_shared_weekly_budget import usage


def test_shared_report_dates_states_tokens_and_other_owner(client):
    start = datetime.fromisoformat("2026-11-15T16:00:00+00:00")
    last = datetime.fromisoformat("2026-11-16T15:59:59.999999+00:00")
    end = datetime.fromisoformat("2026-11-16T16:00:00+00:00")

    def admit(owner, when):
        return reserve(owner, "gpt-6-luna", 1000, max_output_tokens=100, now=when)[0]

    # Both surrounding calendar days and this same-day request by another
    # teacher must be excluded. Later settlement belongs to the admission day.
    for when, owner in [(datetime.fromisoformat("2026-11-15T15:59:59+00:00"), "teacher"),
                        (end, "teacher"), (start, "other"), (start, "teacher")]:
        finish(owner, admit(owner, when), usage=usage(), response_id="private-response", now=end)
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
