"""Meter a selected platform deployment using its upstream request format."""
import asyncio
from datetime import date

from backend.llm.endpoint_policy import ProviderEndpointError, is_user_defined_provider_endpoint
from backend.llm.official_reasoning import (
    OPENAI_RESPONSES_EFFORTS, anthropic_reasoning_fields, compatible_reasoning_fields, gemini_thinking_config,
)
from backend.llm.shared_request_timing import SharedRequestTiming
from backend.llm.shared_token_count import responses_input
from backend.llm.providers import (
    LLMResponse, ProviderRequestError, SafeRelayProvider, _build_httpx_clients, _configured_proxy_url,
    _request_definitely_rejected,
)
from backend.services.model_quota import ModelQuotaError
from backend.services.shared_keys import DEMO_POOL_ID, check_dispatch_route
from backend.services.shared_tariffs import CACHE_WRITE_LIFETIMES, rates_for
from backend.services.shared_weekly_budget import check_owner_dispatch, finish


_OPENAI_RESPONSES = "openai_responses"


def _integer(value):
    if type(value) is not int or value < 0:
        raise ModelQuotaError("shared_pool_usage_unavailable")
    return value


def _details(usage, key):
    value = usage.get(key, {})
    if not isinstance(value, dict):
        raise ModelQuotaError("shared_pool_usage_unavailable")
    return value


_EPHEMERAL_WRITE_FIELDS = {
    f"ephemeral_{lifetime}_input_tokens": f"ttl_{lifetime}_tokens" for lifetime in ("5m", "1h")
}
_TTL_WRITE_FIELDS = {f"ttl_{lifetime}_tokens": f"ttl_{lifetime}_tokens" for lifetime in CACHE_WRITE_LIFETIMES}


def _cache_writes(details, total_fields):
    split = None
    for field, names in (("cache_write_tokens_details", _TTL_WRITE_FIELDS), ("cache_creation", _EPHEMERAL_WRITE_FIELDS)):
        if details.get(field) is None:
            continue
        raw = _details(details, field)
        if raw.keys() - names.keys():
            raise ModelQuotaError("shared_pool_usage_unavailable")
        counts = {names[key]: _integer(value) for key, value in raw.items()}
        counts = {key: value for key, value in counts.items() if value}
        if split is not None and split != counts:
            raise ModelQuotaError("shared_pool_usage_unavailable")
        split = counts
    totals = {_integer(details[key]) for key in total_fields if details.get(key) is not None}
    if split is not None:
        totals.add(sum(split.values()))
    if len(totals) > 1:
        raise ModelQuotaError("shared_pool_usage_unavailable")
    return next(iter(totals), 0), split


def _snapshot_date(value):
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _matches_billed_model(protocol, returned_model, requested_model, served_model):
    if served_model:
        return returned_model == served_model
    if returned_model == requested_model:
        return True
    # Chat Completions can echo a dated GPT snapshot when the request uses
    # its rolling name. Keep explicit tariff identities and pinned snapshots exact.
    prefix = requested_model + "-"
    return (
        protocol in {"openai_chat_completions", _OPENAI_RESPONSES}
        and isinstance(returned_model, str)
        and requested_model.startswith("gpt-")
        and not _snapshot_date(requested_model[-10:])
        and returned_model.startswith(prefix)
        and _snapshot_date(returned_model[len(prefix):])
    )


def normalized_usage(protocol, body, model, tariff, *, provider_type=None):
    """Output uses inclusive totals and disjoint cached input buckets."""
    if not isinstance(body, dict) or not _matches_billed_model(
        protocol, body.get("model", body.get("modelVersion")), model, tariff.get("served_model"),
    ):
        raise ModelQuotaError("shared_pool_usage_unavailable")
    usage = body.get("usageMetadata" if protocol == "gemini_generate_content" else "usage")
    if not isinstance(usage, dict):
        raise ModelQuotaError("shared_pool_usage_unavailable")
    written = thoughts = 0
    write_split = None
    if protocol == "anthropic_messages":
        cached = _integer(usage.get("cache_read_input_tokens", 0))
        written, write_split = _cache_writes(usage, ("cache_creation_input_tokens",))
        inputs = _integer(usage.get("input_tokens")) + cached + written
        outputs = _integer(usage.get("output_tokens"))
        total = _integer(usage.get("total_tokens", inputs + outputs))
    elif protocol == "gemini_generate_content":
        inputs = _integer(usage.get("promptTokenCount"))
        cached = _integer(usage.get("cachedContentTokenCount", 0))
        thoughts = _integer(usage.get("thoughtsTokenCount", 0))
        outputs = _integer(usage.get("candidatesTokenCount")) + thoughts
        total = _integer(usage.get("totalTokenCount"))
    else:
        input_field, output_field = ("input_tokens", "output_tokens") if protocol == _OPENAI_RESPONSES else (
            "prompt_tokens", "completion_tokens")
        inputs = _integer(usage.get(input_field))
        outputs = _integer(usage.get(output_field))
        total = _integer(usage.get("total_tokens"))
        detail = _details(usage, input_field + "_details")
        cached = _integer(detail.get("cached_tokens", usage.get("prompt_cache_hit_tokens", 0)))
        if "prompt_cache_hit_tokens" in usage and _integer(usage["prompt_cache_hit_tokens"]) != cached:
            raise ModelQuotaError("shared_pool_usage_unavailable")
        # Some Chat-compatible providers expose both aliases for one count.
        written, write_split = _cache_writes(detail, ("cache_write_tokens", "cache_creation_input_tokens"))
        if "prompt_cache_miss_tokens" in usage:
            uncached = _integer(usage["prompt_cache_miss_tokens"])
            # A Gemini relay may put only misses in prompt_tokens. Require the
            # explicit split and matching total before reconstructing full input.
            if (provider_type == "gemini" and protocol == "openai_chat_completions"
                    and not written and uncached == inputs and total == inputs + cached + outputs):
                inputs += cached
            if uncached + cached != inputs:
                raise ModelQuotaError("shared_pool_usage_unavailable")
        rates = rates_for(tariff, inputs, outputs)
        if rates["cached_rate"] != rates["input_rate"] and not (
                "cached_tokens" in detail or "prompt_cache_hit_tokens" in usage):
            raise ModelQuotaError("shared_pool_usage_unavailable")
        thoughts = _integer(_details(usage, output_field + "_details").get("reasoning_tokens", 0))
    input_details = {"cached_tokens": cached, "cache_write_tokens": written}
    if write_split is not None:
        input_details["cache_write_tokens_details"] = write_split
    return {"input_tokens": inputs, "output_tokens": outputs, "total_tokens": total,
            "input_tokens_details": input_details,
            "output_tokens_details": {"reasoning_tokens": thoughts}}


class ManagedSharedProvider(SafeRelayProvider):
    """Use the saved destination for transport, but use only a leased key to send."""
    def __init__(self, config):
        super().__init__(config)
        self._alternative_transports = {}
        self._uses_responses = (
            self.provider_type == "openai"
            and config.reasoning_effort in OPENAI_RESPONSES_EFFORTS.get(self.model, ())
            and not is_user_defined_provider_endpoint(self.provider_type, config.base_url, self.wire_protocol)
        )
        if self._uses_responses:
            self._target_url = self._target_url.removesuffix("/chat/completions") + "/responses"

    def transport_for(self, route_config, selected):
        if (self.provider_type, self.wire_protocol, self._target_url) == (
                selected.provider_type, selected.wire_protocol, selected._target_url):
            return self
        # Custom relay clients are scoped to an exact generation URL. Never
        # use the representative model's client to send another offer there.
        identity = (selected.provider_type, selected.wire_protocol, selected._target_url)
        if identity not in self._alternative_transports:
            self._alternative_transports[identity] = ManagedSharedProvider(route_config)
        return self._alternative_transports[identity]

    def _build_client_sync(self):
        if is_user_defined_provider_endpoint(self.provider_type, self.config.base_url, self.wire_protocol):
            return super()._build_client_sync()
        proxy = _configured_proxy_url() if self.provider_type in {"gemini", "openai", "anthropic", "xai"} else None
        self._safe_sync_client, self._safe_async_client = _build_httpx_clients(proxy)
        self._safe_async_client.follow_redirects = False
        return self._safe_async_client

    def _request_parts(self, messages, *, max_output_tokens=None):
        headers, payload = super()._request_parts(messages, max_output_tokens=max_output_tokens)
        effort = self.config.reasoning_effort
        if self._uses_responses:
            request = {"model": self.model, "input": responses_input(payload["messages"]), "store": False,
                       "reasoning": {"effort": effort}}
            if max_output_tokens is not None:
                request["max_output_tokens"] = max_output_tokens
            return headers, request
        if effort and not is_user_defined_provider_endpoint(self.provider_type, self.config.base_url, self.wire_protocol):
            if self.provider_type == "gemini":
                thinking = gemini_thinking_config(self.model, effort)
                payload["generationConfig"]["thinkingConfig"] = {
                    "thinkingLevel" if k == "thinking_level" else "thinkingBudget": v for k, v in thinking.items()
                }
            elif self.provider_type == "anthropic":
                payload.update(anthropic_reasoning_fields(self.model, effort))
            elif self.wire_protocol == "openai_chat_completions":
                payload.pop("reasoning_effort", None)
                payload.update(compatible_reasoning_fields(self.provider_type, self.model, effort))
        return headers, payload

    def _structured_rejection(self, status_code, body):
        code = super()._structured_rejection(status_code, body)
        if code is None and (route := getattr(self, "route", None)) and route.scope == DEMO_POOL_ID:
            if status_code == 402:
                return "provider_quota_exceeded"
            if status_code == 400 and self.provider_type == "gemini":
                from backend.llm.provider_errors import google_configuration_error
                return google_configuration_error(body)
        return code

    async def _invoke_response(self, invoke, **kwargs):
        def validate():
            check_dispatch_route(self.route)
            check_owner_dispatch(self.owner, self.charge_id)

        async def send():
            self.submitted = True
            return await invoke()
        return await super()._invoke_response(send, validate_dispatch=validate, **kwargs)

    def _parse_response(self, payload, duration_ms):
        protocol = _OPENAI_RESPONSES if self._uses_responses else self.wire_protocol
        # Keep the receipt for this attempt even if usage cannot be validated.
        if isinstance(payload, dict):
            self.response_id = payload.get("id") or payload.get("responseId")
        usage = normalized_usage(protocol, payload, self.model, self.route.tariff, provider_type=self.provider_type)
        finish(self.owner, self.charge_id, usage=usage, response_id=self.response_id)
        self.settled = True
        response = (self._parse_openai_response(payload, duration_ms) if self._uses_responses
                    else super()._parse_response(payload, duration_ms))
        response.model = self.config.display_name
        response.input_tokens, response.output_tokens = usage["input_tokens"], usage["output_tokens"]
        return response

    def _parse_openai_response(self, payload, duration_ms):
        status = payload.get("status")
        details = payload.get("incomplete_details") or {}
        output = payload.get("output")
        if status not in ("completed", "incomplete") or not isinstance(output, list) or not isinstance(details, dict):
            raise ProviderRequestError("provider_response_invalid")
        parts = []
        refused = details.get("reason") == "content_filter"
        for item in output:
            if not isinstance(item, dict) or item.get("type") != "message" or item.get("role") != "assistant":
                continue
            content = item.get("content")
            if not isinstance(content, list):
                raise ProviderRequestError("provider_response_invalid")
            for part in content:
                if not isinstance(part, dict):
                    raise ProviderRequestError("provider_response_invalid")
                if part.get("type") == "refusal":
                    refused = True
                elif part.get("type") == "output_text":
                    if not isinstance(part.get("text"), str):
                        raise ProviderRequestError("provider_response_invalid")
                    parts.append(part["text"])
        reason = "refused" if refused else "length" if status == "incomplete" else "stop"
        return LLMResponse(content="" if refused else "".join(parts), provider=self.provider_id, model=self.model,
                           duration_ms=duration_ms, finish_reason=reason,
                           refusal_code="provider_content_blocked" if refused else None)


async def invoke_managed(selected, transport, owner, messages, requested_output, route):
    from backend.llm.shared_weekly import _reserve_when_available, _UpstreamRouteRejected
    from backend.llm.concurrency import AdmissionRouteBusy
    from backend.llm.provider_errors import configuration_failure_code
    from backend.llm.provider_limits import LIMIT_CODES, quota_error_code
    from backend.llm.providers import is_preconnection_error
    from backend.services.submission_work_budget import wait_for_admission

    from backend.llm.shared_token_count import count_free_input
    from backend.services.shared_weekly_budget import check_count_eligibility
    if route.scope != DEMO_POOL_ID:
        check_count_eligibility(owner)
    if route.avoid_route_wait:
        delay = max(selected._endpoint_breaker().cooldown_remaining, selected._shared_cooldown_remaining() or 0.0)
        if delay:
            raise AdmissionRouteBusy(delay)
    selected._relay_client = transport.transport_for(route.config, selected)._relay_client
    inputs = await count_free_input(selected, messages, route)
    # Use the normal operation's output request when supplied. Without a
    # free count the provision is accounting only, never a relay parameter.
    default_output = 4096 if selected.wire_protocol == "anthropic_messages" else 32768
    provision = default_output if requested_output is None else requested_output
    charge_id, maximum = await wait_for_admission(_reserve_when_available(
        selected, owner, inputs, provision, route))
    selected.owner, selected.charge_id, selected.route = owner, charge_id, route
    selected.submitted = False
    selected.settled = False
    selected.response_id = None
    selected._avoid_route_wait = route.avoid_route_wait
    # Share this immutable URL's HTTP connection pool. Credentials live only in
    # per-request headers, never the transport's defaults or registry snapshot.
    selected.activity_provider = transport
    # selected is created for this reservation, unlike the pooled transport.
    timing = selected._shared_request_timing = SharedRequestTiming(charge_id)
    try:
        output = requested_output
        if inputs is not None and (requested_output is not None or maximum < provision):
            output = maximum
        response = await selected.ainvoke(messages, max_output_tokens=output)
    except BaseException as exc:
        timing.mark("cancelled" if isinstance(exc, asyncio.CancelledError) else "failed")
        if selected.settled and isinstance(exc, ProviderRequestError):
            # Preserve the response failure without rotating keys or
            # authorizing a replay of an already charged request.
            from backend.llm.request_timeouts import current_response_scope
            if scope := current_response_scope():
                scope.submission_may_exist = scope.had_uncertain_attempt
            exc.retryable = False
            raise
        rejected = not selected.submitted or _request_definitely_rejected(exc)
        finish(owner, charge_id, rejected=rejected, response_id=selected.response_id)
        if route.scope == DEMO_POOL_ID and not selected.submitted and isinstance(exc, ProviderEndpointError):
            error = ProviderRequestError(exc.code)
            raise _UpstreamRouteRejected(error.code) from error
        if isinstance(exc, ProviderRequestError) and rejected and (
                is_preconnection_error(exc) or configuration_failure_code(exc) or quota_error_code(exc) in LIMIT_CODES
                or exc.code in {"provider_overloaded", "provider_vision_not_supported"}
                or (exc.code == "provider_request_rejected" and exc.status_code in {400, 413, 415, 422})):
            raise _UpstreamRouteRejected(exc.code, status_code=exc.status_code) from exc
        if isinstance(exc, asyncio.CancelledError):
            raise
        if selected.submitted and not rejected:
            # No replay after a response might have incurred a charge.
            raise ModelQuotaError("shared_pool_usage_unavailable") from exc
        raise
    timing.mark("finished")
    return response
