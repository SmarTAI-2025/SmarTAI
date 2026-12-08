"""Optional unbilled input counts for the platform's official model endpoints."""
import asyncio

import httpx

from backend.config import settings
from backend.llm.endpoint_policy import is_user_defined_provider_endpoint
from backend.llm.request_timeouts import current_response_scope, response_timeout_scope
from backend.services.shared_keys import check_dispatch_route


def responses_input(messages):
    items = []
    for message in messages:
        content = message["content"]
        if isinstance(content, list):
            content = [
                {"type": "input_image", "image_url": block["image_url"]["url"],
                 "detail": block["image_url"].get("detail", "auto")}
                if block["type"] == "image_url" else {"type": "input_text", "text": block["text"]}
                for block in content
            ]
        items.append({"role": message["role"], "content": content})
    return items


async def count_free_input(provider, messages, route):
    """A Chat-compatible relay alone makes no promise about count support or pricing."""
    kind = provider.provider_type
    if kind not in {"openai", "anthropic", "gemini"} or is_user_defined_provider_endpoint(
            kind, provider.config.base_url, provider.wire_protocol):
        return None
    headers, payload = provider._request_parts(messages)
    url = provider._target_url
    field = "input_tokens"
    if kind == "openai":
        if "input" in payload:
            payload = {"model": provider.model, "input": payload["input"]}
        else:
            url = url.removesuffix("/chat/completions") + "/responses"
            payload = {"model": provider.model, "input": responses_input(payload["messages"])}
        url += "/input_tokens"
    elif kind == "anthropic":
        url += "/count_tokens"
        payload = {k: v for k, v in payload.items() if k in {"model", "system", "messages", "thinking"}}
    else:
        url = url.removesuffix(":generateContent") + ":countTokens"
        payload = {"generateContentRequest": {**payload, "model": "models/" + provider.model}}
        field = "totalTokens"

    client = await provider._relay_client()
    # The free lookup must not mark the paid call as submitted, spend its
    # retry allowance, or resend it. Revalidate the credential before transfer.
    scope = current_response_scope()
    seconds = min(scope.seconds if scope else settings.llm_timeout, 10)
    try:
        with response_timeout_scope(seconds, response_only=True):
            check_dispatch_route(route)
            response = await asyncio.wait_for(
                client.post(url, headers=headers, json=payload, follow_redirects=False, timeout=seconds),
                timeout=seconds,
            )
        if response.status_code == 200:
            body = response.json()
            count = body.get(field) if isinstance(body, dict) else None
            if type(count) is int and count >= 0:
                return count
    except (httpx.TransportError, TimeoutError, ValueError):
        pass
    return None
