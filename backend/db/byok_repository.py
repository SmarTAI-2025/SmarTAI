"""Persist BYOK connections and reuse their credential across model selections."""
from __future__ import annotations

import json
import time
import uuid

from sqlalchemy import select, update

from backend.db.models import ByokConnectionRecord, ByokModelLimit, ProviderConfigRecord
from backend.db.provider_repository import _prepare_default_for_removal, lock_provider_owner, require_custom_provider_slot
from backend.db.session import session_scope
from backend.llm.concurrency import initial_concurrency
from backend.llm.endpoint_policy import is_user_defined_provider_endpoint
from backend.llm.model_discovery import MAX_CATALOG_MODELS, ModelCatalog, current_model_efforts, unavailable_official_model
from backend.llm.official_reasoning import OFFICIAL_MODEL_EFFORTS
from backend.security.secrets import EncryptedSecret, decrypt_secret, encrypt_secret


def _credential_context(record: ByokConnectionRecord) -> str:
    return f"byok-connection:{record.owner_id}:{record.id}"


def connection_key(record: ByokConnectionRecord, master_key: str) -> str:
    if record.credential_provider_id:
        with session_scope() as session:
            source = _credential_source(session, record)
            return decrypt_secret(EncryptedSecret(source.encrypted_api_key, source.nonce, source.key_version),
                                  master_key=master_key, associated_data=f"provider-config:{record.owner_id}:{source.id}")
    return decrypt_secret(
        EncryptedSecret(record.encrypted_api_key, record.nonce, record.key_version),
        master_key=master_key, associated_data=_credential_context(record),
    )


def _credential_source(session, record):
    source = session.scalar(select(ProviderConfigRecord).where(ProviderConfigRecord.id == record.credential_provider_id,
                            ProviderConfigRecord.owner_id == record.owner_id, ProviderConfigRecord.byok_connection_id.is_(None)))
    if source is None:
        raise LookupError("byok_connection_not_found")
    return source


def _route_filter(record):
    children = ProviderConfigRecord.byok_connection_id == record.id
    return children | (ProviderConfigRecord.id == record.credential_provider_id) if record.credential_provider_id else children


def _replace_key(record: ByokConnectionRecord, api_key: str, master_key: str) -> None:
    key = encrypt_secret(api_key, master_key=master_key, associated_data=_credential_context(record))
    record.encrypted_api_key = key.ciphertext
    record.nonce = key.nonce
    record.key_version = key.key_version


def _query(owner_id: str):
    return select(ByokConnectionRecord).where(ByokConnectionRecord.owner_id == owner_id)


def _locked_connection(session, owner_id: str, connection_id: str, *, revision: float | None = None):
    where = [ByokConnectionRecord.owner_id == owner_id, ByokConnectionRecord.id == connection_id]
    if revision is not None:
        where.append(ByokConnectionRecord.updated_at == revision)
    if session.get_bind().dialect.name == "sqlite":
        # SQLite has no SELECT FOR UPDATE. Acquire its write lock before
        # reading the credential/catalog used to materialize or edit a route.
        matched = session.execute(update(ByokConnectionRecord).where(*where).values(
            updated_at=ByokConnectionRecord.updated_at,
        ))
        if matched.rowcount != 1:
            return None
    return session.scalar(select(ByokConnectionRecord).where(*where).with_for_update())


def list_connections(owner_id: str) -> list[ByokConnectionRecord]:
    with session_scope() as session:
        return list(session.scalars(_query(owner_id).order_by(ByokConnectionRecord.created_at, ByokConnectionRecord.id)))


def get_connection(owner_id: str, connection_id: str) -> ByokConnectionRecord | None:
    with session_scope() as session:
        return session.scalar(_query(owner_id).where(ByokConnectionRecord.id == connection_id))


def create_connection(owner_id: str, *, provider_type: str, base_url: str | None,
                      endpoint_identity: str, protocol: str, display_name: str | None,
                      rpm: int, api_key: str, master_key: str, catalog: ModelCatalog) -> ByokConnectionRecord:
    record = ByokConnectionRecord(
        id=uuid.uuid4().hex, owner_id=owner_id, provider_type=provider_type,
        base_url=base_url, endpoint_identity=endpoint_identity, wire_protocol=protocol,
        display_name=display_name, rpm=rpm, models=list(catalog.entries().values()), catalog_status=catalog.status,
    )
    _replace_key(record, api_key, master_key)
    with session_scope() as session:
        if is_user_defined_provider_endpoint(provider_type, base_url, protocol):
            lock_provider_owner(session, owner_id)
            require_custom_provider_slot(session, owner_id)
        session.add(record)
    return record


def _apply_catalog(session, record, catalog: ModelCatalog, *, rotated: bool) -> None:
    previous = {} if rotated else {entry["id"]: entry for entry in record.models}
    current = catalog.entries()
    complete = catalog.status in {"ready", "empty"}
    # A complete response also decides the status of previously manual routes.
    # A failed first refresh after upgrading can still use the old ready snapshot.
    def evidence(model, bound):
        if model in current:
            return current[model]
        if complete:
            return {"id": model, "unavailable": True}
        if rotated:
            return None
        if known := previous.get(model) or bound:
            return known
        if record.catalog_status == "ready":
            return {"id": model, "unavailable": True}
        return None

    if not rotated and not complete and not current and record.catalog_status != "ready":
        record.catalog_status = catalog.status
        return

    pinned = {}
    table = ProviderConfigRecord
    routes = select(table.id, table.model, table.byok_catalog_entry, table.updated_at).where(
        _route_filter(record), table.owner_id == record.owner_id,
    ).order_by(table.id).execution_options(yield_per=128)
    for batch in session.execute(routes).partitions(128):
        changes = []
        for route in batch:
            entry = evidence(route.model, route.byok_catalog_entry)
            if entry != route.byok_catalog_entry:
                changes.append({"id": route.id, "byok_catalog_entry": entry, "updated_at": route.updated_at})
            if entry and len(pinned) < MAX_CATALOG_MODELS:
                pinned[route.model] = entry
        if changes:
            session.bulk_update_mappings(table, changes)

    # Current answers override old ones. Keep one bounded selector cache; a
    # bound route's own evidence survives eviction from a large partial catalog.
    prior = {model: evidence(model, entry) for model, entry in previous.items()}
    candidates = {**prior, **pinned, **current}
    static = OFFICIAL_MODEL_EFFORTS.get(record.provider_type, {}) if _official(record) else {}
    priority = dict.fromkeys([*catalog.excluded_ids, *(current if complete else static), *current, *pinned, *prior])
    record.models = [candidates[model] for model in priority if model in candidates][:MAX_CATALOG_MODELS]
    record.catalog_status = catalog.status


def update_connection(previous: ByokConnectionRecord, *, api_key: str | None, master_key: str,
                      display_name: str | None, rpm: int, catalog: ModelCatalog) -> ByokConnectionRecord | None:
    """Commit a directory refresh only if the credential still matches."""
    with session_scope() as session:
        record = _locked_connection(session, previous.owner_id, previous.id, revision=previous.updated_at)
        if record is None or record.catalog_revision != previous.catalog_revision:
            return None
        record.catalog_revision += 1
        if api_key is not None:
            if record.credential_provider_id:
                source = _credential_source(session, record)
                rotated = encrypt_secret(api_key, master_key=master_key, associated_data=f"provider-config:{record.owner_id}:{source.id}")
                source.encrypted_api_key, source.nonce, source.key_version = rotated.ciphertext, rotated.nonce, rotated.key_version
            else:
                _replace_key(record, api_key, master_key)
            record.adaptive_limits = None
        _apply_catalog(session, record, catalog, rotated=api_key is not None)
        if api_key is not None or rpm != record.rpm or display_name != record.display_name:
            now = time.time()
            record.updated_at = now
            record.rpm = rpm
            record.display_name = display_name
            values = dict(updated_at=now)
            if api_key is not None:
                session.execute(update(ByokModelLimit).where(ByokModelLimit.connection_id == record.id)
                                .values(adaptive_limits=None, updated_at=now))
                values.update(
                    verification_status="unverified", last_checked_at=None, verification_error_code=None,
                    image_capability_status="unverified", image_checked_at=None, image_reason=None,
                )
            session.execute(update(ProviderConfigRecord).where(
                _route_filter(record),
                ProviderConfigRecord.owner_id == record.owner_id,
            ).values(**values))
        return record


def delete_connection(owner_id: str, connection_id: str) -> bool:
    with session_scope() as session:
        record = _locked_connection(session, owner_id, connection_id)
        if record is None:
            return False
        # Disable all variants before checking alternatives to this connection.
        routes = list(session.scalars(select(ProviderConfigRecord).where(
            ProviderConfigRecord.owner_id == owner_id, _route_filter(record),
        )))
        for route in routes:
            route.enabled = False
        session.flush()
        for route in routes:
            _prepare_default_for_removal(session, owner_id=owner_id, provider_id=route.id)
        if record.credential_provider_id:
            session.delete(_credential_source(session, record))
        session.delete(record)
        return True


def _official(record: ByokConnectionRecord) -> bool:
    return not is_user_defined_provider_endpoint(record.provider_type, record.base_url, record.wire_protocol)


def current_catalog(record: ByokConnectionRecord) -> list[dict]:
    official = _official(record)
    return [
        {"id": entry["id"], "reasoning_efforts": current_model_efforts(
            record.provider_type, entry["id"], entry["reasoning_efforts"], official=official,
        )}
        for entry in record.models
        if not entry.get("unavailable") and not (official and unavailable_official_model(record.provider_type, entry["id"]))
    ]


def model_selection_error(record: ByokConnectionRecord, model: str, effort: str | None, *,
                          bound: dict | None = None) -> str | None:
    official = _official(record)
    if official and unavailable_official_model(record.provider_type, model):
        return "byok_model_not_listed"
    match = next((entry for entry in record.models if entry["id"] == model), bound)
    if (match and match.get("unavailable")) or (match is None and record.catalog_status == "ready"):
        return "byok_model_not_listed"
    if effort is None:
        return None
    if match is not None:
        levels = current_model_efforts(record.provider_type, model, match["reasoning_efforts"], official=official)
    else:
        levels = OFFICIAL_MODEL_EFFORTS.get(record.provider_type, {}).get(model, ()) if official else ()
    return None if effort in levels else "byok_effort_unsupported"


def bind_model(owner_id: str, connection_id: str, model: str, effort: str | None, *,
               save_preset: bool = False, name: str | None = None, rpm: int | None = None,
               concurrency_limit: int | None = None) -> str:
    """Validate a choice and materialize exactly one stable provider ID."""
    provider_id = uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(
        ["smartai:byok", owner_id, connection_id, model, effort], ensure_ascii=False,
    )).hex
    with session_scope() as session:
        record = _locked_connection(session, owner_id, connection_id)
        if record is None:
            raise LookupError("byok_connection_not_found")
        previous = session.scalar(select(ProviderConfigRecord).where(
            _route_filter(record), ProviderConfigRecord.model == model,
        ).limit(1))
        bound = previous.byok_catalog_entry if previous else None
        error = model_selection_error(record, model, effort, bound=bound)
        if error:
            raise ValueError(error)
        limits = session.scalar(select(ByokModelLimit).where(ByokModelLimit.connection_id == record.id,
                                                             ByokModelLimit.model == model))
        if limits is None:
            limits = ByokModelLimit(id=uuid.uuid4().hex, owner_id=owner_id, connection_id=record.id,
                                    model=model, rpm=rpm or 0, concurrency_limit=concurrency_limit or 0)
            session.add(limits)
        elif save_preset and ((rpm is not None and rpm != limits.rpm)
                              or (concurrency_limit is not None and concurrency_limit != limits.concurrency_limit)):
            if rpm is not None:
                limits.rpm = rpm
            if concurrency_limit is not None:
                limits.concurrency_limit = concurrency_limit
            limits.adaptive_limits, limits.updated_at = None, time.time()
            session.execute(update(ProviderConfigRecord).where(_route_filter(record), ProviderConfigRecord.owner_id == owner_id,
                            ProviderConfigRecord.model == model).values(rpm=limits.rpm, max_concurrent=initial_concurrency(limits.rpm),
                                                                        updated_at=limits.updated_at))
        existing = session.scalar(select(ProviderConfigRecord).where(
            ProviderConfigRecord.owner_id == owner_id, _route_filter(record),
            ProviderConfigRecord.model == model, ProviderConfigRecord.reasoning_effort == effort,
        ))
        if existing is not None:
            if not existing.enabled:
                if save_preset and not existing.byok_saved_preset and existing.id == record.credential_provider_id:
                    existing.enabled = True
                elif not (save_preset and existing.byok_saved_preset):
                    raise ValueError("byok_model_disabled")
            if save_preset:
                existing.byok_saved_preset = True
                if name is not None:
                    existing.display_name = name.strip() or None
            return existing.id
        else:
            route = ProviderConfigRecord(
                id=provider_id, owner_id=owner_id, byok_connection_id=record.id,
                provider_type=record.provider_type, model=model, base_url=record.base_url,
                endpoint_identity=record.endpoint_identity, wire_protocol=record.wire_protocol,
                reasoning_effort=effort, route_variant=f"{record.id}:{effort or 'default'}",
                byok_saved_preset=save_preset, display_name=((name or "").strip() or None) if save_preset else None,
                byok_catalog_entry=next((entry for entry in record.models if entry["id"] == model), bound),
                max_concurrent=initial_concurrency(limits.rpm), rpm=limits.rpm,
            )
            session.add(route)
        return provider_id
