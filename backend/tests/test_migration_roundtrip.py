"""Migration round-trip smoke (Task 1).

Verifies the single normalized baseline is reversible on SQLite: starting from
an empty DB, ``upgrade head → downgrade base → upgrade head`` must all succeed.
This catches batch-alter downgrade issues (constraint names, dropped columns)
that an upgrade-only check misses, and proves the clean baseline creates every
retained + education table from an empty database.
"""
from __future__ import annotations

import json
import pytest
from io import StringIO
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory


REPO_ROOT = Path(__file__).resolve().parents[2]


def test_published_codes_keep_grading_mode_but_new_codes_default_to_teacher(tmp_path, monkeypatch):
    from sqlalchemy import create_engine, text
    url = f"sqlite:///{tmp_path / 'grading-mode.db'}"
    cfg = _alembic_config(url, monkeypatch)
    command.upgrade(cfg, "0053_personal_runs")
    engine = create_engine(url)
    insert = text("INSERT INTO task_collections (assignment_id, code, late_factor, show_prepared_rubric, "
                  "show_rubric, has_roster, published_at) VALUES (:id, :id, 1, false, false, false, 1)")
    with engine.begin() as connection:
        connection.execute(insert, {"id": "old"})
        connection.execute(text("INSERT INTO collection_members "
                                "(assignment_id, email, student_id, on_roster, revision) "
                                "VALUES ('old', 'old@example.edu', 'closed', true, 1)"))
    command.upgrade(cfg, "head")
    with engine.begin() as connection:
        connection.execute(insert, {"id": "new"})
        assert connection.execute(text("SELECT code, allow_student_grading FROM task_collections ORDER BY code")).all() == [
            ("new", False), ("old", True)]
        assert connection.scalar(text("SELECT student_id FROM collection_members")) == "closed"
    with pytest.raises(RuntimeError, match="losing task history"):
        command.downgrade(cfg, "0053_personal_runs")
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM collection_members"))
    engine.dispose()
    with pytest.raises(RuntimeError, match="grading restriction"):
        command.downgrade(cfg, "0053_personal_runs")


def test_answer_identity_backfills_existing_rows_and_refuses_lossy_downgrade(tmp_path, monkeypatch):
    from sqlalchemy import create_engine, text
    url = f"sqlite:///{tmp_path / 'answer-identity.db'}"
    cfg = _alembic_config(url, monkeypatch)
    command.upgrade(cfg, "0029_initial_content_language")
    engine = create_engine(url)
    # Independent migration fixture: the answer payload and its original key
    # must survive the SQLite table rebuild, just as in a populated database.
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO submission_answers (id, revision_id, question_id, q_id, number, type, content, flag, created_at) VALUES ('a1', 'r1', 'p1', 'q1', 'Section 1 / 1', 'proof', 'Original text', '[]', 1)"))
    command.upgrade(cfg, "head")
    with engine.begin() as connection:
        assert connection.execute(text("SELECT answer_key, content FROM submission_answers WHERE id='a1'")).one() == ("a1", "Original text")
        connection.execute(text("INSERT INTO submission_answers (id, answer_key, revision_id, question_id, q_id, number, type, content, flag, created_at) VALUES ('a2', 'stable-2', 'r1', 'p1', 'q1', 'Section 1 / 1', 'proof', 'Second text', '[]', 1)"))
    with pytest.raises(RuntimeError, match="historical revisions"):
        command.downgrade(cfg, "0029_initial_content_language")
    with engine.connect() as connection:
        assert connection.execute(text("SELECT content FROM submission_answers ORDER BY id")).scalars().all() == ["Original text", "Second text"]
    engine.dispose()


@pytest.mark.parametrize("previous_head", [
    "0018_knowledge_ingestion", "0019_admin_usage_events", "0022_account_closures",
    "0036_shared_keys", "0038_byok_route_catalog", "0047_key_model_offers",
])
def test_branch_upgrades_preserve_existing_users(previous_head, tmp_path, monkeypatch):
    from sqlalchemy import create_engine, inspect, text
    url = f"sqlite:///{tmp_path / 'existing.db'}"
    cfg = _alembic_config(url, monkeypatch)
    command.upgrade(cfg, previous_head)
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO users (id, username, role, password_hash, is_active, created_at, updated_at) VALUES ('existing', 'existing', 'teacher', 'legacy-hash', true, 1, 1)"))
    command.upgrade(cfg, "head")
    with engine.connect() as connection:
        assert connection.execute(text("SELECT password_hash, auth_version FROM users WHERE id='existing'")).one() == ("legacy-hash", 0)
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalars().all() == ["0055_collection_identity"]
    assert {
        "admin_audit_logs", "admin_usage_events", "knowledge_ingestions", "business_configuration",
        "user_storage_configuration", "byok_connections", "shared_keys",
    } <= set(inspect(engine).get_table_names())


def test_upgrade_clears_only_historical_shared_key_rejections(tmp_path, monkeypatch):
    from sqlalchemy import create_engine, text

    url = f"sqlite:///{tmp_path / 'shared-credit.db'}"
    cfg = _alembic_config(url, monkeypatch)
    command.upgrade(cfg, "0044_retire_image_evidence")
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO shared_keys (id, label, position, enabled, upstream_exhausted, "
            "limit_cents, held_nano_usd, spent_nano_usd) VALUES "
            "('a', 'a', 0, true, true, 100, 23, 45), ('b', 'b', 1, false, true, 0, 0, 55)"
        ))
    command.upgrade(cfg, "head")
    with engine.connect() as connection:
        assert connection.execute(text(
            "SELECT id, enabled, upstream_exhausted, limit_cents, held_nano_usd, spent_nano_usd "
            "FROM shared_keys ORDER BY id"
        )).all() == [("a", 1, 0, 100, 23, 45), ("b", 0, 0, 0, 0, 55)]
    engine.dispose()


def test_demo_scope_backfills_platform_connections_and_guards_rollback(tmp_path, monkeypatch):
    from sqlalchemy import create_engine, text

    url = f"sqlite:///{tmp_path / 'demo-keys.db'}"
    config = _alembic_config(url, monkeypatch)
    previous = "0049_linked_question_material"
    command.upgrade(config, previous)
    engine = create_engine(url)
    with engine.begin() as db:
        db.execute(text(
            "INSERT INTO shared_connections (id, label, provider_type, endpoint_identity, wire_protocol, cursor) "
            "VALUES ('existing', 'Formal', 'gemini', 'https://gemini.example', 'gemini_generate_content', 0)"
        ))
    command.upgrade(config, "head")
    with engine.begin() as db:
        assert db.execute(text("SELECT pool_id FROM shared_connections WHERE id='existing'")).scalar_one() == "platform"
        db.execute(text("INSERT INTO shared_key_pool (id, version, mode, cursor, demo_managed) "
                        "VALUES ('demo', 3, 'sequential', 0, true)"))
    with pytest.raises(RuntimeError, match="configured Demo pool"):
        command.downgrade(config, previous)
    with engine.begin() as db:
        assert db.execute(text("SELECT demo_managed FROM shared_key_pool WHERE id='demo'")).scalar_one()
    engine.dispose()


def _alembic_config(db_url: str, monkeypatch) -> Config:
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option(
        "script_location", str(REPO_ROOT / "backend/db/migrations")
    )
    # Explicit test targets must not depend on environment overrides after the
    # application settings singleton has already been loaded.
    from backend.config import settings
    cfg.attributes.update(database_url=db_url, database_heavy=False)
    monkeypatch.setattr(settings, "database_url", db_url)
    monkeypatch.setattr(settings, "database_heavy", False)
    return cfg


def test_revision_identifiers_fit_postgresql_version_column(monkeypatch):
    cfg = _alembic_config("sqlite://", monkeypatch)
    revisions = ScriptDirectory.from_config(cfg).walk_revisions()

    assert all(len(revision.revision) <= 32 for revision in revisions)


def test_upgrade_creates_missing_sqlite_parent(tmp_path, monkeypatch):
    database_path = tmp_path / "data" / "nested" / "smartai.db"
    cfg = _alembic_config("sqlite:///data/nested/smartai.db", monkeypatch)
    monkeypatch.chdir(tmp_path)

    assert not database_path.parent.exists()
    command.upgrade(cfg, "head")

    assert database_path.is_file()


def test_migration_downgrade_from_empty_head_then_upgrade(tmp_path, monkeypatch):
    """Upgrade to head, downgrade straight to base, then back to head — full reversibility."""
    db_url = f"sqlite:///{(tmp_path / 'fullround.db').as_posix()}"
    cfg = _alembic_config(db_url, monkeypatch)

    command.upgrade(cfg, "head")
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")


def test_normalized_tables_exist_after_roundtrip(tmp_path, monkeypatch):
    """After a full downgrade→upgrade roundtrip the education tables reappear."""
    db_url = f"sqlite:///{(tmp_path / 'roundtrip.db').as_posix()}"
    cfg = _alembic_config(db_url, monkeypatch)

    command.upgrade(cfg, "head")
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")

    from sqlalchemy import inspect
    from backend.db.session import configure_database

    configure_database(db_url)
    tables = set(inspect(configure_database()).get_table_names())
    assert {
        "courses",
        "course_enrollments",
        "assignments",
        "assignment_questions",
        "submissions",
        "submission_revisions",
        "submission_answers",
        "grading_runs",
        "grade_results",
        "teacher_reviews",
        "stored_files",
        "provider_preferences",
        "course_material_groups",
        "course_materials",
        "tags",
        "assignment_tags",
        "assignment_workflows",
        "task_create_idempotency",
        "workflow_operations",
        "workflow_source_items",
        "workflow_source_outcomes",
        "assignment_student_presentations",
        "submission_answer_presentations",
        "grading_run_setups",
        "result_artifact_manifests",
        "source_storage_reservations",
    } <= tables
    # Legacy tables must not reappear after the roundtrip.
    assert not ({"tasks", "grading_jobs", "task_knowledge_documents"} & tables)


def test_provider_routing_migration_backfills_default_and_question_column(
    tmp_path,
    monkeypatch,
):
    from sqlalchemy import create_engine, inspect, text

    db_url = f"sqlite:///{(tmp_path / 'provider-routing.db').as_posix()}"
    cfg = _alembic_config(db_url, monkeypatch)
    command.upgrade(cfg, "0008_operation_leases")
    engine = create_engine(db_url)
    with engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO users "
            "(id, username, role, password_hash, is_active, created_at, updated_at) "
            "VALUES ('owner', 'owner', 'teacher', 'hash', true, 1, 1)"
        ))
        for provider_id, created_at in (("later", 2), ("first", 1)):
            connection.execute(text(
                "INSERT INTO provider_configs "
                "(id, owner_id, provider_type, model, encrypted_api_key, nonce, "
                "key_version, enabled, max_concurrent, rpm, created_at, updated_at) "
                "VALUES (:id, 'owner', 'openai', :model, 'cipher', 'nonce', "
                "1, true, 5, 0, :created_at, :created_at)"
            ), {"id": provider_id, "model": provider_id, "created_at": created_at})

    command.upgrade(cfg, "head")
    inspector = inspect(engine)
    assert "question_recognition_provider_id" in {
        column["name"] for column in inspector.get_columns("assignment_workflows")
    }
    with engine.connect() as connection:
        preference = connection.execute(text(
            "SELECT owner_id, default_provider_id FROM provider_preferences"
        )).one()
    assert tuple(preference) == ("owner", "first")


def test_email_verification_schema_exists_at_head(tmp_path, monkeypatch):
    from sqlalchemy import create_engine, inspect

    db_url = f"sqlite:///{(tmp_path / 'email-verification-schema.db').as_posix()}"
    cfg = _alembic_config(db_url, monkeypatch)
    command.upgrade(cfg, "head")
    inspector = inspect(create_engine(db_url))

    columns = {
        column["name"]
        for column in inspector.get_columns("email_verification_requests")
    }
    assert {
        "id",
        "normalized_username",
        "normalized_email",
        "password_hash",
        "token_digest",
        "created_at",
        "expires_at",
        "resend_available_at",
        "superseded_at",
        "verified_at",
        "delivery_status",
        "last_delivery_error_code",
        "source_ip",
    } <= columns
    indexes = {index["name"] for index in inspector.get_indexes("email_verification_requests")}
    assert "ix_email_verification_requests_expires_at" in indexes


def test_password_reset_schema_exists_at_head(tmp_path, monkeypatch):
    from sqlalchemy import create_engine, inspect

    db_url = f"sqlite:///{(tmp_path / 'password-reset-schema.db').as_posix()}"
    cfg = _alembic_config(db_url, monkeypatch)
    command.upgrade(cfg, "head")
    inspector = inspect(create_engine(db_url))

    user_columns = {column["name"] for column in inspector.get_columns("users")}
    assert "auth_invalid_before" in user_columns
    reset_columns = {column["name"] for column in inspector.get_columns("password_reset_requests")}
    assert {
        "id",
        "user_id",
        "token_digest",
        "created_at",
        "expires_at",
        "resend_available_at",
        "superseded_at",
        "consumed_at",
        "delivery_status",
        "last_delivery_error_code",
        "source_ip",
    } <= reset_columns
    rate_event_columns = {
        column["name"]
        for column in inspector.get_columns("password_reset_rate_events")
    }
    assert {"id", "email_digest", "source_ip_digest", "created_at"} == rate_event_columns
    rate_event_indexes = {
        index["name"]
        for index in inspector.get_indexes("password_reset_rate_events")
    }
    assert "ix_password_reset_rate_events_created_at" in rate_event_indexes


def test_mail_migrations_extend_provider_routing_as_one_head(tmp_path, monkeypatch):
    db_url = f"sqlite:///{(tmp_path / 'mail-linear-upgrade.db').as_posix()}"
    cfg = _alembic_config(db_url, monkeypatch)
    script = ScriptDirectory.from_config(cfg)

    assert [revision.revision for revision in script.get_revisions("heads")] == [
        "0055_collection_identity"
    ]

    command.upgrade(cfg, "0012_provider_routing_pref")
    command.upgrade(cfg, "head")


def test_shared_offer_upgrade_copies_only_configured_key_models(tmp_path, monkeypatch):
    from sqlalchemy import MetaData, Table, create_engine, select

    db_url = f"sqlite:///{tmp_path / 'shared-offers.db'}"
    cfg = _alembic_config(db_url, monkeypatch)
    command.upgrade(cfg, "0046_grading_execution_attempts")
    engine = create_engine(db_url)
    metadata = MetaData()
    connections = Table("shared_connections", metadata, autoload_with=engine)
    keys = Table("shared_keys", metadata, autoload_with=engine)
    models = Table("shared_models", metadata, autoload_with=engine)
    price = {"input_rate": 11, "cached_rate": 0, "write_rate": 0, "output_rate": 30,
             "context_tiers": [{"max_input_tokens": 10, "request_fee_nano_usd": 42}]}
    with engine.begin() as db:
        db.execute(connections.insert().values(
            id="connection", label="Existing", provider_type="openai", endpoint_identity="https://api.openai.com/v1",
            wire_protocol="openai_chat_completions", cursor=0,
        ))
        db.execute(models.insert().values(
            id="old-model", connection_id="connection", model="gpt-5.2", public_name="Existing model", tariff=price,
        ))
        for position, (key, offers) in enumerate([
            ("enabled-a", {"old-model": True}), ("enabled-b", {"old-model": True}),
            ("disabled", {"old-model": False}), ("unconfigured", {}),
        ]):
            db.execute(keys.insert().values(id=key, connection_id="connection", label=key, position=position,
                                           enabled=True, spent_nano_usd=17, held_nano_usd=3, offers=offers))

    command.upgrade(cfg, "head")
    offers = Table("shared_key_model_offers", metadata, autoload_with=engine)
    with engine.begin() as db:
        rows = {row.key_id: row for row in db.execute(select(offers))}
        assert {key: row.enabled for key, row in rows.items()} == {
            "enabled-a": True, "enabled-b": True, "disabled": False,
        }
        assert len({row.id for row in rows.values()}) == 3
        assert all(row.tariff == price for row in rows.values())
        assert all(tuple(row) == (17, 3) for row in db.execute(select(keys.c.spent_nano_usd, keys.c.held_nano_usd)))
        db.execute(offers.update().where(offers.c.key_id == "enabled-a").values(tariff={**price, "output_rate": 40}))
        assert db.scalar(select(offers.c.tariff).where(offers.c.key_id == "enabled-b")) == price
        assert db.scalar(select(models.c.tariff).where(models.c.id == "old-model")) == price
    engine.dispose()


def test_source_file_lifecycle_schema_and_backfill_at_head(tmp_path, monkeypatch):
    from sqlalchemy import create_engine, inspect, text

    db_url = f"sqlite:///{(tmp_path / 'source-lifecycle.db').as_posix()}"
    cfg = _alembic_config(db_url, monkeypatch)
    command.upgrade(cfg, "0014_password_reset_requests")
    engine = create_engine(db_url)
    with engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO users "
            "(id, username, role, password_hash, is_active, created_at, updated_at) "
            "VALUES "
            "('source-teacher', 'source-teacher', 'teacher', 'hash', true, 1, 1), "
            "('source-student', 'source-student', 'student', 'hash', true, 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO courses "
            "(id, name, code, description, teacher_id, created_at, updated_at) "
            "VALUES ('source-course', 'C', '', '', 'source-teacher', 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO assignments "
            "(id, course_id, teacher_id, name, description, status, created_at, updated_at, version) "
            "VALUES ('source-task', 'source-course', 'source-teacher', 'A', '', 'draft', 1, 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO submissions "
            "(id, assignment_id, student_id, current_revision_id, created_at, updated_at) "
            "VALUES ('source-submission', 'source-task', 'source-student', NULL, 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO submission_revisions "
            "(id, submission_id, revision_number, source, file_name, created_at) "
            "VALUES ('source-revision', 'source-submission', 1, 'online', 'answer.pdf', 1)"
        ))
        connection.execute(text(
            "UPDATE submissions SET current_revision_id='source-revision' "
            "WHERE id='source-submission'"
        ))
        connection.execute(text(
            "INSERT INTO stored_files "
            "(id, owner_id, kind, original_name, storage_backend, storage_key, "
            "content_type, size_bytes, sha256, assignment_id, "
            "submission_revision_id, knowledge_document_id, created_at) VALUES "
            "('problem-file', 'source-teacher', 'problem_source', 'problem.pdf', "
            "'local', 'problem-key', 'application/pdf', 11, 'problem-sha', "
            "'source-task', NULL, NULL, 1), "
            "('answer-file', 'source-student', 'submission', 'answer.pdf', "
            "'local', 'answer-key', 'application/pdf', 13, 'answer-sha', "
            "NULL, 'source-revision', NULL, 1), "
            "('derived-file', 'source-teacher', 'ocr_artifact', 'ocr.json', "
            "'local', 'derived-key', 'application/json', 17, 'derived-sha', "
            "'source-task', NULL, NULL, 1)"
        ))

    command.upgrade(cfg, "head")
    inspector = inspect(engine)
    columns = {column["name"] for column in inspector.get_columns("stored_files")}
    assert {
        "source_quota_owner_id",
        "source_quota_bytes",
        "availability_status",
        "availability_reason",
        "cleanup_operation_id",
        "cleanup_attempt_count",
        "unavailable_at",
    } <= columns
    assert "source_storage_reservations" in inspector.get_table_names()
    with engine.connect() as connection:
        rows = connection.execute(text(
            "SELECT id, source_quota_owner_id, source_quota_bytes, availability_status "
            "FROM stored_files ORDER BY id"
        )).all()
    assert [tuple(row) for row in rows] == [
        ("answer-file", "source-teacher", 13, "available"),
        ("derived-file", None, 0, "available"),
        ("problem-file", "source-teacher", 11, "available"),
    ]


def test_mail_migration_canonicalizes_existing_identity_emails(tmp_path, monkeypatch):
    from sqlalchemy import create_engine, text

    db_url = f"sqlite:///{(tmp_path / 'mail-email-canonicalization.db').as_posix()}"
    cfg = _alembic_config(db_url, monkeypatch)
    command.upgrade(cfg, "0012_provider_routing_pref")
    engine = create_engine(db_url)
    with engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO users "
            "(id, username, email, role, password_hash, is_active, created_at, updated_at) "
            "VALUES ('mail-owner', 'mail-owner', ' Teacher@MAIL.USTC.EDU.CN. ', "
            "'teacher', 'hash', true, 1, 1)"
        ))

    command.upgrade(cfg, "head")
    with engine.connect() as connection:
        canonical_email = connection.execute(text(
            "SELECT email FROM users WHERE id = 'mail-owner'"
        )).scalar_one()

    assert canonical_email == "teacher@mail.ustc.edu.cn"


def test_source_outcome_migration_has_contract_constraints(tmp_path, monkeypatch):
    from sqlalchemy import create_engine, inspect

    db_url = f"sqlite:///{(tmp_path / 'source-contract.db').as_posix()}"
    cfg = _alembic_config(db_url, monkeypatch)
    command.upgrade(cfg, "head")
    inspector = inspect(create_engine(db_url))

    assert {
        column["name"]
        for column in inspector.get_columns("workflow_source_items")
    } == {
        "id",
        "owner_id",
        "assignment_id",
        "operation_id",
        "attempt",
        "order_index",
        "stored_file_id",
        "retry_of_source_id",
        "created_at",
    }
    assert {
        column["name"]
        for column in inspector.get_columns("workflow_source_outcomes")
    } == {
        "source_id",
        "status",
        "student_candidate",
        "matched_answer_count",
        "unknown_question_ids",
        "stable_error_code",
        "failure_phase",
        "retryable",
        "artifact_file_id",
        "created_at",
    }
    source_uniques = {
        tuple(item["column_names"])
        for item in inspector.get_unique_constraints("workflow_source_items")
    }
    assert ("operation_id", "attempt", "order_index") in source_uniques
    assert ("operation_id", "attempt", "stored_file_id") in source_uniques

    source_checks = " ".join(
        item["sqltext"]
        for item in inspector.get_check_constraints("workflow_source_items")
    )
    outcome_checks = " ".join(
        item["sqltext"]
        for item in inspector.get_check_constraints("workflow_source_outcomes")
    )
    assert "attempt > 0" in source_checks
    assert "order_index >= 0" in source_checks
    assert "matched_answer_count >= 0" in outcome_checks
    assert "identity_conflict" in outcome_checks

    source_indexes = {
        tuple(item["column_names"])
        for item in inspector.get_indexes("workflow_source_items")
    }
    assert ("assignment_id", "operation_id", "attempt", "order_index") in source_indexes

    presentation_columns = {
        column["name"]
        for column in inspector.get_columns("assignment_student_presentations")
    }
    assert "source_id" in presentation_columns
    presentation_indexes = {
        (item["name"], tuple(item["column_names"]), item["unique"])
        for item in inspector.get_indexes("assignment_student_presentations")
    }
    assert (
        "ix_assignment_student_presentations_source_id",
        ("source_id",),
        1,
    ) in presentation_indexes
    presentation_foreign_keys = {
        item["name"]: item
        for item in inspector.get_foreign_keys("assignment_student_presentations")
    }
    source_fk = presentation_foreign_keys[
        "fk_assignment_student_presentations_source"
    ]
    assert source_fk["referred_table"] == "workflow_source_items"
    assert source_fk["referred_columns"] == ["id"]
    assert source_fk["options"].get("ondelete") == "SET NULL"


def test_operation_checkpoint_migration_has_contract_columns(tmp_path, monkeypatch):
    from sqlalchemy import create_engine, inspect

    db_url = f"sqlite:///{(tmp_path / 'checkpoint-contract.db').as_posix()}"
    cfg = _alembic_config(db_url, monkeypatch)
    command.upgrade(cfg, "head")
    inspector = inspect(create_engine(db_url))

    columns = {
        column["name"]: column
        for column in inspector.get_columns("workflow_operations")
    }
    assert {
        "checkpoint_revision",
        "checkpoint_stage",
        "checkpoint",
        "artifact_refs",
        "terminal_summary",
    } <= columns.keys()
    assert columns["checkpoint_revision"]["nullable"] is False
    assert columns["checkpoint"]["nullable"] is False
    assert columns["artifact_refs"]["nullable"] is False

    checks = {
        item["name"]: item["sqltext"]
        for item in inspector.get_check_constraints("workflow_operations")
    }
    assert "ck_workflow_operations_checkpoint_revision_nonnegative" in checks
    assert "checkpoint_revision >= 0" in checks[
        "ck_workflow_operations_checkpoint_revision_nonnegative"
    ]


def test_operation_checkpoint_migration_preserves_0005_operation(
    tmp_path, monkeypatch,
):
    from sqlalchemy import create_engine, inspect, text

    db_url = f"sqlite:///{(tmp_path / 'checkpoint-preserve.db').as_posix()}"
    cfg = _alembic_config(db_url, monkeypatch)
    command.upgrade(cfg, "0005_workflow_source_outcomes")
    engine = create_engine(db_url)
    with engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO users "
            "(id, username, role, password_hash, is_active, created_at, updated_at) "
            "VALUES ('owner', 'owner', 'teacher', 'h', 1, 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO courses "
            "(id, name, code, description, teacher_id, created_at, updated_at) "
            "VALUES ('course', 'Course', '', '', 'owner', 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO assignments "
            "(id, course_id, teacher_id, name, description, status, created_at, "
            "updated_at, version) VALUES "
            "('assignment', 'course', 'owner', 'Assignment', '', 'draft', 1, 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO workflow_operations "
            "(id, assignment_id, owner_id, operation_type, input_hash, attempt, "
            "status, progress, payload, error_code, created_at, updated_at) VALUES "
            "('operation', 'assignment', 'owner', 'submission_recognition', "
            "'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', "
            "2, 'running', :progress, :payload, NULL, 1, 2)"
        ), {"progress": '{"done":1}', "payload": '{"source":"file"}'})

    command.upgrade(cfg, "0006_operation_checkpoints")
    with engine.begin() as connection:
        assert connection.execute(text(
            "SELECT checkpoint_revision, checkpoint_stage, checkpoint, "
            "artifact_refs, terminal_summary FROM workflow_operations "
            "WHERE id='operation'"
        )).one() == (0, None, "{}", "[]", None)
        connection.execute(text(
            "UPDATE workflow_operations SET checkpoint_revision=1, "
            "checkpoint_stage='parsed', checkpoint=:checkpoint, "
            "artifact_refs=:artifact_refs, terminal_summary=:terminal_summary "
            "WHERE id='operation'"
        ), {
            "checkpoint": '{"done":1}',
            "artifact_refs": '["file"]',
            "terminal_summary": '{"outcome":"done"}',
        })

    command.downgrade(cfg, "0005_workflow_source_outcomes")
    columns = {
        item["name"]
        for item in inspect(engine).get_columns("workflow_operations")
    }
    assert "checkpoint_revision" not in columns
    with engine.connect() as connection:
        assert connection.execute(text(
            "SELECT id, attempt, status, progress, payload, created_at, updated_at "
            "FROM workflow_operations WHERE id='operation'"
        )).one() == (
            "operation", 2, "running", '{"done":1}', '{"source":"file"}', 1.0, 2.0
        )

    command.upgrade(cfg, "0006_operation_checkpoints")
    with engine.connect() as connection:
        assert connection.execute(text(
            "SELECT checkpoint_revision, checkpoint_stage, checkpoint, "
            "artifact_refs, terminal_summary FROM workflow_operations "
            "WHERE id='operation'"
        )).one() == (0, None, "{}", "[]", None)


def test_source_diagnostic_migration_preserves_0006_rows_across_roundtrip(
    tmp_path, monkeypatch,
):
    from sqlalchemy import create_engine, inspect, text

    db_url = f"sqlite:///{(tmp_path / 'diagnostic-preserve.db').as_posix()}"
    cfg = _alembic_config(db_url, monkeypatch)
    command.upgrade(cfg, "0006_operation_checkpoints")
    engine = create_engine(db_url)
    with engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO users "
            "(id, username, role, password_hash, is_active, created_at, updated_at) "
            "VALUES ('owner', 'owner', 'teacher', 'h', 1, 1, 1), "
            "('student', 'student', 'student', 'h', 1, 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO courses "
            "(id, name, code, description, teacher_id, created_at, updated_at) "
            "VALUES ('course', 'Course', '', '', 'owner', 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO assignments "
            "(id, course_id, teacher_id, name, description, status, created_at, "
            "updated_at, version) VALUES "
            "('assignment', 'course', 'owner', 'Assignment', '', 'draft', 1, 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO workflow_operations "
            "(id, assignment_id, owner_id, operation_type, input_hash, attempt, "
            "status, progress, payload, error_code, created_at, updated_at) VALUES "
            "('operation', 'assignment', 'owner', 'submission_recognition', "
            "'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', "
            "1, 'running', '{}', '{}', NULL, 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO stored_files "
            "(id, owner_id, kind, original_name, storage_backend, storage_key, "
            "content_type, size_bytes, sha256, assignment_id, created_at) VALUES "
            "('file', 'owner', 'submission_source', 'answers.pdf', 'local', "
            "'assignments/assignment/file/answers.pdf', 'application/pdf', 7, "
            "'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb', "
            "'assignment', 1)"
        ))
        connection.execute(text(
            "INSERT INTO workflow_source_items "
            "(id, owner_id, assignment_id, operation_id, attempt, order_index, "
            "stored_file_id, retry_of_source_id, created_at) VALUES "
            "('source', 'owner', 'assignment', 'operation', 1, 0, 'file', NULL, 1)"
        ))
        connection.execute(text(
            "INSERT INTO workflow_source_outcomes "
            "(source_id, status, student_candidate, matched_answer_count, "
            "unknown_question_ids, stable_error_code, retryable, artifact_file_id, "
            "created_at) VALUES "
            "('source', 'parse_failed', NULL, 0, '[]', "
            "'submission_parse_failed', 1, NULL, 1)"
        ))
        connection.execute(text(
            "INSERT INTO assignment_student_presentations "
            "(id, assignment_id, student_id, display_student_id, display_name, "
            "source_filename, identity_match_method, identity_status, is_active, "
            "created_at, updated_at) VALUES "
            "('presentation', 'assignment', 'student', 'student', 'Student', "
            "'answers.pdf', 'exact', 'matched', 1, 1, 1)"
        ))

    command.upgrade(cfg, "0007_source_outcome_diagnostics")
    with engine.begin() as connection:
        assert connection.execute(text(
            "SELECT status, stable_error_code, failure_phase "
            "FROM workflow_source_outcomes WHERE source_id='source'"
        )).one() == (
            "parse_failed",
            "submission_parse_failed",
            None,
        )
        assert connection.execute(text(
            "SELECT student_id, source_filename, source_id "
            "FROM assignment_student_presentations WHERE id='presentation'"
        )).one() == ("student", "answers.pdf", None)
        connection.execute(text(
            "UPDATE workflow_source_outcomes SET failure_phase='recognition' "
            "WHERE source_id='source'"
        ))
        connection.execute(text(
            "UPDATE assignment_student_presentations SET source_id='source' "
            "WHERE id='presentation'"
        ))

    command.downgrade(cfg, "0006_operation_checkpoints")
    inspector = inspect(engine)
    assert "failure_phase" not in {
        column["name"]
        for column in inspector.get_columns("workflow_source_outcomes")
    }
    assert "source_id" not in {
        column["name"]
        for column in inspector.get_columns("assignment_student_presentations")
    }
    with engine.connect() as connection:
        assert connection.execute(text(
            "SELECT source_id, status, stable_error_code, retryable "
            "FROM workflow_source_outcomes WHERE source_id='source'"
        )).one() == (
            "source",
            "parse_failed",
            "submission_parse_failed",
            1,
        )
        assert connection.execute(text(
            "SELECT id, student_id, source_filename "
            "FROM assignment_student_presentations WHERE id='presentation'"
        )).one() == ("presentation", "student", "answers.pdf")

    command.upgrade(cfg, "0007_source_outcome_diagnostics")
    with engine.connect() as connection:
        assert connection.execute(text(
            "SELECT status, stable_error_code, failure_phase "
            "FROM workflow_source_outcomes WHERE source_id='source'"
        )).one() == (
            "parse_failed",
            "submission_parse_failed",
            None,
        )
        assert connection.execute(text(
            "SELECT student_id, source_filename, source_id "
            "FROM assignment_student_presentations WHERE id='presentation'"
        )).one() == ("student", "answers.pdf", None)


def test_source_diagnostic_upgrade_accepts_legacy_pr26_0005_schema(
    tmp_path,
    monkeypatch,
):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import Column, String, create_engine, inspect

    db_url = f"sqlite:///{(tmp_path / 'legacy-pr26-0005.db').as_posix()}"
    cfg = _alembic_config(db_url, monkeypatch)
    command.upgrade(cfg, "0005_workflow_source_outcomes")
    engine = create_engine(db_url)

    # PR #26's previously published 0005 put these diagnostics directly in
    # 0005. Recreate that exact shape while the database remains stamped 0005.
    with engine.begin() as connection:
        operations = Operations(MigrationContext.configure(connection))
        with operations.batch_alter_table("workflow_source_outcomes") as batch_op:
            batch_op.add_column(Column("failure_phase", String(64), nullable=True))
        with operations.batch_alter_table(
            "assignment_student_presentations"
        ) as batch_op:
            batch_op.add_column(Column("source_id", String(64), nullable=True))
            batch_op.create_foreign_key(
                "fk_assignment_student_presentations_source",
                "workflow_source_items",
                ["source_id"],
                ["id"],
                ondelete="SET NULL",
            )
            batch_op.create_index(
                "ix_assignment_student_presentations_source_id",
                ["source_id"],
                unique=True,
            )

    command.upgrade(cfg, "head")
    inspector = inspect(engine)
    assert [
        column["name"]
        for column in inspector.get_columns("workflow_source_outcomes")
    ].count("failure_phase") == 1
    assert [
        column["name"]
        for column in inspector.get_columns("assignment_student_presentations")
    ].count("source_id") == 1
    assert any(
        foreign_key.get("constrained_columns") == ["source_id"]
        and foreign_key.get("referred_table") == "workflow_source_items"
        for foreign_key in inspector.get_foreign_keys(
            "assignment_student_presentations"
        )
    )
    assert any(
        index.get("column_names") == ["source_id"] and index.get("unique")
        for index in inspector.get_indexes("assignment_student_presentations")
    )


def test_source_outcome_migration_preserves_prior_rows(tmp_path, monkeypatch):
    from sqlalchemy import create_engine, inspect, text

    db_url = f"sqlite:///{(tmp_path / 'source-preserve.db').as_posix()}"
    cfg = _alembic_config(db_url, monkeypatch)
    command.upgrade(cfg, "0004_structured_review_reasons")
    engine = create_engine(db_url)
    with engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO users "
            "(id, username, role, password_hash, is_active, created_at, updated_at) "
            "VALUES ('owner', 'owner', 'teacher', 'h', 1, 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO courses "
            "(id, name, code, description, teacher_id, created_at, updated_at) "
            "VALUES ('course', 'Course', '', '', 'owner', 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO assignments "
            "(id, course_id, teacher_id, name, description, status, created_at, "
            "updated_at, version) VALUES "
            "('assignment', 'course', 'owner', 'Assignment', '', 'draft', 1, 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO assignment_workflows "
            "(assignment_id, owner_id, presentation_status, workflow_revision, "
            "submission_identity_mode, final_result_version, analysis_status, "
            "created_at, updated_at) VALUES "
            "('assignment', 'owner', 'draft', 0, 'auto', 0, 'idle', 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO workflow_operations "
            "(id, assignment_id, owner_id, operation_type, input_hash, attempt, "
            "status, progress, payload, created_at, updated_at) VALUES "
            "('operation', 'assignment', 'owner', 'submission_recognition', "
            "'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', "
            "1, 'pending', '{}', '{}', 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO stored_files "
            "(id, owner_id, kind, original_name, storage_backend, storage_key, "
            "content_type, size_bytes, sha256, assignment_id, created_at) VALUES "
            "('file', 'owner', 'submission_source', 'answers.pdf', 'local', "
            "'assignments/assignment/file/answers.pdf', 'application/pdf', 7, "
            "'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb', "
            "'assignment', 1)"
        ))

    command.upgrade(cfg, "head")
    with engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO workflow_source_items "
            "(id, owner_id, assignment_id, operation_id, attempt, order_index, "
            "stored_file_id, created_at) VALUES "
            "('source', 'owner', 'assignment', 'operation', 1, 0, 'file', 2)"
        ))
        connection.execute(text(
            "INSERT INTO workflow_source_outcomes "
            "(source_id, status, matched_answer_count, unknown_question_ids, "
            "retryable, created_at) VALUES "
            "('source', 'parsed', 1, '[]', 0, 2)"
        ))

    command.downgrade(cfg, "0004_structured_review_reasons")
    inspector = inspect(engine)
    assert "workflow_source_items" not in inspector.get_table_names()
    assert "workflow_source_outcomes" not in inspector.get_table_names()
    with engine.connect() as connection:
        assert connection.execute(text(
            "SELECT id, teacher_id, name FROM assignments WHERE id='assignment'"
        )).one() == ("assignment", "owner", "Assignment")
        assert connection.execute(text(
            "SELECT id, attempt, status FROM workflow_operations WHERE id='operation'"
        )).one() == ("operation", 1, "pending")
        assert connection.execute(text(
            "SELECT id, original_name, sha256 FROM stored_files WHERE id='file'"
        )).one() == (
            "file",
            "answers.pdf",
            "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        )

    command.upgrade(cfg, "head")
    with engine.connect() as connection:
        assert connection.execute(text(
            "SELECT COUNT(*) FROM workflow_source_items"
        )).scalar_one() == 0
        assert connection.execute(text(
            "SELECT COUNT(*) FROM workflow_source_outcomes"
        )).scalar_one() == 0


def test_structured_review_migration_preserves_real_zero_and_blocks_legacy_null(
    tmp_path, monkeypatch,
):
    """0004 must distinguish a real soft-review zero from a missing score."""
    from sqlalchemy import create_engine, text

    db_url = f"sqlite:///{(tmp_path / 'review-semantics.db').as_posix()}"
    cfg = _alembic_config(db_url, monkeypatch)
    command.upgrade(cfg, "0003_assignment_workflow_facade")
    engine = create_engine(db_url)
    with engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO users "
            "(id, username, role, password_hash, is_active, created_at, updated_at) "
            "VALUES ('teacher', 'teacher', 'teacher', 'h', 1, 1, 1), "
            "('student', 'student', 'student', 'h', 1, 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO courses "
            "(id, name, code, description, teacher_id, created_at, updated_at) "
            "VALUES ('course', 'Course', '', '', 'teacher', 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO assignments "
            "(id, course_id, teacher_id, name, description, status, created_at, "
            "updated_at, version) VALUES "
            "('assignment', 'course', 'teacher', 'Assignment', '', 'published', 1, 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO assignment_questions "
            "(id, assignment_id, q_id, order_index, number, type, stem, criterion, "
            "max_score, version, created_at, updated_at) VALUES "
            "('question-null', 'assignment', 'q-null', 0, '1', 'short', '', '', 10, 1, 1, 1), "
            "('question-zero', 'assignment', 'q-zero', 1, '2', 'short', '', '', 10, 1, 1, 1), "
            "('question-failed', 'assignment', 'q-failed', 2, '3', 'short', '', '', 10, 1, 1, 1), "
            "('question-reviewed', 'assignment', 'q-reviewed', 3, '4', 'short', '', '', 10, 1, 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO submissions "
            "(id, assignment_id, student_id, current_revision_id, created_at, updated_at) "
            "VALUES ('submission', 'assignment', 'student', NULL, 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO submission_revisions "
            "(id, submission_id, revision_number, source, file_name, created_at) "
            "VALUES ('revision', 'submission', 1, 'online', '', 1)"
        ))
        connection.execute(text(
            "UPDATE submissions SET current_revision_id='revision' WHERE id='submission'"
        ))
        connection.execute(text(
            "INSERT INTO grading_runs "
            "(id, assignment_id, teacher_id, status, total_submissions, "
            "completed_submissions, failed_submissions, created_at, completed_at) "
            "VALUES ('run', 'assignment', 'teacher', 'completed', 1, 1, 0, 1, 2)"
        ))
        connection.execute(text(
            "INSERT INTO grade_results "
            "(id, grading_run_id, submission_revision_id, question_id, student_id, "
            "q_id, ai_score, ai_max_score, ai_comment, ai_steps, ai_expert_results, "
            "requires_review, review_reason, result_status, created_at, updated_at) VALUES "
            "('legacy-null', 'run', 'revision', 'question-null', 'student', 'q-null', "
            "NULL, 10, '', '[]', '[]', 1, 'missing_correction', 'needs_review', 1, 1), "
            "('real-zero', 'run', 'revision', 'question-zero', 'student', 'q-zero', "
            "0, 10, '', '[]', '[]', 1, 'low_confidence', 'needs_review', 1, 1), "
            "('failed-sentinel', 'run', 'revision', 'question-failed', 'student', 'q-failed', "
            "0, 10, '', '[]', '[]', 1, 'llm_failed', 'failed', 1, 1), "
            "('reviewed-null', 'run', 'revision', 'question-reviewed', 'student', 'q-reviewed', "
            "NULL, 10, '', '[]', '[]', 1, 'teacher_edit_pending_confirmation', "
            "'needs_review', 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO teacher_reviews "
            "(id, grade_result_id, teacher_id, previous_score, previous_comment, "
            "new_score, new_comment, comment, confirmed, review_sequence, created_at) "
            "VALUES ('saved-review', 'reviewed-null', 'teacher', NULL, '', "
            "5, 'manual score', 'manual score', 0, 1, 2)"
        ))

    command.upgrade(cfg, "head")
    with engine.connect() as connection:
        rows = connection.execute(text(
            "SELECT id, result_status, ai_score FROM grade_results ORDER BY id"
        )).all()
        saved_review_score = connection.execute(text(
            "SELECT new_score FROM teacher_reviews "
            "WHERE grade_result_id = 'reviewed-null'"
        )).scalar_one()
    assert rows == [
        ("failed-sentinel", "failed", None),
        ("legacy-null", "failed", None),
        ("real-zero", "needs_review", 0.0),
        ("reviewed-null", "needs_review", None),
    ]
    assert saved_review_score == 5.0


def test_workflow_migration_preserves_existing_review_and_kb_link(
    tmp_path, monkeypatch,
):
    """0003 must backfill real 0002 rows, not only migrate an empty schema."""
    from sqlalchemy import create_engine, text

    db_url = f"sqlite:///{(tmp_path / 'preserve.db').as_posix()}"
    cfg = _alembic_config(db_url, monkeypatch)
    command.upgrade(cfg, "0002_course_library_tags")
    engine = create_engine(db_url)
    with engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO users "
            "(id, username, role, password_hash, is_active, created_at, updated_at) "
            "VALUES ('teacher', 'teacher', 'teacher', 'h', 1, 1, 1), "
            "('student', 'student', 'student', 'h', 1, 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO courses "
            "(id, name, code, description, teacher_id, created_at, updated_at) "
            "VALUES ('course', 'Course', '', '', 'teacher', 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO assignments "
            "(id, course_id, teacher_id, name, description, status, created_at, "
            "updated_at, version) VALUES "
            "('assignment', 'course', 'teacher', 'Assignment', '', 'published', 1, 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO assignment_questions "
            "(id, assignment_id, q_id, order_index, number, type, stem, criterion, "
            "max_score, version, created_at, updated_at) VALUES "
            "('question', 'assignment', 'q1', 0, '1', 'short', 'stem', 'rubric', "
            "10, 1, 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO submissions "
            "(id, assignment_id, student_id, current_revision_id, created_at, updated_at) "
            "VALUES ('submission', 'assignment', 'student', NULL, 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO submission_revisions "
            "(id, submission_id, revision_number, source, file_name, created_at) "
            "VALUES ('revision', 'submission', 1, 'online', '', 1)"
        ))
        connection.execute(text(
            "UPDATE submissions SET current_revision_id='revision' WHERE id='submission'"
        ))
        connection.execute(text(
            "INSERT INTO grading_runs "
            "(id, assignment_id, teacher_id, status, total_submissions, "
            "completed_submissions, failed_submissions, created_at, completed_at) "
            "VALUES ('run', 'assignment', 'teacher', 'completed', 1, 1, 0, 1, 2)"
        ))
        connection.execute(text(
            "INSERT INTO grade_results "
            "(id, grading_run_id, submission_revision_id, question_id, student_id, "
            "q_id, ai_score, ai_max_score, ai_comment, ai_steps, ai_expert_results, "
            "requires_review, review_reason, result_status, created_at, updated_at) VALUES "
            "('result', 'run', 'revision', 'question', 'student', 'q1', 8, 10, '', "
            "'[]', '[]', 1, 'legacy_low_confidence, minority_veto', "
            "'needs_review', 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO teacher_reviews "
            "(id, grade_result_id, teacher_id, previous_score, previous_comment, "
            "new_score, new_comment, comment, created_at) VALUES "
            "('review', 'result', 'teacher', 8, '', 9, 'confirmed', 'confirmed', 2)"
        ))
        connection.execute(text(
            "INSERT INTO teacher_reviews "
            "(id, grade_result_id, teacher_id, previous_score, previous_comment, "
            "new_score, new_comment, comment, created_at) VALUES "
            "('review-z', 'result', 'teacher', 9, 'confirmed', 9.5, 'later', 'later', 2)"
        ))
        connection.execute(text(
            "INSERT INTO knowledge_documents "
            "(id, owner_id, title, original_name, size_bytes, sha256, status, "
            "parser_version, chunk_count, created_at, updated_at) VALUES "
            "('document', 'teacher', 'Doc', 'doc.pdf', 1, "
            "'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', "
            "'ready', 'v1', 1, 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO assignment_knowledge_documents "
            "(assignment_id, document_id, selected_at) "
            "VALUES ('assignment', 'document', 1)"
        ))

    command.upgrade(cfg, "head")
    with engine.connect() as connection:
        reviews = connection.execute(text(
            "SELECT id, confirmed, review_sequence FROM teacher_reviews "
            "WHERE grade_result_id='result' ORDER BY review_sequence"
        )).all()
        result = connection.execute(text(
            "SELECT initial_requires_review, review_reasons, initial_review_reasons "
            "FROM grade_results WHERE id='result'"
        )).one()
        link = connection.execute(text(
            "SELECT source_kind, library_material_id "
            "FROM assignment_knowledge_documents "
            "WHERE assignment_id='assignment' AND document_id='document'"
        )).one()
    assert [(row.id, bool(row.confirmed), row.review_sequence) for row in reviews] == [
        ("review", True, 1),
        ("review-z", True, 2),
    ]
    assert bool(result.initial_requires_review) is True
    assert json.loads(result.review_reasons) == [
        "legacy_low_confidence",
        "minority_veto",
    ]
    assert json.loads(result.initial_review_reasons) == [
        "legacy_low_confidence",
        "minority_veto",
    ]
    assert link.source_kind == "upload"
    assert link.library_material_id is None

    command.downgrade(cfg, "0002_course_library_tags")
    with engine.connect() as connection:
        assert connection.execute(text(
            "SELECT COUNT(*) FROM teacher_reviews WHERE grade_result_id='result'"
        )).scalar_one() == 2
        assert connection.execute(text(
            "SELECT COUNT(*) FROM assignment_knowledge_documents "
            "WHERE assignment_id='assignment' AND document_id='document'"
        )).scalar_one() == 1
        assert connection.execute(text(
            "SELECT review_reason FROM grade_results WHERE id='result'"
        )).scalar_one() == "legacy_low_confidence,minority_veto"


def _postgresql_sql(monkeypatch, revision: str) -> str:
    database_url = "postgresql+psycopg://smartai:smartai@localhost/smartai_test"
    output = StringIO()
    cfg = Config("alembic.ini", output_buffer=output)
    cfg.set_main_option("script_location", "backend/db/migrations")
    cfg.attributes.update(database_url=database_url, database_heavy=True)
    if ":" in revision:
        command.downgrade(cfg, revision, sql=True)
    else:
        command.upgrade(cfg, revision, sql=True)
    return output.getvalue()


def test_postgresql_upgrade_adds_deferred_foreign_keys_after_tables(monkeypatch):
    sql = _postgresql_sql(monkeypatch, "head")
    deferred_constraints = {
        "fk_stored_files_submission_revision": ("stored_files", "submission_revisions"),
        "fk_stored_files_knowledge_document": ("stored_files", "knowledge_documents"),
        "fk_knowledge_documents_stored_file": ("knowledge_documents", "stored_files"),
        "fk_submissions_current_revision": ("submissions", "submission_revisions"),
        "fk_submission_revisions_submission": ("submission_revisions", "submissions"),
    }

    for constraint, (source_table, target_table) in deferred_constraints.items():
        alter_position = sql.index(f"ADD CONSTRAINT {constraint}")
        assert sql.index(f"CREATE TABLE {source_table}") < alter_position
        assert sql.index(f"CREATE TABLE {target_table}") < alter_position

    stored_files_definition = sql.split("CREATE TABLE stored_files", 1)[1].split(");", 1)[0]
    assert "REFERENCES submission_revisions" not in stored_files_definition
    assert "REFERENCES knowledge_documents" not in stored_files_definition


def test_postgresql_upgrade_uses_portable_boolean_defaults(monkeypatch):
    """Boolean column defaults must be portable between SQLite and PostgreSQL.

    PostgreSQL rejects integer literals as defaults for a BOOLEAN column
    (``column "is_active" is of type boolean but default expression is of type
    integer``), so the baseline migration must emit a real boolean default
    (``true``/``false``) rather than ``1``/``0``. SQLite accepts both forms, so
    switching to boolean literals keeps the SQLite round-trip working while
    unblocking the PostgreSQL service-migration job.
    """
    import re

    sql = _postgresql_sql(monkeypatch, "head")

    boolean_columns = {
        "is_active": "true",
        "enabled": "true",
        "requires_review": "false",
    }
    for column, expected_literal in boolean_columns.items():
        pattern = re.compile(
            rf"\b{column}\s+BOOLEAN\s+DEFAULT\s+(\S+)\s+NOT\s+NULL",
            re.IGNORECASE,
        )
        match = pattern.search(sql)
        assert match is not None, (
            f"expected a BOOLEAN DEFAULT for {column!r} in the PostgreSQL DDL"
        )
        default = match.group(1).rstrip(",")
        assert default.lower() == expected_literal, (
            f"{column!r} default must be the boolean literal {expected_literal!r} "
            f"on PostgreSQL, got {default!r}"
        )


def test_postgresql_downgrade_drops_deferred_foreign_keys_before_tables(monkeypatch):
    sql = _postgresql_sql(monkeypatch, "0001_normalized_learning:base")
    constraint_tables = {
        "fk_stored_files_submission_revision": "stored_files",
        "fk_stored_files_knowledge_document": "stored_files",
        "fk_knowledge_documents_stored_file": "knowledge_documents",
        "fk_submissions_current_revision": "submissions",
        "fk_submission_revisions_submission": "submission_revisions",
    }

    for constraint, table_name in constraint_tables.items():
        assert sql.index(f"DROP CONSTRAINT {constraint}") < sql.index(
            f"DROP TABLE {table_name}"
        )


def test_postgresql_source_outcome_ddl_is_portable(monkeypatch):
    sql = _postgresql_sql(monkeypatch, "0005_workflow_source_outcomes")

    assert "CREATE TABLE workflow_source_items" in sql
    assert "CREATE TABLE workflow_source_outcomes" in sql
    assert "retryable BOOLEAN NOT NULL" in sql
    assert "ck_workflow_source_outcomes_status" in sql
    assert "ck_workflow_source_outcomes_matched_count_nonnegative" in sql
    assert sql.index("CREATE TABLE workflow_source_items") < sql.index(
        "CREATE TABLE workflow_source_outcomes"
    )


def test_postgresql_source_outcome_downgrade_drops_child_first(monkeypatch):
    sql = _postgresql_sql(
        monkeypatch,
        "0005_workflow_source_outcomes:0004_structured_review_reasons",
    )

    assert sql.index("DROP TABLE workflow_source_outcomes") < sql.index(
        "DROP TABLE workflow_source_items"
    )


def test_postgresql_operation_checkpoint_ddl_is_portable(monkeypatch):
    from importlib import import_module

    migration = import_module(
        "backend.db.migrations.versions.0006_workflow_operation_checkpoints"
    )
    assert len(migration.revision) <= 32
    sql = _postgresql_sql(monkeypatch, "0006_operation_checkpoints")

    assert "ADD COLUMN checkpoint_revision INTEGER DEFAULT 0 NOT NULL" in sql
    assert "ADD COLUMN checkpoint_stage VARCHAR(64)" in sql
    assert "ADD COLUMN checkpoint JSON DEFAULT '{}' NOT NULL" in sql
    assert "ADD COLUMN artifact_refs JSON DEFAULT '[]' NOT NULL" in sql
    assert "ADD COLUMN terminal_summary JSON" in sql
    assert "ck_workflow_operations_checkpoint_revision_nonnegative" in sql
    assert "checkpoint_revision >= 0" in sql


def test_operation_lease_migration_has_contract_columns(tmp_path, monkeypatch):
    from sqlalchemy import create_engine, inspect

    db_url = f"sqlite:///{(tmp_path / 'lease-contract.db').as_posix()}"
    cfg = _alembic_config(db_url, monkeypatch)
    command.upgrade(cfg, "head")
    inspector = inspect(create_engine(db_url))

    columns = {
        column["name"]: column
        for column in inspector.get_columns("workflow_operations")
    }
    assert {
        "lease_owner",
        "lease_token",
        "lease_expires_at",
        "lease_heartbeat_at",
    } <= columns.keys()
    assert columns["lease_owner"]["nullable"] is True
    assert columns["lease_token"]["nullable"] is True
    assert columns["lease_expires_at"]["nullable"] is True
    assert columns["lease_heartbeat_at"]["nullable"] is True

    checks = {
        item["name"]: item["sqltext"]
        for item in inspector.get_check_constraints("workflow_operations")
    }
    assert "ck_workflow_operations_lease_consistency" in checks
    lease_check = checks["ck_workflow_operations_lease_consistency"]
    # An inactive lease has all four lease fields null; an active lease has
    # owner, token, expiry, and heartbeat all non-null.
    for column in ("lease_owner", "lease_token", "lease_expires_at", "lease_heartbeat_at"):
        assert f"{column} IS NULL" in lease_check
        assert f"{column} IS NOT NULL" in lease_check
    index_columns = {
        tuple(item["column_names"])
        for item in inspector.get_indexes("workflow_operations")
    }
    assert ("status", "lease_expires_at") in index_columns


def test_operation_lease_migration_preserves_0006_operation(tmp_path, monkeypatch):
    from sqlalchemy import create_engine, inspect, text

    db_url = f"sqlite:///{(tmp_path / 'lease-preserve.db').as_posix()}"
    cfg = _alembic_config(db_url, monkeypatch)
    command.upgrade(cfg, "0006_operation_checkpoints")
    engine = create_engine(db_url)
    with engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO users "
            "(id, username, role, password_hash, is_active, created_at, updated_at) "
            "VALUES ('owner', 'owner', 'teacher', 'h', 1, 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO courses "
            "(id, name, code, description, teacher_id, created_at, updated_at) "
            "VALUES ('course', 'Course', '', '', 'owner', 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO assignments "
            "(id, course_id, teacher_id, name, description, status, created_at, "
            "updated_at, version) VALUES "
            "('assignment', 'course', 'owner', 'Assignment', '', 'draft', 1, 1, 1)"
        ))
        connection.execute(text(
            "INSERT INTO workflow_operations "
            "(id, assignment_id, owner_id, operation_type, input_hash, attempt, "
            "status, progress, payload, created_at, updated_at) VALUES "
            "('operation', 'assignment', 'owner', 'submission_recognition', "
            "'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', "
            "1, 'running', '{}', '{}', 1, 1)"
        ))

    command.upgrade(cfg, "head")
    with engine.begin() as connection:
        assert connection.execute(text(
            "SELECT lease_owner, lease_token, lease_expires_at, lease_heartbeat_at "
            "FROM workflow_operations WHERE id='operation'"
        )).one() == (None, None, None, None)
        connection.execute(text(
            "UPDATE workflow_operations SET lease_owner='worker', "
            "lease_token='token', lease_expires_at=100, lease_heartbeat_at=99 "
            "WHERE id='operation'"
        ))

    command.downgrade(cfg, "0006_operation_checkpoints")
    columns = {
        item["name"]
        for item in inspect(engine).get_columns("workflow_operations")
    }
    assert "lease_owner" not in columns
    with engine.connect() as connection:
        assert connection.execute(text(
            "SELECT id, attempt, status FROM workflow_operations WHERE id='operation'"
        )).one() == ("operation", 1, "running")

    command.upgrade(cfg, "head")
    with engine.connect() as connection:
        assert connection.execute(text(
            "SELECT lease_owner, lease_token, lease_expires_at, lease_heartbeat_at "
            "FROM workflow_operations WHERE id='operation'"
        )).one() == (None, None, None, None)


def test_postgresql_operation_lease_ddl_is_portable(monkeypatch):
    from importlib import import_module

    migration = import_module(
        "backend.db.migrations.versions.0008_operation_leases"
    )
    assert len(migration.revision) <= 32
    sql = _postgresql_sql(monkeypatch, "0008_operation_leases")

    assert "ADD COLUMN lease_owner VARCHAR(128)" in sql
    assert "ADD COLUMN lease_token VARCHAR(64)" in sql
    assert "ADD COLUMN lease_expires_at FLOAT" in sql
    assert "ADD COLUMN lease_heartbeat_at FLOAT" in sql
    assert "ck_workflow_operations_lease_consistency" in sql
    lease_check_sql = sql[sql.index("ck_workflow_operations_lease_consistency"):]
    for column in ("lease_owner", "lease_token", "lease_expires_at", "lease_heartbeat_at"):
        assert f"{column} IS NULL" in lease_check_sql
        assert f"{column} IS NOT NULL" in lease_check_sql
    assert "CREATE INDEX ix_workflow_operations_claimable" in sql


def test_postgresql_source_lifecycle_ddl_is_portable(monkeypatch):
    sql = _postgresql_sql(monkeypatch, "0015_source_file_lifecycle")
    normalized = " ".join(sql.lower().split())

    assert "create table source_storage_reservations" in normalized
    assert "source_lifecycle_epoch integer default 0 not null" in normalized
    assert "availability_status varchar(32) default 'available' not null" in normalized
    assert (
        "create unique index ix_source_storage_reservations_operation_id "
        "on source_storage_reservations (operation_id)"
    ) in normalized
    assert normalized.count(
        "create unique index ix_source_storage_reservations_operation_id"
    ) == 1
    assert (
        "foreign key(assignment_id) references assignments (id) on delete restrict"
        in normalized
    )
    assert (
        "foreign key(cleanup_operation_id) references workflow_operations (id) "
        "on delete set null"
        in normalized
    )


def test_alembic_migration_keeps_application_loggers_enabled(tmp_path, monkeypatch):
    """Running Alembic must not disable workflow worker security logging."""
    db_url = f"sqlite:///{(tmp_path / 'logger.db').as_posix()}"
    cfg = _alembic_config(db_url, monkeypatch)
    from backend.services import workflow_worker

    command.upgrade(cfg, "head")

    assert workflow_worker.logger.disabled is False


def test_postgresql_source_diagnostics_ddl_is_portable(monkeypatch):
    from importlib import import_module

    migration = import_module(
        "backend.db.migrations.versions.0007_source_outcome_diagnostics"
    )
    assert len(migration.revision) <= 32
    sql = _postgresql_sql(monkeypatch, "0007_source_outcome_diagnostics")

    assert "ADD COLUMN failure_phase VARCHAR(64)" in sql
    assert "ADD COLUMN source_id VARCHAR(64)" in sql
    assert "fk_assignment_student_presentations_source" in sql
    assert "ON DELETE SET NULL" in sql
    assert "ix_assignment_student_presentations_source_id" in sql


def test_weekly_ledger_migration_preserves_legacy_daily_and_sol_counts(tmp_path, monkeypatch):
    from sqlalchemy import create_engine,inspect,text
    url=f"sqlite:///{tmp_path / 'weekly-legacy.db'}"
    cfg=_alembic_config(url,monkeypatch)
    command.upgrade(cfg,"0034_shared_sol_quota")
    engine=create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(text("INSERT INTO users (id, username, role, password_hash, is_active, created_at, updated_at) VALUES ('teacher', 'teacher', 'teacher', 'synthetic', true, 1, 1)"))
            connection.execute(text("INSERT INTO model_daily_usage (owner_id, scope, day, requests, estimated_input_tokens, sol_requests, sol_estimated_input_tokens, last_admitted_at) VALUES ('teacher', 'shared', '2026-11-16', 7, 100, 3, 40, 1)"))
        for target in ("head","0034_shared_sol_quota","head"):
            (command.downgrade if target == "0034_shared_sol_quota" else command.upgrade)(cfg,target)
            assert ("shared_model_charges" in inspect(engine).get_table_names()) == (target == "head")
            with engine.connect() as connection:
                assert connection.execute(text("SELECT requests, estimated_input_tokens, sol_requests, sol_estimated_input_tokens FROM model_daily_usage")).one() == (7,100,3,40)
    finally:
        engine.dispose()



def test_shared_connection_upgrade_erases_legacy_credentials_and_preserves_unsettled_hold(tmp_path, monkeypatch):
    from sqlalchemy import create_engine, text

    url = f"sqlite:///{tmp_path / 'managed-upgrade.db'}"
    cfg = _alembic_config(url, monkeypatch)
    command.upgrade(cfg, "0039_merge_byok_shared_keys")
    engine = create_engine(url)
    try:
        with engine.begin() as conn:
            conn.execute(text("""
                INSERT INTO shared_keys (id, label, position, enabled, ciphertext, nonce,
                                         limit_cents, spent_nano_usd, held_nano_usd)
                VALUES ('old', 'Existing', 1, true, 'old-ciphertext', 'old-nonce', 321, 12, 34)
            """))
            conn.execute(text("""
                INSERT INTO closed_account_key_holds (id, key_id, model, reserved_nano_usd)
                VALUES ('hold', 'old', 'original-model', 34)
            """))
        command.upgrade(cfg, "head")
        with engine.connect() as conn:
            assert conn.execute(text("""
                SELECT k.id, k.ciphertext, k.nonce, k.limit_cents, k.spent_nano_usd, k.held_nano_usd,
                       k.connection_id, k.enabled, k.offers, h.reserved_nano_usd
                FROM shared_keys k
                JOIN closed_account_key_holds h ON h.key_id = k.id
            """)).one() == ("old", None, None, None, 12, 34, None, False, None, 34)
            assert conn.execute(text("SELECT count(*) FROM shared_models")).scalar_one() == 0
    finally:
        engine.dispose()


def test_candidate_upgrade_erases_only_legacy_connections(tmp_path, monkeypatch):
    from sqlalchemy import create_engine, text

    url = f"sqlite:///{tmp_path / 'candidate-retirement.db'}"
    cfg = _alembic_config(url, monkeypatch)
    command.upgrade(cfg, "0040_shared_connections")
    engine = create_engine(url)
    try:
        with engine.begin() as db:
            for site in ("legacy-official-openai", "explicit"):
                db.execute(text("""
                    INSERT INTO shared_connections (id, label, provider_type, endpoint_identity, wire_protocol, cursor)
                    VALUES (:site, 'test', 'openai', 'test', 'openai_chat_completions', 0)
                """), {"site": site})
                db.execute(text("""
                    INSERT INTO shared_models (id, connection_id, model, public_name, tariff)
                    VALUES (:site, :site, 'test', 'public', '{}')
                """), {"site": site})
                db.execute(text("""
                    INSERT INTO shared_keys (id, connection_id, label, position, enabled, ciphertext, nonce,
                                             spent_nano_usd, held_nano_usd, offers)
                    VALUES (:site, :site, 'test', 1, true, 'test-encrypted', 'test-nonce', 0, 0, '{}')
                """), {"site": site})
            db.execute(text("INSERT INTO shared_key_pool (id, version, mode, cursor) VALUES ('openai', 5, 'sequential', 0)"))
        command.upgrade(cfg, "head")
        with engine.connect() as db:
            assert db.execute(text("SELECT id, ciphertext FROM shared_keys")).all() == [("explicit", "test-encrypted")]
            assert db.execute(text("SELECT id FROM shared_models")).scalars().all() == ["explicit"]
            assert db.execute(text("SELECT id FROM shared_connections")).scalars().all() == ["explicit"]
            assert db.execute(text("SELECT id, version FROM shared_key_pool")).one() == ("platform", 6)
    finally:
        engine.dispose()
