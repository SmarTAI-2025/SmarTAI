"""Catalog publication and credential capacity across saved model variants."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from fastapi.testclient import TestClient

from backend.api import experts
from backend.config import settings
from backend.db import byok_repository
from backend.db.provider_repository import CustomProviderLimitReached
from backend.llm.model_discovery import ModelCatalog
from backend.main import app
from backend.tests.test_byok_connections import _teacher
from backend.tests.test_custom_provider_api import _public_resolution


def test_refresh_fences_stale_results_and_clears_an_authoritative_empty_directory(monkeypatch):
    owner = "catalog-refresh"
    headers = _teacher(owner)
    model = {"id": "gpt-5.4", "reasoning_efforts": []}
    monkeypatch.setattr(experts, "discover_models", lambda *_: ModelCatalog([model], "ready"))
    client = TestClient(app)
    saved = client.post("/experts/connections", headers=headers, json={"provider_type": "openai", "api_key": "fixture"})
    assert saved.status_code == 201
    connection_id = saved.json()["id"]
    old = byok_repository.get_connection(owner, connection_id)
    url = f"/experts/connections/{connection_id}/refresh"
    monkeypatch.setattr(experts, "discover_models", lambda *_: ModelCatalog([], "timeout"))
    assert [entry["id"] for entry in client.post(url, headers=headers).json()["models"]] == [model["id"]]
    # A later refresh, even with the identical effective catalog, fences the earlier request.
    assert byok_repository.update_connection(old, api_key=None, master_key=settings.provider_encryption_key,
        display_name=None, rpm=old.rpm, catalog=ModelCatalog([], "empty")) is None
    monkeypatch.setattr(experts, "discover_models", lambda *_: ModelCatalog([], "empty"))
    assert client.post(url, headers=headers).json()["models"] == []
    assert byok_repository.get_connection(owner, connection_id).updated_at == old.updated_at


def test_legacy_and_connection_credentials_share_capacity_without_counting_bindings(monkeypatch):
    monkeypatch.setattr(settings, "custom_provider_max_per_owner", 2)
    monkeypatch.setattr(experts, "resolve_public_endpoint", _public_resolution)
    monkeypatch.setattr(experts, "discover_models", lambda *_: ModelCatalog([], "unavailable"))
    headers = _teacher("mixed-credentials")
    client = TestClient(app)
    custom = {"provider_type": "openai", "api_key": "fixture", "base_url": "https://relay.example.com/v1"}
    saved = client.post("/experts/connections", headers=headers, json=custom)
    assert saved.status_code == 201
    for model in ("alpha", "beta"):
        bound = client.post(f"/experts/connections/{saved.json()['id']}/model", headers=headers, json={"model": model})
        assert bound.status_code == 200
    legacy = {**custom, "model": "third"}
    assert client.post("/experts/keys", headers=headers, json=legacy).status_code == 200
    assert client.post("/experts/keys", headers=headers, json=legacy).status_code == 200
    assert client.post("/experts/connections", headers=headers, json=custom).status_code == 409
    assert client.post("/experts/keys", headers=headers, json={**legacy, "model": "fourth"}).status_code == 409


def test_parallel_registrations_observe_one_owner_limit(monkeypatch):
    owner = "parallel-registration"
    _teacher(owner)
    monkeypatch.setattr(settings, "custom_provider_max_per_owner", 1)
    gate = Barrier(2)
    def register():
        gate.wait(timeout=10)
        try:
            byok_repository.create_connection(owner, provider_type="openai", base_url="https://relay.example.com/v1",
                endpoint_identity="https://relay.example.com/v1", protocol="openai_chat_completions",
                display_name=None, rpm=0, api_key="fixture", master_key=settings.provider_encryption_key,
                catalog=ModelCatalog([], "empty"))
        except CustomProviderLimitReached:
            return False
        return True
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(register) for _ in range(2)]
        assert sorted(future.result(timeout=15) for future in futures) == [False, True]
    assert len(byok_repository.list_connections(owner)) == 1
