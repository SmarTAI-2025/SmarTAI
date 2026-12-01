"""Meter a selected platform deployment using the same three BYOK wire formats."""
import asyncio
import json

from backend.llm.endpoint_policy import is_user_defined_provider_endpoint
from backend.llm.official_reasoning import compatible_reasoning_fields, gemini_thinking_config
from backend.llm.providers import (
    SafeRelayProvider, _build_httpx_clients, _configured_proxy_url, _request_definitely_rejected,
)
from backend.services.model_quota import ModelQuotaError
from backend.services.shared_keys import check_dispatch_route
from backend.services.shared_weekly_budget import check_owner_dispatch, finish


def _integer(value):
    if type(value) is not int or value < 0:
        raise ModelQuotaError("shared_pool_usage_unavailable")
    return value


def _details(usage, key):
    value = usage.get(key, {})
    if not isinstance(value, dict):
        raise ModelQuotaError("shared_pool_usage_unavailable")
    return value


def normalized_usage(protocol, body, model, tariff):
    """Output uses inclusive totals and disjoint cached input buckets."""
    if not isinstance(body, dict) or body.get("model", body.get("modelVersion")) != (tariff.get("served_model") or model):
        raise ModelQuotaError("shared_pool_usage_unavailable")
    usage = body.get("usageMetadata" if protocol == "gemini_generate_content" else "usage")
    if not isinstance(usage, dict):
        raise ModelQuotaError("shared_pool_usage_unavailable")
    written = thoughts = 0
    if protocol == "anthropic_messages":
        cached = _integer(usage.get("cache_read_input_tokens", 0))
        written = _integer(usage.get("cache_creation_input_tokens", 0))
        inputs = _integer(usage.get("input_tokens")) + cached + written
        if "cache_creation" in usage:
            split = _details(usage, "cache_creation")
            if sum(_integer(split.get(k, 0)) for k in ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")) != written:
                raise ModelQuotaError("shared_pool_usage_unavailable")
        outputs = _integer(usage.get("output_tokens"))
        total = _integer(usage.get("total_tokens", inputs + outputs))
    elif protocol == "gemini_generate_content":
        inputs = _integer(usage.get("promptTokenCount"))
        cached = _integer(usage.get("cachedContentTokenCount", 0))
        thoughts = _integer(usage.get("thoughtsTokenCount", 0))
        outputs = _integer(usage.get("candidatesTokenCount")) + thoughts
        total = _integer(usage.get("totalTokenCount"))
    else:
        inputs = _integer(usage.get("prompt_tokens"))
        outputs = _integer(usage.get("completion_tokens"))
        total = _integer(usage.get("total_tokens"))
        detail = _details(usage, "prompt_tokens_details")
        if tariff["cached_rate"] != tariff["input_rate"] and not (
                "cached_tokens" in detail or "prompt_cache_hit_tokens" in usage):
            raise ModelQuotaError("shared_pool_usage_unavailable")
        cached = _integer(detail.get("cached_tokens", usage.get("prompt_cache_hit_tokens", 0)))
        if ("prompt_cache_hit_tokens" in usage and _integer(usage["prompt_cache_hit_tokens"]) != cached
                or "prompt_cache_miss_tokens" in usage and _integer(usage["prompt_cache_miss_tokens"]) + cached != inputs):
            raise ModelQuotaError("shared_pool_usage_unavailable")
        written = _integer(detail.get("cache_write_tokens", 0))
        thoughts = _integer(_details(usage, "completion_tokens_details").get("reasoning_tokens", 0))
    return {"input_tokens": inputs, "output_tokens": outputs, "total_tokens": total,
            "input_tokens_details": {"cached_tokens": cached, "cache_write_tokens": written},
            "output_tokens_details": {"reasoning_tokens": thoughts}}


class ManagedSharedProvider(SafeRelayProvider):
    """Use the saved destination for transport, but use only a leased key to send."""
    def _build_client_sync(self):
        if is_user_defined_provider_endpoint(self.provider_type, self.config.base_url, self.wire_protocol):
            return super()._build_client_sync()
        proxy = _configured_proxy_url() if self.provider_type in {"gemini", "openai", "anthropic"} else None
        self._safe_sync_client, self._safe_async_client = _build_httpx_clients(proxy)
        self._safe_async_client.follow_redirects = False
        return self._safe_async_client

    def _request_parts(self, messages, *, max_output_tokens=None):
        headers, payload = super()._request_parts(messages, max_output_tokens=max_output_tokens)
        effort = self.config.reasoning_effort
        if effort and not is_user_defined_provider_endpoint(self.provider_type, self.config.base_url, self.wire_protocol):
            if self.provider_type == "gemini":
                thinking = gemini_thinking_config(self.model, effort)
                payload["generationConfig"]["thinkingConfig"] = {
                    "thinkingLevel" if k == "thinking_level" else "thinkingBudget": v for k, v in thinking.items()
                }
            elif self.wire_protocol == "openai_chat_completions":
                payload.pop("reasoning_effort", None)
                payload.update(compatible_reasoning_fields(self.provider_type, self.model, effort))
        return headers, payload

    async def _invoke_response(self, invoke, **kwargs):
        def validate():
            check_dispatch_route(self.route)
            check_owner_dispatch(self.owner, self.charge_id)

        async def send():
            self.submitted = True
            return await invoke()
        return await super()._invoke_response(send, validate_dispatch=validate, **kwargs)

    def _parse_response(self, payload, duration_ms):
        usage = normalized_usage(self.wire_protocol, payload, self.model, self.route.tariff)
        if usage["input_tokens"] > self.route.tariff["max_input"] or usage["output_tokens"] > self.output_ceiling:
            raise ModelQuotaError("shared_pool_usage_unavailable")
        finish(self.owner, self.charge_id, usage=usage, response_id=payload.get("id") or payload.get("responseId"))
        response = super()._parse_response(payload, duration_ms)
        response.model = self.config.display_name
        response.input_tokens, response.output_tokens = usage["input_tokens"], usage["output_tokens"]
        return response


async def invoke_managed(selected, transport, owner, messages, maximum, route):
    from backend.llm.shared_weekly import _reserve_when_available, _UpstreamCreditExhausted
    from backend.llm.providers import ProviderRequestError
    from backend.services.submission_work_budget import wait_for_admission

    maximum = min(maximum, route.tariff["max_output"])
    # No universal countTokens method exists across these protocols. Alongside
    # the upstream hard cap, reject oversized serialized inputs locally. Include
    # vision blocks and message framing; never bill this byte check as tokens.
    _, payload = selected._request_parts(messages, max_output_tokens=maximum)
    input_fields = {k: payload[k] for k in ("messages", "contents", "system", "systemInstruction") if k in payload}
    if len(json.dumps(input_fields, ensure_ascii=False, separators=(",", ":")).encode()) > route.tariff["max_input"]:
        raise ModelQuotaError("shared_pool_request_too_large")
    charge_id, maximum = await wait_for_admission(_reserve_when_available(
        selected, owner, route.tariff["max_input"], maximum, route))
    selected.owner, selected.charge_id, selected.route = owner, charge_id, route
    selected.output_ceiling = maximum
    selected.submitted = False
    # Share this immutable URL's HTTP connection pool. Credentials live only in
    # per-request headers, never the transport's defaults or registry snapshot.
    selected._relay_client = transport._relay_client
    selected.activity_provider = transport
    try:
        return await selected.ainvoke(messages, max_output_tokens=maximum)
    except BaseException as exc:
        rejected = not selected.submitted or _request_definitely_rejected(exc)
        finish(owner, charge_id, rejected=rejected)
        if isinstance(exc, ProviderRequestError) and exc.code == "provider_quota_exceeded" and rejected:
            raise _UpstreamCreditExhausted(exc.code, status_code=exc.status_code) from exc
        if isinstance(exc, asyncio.CancelledError):
            raise
        if selected.submitted and not rejected:
            # No replay after a response might have incurred a charge.
            raise ModelQuotaError("shared_pool_usage_unavailable") from exc
        raise
