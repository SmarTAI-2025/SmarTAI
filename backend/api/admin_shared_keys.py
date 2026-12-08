"""Write-only secrets, optimistic configuration writes and redacted audit in the private API."""
import hmac
from typing import Annotated, Literal
from uuid import uuid4

from sqlalchemy import delete, select, update

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from backend.api.admin import _audit, _replay_or_conflict, _request_hash
from backend.auth import require_admin
from backend.config import settings
from backend.db.session import session_scope
from backend.db.shared_key_models import SharedConnection, SharedKey, SharedKeyModelOffer, SharedKeyPool, SharedModel
from backend.db.byok_repository import current_catalog, model_selection_error
from backend.llm.model_discovery import valid_model_id
from backend.llm.official_reasoning import manual_model_efforts
from backend.services.shared_connections import (
    active_offers, catalog_for, offer_efforts, official_connection, prioritized_keys, public_model_id,
)
from backend.services.shared_tariffs import ModelTariff
from backend.models import ProviderType, ReasoningEffort, User, WireProtocol
from backend.security import encrypt_secret
from backend.services.model_quota import ModelQuotaError
from backend.services.admin_transactions import administrator_transaction
from backend.services.shared_keys import POOL_ID, credential, inventory

router = APIRouter(prefix="/admin/platform-pool", tags=["admin"])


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
    connection_id: str = Field(min_length=1, max_length=32)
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


class ReorderModel(Command):
    action: Literal["reorder_model"]
    public_name: str = Field(min_length=1, max_length=200)
    key_ids: list[str] | None


class Mode(Command):
    action: Literal["mode"]
    mode: Literal["sequential", "round_robin"]


class CreateConnection(Command):
    action: Literal["create_connection"]
    label: str = Field(min_length=1, max_length=80)
    provider_type: ProviderType
    base_url: str | None = Field(default=None, max_length=512)
    wire_protocol: WireProtocol | None = None


class ConnectionCommand(Command):
    connection_id: str


class RemoveConnection(ConnectionCommand):
    action: Literal["remove_connection"]


class SetOffer(Command):
    action: Literal["set_offer"]
    id: str
    model_id: str
    enabled: bool = Field(strict=True)


class Refresh(ConnectionCommand):
    key_id: str
    action: Literal["refresh_models"]


class Publish(ConnectionCommand):
    key_id: str
    public_name: str = Field(min_length=1, max_length=200)
    action: Literal["publish"]
    model: str = Field(min_length=1, max_length=200)
    offer_id: str | None = None
    allow_user_effort: bool = Field(default=False, strict=True)
    reasoning_effort: ReasoningEffort | None = None
    tariff: ModelTariff


class Unpublish(Command):
    action: Literal["unpublish"]
    id: str
    key_id: str


class Change(Command):
    expected_version: int = Field(ge=0, strict=True)
    command: Annotated[Add | Edit | SetEnabled | Remove | Reorder | Mode | CreateConnection | RemoveConnection |
                       Refresh | Publish | Unpublish | SetOffer | ReorderModel, Field(discriminator="action")]


def _published_models(session, pool, rows, connections, models_by_key):
    active = {offer.id for _, offer, _ in active_offers(session)}
    groups = {}
    for key in rows:
        connection = connections[key.connection_id]
        for offer in models_by_key.get(key.id, ()):
            group = groups.setdefault(offer.public_name, {})
            source = group.setdefault(key.id, {
                "key_id": key.id, "label": key.label, "connection_label": connection.label,
                "models": set(), "available": False, "efforts": set(),
            })
            source["models"].add(offer.model)
            if offer.id in active:
                source["available"] = True
                source["efforts"].update(offer_efforts(key, offer, connection))
    result = []
    for name, sources in sorted(groups.items()):
        identity = public_model_id(name)
        order = prioritized_keys(pool, identity, sources)
        result.append({
            "id": identity, "public_name": name,
            "visible": any(source["available"] for source in sources.values()),
            "custom_order": identity in (pool.model_key_orders or {}),
            "sources": [{**sources[key], "models": sorted(sources[key]["models"]),
                         "efforts": sorted(sources[key]["efforts"])} for key in order],
        })
    return result


def _view(pool, rows, session):
    from backend.api.experts import provider_catalog
    models_by_key = {}
    for model in session.scalars(select(SharedKeyModelOffer).order_by(SharedKeyModelOffer.model, SharedKeyModelOffer.id)):
        models_by_key.setdefault(model.key_id, []).append(model)
    connections = {c.id: c for c in session.scalars(select(SharedConnection).order_by(SharedConnection.label, SharedConnection.id))}

    def key_catalog(key):
        if key.connection_id not in connections:
            return {}
        source = catalog_for(key, connections[key.connection_id])
        def model_view(model):
            error = model_selection_error(source, model.model, model.reasoning_effort)
            return {
                "id": model.id, "model": model.model, "public_name": model.public_name,
                "tariff": model.tariff, "allow_user_effort": model.allow_user_effort,
                "reasoning_effort": model.reasoning_effort, "enabled": model.enabled,
                "unavailable": bool(error and error != "byok_effort_unsupported"),
                "effort_unavailable": error == "byok_effort_unsupported",
            }

        return {
            "catalog_status": source.catalog_status,
            "catalog": current_catalog(source),
            "models": [model_view(model) for model in models_by_key.get(key.id, ())],
        }

    return {
        "version": pool.version if pool else 0, "mode": pool.mode if pool else "sequential",
        "pool_enabled": settings.shared_pool_enabled, "quota_mode": settings.shared_pool_quota_mode,
        "published_models": _published_models(session, pool, rows, connections, models_by_key) if pool else [],
        "providers": provider_catalog(None),
        "connections": [{"id": c.id, "label": c.label, "provider_type": c.provider_type,
            "endpoint_identity": c.endpoint_identity, "wire_protocol": c.wire_protocol,
            "official": official_connection(c),
            "manual_efforts": manual_model_efforts(c.provider_type, c.base_url, c.wire_protocol)}
            for c in connections.values()],
        "keys": [{**key_catalog(row), "connection_id": row.connection_id, "id": row.id, "label": row.label, "enabled": row.enabled,
                  "upstream_exhausted": False,  # Compatibility with older admin clients.
                  "source": "admin",
                  "limit_cents": row.limit_cents, "spent_usd": row.spent_nano_usd / 1_000_000_000,
                  "held_usd": row.held_nano_usd / 1_000_000_000} for row in rows],
    }


@router.get("")
def list_keys(current: User = Depends(require_admin)):
    with session_scope() as session:
        pool = session.get(SharedKeyPool, POOL_ID)
        rows = inventory(session) if pool else []
        return _view(pool, rows, session)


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
    row.catalog_status, row.models = None, None


def _connection(session, identity):
    row = session.get(SharedConnection, identity)
    if not row:
        raise HTTPException(404, "连接已删除。")
    return row


def _remove_departed_priorities(session, pool):
    if not pool.model_key_orders:
        return
    current = {}
    for name, key_id in session.execute(select(SharedKeyModelOffer.public_name, SharedKeyModelOffer.key_id).distinct()):
        current.setdefault(public_model_id(name), set()).add(key_id)
    orders = {}
    for identity, ids in pool.model_key_orders.items():
        kept = [key for key in ids if key in current.get(identity, ())]
        if kept:
            orders[identity] = kept
    pool.model_key_orders = orders


def _apply(session, pool, rows, command, prepared):
    by_id = {row.id: row for row in rows}
    if isinstance(command, CreateConnection):
        base, endpoint, protocol = prepared
        session.add(SharedConnection(id=uuid4().hex, label=command.label, provider_type=command.provider_type,
                    base_url=base, endpoint_identity=endpoint, wire_protocol=protocol))
    elif isinstance(command, ConnectionCommand):
        connection = _connection(session, command.connection_id)
        if isinstance(command, (Refresh, Publish)):
            key = by_id.get(command.key_id)
            if not key or key.connection_id != connection.id:
                raise HTTPException(422, "请选择此连接的密钥。")
        if isinstance(command, Refresh):
            if prepared.status not in {"ready", "partial"} and key.models:
                return False
            models = list(prepared.entries().values())
            if (key.models, key.catalog_status) == (models, prepared.status):
                return False
            key.models, key.catalog_status = models, prepared.status
        elif isinstance(command, RemoveConnection):
            if any(row.connection_id == connection.id for row in rows):
                raise HTTPException(409, "请先删除此连接的密钥。")
            for model in session.scalars(select(SharedModel).where(SharedModel.connection_id == connection.id)):
                session.delete(model)
            session.flush()
            session.delete(connection)
        else:
            if command.allow_user_effort and (command.reasoning_effort is not None or not official_connection(connection)):
                raise HTTPException(422, "仅官方模型可开放思考强度选择。")
            if not valid_model_id(command.model) or model_selection_error(
                catalog_for(key, connection), command.model, command.reasoning_effort,
            ):
                raise HTTPException(422, "模型或思考强度不适用于此密钥。")
            if connection.wire_protocol == "gemini_generate_content" and any(
                    price.cache_write_rates for price in (command.tariff, *command.tariff.context_tiers)):
                raise HTTPException(422, "Gemini 接口不提供按有效期区分的缓存写入用量。")
            if command.offer_id:
                model = session.get(SharedKeyModelOffer, command.offer_id)
                if not model or model.key_id != key.id or model.model != command.model:
                    raise HTTPException(422, "模型不属于此密钥。")
            else:
                model = session.scalar(select(SharedKeyModelOffer).where(
                    SharedKeyModelOffer.key_id == key.id, SharedKeyModelOffer.model == command.model,
                    SharedKeyModelOffer.public_name == command.public_name,
                    SharedKeyModelOffer.allow_user_effort == command.allow_user_effort,
                    SharedKeyModelOffer.reasoning_effort == command.reasoning_effort,
                ).order_by(SharedKeyModelOffer.id).limit(1))
                if model is None:
                    model = SharedKeyModelOffer(id="sm_" + uuid4().hex[:24], key_id=key.id,
                                                enabled=True, model=command.model)
                    session.add(model)
            model.public_name = command.public_name
            model.tariff = command.tariff.model_dump()
            model.allow_user_effort = command.allow_user_effort
            model.reasoning_effort = command.reasoning_effort
    elif isinstance(command, SetOffer):
        key, model = by_id.get(command.id), session.get(SharedKeyModelOffer, command.model_id)
        if not key or not model or key.id != model.key_id:
            raise HTTPException(422, "模型不属于此密钥。")
        if command.enabled and model_selection_error(catalog_for(key, _connection(session, key.connection_id)),
                                                      model.model, model.reasoning_effort):
            raise HTTPException(422, "模型或思考强度不适用于此密钥。")
        model.enabled = command.enabled
    elif isinstance(command, Unpublish):
        model = session.get(SharedKeyModelOffer, command.id)
        if model is None or model.key_id != command.key_id:
            raise HTTPException(404, "此密钥下的模型已移除。")
        session.delete(model)
    elif isinstance(command, Mode):
        pool.mode, pool.last_used_keys = command.mode, None
    elif isinstance(command, ReorderModel):
        identity = public_model_id(command.public_name)
        saved = dict(pool.model_key_orders or {})
        if command.key_ids is None:
            if identity not in saved:
                return False
            del saved[identity]
        else:
            ids = set(session.scalars(select(SharedKeyModelOffer.key_id).where(
                SharedKeyModelOffer.public_name == command.public_name)))
            if not ids or set(command.key_ids) != ids or len(command.key_ids) != len(ids):
                raise HTTPException(409, "模型来源已变化，请刷新后重新排序。")
            if saved.get(identity) == command.key_ids:
                return False
            saved[identity] = command.key_ids
        pool.model_key_orders = saved
        if pool.last_used_keys and identity in pool.last_used_keys:
            pool.last_used_keys = {key: value for key, value in pool.last_used_keys.items() if key != identity}
    elif isinstance(command, Reorder):
        if len(command.ids) != len(rows) or set(command.ids) != set(by_id):
            raise HTTPException(409, "请重新载入完整密钥列表。")
        for position, identity in enumerate(command.ids):
            by_id[identity].position = position
        pool.last_used_keys = None
    elif isinstance(command, Add):
        row = SharedKey(id=uuid4().hex, position=max((row.position for row in rows), default=-1) + 1,
                        enabled=True, label=command.label, limit_cents=command.limit_cents)
        row.connection_id = _connection(session, command.connection_id).id
        _set_secret(row, command.secret, rows)
        session.add(row)
    else:
        row = by_id.get(command.id)
        if row is None:
            raise HTTPException(404, "密钥已删除。")
        if isinstance(command, Remove):
            session.execute(delete(SharedKeyModelOffer).where(SharedKeyModelOffer.key_id == row.id))
            if row.held_nano_usd or row.spent_nano_usd:
                # Detach the secret immediately. Keep an unreachable balance row
                # for obligations and one-time late settlement after account closure.
                row.connection_id = row.ciphertext = row.nonce = row.limit_cents = None
                row.catalog_status = row.models = row.offers = None
                row.label, row.enabled = "Retired", False
            else:
                session.delete(row)
        elif isinstance(command, SetEnabled):
            row.enabled = command.enabled
            if command.enabled:
                row.upstream_exhausted = False
        else:
            row.label, row.limit_cents = command.label, command.limit_cents
            if command.secret:
                _set_secret(row, command.secret, rows)
                session.execute(update(SharedKeyModelOffer).where(SharedKeyModelOffer.key_id == row.id)
                                .values(enabled=False))
    return True


@router.post("")
def change_keys(req: Change, current: User = Depends(require_admin),
                idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=128)):
    idem = idempotency_key.strip()
    if not idem:
        raise HTTPException(400, "操作标识不能为空。")
    if settings.shared_pool_quota_mode != "weekly_usd":
        raise HTTPException(409, "多密钥管理需要启用美元周额度模式。")
    command = req.command
    payload = command.model_dump(mode="json", exclude={"secret"})
    secret = getattr(command, "secret", None)
    if secret is not None:
        payload["secret_digest"] = hmac.digest(settings.jwt_secret.encode(), secret.get_secret_value().encode(), "sha256").hex()
    action = f"platform_key_{command.action}"
    digest = _request_hash(action, None, {**payload, "expected_version": req.expected_version})
    prepared = None
    if isinstance(command, (CreateConnection, Refresh)):
        # DNS and catalog IO happen outside the write transaction. The second
        # CAS/replay check below fences concurrent replacement and revocation.
        from backend.api.experts import _validate_provider_request, _discovery
        with session_scope() as session:
            replay = _replay_or_conflict(session, actor_id=current.id, idempotency_key=idem, request_hash=digest)
            if replay is not None:
                return replay
            pool = session.get(SharedKeyPool, POOL_ID)
            if (pool.version if pool else 0) != req.expected_version:
                raise HTTPException(409, "配置已更新，请重新载入后核对。")
            if isinstance(command, Refresh):
                conn = _connection(session, command.connection_id)
                key = session.get(SharedKey, command.key_id)
                if not key or key.connection_id != conn.id:
                    raise HTTPException(422, "请选择此连接的密钥。")
                args = (conn.provider_type, conn.base_url, conn.wire_protocol, credential(key))
        if isinstance(command, Refresh):
            prepared = _discovery(current.id, *args)
        else:
            prepared = _validate_provider_request(command.provider_type, command.base_url, command.wire_protocol)
    with administrator_transaction(current) as session:
        replay = _replay_or_conflict(session, actor_id=current.id, idempotency_key=idem, request_hash=digest)
        if replay is not None:
            return replay
        pool = session.get(SharedKeyPool, POOL_ID, with_for_update=True)
        if (pool.version if pool else 0) != req.expected_version:
            raise HTTPException(409, "配置已更新，请重新载入后核对。")
        if pool is None:
            pool = SharedKeyPool(id=POOL_ID, version=0, mode="sequential", cursor=0)
            session.add(pool)
            session.flush()
        rows = inventory(session)
        def audit_state():
            ordered = inventory(session)
            if isinstance(command, Mode):
                return {"mode": pool.mode}
            if isinstance(command, Reorder):
                return {"order": [row.label for row in ordered]}
            if isinstance(command, ReorderModel):
                return {"public_name": command.public_name, "key_ids":
                        (pool.model_key_orders or {}).get(public_model_id(command.public_name))}
            identity = getattr(command, "id", None)
            row = next((item for item in ordered if item.id == identity), None)
            if not row:
                return {"version": pool.version}
            return {"label": row.label, "enabled": row.enabled, "upstream_exhausted": row.upstream_exhausted,
                    "limit_cents": row.limit_cents}

        before = audit_state()
        if _apply(session, pool, rows, command, prepared):
            pool.version += 1
        session.flush()
        if isinstance(command, (Publish, Unpublish, Remove)):
            _remove_departed_priorities(session, pool)
        result = {"version": pool.version}
        if isinstance(command, Refresh):
            result["catalog_status"] = prepared.status
        _audit(session, actor_id=current.id, target_user_id=None, action=action, reason=command.action,
               note="", idempotency_key=idem, request_hash=digest, before_state=before,
               after_state=({"label": command.label, "limit_cents": command.limit_cents} if isinstance(command, Add)
                            else audit_state()), response_body=result)
        return result
