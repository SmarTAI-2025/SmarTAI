"""Write-only secrets, optimistic configuration writes and redacted audit in the private API."""
import hmac
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from backend.api.admin import _audit, _replay_or_conflict, _request_hash
from backend.auth import require_admin
from backend.config import settings
from backend.db.session import session_scope
from backend.db.shared_key_models import SharedKey, SharedKeyPool
from backend.models import User
from backend.security import encrypt_secret
from backend.services.model_quota import ModelQuotaError
from backend.services.admin_transactions import administrator_transaction
from backend.services.shared_keys import ENV_ID, POOL_ID, credential, environment_key, inventory

router = APIRouter(prefix="/admin/shared-keys", tags=["admin"])


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class KeyFields(Command):
    label: str = Field(min_length=1, max_length=80)
    limit_cents: int | None = Field(ge=0, le=100_000_000, strict=True)

    @field_validator("secret", check_fields=False)
    @classmethod
    def valid_secret(cls, value):
        if value is not None:
            secret = value.get_secret_value()
            if not 1 <= len(secret) <= 4096 or any(not "!" <= c <= "~" for c in secret):
                raise ValueError("Key must contain printable non-space ASCII characters")
        return value


class Add(KeyFields):
    action: Literal["add"]
    secret: SecretStr


class Edit(KeyFields):
    action: Literal["edit"]
    id: str
    secret: SecretStr | None = None


class SetEnabled(Command):
    action: Literal["set_enabled"]
    id: str
    enabled: bool = Field(strict=True)


class Remove(Command):
    action: Literal["remove"]
    id: str


class Reorder(Command):
    action: Literal["reorder"]
    ids: list[str]


class Mode(Command):
    action: Literal["mode"]
    mode: Literal["sequential", "round_robin"]


class Change(Command):
    expected_version: int = Field(ge=0, strict=True)
    command: Annotated[Add | Edit | SetEnabled | Remove | Reorder | Mode, Field(discriminator="action")]


def _environment_row():
    return SharedKey(id=ENV_ID, label="部署环境 Key", enabled=True, position=0,
                     spent_nano_usd=0, held_nano_usd=0)


def _view(pool, rows):
    return {
        "version": pool.version if pool else 0, "mode": pool.mode if pool else "sequential",
        "pool_enabled": settings.shared_pool_enabled, "quota_mode": settings.shared_pool_quota_mode,
        "keys": [{"id": row.id, "label": row.label, "enabled": row.enabled,
                  "upstream_exhausted": bool(row.upstream_exhausted),
                  "source": "environment" if row.ciphertext is None else "admin",
                  "limit_cents": row.limit_cents, "spent_usd": row.spent_nano_usd / 1_000_000_000,
                  "held_usd": row.held_nano_usd / 1_000_000_000} for row in rows],
    }


@router.get("")
def list_keys(current: User = Depends(require_admin)):
    with session_scope() as session:
        pool = session.get(SharedKeyPool, POOL_ID)
        rows = inventory(session) if pool else ([_environment_row()] if environment_key() else [])
        return _view(pool, rows)


def _set_secret(row, secret, rows):
    if not settings.provider_encryption_key:
        raise HTTPException(503, "服务端尚未配置凭据加密密钥。")
    for other in rows:
        if other.id == row.id:
            continue
        try:
            other_secret = credential(other)
        except ModelQuotaError:
            raise HTTPException(503, "服务端无法核对已有密钥，请检查凭据加密配置。") from None
        if other_secret and hmac.compare_digest(other_secret, secret.get_secret_value()):
            raise HTTPException(422, "该密钥已存在。")
    encrypted = encrypt_secret(secret.get_secret_value(), master_key=settings.provider_encryption_key,
                               associated_data=f"shared-key/{row.id}")
    row.ciphertext, row.nonce = encrypted.ciphertext, encrypted.nonce
    row.upstream_exhausted = False


def _apply(session, pool, rows, command):
    by_id = {row.id: row for row in rows}
    if isinstance(command, Mode):
        pool.mode, pool.cursor = command.mode, 0
    elif isinstance(command, Reorder):
        if len(command.ids) != len(rows) or set(command.ids) != set(by_id):
            raise HTTPException(409, "请重新载入完整密钥列表。")
        for position, identity in enumerate(command.ids):
            by_id[identity].position = position
        pool.cursor = 0
    elif isinstance(command, Add):
        row = SharedKey(id=uuid4().hex, position=max((row.position for row in rows), default=-1) + 1,
                        enabled=True, label=command.label, limit_cents=command.limit_cents)
        _set_secret(row, command.secret, rows)
        session.add(row)
    else:
        row = by_id.get(command.id)
        if row is None:
            raise HTTPException(404, "密钥已删除。")
        if isinstance(command, Remove):
            session.delete(row)
        elif isinstance(command, SetEnabled):
            row.enabled = command.enabled
            if command.enabled:
                row.upstream_exhausted = False
        else:
            row.label, row.limit_cents = command.label, command.limit_cents
            if command.secret:
                _set_secret(row, command.secret, rows)


@router.post("")
def change_keys(req: Change, current: User = Depends(require_admin),
                idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=128)):
    idem = idempotency_key.strip()
    if not idem:
        raise HTTPException(400, "操作标识不能为空。")
    command = req.command
    payload = command.model_dump(mode="json", exclude={"secret"})
    secret = getattr(command, "secret", None)
    if secret is not None:
        payload["secret_digest"] = hmac.digest(settings.jwt_secret.encode(), secret.get_secret_value().encode(), "sha256").hex()
    action = f"shared_key_{command.action}"
    digest = _request_hash(action, None, {**payload, "expected_version": req.expected_version})
    with administrator_transaction(current) as session:
        replay = _replay_or_conflict(session, actor_id=current.id, idempotency_key=idem, request_hash=digest)
        if replay is not None:
            return replay
        pool = session.get(SharedKeyPool, POOL_ID, with_for_update=True)
        if (pool.version if pool else 0) != req.expected_version:
            raise HTTPException(409, "配置已更新，请重新载入后核对。")
        if settings.shared_pool_quota_mode != "weekly_usd":
            raise HTTPException(409, "多密钥管理需要启用美元周额度模式。")
        if pool is None:
            pool = SharedKeyPool(id=POOL_ID, version=0, mode="sequential", cursor=0)
            session.add(pool)
            if environment_key():
                session.add(_environment_row())
            session.flush()
        rows = inventory(session)
        def audit_state():
            ordered = inventory(session)
            if isinstance(command, Mode):
                return {"mode": pool.mode}
            if isinstance(command, Reorder):
                return {"order": [row.label for row in ordered]}
            identity = getattr(command, "id", None)
            row = next((item for item in ordered if item.id == identity), None)
            if not row:
                return {"version": pool.version}
            return {"label": row.label, "enabled": row.enabled, "upstream_exhausted": row.upstream_exhausted,
                    "limit_cents": row.limit_cents}

        before = audit_state()
        _apply(session, pool, rows, command)
        pool.version += 1
        session.flush()
        result = {"version": pool.version}
        _audit(session, actor_id=current.id, target_user_id=None, action=action, reason=command.action,
               note="", idempotency_key=idem, request_hash=digest, before_state=before,
               after_state=({"label": command.label, "limit_cents": command.limit_cents} if isinstance(command, Add)
                            else audit_state()), response_body=result)
        return result
