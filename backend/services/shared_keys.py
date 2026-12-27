"""Selection across API processes. The pool row serializes selection and reservations."""
from dataclasses import dataclass, field
from hashlib import sha256

from sqlalchemy import delete, select, text, update

from backend.config import settings
from backend.db.model_quota_models import SharedModelChargeRecord as Charge
from backend.db.session import session_scope
from backend.db.shared_key_models import ClosedAccountKeyHold, SharedConnection, SharedKey, SharedKeyModelOffer, SharedKeyPool
from backend.llm.endpoint_policy import is_user_defined_provider_endpoint
from backend.models import ProviderConfig
from backend.security.secrets import EncryptedSecret, decrypt_secret
from backend.services.model_quota import ModelQuotaError

POOL_ID = "platform"
DEMO_POOL_ID = "demo"
DEMO_PRICE_VERSION = "demo-contract-v1"
NANO_PER_CENT = 10_000_000


def demo_pool_managed():
    with session_scope() as session:
        pool = session.get(SharedKeyPool, DEMO_POOL_ID)
        return bool(pool and pool.demo_managed)


def inventory(session, pool_id=POOL_ID):
    return list(session.scalars(
        select(SharedKey).join(SharedConnection).where(SharedConnection.pool_id == pool_id)
        .order_by(SharedKey.position, SharedKey.id)
    ))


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
    config: ProviderConfig = field(repr=False)
    avoid_route_wait: bool = False
    scope: str = POOL_ID


class RouteChanged(Exception):
    """Reselect before generation, with the exact minimum once inputs are counted."""
    def __init__(self, minimum=1):
        self.minimum = minimum


def select_route(*, config, minimums=None, rejected_ids=frozenset(), deferred=None, scope=POOL_ID):
    from backend.services.shared_connections import active_offers, offer_config, prioritized_keys, public_model_id

    with session_scope() as session:
        if session.bind.dialect.name == "sqlite":
            session.execute(text("BEGIN IMMEDIATE"))
        pool = session.get(SharedKeyPool, scope, with_for_update=True)
        if not pool or not config.shared_model_id or not config.display_name:
            raise ModelQuotaError("shared_pool_billing_unavailable")
        effort = config.reasoning_effort
        eligibility = dict(public_name=config.display_name, effort=effort, legacy=not config.shared_model_id.startswith("sg_"),
                           minimums=minimums, rejected_ids=rejected_ids, scope=scope)
        # One Key gets one position in the rotation even if it publishes
        # multiple upstream presets under the same name.
        from backend.services.collection_basis import locked_route, route_signature
        required = locked_route(session, config.shared_model_id)
        candidates = {}
        for key, offer, connection in active_offers(session, **eligibility):
            if required and route_signature(offer, connection, effort) != required:
                continue
            candidates.setdefault(key.id, (key, offer, connection))
        if not candidates:
            if any(not required or route_signature(offer, connection, effort) == required
                   for _, offer, connection in active_offers(session, include_pending=True, **eligibility)):
                raise ModelQuotaError("shared_pool_budget_pending")
            if rejected_ids:
                raise ModelQuotaError("provider_quota_exceeded")
            raise ModelQuotaError("shared_pool_billing_unavailable")
        deferred = deferred or {}
        identity = public_model_id(config.display_name, scope=scope)
        ordered_ids = prioritized_keys(pool, identity, candidates)
        ready_ids = [key_id for key_id in ordered_ids if key_id not in deferred]
        key_ids = ready_ids or [min(ordered_ids, key=deferred.__getitem__)]
        index = 0
        if pool.mode == "round_robin" and identity not in (pool.model_key_orders or {}):
            last_used = pool.last_used_keys or {}
            previous = last_used.get(identity)
            if previous in key_ids:
                index = (key_ids.index(previous) + 1) % len(key_ids)
            pool.last_used_keys = {**last_used, identity: key_ids[index]}
        row, offer, connection = candidates[key_ids[index]]
        selected = offer_config(offer, connection, config.shared_model_id, effort or offer.reasoning_effort,
                                scope=scope).model_copy(
            update={"scheduling_owner": config.scheduling_owner},
        )
        # If all sources are busy, queue on the one with the shortest known
        # wait. The usual admission checks still decide when it may send.
        return KeyRoute(row.id, pool.version, credential(row), offer.tariff, offer.id, selected,
                        avoid_route_wait=bool(ready_ids and len(candidates) > 1), scope=scope)


def check_dispatch_route(route):
    # The per-credential scheduler can queue for minutes. Recheck eligibility
    # after all queue/authorization waits for both counting and generation.
    with session_scope() as session:
        scope = route.scope if route else POOL_ID
        pool = session.get(SharedKeyPool, scope)
        enabled = (settings.frontier_demo_enabled if scope == DEMO_POOL_ID else
                   settings.shared_pool_enabled and settings.shared_pool_quota_mode == "weekly_usd")
        if route and route.model_id and not enabled:
            raise ModelQuotaError("shared_pool_disabled")
        if (pool.version if pool else None) != (route.version if route else None):
            raise RouteChanged()
        if route and not settings.custom_provider_endpoints_available and is_user_defined_provider_endpoint(
            route.config.provider_type, route.config.base_url, route.config.wire_protocol,
        ):
            raise RouteChanged()


def reserve_key(session, route, price, minimum, owner_remaining):
    pool = session.get(SharedKeyPool, route.scope, with_for_update=True) if route else None
    if pool is None or pool.version != route.version:
        raise RouteChanged()
    offer = session.get(SharedKeyModelOffer, route.model_id)
    if (not offer or not offer.enabled or offer.key_id != route.id
            or offer.tariff != route.tariff):
        raise RouteChanged()
    row = session.get(SharedKey, route.id)
    if row is None or not usable(row):
        raise RouteChanged()
    balance = available(row)
    available_funds = owner_remaining if balance is None else min(owner_remaining, balance)
    if available_funds < minimum:
        raise RouteChanged(minimum)
    maximum, hold = price.affordable(available_funds)
    if maximum < price.minimum_output:
        raise RouteChanged(minimum)
    row.held_nano_usd += hold
    return maximum, hold


def reset_key_billing(session, row):
    """Start a new balance under the same pool lock as reservations and settlement."""
    # Keep the user's original reservation and tariff. Only detach outstanding
    # attempts from the Key, including zero-cost holds and late receipts.
    session.execute(update(Charge).where(
        Charge.shared_key_id == row.id, Charge.state.in_(("reserved", "unknown")),
    ).values(shared_key_id=None))
    session.execute(delete(ClosedAccountKeyHold).where(ClosedAccountKeyHold.key_id == row.id))
    row.spent_nano_usd = row.held_nano_usd = 0


def settle_key(session, charge):
    # Held balances survive account deletion. Deleted credentials cannot route again.
    if not charge.shared_key_id or charge.state not in {"released", "settled"}:
        return
    scope = DEMO_POOL_ID if charge.price_version == DEMO_PRICE_VERSION else POOL_ID
    # A reset may have detached this attempt since finish() read it. Lock
    # the pool before flushing the charge update to keep the same lock order.
    with session.no_autoflush:
        session.get(SharedKeyPool, scope, with_for_update=True)
        key_id = session.scalar(select(Charge.shared_key_id).where(Charge.id == charge.id))
    if key_id:
        apply_key_cost(session, key_id, charge.reserved_nano_usd, charge.cost_nano_usd or 0)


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


def detach_unsettled_key_holds(session, owner, *, scope=POOL_ID):
    # Account closure already holds the user lock. Serialize key deletion in
    # the same owner -> pool order used for reservation and settlement.
    pool = session.get(SharedKeyPool, scope, with_for_update=True)
    if pool is None:
        return
    charges = select(Charge).join(SharedKey, Charge.shared_key_id == SharedKey.id).where(
        Charge.owner_id == owner, Charge.state.in_(("reserved", "unknown")))
    for charge in session.scalars(charges):
        session.add(ClosedAccountKeyHold(id=closed_hold_id(owner, charge.id), key_id=charge.shared_key_id,
                                         model=charge.model, tariff=charge.tariff, reserved_nano_usd=charge.reserved_nano_usd))
