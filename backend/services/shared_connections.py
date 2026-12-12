"""Eligible per-Key offers and the public models they serve."""
from dataclasses import dataclass
from hashlib import sha256
import json
from typing import get_args

from sqlalchemy import func, select

from backend.config import settings
from backend.db import byok_repository
from backend.db.session import session_scope
from backend.db.shared_key_models import SharedConnection, SharedKey, SharedKeyModelOffer, SharedKeyPool, SharedModel
from backend.llm.endpoint_policy import is_user_defined_provider_endpoint
from backend.models import ProviderConfig, ReasoningEffort
from backend.services.shared_keys import DEMO_POOL_ID, POOL_ID


@dataclass(frozen=True)
class KeyCatalog:
    provider_type: str
    base_url: str | None
    wire_protocol: str
    models: list
    catalog_status: str


def catalog_for(key, connection):
    return KeyCatalog(connection.provider_type, connection.base_url, connection.wire_protocol,
                      key.models or [], key.catalog_status or "unavailable")


def official_connection(connection):
    return not is_user_defined_provider_endpoint(
        connection.provider_type, connection.base_url, connection.wire_protocol)


def allowed(connection):
    return settings.custom_provider_endpoints_available or official_connection(connection)


def user_effort_allowed(offer, connection):
    return offer.allow_user_effort and official_connection(connection)


def active_offers(session, *, remaining=None, public_name=None, effort=None, legacy=False, include_pending=False,
                  minimums=None, rejected_ids=frozenset(), scope=POOL_ID, allow_inactive_demo=False):
    """Return eligible offers in Key priority order, without selecting a Key."""
    from backend.services.shared_keys import available, inventory, usable

    enabled = (settings.frontier_demo_enabled or allow_inactive_demo if scope == DEMO_POOL_ID else
               settings.shared_pool_enabled and settings.shared_pool_quota_mode == "weekly_usd")
    if not enabled or not settings.provider_encryption_key or (remaining is not None and remaining <= 0):
        return []
    pool = session.get(SharedKeyPool, scope)
    if not pool:
        return []
    connections = {conn.id: conn for conn in session.scalars(
        select(SharedConnection).where(SharedConnection.pool_id == scope)
    ) if allowed(conn)}
    offers_by_key = {}
    query = (select(SharedKeyModelOffer).join(SharedKey).join(SharedConnection)
             .where(SharedKeyModelOffer.enabled.is_(True), SharedConnection.pool_id == scope))
    if public_name is not None:
        query = query.where(SharedKeyModelOffer.public_name == public_name)
    for offer in session.scalars(query.order_by(SharedKeyModelOffer.id)):
        offers_by_key.setdefault(offer.key_id, []).append(offer)
    pending = {}
    if include_pending:
        from backend.db.model_quota_models import SharedModelChargeRecord as Charge
        pending = dict(session.execute(select(Charge.shared_key_id, func.sum(Charge.reserved_nano_usd))
                       .where(Charge.state == "reserved").group_by(Charge.shared_key_id)).all())
    result = []
    for key in inventory(session, scope):
        connection = connections.get(key.connection_id)
        if connection is None or not usable(key) or key.id in rejected_ids:
            continue
        balance = available(key)
        if balance is not None:
            balance += pending.get(key.id, 0)
        catalog = catalog_for(key, connection)
        for offer in offers_by_key.get(key.id, ()):
            minimum = (minimums or {}).get((pool.version, offer.id), 1)
            if balance is not None and balance < minimum:
                continue
            if effort is not None and not (
                user_effort_allowed(offer, connection) or (legacy and offer.reasoning_effort == effort)
            ):
                continue
            if not byok_repository.model_selection_error(catalog, offer.model, effort or offer.reasoning_effort):
                result.append((key, offer, connection))
    return result


def public_model_id(name, effort=None, *, scope=POOL_ID):
    value = json.dumps([name, effort] if scope == POOL_ID else [scope, name, effort], ensure_ascii=False)
    return "sg_" + sha256(value.encode()).hexdigest()[:24]


def prioritized_keys(pool, identity, key_ids):
    """Keep a model's custom order, appending new sources in default Key order."""
    preferred = (pool.model_key_orders or {}).get(identity, ())
    available = dict.fromkeys(key_ids)
    return [*[key for key in preferred if key in available], *[key for key in available if key not in preferred]]


def offer_efforts(key, offer, connection):
    if not user_effort_allowed(offer, connection):
        return []
    catalog = catalog_for(key, connection)
    return [effort for effort in get_args(ReasoningEffort)
            if not byok_repository.model_selection_error(catalog, offer.model, effort)]


def public_id_for_saved_selection(provider_id):
    """Project a legacy selection onto the current picker without rewriting history."""
    if provider_id and provider_id.startswith("sm_"):
        with session_scope() as session:
            model = session.get(SharedModel, provider_id)
            if model is not None:
                return public_model_id(model.public_name)
    return provider_id


def offer_config(model, connection, identity, effort=None, *, scope=POOL_ID):
    return ProviderConfig(provider_type=connection.provider_type, base_url=connection.base_url,
        endpoint_identity=connection.endpoint_identity, wire_protocol=connection.wire_protocol,
        model=model.model, reasoning_effort=effort, shared_model_id=identity,
        shared_model_group_id=public_model_id(model.public_name, scope=scope),
        api_key="managed-route-" + identity, display_name=model.public_name)


def published_configs(owner=None, *, include_legacy=False, scope=POOL_ID):
    from backend.services.shared_weekly_budget import current_remaining

    with session_scope() as session:
        remaining = current_remaining(session, owner) if owner else None
        pool = session.get(SharedKeyPool, scope)
        groups = {}
        for key, model, connection in active_offers(session, remaining=remaining, scope=scope):
            groups.setdefault((model.public_name, None), []).append((key, model, connection))
            for effort in offer_efforts(key, model, connection):
                groups.setdefault((model.public_name, effort), []).append((key, model, connection))
        configs = {}
        legacy = []
        for (name, effort), offers in groups.items():
            first_key = prioritized_keys(pool, public_model_id(name, scope=scope), (key.id for key, _, _ in offers))[0]
            _, model, connection = next(offer for offer in offers if offer[0].id == first_key)
            identity = public_model_id(name, effort, scope=scope)
            config = offer_config(model, connection, identity, effort, scope=scope)
            # Verification remains scoped to the currently eligible sources.
            generations = sorted((m.id, k.id, k.ciphertext) for k, m, _ in offers)
            config.shared_evidence_revision = sha256(json.dumps(generations).encode()).hexdigest()
            config.shared_pool_revision = pool.version
            configs[name, effort] = config
        if include_legacy and groups and scope == POOL_ID:
            # Keep previously saved IDs and identity fingerprints resolvable.
            # Legacy records supply no credential or price to dispatch.
            for model, connection in session.execute(select(SharedModel, SharedConnection).join(SharedConnection)):
                current = configs.get((model.public_name, None))
                if current is None or not allowed(connection):
                    continue
                config = offer_config(model, connection, model.id, model.reasoning_effort)
                config.shared_evidence_revision = current.shared_evidence_revision
                config.shared_pool_revision = pool.version
                legacy.append(config)
        return [*configs.values(), *legacy]
