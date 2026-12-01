"""Official Responses transport for weekly billing; no daily fallback.

Uses the existing configured client's transport, scheduler and response deadline.
Only the three managed OpenAI presets enter here. BYOK and Demo keep their paths.
"""
import asyncio
import time
from contextlib import nullcontext

from openai import APIStatusError

from backend.config import settings
from backend.llm.providers import (
    LLMResponse, ProviderRequestError, _request_definitely_rejected,
    _wait_provider_local, _is_overload_failure, _safe_finish_reason,
)
from backend.llm.request_timeouts import (
    current_response_scope, provider_local_step, response_timeout_scope,
)
from backend.progress.recognition_activity import report_provider_state
from backend.services.shared_keys import RouteChanged, check_dispatch_route, mark_upstream_exhausted, select_route
from backend.services.model_quota import ModelQuotaError
from backend.services.shared_weekly_budget import PRICES, reserve, finish
from backend.services.submission_work_budget import wait_for_admission


def response_input(messages):
    """Translate the existing text/vision messages once for count and generation."""
    items = []
    roles = {"system": "system", "human": "user", "ai": "assistant"}
    for message in messages:
        role = roles.get(message.type)
        if role is None:
            raise ModelQuotaError("shared_pool_billing_unavailable")
        if isinstance(message.content, str):
            content = message.content
        elif isinstance(message.content, list):
            content = []
            for block in message.content:
                if not isinstance(block, dict):
                    raise ModelQuotaError("shared_pool_billing_unavailable")
                if block.get("type") == "text" and isinstance(block.get("text"), str):
                    content.append({"type": "input_text", "text": block["text"]})
                elif block.get("type") == "image_url" and role == "user":
                    image = block.get("image_url")
                    if not isinstance(image, dict) or not isinstance(image.get("url"), str):
                        raise ModelQuotaError("shared_pool_billing_unavailable")
                    content.append({"type": "input_image", "image_url": image["url"], "detail": image.get("detail", "auto")})
                else:
                    raise ModelQuotaError("shared_pool_billing_unavailable")
        else:
            raise ModelQuotaError("shared_pool_billing_unavailable")
        items.append({"role": role, "content": content})
    return items


async def _reserve_when_available(provider, owner, inputs, maximum, route):
    waiting = False
    while True:
        try:
            return reserve(owner, provider.model, inputs, max_output_tokens=maximum, key_route=route)
        except ModelQuotaError as exc:
            if str(exc) != "shared_pool_budget_pending":
                raise
            # Other in-flight responses release unused reservations. A pending
            # hold must not be presented as an already-spent weekly allowance.
            if not waiting:
                await provider_local_step(report_provider_state(provider, "queued"), best_effort=True)
                waiting = True
            await asyncio.sleep(0.1)


class _UpstreamCreditExhausted(ProviderRequestError):
    pass


async def _send(route, method, **payload):
    try:
        return await method(**payload)
    except APIStatusError as exc:
        # Only a definite billing rejection from this exact SDK call can
        # advance to another credential. RPM, timeouts and 5xx keep their paths.
        if route and exc.status_code in {402, 429} and isinstance(exc.code, str) and exc.code in {
            "insufficient_quota", "credit_balance_exhausted", "billing_hard_limit_reached",
            "organization_spend_limit_exceeded", "project_spend_limit_exceeded",
            "organization_usage_limit_exceeded",
        }:
            raise _UpstreamCreditExhausted("provider_quota_exceeded", status_code=exc.status_code) from exc
        raise


async def invoke_weekly(provider, owner, messages, *, max_output_tokens=None):
    managed = bool(provider.config.shared_model_id)
    if not managed and (provider.provider_type != "openai" or provider.model not in PRICES or
            (provider.config.base_url or "https://api.openai.com/v1").rstrip("/") != "https://api.openai.com/v1"):
        raise ModelQuotaError("shared_pool_billing_unavailable")
    maximum = 128000 if max_output_tokens is None else max_output_tokens
    payload = {} if managed else {"model": provider.model, "input": response_input(messages)}
    minimum = 1
    waiting_for_key = False
    rejected_ids = set()
    while True:
        try:
            route = select_route(minimum, rejected_ids=rejected_ids, **({"config": provider.config} if managed else {}))
        except ModelQuotaError as exc:
            if str(exc) != "shared_pool_budget_pending":
                raise
            if not waiting_for_key:
                await provider_local_step(report_provider_state(provider, "queued"), best_effort=True)
                waiting_for_key = True
            from backend.services.execution_control import current_execution
            control = current_execution()
            if control is not None:
                await control.check(provider)
            await wait_for_admission(asyncio.sleep(0.1))
            continue
        selected = provider
        if route:
            from backend.llm.registry import build_configured_provider
            selected = build_configured_provider(provider.config.model_copy(update={"api_key": route.secret}),
                                                 stored=None, shared_pool=True)
        try:
            if managed:
                from backend.llm.managed_shared import invoke_managed
                return await invoke_managed(selected, provider, owner, messages, maximum, route)
            return await _invoke_route(selected, provider, owner, messages, payload, maximum, route)
        except RouteChanged as exc:
            # Only local admission can request reselection, before paid generation.
            minimum = exc.minimum
        except _UpstreamCreditExhausted:
            mark_upstream_exhausted(route)
            scope = current_response_scope()
            if scope and (scope.submission_may_exist or scope.had_uncertain_timeout):
                raise
            rejected_ids.add(route.id)


async def _invoke_route(provider, transport, owner, messages, payload, maximum, route):
    # Keep the registry client's connection pool, overriding authorization on the
    # request-scoped SDK copy. Capacity and adaptive state use the selected key.
    chat = await _wait_provider_local(transport._get_client())

    # A single model lease covers this logical call, but token counting and
    # generation are separate upstream responses. Neither times the balance wait.
    existing_scope = current_response_scope()
    generation_scope = (
        nullcontext(existing_scope) if existing_scope is not None else
        response_timeout_scope(settings.llm_timeout, response_only=True)
    )
    with generation_scope as scope:
        options = {"api_key": route.secret} if route else {}
        client = chat.root_async_client.with_options(max_retries=0, timeout=scope.seconds, **options)
        return await _invoke_metered(provider, owner, messages, payload, client, maximum, scope.seconds, route)


async def _invoke_metered(provider, owner, messages, payload, client, maximum, seconds, route):
    await provider._endpoint_breaker().before_call()
    async with provider._call_capacity(messages):
        def validate_dispatch():
            check_dispatch_route(route)

        # Counting must not authorize a paid recognition request or consume
        # its attempt budget. Only generation uses the enclosing scope's hooks.
        with response_timeout_scope(seconds, response_only=True):
            count = await provider._invoke_response(lambda: _send(route, client.responses.input_tokens.count, **payload),
                                                    validate_dispatch=validate_dispatch)
        charge_id, maximum = await wait_for_admission(
            _reserve_when_available(provider, owner, count.input_tokens, maximum, route),
        )
        submitted = False
        response_id = None
        started = time.perf_counter()
        try:
            async def call():
                nonlocal submitted, started
                started = time.perf_counter()
                submitted = True
                return await _send(route, client.responses.create, **payload, max_output_tokens=maximum,
                    service_tier="default", store=False, prompt_cache_options={"ttl": "30m"})
            response = await provider._invoke_response(call, validate_dispatch=validate_dispatch)
            response_id = response.id
            # Price identity must be explicit. No inference from a requested
            # model if the upstream actually served something else.
            if response.model != provider.model or response.service_tier != "default":
                raise ModelQuotaError("shared_pool_usage_unavailable")
            usage = response.usage.model_dump() if response.usage is not None else None
            finish(owner, charge_id, usage=usage, response_id=response.id)
            if usage is None:
                raise ModelQuotaError("shared_pool_usage_unavailable")
            duration = (time.perf_counter() - started) * 1000
            provider._endpoint_breaker().record_success()
            provider._record_duration(duration)
            status = response.status
            reason = getattr(getattr(response, "incomplete_details", None), "reason", None)
            refused = any(getattr(part, "type", None) == "refusal"
                for item in response.output for part in (getattr(item, "content", None) or []))
            return LLMResponse(content=response.output_text, provider=provider.provider_id,
                model=response.model, duration_ms=duration, input_tokens=usage["input_tokens"],
                output_tokens=usage["output_tokens"],
                finish_reason="refused" if refused else "stop" if status == "completed" else _safe_finish_reason(reason or status),
                refusal_code="provider_content_rejected" if refused else None)
        except BaseException as exc:
            finish(owner, charge_id, response_id=response_id,
                   rejected=not submitted or _request_definitely_rejected(exc))
            if _is_overload_failure(exc):
                provider._endpoint_breaker().record_failure()
            raise
