"""
Experts API router — BYOK (Bring Your Own Key) management endpoints.

  POST /experts/keys        — register a new provider
  GET  /experts/available   — list available providers (redacted keys)
  POST /experts/select      — enable/disable specific providers
  DELETE /experts/{id}      — remove a provider
"""
from __future__ import annotations

import asyncio
import logging
import ssl
import threading
import time
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, status
from langchain_core.messages import HumanMessage
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError

from backend.auth import require_model_user, get_task_user
from backend.config import settings
from backend.db import byok_repository
from backend.db.provider_repository import (
    DefaultProviderNotEnabled,
    DefaultProviderReplacementRequired,
    delete_provider_config,
    get_default_provider_id,
    get_provider_config,
    CustomProviderLimitReached,
    require_custom_provider_slot,
    set_default_provider_id,
    set_provider_enabled,
    set_provider_verification,
    provider_revision_matches,
    record_image_pass,
    update_provider_config,
    upsert_provider_config,
)
from backend.llm.endpoint_policy import (
    ProviderEndpointError,
    is_user_defined_provider_endpoint,
    normalize_provider_endpoint,
    resolve_public_endpoint,
)
from backend.llm.concurrency import initial_concurrency
from backend.llm.provider_catalog import (
    PROVIDER_CATALOG as PROVIDER_CATALOG_ENTRIES,
    effective_wire_protocol,
)
from backend.llm.registry import (
    ExpertRegistry,
    _build_scoped_registry,
    build_configured_provider,
    get_scoped_expert_registry,
    provider_encryption_not_configured_error,
    resolve_owner_default_provider_id,
)
from backend.llm.providers import ProviderRequestError, VisionImage, validate_provider_api_key
from backend.llm.image_capability import make_image_challenge, IMAGE_CHALLENGE_PROMPT, is_explicit_image_rejection
from backend.models import ProviderConfig, ProviderType, ReasoningEffort, User, WireProtocol
from backend.llm.model_discovery import ModelCatalog, discover_models, official_model_error, valid_model_id
from backend.llm.official_reasoning import manual_model_efforts
from backend.services.stage_provider_routing import list_stage_provider_options

logger = logging.getLogger(__name__)

_custom_probe_lock = threading.Lock()
_custom_probe_last_at: dict[tuple[str, str], float] = {}

router = APIRouter(prefix="/experts", tags=["experts"])


@router.get("/quota")
def own_model_quota(current: User = Depends(require_model_user)):
    from backend.db.session import session_scope
    from backend.services.model_quota import model_usage
    with session_scope() as session:
        return model_usage(session, current.id)


class AddKeyRequest(BaseModel):
    provider_type: ProviderType
    api_key: str = Field(min_length=1, max_length=512)
    model: str = Field(min_length=1, max_length=200)
    base_url: Optional[str] = Field(default=None, max_length=512)
    wire_protocol: Optional[WireProtocol] = None
    display_name: Optional[str] = Field(default=None, max_length=120)
    max_concurrent: Optional[int] = Field(
        default=None,
        ge=1,
        le=50,
        description="Legacy input accepted for compatibility; concurrency is calculated automatically.",
    )
    rpm: int = Field(default=0, ge=0, le=10_000)


class SelectRequest(BaseModel):
    provider_id: str
    enabled: bool


class DefaultProviderRequest(BaseModel):
    provider_id: str = Field(min_length=1, max_length=240)


class UpdateKeyRequest(BaseModel):
    api_key: Optional[str] = Field(default=None, max_length=512)
    model: str = Field(min_length=1, max_length=200)
    base_url: Optional[str] = Field(default=None, max_length=512)
    wire_protocol: Optional[WireProtocol] = None
    display_name: Optional[str] = Field(default=None, max_length=120)
    max_concurrent: Optional[int] = Field(
        default=None,
        ge=1,
        le=50,
        description="Legacy input accepted for compatibility; concurrency is calculated automatically.",
    )
    rpm: int = Field(default=0, ge=0, le=10_000)


def _validated_provider_base_url(
    provider_type: str,
    value: Optional[str],
    wire_protocol: str | None,
) -> tuple[Optional[str], str, str]:
    try:
        effective_protocol = effective_wire_protocol(provider_type, wire_protocol)
        normalized, endpoint_identity = normalize_provider_endpoint(
            provider_type,
            value,
            effective_protocol,
        )
        return normalized, endpoint_identity, effective_protocol
    except ProviderEndpointError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": exc.code},
        ) from exc


def _validate_provider_request(
    provider_type: str,
    base_url: str | None,
    wire_protocol: str | None,
    *,
    model: str | None = None,
) -> tuple[str | None, str, str]:
    normalized, endpoint_identity, effective_protocol = _validated_provider_base_url(
        provider_type,
        base_url,
        wire_protocol,
    )
    if is_user_defined_provider_endpoint(
        provider_type,
        normalized,
        effective_protocol,
    ):
        if not settings.custom_provider_endpoints_available:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                detail={"code": "custom_provider_endpoints_disabled"},
            )
        assert normalized is not None
        try:
            resolve_public_endpoint(normalized)
        except ProviderEndpointError as exc:
            raise HTTPException(
                _verification_http_status(exc.code),
                detail={"code": exc.code},
            ) from exc
    elif model is not None and (error := official_model_error(provider_type, model)):
        raise HTTPException(422, detail={"code": error})
    return normalized, endpoint_identity, effective_protocol


def _check_custom_probe_limit(owner_id: str, operation: str) -> None:
    now = time.monotonic()
    cooldown = max(0, settings.custom_provider_verification_cooldown_seconds)
    key = (owner_id, operation)
    with _custom_probe_lock:
        expiry = now - (2 * cooldown)
        for existing_key, checked_at in list(_custom_probe_last_at.items()):
            if checked_at < expiry:
                _custom_probe_last_at.pop(existing_key, None)
        previous = _custom_probe_last_at.get(key, 0.0)
        if now - previous < cooldown:
            retry_after = max(1, int(cooldown - (now - previous) + 0.999))
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                detail={
                    "code": "provider_endpoint_probe_rate_limited",
                    "retry_after_seconds": retry_after,
                },
                headers={"Retry-After": str(retry_after)},
            )
        _custom_probe_last_at[key] = now


def _validated_api_key(api_key: str) -> str:
    api_key = api_key.strip()
    # An empty replacement retains the current key; new entries reject it below.
    if api_key:
        try:
            validate_provider_api_key(api_key)
        except ProviderRequestError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail={"code": exc.code}) from None
    return api_key


class ByokConnectionSettings(BaseModel):
    display_name: str | None = Field(default=None, max_length=120)


class CreateByokConnection(ByokConnectionSettings):
    provider_type: ProviderType
    api_key: str = Field(min_length=1, max_length=512)
    base_url: str | None = Field(default=None, max_length=512)
    wire_protocol: WireProtocol | None = None


class EditByokConnection(ByokConnectionSettings):
    api_key: str | None = Field(default=None, max_length=512)


class ByokModelChoice(BaseModel):
    model: str = Field(min_length=1, max_length=200)
    reasoning_effort: ReasoningEffort | None = None
    save_preset: bool = False
    rpm: int | None = Field(default=None, ge=0, le=10_000)
    concurrency_limit: int | None = Field(default=None, ge=0, le=50)
    name: str | None = Field(default=None, max_length=120)


def _connection_view(record):
    custom = is_user_defined_provider_endpoint(record.provider_type, record.base_url, record.wire_protocol)
    excluded = [
        entry["id"] for entry in record.models if entry.get("unavailable")
        or (not custom and official_model_error(record.provider_type, entry["id"]))
    ]
    return {
        "id": record.id, "provider_type": record.provider_type,
        "base_url": record.base_url, "endpoint_identity": record.endpoint_identity,
        "wire_protocol": record.wire_protocol, "display_name": record.display_name,
        "models": byok_repository.current_catalog(record), "catalog_status": record.catalog_status,
        "unavailable_model_ids": excluded,
        "manual_model_efforts": {
            model: levels for model, levels in manual_model_efforts(
                record.provider_type, record.base_url, record.wire_protocol,
            ).items() if model not in excluded
        } if record.catalog_status != "ready" else {},
        "enabled": settings.custom_provider_endpoints_available or not custom,
    }


def _require_connection(owner_id, connection_id):
    record = byok_repository.get_connection(owner_id, connection_id)
    if record is None:
        raise HTTPException(404, detail={"code": "byok_connection_not_found"})
    return record


def _discovery(owner_id: str, provider_type: str, base_url: str | None, protocol: str, key: str) -> ModelCatalog:
    if is_user_defined_provider_endpoint(provider_type, base_url, protocol):
        if not settings.custom_provider_endpoints_available:
            raise HTTPException(403, detail={"code": "custom_provider_endpoints_disabled"})
        try:
            _check_custom_probe_limit(owner_id, "model_catalog")
        except HTTPException as exc:
            if exc.status_code != 429:
                raise
            return ModelCatalog([], "rate_limited")
    return discover_models(provider_type, base_url, protocol, key)


@router.get("/connections")
def list_byok_connections(current: User = Depends(require_model_user)):
    return [_connection_view(record) for record in byok_repository.list_connections(current.id)]


@router.post("/connections", status_code=201)
def add_byok_connection(request: CreateByokConnection, current: User = Depends(require_model_user)):
    master_key = settings.provider_encryption_key
    if not master_key:
        raise provider_encryption_not_configured_error(api_key_was_submitted=True)
    key = _validated_api_key(request.api_key)
    if not key:
        raise HTTPException(422, detail={"code": "expert_fields_blank"})
    base_url, identity, protocol = _validate_provider_request(
        request.provider_type, request.base_url, request.wire_protocol,
    )
    try:
        if is_user_defined_provider_endpoint(request.provider_type, base_url, protocol):
            from backend.db.session import session_scope
            # Avoid probing a service when this owner is already at capacity.
            with session_scope() as session:
                require_custom_provider_slot(session, current.id)
        catalog = _discovery(current.id, request.provider_type, base_url, protocol, key)
        record = byok_repository.create_connection(
            current.id, provider_type=request.provider_type, base_url=base_url, endpoint_identity=identity,
            protocol=protocol, display_name=(request.display_name or "").strip() or None,
            rpm=0, api_key=key, master_key=master_key, catalog=catalog,
        )
    except CustomProviderLimitReached as exc:
        raise HTTPException(409, detail={"code": "custom_provider_limit_reached"}) from exc
    return _connection_view(record)


def _save_connection(record, *, new_key: str | None, display_name: str | None, rpm: int):
    master_key = settings.provider_encryption_key
    if not master_key:
        raise provider_encryption_not_configured_error(api_key_was_submitted=bool(new_key))
    try:
        key = new_key or byok_repository.connection_key(record, master_key)
    except (ValueError, LookupError):
        raise HTTPException(422, detail={"code": "provider_credentials_unavailable"}) from None
    catalog = _discovery(record.owner_id, record.provider_type, record.base_url, record.wire_protocol, key)
    saved = byok_repository.update_connection(
        record, api_key=new_key, master_key=master_key, display_name=display_name, rpm=rpm, catalog=catalog,
    )
    if saved is None:
        raise HTTPException(409, detail={"code": "byok_connection_changed"})
    return _connection_view(saved)


@router.put("/connections/{connection_id}")
def edit_byok_connection(connection_id: str, request: EditByokConnection, current: User = Depends(require_model_user)):
    record = _require_connection(current.id, connection_id)
    return _save_connection(
        record, new_key=_validated_api_key(request.api_key or "") or None,
        display_name=(request.display_name or "").strip() or None, rpm=0,
    )


@router.post("/connections/{connection_id}/refresh")
def refresh_byok_connection(connection_id: str, current: User = Depends(require_model_user)):
    record = _require_connection(current.id, connection_id)
    return _save_connection(record, new_key=None, display_name=record.display_name, rpm=record.rpm)


@router.delete("/connections/{connection_id}")
def remove_byok_connection(connection_id: str, current: User = Depends(require_model_user)):
    try:
        removed = byok_repository.delete_connection(current.id, connection_id)
    except DefaultProviderReplacementRequired as exc:
        raise HTTPException(409, detail={"code": "expert_default_replacement_required"}) from exc
    if not removed:
        raise HTTPException(404, detail={"code": "byok_connection_not_found"})
    return {"status": "success"}


@router.post("/connections/{connection_id}/model")
def choose_byok_model(connection_id: str, request: ByokModelChoice, current: User = Depends(require_model_user)):
    if not settings.provider_encryption_key:
        raise provider_encryption_not_configured_error()
    record = _require_connection(current.id, connection_id)
    if is_user_defined_provider_endpoint(record.provider_type, record.base_url, record.wire_protocol):
        if not settings.custom_provider_endpoints_available:
            raise HTTPException(403, detail={"code": "custom_provider_endpoints_disabled"})
    model = request.model.strip()
    if not valid_model_id(model):
        raise HTTPException(422, detail={"code": "byok_model_invalid"})
    try:
        provider_id = byok_repository.bind_model(current.id, connection_id, model, request.reasoning_effort,
                                               save_preset=request.save_preset, name=request.name,
                                               rpm=request.rpm if request.save_preset else None,
                                               concurrency_limit=request.concurrency_limit if request.save_preset else None)
    except LookupError:
        raise HTTPException(404, detail={"code": "byok_connection_not_found"}) from None
    except ValueError as exc:
        code = str(exc)
        if code not in {"byok_model_not_listed", "byok_model_invalid", "byok_model_endpoint_unsupported",
                        "byok_effort_unsupported", "byok_model_disabled"}:
            raise
        raise HTTPException(422, detail={"code": code}) from None
    return {"provider_id": provider_id}


@router.post("/keys")
def add_key(
    request: AddKeyRequest,
    current: User = Depends(require_model_user),
    registry: ExpertRegistry = Depends(get_scoped_expert_registry),
):
    """Register or update a provider's API key."""
    api_key = _validated_api_key(request.api_key)
    model = request.model.strip()
    if not api_key or not model:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "expert_fields_blank"},
        )
    base_url, endpoint_identity, wire_protocol = _validate_provider_request(
        request.provider_type,
        request.base_url,
        request.wire_protocol,
        model=model,
    )
    config = ProviderConfig(
        provider_type=request.provider_type,
        api_key=api_key,
        model=model,
        base_url=base_url,
        endpoint_identity=endpoint_identity,
        wire_protocol=wire_protocol,
        enabled=True,
        display_name=(request.display_name.strip() if request.display_name else None),
        max_concurrent=initial_concurrency(request.rpm),
        rpm=request.rpm,
    )
    if not settings.provider_encryption_key:
        raise provider_encryption_not_configured_error(api_key_was_submitted=True)
    try:
        record = upsert_provider_config(
            current.id,
            config,
            master_key=settings.provider_encryption_key,
        )
    except CustomProviderLimitReached as exc:
        raise HTTPException(409, detail={"code": "custom_provider_limit_reached"}) from exc
    except IntegrityError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={"code": "expert_provider_conflict"},
        ) from exc
    stored = get_provider_config(current.id, record.id, master_key=settings.provider_encryption_key)
    if stored is None:
        raise HTTPException(404, detail="Provider not found")
    provider_id = registry.register(stored.config, provider_id=stored.id, stored=stored)
    return {
        "status": "success",
        "provider_id": provider_id,
        "base_url": base_url,
        "wire_protocol": wire_protocol,
        "verification_status": "unverified",
        "is_default": get_default_provider_id(current.id) == provider_id,
    }


@router.get("/available")
def list_available(
    current: User = Depends(get_task_user),
    registry: ExpertRegistry = Depends(get_scoped_expert_registry),
):
    """List all configured providers with redacted API keys.

    Each item contains: provider_id, provider_type, model, base_url, enabled,
    display_name, max_concurrent. The frontend dropdown uses provider_id as
    value and display_name as label.
    """
    if current.role not in {"teacher", "student"}:
        raise HTTPException(403)
    default_provider_id = resolve_owner_default_provider_id(current.id, registry)
    return [
        {
            **item,
            "is_default": item.get("provider_id") == default_provider_id,
        }
        for item in registry.list_configs()
    ]


@router.get("/catalog")
def provider_catalog(current: User = Depends(require_model_user)):
    """Return fixed, non-secret links used by the BYOK settings screen."""
    return [
        {
            **entry.public_dict(),
            "custom_base_url_enabled": settings.custom_provider_endpoints_available,
            # Backward-compatible UI field; new clients use the two explicit
            # capability/enabled fields above.
            "base_url_editable": (
                entry.custom_base_url_supported
                and settings.custom_provider_endpoints_available
            ),
        }
        for entry in PROVIDER_CATALOG_ENTRIES
    ]


@router.get("/stage-options")
def stage_provider_options(
    current: User = Depends(require_model_user),
    registry: ExpertRegistry = Depends(get_scoped_expert_registry),
):
    """List owner-visible task-stage routes without combining credentials."""
    return list_stage_provider_options(current.id, registry)


@router.post("/select")
def select_provider(
    request: SelectRequest,
    current: User = Depends(require_model_user),
    registry: ExpertRegistry = Depends(get_scoped_expert_registry),
):
    """Enable or disable a specific provider."""
    stored = (
        get_provider_config(
            current.id,
            request.provider_id,
            master_key=settings.provider_encryption_key,
        )
        if settings.provider_encryption_key
        else None
    )
    if request.enabled and stored and stored.selection_error:
        raise HTTPException(422, detail={"code": stored.selection_error})
    if (
        request.enabled
        and stored is not None
        and is_user_defined_provider_endpoint(
            stored.config.provider_type,
            stored.config.base_url,
            stored.config.wire_protocol,
        )
        and not settings.custom_provider_endpoints_available
    ):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail={"code": "custom_provider_endpoints_disabled"},
        )
    try:
        changed = set_provider_enabled(
            current.id,
            request.provider_id,
            request.enabled,
        )
    except DefaultProviderReplacementRequired as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "code": "default_provider_replacement_required",
                "provider_id": request.provider_id,
            },
        ) from exc
    if changed:
        return {
            "status": "success",
            "provider_id": request.provider_id,
            "enabled": request.enabled,
            "is_default": get_default_provider_id(current.id) == request.provider_id,
        }
    return {"status": "not_found", "message": f"Provider {request.provider_id} not found."}


@router.put("/default")
def set_default_provider(
    request: DefaultProviderRequest,
    current: User = Depends(require_model_user),
    registry: ExpertRegistry = Depends(get_scoped_expert_registry),
):
    """Set the single owner default used to prefill task stages and Ask."""
    provider = registry.get(request.provider_id)
    if getattr(provider, "is_shared_pool", False):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={"code": "default_provider_platform_managed"},
        )
    try:
        if provider is None:
            raise DefaultProviderNotEnabled(request.provider_id)
        provider_id = set_default_provider_id(current.id, request.provider_id)
    except DefaultProviderNotEnabled as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "default_provider_not_enabled",
                "provider_id": request.provider_id,
            },
        ) from exc
    return {"status": "success", "provider_id": provider_id, "is_default": True}


@router.put("/{provider_id}")
def update_provider(
    provider_id: str,
    request: UpdateKeyRequest,
    current: User = Depends(require_model_user),
    registry: ExpertRegistry = Depends(get_scoped_expert_registry),
):
    """Update one persisted BYOK entry without requiring the key again."""
    if not settings.provider_encryption_key:
        raise provider_encryption_not_configured_error(
            api_key_was_submitted=request.api_key is not None,
        )
    existing = get_provider_config(
        current.id,
        provider_id,
        master_key=settings.provider_encryption_key,
    )
    if existing is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Provider not found")
    model = request.model.strip()
    provided_key = _validated_api_key(request.api_key or "")
    if not provided_key and existing.selection_error == "provider_credentials_unavailable":
        raise HTTPException(422, detail={"code": existing.selection_error})
    if not model:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "expert_fields_blank"},
        )
    requested_protocol = (
        request.wire_protocol
        if "wire_protocol" in request.model_fields_set
        else existing.config.wire_protocol
    )
    base_url, endpoint_identity, wire_protocol = _validate_provider_request(
        existing.config.provider_type,
        request.base_url,
        requested_protocol,
        model=model,
    )
    config = ProviderConfig(
        provider_type=existing.config.provider_type,
        api_key=provided_key or existing.config.api_key,
        model=model,
        base_url=base_url,
        endpoint_identity=endpoint_identity,
        wire_protocol=wire_protocol,
        enabled=existing.config.enabled,
        display_name=(
            request.display_name.strip()
            if request.display_name and request.display_name.strip()
            else None
        ),
        max_concurrent=initial_concurrency(request.rpm),
        rpm=request.rpm,
    )
    try:
        updated = update_provider_config(
            current.id,
            provider_id,
            config,
            master_key=settings.provider_encryption_key,
        )
    except CustomProviderLimitReached as exc:
        raise HTTPException(409, detail={"code": "custom_provider_limit_reached"}) from exc
    except IntegrityError as exc:
        # Unique (owner, provider_type, model) conflicts are the only expected
        # persistence failure here. Keep the response stable and do not expose
        # driver text or encrypted-record details.
        logger.warning(
            "BYOK update failed; exception_type=%s",
            type(exc).__name__,
        )
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={"code": "expert_provider_conflict"},
        ) from exc
    if updated is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Provider not found")
    registry.register(config, provider_id=provider_id, stored=updated)
    return {
        "status": "success",
        "provider_id": provider_id,
        "wire_protocol": wire_protocol,
        "verification_status": "unverified",
    }


def _shared_probe_still_current(current, provider_id, config):
    from backend.db.session import session_scope
    from backend.db.shared_key_models import SharedKeyPool
    from backend.db.shared_image_repository import shared_image_fingerprint
    from backend.services.shared_keys import POOL_ID

    # A paid probe can exhaust the user's or key's balance and disappear
    # from the picker. Its result still belongs to the configuration it tested.
    with session_scope() as db:
        pool = db.get(SharedKeyPool, POOL_ID)
        if pool is not None and config.shared_pool_revision == pool.version:
            return True
    latest = _build_scoped_registry(current).get(provider_id)
    return bool(latest and getattr(latest, "is_shared_pool", False)
                and shared_image_fingerprint(latest.config) == shared_image_fingerprint(config))


@router.post("/{provider_id}/verify")
async def verify_provider(
    provider_id: str,
    current: User = Depends(require_model_user),
    registry: ExpertRegistry = Depends(get_scoped_expert_registry),
):
    """Perform one bounded verification call and return only a safe summary."""
    stored = (
        get_provider_config(
            current.id,
            provider_id,
            master_key=settings.provider_encryption_key,
        )
        if settings.provider_encryption_key
        else None
    )
    provider = registry.get(provider_id)
    shared = bool(getattr(provider, "is_shared_pool", False))
    if stored and stored.selection_error:
        raise HTTPException(422, detail={"code": stored.selection_error})
    if provider is None or (stored is None and not shared):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Provider not found")
    shared_snapshot = None
    if shared:
        _check_custom_probe_limit(current.id, "verify_text")
        from backend.db.shared_image_repository import shared_text_evidence
        shared_snapshot = shared_text_evidence(current.id, provider.config, start_probe=True)
        if shared_snapshot.updated_at is None:
            raise HTTPException(409, detail={"code": "expert_verification_stale"})
    config = provider.config if shared else stored.config
    if is_user_defined_provider_endpoint(
        config.provider_type,
        config.base_url,
        config.wire_protocol,
    ):
        if not settings.custom_provider_endpoints_available:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                detail={"code": "custom_provider_endpoints_disabled"},
            )
        if not shared:
            _check_custom_probe_limit(current.id, "verify_text")

    if not shared:
        # The dependency's registry may predate a key/model edit. Bind the
        # request and the result write to the same configuration revision.
        provider = build_configured_provider(config.model_copy(update={"scheduling_owner": current.id}), stored=stored)
    started_at = time.time()

    def persist_verification(state: str, checked_at: float, error_code: str | None = None) -> bool:
        if shared:
            from backend.db.shared_image_repository import set_shared_text_evidence
            if not _shared_probe_still_current(current, provider_id, config):
                return False
            if not set_shared_text_evidence(current.id, shared_snapshot, status=state,
                    checked_at=checked_at, reason=error_code):
                raise HTTPException(409, detail={"code": "expert_verification_superseded"})
            return True
        saved = set_provider_verification(current.id, provider_id, verification_status=state,
            checked_at=started_at, error_code=error_code, expected_updated_at=stored.updated_at,
            previous_checked_at=stored.last_checked_at)
        if not saved and provider_revision_matches(current.id, provider_id, stored.updated_at):
            raise HTTPException(409, detail={"code": "expert_verification_superseded"})
        return saved

    try:
        validate_provider_api_key(config.api_key)
        timeout_seconds = max(
            5,
            min(
                int(settings.llm_timeout),
                int(settings.custom_provider_verification_timeout_seconds),
            ),
        )
        response = await asyncio.wait_for(
            provider.ainvoke([HumanMessage(content="Reply with exactly OK.")], **({"max_output_tokens": 256} if shared else {})),
            timeout=timeout_seconds,
        )
        if getattr(response, "refusal_code", None) or getattr(response, "finish_reason", None) == "refused":
            raise ProviderRequestError("expert_verification_response_refused")
        if getattr(response, "finish_reason", None) == "length":
            raise ProviderRequestError("expert_verification_response_truncated")
        if not isinstance(response.content, str) or not response.content.strip():
            raise ProviderRequestError("expert_verification_empty_response")
    except Exception as exc:
        error_code = _verification_error_code(exc)
        persisted = persist_verification("failed", time.time(), error_code)
        if not persisted:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail={"code": "expert_verification_stale"},
            ) from exc
        logger.warning(
            "BYOK verification failed; provider_type=%s exception_type=%s code=%s",
            provider.provider_type,
            type(exc).__name__,
            error_code,
        )
        raise HTTPException(
            _verification_http_status(error_code),
            detail={"code": error_code, "provider_id": provider_id},
        ) from exc
    checked_at = time.time() if shared else started_at
    persisted = persist_verification("verified", checked_at)
    if not persisted:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={"code": "expert_verification_stale"},
        )
    return {
        "status": "success",
        "provider_id": provider_id,
        "verification_status": "verified",
        "last_checked_at": datetime.fromtimestamp(
            checked_at, tz=timezone.utc
        ).isoformat(),
        "verified_at": datetime.fromtimestamp(
            checked_at, tz=timezone.utc
        ).isoformat(),
    }


@router.post("/{provider_id}/verify-image")
async def verify_provider_image(
    provider_id: str,
    current: User = Depends(require_model_user),
    registry: ExpertRegistry = Depends(get_scoped_expert_registry),
):
    """One opt-in image request using the saved endpoint/protocol/model/key."""
    stored = get_provider_config(current.id, provider_id, master_key=settings.provider_encryption_key) if settings.provider_encryption_key else None
    if stored and stored.selection_error:
        raise HTTPException(422, detail={"code": stored.selection_error})
    shared = bool(getattr(registry.get(provider_id), "is_shared_pool", False))
    if shared:
        # Rebuild from current platform settings, retaining the owner-bound
        # quota guard. Users cannot supply/override shared endpoints or keys.
        registry = _build_scoped_registry(current)
        provider = registry.get(provider_id)
        if provider is None or not getattr(provider, "is_shared_pool", False):
            raise HTTPException(404, detail="Provider not found")
    else:
        if stored is None or registry.get(provider_id) is None:
            raise HTTPException(404, detail="Provider not found")
        provider = build_configured_provider(stored.config.model_copy(update={
            "scheduling_owner": current.id,
        }), stored=stored)
    if is_user_defined_provider_endpoint(provider.config.provider_type, provider.config.base_url, provider.config.wire_protocol):
        if not settings.custom_provider_endpoints_available:
            raise HTTPException(403, detail={"code": "custom_provider_endpoints_disabled"})
    _check_custom_probe_limit(current.id, "verify_image")
    # A user may explicitly recheck previously rejected input. No automatic
    # retries or alternative model/endpoint; use the existing image serializer.
    pixels, answer = make_image_challenge()
    state, reason = "inconclusive", "image_probe_answer_incorrect"
    try:
        validate_provider_api_key(provider.config.api_key)
        response = await asyncio.wait_for(provider.ainvoke_vision(
            IMAGE_CHALLENGE_PROMPT, [VisionImage(data=pixels, media_type="image/png")],
            # Some compatible models include reasoning in the output budget.
            # Keep the single optional probe bounded without clipping a short answer.
            max_output_tokens=256,
        ), timeout=max(5, min(int(settings.llm_timeout), int(settings.custom_provider_verification_timeout_seconds))))
        if response.content.strip() == answer:
            state, reason = "passed", "image_probe_answer_correct"
        elif getattr(response, "finish_reason", None) == "length":
            reason = "image_probe_response_truncated"
    except Exception as exc:
        if is_explicit_image_rejection(exc):
            state, reason = "unsupported", "provider_vision_not_supported"
        else:
            reason = _verification_error_code(exc)
    checked_at = time.time()
    if shared:
        current_config = _shared_probe_still_current(current, provider_id, provider.config)
        if current_config and state == "passed":
            from backend.db.shared_image_repository import record_shared_image_pass
            record_shared_image_pass(current.id, provider_id, provider.config, checked_at)
    elif state == "passed":
        current_config = record_image_pass(current.id, provider_id, stored.updated_at, checked_at)
    else:
        current_config = provider_revision_matches(current.id, provider_id, stored.updated_at)
    if not current_config:
        raise HTTPException(409, detail={"code": "expert_verification_stale"})
    return {"provider_id": provider_id, "image_capability_status": state,
            "image_checked_at": datetime.fromtimestamp(checked_at, tz=timezone.utc).isoformat(),
            "image_reason": reason}


@router.delete("/{provider_id}")
def remove_provider(
    provider_id: str,
    current: User = Depends(require_model_user),
    registry: ExpertRegistry = Depends(get_scoped_expert_registry),
):
    """Remove a provider entirely."""
    try:
        existed = delete_provider_config(current.id, provider_id)
    except DefaultProviderReplacementRequired as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "code": "default_provider_replacement_required",
                "provider_id": provider_id,
            },
        ) from exc
    if existed:
        return {"status": "success", "message": f"Provider {provider_id} removed."}
    return {"status": "not_found", "message": f"Provider {provider_id} not found."}


def _verification_error_code(exc: Exception) -> str:
    exception_chain: list[BaseException] = []
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        exception_chain.append(current)
        current = current.__cause__

    for item in exception_chain:
        if isinstance(item, UnicodeEncodeError):
            return "expert_verification_encoding_error"
        # Google's SDK uses `code` and a structured error body, not status_code.
        # Classify known reasons without returning the provider's raw message.
        body = getattr(item, "details", None)
        error = body.get("error", body) if isinstance(body, dict) else None
        if isinstance(error, dict):
            if error.get("code") == 400 and error.get("message") == "User location is not supported for the API use.":
                return "expert_verification_region_unsupported"
            details = error.get("details", [])
            if isinstance(details, list) and any(
                isinstance(detail, dict) and detail.get("reason") in {
                    "API_KEY_INVALID", "API_KEY_EXPIRED", "API_KEY_SERVICE_BLOCKED",
                }
                for detail in details
            ):
                return "expert_verification_auth_failed"
        if isinstance(item, ProviderEndpointError):
            return item.code
        if isinstance(item, ProviderRequestError):
            return {
                "provider_auth_failed": "expert_verification_auth_failed",
                "provider_model_or_endpoint_not_found": "expert_verification_model_not_found",
                "provider_rate_limited": "expert_verification_rate_limited",
                "provider_timeout": "expert_verification_timeout",
                "provider_unreachable": "expert_verification_connection_failed",
            }.get(item.code, item.code)

    timeout_types: tuple[type[BaseException], ...] = (
        asyncio.TimeoutError,
        TimeoutError,
    )
    connection_types: tuple[type[BaseException], ...] = (ConnectionError, OSError)
    try:
        import httpx

        timeout_types += (httpx.TimeoutException,)
        connection_types += (httpx.TransportError,)
    except ImportError:  # pragma: no cover - httpx is a runtime dependency
        pass
    try:
        from openai import APIConnectionError, APITimeoutError

        timeout_types += (APITimeoutError,)
        connection_types += (APIConnectionError,)
    except ImportError:  # pragma: no cover - OpenAI adapter is optional
        pass
    try:
        from anthropic import APIConnectionError as AnthropicAPIConnectionError
        from anthropic import APITimeoutError as AnthropicAPITimeoutError

        timeout_types += (AnthropicAPITimeoutError,)
        connection_types += (AnthropicAPIConnectionError,)
    except ImportError:  # pragma: no cover - Anthropic adapter is optional
        pass

    if any(isinstance(item, timeout_types) for item in exception_chain):
        return "expert_verification_timeout"
    # AnyIO can retain SSLWantReadError while a timed-out read is cancelled.
    # Classify the actual timeout before interpreting its SSL I/O context.
    if any(isinstance(item, ssl.SSLError) and not isinstance(item, (ssl.SSLWantReadError, ssl.SSLWantWriteError)) for item in exception_chain):
        return "provider_endpoint_tls_failed"
    status_code = next(
        (
            getattr(item, "status_code", None)
            or getattr(getattr(item, "response", None), "status_code", None)
            or (getattr(item, "code", None) if isinstance(getattr(item, "code", None), int) else None)
            for item in exception_chain
            if (
                getattr(item, "status_code", None) is not None
                or getattr(getattr(item, "response", None), "status_code", None)
                is not None
                or isinstance(getattr(item, "code", None), int)
            )
        ),
        None,
    )
    if isinstance(status_code, int) and 300 <= status_code < 400:
        return "provider_endpoint_redirect_blocked"
    if status_code in {401, 403}:
        return "expert_verification_auth_failed"
    if status_code == 404:
        return "expert_verification_model_not_found"
    if status_code == 429:
        return "expert_verification_rate_limited"
    try:
        import httpx

        if any(isinstance(item, httpx.RemoteProtocolError) for item in exception_chain):
            return "provider_endpoint_protocol_mismatch"
    except ImportError:  # pragma: no cover
        pass
    if any(isinstance(item, connection_types) for item in exception_chain):
        return "expert_verification_connection_failed"
    return "expert_verification_provider_error"


def _verification_http_status(error_code: str) -> int:
    if error_code in {"expert_verification_rate_limited", "shared_pool_daily_limit_reached", "shared_pool_sol_daily_limit_reached", "shared_pool_weekly_limit_reached", "shared_pool_budget_pending"}:
        return status.HTTP_429_TOO_MANY_REQUESTS
    if error_code in {
        "expert_verification_timeout",
        "expert_verification_connection_failed",
        "provider_endpoint_dns_failed",
        "shared_pool_usage_unavailable",
        "shared_pool_billing_unavailable",
    }:
        return status.HTTP_503_SERVICE_UNAVAILABLE
    if error_code.startswith("provider_endpoint_") or error_code == "shared_pool_request_too_large":
        return status.HTTP_422_UNPROCESSABLE_ENTITY
    return status.HTTP_502_BAD_GATEWAY
