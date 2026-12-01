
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
