"""
ExpertRegistry: BYOK (Bring Your Own Key) expert management.

Users configure their own API keys for different providers via /experts/* endpoints.
The grading pipeline queries ExpertRegistry.list_available() to decide whether
to run single-expert or multi-expert grading.

In-memory for now (matches current state pattern in dependencies.py).
Swap to persistent storage (SQLite, Redis) later without changing callers.
"""
from __future__ import annotations
from backend.llm.image_capability import can_attempt_images

import hmac
import logging
from functools import partial
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Dict, List, Optional, Any
from threading import Lock
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, status
from langchain_core.messages import HumanMessage

from backend.config import settings
from backend.llm.concurrency import initial_concurrency, quota_key
from backend.llm.endpoint_policy import (
    ProviderEndpointError,
    is_user_defined_provider_endpoint,
)
from backend.models import ProviderConfig
from backend.llm.providers import BaseProvider, LLMResponse, ProviderRequestError, VisionImage, build_provider, endpoint_key
from backend.llm.provider_catalog import (
    PROVIDER_CATALOG_BY_TYPE,
    effective_wire_protocol,
)

if TYPE_CHECKING:
    from backend.db.provider_repository import StoredProviderConfig

logger = logging.getLogger(__name__)


def build_configured_provider(config: ProviderConfig, *, stored: StoredProviderConfig | None,
                              shared_pool: bool = False) -> BaseProvider:
    """Attach the admission identity to the same snapshot that will send the request."""
    from backend.db.provider_repository import record_adaptive_limits, record_shared_adaptive_limits

    if error := getattr(stored, "selection_error", None):
        raise ProviderRequestError(error, status_code=422)
    provider = build_provider(config)
    if stored is not None:
        owner = config.scheduling_owner
        connection_id = config.byok_connection_id
        source_id = f"connection:{connection_id}" if connection_id else stored.id
        revision = stored.connection_updated_at if connection_id else stored.updated_at
        provider._adaptive_source = (owner, source_id)
        provider._adaptive_binding = (
            f"{owner}:{source_id}", stored.adaptive_limits, revision,
            partial(record_adaptive_limits, owner, connection_id or stored.id,
                    expected_updated_at=revision, connection=bool(connection_id)),
        )
    elif shared_pool:
        # All owners using these platform credentials share one durable estimate.
        # Keep the scheduler's raw quota digest out of persistent storage.
        key = quota_key(config, endpoint_key(config))
        fingerprint = hmac.digest(settings.jwt_secret.encode(), f"platform-admission:{key}".encode(), "sha256").hex()
        provider._adaptive_source = (None, fingerprint)
        provider._adaptive_binding = (
            f"platform:{fingerprint}", None, 0.0, partial(record_shared_adaptive_limits, fingerprint),
        )
    return provider


def provider_encryption_not_configured_error(
    *,
    api_key_was_submitted: bool = False,
) -> HTTPException:
    """Return the stable, environment-safe BYOK master-key error."""
    if settings.runtime_environment == "production":
        message = (
            "Service configuration is temporarily unavailable. Contact an "
            "administrator."
        )
    else:
        message = (
            "Server BYOK encryption is not configured. Set "
            "SMARTAI_PROVIDER_ENCRYPTION_KEY to a private random value and "
            "restart the backend."
        )
    if api_key_was_submitted:
        message = f"{message} This API key was not saved."
    return HTTPException(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={
            "code": "provider_encryption_not_configured",
            "message": message,
        },
    )


def _iso_utc_timestamp(value: object) -> str | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()


class SharedPoolLimitError(ProviderRequestError):
    """Stable non-retryable shared admission or settlement error."""

    retryable = False


# Admission units, not measured vendor tokens: keep length/4 for text and
# reserve a fixed image allowance without serializing/counting base64 bytes.
_SHARED_IMAGE_INPUT_ESTIMATE = 1024


def _shared_input_estimate(messages: List[Any], *, image_count: int = 0) -> int:
    characters = 0
    for message in messages:
        content = getattr(message, "content", "")
        if not isinstance(content, list):
            characters += len(str(content))
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") in {"image_url", "image"}:
                image_count += 1
            elif isinstance(block, dict) and block.get("type") == "text":
                characters += len(str(block.get("text", "")))
            else:
                characters += len(str(block))
    return max(1, characters // 4) + image_count * _SHARED_IMAGE_INPUT_ESTIMATE


class _SharedPoolUsageLimiter:
    def consume(self, owner_id: str, messages: List[Any], *, image_count: int = 0, sol: bool = False) -> None:
        from backend.services.model_quota import admit_model_call, ModelQuotaError
        estimate = _shared_input_estimate(messages, image_count=image_count)
        try:
            admit_model_call(owner_id, "shared", estimated_input_tokens=estimate, shared_sol=sol)
        except ModelQuotaError as exc:
            raise SharedPoolLimitError(str(exc)) from None


_shared_pool_usage = _SharedPoolUsageLimiter()


SHARED_OPENAI_MODELS = ("gpt-6-luna", "gpt-6.1-terra", "gpt-6.1-sol")


def shared_provider_configs(*, frontier_demo: bool = False, owner=None) -> list[ProviderConfig]:
    """One source for environment credentials, registry seeding and fingerprints."""
    if not frontier_demo and settings.shared_pool_quota_mode == "weekly_usd":
        from backend.services.shared_connections import published_configs
        return published_configs(owner)
    if not frontier_demo and not settings.legacy_shared_daily_replay:
        return []
    configs = []
    # Demo must never discover or fall back to the registered-teacher pool.
    provider_types = ("gemini",) if frontier_demo else ("openai",)
    for provider_type in provider_types:
        api_key = getattr(settings, provider_type + "_api_key")
        if not frontier_demo:
            from backend.services.shared_keys import pool_identity
            identity = pool_identity()
            if identity is not None:
                api_key = identity
        if not api_key or (provider_type == "openai" and api_key == "YOUR_API_KEY_HERE"):
            continue
        models = (getattr(settings, provider_type + "_model"),) if frontier_demo else SHARED_OPENAI_MODELS
        for model in models:
            configs.append(ProviderConfig(
                provider_type=provider_type, api_key=api_key, model=model,
                base_url=getattr(settings, provider_type + "_api_base", None),
            ))
    return configs


class _GuardedSharedProvider:
    """Owner-bound provider proxy that charges every shared invocation."""

    is_shared_pool = True

    def __init__(self, provider: BaseProvider, owner_id: str, *, frontier_demo: bool = False) -> None:
        self._provider = provider
        self._owner_id = owner_id
        self._frontier_demo = frontier_demo
        self.provider_id = provider.provider_id
        managed = getattr(provider.config, "shared_model_id", None)
        self.provider_type = "platform" if managed else provider.provider_type
        self.model = provider.config.display_name if managed else provider.model
        self.config = provider.config

    @property
    def preparation_identity(self):
        # get()/list_available() create fresh guards for the same runtime model.
        return getattr(self._provider, "preparation_identity", self._provider)

    def _admit(self, messages: List[Any], *, image_count: int = 0) -> None:
        if self._frontier_demo:
            from backend.services.frontier_demo import admit_model_call
            admit_model_call(self._owner_id, _shared_input_estimate(messages, image_count=image_count))
            return
        if not settings.shared_pool_enabled:
            raise SharedPoolLimitError("shared_pool_disabled")
        if not settings.legacy_shared_daily_replay:
            raise SharedPoolLimitError("shared_pool_billing_unavailable")
        from backend.services.shared_keys import pool_identity
        if pool_identity() is not None:
            raise SharedPoolLimitError("shared_pool_billing_unavailable")
        _shared_pool_usage.consume(self._owner_id, messages, image_count=image_count,
                                   sol=self.provider_type == "openai" and self.model == "gpt-6.1-sol")

    async def ainvoke(self, messages: List[Any], *, max_output_tokens: int | None = None) -> LLMResponse:
        if not self._frontier_demo and settings.shared_pool_quota_mode == "weekly_usd":
            if not settings.shared_pool_enabled:
                raise SharedPoolLimitError("shared_pool_disabled")
            from backend.llm.shared_weekly import invoke_weekly
            from backend.services.model_quota import ModelQuotaError
            try:
                return await invoke_weekly(self._provider, self._owner_id, messages, max_output_tokens=max_output_tokens)
            except ModelQuotaError as exc:
                raise SharedPoolLimitError(str(exc)) from None
        if not self._frontier_demo and not settings.legacy_shared_daily_replay:
            raise SharedPoolLimitError("shared_pool_billing_unavailable")
        self._admit(messages)
        options = {} if max_output_tokens is None else {"max_output_tokens": max_output_tokens}
        return await self._provider.ainvoke(messages, **options)

    async def ainvoke_vision(self, prompt: str, images: List[VisionImage], *, max_output_tokens: int | None = None) -> LLMResponse:
        if not self._frontier_demo and not settings.legacy_shared_daily_replay:
            from backend.llm.providers import _build_vision_messages, _validate_output_limit
            from backend.llm.image_capability import is_explicit_image_rejection
            if not self._provider.can_attempt_vision:
                raise ProviderRequestError("provider_vision_not_supported", status_code=400)
            if not images:
                raise ValueError("ainvoke_vision requires at least one image.")
            _validate_output_limit(max_output_tokens)
            try:
                return await self.ainvoke(_build_vision_messages(prompt, images), max_output_tokens=max_output_tokens)
            except Exception as exc:
                if is_explicit_image_rejection(exc):
                    self._provider._record_image_rejection()
                    raise ProviderRequestError("provider_vision_not_supported", status_code=400) from exc
                raise
        self._admit([HumanMessage(content=prompt)], image_count=len(images))
        options = {} if max_output_tokens is None else {"max_output_tokens": max_output_tokens}
        # Delegate on the underlying instance: its internal self.ainvoke and
        # SDK retries belong to this admission, rather than charging again.
        return await self._provider.ainvoke_vision(prompt, images, **options)

    def __getattr__(self, name: str):
        return getattr(self._provider, name)


class ExpertRegistry:
    """
    Registry of configured LLM providers ("experts").
    Thread-safe because FastAPI may dispatch across multiple threads.
    """

    def __init__(
        self,
        *,
        seed_from_settings: bool = True,
        shared_owner_id: Optional[str] = None,
        frontier_demo: bool = False,
    ) -> None:
        self._providers: Dict[str, BaseProvider] = {}  # keyed by provider_id
        self._configs: Dict[str, ProviderConfig] = {}  # keyed by provider_id
        self._verification: Dict[str, Dict[str, object]] = {}
        self._shared_ids: set[str] = set()
        self._lock = Lock()
        self._shared_owner_id = shared_owner_id
        self._frontier_demo = bool(frontier_demo and settings.frontier_demo_enabled)
        seed_shared = bool(
            seed_from_settings and (settings.shared_pool_enabled or self._frontier_demo)
        )
        if seed_shared:
            self._seed_from_settings()

    def _seed_from_settings(self) -> None:
        """Seed server-managed presets; owner records are registered separately."""
        for config in shared_provider_configs(frontier_demo=self._frontier_demo, owner=self._shared_owner_id):
            self._register_shared_setting(config)

    def _register_shared_setting(self, config: ProviderConfig) -> None:
        try:
            custom_route = is_user_defined_provider_endpoint(
                config.provider_type,
                config.base_url,
                config.wire_protocol,
            )
        except ProviderEndpointError as exc:
            logger.error(
                "Skipped shared provider with an invalid endpoint; "
                "provider_type=%s code=%s",
                config.provider_type,
                exc.code,
            )
            return
        if custom_route and not (config.shared_model_id and settings.custom_provider_endpoints_available):
            logger.error(
                "Skipped shared provider with a user-defined route; provider_type=%s",
                config.provider_type,
            )
            return
        provider_id = self.register(config, shared_pool=True, managed=bool(config.shared_model_id))
        if self._shared_owner_id and self._shared_owner_id != "anonymous":
            from backend.db.shared_image_repository import shared_image_evidence, record_shared_image_rejection
            snapshot = shared_image_evidence(self._shared_owner_id, config)
            provider = self._providers[provider_id]
            provider.config.image_capability_status = snapshot.status
            provider.config.image_checked_at = snapshot.checked_at
            provider.config.image_reason = snapshot.reason
            provider._image_rejection_recorder = partial(record_shared_image_rejection, self._shared_owner_id, snapshot)
            text = shared_image_evidence(self._shared_owner_id, config, text_probe=True)
            self._verification[provider_id] = {
                "verification_status": text.status,
                "last_checked_at": text.checked_at,
                "verified_at": text.checked_at if text.status == "verified" else None,
                "verification_error_code": text.reason,
            }

    def register(
        self,
        config: ProviderConfig,
        provider_id: str | None = None,
        *,
        stored: StoredProviderConfig | None = None,
        verification_status: str = "unverified",
        last_checked_at: float | None = None,
        verification_error_code: str | None = None,
        shared_pool: bool = False,
        managed: bool = False,
    ) -> str:
        """Register or update a provider. Returns its provider_id."""
        custom_route = is_user_defined_provider_endpoint(
            config.provider_type,
            config.base_url,
            config.wire_protocol,
        )
        if shared_pool and custom_route and not managed:
            raise ValueError("custom_provider_shared_pool_not_allowed")
        selection_error = getattr(stored, "selection_error", None)
        if selection_error:
            # Keep the saved ID visible for replacement. Never invoke a former
            # effort with the vendor default or send it on an incompatible route.
            config = config.model_copy(update={"enabled": False})
            verification_status, verification_error_code = "failed", selection_error
            last_checked_at = None
        if selection_error or (custom_route and not settings.custom_provider_endpoints_available):
            registry_id = provider_id or f"{config.provider_type}:{config.model}"
            with self._lock:
                self._providers.pop(registry_id, None)
                self._configs[registry_id] = config
                self._verification[registry_id] = {
                    "verification_status": verification_status,
                    "last_checked_at": last_checked_at,
                    "verified_at": (
                        last_checked_at
                        if verification_status == "verified"
                        else None
                    ),
                    "verification_error_code": verification_error_code,
                }
            return registry_id
        config = config.model_copy(update={
            "scheduling_owner": self._shared_owner_id or "anonymous",
        })
        provider = build_configured_provider(config, stored=stored, shared_pool=shared_pool)
        registry_id = provider_id or provider.provider_id
        with self._lock:
            if shared_pool:
                self._shared_ids.add(registry_id)
            else:
                self._shared_ids.discard(registry_id)
            self._providers[registry_id] = provider
            self._configs[registry_id] = config
            self._verification[registry_id] = {
                "verification_status": verification_status,
                "last_checked_at": last_checked_at,
                "verified_at": (
                    last_checked_at if verification_status == "verified" else None
                ),
                "verification_error_code": verification_error_code,
            }
        logger.info("Registered expert configuration; provider_type=%s", config.provider_type)
        return registry_id

    def unregister(self, provider_id: str) -> bool:
        """Remove an expert. Returns True if it existed."""
        with self._lock:
            existed = provider_id in self._providers
            self._providers.pop(provider_id, None)
            self._configs.pop(provider_id, None)
            self._verification.pop(provider_id, None)
            self._shared_ids.discard(provider_id)
        if existed:
            logger.info(f"Unregistered expert: {provider_id}")
        return existed

    def get(self, provider_id: str) -> Optional[BaseProvider]:
        """Look up one provider while honoring the production kill switch."""
        with self._lock:
            provider = self._providers.get(provider_id)
            if (
                provider is not None
                and is_user_defined_provider_endpoint(
                    self._configs[provider_id].provider_type,
                    self._configs[provider_id].base_url,
                    self._configs[provider_id].wire_protocol,
                )
                and not settings.custom_provider_endpoints_available
            ):
                provider = None
        return self._guard_shared(provider)

    def list_available(self) -> List[BaseProvider]:
        """Return all enabled providers. Order is deterministic (sorted by provider_id)."""
        with self._lock:
            available = sorted(
                [
                    provider
                    for provider_id, provider in self._providers.items()
                    if self._is_text_available_unlocked(provider_id)
                ],
                key=lambda p: p.provider_id,
            )
        return [self._guard_shared(provider) for provider in available]

    def _is_text_available_unlocked(self, provider_id: str) -> bool:
        config = self._configs[provider_id]
        return bool(
            config.enabled
            and (
                not is_user_defined_provider_endpoint(
                    config.provider_type,
                    config.base_url,
                    config.wire_protocol,
                )
                or settings.custom_provider_endpoints_available
            )
        )

    def _guard_shared(self, provider: Optional[BaseProvider]):
        if provider is None or self._registry_id_for_provider(provider) not in self._shared_ids:
            return provider
        return _GuardedSharedProvider(provider, self._shared_owner_id or "anonymous", frontier_demo=self._frontier_demo)

    def _registry_id_for_provider(self, provider: BaseProvider) -> str | None:
        target = (
            provider._provider
            if isinstance(provider, _GuardedSharedProvider)
            else provider
        )
        with self._lock:
            return next(
                (
                    provider_id
                    for provider_id, registered in self._providers.items()
                    if registered is target
                ),
                None,
            )

    def list_enabled_configs(self) -> List[ProviderConfig]:
        """Trusted backend-only view used by the owner-scoped RAG embedder."""
        return list(self._embedding_eligible_configs_by_id().values())

    def _embedding_eligible_configs_by_id(self) -> Dict[str, ProviderConfig]:
        """Return exact provider-record mappings that may receive embeddings.

        Keeping the stable record id in this internal view prevents a selected
        custom route from being confused with an official configuration that
        happens to use the same provider type and model name.
        """
        with self._lock:
            return {
                provider_id: config.model_copy(deep=True)
                for provider_id, config in self._configs.items()
                if self._is_text_available_unlocked(provider_id)
                and provider_id not in self._shared_ids
                and not is_user_defined_provider_endpoint(
                    config.provider_type,
                    config.base_url,
                    config.wire_protocol,
                )
            }

    def uses_shared_pool(self) -> bool:
        return bool(self._shared_ids)

    def is_shared(self, provider_id: str) -> bool:
        return provider_id in self._shared_ids

    def list_configs(self) -> List[Dict[str, object]]:
        """Return redacted config dicts (api_key stripped) for UI listing.

        Each dict includes the registry-known `provider_id` and resolved
        `display_name` so the frontend dropdown can label items without having
        to re-derive the id.
        """
        with self._lock:
            base_labels: dict[str, str] = {}
            label_counts: dict[str, int] = {}
            endpoint_descriptors: dict[str, str] = {}
            protocols: dict[str, str] = {}
            protocol_labels = {
                "openai_chat_completions": "OpenAI Chat Completions",
                "anthropic_messages": "Anthropic Messages",
                "gemini_generate_content": "Gemini generateContent",
            }
            for provider_id, config in self._configs.items():
                entry = PROVIDER_CATALOG_BY_TYPE.get(config.provider_type)
                provider_label = entry.display_name if entry else config.provider_type
                label = (
                    (config.display_name or "").strip()
                    or f"{provider_label} · {config.model}"
                )
                if config.reasoning_effort:
                    label += f" · {config.reasoning_effort}"
                base_labels[provider_id] = label
                label_key = label.casefold()
                label_counts[label_key] = label_counts.get(label_key, 0) + 1
                protocol = effective_wire_protocol(
                    config.provider_type,
                    config.wire_protocol,
                )
                protocols[provider_id] = protocol
                identity = (
                    config.endpoint_identity
                    or (entry.default_base_url if entry else config.base_url)
                    or ""
                )
                parsed = urlsplit(identity)
                endpoint_label = f"{parsed.hostname or identity}{parsed.path.rstrip('/')}"
                endpoint_descriptors[provider_id] = (
                    f"{endpoint_label} · {protocol_labels.get(protocol, protocol)}"
                )

            candidate_labels = {
                provider_id: (
                    base_labels[provider_id]
                    if label_counts[base_labels[provider_id].casefold()] == 1
                    else f"{base_labels[provider_id]} · {endpoint_descriptors[provider_id]}"
                )
                for provider_id in self._configs
            }
            candidate_counts: dict[str, int] = {}
            for label in candidate_labels.values():
                key = label.casefold()
                candidate_counts[key] = candidate_counts.get(key, 0) + 1

            out: List[Dict[str, object]] = []
            for pid, c in self._configs.items():
                shared = pid in self._shared_ids
                verification = self._verification.get(pid, {})
                # Live image evidence belongs to this owner's adapter. Keep
                # the original config for frozen workflow serialization.
                provider = self._providers.get(pid)
                image_config = provider.config if provider is not None else c
                # Fixed platform names stay short even beside a same-model
                # BYOK; only owner configurations need route/ID disambiguation.
                resolved_display_name = base_labels[pid] if shared and not c.shared_model_id else candidate_labels[pid]
                if (not shared or c.shared_model_id) and candidate_counts[resolved_display_name.casefold()] > 1:
                    resolved_display_name = (
                        f"{resolved_display_name} · {pid[-8:]}"
                    )
                out.append({
                    "provider_id": pid,
                    "provider_type": c.provider_type,
                    "model": c.model,
                    "byok_connection_id": c.byok_connection_id,
                    "reasoning_effort": c.reasoning_effort,
                    "base_url": c.base_url,
                    "endpoint_identity": c.endpoint_identity,
                    "endpoint_descriptor": endpoint_descriptors[pid],
                    "wire_protocol": protocols[pid],
                    "enabled": self._is_text_available_unlocked(pid),
                    "display_name": resolved_display_name,
                    "configured_display_name": c.display_name,
                    "resolved_display_name": resolved_display_name,
                    # Expose the automatic starting estimate even for records
                    # saved when concurrency was a manual field (usually 5).
                    "max_concurrent": initial_concurrency(c.rpm),
                    "concurrency_mode": "automatic",
                    "rpm": c.rpm,
                    "scope": "shared" if shared else "owner",
                    "is_shared": shared,
                    "editable": not shared and c.byok_connection_id is None,
                    "supports_vision": getattr(provider, "supports_vision", None),
                    "image_capability_status": image_config.image_capability_status,
                    "image_checked_at": _iso_utc_timestamp(image_config.image_checked_at),
                    "image_reason": image_config.image_reason,
                    "verification_status": verification.get("verification_status", "unverified"),
                    "last_checked_at": _iso_utc_timestamp(
                        verification.get("last_checked_at")
                    ),
                    "verified_at": _iso_utc_timestamp(
                        verification.get("verified_at")
                    ),
                    "verification_error_code": verification.get(
                        "verification_error_code"
                    ),
                })
                if c.shared_model_id:
                    label = c.display_name + (f" · {c.reasoning_effort}" if c.reasoning_effort else "")
                    out[-1].update(provider_type="platform", model=c.display_name, base_url=None, endpoint_identity=None,
                                   endpoint_descriptor=None, wire_protocol=None, display_name=label,
                                   configured_display_name=c.display_name, resolved_display_name=label)
            return out

    def select(
        self,
        provider_ids: List[str],
        *,
        primary_provider_id: str,
    ) -> "ExpertRegistryView":
        """Return a credential-free view restricted to an approved run setup.

        Providers stay owned by this registry; the view only controls which
        ids the grading algorithm can enumerate and which one is primary.
        """
        unique_ids = list(dict.fromkeys(provider_ids))
        if primary_provider_id not in unique_ids:
            raise ValueError("primary_provider_not_selected")
        configs = {str(item["provider_id"]): item for item in self.list_configs()}
        if any(
            provider_id not in configs or not configs[provider_id].get("enabled")
            for provider_id in unique_ids
        ):
            raise ValueError("provider_not_enabled")
        return ExpertRegistryView(
            self,
            unique_ids,
            primary_provider_id=primary_provider_id,
        )

    def count(self) -> int:
        """Number of available experts."""
        return len(self.list_available())

    def pick_default(self) -> Optional[BaseProvider]:
        """Prefer an owner configuration; otherwise use the platform default."""
        available = self.list_available()
        owned = [provider for provider in available if not getattr(provider, "is_shared_pool", False)]
        if owned:
            available = owned
        elif not self._frontier_demo:
            luna = next((provider for provider in available if provider.provider_id == "openai:gpt-6-luna"), None)
            if luna is not None:
                return luna
        return next((provider for provider in available if provider.provider_type == settings.default_provider),
                    available[0] if available else None)

    def pick_default_id(self) -> Optional[str]:
        """Return the registry key for the deterministic default provider.

        Persisted BYOK entries use stable ``pc_*`` registry keys that differ
        from a provider object's descriptive ``provider_id``.  API contracts
        and frozen grading setup must store the registry key.
        """
        with self._lock:
            enabled = sorted(
                (
                    (provider_id, config)
                    for provider_id, config in self._configs.items()
                    if self._is_text_available_unlocked(provider_id)
                ),
                key=lambda item: item[0],
            )
        if not enabled:
            return None
        owned = [item for item in enabled if item[0] not in self._shared_ids]
        if owned:
            enabled = owned
        elif not self._frontier_demo and any(pid == "openai:gpt-6-luna" for pid, _ in enabled):
            return "openai:gpt-6-luna"
        preferred = next(
            (
                provider_id
                for provider_id, config in enabled
                if config.provider_type == settings.default_provider and not config.shared_model_id
            ),
            None,
        )
        return preferred or enabled[0][0]

    def pick_vision(self, preferred: Optional[BaseProvider] = None) -> Optional[BaseProvider]:
        """Return a provider that supports image input.

        When a caller supplies a stage-selected provider, never switch to a
        different configuration. An omitted preference retains the legacy
        capability-discovery behavior used by read-only preflight endpoints.
        """
        available = self.list_available()
        if preferred is not None:
            if can_attempt_images(preferred):
                preferred_id = self._registry_id_for_provider(preferred)
                if preferred_id is not None and any(
                    self._registry_id_for_provider(provider) == preferred_id
                    for provider in available
                ):
                    return preferred
            return None
        for p in available:
            if can_attempt_images(p):
                return p
        return None

class ExpertRegistryView:
    """Read-only provider selection frozen for one operation or grading run."""

    def __init__(
        self,
        registry: ExpertRegistry,
        provider_ids: List[str],
        *,
        primary_provider_id: str,
    ) -> None:
        self._registry = registry
        self._provider_ids = tuple(provider_ids)
        self._primary_provider_id = primary_provider_id

    def get(self, provider_id: str) -> Optional[BaseProvider]:
        if provider_id not in self._provider_ids:
            return None
        return self._registry.get(provider_id)

    def list_available(self) -> List[BaseProvider]:
        providers = [self._registry.get(provider_id) for provider_id in self._provider_ids]
        return [provider for provider in providers if provider is not None]

    def list_configs(self) -> List[Dict[str, object]]:
        allowed = set(self._provider_ids)
        return [
            item for item in self._registry.list_configs()
            if item.get("provider_id") in allowed
        ]

    def list_enabled_configs(self) -> List[ProviderConfig]:
        eligible = self._registry._embedding_eligible_configs_by_id()
        return [
            eligible[provider_id]
            for provider_id in self._provider_ids
            if provider_id in eligible
        ]

    def uses_shared_pool(self) -> bool:
        return any(self._registry.is_shared(pid) for pid in self._provider_ids)

    def count(self) -> int:
        return len(self.list_available())

    def pick_default(self) -> Optional[BaseProvider]:
        return self.get(self._primary_provider_id)

    def pick_default_id(self) -> Optional[str]:
        return self._primary_provider_id if self.get(self._primary_provider_id) else None

    def pick_vision(self, preferred: Optional[BaseProvider] = None) -> Optional[BaseProvider]:
        available: List[tuple[str, BaseProvider]] = []
        for provider_id in self._provider_ids:
            provider = self._registry.get(provider_id)
            if provider is None:
                continue
            available.append((provider_id, provider))
        if preferred is not None:
            if can_attempt_images(preferred):
                preferred_id = self._registry._registry_id_for_provider(preferred)
                if any(provider_id == preferred_id for provider_id, _ in available):
                    return preferred
            return None
        return next(
            (
                item
                for _, item in available
                if can_attempt_images(item)
            ),
            None,
        )


def resolve_owner_default_provider_id(
    owner_id: str,
    registry: ExpertRegistry,
) -> str | None:
    """Resolve the owner's persisted default to a stable registry record ID.

    Shared-pool and in-memory test registries retain their deterministic
    registry default. Owner-scoped BYOK registries must use the persisted
    preference and never silently switch after a saved choice becomes invalid.
    """
    def registry_default_id() -> str | None:
        picker = getattr(registry, "pick_default_id", None)
        if callable(picker):
            return picker()
        provider = registry.pick_default()
        return str(provider.provider_id) if provider is not None else None

    from backend.db.provider_repository import (
        ensure_default_provider_id,
        get_default_provider_id,
        has_provider_configs,
    )

    if not has_provider_configs(owner_id):
        return registry_default_id()
    provider_id = get_default_provider_id(owner_id)
    if provider_id is None:
        provider_id = ensure_default_provider_id(owner_id)
    enabled = {
        str(item.get("provider_id"))
        for item in registry.list_configs()
        if item.get("enabled")
    }
    return provider_id if provider_id in enabled else None


def resolve_owner_default_provider(
    owner_id: str,
    registry: ExpertRegistry,
) -> BaseProvider | None:
    provider_id = resolve_owner_default_provider_id(owner_id, registry)
    if provider_id is None:
        return None
    getter = getattr(registry, "get", None)
    if callable(getter):
        return getter(provider_id)
    provider = registry.pick_default()
    return (
        provider
        if provider is not None and str(provider.provider_id) == provider_id
        else None
    )


# ─── Module-level singleton ──────────────────────────────────────────────────
# Global, but construction is lazy to avoid loading providers before env is ready.

_registry: Optional[ExpertRegistry] = None
_registry_lock = Lock()


def get_expert_registry() -> ExpertRegistry:
    """FastAPI dependency: returns the global ExpertRegistry singleton."""
    global _registry
    if _registry is None:
        with _registry_lock:
            if _registry is None:
                _registry = ExpertRegistry(shared_owner_id="anonymous")
    return _registry


def build_frontier_demo_registry(owner_id: str) -> ExpertRegistry:
    """Main's shared providers, with an independent anonymous admission switch."""
    return ExpertRegistry(seed_from_settings=settings.frontier_demo_enabled,
                          shared_owner_id=owner_id, frontier_demo=True)


def _build_scoped_registry(current) -> ExpertRegistry:
    from backend.services.frontier_demo import is_frontier_user
    if is_frontier_user(current):
        return build_frontier_demo_registry(current.id)
    owner_id = getattr(current, "id", None) or "anonymous"
    if current is None:
        return ExpertRegistry(shared_owner_id=owner_id)
    if not settings.provider_encryption_key:
        from backend.db.provider_repository import has_provider_configs

        # Do not make existing BYOK records disappear and then silently route
        # the same user's request through the shared provider pool. Checking
        # record existence does not require decrypting or exposing a secret.
        if has_provider_configs(current.id):
            raise provider_encryption_not_configured_error()
        return ExpertRegistry(shared_owner_id=owner_id)
    try:
        from backend.db.provider_repository import list_provider_configs
        stored_configs = list_provider_configs(
            current.id,
            master_key=settings.provider_encryption_key,
        )
        # Platform presets coexist with owner records; source is per entry.
        registry = ExpertRegistry(
            shared_owner_id=owner_id,
        )
        for stored in stored_configs:
            registry.register(
                stored.config,
                provider_id=stored.id, stored=stored,
                verification_status=stored.verification_status,
                last_checked_at=stored.last_checked_at,
                verification_error_code=stored.verification_error_code,
            )
            provider = registry.get(stored.id)
            if provider is not None:
                from backend.db.provider_repository import record_image_rejection
                provider._image_rejection_recorder = partial(
                    record_image_rejection, current.id, stored.id,
                    expected_updated_at=stored.updated_at,
                )
    except ValueError as exc:
        logger.error("Unable to load encrypted provider configurations for user %s", current.id)
        raise HTTPException(503, detail="Saved provider credentials cannot be loaded.") from exc
    return registry


# Import auth after the registry class is defined so direct registry imports
# remain lightweight and the dependency graph stays explicit.
from backend.auth import get_optional_user  # noqa: E402


def get_scoped_expert_registry(current=Depends(get_optional_user)) -> ExpertRegistry:
    return _build_scoped_registry(current)
