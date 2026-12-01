"""Selection across API processes. The pool row serializes selection and reservations."""
from dataclasses import dataclass, field
from hashlib import sha256
import json

from sqlalchemy import func, select, text

from backend.config import settings
from backend.db.model_quota_models import SharedModelChargeRecord as Charge
from backend.db.session import session_scope
from backend.db.shared_key_models import ClosedAccountKeyHold, SharedConnection, SharedKey, SharedKeyPool, SharedModel
from backend.security.secrets import EncryptedSecret, decrypt_secret
from backend.services.model_quota import ModelQuotaError

POOL_ID = "openai"
ENV_ID = "environment"
LEGACY_CONNECTION_ID = "legacy-official-openai"
NANO_PER_CENT = 10_000_000


def legacy_connection():
    from backend.llm.provider_catalog import catalog_entry
    official = catalog_entry("openai")
    return SharedConnection(id=LEGACY_CONNECTION_ID, label="OpenAI 官方（原共享池）", provider_type="openai",
                            endpoint_identity=official.default_base_url, wire_protocol=official.wire_protocol,
                            base_url=official.default_base_url, cursor=0)


def environment_key():
    key = settings.openai_api_key
    return key if key and key != "YOUR_API_KEY_HERE" else None


def inventory(session):
    return list(session.scalars(select(SharedKey).order_by(SharedKey.position, SharedKey.id)))


def available(row):
    if row.limit_cents is None:
        return None
    return row.limit_cents * NANO_PER_CENT - row.spent_nano_usd - row.held_nano_usd


def usable(row):
    return row.enabled and (row.ciphertext is not None or (row.id == ENV_ID and environment_key()))


def credential(row):
    if row.ciphertext is None and row.id == ENV_ID:
        return environment_key()
    try:
        return decrypt_secret(EncryptedSecret(row.ciphertext, row.nonce),
                              master_key=settings.provider_encryption_key, associated_data=f"shared-key/{row.id}")
    except ValueError:
        raise ModelQuotaError("shared_pool_billing_unavailable") from None


def pool_identity():
    """Registry snapshot for evidence and worker fingerprints; never used for transport."""
    with session_scope() as session:
        pool = session.get(SharedKeyPool, POOL_ID)
        if pool is None:
            return None
        rows = [row for row in inventory(session) if row.connection_id in (None, LEGACY_CONNECTION_ID) and usable(row)]
        if not rows or settings.shared_pool_quota_mode != "weekly_usd":
            return ""
        if len(rows) == 1 and rows[0].id == ENV_ID and rows[0].ciphertext is None:
            # Initial admin adoption can retain exactly the deployed credential.
            # Keep the existing evidence and queued jobs valid in that case.
            return environment_key()
        # Display labels, budget edits, ordering and rotation of the cursor do not
        # change the model configuration a teacher confirmed for a queued job.
        identities = sorted((row.id, row.ciphertext or environment_key()) for row in rows)
        return "managed-pool-" + sha256(json.dumps(identities).encode()).hexdigest()


@dataclass(frozen=True)
class KeyRoute:
    id: str
    version: int
    secret: str = field(repr=False)
    tariff: dict | None = None
    model_id: str | None = None


class RouteChanged(Exception):
    """Reselect before generation, with the exact minimum once inputs are counted."""
    def __init__(self, minimum=1):
        self.minimum = minimum


def select_route(minimum=1, *, rejected_ids=frozenset(), config=None):
    with session_scope() as session:
        if session.bind.dialect.name == "sqlite":
            session.execute(text("BEGIN IMMEDIATE"))
        pool = session.get(SharedKeyPool, POOL_ID, with_for_update=True)
        if pool is None:
            if config is not None:
                raise ModelQuotaError("shared_pool_billing_unavailable")
            return None
        connection_id, tariff, rotation = None, None, pool
        if config is not None:
            from backend.services.shared_connections import active_offers, allowed, minimum_charge
            model = session.get(SharedModel, config.shared_model_id)
            connection = session.get(SharedConnection, model.connection_id) if model else None
            if (not connection or not allowed(connection) or
                    (model.model, model.reasoning_effort, connection.provider_type, connection.base_url, connection.wire_protocol)
                    != (config.model, config.reasoning_effort, config.provider_type, config.base_url, config.wire_protocol)):
                raise ModelQuotaError("shared_pool_billing_unavailable")
            connection_id, tariff, rotation = connection.id, model.tariff, connection
            minimum = max(minimum, minimum_charge(tariff))
        configured = [row for row in inventory(session) if (row.connection_id == connection_id or (config is None and row.connection_id == LEGACY_CONNECTION_ID)) and usable(row)]
        if config is not None:
            configured = [k for k, m, _ in active_offers(session) if m.id == config.shared_model_id]
            if not configured and any(m.id == config.shared_model_id for _, m, _ in active_offers(session, include_pending=True)):
                raise ModelQuotaError("shared_pool_budget_pending")
        rows = [row for row in configured if not row.upstream_exhausted and row.id not in rejected_ids]
        if configured and not rows:
            raise ModelQuotaError("provider_quota_exceeded")
        if pool.mode == "round_robin" and rows:
            start = rotation.cursor % len(rows)
            rows = rows[start:] + rows[:start]
        for index, row in enumerate(rows):
            balance = available(row)
            if balance is not None and balance < minimum:
                continue
            if pool.mode == "round_robin":
                rotation.cursor = (rotation.cursor + index + 1) % len(rows)
            return KeyRoute(row.id, pool.version, credential(row), tariff, config.shared_model_id if config else None)
        # A concurrent generation may release unused funds. Unknown usage never
        # grants new capacity and must not make callers wait indefinitely.
        for row in rows:
            if row.held_nano_usd:
                inflight = session.scalar(select(func.sum(Charge.reserved_nano_usd)).where(
                    Charge.shared_key_id == row.id, Charge.state == "reserved")) or 0
                if available(row) + inflight >= minimum:
                    raise ModelQuotaError("shared_pool_budget_pending")
        raise ModelQuotaError("shared_pool_billing_unavailable")


def check_dispatch_route(route):
    # The per-credential scheduler can queue for minutes. Recheck eligibility
    # after all queue/authorization waits for both counting and generation.
    with session_scope() as session:
        pool = session.get(SharedKeyPool, POOL_ID)
        if route and route.model_id and (not settings.shared_pool_enabled or settings.shared_pool_quota_mode != "weekly_usd"):
            raise ModelQuotaError("shared_pool_disabled")
        if (pool.version if pool else None) != (route.version if route else None):
            raise RouteChanged()


def mark_upstream_exhausted(route):
    """A delayed rejection may suspend only the credential that actually sent it."""
    with session_scope() as session:
        if session.bind.dialect.name == "sqlite":
            session.execute(text("BEGIN IMMEDIATE"))
        pool = session.get(SharedKeyPool, POOL_ID, with_for_update=True)
        row = session.get(SharedKey, route.id)
        if (pool and row and pool.version == route.version and not row.upstream_exhausted
                and usable(row) and credential(row) == route.secret):
            row.upstream_exhausted = True
            pool.version += 1


def bounded_output(maximum, remaining, output_rate):
    if remaining < 0:
        return 0
    return min(maximum, remaining // output_rate) if output_rate else maximum


def reserve_key(session, route, input_hold, output_rate, maximum):
    pool = session.get(SharedKeyPool, POOL_ID, with_for_update=True)
    if pool is None and route is None:
        return maximum
    if route is None or pool is None or pool.version != route.version:
        raise RouteChanged()
    if route.model_id:
        from backend.services.shared_connections import active_offers
        if not any(k.id == route.id and m.id == route.model_id for k, m, _ in active_offers(session)):
            raise RouteChanged()
    row = session.get(SharedKey, route.id)
    if row is None or not usable(row) or row.upstream_exhausted:
        raise RouteChanged()
    balance = available(row)
    if balance is not None:
        maximum = bounded_output(maximum, balance - input_hold, output_rate)
    if maximum < 16:
        raise RouteChanged(input_hold + 16 * output_rate)
    row.held_nano_usd += input_hold + maximum * output_rate
    return maximum


def settle_key(session, charge):
    # Held balances survive account deletion. Deleted credentials cannot route again.
    if not charge.shared_key_id or charge.state not in {"released", "settled"}:
        return
    session.get(SharedKeyPool, POOL_ID, with_for_update=True)
    apply_key_cost(session, charge.shared_key_id, charge.reserved_nano_usd, charge.cost_nano_usd or 0)


def apply_key_cost(session, key_id, reserved, cost):
    """Apply one terminal settlement under the caller's pool lock."""
    row = session.get(SharedKey, key_id)
    if row:
        row.held_nano_usd -= reserved
        row.spent_nano_usd += cost


def closed_hold_id(owner, charge_id):
    # The random charge ID disappears with the personal ledger. A late caller
    # needs both original identities to redeem this one-time settlement.
    return sha256(f"{owner}\0{charge_id}".encode()).hexdigest()


def detach_unsettled_key_holds(session, owner):
    # Account closure already holds the user lock. Serialize key deletion in
    # the same owner -> pool order used for reservation and settlement.
    pool = session.get(SharedKeyPool, POOL_ID, with_for_update=True)
    if pool is None:
        return
    charges = select(Charge).join(SharedKey, Charge.shared_key_id == SharedKey.id).where(
        Charge.owner_id == owner, Charge.state.in_(("reserved", "unknown")))
    for charge in session.scalars(charges):
        session.add(ClosedAccountKeyHold(id=closed_hold_id(owner, charge.id), key_id=charge.shared_key_id,
                                         model=charge.model, tariff=charge.tariff, reserved_nano_usd=charge.reserved_nano_usd))
