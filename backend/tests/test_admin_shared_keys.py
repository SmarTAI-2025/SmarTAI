import json

import pytest
from sqlalchemy import select

from backend.api.admin_shared_keys import router
from backend.config import settings
from backend.db.models import AdminAuditLogRecord
from backend.db.session import session_scope
from backend.db.shared_key_models import SharedKey
from backend.services.shared_keys import credential, select_route
from backend.services.model_quota import ModelQuotaError
from backend.tests.test_admin_business_config import client, headers

PATH = "/admin/shared-keys"


@pytest.fixture
def keys(client, monkeypatch):
    monkeypatch.setattr(settings, "shared_pool_quota_mode", "weekly_usd")
    monkeypatch.setattr(settings, "openai_api_key", "synthetic-env")
    client.app.include_router(router)
    return client


def change(keys, command, version, **kwargs):
    return keys.post(PATH, headers=headers(**kwargs), json={"command": command, "expected_version": version})


def test_write_only_lifecycle_migration_and_audit(keys):
    assert keys.get(PATH, headers=headers("other")).status_code == 403
    add = {"action": "add", "label": "Backup", "secret": "synthetic-backup", "limit_cents": 14}
    assert change(keys, add, 0, identity="teacher").status_code == 403
    assert keys.get(PATH, headers=headers()).json()["keys"][0]["source"] == "environment"
    result = change(keys, add, 0, key="retry-add")
    assert result.json() == {"version": 1}
    assert change(keys, add, 0, key="retry-add").json() == result.json()
    assert change(keys, {**add, "secret": "another"}, 0, key="retry-add").status_code == 409
    assert change(keys, add, 1).status_code == 422
    assert change(keys, {**add, "secret": "synthetic-env"}, 1).status_code == 422
    assert change(keys, add, 0).status_code == 409
    first, second = keys.get(PATH, headers=headers()).json()["keys"]
    assert first["id"] == "environment" and second["limit_cents"] == 14
    assert change(keys, {"action": "reorder", "ids": [second["id"], second["id"]]}, 1).status_code == 409
    assert change(keys, {"action": "reorder", "ids": [second["id"], first["id"]]}, 1).status_code == 200
    assert select_route().secret == "synthetic-backup"
    assert change(keys, {"action": "set_enabled", "id": second["id"], "enabled": False}, 2).status_code == 200
    assert select_route().secret == "synthetic-env"
    assert change(keys, {"action": "edit", "id": first["id"], "secret": "synthetic-new",
                         "label": "Rotated", "limit_cents": None}, 3).status_code == 200
    assert select_route().secret == "synthetic-new"
    assert change(keys, {"action": "set_enabled", "id": second["id"], "enabled": True}, 4).status_code == 200
    assert change(keys, {"action": "mode", "mode": "round_robin"}, 5).status_code == 200
    assert {select_route().secret for _ in range(2)} == {"synthetic-new", "synthetic-backup"}
    response = keys.get(PATH, headers=headers()).text
    with session_scope() as session:
        row = session.get(SharedKey, second["id"])
        assert credential(row) == "synthetic-backup" and row.ciphertext != credential(row)
        for audit in session.scalars(select(AdminAuditLogRecord)):
            response += json.dumps([audit.before_state, audit.after_state, audit.response_body, audit.note])
    assert all(secret not in response for secret in ("synthetic-new", "synthetic-backup", "synthetic-env"))
    assert change(keys, {"action": "remove", "id": first["id"]}, 6).status_code == 200
    assert change(keys, {"action": "remove", "id": second["id"]}, 7).status_code == 200
    assert keys.get(PATH, headers=headers()).json()["keys"] == []
    with pytest.raises(ModelQuotaError):
        select_route()


def test_invalid_key_or_missing_encryption_rolls_back(keys, monkeypatch):
    command = {"action": "add", "label": "key", "limit_cents": None, "secret": "x\ny"}
    assert change(keys, command, 0).status_code == 422
    monkeypatch.setattr(settings, "provider_encryption_key", "")
    assert change(keys, {**command, "secret": "synthetic"}, 0).status_code == 503
    assert keys.get(PATH, headers=headers()).json()["version"] == 0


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


@pytest.mark.parametrize("recover", ["set_enabled", "edit"])
def test_recover_after_upstream_credit_rejection(keys, recover):
    from backend.services.shared_keys import mark_upstream_exhausted
    assert change(keys, {"action": "mode", "mode": "sequential"}, 0).status_code == 200
    route = select_route()
    mark_upstream_exhausted(route)
    view = keys.get(PATH, headers=headers()).json()
    assert view["keys"][0]["upstream_exhausted"] and view["version"] == 2
    command = {"action": recover, "id": route.id}
    command.update({"enabled": True} if recover == "set_enabled" else {
        "secret": "synthetic-replacement", "label": "replacement", "limit_cents": None,
    })
    assert change(keys, command, 1).status_code == 409
    assert change(keys, command, 2).status_code == 200
    assert not keys.get(PATH, headers=headers()).json()["keys"][0]["upstream_exhausted"]
    assert select_route().secret == ("synthetic-env" if recover == "set_enabled" else "synthetic-replacement")
