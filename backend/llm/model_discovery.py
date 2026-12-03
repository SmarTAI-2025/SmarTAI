"""Read bounded model catalogs and project only confirmed reasoning options."""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx

from backend.llm.endpoint_policy import (
    ProviderEndpointError,
    build_safe_provider_catalog_client,
    effective_provider_base_url,
    is_user_defined_provider_endpoint,
)
from backend.llm.official_reasoning import OFFICIAL_MODEL_EFFORTS
from backend.models import ProviderConfig

EFFORT_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
MAX_CATALOG_MODELS = 1000
_MAX_BYTES = 2 * 1024 * 1024
_TIMEOUT = 8.0


@dataclass(frozen=True)
class ModelCatalog:
    models: list[dict]
    status: str
    excluded_ids: list[str] = field(default_factory=list)

    def entries(self) -> dict[str, dict]:
        rows = {entry["id"]: entry for entry in self.models}
        rows.update((model, {"id": model, "unavailable": True}) for model in self.excluded_ids)
        return rows


def is_openrouter(base_url: str | None, protocol: str | None) -> bool:
    url = urlsplit(base_url or "")
    return (
        protocol == "openai_chat_completions"
        and url.scheme == "https"
        and url.hostname == "openrouter.ai"
        and url.path.rstrip("/") == "/api/v1"
    )


def relay_reasoning_fields(config: ProviderConfig) -> dict:
    effort = config.reasoning_effort
    if effort is None:
        return {}
    if is_openrouter(config.base_url, config.wire_protocol):
        return {"reasoning": {"effort": effort}}
    if config.wire_protocol == "anthropic_messages":
        return {"output_config": {"effort": effort}}
    if config.wire_protocol == "openai_chat_completions":
        return {"reasoning_effort": effort}
    return {}


def valid_model_id(value: str) -> bool:
    return 0 < len(value) <= 200 and all(character.isprintable() and not character.isspace() for character in value)


def unavailable_official_model(provider_type: str, model: str) -> bool:
    """IDs retired or served only on endpoints other than this worker's text API."""
    if provider_type == "openai":
        # https://developers.openai.com/api/docs/deprecations and /api/docs/models
        family = re.sub(r"-\d{4}-\d{2}-\d{2}$", "", model)
        return family in {
            "o1", "o1-preview", "o1-mini", "o1-pro", "o3-mini", "o4-mini", "o3-pro",
            "o3-deep-research", "o4-mini-deep-research", "computer-use-preview",
            "gpt-5-pro", "gpt-5.2-pro", "gpt-5.4-pro", "gpt-5.5-pro",
            "gpt-5-codex", "gpt-5.1-codex", "gpt-5.1-codex-mini", "gpt-5.1-codex-max",
            "gpt-5.2-codex", "gpt-5.3-codex",
            "gpt-6.2-astra-healthcare", "gpt-6.2-sol-healthcare", "gpt-6-astra-healthcare",
            "gpt-6.1-sol-healthcare", "gpt-6.2-astra-law", "gpt-6-cyber", "gpt-5.6-cyber",
            "gpt-6-rosalind", "gpt-rosalind-research", "gpt-daybreak-blue-latest", "gpt-daybreak-red-latest",
        } or model.startswith(("text-embedding-", "whisper-", "tts-", "dall-e-", "gpt-image-",
                               "omni-moderation-", "gpt-realtime", "gpt-live", "gpt-4o-transcribe",
                               "gpt-4o-mini-transcribe", "gpt-4o-mini-tts", "sora-"))
    if provider_type == "gemini":
        # https://aistudio.google.com/docs/deprecations and /docs/speech-generation
        return model.startswith(("gemini-embedding-", "text-embedding-", "embedding-", "imagen-", "veo-")) or (
            model.startswith("gemini-") and any(part in model.split("-") for part in ("tts", "live"))
        ) or model in {
            "gemini-3-pro-preview", "gemini-3.1-flash-lite-preview",
            "gemini-2.5-computer-use-preview-10-2025", "gemini-2.5-pro-preview-03-25",
            "gemini-2.5-pro-preview-05-06", "gemini-2.5-pro-preview-06-05",
            "gemini-2.5-flash-lite-preview-09-2025", "gemini-2.5-flash-preview-05-20",
            "gemini-2.5-flash-preview-09-2025", "gemini-2.0-flash", "gemini-2.0-flash-001",
            "gemini-2.0-flash-lite", "gemini-2.0-flash-lite-001", "gemini-2.0-flash-lite-preview",
            "gemini-2.0-flash-lite-preview-02-05", "gemini-3.1-flash-image-preview",
            "gemini-3-pro-image-preview", "gemini-2.5-flash-image-preview", "gemini-2.0-flash-preview-image-generation",
            "gemini-omni-flash-preview", "gemini-robotics-er-1.5-preview", "gemini-robotics-er-1.6-preview",
        }
    if provider_type == "anthropic":
        # https://platform.claude.com/docs/en/about-claude/model-deprecations
        return model in {
            "claude-opus-4-1", "claude-opus-4-1-20250805", "claude-opus-4-0", "claude-opus-4-20250514",
            "claude-sonnet-4-0", "claude-sonnet-4-20250514", "claude-sonnet-4-5", "claude-sonnet-4-5-20250929",
            "claude-3-7-sonnet-20250219", "claude-3-5-haiku-20241022", "claude-3-haiku-20240307",
            "claude-3-5-sonnet-20240620", "claude-3-5-sonnet-20241022", "claude-3-opus-20240229",
            "claude-3-sonnet-20240229", "claude-2.0", "claude-2.1", "claude-1.0", "claude-1.1",
            "claude-1.2", "claude-1.3", "claude-instant-1.0", "claude-instant-1.1", "claude-instant-1.2",
        }
    if provider_type == "doubao":
        # https://console.volcengine.com/ark/region%3Acn-beijing/docs/model-deprecation-notice
        return model in {"doubao-seed-2-0-lite-260215", "doubao-seed-2-0-mini-260215",
                         "doubao-seed-2-0-code-preview-260215"}
    if provider_type == "moonshot":
        # https://platform.kimi.com/docs/models
        return model in {
            "kimi-k2.5", "kimi-k2-thinking", "kimi-k2-thinking-turbo", "kimi-k2-0905-preview",
            "kimi-k2-0711-preview", "kimi-k2-turbo-preview", "kimi-latest", "kimi-thinking-preview",
            "moonshot-v1-8k", "moonshot-v1-32k", "moonshot-v1-128k", "moonshot-v1-auto",
            "moonshot-v1-8k-vision-preview", "moonshot-v1-32k-vision-preview", "moonshot-v1-128k-vision-preview",
        }
    if provider_type == "tencent":
        return model in {"hy-image-v3", "hy-video-v1.5"}
    if provider_type == "xai":
        return model.startswith(("grok-imagine-", "grok-voice")) or model in {"grok-build-0.1", "grok-2-image"}
    return False


def current_model_efforts(provider_type: str, model: str, cached: list[str], *, official: bool) -> list[str]:
    """Refresh static tables on read while preserving per-account directory restrictions."""
    if not official or provider_type in {"anthropic", "xai"}:
        return cached
    known = OFFICIAL_MODEL_EFFORTS.get(provider_type, {}).get(model, ())
    if provider_type == "deepseek":
        # supported_levels describes thinking-on efforts. The Chat API also
        # accepts none on these documented IDs, independently of this list.
        if "none" in known:
            return ["none", *(level for level in cached if level != "none")]
        return cached
    return list(known)


def _catalog_page(payload: dict, provider_type: str, protocol: str, *, official: bool, openrouter: bool) -> ModelCatalog:
    xai_language_catalog = official and provider_type == "xai"
    items = payload.get("models" if xai_language_catalog or protocol == "gemini_generate_content" else "data")
    if not isinstance(items, list):
        raise ValueError("invalid_model_catalog")
    models = {}
    xai_aliases: dict[str, tuple[list, list[str] | None]] = {}
    excluded = set()
    incomplete = payload.get("has_more") is True or bool(payload.get("nextPageToken")) or len(items) >= MAX_CATALOG_MODELS
    for item in items:
        if not isinstance(item, dict):
            continue
        model = item.get("id")
        if protocol == "gemini_generate_content":
            if isinstance(item.get("name"), str):
                model = item["name"].removeprefix("models/")
        if not isinstance(model, str) or not valid_model_id(model):
            continue
        if len(models) + len(excluded) >= MAX_CATALOG_MODELS and model not in models and model not in excluded:
            incomplete = True
            break
        if official and unavailable_official_model(provider_type, model):
            excluded.add(model)
            continue
        methods = item.get("supportedGenerationMethods") if protocol == "gemini_generate_content" else None
        architecture = item.get("architecture") if openrouter else item if official else None
        outputs = architecture.get("output_modalities") if isinstance(architecture, dict) else None
        if (isinstance(methods, list) and "generateContent" not in methods
                or isinstance(outputs, list) and "text" not in outputs
                or official and provider_type == "tencent" and item.get("status") == "offline"):
            models.pop(model, None)
            excluded.add(model)
            continue
        if model in excluded:
            continue
        efforts = OFFICIAL_MODEL_EFFORTS.get(provider_type, {}).get(model, ()) if official else ()
        if official and provider_type == "deepseek" and "effort" in item:
            # DeepSeek reports thinking-on efforts for this particular model.
            metadata = item["effort"]
            supported = metadata.get("supported_levels") if isinstance(metadata, dict) else None
            efforts = [level for level in EFFORT_LEVELS if level in supported] if isinstance(supported, list) else []
        elif xai_language_catalog:
            capabilities = item.get("capabilities")
            supported = capabilities.get("reasoning_effort") if isinstance(capabilities, dict) else None
            confirmed = [level for level in EFFORT_LEVELS if level in supported] if isinstance(supported, list) else None
            if confirmed is not None:
                efforts = confirmed
            if isinstance(item.get("aliases"), list):
                xai_aliases[model] = (item["aliases"], confirmed)
        elif protocol == "anthropic_messages":
            capabilities = item.get("capabilities")
            capability = capabilities.get("effort") if isinstance(capabilities, dict) else None
            if isinstance(capability, dict):
                efforts = [
                    level for level in EFFORT_LEVELS if capability.get("supported") is not False
                    and isinstance(capability.get(level), dict)
                    and capability[level].get("supported") is True
                ]
        elif openrouter and isinstance(item.get("reasoning"), dict):
            reasoning = item["reasoning"]
            supported = reasoning.get("supported_efforts", [])
            if supported is None:
                supported = EFFORT_LEVELS
            if isinstance(supported, (list, tuple)):
                efforts = [level for level in EFFORT_LEVELS if level in supported
                           and not (level == "none" and reasoning.get("mandatory") is True)]
        models[model] = {"id": model, "reasoning_efforts": current_model_efforts(
            provider_type, model, list(efforts), official=official,
        )}
    # Canonical records take precedence over advertised aliases.
    for model, (aliases, confirmed) in xai_aliases.items():
        if model not in models:
            continue
        for alias in aliases:
            if (not isinstance(alias, str) or not valid_model_id(alias)
                    or alias in models or alias in excluded or unavailable_official_model("xai", alias)):
                continue
            if len(models) + len(excluded) >= MAX_CATALOG_MODELS:
                incomplete = True
                break
            known = OFFICIAL_MODEL_EFFORTS["xai"].get(alias, models[model]["reasoning_efforts"])
            models[alias] = {"id": alias, "reasoning_efforts": list(known) if confirmed is None else confirmed}
    status = "partial" if incomplete else "ready" if models else "empty"
    return ModelCatalog(list(models.values()), status, sorted(excluded))


def _headers(protocol: str, api_key: str) -> dict[str, str]:
    if protocol == "anthropic_messages":
        return {"x-api-key": api_key, "anthropic-version": "2023-06-01"}
    if protocol == "gemini_generate_content":
        return {"x-goog-api-key": api_key}
    return {"Authorization": f"Bearer {api_key}"}


def _catalog_url(base_url: str, protocol: str) -> str:
    path = urlsplit(base_url).path.lower().rstrip("/")
    if protocol == "anthropic_messages" and not path.endswith("/v1"):
        return base_url + "/v1/models"
    if protocol == "gemini_generate_content" and not path.endswith("/v1beta"):
        return base_url + "/v1beta/models"
    return base_url + "/models"


def discover_models(provider_type: str, base_url: str | None, protocol: str, api_key: str) -> ModelCatalog:
    base = effective_provider_base_url(provider_type, base_url).rstrip("/")
    official = not is_user_defined_provider_endpoint(provider_type, base_url, protocol)
    # xAI's language-only directory keeps generation-only models out of BYOK
    # and includes each model's reasoning capabilities.
    target = base + "/language-models" if official and provider_type == "xai" else _catalog_url(base, protocol)
    known_router = is_openrouter(base, protocol)
    params = None
    if official:
        if protocol == "anthropic_messages":
            params = {"limit": 1000}
        elif protocol == "gemini_generate_content":
            params = {"pageSize": 1000}
    try:
        if official:
            from backend.llm.providers import _configured_proxy_url
            proxy = _configured_proxy_url() if provider_type in {"openai", "gemini", "anthropic", "xai"} else None
            client = httpx.Client(proxy=proxy, trust_env=False, follow_redirects=False, timeout=_TIMEOUT)
        else:
            client = build_safe_provider_catalog_client(base, target, timeout_seconds=_TIMEOUT)
        deadline = time.monotonic() + _TIMEOUT
        with client, client.stream("GET", target, headers=_headers(protocol, api_key), params=params) as response:
            if response.status_code in {401, 403}:
                return ModelCatalog([], "denied")
            if response.status_code == 429:
                return ModelCatalog([], "rate_limited")
            if response.status_code != 200:
                return ModelCatalog([], "unavailable")
            data = bytearray()
            for chunk in response.iter_bytes():
                if time.monotonic() >= deadline:
                    return ModelCatalog([], "timeout")
                if len(data) + len(chunk) > _MAX_BYTES:
                    return ModelCatalog([], "unavailable")
                data.extend(chunk)
            payload = json.loads(data)
        if not isinstance(payload, dict):
            return ModelCatalog([], "unavailable")
        return _catalog_page(payload, provider_type, protocol, official=official, openrouter=known_router)
    except httpx.TimeoutException:
        return ModelCatalog([], "timeout")
    except (httpx.HTTPError, ProviderEndpointError, ValueError):
        return ModelCatalog([], "unavailable")
