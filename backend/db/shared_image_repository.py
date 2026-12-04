"""Owner-scoped connectivity checks for shared models."""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from dataclasses import dataclass

from sqlalchemy import case, update
from sqlalchemy.exc import IntegrityError

from backend.config import settings
from backend.db.models import SharedProviderImageRecord
from backend.db.provider_repository import _route_identity
from backend.db.session import session_scope
from backend.models import ProviderConfig


@dataclass(frozen=True)
class SharedTextEvidence:
    provider_type: str
    fingerprint: str
    updated_at: float | None = None
    status: str = "unverified"
    checked_at: float | None = None
    reason: str | None = None


def shared_image_fingerprint(config: ProviderConfig) -> str:
    endpoint, protocol = _route_identity(config)
    content = json.dumps([config.provider_type, config.model, endpoint, protocol, config.shared_evidence_revision or config.api_key]).encode()
    # Persist only an irreversible keyed identity, never the shared credential.
    return hmac.new(settings.jwt_secret.encode(), content, hashlib.sha256).hexdigest()


def _next_text_probe_version():
    now = time.time()
    version = SharedProviderImageRecord.updated_at
    # Atomic and strictly increasing, including simultaneous starts/processes
    # and a wall clock that stalls or moves backwards. Not a displayed time.
    return case((version >= now, version + 1), else_=now)


def shared_text_evidence(owner: str, config: ProviderConfig, *, start_probe: bool = False) -> SharedTextEvidence:
    fingerprint = shared_image_fingerprint(config)
    slot = "text:" + (config.shared_model_id or config.provider_type)
    with session_scope() as session:
        row = session.get(SharedProviderImageRecord, (owner, slot))
        if row is None and start_probe:
            row = SharedProviderImageRecord(owner_id=owner, provider_type=slot, fingerprint=fingerprint,
                                            status="unverified", updated_at=time.time())
            session.add(row)
            try:
                session.flush()
            except IntegrityError:
                session.rollback()
                row = session.get(SharedProviderImageRecord, (owner, slot))
        if row is None:
            return SharedTextEvidence(slot, fingerprint)
        if row.fingerprint != fingerprint:
            session.execute(update(SharedProviderImageRecord).where(
                SharedProviderImageRecord.owner_id == owner, SharedProviderImageRecord.provider_type == slot,
                SharedProviderImageRecord.updated_at == row.updated_at,
            ).values(fingerprint=fingerprint, status="unverified", checked_at=None, reason=None,
                     updated_at=_next_text_probe_version()))
            session.refresh(row)
        if start_probe:
            # Claim the result slot when starting, not when finishing: only
            # the latest-started request may publish its eventual result.
            version = session.execute(update(SharedProviderImageRecord).where(
                SharedProviderImageRecord.owner_id == owner, SharedProviderImageRecord.provider_type == slot,
                SharedProviderImageRecord.fingerprint == fingerprint,
            ).values(updated_at=_next_text_probe_version()).returning(SharedProviderImageRecord.updated_at)).scalar_one_or_none()
            return SharedTextEvidence(slot, fingerprint, version, row.status, row.checked_at, row.reason)
        return SharedTextEvidence(slot, row.fingerprint, row.updated_at, row.status, row.checked_at, row.reason)


def set_shared_text_evidence(owner: str, snapshot: SharedTextEvidence, *, status: str,
                              checked_at: float, reason: str | None) -> bool:
    if status not in {"verified", "failed"} or not snapshot.provider_type.startswith("text:"):
        raise ValueError("invalid_text_verification_status")
    if snapshot.updated_at is None:
        return False
    with session_scope() as session:
        result = session.execute(update(SharedProviderImageRecord).where(
            SharedProviderImageRecord.owner_id == owner, SharedProviderImageRecord.provider_type == snapshot.provider_type,
            SharedProviderImageRecord.fingerprint == snapshot.fingerprint,
            SharedProviderImageRecord.updated_at == snapshot.updated_at,
        ).values(status=status, checked_at=checked_at, reason=reason))
        return result.rowcount == 1
