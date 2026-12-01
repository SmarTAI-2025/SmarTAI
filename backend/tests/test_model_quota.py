"""Real isolated DB concurrency; synthetic providers, no paid model calls."""
from datetime import datetime, timedelta, timezone
import pytest
from backend.config import settings
from backend.db.session import session_scope, configure_database
from backend.services.model_quota import admit_model_call, ModelQuotaError, model_usage
from backend.tests.test_admin_business_config import client, headers, save


def usage():
    with session_scope() as session:
        return model_usage(session, "teacher")


def test_utc_reset_and_persistent_history_cooldown(client, monkeypatch):
    monkeypatch.setattr(settings, "history_query_llm_cooldown_seconds", 3)
    assert save(client, {"history_query_llm_daily_limit": 1}).status_code == 200
    before=datetime(2026,10,3,23,59,59,tzinfo=timezone.utc)
    admit_model_call("teacher", "history", now=before)
    configure_database().dispose()
    with pytest.raises(ModelQuotaError, match="cooldown"):
        admit_model_call("teacher", "history", now=before+timedelta(seconds=1))
    admit_model_call("teacher", "history", now=before+timedelta(seconds=4))
    with pytest.raises(ModelQuotaError, match="daily_limit"):
        admit_model_call("teacher", "history", now=before+timedelta(seconds=9))


def test_previous_admin_schema_upgrade_preserves_config_and_user(tmp_path, monkeypatch):
    from alembic import command
    from backend.tests.test_migration_roundtrip import _alembic_config
    from sqlalchemy import create_engine, text, inspect
    url=f"sqlite:///{tmp_path / 'prior-admin.db'}"
    cfg=_alembic_config(url,monkeypatch)
    command.upgrade(cfg,"0023_business_configuration")
    engine=create_engine(url)
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO users(id,username,password_hash,role,is_active,auth_version,is_read_only,created_at,updated_at) VALUES('old','old','legacy','teacher',true,3,false,1,1)"))
        connection.execute(text("INSERT INTO business_configuration(id,overrides,version,registration_rules_managed,updated_at) VALUES('global','{}',4,false,1)"))
    command.upgrade(cfg,"head")
    with engine.connect() as connection:
        assert connection.execute(text("SELECT auth_version FROM users WHERE id='old'")).scalar_one()==3
        assert connection.execute(text("SELECT version FROM business_configuration")).scalar_one()==4
        assert connection.execute(text("SELECT count(*) FROM model_daily_usage")).scalar_one()==0
    assert "model_daily_usage" in inspect(engine).get_table_names()
