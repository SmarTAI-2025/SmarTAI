"""Published models and contract prices for immutable platform connections."""
from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
import json

from sqlalchemy import func, select

from backend.config import settings
from backend.db import byok_repository
from backend.db.session import session_scope
from backend.db.shared_key_models import SharedConnection, SharedKeyPool, SharedModel
from backend.llm.endpoint_policy import is_user_defined_provider_endpoint
from backend.models import ProviderConfig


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


def allowed(connection):
    return settings.custom_provider_endpoints_available or not is_user_defined_provider_endpoint(
        connection.provider_type, connection.base_url, connection.wire_protocol)


def active_offers(session, *, remaining=None, include_pending=False, minimum=1, rejected_ids=frozenset(),
                  retry_model_id=None):
    """Ordered eligible (key, model, destination) tuples for display and admission."""
    from backend.services.shared_keys import POOL_ID, available, inventory, usable
    pool = session.get(SharedKeyPool, POOL_ID)
    if not settings.shared_pool_enabled or not pool or settings.shared_pool_quota_mode != "weekly_usd":
        return []
    models = {m.id: (m, c) for m, c in session.execute(select(SharedModel, SharedConnection).join(SharedConnection))
              if allowed(c)}
    pending = {}
    if include_pending:
        from backend.db.model_quota_models import SharedModelChargeRecord as Charge
        pending = dict(session.execute(select(Charge.shared_key_id, func.sum(Charge.reserved_nano_usd))
                       .where(Charge.state == "reserved").group_by(Charge.shared_key_id)).all())
    result = []
    for key in inventory(session):
        if not usable(key) or key.id in rejected_ids or not settings.provider_encryption_key:
            continue
        balance = available(key)
        if balance is not None:
            balance += pending.get(key.id, 0)
        for identity, enabled in (key.offers or {}).items():
            if not enabled or identity not in models or (retry_model_id and identity != retry_model_id):
                continue
            model, connection = models[identity]
            if connection.id != key.connection_id or byok_repository.model_selection_error(
                    catalog_for(key, connection), model.model, model.reasoning_effort):
                continue
            if balance is not None and balance < minimum:
                continue
            result.append((key, model, connection))
        if result and pool.mode == "sequential":
            break
    return result if remaining is None or remaining > 0 else []


def published_configs(owner=None):
    from backend.services.shared_weekly_budget import current_remaining
    with session_scope() as session:
        remaining = current_remaining(session, owner) if owner else None
        from backend.services.shared_keys import POOL_ID
        pool = session.get(SharedKeyPool, POOL_ID)
        offers = active_offers(session, remaining=remaining)
        generations = defaultdict(list)
        for key, model, _ in offers:
            generations[model.id].append((key.id, key.ciphertext))
        configs = {}
        for _, model, connection in offers:
            if model.id in configs:
                continue
            # Verification binds to eligible credentials. Frozen jobs instead
            # bind to the immutable destination/model so ordinary rotation can continue.
            fingerprint = sha256(json.dumps([connection.id, model.id, sorted(generations[model.id])]).encode()).hexdigest()
            configs[model.id] = ProviderConfig(provider_type=connection.provider_type, base_url=connection.base_url,
                endpoint_identity=connection.endpoint_identity, wire_protocol=connection.wire_protocol,
                model=model.model, reasoning_effort=model.reasoning_effort, shared_model_id=model.id,
                api_key="managed-route-" + model.id, shared_evidence_revision=fingerprint, shared_pool_revision=pool.version, display_name=model.public_name)
        return list(configs.values())
