from __future__ import annotations

import time
import uuid
from dataclasses import dataclass

from sqlalchemy import func, literal, select, update
from sqlalchemy.exc import IntegrityError

from backend.config import settings
from backend.db.models import ByokConnectionRecord, ByokModelLimit, ProviderConfigRecord, ProviderPreferenceRecord, SharedProviderAdmissionRecord, UserRecord
from backend.db.session import session_scope
from backend.llm.endpoint_policy import (
    is_user_defined_provider_endpoint, normalize_provider_endpoint,
)
from backend.llm.model_discovery import legacy_model_error
from backend.llm.provider_catalog import effective_wire_protocol
from backend.models import ProviderConfig
from backend.security.secrets import EncryptedSecret, decrypt_secret, encrypt_secret


@dataclass(frozen=True)
class StoredProviderConfig:
    id: str
    config: ProviderConfig
    verification_status: str = "unverified"
    last_checked_at: float | None = None
    verification_error_code: str | None = None
    updated_at: float | None = None
    adaptive_limits: dict | None = None
    model_limit_id: str | None = None
    model_limit_updated_at: float | None = None
    selection_error: str | None = None
    image_passed_at: float | None = None


class CustomProviderLimitReached(RuntimeError):
    """The owner's saved custom credentials have used all available slots."""


def lock_provider_owner(session, owner_id):
    # The same first write serializes concurrent registrations on SQLite and PostgreSQL.
    session.execute(update(UserRecord).where(UserRecord.id == owner_id).values(updated_at=UserRecord.updated_at))


def require_custom_provider_slot(session, owner_id):
    connections = select(
        ByokConnectionRecord.provider_type, ByokConnectionRecord.base_url, ByokConnectionRecord.wire_protocol,
    ).where(ByokConnectionRecord.owner_id == owner_id)
    legacy = select(
        ProviderConfigRecord.provider_type, ProviderConfigRecord.base_url, ProviderConfigRecord.wire_protocol,
    ).where(ProviderConfigRecord.owner_id == owner_id, ProviderConfigRecord.byok_connection_id.is_(None),
            ~select(ByokConnectionRecord.id).where(ByokConnectionRecord.credential_provider_id == ProviderConfigRecord.id).exists())
    used = sum(is_user_defined_provider_endpoint(*row) for row in session.execute(connections.union_all(legacy)))
    if used >= settings.custom_provider_max_per_owner:
        raise CustomProviderLimitReached()


class DefaultProviderReplacementRequired(RuntimeError):
    """The current default cannot be removed while alternatives remain."""


class DefaultProviderNotEnabled(RuntimeError):
    """The requested default is not an enabled owner-scoped configuration."""


def _associated_data(owner_id: str, record_id: str) -> str:
    return f"provider-config:{owner_id}:{record_id}"


def _route_identity(config: ProviderConfig) -> tuple[str, str]:
    wire_protocol = effective_wire_protocol(
        config.provider_type,
        config.wire_protocol,
    )
    _, canonical = normalize_provider_endpoint(
        config.provider_type,
        config.base_url,
        wire_protocol,
    )
    if config.endpoint_identity not in {None, canonical}:
        raise ValueError("provider_endpoint_identity_mismatch")
    return canonical, wire_protocol


def _preference(
    session,
    owner_id: str,
    *,
    create: bool,
) -> ProviderPreferenceRecord | None:
    preference = session.get(ProviderPreferenceRecord, owner_id)
    if preference is None and create:
        now = time.time()
        preference = ProviderPreferenceRecord(
            owner_id=owner_id,
            default_provider_id=None,
            created_at=now,
            updated_at=now,
        )
        session.add(preference)
        session.flush()
    return preference


def _first_enabled_route(session, owner_id: str, *, exclude: str | None = None, require: str | None = None) -> str | None:
    from backend.db.byok_repository import model_selection_error

    query = select(
        ProviderConfigRecord.id, ProviderConfigRecord.byok_connection_id, ProviderConfigRecord.model,
        ProviderConfigRecord.reasoning_effort, ProviderConfigRecord.byok_catalog_entry,
        ProviderConfigRecord.provider_type, ProviderConfigRecord.base_url, ProviderConfigRecord.wire_protocol,
    ).where(
        ProviderConfigRecord.owner_id == owner_id, ProviderConfigRecord.enabled.is_(True),
    )
    if exclude is not None:
        query = query.where(ProviderConfigRecord.id != exclude)
    if require is not None:
        query = query.where(ProviderConfigRecord.id == require)
    for route in session.execute(query.order_by(ProviderConfigRecord.created_at, ProviderConfigRecord.id)):
        if route.byok_connection_id is None:
            connection = session.scalar(select(ByokConnectionRecord).where(
                ByokConnectionRecord.owner_id == owner_id, ByokConnectionRecord.credential_provider_id == route.id,
            ))
            if connection is None and not legacy_model_error(
                route.provider_type, route.model, route.base_url, route.wire_protocol,
            ):
                return route.id
        else:
            connection = session.get(ByokConnectionRecord, route.byok_connection_id)
        if connection and connection.owner_id == owner_id and not model_selection_error(
            connection, route.model, route.reasoning_effort, bound=route.byok_catalog_entry,
        ):
            return route.id
    return None


def _set_first_default_if_missing(session, owner_id: str) -> str | None:
    preference = _preference(session, owner_id, create=True)
    assert preference is not None
    if preference.default_provider_id:
        return preference.default_provider_id
    provider_id = _first_enabled_route(session, owner_id)
    if provider_id:
        preference.default_provider_id = provider_id
        preference.updated_at = time.time()
    return provider_id


def get_default_provider_id(owner_id: str) -> str | None:
    with session_scope() as session:
        preference = session.get(ProviderPreferenceRecord, owner_id)
        return preference.default_provider_id if preference is not None else None


def ensure_default_provider_id(owner_id: str) -> str | None:
    """Backfill a missing preference without replacing an existing choice."""
    with session_scope() as session:
        return _set_first_default_if_missing(session, owner_id)


def set_default_provider_id(owner_id: str, provider_id: str) -> str:
    now = time.time()
    with session_scope() as session:
        if _first_enabled_route(session, owner_id, require=provider_id) is None:
            raise DefaultProviderNotEnabled(provider_id)
        preference = _preference(session, owner_id, create=True)
        assert preference is not None
        preference.default_provider_id = provider_id
        preference.updated_at = now
        return provider_id


def _prepare_default_for_removal(
    session,
    *,
    owner_id: str,
    provider_id: str,
) -> None:
    preference = _preference(session, owner_id, create=False)
    if preference is None or preference.default_provider_id != provider_id:
        return
    alternative = _first_enabled_route(session, owner_id, exclude=provider_id)
    if alternative is not None:
        raise DefaultProviderReplacementRequired(provider_id)
    preference.default_provider_id = None
    preference.updated_at = time.time()


def _credential(record: ProviderConfigRecord, master_key: str, connection: ByokConnectionRecord | None) -> str:
    if record.byok_connection_id is not None:
        from backend.db.byok_repository import connection_key

        if connection is None or connection.owner_id != record.owner_id:
            raise ValueError("BYOK connection is unavailable")
        return connection_key(connection, master_key)
    return decrypt_secret(
        EncryptedSecret(record.encrypted_api_key, record.nonce, record.key_version),
        master_key=master_key,
        associated_data=_associated_data(record.owner_id, record.id),
    )


def _to_config(record: ProviderConfigRecord, api_key: str, connection: ByokConnectionRecord | None) -> ProviderConfig:
    return ProviderConfig(
        provider_type=record.provider_type,
        api_key=api_key,
        model=record.model,
        base_url=record.base_url,
        endpoint_identity=record.endpoint_identity,
        wire_protocol=record.wire_protocol,
        enabled=record.enabled,
        display_name=record.display_name,
        byok_connection_id=connection.id if connection else record.byok_connection_id,
        byok_saved_preset=record.byok_saved_preset,
        reasoning_effort=record.reasoning_effort,
        max_concurrent=max(1, record.max_concurrent),
        rpm=max(0, record.rpm),
    )


def upsert_provider_config(
    owner_id: str,
    config: ProviderConfig,
    *,
    master_key: str,
) -> ProviderConfigRecord:
    now = time.time()
    endpoint_identity, wire_protocol = _route_identity(config)
    with session_scope() as session:
        custom = is_user_defined_provider_endpoint(config.provider_type, config.base_url, wire_protocol)
        if custom:
            lock_provider_owner(session, owner_id)
        record = session.scalar(select(ProviderConfigRecord).where(
            ProviderConfigRecord.owner_id == owner_id,
            ProviderConfigRecord.provider_type == config.provider_type,
            ProviderConfigRecord.wire_protocol == wire_protocol,
            ProviderConfigRecord.endpoint_identity == endpoint_identity,
            ProviderConfigRecord.model == config.model,
            ProviderConfigRecord.byok_connection_id.is_(None),
        ))
        if record is None:
            if custom:
                require_custom_provider_slot(session, owner_id)
            record = ProviderConfigRecord(
                id=uuid.uuid4().hex,
                owner_id=owner_id,
                provider_type=config.provider_type,
                wire_protocol=wire_protocol,
                endpoint_identity=endpoint_identity,
                model=config.model,
                created_at=now,
            )
            session.add(record)
        encrypted = encrypt_secret(
            config.api_key,
            master_key=master_key,
            associated_data=_associated_data(owner_id, record.id),
        )
        record.base_url = config.base_url
        record.endpoint_identity = endpoint_identity
        record.wire_protocol = wire_protocol
        record.display_name = config.display_name
        record.encrypted_api_key = encrypted.ciphertext
        record.nonce = encrypted.nonce
        record.key_version = encrypted.key_version
        record.enabled = config.enabled
        record.max_concurrent = max(1, config.max_concurrent)
        record.rpm = max(0, config.rpm)
        record.verification_status = "unverified"
        record.last_checked_at = None
        record.verification_error_code = None
        record.image_capability_status = "unverified"
        record.image_checked_at = record.image_reason = None
        record.updated_at = now
        session.flush()
        if record.enabled:
            _set_first_default_if_missing(session, owner_id)
        return record


def _with_connection(owner_id: str):
    return select(ProviderConfigRecord, ByokConnectionRecord, ByokModelLimit).outerjoin(
        ByokConnectionRecord, (ByokConnectionRecord.owner_id == ProviderConfigRecord.owner_id)
        & ((ByokConnectionRecord.id == ProviderConfigRecord.byok_connection_id)
           | (ByokConnectionRecord.credential_provider_id == ProviderConfigRecord.id)),
    ).outerjoin(ByokModelLimit, (ByokModelLimit.connection_id == ByokConnectionRecord.id)
                & (ByokModelLimit.model == ProviderConfigRecord.model)
                & (ByokModelLimit.owner_id == ProviderConfigRecord.owner_id)
    ).where(ProviderConfigRecord.owner_id == owner_id)


def _stored(record: ProviderConfigRecord, connection: ByokConnectionRecord | None,
            limits: ByokModelLimit | None, master_key: str) -> StoredProviderConfig:
    from backend.db.byok_repository import model_selection_error
    try:
        api_key = _credential(record, master_key, connection)
    except (ValueError, LookupError):
        # Keep the saved identity available for replacement. Never build a
        # provider or persist a failed probe for an unreadable credential.
        return StoredProviderConfig(
            id=record.id, config=_to_config(record, "", connection),
            updated_at=record.updated_at, selection_error="provider_credentials_unavailable",
        )
    config = _to_config(record, api_key, connection)
    if limits:
        config.rpm = limits.rpm
        config.concurrency_limit = limits.concurrency_limit
    if connection is not None:
        selection_error = model_selection_error(connection, record.model, record.reasoning_effort,
                                                bound=record.byok_catalog_entry)
    else:
        selection_error = legacy_model_error(config.provider_type, config.model, config.base_url, config.wire_protocol)
    return StoredProviderConfig(
        id=record.id,
        config=config,
        verification_status=record.verification_status,
        last_checked_at=record.last_checked_at,
        verification_error_code=record.verification_error_code,
        updated_at=record.updated_at,
        adaptive_limits=limits.adaptive_limits if limits else record.adaptive_limits,
        model_limit_id=limits.id if limits else None,
        model_limit_updated_at=limits.updated_at if limits else None,
        selection_error=selection_error,
        image_passed_at=record.image_checked_at if record.image_capability_status == "passed" else None,
    )


def list_provider_configs(owner_id: str, *, master_key: str) -> list[StoredProviderConfig]:
    with session_scope() as session:
        rows = session.execute(_with_connection(owner_id).order_by(ProviderConfigRecord.created_at)).all()
    configs = [_stored(*row, master_key) for row in rows]
    if configs and all(item.selection_error == "provider_credentials_unavailable" for item in configs):
        raise ValueError("Saved provider credentials cannot be loaded.")
    return configs


def has_provider_configs(owner_id: str) -> bool:
    """Check owner-scoped record existence without decrypting credentials."""
    with session_scope() as session:
        record_id = session.scalar(
            select(ProviderConfigRecord.id)
            .where(ProviderConfigRecord.owner_id == owner_id)
            .limit(1)
        )
    return record_id is not None


def get_provider_config(owner_id: str, provider_id: str, *, master_key: str) -> StoredProviderConfig | None:
    with session_scope() as session:
        row = session.execute(_with_connection(owner_id).where(ProviderConfigRecord.id == provider_id)).one_or_none()
    return _stored(*row, master_key) if row else None


def update_provider_config(
    owner_id: str,
    provider_id: str,
    config: ProviderConfig,
    *,
    master_key: str,
) -> StoredProviderConfig | None:
    """Replace one owner-scoped record while preserving its stable id.

    Callers that want to keep an omitted API key first load the existing
    encrypted record and pass the recovered key in ``config``. The plaintext is
    never written to logs or returned by public API serializers.
    """
    now = time.time()
    endpoint_identity, wire_protocol = _route_identity(config)
    with session_scope() as session:
        custom = is_user_defined_provider_endpoint(config.provider_type, config.base_url, wire_protocol)
        if custom:
            lock_provider_owner(session, owner_id)
        record = session.scalar(select(ProviderConfigRecord).where(
            ProviderConfigRecord.id == provider_id,
            ProviderConfigRecord.owner_id == owner_id,
            ProviderConfigRecord.byok_connection_id.is_(None),
        ))
        if record is None:
            return None
        if custom and not is_user_defined_provider_endpoint(record.provider_type, record.base_url, record.wire_protocol):
            require_custom_provider_slot(session, owner_id)
        encrypted = encrypt_secret(
            config.api_key,
            master_key=master_key,
            associated_data=_associated_data(owner_id, record.id),
        )
        record.provider_type = config.provider_type
        record.model = config.model
        record.base_url = config.base_url
        record.endpoint_identity = endpoint_identity
        record.wire_protocol = wire_protocol
        record.display_name = config.display_name
        record.encrypted_api_key = encrypted.ciphertext
        record.nonce = encrypted.nonce
        record.key_version = encrypted.key_version
        record.enabled = config.enabled
        record.max_concurrent = max(1, config.max_concurrent)
        record.rpm = max(0, config.rpm)
        record.verification_status = "unverified"
        record.last_checked_at = None
        record.verification_error_code = None
        record.image_capability_status = "unverified"
        record.image_checked_at = record.image_reason = None
        record.updated_at = now
        session.flush()
        return StoredProviderConfig(
            id=record.id,
            config=config.model_copy(deep=True),
            verification_status=record.verification_status,
            last_checked_at=record.last_checked_at,
            verification_error_code=record.verification_error_code,
            updated_at=record.updated_at,
            adaptive_limits=record.adaptive_limits,
        )


def set_provider_verification(
    owner_id: str,
    provider_id: str,
    *,
    verification_status: str,
    checked_at: float,
    error_code: str | None = None,
    expected_updated_at: float | None = None,
    previous_checked_at: float | None = None,
) -> bool:
    # Atomic configuration CAS; verification itself is not a configuration edit.
    with session_scope() as session:
        conditions = [ProviderConfigRecord.id == provider_id, ProviderConfigRecord.owner_id == owner_id]
        if expected_updated_at is not None:
            conditions.append(ProviderConfigRecord.updated_at == expected_updated_at)
            # Order concurrent probes by request start. A previously observed
            # timestamp (including a skewed clock) never blocks a new check.
            last = ProviderConfigRecord.last_checked_at
            conditions.append((last == previous_checked_at) | (last < checked_at))
        result = session.execute(update(ProviderConfigRecord).where(*conditions).values(
            verification_status=verification_status, last_checked_at=checked_at,
            verification_error_code=error_code, updated_at=ProviderConfigRecord.updated_at,
        ))
        return result.rowcount == 1


def record_image_pass(owner_id: str, provider_id: str, expected_updated_at: float, checked_at: float) -> bool:
    # A probe is display history, not an edit to the route or its scheduling revision.
    with session_scope() as session:
        result = session.execute(update(ProviderConfigRecord).where(
            ProviderConfigRecord.id == provider_id,
            ProviderConfigRecord.owner_id == owner_id,
            ProviderConfigRecord.updated_at == expected_updated_at,
        ).values(image_capability_status="passed", image_checked_at=checked_at,
                 image_reason="image_probe_answer_correct", updated_at=ProviderConfigRecord.updated_at))
        return result.rowcount == 1


def provider_revision_matches(owner_id: str, provider_id: str, expected_updated_at: float) -> bool:
    with session_scope() as session:
        return session.scalar(select(ProviderConfigRecord.id).where(
            ProviderConfigRecord.id == provider_id,
            ProviderConfigRecord.owner_id == owner_id,
            ProviderConfigRecord.updated_at == expected_updated_at,
        )) is not None


def set_provider_enabled(owner_id: str, provider_id: str, enabled: bool) -> bool:
    with session_scope() as session:
        record = session.scalar(select(ProviderConfigRecord).where(
            ProviderConfigRecord.id == provider_id,
            ProviderConfigRecord.owner_id == owner_id,
        ))
        if record is None:
            return False
        if not enabled:
            _prepare_default_for_removal(
                session,
                owner_id=owner_id,
                provider_id=provider_id,
            )
        record.enabled = enabled
        record.updated_at = time.time()
        session.flush()
        if enabled:
            _set_first_default_if_missing(session, owner_id)
        return True


def delete_provider_config(owner_id: str, provider_id: str) -> bool:
    with session_scope() as session:
        record = session.scalar(select(ProviderConfigRecord).where(
            ProviderConfigRecord.id == provider_id,
            ProviderConfigRecord.owner_id == owner_id,
        ))
        if record is None:
            return False
        _prepare_default_for_removal(
            session,
            owner_id=owner_id,
            provider_id=provider_id,
        )
        has_key = session.scalar(select(ByokConnectionRecord.id).where(
            ByokConnectionRecord.owner_id == owner_id, ByokConnectionRecord.credential_provider_id == provider_id))
        if has_key:
            # Removing the original preset must not delete its key or break sibling models.
            record.byok_saved_preset = False
            record.enabled = False
        else:
            session.delete(record)
        return True


def record_adaptive_limits(owner_id: str, provider_id: str, profile: dict, *,
                           expected_updated_at: float, model_limit: bool = False) -> bool:
    """Owner/configuration CAS: old work cannot overwrite an edited BYOK.

    A learning update is not a user configuration edit and must not invalidate
    workflow fingerprints, credential verification, or another learning write.
    """
    from backend.llm.adaptive_admission import valid_profile
    profile = valid_profile(profile)
    if profile is None or profile["config_version"] != expected_updated_at or profile["generation"] < 1:
        return False
    table = ByokModelLimit if model_limit else ProviderConfigRecord
    with session_scope() as session:
        result = session.execute(update(table).where(
            table.id == provider_id,
            table.owner_id == owner_id,
            table.updated_at == expected_updated_at,
            # Both faster and slower validated estimates may be saved, but
            # an old worker cannot overwrite a newer learning generation.
            func.coalesce(table.adaptive_limits["generation"].as_integer(), 0)
                == profile["generation"] - 1,
        ).values(adaptive_limits=profile, updated_at=table.updated_at))
        return result.rowcount == 1


def record_shared_adaptive_limits(fingerprint: str, profile: dict) -> bool:
    """Insert the first estimate or advance the stored generation exactly once."""
    from backend.llm.adaptive_admission import valid_profile
    profile = valid_profile(profile)
    if profile is None or profile["config_version"] != 0 or profile["generation"] < 1:
        return False
    with session_scope() as session:
        if profile["generation"] == 1:
            session.add(SharedProviderAdmissionRecord(fingerprint=fingerprint, adaptive_limits=profile))
            try:
                session.flush()
            except IntegrityError:
                session.rollback()
                if session.get(SharedProviderAdmissionRecord, fingerprint) is None:
                    raise
                return False
            return True
        result = session.execute(update(SharedProviderAdmissionRecord).where(
            SharedProviderAdmissionRecord.fingerprint == fingerprint,
            SharedProviderAdmissionRecord.adaptive_limits["generation"].as_integer() == profile["generation"] - 1,
        ).values(adaptive_limits=profile))
        return result.rowcount == 1


def load_adaptive_states(sources: dict[str, tuple[str | None, str]]) -> dict[str, dict]:
    """Batch-read admission metadata. A None owner denotes a platform quota group."""
    if not sources:
        return {}
    shared = {identity: key for identity, (owner, key) in sources.items() if owner is None}
    owned = {identity: source for identity, source in sources.items() if source[0] is not None}
    states = {}
    with session_scope() as session:
        if shared:
            profiles = dict(session.execute(select(
                SharedProviderAdmissionRecord.fingerprint, SharedProviderAdmissionRecord.adaptive_limits,
            ).where(SharedProviderAdmissionRecord.fingerprint.in_(set(shared.values())))).all())
            # An absent platform row is a cold start, not a deleted BYOK.
            states.update({identity: {"revision": 0.0, "enabled": True, "profile": profiles.get(key)}
                           for identity, key in shared.items()})
        if owned:
            rows = session.execute(select(
                ProviderConfigRecord.id, ProviderConfigRecord.owner_id,
                ProviderConfigRecord.updated_at, ProviderConfigRecord.enabled, ProviderConfigRecord.adaptive_limits,
            ).where(ProviderConfigRecord.id.in_({key for _, key in owned.values()}))).all()
            limit_ids = {key.removeprefix("model:") for _, key in owned.values() if key.startswith("model:")}
            limits = session.execute(select(
                ByokModelLimit.id, ByokModelLimit.owner_id, ByokModelLimit.updated_at,
                literal(True).label("enabled"), ByokModelLimit.adaptive_limits,
            ).where(ByokModelLimit.id.in_(limit_ids))).all() if limit_ids else []
            records = {(row.owner_id, row.id): row for row in rows}
            records.update({(row.owner_id, f"model:{row.id}"): row for row in limits})
            states.update({identity: {"revision": row.updated_at, "enabled": row.enabled, "profile": row.adaptive_limits}
                           for identity, source in owned.items() if (row := records.get(source)) is not None})
    return states
