"""Run only against the explicitly provided disposable PostgreSQL database."""
import os
from concurrent.futures import ThreadPoolExecutor
import pytest
from sqlalchemy import text
from backend.tests.test_postgres_integration import pg_database

pytestmark = pytest.mark.skipif(not os.environ.get("SMARTAI_TEST_POSTGRES_URL"), reason="Requires disposable PostgreSQL")


@pytest.mark.parametrize("blocked_by", ["storage_failure", "task_cleanup"])
def test_demo_cleanup_retry_order_does_not_starve_postgres(pg_database, monkeypatch, tmp_path, blocked_by):
    from backend.tests.test_frontier_demo_cleanup import test_failed_or_waiting_guest_does_not_starve_healthy_guest
    test_failed_or_waiting_guest_does_not_starve_healthy_guest(tmp_path, monkeypatch, blocked_by)


def test_demo_expiry_serializes_reclaims_and_preserves_global_budget(pg_database, monkeypatch, tmp_path):
    from sqlalchemy import select
    from backend.config import settings
    from backend.db.session import session_scope
    from backend.db.models import UserRecord, AccountClosureRecord
    from backend.db.frontier_demo_models import FrontierDemoDailyUsageRecord
    from backend.services import frontier_demo, account_closure
    from backend.storage.local import LocalStorage
    monkeypatch.setattr(settings, "frontier_demo_session_cooldown_seconds", 0)
    guest = frontier_demo.issue_user()
    with session_scope() as session:
        session.get(UserRecord, guest.id).created_at = 1
        session.add(UserRecord(id="formal", username="formal", email="test@example.edu",
                              password_hash="hash", role="teacher", created_at=1, updated_at=1))
    storage = LocalStorage(tmp_path)
    storage.save(f"users/{guest.id}/orphan", b"synthetic")
    monkeypatch.setattr(account_closure, "get_storage", lambda: storage)
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(lambda _: frontier_demo.queue_cleanup(), range(4))) == 1
    assert account_closure.process_one_closure(frontier_only=True, raise_errors=True)
    assert storage.list_keys("") == []
    with session_scope() as session:
        assert session.get(UserRecord, guest.id) is None
        assert session.get(UserRecord, "formal").is_active
        assert session.scalar(select(AccountClosureRecord)) is None
        assert session.scalar(select(FrontierDemoDailyUsageRecord)).sessions == 1


@pytest.mark.parametrize("previous", ["base", "0018_knowledge_ingestion", "0019_admin_usage_events", "0022_account_closures", "0023_business_configuration"])
def test_existing_postgres_branches_upgrade_with_legacy_identity(pg_database, monkeypatch, previous):
    from alembic import command
    from alembic.config import Config
    from backend.db.session import get_engine, admin_schema_ready
    from backend.auth import hash_password
    from fastapi.testclient import TestClient
    from backend.main import app
    engine = get_engine()
    with engine.begin() as connection:
        connection.exec_driver_sql("DROP SCHEMA public CASCADE")
        connection.exec_driver_sql("CREATE SCHEMA public")
    config = Config("alembic.ini")
    if previous != "base":
        command.upgrade(config, previous)
        with engine.begin() as connection:
            connection.execute(text("INSERT INTO users (id,username,email,role,password_hash,is_active,created_at,updated_at) VALUES ('legacy','legacy','legacy@example.edu','teacher',:password,true,1,1)"), {"password": hash_password("legacy-test-password")})
    command.upgrade(config, "head")
    assert admin_schema_ready()
    if previous != "base":
        client = TestClient(app)
        result = client.post("/auth/login", json={"username": "legacy", "password": "legacy-test-password"})
        assert result.status_code == 200, result.text
        assert result.json()["user"]["is_read_only"] is False
        from backend.auth import create_token
        token = create_token("legacy", "teacher")
        assert client.get("/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 200


def test_two_admins_cannot_concurrently_remove_all_management(pg_database):
    from backend.tests.test_admin_account_lifecycle import accounts, headers
    from backend.state import get_user_store
    from backend.models import User
    from backend.auth import hash_password
    from backend.db.session import session_scope
    from backend.db.models import UserRecord
    from sqlalchemy import select
    client, _, token_a, _ = accounts()
    get_user_store()["manager-b"] = User(id="manager-b", username="manager-b", email="b@example.edu", role="admin", password_hash=hash_password("second-admin-password"))
    token_b = client.post("/auth/login", json={"username": "manager-b", "password": "second-admin-password"}).json()["token"]
    def restrict(token, target):
        return client.patch(f"/admin/users/{target}/access", json={"access": "login_blocked", "reason": "concurrency_test"}, headers=headers(token)).status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(restrict, token_a, "manager-b")
        b = pool.submit(restrict, token_b, "manager")
        statuses = [a.result(timeout=15), b.result(timeout=15)]
    assert statuses.count(200) == 1, statuses
    assert all(status in {200,401,403,409} for status in statuses)
    with session_scope() as session:
        assert len(list(session.scalars(select(UserRecord.id).where(UserRecord.role == "admin", UserRecord.is_active.is_(True), UserRecord.is_read_only.is_(False))))) == 1


def test_business_config_concurrency_live_quota_and_private_permissions(pg_database, monkeypatch, tmp_path):
    from backend.tests.test_admin_account_lifecycle import accounts, headers
    from backend.tests.test_private_admin_app import private_app
    from backend.db.knowledge_storage_repository import knowledge_storage_usage
    _, user, admin, teacher = accounts()
    client = private_app(monkeypatch, tmp_path)
    from backend.auth import create_token
    admin = client.post("/api/auth/login", json={"username": "manager", "password": "admin-test-password"}).json()["token"]
    path = "/api/admin/business-config"
    assert client.get(path, headers=headers(teacher)).status_code == 401
    assert client.get(path, headers=headers(create_token(user.id, "teacher", session_scope="private-admin"))).status_code == 403
    def save(value):
        return client.patch(path, json={"changes": {"knowledge_storage_quota_bytes": value},
            "expected_version": 0, "reason": "isolated_postgres_concurrency"}, headers=headers(admin)).status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(save, [10, 20])) == [200, 409]
    view = client.get(path, headers=headers(admin)).json()
    global_limit = view["fields"]["knowledge_storage_quota_bytes"]["effective"]
    assert knowledge_storage_usage(user.id).limit_bytes == global_limit
    result = client.patch(path + "/users/" + user.id, json={
        "changes": {"knowledge_storage_quota_bytes": 0}, "expected_version": 0,
        "expected_global_version": view["version"], "reason": "isolated_user_quota"}, headers=headers(admin))
    assert result.status_code == 200, result.text
    assert knowledge_storage_usage(user.id).limit_bytes == 0
    audit = client.get("/api/admin/audit", headers=headers(admin)).json()
    assert all(item["actor_name"] == "manager" for item in audit)
    assert {item["action"] for item in audit} >= {"business_configuration_changed", "user_storage_configuration_changed"}
    assert next(item for item in audit if item["action"] == "user_storage_configuration_changed")["after_state"]["overrides"] == {"knowledge_storage_quota_bytes": 0}


def test_model_daily_admission_serializes_postgres_sessions(pg_database, monkeypatch):
    from backend.config import settings
    from backend.db.session import session_scope
    from backend.db.models import UserRecord
    from backend.db.business_config_models import BusinessConfigRecord
    from backend.services.model_quota import admit_model_call, ModelQuotaError, model_usage
    import time
    with session_scope() as session:
        session.add(UserRecord(id="quota-owner",username="quota-owner",role="teacher",password_hash="fake",is_active=True))
        session.add(BusinessConfigRecord(id="global",overrides={"history_query_llm_daily_limit":7},version=1,updated_at=time.time()))
    monkeypatch.setattr(settings, "history_query_llm_cooldown_seconds", 0)
    def call(_):
        try:admit_model_call("quota-owner","history");return True
        except ModelQuotaError:return False
    with ThreadPoolExecutor(max_workers=12) as pool:assert sum(pool.map(call,range(32)))==7
    with session_scope() as session:assert model_usage(session,"quota-owner")["history"]["requests"]==7


def test_managed_shared_key_cap_serializes_distinct_owners(pg_database, monkeypatch):
    from datetime import datetime
    from backend.analytics.admin_shared_usage import shared_usage_report
    from backend.db.models import UserRecord
    from backend.db.session import session_scope
    from backend.services.shared_keys import RouteChanged
    from backend.services.shared_weekly_budget import SGT, finish, reserve
    from backend.tests.test_shared_weekly_budget import usage

    with session_scope() as session:
        for owner in ("user-a", "user-b"):
            session.add(UserRecord(id=owner, username=owner, role="teacher", password_hash="unused"))
    from backend.tests.shared_pool_fixtures import seed_model
    _, route = seed_model(monkeypatch, limit=1,
        price=dict(input_rate=0, cached_rate=0, write_rate=0, output_rate=10000))
    def attempt(owner):
        try:
            charge, maximum = reserve(owner, "fixture", 1000, key_route=route)
            return maximum, owner, charge
        except RouteChanged:
            return 0, owner, None
    with ThreadPoolExecutor(2) as executor:
        rejected, admitted = sorted(executor.map(attempt, ("user-a", "user-b")))
    assert rejected[0] == 0 and admitted[0] == 1000
    measured = usage()
    measured["input_tokens_details"]["cache_write_tokens_details"] = {"ttl_5m_tokens": 100, "ttl_1h_tokens": 200}
    _, owner, charge = admitted
    finish(owner, charge, usage=measured)
    today = datetime.now(SGT).date()
    with session_scope() as session:
        report = shared_usage_report(session, owner, today, today)
    assert report["cache_write_by_lifetime"] == {"5m": 100, "1h": 200}
    assert report["settled_usd"] == "0.001"


@pytest.mark.parametrize(("write_rate", "expected"), [(150, 14830), (112.5, 14718)])
def test_long_published_model_tariff_survives_closure(pg_database, monkeypatch, write_rate, expected):
    from backend.config import settings
    from backend.db.models import UserRecord
    from backend.db.session import session_scope
    from backend.db.shared_key_models import SharedConnection, SharedKey, SharedKeyModelOffer, SharedKeyPool
    from backend.services.shared_connections import offer_config
    from backend.services.shared_keys import KeyRoute, detach_unsettled_key_holds
    from backend.services.model_quota import ModelQuotaError
    from backend.services.shared_weekly_budget import reserve, finish
    from backend.tests.test_shared_weekly_budget import usage
    monkeypatch.setattr(settings, "shared_pool_enabled", True)
    monkeypatch.setattr(settings, "shared_pool_quota_mode", "weekly_usd")
    name = "m" * 200
    price = dict(input_rate=100,cached_rate=20,write_rate=write_rate,output_rate=500)
    with session_scope() as s:
        s.add(UserRecord(id="pg-owner",username="pg-owner",role="teacher",password_hash="unused"))
        s.add(SharedKeyPool(id="platform",version=1))
        s.add(SharedConnection(id="c",label="fixture",provider_type="openai",endpoint_identity="https://api.openai.com/v1",
                               wire_protocol="openai_chat_completions"))
        s.flush()
        s.add(SharedKey(id="k", connection_id="c", label="key", position=0, ciphertext="unused"))
        s.flush()
        offer = SharedKeyModelOffer(id="long", key_id="k", model=name, public_name="model", tariff=price, enabled=True)
        s.add(offer)
        config = offer_config(offer, s.get(SharedConnection, "c"), "long")
    route = KeyRoute("k", 1, "unused", price, "long", config)
    charge, _ = reserve("pg-owner", name, 1000, key_route=route, max_output_tokens=256)
    with session_scope() as s:
        detach_unsettled_key_holds(s, "pg-owner")
        s.get(SharedKeyModelOffer, "long").tariff = {**price,"output_rate":900}
        s.delete(s.get(UserRecord,"pg-owner"))
    for _ in range(2):
        with pytest.raises(ModelQuotaError,match="owner_unavailable"):
            finish("pg-owner", charge, usage=usage(100,10,4,3))
    with session_scope() as s:
        key = s.get(SharedKey,"k")
        assert key.held_nano_usd == 0 and key.spent_nano_usd == expected
