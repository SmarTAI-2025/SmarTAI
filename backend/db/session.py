from __future__ import annotations

from contextlib import contextmanager
import math
import time
from pathlib import Path
from threading import RLock
from typing import Iterator

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import ArgumentError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from backend.config import settings


_lock = RLock()
_database_url = ""
_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None


def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record) -> None:
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        cursor.close()


def prepare_sqlite_parent(database_url: str) -> None:
    """Create the parent directory for a file-backed SQLite database."""
    url = make_url(database_url)
    is_named_memory = (
        str(url.query.get("uri", "")).lower() == "true"
        and str(url.query.get("mode", "")).lower() == "memory"
    )
    if (
        url.get_backend_name() != "sqlite"
        or not url.database
        or url.database == ":memory:"
        or is_named_memory
    ):
        return
    Path(url.database).parent.mkdir(parents=True, exist_ok=True)


def validate_database_mode(
    database_url: str, *, database_heavy: bool | None = None,
) -> None:
    heavy = settings.database_heavy if database_heavy is None else database_heavy
    if not database_url:
        raise RuntimeError(
            "Database URL is missing; set SMARTAI_DATABASE_URL_HEAVY for HEAVY mode "
            "or SMARTAI_DATABASE_URL_LIGHT for LIGHT mode (SMARTAI_DATABASE_URL "
            "is the legacy fallback)."
        )
    try:
        parsed = make_url(database_url)
    except (ArgumentError, TypeError, ValueError):
        # SQLAlchemy parsing errors may include the complete credential-bearing
        # input. Do not propagate their message or chained traceback.
        raise RuntimeError("Invalid database URL; use a SQLAlchemy SQLite or PostgreSQL URL.") from None
    is_sqlite = parsed.get_backend_name() == "sqlite"
    is_postgres = parsed.get_backend_name() == "postgresql"
    if heavy and not is_postgres:
        raise RuntimeError(
            "SMARTAI_DATABASE_HEAVY=ON requires a PostgreSQL database URL."
        )
    if not heavy and not is_sqlite:
        raise RuntimeError(
            "SMARTAI_DATABASE_HEAVY=OFF requires a SQLite database URL."
        )
    if is_sqlite and any(value is not None for value in (
        parsed.username, parsed.password, parsed.host, parsed.port,
    )):
        raise RuntimeError("Invalid SQLite database URL; use a file path without credentials or host.")


def get_database_url(
    database_url: str | None = None, *, database_heavy: bool | None = None,
) -> str:
    """Return the validated application target, or an explicit programmatic target.

    Environment/.env precedence belongs to Settings. Never re-read a legacy
    environment URL here: long-lived runtime and Alembic share that snapshot.
    """
    url = settings.database_url if database_url is None else database_url
    validate_database_mode(url, database_heavy=database_heavy)
    return url


def configure_database(database_url: str | None = None) -> Engine:
    """Configure the process-wide engine, disposing any previous engine."""
    global _database_url, _engine, _session_factory
    url = get_database_url(database_url)
    with _lock:
        if _engine is not None and _database_url == url:
            return _engine
        if _engine is not None:
            _engine.dispose()
        prepare_sqlite_parent(url)
        connect_args = {"check_same_thread": False} if url.startswith("sqlite") else {}
        pool = {}
        if settings.worker_mode == "external" and settings.database_heavy:
            # Independent process pools. One API, one private admin and one
            # worker therefore have a combined hard ceiling of 24 connections.
            pool = dict(pool_size=8, max_overflow=0, pool_timeout=3)
            connect_args.update(connect_timeout=5)
        _engine = create_engine(url, pool_pre_ping=True, connect_args=connect_args, **pool)
        if url.startswith("sqlite"):
            event.listen(_engine, "connect", _enable_sqlite_foreign_keys)
        _session_factory = sessionmaker(bind=_engine, expire_on_commit=False)
        _database_url = url
        return _engine


def get_engine() -> Engine:
    return configure_database()


def get_session() -> Session:
    configure_database()
    assert _session_factory is not None
    return _session_factory()


def bound_database_wait(session: Session, remaining_seconds: float) -> None:
    """Bound a PostgreSQL statement, including lock waits, to the workflow time left."""
    if session.get_bind().dialect.name == "postgresql":
        milliseconds = max(1, math.ceil(remaining_seconds * 1000))
        session.execute(text(
            "SELECT set_config('statement_timeout', "
            "least(coalesce(nullif(setting::integer, 0), :ms), :ms)::text, true) "
            "FROM pg_settings WHERE name = 'statement_timeout'"
        ), {"ms": milliseconds})


class DeadlineLockBusy(Exception):
    """Another transaction holds a row needed to finish this deadline."""


@contextmanager
def deadline_sweep_session() -> Iterator[Session]:
    """Defer only a contended candidate. Its terminal update must roll back in full."""
    try:
        with session_scope() as session:
            if session.get_bind().dialect.name == "postgresql":
                # Also covers dependent rows locked after the initial candidate scan.
                # PostgreSQL's smallest lock timeout is 1 ms; zero disables it.
                session.execute(text("SET LOCAL lock_timeout = '1ms'"))
            yield session
    except OperationalError as exc:
        if getattr(exc.orig, "sqlstate", None) != "55P03":
            raise
        raise DeadlineLockBusy from exc


@contextmanager
def session_scope() -> Iterator[Session]:
    from backend.services.submission_work_budget import current_budget
    session = get_session()
    try:
        budget = current_budget()
        if budget is not None and budget.limit is not None:
            remaining = budget.limit - budget.elapsed
            if remaining > 0:
                bound_database_wait(session, remaining)
        yield session
        if deadline := session.info.get("workflow_publication_deadline"):
            from backend.domain.errors import DomainError
            session.flush()
            if time.time() >= deadline[0]:
                code = f"{deadline[1]}_wall_time_limit_reached"
                raise DomainError(code, code=code, status_code=504)
        session.commit()
    except Exception as exc:
        session.rollback()
        # PostgreSQL cancels a blocked statement while asyncio is still waiting
        # on its worker thread. Preserve the owning phase's terminal reason.
        if getattr(getattr(exc, "orig", None), "sqlstate", None) == "57014":
            from backend.domain.errors import DomainError
            deadline = session.info.get("workflow_publication_deadline")
            if deadline and time.time() >= deadline[0]:
                code = f"{deadline[1]}_wall_time_limit_reached"
                raise DomainError(code, code=code, status_code=504) from exc
            if budget and budget.limit is not None and budget.elapsed >= budget.limit:
                raise DomainError(budget.code, code=budget.code, status_code=504) from exc
        raise
    finally:
        session.close()


def create_schema() -> None:
    from backend.db.base import Base
    engine = get_engine()
    Base.metadata.create_all(engine)
    # Development databases created before Alembic was introduced do not
    # have an ``alembic_version`` row.  ``create_all`` creates new tables but
    # deliberately does not alter existing tables, which used to leave local
    # accounts missing additive columns such as ``users.auth_version``.
    # Apply only safe additive column changes here. Production deployments
    # keep ``SMARTAI_DATABASE_AUTO_CREATE=false`` and use Alembic instead.
    if engine.dialect.name == "sqlite" and settings.database_auto_create:
        _repair_sqlite_additive_columns(engine, Base.metadata)
        _stamp_legacy_sqlite_database(engine)


def _repair_sqlite_additive_columns(engine: Engine, metadata) -> None:
    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())
    with engine.begin() as connection:
        for table in metadata.tables.values():
            if table.name not in existing_tables:
                continue
            existing_columns = {column["name"] for column in inspector.get_columns(table.name)}
            for column in table.columns:
                if column.name in existing_columns:
                    continue
                column_type = column.type.compile(dialect=engine.dialect)
                nullable = "" if column.nullable else " NOT NULL"
                default = ""
                if column.server_default is not None:
                    default_value = getattr(column.server_default.arg, "text", column.server_default.arg)
                    default = f" DEFAULT {default_value}"
                elif not column.nullable:
                    raise RuntimeError(
                        f"Cannot add non-nullable local column without a server default: "
                        f"{table.name}.{column.name}"
                    )
                connection.execute(text(
                    f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" '
                    f"{column_type}{nullable}{default}"
                ))


def _stamp_legacy_sqlite_database(engine: Engine) -> None:
    """Stamp a schema built by ``create_all`` so Alembic can inspect it.

    Older local databases predate Alembic and may have no version table, or
    may have an empty table left by a failed first migration attempt.  The
    compatibility repair has already checked the current ORM columns, so an
    empty/absent version table represents the complete local schema and can be
    safely marked at the current development head. A non-empty revision is
    never overwritten; it belongs to the migration workflow.
    """
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    repository_root = Path(__file__).resolve().parents[2]
    alembic_config = Config(str(repository_root / "alembic.ini"))
    alembic_config.set_main_option(
        "script_location", str(repository_root / "backend" / "db" / "migrations")
    )
    heads = ScriptDirectory.from_config(alembic_config).get_heads()
    if len(heads) != 1:
        raise RuntimeError(
            "Cannot stamp a local SQLite schema while Alembic has multiple heads: "
            + ", ".join(heads)
        )
    schema_head = heads[0]
    inspector = inspect(engine)
    with engine.begin() as connection:
        if "alembic_version" not in inspector.get_table_names():
            connection.execute(text(
                "CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"
            ))
            connection.execute(
                text("INSERT INTO alembic_version (version_num) VALUES (:revision)"),
                {"revision": schema_head},
            )
            return
        has_revision = connection.execute(
            text("SELECT 1 FROM alembic_version LIMIT 1")
        ).scalar()
        if has_revision is None:
            connection.execute(
                text("INSERT INTO alembic_version (version_num) VALUES (:revision)"),
                {"revision": schema_head},
            )


def database_ready() -> bool:
    try:
        with get_engine().connect() as connection:
            connection.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


def admin_schema_ready() -> bool:
    """Readiness must prove the migration graph, not merely SELECT 1."""
    try:
        from alembic.config import Config
        from alembic.script import ScriptDirectory
        cfg = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
        cfg.set_main_option("script_location", str(Path(__file__).parent / "migrations"))
        expected = set(ScriptDirectory.from_config(cfg).get_heads())
        engine = get_engine()
        with engine.connect() as connection:
            actual = set(connection.execute(text("SELECT version_num FROM alembic_version")).scalars())
            connection.execute(text("SELECT auth_version, is_read_only FROM users LIMIT 0"))
            connection.execute(text("SELECT id FROM admin_audit_logs LIMIT 0"))
            connection.execute(text("SELECT id FROM admin_usage_events LIMIT 0"))
            connection.execute(text("SELECT overrides, version, registration_rules_managed FROM business_configuration LIMIT 0"))
            connection.execute(text("SELECT owner_id, overrides, version FROM user_storage_configuration LIMIT 0"))
            connection.execute(text("SELECT owner_id, scope, day, requests, estimated_input_tokens FROM model_daily_usage LIMIT 0"))
            connection.execute(text("SELECT tariff, shared_key_id, owner_id, week, state, reserved_nano_usd, cost_nano_usd FROM shared_model_charges LIMIT 0"))
            connection.execute(text("SELECT wire_protocol, pool_id FROM shared_connections LIMIT 0"))
            connection.execute(text("SELECT public_name, connection_id, tariff FROM shared_models LIMIT 0"))
            connection.execute(text("SELECT tariff FROM closed_account_key_holds LIMIT 0"))
            connection.execute(text("SELECT version, mode, cursor, demo_managed FROM shared_key_pool LIMIT 0"))
            connection.execute(text("SELECT connection_id, models, offers, catalog_status, enabled, upstream_exhausted, limit_cents, held_nano_usd, spent_nano_usd FROM shared_keys LIMIT 0"))
            connection.execute(text("SELECT id, key_id, model, reserved_nano_usd FROM closed_account_key_holds LIMIT 0"))
        return len(expected) == 1 and actual == expected
    except Exception:
        return False
