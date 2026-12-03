"""Selection across API processes. The pool row serializes selection and reservations."""
from dataclasses import dataclass, field
from hashlib import sha256
from math import ceil

from sqlalchemy import func, select, text

from backend.config import settings
from backend.db.model_quota_models import SharedModelChargeRecord as Charge
from backend.db.session import session_scope
from backend.db.shared_key_models import ClosedAccountKeyHold, SharedConnection, SharedKey, SharedKeyPool, SharedModel
from backend.security.secrets import EncryptedSecret, decrypt_secret
from backend.services.model_quota import ModelQuotaError

POOL_ID = "platform"
NANO_PER_CENT = 10_000_000


def inventory(session):
    return list(session.scalars(select(SharedKey).where(SharedKey.connection_id.is_not(None)).order_by(SharedKey.position, SharedKey.id)))


def available(row):
    if row.limit_cents is None:
        return None
    return row.limit_cents * NANO_PER_CENT - row.spent_nano_usd - row.held_nano_usd


def usable(row):
    return row.enabled and row.connection_id is not None and row.ciphertext is not None


def credential(row):
    if not row.connection_id or not row.ciphertext:
        raise ModelQuotaError("shared_pool_billing_unavailable")
    try:
        return decrypt_secret(EncryptedSecret(row.ciphertext, row.nonce),
                              master_key=settings.provider_encryption_key, associated_data=f"shared-key/{row.id}")
    except ValueError:
        raise ModelQuotaError("shared_pool_billing_unavailable") from None


@dataclass(frozen=True)
class KeyRoute:
    id: str
    version: int
    secret: str = field(repr=False)
    tariff: dict
    model_id: str


class RouteChanged(Exception):
    """Reselect before generation, with the exact minimum once inputs are counted."""
    def __init__(self, minimum=1):
        self.minimum = minimum


def select_route(minimum=1, *, config, rejected_ids=frozenset()):
    with session_scope() as session:
        if session.bind.dialect.name == "sqlite":
            session.execute(text("BEGIN IMMEDIATE"))
        pool = session.get(SharedKeyPool, POOL_ID, with_for_update=True)
        from backend.services.shared_connections import active_offers, allowed
        if not pool or not config.shared_model_id:
            raise ModelQuotaError("shared_pool_billing_unavailable")
        model = session.get(SharedModel, config.shared_model_id)
        connection = session.get(SharedConnection, model.connection_id) if model else None
        if (not connection or not allowed(connection) or
                (model.model, model.reasoning_effort, connection.provider_type, connection.base_url, connection.wire_protocol)
                != (config.model, config.reasoning_effort, config.provider_type, config.base_url, config.wire_protocol)):
            raise ModelQuotaError("shared_pool_billing_unavailable")
        tariff, rotation = model.tariff, connection
        configured = [k for k, m, _ in active_offers(session, minimum=minimum) if m.id == model.id]
        if not configured and any(m.id == model.id for _, m, _ in active_offers(session, include_pending=True, minimum=minimum)):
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
            return KeyRoute(row.id, pool.version, credential(row), tariff, model.id)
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


def minimum_reservation(input_hold, output_rate, maximum):
    return 1 if input_hold is None else max(1, ceil(input_hold + min(16, maximum) * output_rate))


def reserve_key(session, route, input_hold, output_rate, maximum, owner_remaining):
    pool = session.get(SharedKeyPool, POOL_ID, with_for_update=True)
    if route is None or pool is None or pool.version != route.version:
        raise RouteChanged()
    from backend.services.shared_connections import active_offers
    minimum = minimum_reservation(input_hold, output_rate, maximum)
    if not any(k.id == route.id and m.id == route.model_id and m.tariff == route.tariff
               for k, m, _ in active_offers(session, minimum=minimum)):
        raise RouteChanged(minimum)
    row = session.get(SharedKey, route.id)
    if row is None or not usable(row) or row.upstream_exhausted:
        raise RouteChanged()
    balance = available(row)
    available_funds = owner_remaining if balance is None else min(owner_remaining, balance)
    if input_hold is None:
        # Without a free count, admit on a positive balance. Reserve the
        # affordable output provision; the actual bill can exceed this hold.
        if available_funds <= 0:
            raise RouteChanged()
        hold = min(available_funds, max(1, ceil(maximum * output_rate)))
    else:
        minimum_output = min(16, maximum)
        maximum = bounded_output(maximum, available_funds - input_hold, output_rate)
        if maximum < minimum_output:
            raise RouteChanged(minimum)
        hold = ceil(input_hold + maximum * output_rate)
    row.held_nano_usd += hold
    return maximum, hold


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
