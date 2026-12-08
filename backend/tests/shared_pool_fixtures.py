"""Explicit disposable administrator deployments for accounting and worker tests."""
from uuid import uuid4

from backend.config import settings
from backend.db.session import session_scope
from backend.db.shared_key_models import SharedConnection, SharedKey, SharedKeyModelOffer, SharedKeyPool
from backend.llm.registry import ExpertRegistry
from backend.security import encrypt_secret
from backend.services.shared_connections import public_model_id
from backend.services.shared_keys import POOL_ID, select_route


def seed_model(monkeypatch, *, model="fixture", public="Published model", price=None, limit=None, secret="synthetic-key"):
    monkeypatch.setattr(settings, "shared_pool_enabled", True)
    monkeypatch.setattr(settings, "shared_pool_quota_mode", "weekly_usd")
    monkeypatch.setattr(settings, "provider_encryption_key", "synthetic-platform-test-master-secret")
    if price is None:
        price = dict(input_rate=100, cached_rate=10, write_rate=125, output_rate=500)
    identity = "sm_" + uuid4().hex[:24]
    key_id = uuid4().hex
    with session_scope() as s:
        if not s.get(SharedKeyPool, POOL_ID):
            s.add(SharedKeyPool(id=POOL_ID, version=1))
        connection = SharedConnection(id=uuid4().hex, label="test", provider_type="openai",
            base_url="https://api.openai.com/v1", endpoint_identity="https://api.openai.com/v1",
            wire_protocol="openai_chat_completions")
        s.add(connection)
        s.flush()
        encrypted = encrypt_secret(secret, master_key=settings.provider_encryption_key, associated_data=f"shared-key/{key_id}")
        s.add(SharedKey(id=key_id, position=0, label="fixture", connection_id=connection.id,
                        ciphertext=encrypted.ciphertext, nonce=encrypted.nonce, limit_cents=limit))
        s.flush()
        s.add(SharedKeyModelOffer(id=identity, key_id=key_id, model=model, public_name=public, tariff=price, enabled=True))
    registry = ExpertRegistry(shared_owner_id="teacher")
    config = registry.get(public_model_id(public)).config
    return config, select_route(config=config)
