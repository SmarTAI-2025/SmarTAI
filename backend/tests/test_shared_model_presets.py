"""Preset coexistence and atomic sublimits; fake models, disposable databases."""

import pytest

from backend.config import settings
from backend.db.provider_repository import upsert_provider_config
from backend.llm import registry as registries
from backend.models import ProviderConfig, User
from backend.services.grading_input_security import provider_configuration_fingerprint
from backend.tests.test_admin_business_config import client
from backend.tests.shared_pool_fixtures import seed_model


OWNER = User(id="teacher", username="teacher")


def own(model="gpt-6.1-sol", **kwargs):
    return upsert_provider_config("teacher", ProviderConfig(provider_type="openai",
        model=model, api_key="synthetic-personal-key", **kwargs),
        master_key=settings.provider_encryption_key)


def test_migration_preserves_existing_aggregate_and_starts_subcounts_at_zero(tmp_path, monkeypatch):
    from alembic import command
    from sqlalchemy import create_engine, text
    from backend.tests.test_migration_roundtrip import _alembic_config
    url = f"sqlite:///{tmp_path / 'shared-upgrade.db'}"
    cfg = _alembic_config(url, monkeypatch)
    command.upgrade(cfg, "0033_shared_admission")
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO model_daily_usage(owner_id,scope,day,requests,estimated_input_tokens,last_admitted_at) VALUES('existing','shared','2026-11-16',7,999,1)"))
    command.upgrade(cfg, "head")
    with engine.connect() as connection:
        assert tuple(connection.execute(text("SELECT requests,estimated_input_tokens,sol_requests,sol_estimated_input_tokens FROM model_daily_usage")).one()) == (7, 999, 0, 0)
    engine.dispose()


@pytest.fixture
def presets(client, monkeypatch):
    config, route = seed_model(monkeypatch)
    monkeypatch.setattr(settings, "custom_provider_verification_cooldown_seconds", 0)
    return config.shared_model_id


def test_personal_byok_and_managed_selection_do_not_share_identity(presets):
    personal = own("fixture")
    registry = registries._build_scoped_registry(OWNER)
    assert {row["provider_id"] for row in registry.list_configs()} == {presets, personal.id}
    assert registry.pick_default_id() == personal.id
    assert registry.get("openai:gpt-6-luna") is None
    assert provider_configuration_fingerprint(owner_id="teacher", selected_provider_ids=[presets])
