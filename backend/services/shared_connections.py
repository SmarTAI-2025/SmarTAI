"""Published models and contract prices for immutable platform connections."""
from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
import json

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select

from backend.config import settings
from backend.db import byok_repository
from backend.db.session import session_scope
from backend.db.shared_key_models import SharedConnection, SharedKeyPool, SharedModel
from backend.llm.endpoint_policy import is_user_defined_provider_endpoint
from backend.models import ProviderConfig


class ModelTariff(BaseModel):
    """USD nanodollars per token, fixed across this deployment's context range."""
    model_config = ConfigDict(extra="forbid", strict=True)
    served_model: str | None = Field(default=None, min_length=1, max_length=200)
    input_rate: int = Field(ge=0, le=10_000_000)
    cached_rate: int = Field(ge=0, le=10_000_000)
    write_rate: int = Field(ge=0, le=10_000_000)
    output_rate: int = Field(ge=0, le=10_000_000)
    # An upstream-enforced bound permits reservation before token counts exist.
    max_input: int = Field(ge=1, le=10_000_000)
    max_output: int = Field(ge=16, le=32768)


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


def minimum_charge(tariff):
    input_rate = max(tariff[k] for k in ("input_rate", "cached_rate", "write_rate"))
    return tariff["max_input"] * input_rate + 16 * tariff["output_rate"]


def active_offers(session, *, remaining=None, include_pending=False):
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
        if not usable(key) or key.upstream_exhausted or (key.ciphertext and not settings.provider_encryption_key):
            continue
        balance = available(key)
        if balance is not None:
            balance += pending.get(key.id, 0)
        for identity, enabled in (key.offers or {}).items():
            if not enabled or identity not in models:
                continue
            model, connection = models[identity]
            if connection.id != key.connection_id or byok_repository.model_selection_error(
                    catalog_for(key, connection), model.model, model.reasoning_effort):
                continue
            minimum = minimum_charge(model.tariff)
            if balance is not None and (balance <= 0 or balance < minimum):
                continue
            result.append((key, model, connection))
        if result and pool.mode == "sequential":
            break
    return [(k, m, c) for k, m, c in result if remaining is None or
            (remaining > 0 and remaining >= minimum_charge(m.tariff))]


def published_configs(owner=None):
    from backend.services.shared_weekly_budget import current_remaining
    with session_scope() as session:
        remaining = current_remaining(session, owner) if owner else None
        offers = active_offers(session, remaining=remaining)
        generations = defaultdict(list)
        from backend.services.shared_keys import environment_key
        for key, model, _ in offers:
            generations[model.id].append((key.id, key.ciphertext or environment_key()))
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
                api_key="managed-route-" + model.id, shared_evidence_revision=fingerprint, display_name=model.public_name)
        return list(configs.values())
