
import pytest
from sqlalchemy import select

from backend.api.admin_shared_keys import router
from backend.config import settings
from backend.db.models import AdminAuditLogRecord
from backend.db.session import session_scope
from backend.db.shared_key_models import SharedKey
from backend.services.shared_keys import credential
from backend.tests.test_admin_business_config import client, headers

PATH = "/admin/platform-pool"


@pytest.fixture
def keys(client, monkeypatch):
    monkeypatch.setattr(settings, "shared_pool_quota_mode", "weekly_usd")
    monkeypatch.setenv("SMARTAI_OPENAI_API_KEY", "synthetic-retired-env")
    client.app.include_router(router)
    return client


def change(keys, command, version, **kwargs):
    return keys.post(PATH, headers=headers(**kwargs), json={"command": command, "expected_version": version})


def test_write_only_lifecycle_and_audit(keys):
    def view():
        return keys.get(PATH, headers=headers()).json()
    def write(**cmd):
        result = change(keys, cmd, view()["version"])
        assert result.status_code == 200, result.text
        return view()
    assert view()["keys"] == [] and view()["connections"] == []
    conn = write(action="create_connection", label="private", provider_type="openai")["connections"][0]["id"]
    row = write(action="add", connection_id=conn, label="new", secret="synthetic-new", limit_cents=12)["keys"][0]
    write(action="edit", id=row["id"], secret="synthetic-replacement", label="updated", limit_cents=8)
    with session_scope() as session:
        stored = session.get(SharedKey, row["id"])
        assert credential(stored) == "synthetic-replacement" and stored.ciphertext != credential(stored)
        audit = [str((r.before_state, r.after_state, r.response_body)) for r in session.scalars(select(AdminAuditLogRecord))]
    visible = str([view(), audit])
    assert all(secret not in visible for secret in ["synthetic-new", "synthetic-replacement", "synthetic-retired-env"])
    assert write(action="set_enabled", id=row["id"], enabled=False)["keys"][0]["enabled"] is False
    assert write(action="remove", id=row["id"])["keys"] == []


def test_invalid_key_or_missing_encryption_rolls_back(keys, monkeypatch):
    command = {"action": "add", "label": "key", "limit_cents": None, "secret": "x\ny"}
    assert change(keys, command, 0).status_code == 422
    assert change(keys, {"action":"create_connection", "label":"conn", "provider_type":"openai"}, 0).status_code == 200
    command["connection_id"] = keys.get(PATH, headers=headers()).json()["connections"][0]["id"]
    monkeypatch.setattr(settings, "provider_encryption_key", "")
    assert change(keys, {**command, "secret": "synthetic"}, 1).status_code == 503
    assert keys.get(PATH, headers=headers()).json()["version"] == 1


def test_private_validation_and_public_route_boundary(tmp_path, monkeypatch):
    from backend.tests.test_private_admin_app import private_app
    from backend.tests.test_admin_account_lifecycle import accounts
    from backend.main import app
    from fastapi.testclient import TestClient
    private = private_app(monkeypatch, tmp_path)
    accounts()
    login = private.post("/api/auth/login", json={"username": "manager", "password": "admin-test-password"})
    token = login.json()["token"]
    secret = "private-fixture\nsensitive"
    result = private.post("/api" + PATH, headers={"Authorization": "Bearer " + token, "Idempotency-Key": "x"},
        json={"expected_version": 0, "command": {"action": "add", "label": "QA", "secret": secret, "limit_cents": 1}})
    assert result.status_code == 422 and "private-fixture" not in result.text
    assert TestClient(app).get(PATH).status_code == 404


    for path in ("/api/admin/shared-keys", "/admin/shared-keys"):
        assert private.get(path, headers={"Authorization": "Bearer " + token}).status_code == 404
        assert private.post(path, json={"command": {"action": "add"}}).status_code in {404, 405}


def test_key_reset_preserves_user_ledger_and_only_counts_new_requests(keys, monkeypatch):
    from backend.db.model_quota_models import SharedModelChargeRecord as Charge
    from backend.services.shared_keys import RouteChanged, select_route
    from backend.services.shared_weekly_budget import check_owner_dispatch, finish, reserve
    from backend.tests.shared_pool_fixtures import seed_model
    from backend.tests.test_shared_weekly_budget import usage

    config, route = seed_model(monkeypatch, limit=100)
    def balances():
        with session_scope() as session:
            row = session.get(SharedKey, route.id)
            return row.spent_nano_usd, row.held_nano_usd, row.limit_cents

    settled, pending, unknown = [reserve("teacher", "fixture", 1000, key_route=route)[0] for _ in range(3)]
    finish("teacher", settled, usage=usage())
    finish("teacher", unknown)
    spent, held, _ = balances()
    assert spent == 139500 and held > 0
    version = route.version
    for limit in (0, None, 200):
        edit = {"action": "edit", "id": route.id, "label": "fixture", "limit_cents": limit}
        result = change(keys, edit, version)
        assert result.status_code == 200
        version = result.json()["version"]
        assert balances() == (spent, held, limit)

    reset = {"action": "reset_billing", "id": route.id}
    assert change(keys, reset, version, identity="teacher").status_code == 403
    assert change(keys, reset, version - 1).status_code == 409
    assert balances() == (spent, held, 200)
    result = change(keys, reset, version, key="reset-once")
    assert result.status_code == 200
    assert balances() == (0, 0, 200)
    row = keys.get(PATH, headers=headers()).json()["keys"][0]
    assert row["spent_usd"] == row["held_usd"] == 0
    with pytest.raises(RouteChanged):
        check_owner_dispatch("teacher", pending)
    fresh, _ = reserve("teacher", "fixture", 1000, key_route=select_route(config=config))
    assert balances() == (0, held // 2, 200)
    finish("teacher", pending, rejected=True)
    finish("teacher", unknown, usage=usage())
    assert balances() == (0, held // 2, 200)
    finish("teacher", fresh, usage=usage())
    assert change(keys, reset, version, key="reset-once").json() == result.json()
    assert balances() == (spent, 0, 200)
    with session_scope() as session:
        assert session.get(Charge, pending).state == "released"
        assert all(session.get(Charge, cid).cost_nano_usd == spent for cid in (settled, unknown, fresh))
        log = session.scalars(select(AdminAuditLogRecord).where(AdminAuditLogRecord.action == "platform_key_reset_billing")).one()
        assert log.before_state["held_nano_usd"] == held and log.after_state["held_nano_usd"] == 0
