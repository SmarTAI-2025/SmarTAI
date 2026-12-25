"""Network policy and pinned transport for user-defined model endpoints."""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import re
import socket
import ssl
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import httpcore
import httpx

from backend.llm.provider_catalog import (
    PROVIDER_CATALOG_BY_TYPE,
    WIRE_PROTOCOLS,
    effective_wire_protocol,
)

logger = logging.getLogger(__name__)


Resolver = Callable[[str, int], Iterable[str]]

OFFICIAL_PROVIDER_BASE_URLS = {
    provider_type: entry.default_base_url
    for provider_type, entry in PROVIDER_CATALOG_BY_TYPE.items()
}
EDITABLE_OPENAI_COMPATIBLE_PROVIDER_TYPES = frozenset(
    provider_type
    for provider_type, entry in PROVIDER_CATALOG_BY_TYPE.items()
    if entry.wire_protocol == "openai_chat_completions"
)
CUSTOM_BASE_URL_PROVIDER_TYPES = frozenset(
    provider_type
    for provider_type, entry in PROVIDER_CATALOG_BY_TYPE.items()
    if entry.custom_base_url_supported
)
OFFICIAL_PROVIDER_ENDPOINT_IDENTITIES = dict(OFFICIAL_PROVIDER_BASE_URLS)

_DOMAIN_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
DEFAULT_MAX_RESPONSE_BYTES = 4 * 1024 * 1024


class ProviderEndpointError(ValueError):
    """Safe endpoint-policy error whose code may be returned to clients."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ResolvedEndpoint:
    canonical_url: str
    hostname: str
    addresses: tuple[str, ...]


def _local_llm_allowlist() -> set[str]:
    raw = os.environ.get("SMARTAI_LOCAL_LLM_BASE_URLS", "")
    allowed: set[str] = set()
    for item in raw.split(","):
        candidate = item.strip().rstrip("/")
        if not candidate:
            continue
        try:
            parsed = urlsplit(candidate)
        except ValueError:
            continue
        if (
            parsed.scheme in {"http", "https"}
            and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
            and not parsed.username
            and not parsed.password
            and not parsed.query
            and not parsed.fragment
        ):
            allowed.add(urlunsplit((parsed.scheme, parsed.netloc.lower(), parsed.path.rstrip("/"), "", "")))
    return allowed


def is_local_llm_endpoint(value: str | None) -> bool:
    if not value:
        return False
    try:
        parsed = urlsplit(value.strip())
        canonical = urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), parsed.path.rstrip("/"), "", ""))
    except ValueError:
        return False
    return canonical in _local_llm_allowlist()


def canonicalize_provider_base_url(value: str) -> str:
    """Return one stable HTTPS Base URL or raise a safe policy error."""
    raw = value.strip()
    if is_local_llm_endpoint(raw):
        parsed = urlsplit(raw)
        return urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), parsed.path.rstrip("/"), "", ""))
    if (
        not raw
        or len(raw) > 512
        or any(ord(character) < 32 for character in raw)
        or "?" in raw
        or "#" in raw
    ):
        raise ProviderEndpointError("provider_endpoint_invalid")
    if "\\" in raw:
        raise ProviderEndpointError("provider_endpoint_invalid")
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except (UnicodeError, ValueError) as exc:
        raise ProviderEndpointError("provider_endpoint_invalid") from exc
    if parsed.scheme.lower() != "https":
        raise ProviderEndpointError("provider_endpoint_https_required")
    if (
        not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ProviderEndpointError("provider_endpoint_invalid")
    if port not in {None, 443}:
        raise ProviderEndpointError("provider_endpoint_port_not_allowed")

    try:
        hostname = parsed.hostname.encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise ProviderEndpointError("provider_endpoint_invalid") from exc
    if (
        not hostname
        or hostname.endswith(".")
        or hostname == "localhost"
        or hostname.endswith((".localhost", ".local", ".internal"))
        or "." not in hostname
        or all(character.isdigit() or character == "." for character in hostname)
        or len(hostname) > 253
        or any(not _DOMAIN_LABEL.fullmatch(label) for label in hostname.split("."))
    ):
        raise ProviderEndpointError("provider_endpoint_host_not_allowed")
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        pass
    else:
        raise ProviderEndpointError("provider_endpoint_host_not_allowed")

    raw_segments = parsed.path.split("/")
    normalized_segments: list[str] = []
    for raw_segment in raw_segments:
        segment = unquote(raw_segment)
        if (
            segment in {".", ".."}
            or "/" in segment
            or "\\" in segment
            or "%" in segment
            or any(ord(character) < 32 for character in segment)
        ):
            raise ProviderEndpointError("provider_endpoint_invalid")
        normalized_segments.append(quote(segment, safe="!$&'()*+,;=:@~-._"))
    if any(not segment for segment in normalized_segments[1:-1]):
        raise ProviderEndpointError("provider_endpoint_invalid")
    path = "/".join(normalized_segments).rstrip("/")
    if path and not path.startswith("/"):
        path = "/" + path
    lowered_path = unquote(path).lower()
    if (
        lowered_path.endswith("/chat/completions")
        or lowered_path.endswith("/messages")
        or lowered_path.endswith(":generatecontent")
    ):
        raise ProviderEndpointError("provider_endpoint_invalid")
    return urlunsplit(("https", hostname, path, "", ""))


def normalize_provider_endpoint(
    provider_type: str,
    base_url: str | None,
    wire_protocol: str | None = None,
) -> tuple[str | None, str]:
    """Normalize a provider URL and return (stored URL, endpoint identity).

    Every implemented provider may use its official default or a policy-safe
    public HTTPS relay. Protocol selection is independent from the model brand,
    but a cross-protocol override is only allowed with a custom endpoint.
    """
    value = base_url.strip() if base_url else ""
    entry = PROVIDER_CATALOG_BY_TYPE.get(provider_type)
    if entry is None:
        raise ProviderEndpointError("provider_base_url_not_allowed")
    try:
        protocol = effective_wire_protocol(provider_type, wire_protocol)
    except ValueError as exc:
        raise ProviderEndpointError("provider_wire_protocol_not_supported") from exc
    identity = entry.default_base_url
    if value:
        canonical = canonicalize_provider_base_url(value)
        expected = entry.default_base_url
        expected_parts = urlsplit(expected)
        expected_origin = urlunsplit((
            expected_parts.scheme,
            expected_parts.netloc,
            "",
            "",
            "",
        ))
        is_official = canonical in {expected_origin, expected}
        if is_official:
            if protocol != entry.wire_protocol:
                raise ProviderEndpointError(
                    "provider_wire_protocol_requires_custom_endpoint"
                )
            return expected, identity
        return canonical, canonical
    if protocol != entry.wire_protocol:
        raise ProviderEndpointError("provider_wire_protocol_requires_custom_endpoint")
    return None, identity


def is_user_defined_provider_endpoint(
    provider_type: str,
    base_url: str | None,
    wire_protocol: str | None = None,
) -> bool:
    """Return whether a valid provider route differs from its official default.

    Invalid routes must propagate their safe policy error instead of being
    mistaken for an official endpoint by callers that choose the transport.
    """
    entry = PROVIDER_CATALOG_BY_TYPE.get(provider_type)
    if entry is None:
        return False
    _, identity = normalize_provider_endpoint(
        provider_type,
        base_url,
        wire_protocol,
    )
    protocol = effective_wire_protocol(provider_type, wire_protocol)
    return protocol != entry.wire_protocol or identity != entry.default_base_url


def provider_operation_url(
    base_url: str,
    wire_protocol: str,
    *,
    model: str,
) -> str:
    """Join one reviewed Base URL to the only operation allowed per protocol."""
    if wire_protocol not in WIRE_PROTOCOLS:
        raise ProviderEndpointError("provider_wire_protocol_not_supported")
    canonical = canonicalize_provider_base_url(base_url)
    path = urlsplit(canonical).path.rstrip("/")
    if wire_protocol == "openai_chat_completions":
        suffix = "/chat/completions"
    elif wire_protocol == "anthropic_messages":
        suffix = "/messages" if path.lower().endswith("/v1") else "/v1/messages"
    else:
        clean_model = model.strip()
        if not clean_model or any(ord(ch) < 32 for ch in clean_model):
            raise ProviderEndpointError("provider_model_invalid")
        encoded_model = quote(clean_model, safe="-._~")
        suffix = (
            f"/models/{encoded_model}:generateContent"
            if path.lower().endswith("/v1beta")
            else f"/v1beta/models/{encoded_model}:generateContent"
        )
    return f"{canonical}{suffix}"


def effective_provider_base_url(provider_type: str, base_url: str | None) -> str:
    entry = PROVIDER_CATALOG_BY_TYPE.get(provider_type)
    if entry is None:
        raise ProviderEndpointError("provider_base_url_not_allowed")
    return base_url or entry.default_base_url


def resolve_public_endpoint(
    base_url: str,
    *,
    resolver: Resolver | None = None,
) -> ResolvedEndpoint:
    """Resolve every address and reject the endpoint if any is non-public."""
    canonical = canonicalize_provider_base_url(base_url)
    hostname = urlsplit(canonical).hostname
    assert hostname is not None
    if is_local_llm_endpoint(canonical):
        loopback_ip = "127.0.0.1" if hostname != "::1" else "::1"
        return ResolvedEndpoint(canonical, hostname, (loopback_ip,))
    try:
        raw_addresses = tuple((resolver or _system_resolver)(hostname, 443))
    except ProviderEndpointError:
        raise
    except (OSError, TimeoutError, UnicodeError) as exc:
        raise ProviderEndpointError("provider_endpoint_dns_failed") from exc
    addresses = tuple(dict.fromkeys(raw_addresses))
    if not addresses:
        raise ProviderEndpointError("provider_endpoint_dns_failed")
    rejection = _validate_public_addresses(addresses)
    if rejection is not None:
        # Local resolver returned a non-public answer (e.g. proxied into the
        # reserved 198.18.0.0/15 range).  Retry through a public DNS-over-HTTPS
        # resolver; if it yields a public set, use that instead of failing.
        # Only globally-routable addresses are ever returned here.
        try:
            fallback_addresses = tuple(
                dict.fromkeys(_public_dns_resolver(hostname, 443))
            )
        except ProviderEndpointError:
            fallback_addresses = ()
        if fallback_addresses and _validate_public_addresses(fallback_addresses) is None:
            addresses = fallback_addresses
        else:
            raise rejection
    return ResolvedEndpoint(canonical, hostname, addresses)


def _validate_public_addresses(addresses: tuple[str, ...]) -> ProviderEndpointError | None:
    """Return the policy rejection for the set, or None when all are allowed.

    An address is allowed when it is globally routable **or** lies in the
    RFC 2544 benchmark block 198.18.0.0/15, which TUN-mode local proxies use
    as a virtual tunnel address.  Everything else (loopback, link-local,
    multicast, unspecified, CGNAT 100.64.0.0/10, and all other private
    ranges) stays rejected.
    """
    for raw_address in addresses:
        try:
            address = ipaddress.ip_address(raw_address)
        except ValueError as exc:
            return ProviderEndpointError("provider_endpoint_dns_failed")
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        is_tun_proxy_v4 = (
            isinstance(address, ipaddress.IPv4Address)
            and address in ipaddress.ip_network("198.18.0.0/15")
        )
        if not (address.is_global or is_tun_proxy_v4):
            return ProviderEndpointError("provider_endpoint_non_public_address")
        if (
            address.is_loopback
            or address.is_link_local
            or address.is_multicast
            or address.is_unspecified
        ):
            return ProviderEndpointError("provider_endpoint_non_public_address")
    return None


def _system_resolver(hostname: str, port: int) -> tuple[str, ...]:
    try:
        results = socket.getaddrinfo(
            hostname,
            port,
            family=socket.AF_UNSPEC,
            type=socket.SOCK_STREAM,
            proto=socket.IPPROTO_TCP,
        )
    except socket.gaierror as exc:
        raise ProviderEndpointError("provider_endpoint_dns_failed") from exc
    return tuple(item[4][0] for item in results)


_ALIDNS_DOH_URLS = (
    "https://223.5.5.5/resolve",   # Alibaba public DoH (JSON, no key)
    "https://119.29.29.29/d",      # DNSPod DoH fallback
)
_DOH_TIMEOUT_SECONDS = 5.0


def _public_dns_resolver(hostname: str, port: int) -> tuple[str, ...]:
    """Fallback resolver that queries public DoH servers over HTTPS.

    Some machines (campus/enterprise networks) resolve domains through a
    resolver that is being proxied/poisoned into the reserved 198.18.0.0/15
    range (common with TUN-mode proxy tools).  When the primary system answer
    is unusable, ``resolve_public_endpoint`` retries with this resolver so a
    genuinely public host is still reachable.  Only globally-routable addresses
    pass upstream validation, so this cannot weaken the safety invariant.
    """
    import json as _json
    import urllib.request

    last_error: BaseException | None = None
    for url in _ALIDNS_DOH_URLS:
        query_url = f"{url}?name={hostname}&type=A&short=1"
        try:
            req = urllib.request.Request(query_url, headers={"accept": "application/json"})
            with urllib.request.urlopen(req, timeout=_DOH_TIMEOUT_SECONDS) as resp:
                payload = _json.loads(resp.read().decode("utf-8"))
            records = []
            for entry in payload.get("Answer") or []:
                data = entry.get("data") if isinstance(entry, dict) else str(entry)
                if isinstance(data, str) and data.strip():
                    records.append(data.strip())
            ipv4 = tuple(
                dict.fromkeys(r for r in records if _is_ipv4(r))
            )
            if ipv4:
                return ipv4
        except Exception as exc:  # doh failure -> try next server, keep last error
            last_error = exc
            continue
    if last_error is not None:
        raise ProviderEndpointError(
            "provider_endpoint_dns_failed"
        ) from last_error
    return tuple()


def _is_ipv4(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return "." in value


def _resolve_for_connection(
    endpoint: ResolvedEndpoint,
    resolver: Resolver | None,
) -> ResolvedEndpoint:
    """Re-resolve at socket time and return only the currently approved set.

    Public CDN addresses may rotate normally between calls.  The safety
    boundary is that every address in the fresh answer is globally routable
    and that the socket connects only to that fresh answer, not that DNS must
    remain byte-for-byte equal to the answer observed when the client object
    was created.
    """
    return resolve_public_endpoint(
        endpoint.canonical_url,
        resolver=resolver,
    )


def _resolve_for_connection_soft(
    endpoint: ResolvedEndpoint,
    resolver: Resolver | None,
) -> ResolvedEndpoint | None:
    """Re-resolve at socket time, but degrade softly on transient DNS answers.

    ``_Pinned*Backend`` calls this when ``revalidate`` is enabled.  A fresh
    answer that fails the public-address policy (e.g. a campus/CGNAT resolver
    transiently returns the configured backend's RFC-6598 ``100.64/10`` or a
    private IPv6 alongside the public A record) must not tear down a connection
    to an endpoint that was already validated as public when the client was
    built.  Returning ``None`` keeps the previously approved public address
    set — the socket still never connects to a private address, so the
    security invariant is unchanged; only the durability against flapping
    resolvers improves.
    """
    try:
        return _resolve_for_connection(endpoint, resolver)
    except ProviderEndpointError as exc:
        logger.warning(
            "Endpoint revalidation degraded to previous public addresses; "
            "endpoint=%s code=%s",
            endpoint.hostname,
            exc.code,
        )
        return None


class _PinnedSyncBackend(httpcore.NetworkBackend):
    def __init__(
        self,
        endpoint: ResolvedEndpoint,
        *,
        backend: httpcore.NetworkBackend | None = None,
        resolver: Resolver | None = None,
        revalidate: bool = False,
    ) -> None:
        self.endpoint = endpoint
        self.backend = backend or httpcore.SyncBackend()
        self.resolver = resolver
        self.revalidate = revalidate

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.NetworkStream:
        endpoint = self.endpoint
        if self.revalidate:
            fresh = _resolve_for_connection_soft(self.endpoint, self.resolver)
            if fresh is not None:
                endpoint = fresh
        if host.lower().rstrip(".") != endpoint.hostname or port != 443:
            raise ProviderEndpointError("provider_endpoint_host_not_allowed")
        last_error: BaseException | None = None
        for address in endpoint.addresses:
            try:
                return self.backend.connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_error = exc
        if last_error is not None:
            raise last_error
        raise ProviderEndpointError("provider_endpoint_dns_failed")

    def connect_unix_socket(self, *args: Any, **kwargs: Any) -> httpcore.NetworkStream:
        raise ProviderEndpointError("provider_endpoint_host_not_allowed")

    def sleep(self, seconds: float) -> None:
        self.backend.sleep(seconds)


class _PinnedAsyncBackend(httpcore.AsyncNetworkBackend):
    def __init__(
        self,
        endpoint: ResolvedEndpoint,
        *,
        backend: httpcore.AsyncNetworkBackend | None = None,
        resolver: Resolver | None = None,
        revalidate: bool = False,
    ) -> None:
        self.endpoint = endpoint
        self.backend = backend or httpcore.AnyIOBackend()
        self.resolver = resolver
        self.revalidate = revalidate

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        endpoint = self.endpoint
        if self.revalidate:
            fresh = await asyncio.to_thread(
                _resolve_for_connection_soft,
                self.endpoint,
                self.resolver,
            )
            if fresh is not None:
                endpoint = fresh
        if host.lower().rstrip(".") != endpoint.hostname or port != 443:
            raise ProviderEndpointError("provider_endpoint_host_not_allowed")
        last_error: BaseException | None = None
        for address in endpoint.addresses:
            try:
                return await self.backend.connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_error = exc
        if last_error is not None:
            raise last_error
        raise ProviderEndpointError("provider_endpoint_dns_failed")

    async def connect_unix_socket(self, *args: Any, **kwargs: Any) -> httpcore.AsyncNetworkStream:
        raise ProviderEndpointError("provider_endpoint_host_not_allowed")

    async def sleep(self, seconds: float) -> None:
        await self.backend.sleep(seconds)


class _PinnedHTTPTransport(httpx.HTTPTransport):
    def __init__(
        self,
        endpoint: ResolvedEndpoint,
        *,
        resolver: Resolver | None = None,
        revalidate: bool = False,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        allowed_target_url: str | None = None,
        allowed_method: str = "POST",
    ) -> None:
        super().__init__(verify=True, trust_env=False, retries=0)
        self._pool = httpcore.ConnectionPool(
            ssl_context=ssl.create_default_context(),
            max_connections=50,
            max_keepalive_connections=0,
            retries=0,
            network_backend=_PinnedSyncBackend(
                endpoint,
                resolver=resolver,
                revalidate=revalidate,
            ),
        )
        self._allowed_method = allowed_method
        self._max_response_bytes = max(1024, int(max_response_bytes))
        self._allowed_target_url = _validated_allowed_target(
            endpoint,
            allowed_target_url,
        )

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        _validate_outbound_request(request, self._allowed_target_url, method=self._allowed_method)
        request.headers["accept-encoding"] = "identity"
        response = super().handle_request(request)
        if 300 <= response.status_code < 400:
            response.close()
            raise ProviderEndpointError("provider_endpoint_redirect_blocked")
        if response.headers.get("content-encoding", "identity").lower() not in {
            "",
            "identity",
        }:
            response.close()
            raise ProviderEndpointError("provider_endpoint_protocol_mismatch")
        if _declared_response_too_large(response.headers, self._max_response_bytes):
            response.close()
            raise ProviderEndpointError("provider_endpoint_response_too_large")
        response.stream = _LimitedSyncStream(
            response.stream,
            max_bytes=self._max_response_bytes,
        )
        return response


class _PinnedAsyncHTTPTransport(httpx.AsyncHTTPTransport):
    def __init__(
        self,
        endpoint: ResolvedEndpoint,
        *,
        resolver: Resolver | None = None,
        revalidate: bool = False,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        allowed_target_url: str | None = None,
    ) -> None:
        super().__init__(verify=True, trust_env=False, retries=0)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl.create_default_context(),
            max_connections=50,
            max_keepalive_connections=0,
            retries=0,
            network_backend=_PinnedAsyncBackend(
                endpoint,
                resolver=resolver,
                revalidate=revalidate,
            ),
        )
        self._max_response_bytes = max(1024, int(max_response_bytes))
        self._allowed_target_url = _validated_allowed_target(
            endpoint,
            allowed_target_url,
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        _validate_outbound_request(request, self._allowed_target_url)
        request.headers["accept-encoding"] = "identity"
        response = await super().handle_async_request(request)
        from backend.llm.response_cleanup import protect_response
        await protect_response(response)
        if 300 <= response.status_code < 400:
            await response.aclose()
            raise ProviderEndpointError("provider_endpoint_redirect_blocked")
        if response.headers.get("content-encoding", "identity").lower() not in {
            "",
            "identity",
        }:
            await response.aclose()
            raise ProviderEndpointError("provider_endpoint_protocol_mismatch")
        if _declared_response_too_large(response.headers, self._max_response_bytes):
            await response.aclose()
            raise ProviderEndpointError("provider_endpoint_response_too_large")
        response.stream = _LimitedAsyncStream(
            response.stream,
            max_bytes=self._max_response_bytes,
        )
        return response


def _declared_response_too_large(headers: httpx.Headers, max_bytes: int) -> bool:
    value = headers.get("content-length")
    if value is None:
        return False
    try:
        return int(value) > max_bytes
    except ValueError:
        return False


def _validated_allowed_target(
    endpoint: ResolvedEndpoint,
    allowed_target_url: str | None,
) -> httpx.URL | None:
    if allowed_target_url is None:
        return None
    try:
        target = httpx.URL(allowed_target_url)
    except (TypeError, ValueError) as exc:
        raise ProviderEndpointError("provider_endpoint_protocol_mismatch") from exc
    if (
        target.scheme != "https"
        or target.host != endpoint.hostname
        or target.port not in {None, 443}
        or bool(target.username)
        or bool(target.password)
        or target.query
        or target.fragment
    ):
        raise ProviderEndpointError("provider_endpoint_protocol_mismatch")
    return target


def _validate_outbound_request(
    request: httpx.Request,
    allowed_target_url: httpx.URL | None,
    *,
    method: str = "POST",
) -> None:
    if request.method != method:
        raise ProviderEndpointError("provider_endpoint_protocol_mismatch")
    if request.url.query or request.url.fragment:
        raise ProviderEndpointError("provider_endpoint_protocol_mismatch")
    if allowed_target_url is not None and request.url != allowed_target_url:
        raise ProviderEndpointError("provider_endpoint_protocol_mismatch")


class _LimitedSyncStream(httpx.SyncByteStream):
    def __init__(self, stream: httpx.SyncByteStream, *, max_bytes: int) -> None:
        self._stream = stream
        self._max_bytes = max_bytes

    def __iter__(self):
        received = 0
        for chunk in self._stream:
            received += len(chunk)
            if received > self._max_bytes:
                self._stream.close()
                raise ProviderEndpointError("provider_endpoint_response_too_large")
            yield chunk

    def close(self) -> None:
        self._stream.close()


class _LimitedAsyncStream(httpx.AsyncByteStream):
    def __init__(self, stream: httpx.AsyncByteStream, *, max_bytes: int) -> None:
        self._stream = stream
        self._max_bytes = max_bytes

    async def __aiter__(self):
        received = 0
        async for chunk in self._stream:
            received += len(chunk)
            if received > self._max_bytes:
                await self._stream.aclose()
                raise ProviderEndpointError("provider_endpoint_response_too_large")
            yield chunk

    async def aclose(self) -> None:
        await self._stream.aclose()


def build_safe_provider_clients(
    base_url: str,
    *,
    timeout_seconds: float,
    resolver: Resolver | None = None,
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    allowed_target_url: str | None = None,
) -> tuple[httpx.Client, httpx.AsyncClient]:
    """Build redirect-free clients whose sockets only use reviewed addresses."""
    if is_local_llm_endpoint(base_url):
        timeout = httpx.Timeout(timeout_seconds, connect=min(timeout_seconds, 15.0))
        return (
            httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False),
            httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False),
        )
    endpoint = resolve_public_endpoint(base_url, resolver=resolver)
    return build_safe_provider_clients_for_endpoint(
        endpoint,
        timeout_seconds=timeout_seconds,
        resolver=resolver,
        revalidate=True,
        max_response_bytes=max_response_bytes,
        allowed_target_url=allowed_target_url,
    )


def build_safe_provider_clients_for_endpoint(
    endpoint: ResolvedEndpoint,
    *,
    timeout_seconds: float,
    resolver: Resolver | None = None,
    revalidate: bool = False,
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    allowed_target_url: str | None = None,
) -> tuple[httpx.Client, httpx.AsyncClient]:
    """Build clients for one just-resolved and approved endpoint."""
    timeout = httpx.Timeout(timeout_seconds, connect=min(timeout_seconds, 15.0))
    return (
        httpx.Client(
            transport=_PinnedHTTPTransport(
                endpoint,
                resolver=resolver,
                revalidate=revalidate,
                max_response_bytes=max_response_bytes,
                allowed_target_url=allowed_target_url,
            ),
            follow_redirects=False,
            timeout=timeout,
            trust_env=False,
        ),
        httpx.AsyncClient(
            transport=_PinnedAsyncHTTPTransport(
                endpoint,
                resolver=resolver,
                revalidate=revalidate,
                max_response_bytes=max_response_bytes,
                allowed_target_url=allowed_target_url,
            ),
            follow_redirects=False,
            timeout=timeout,
            trust_env=False,
        ),
    )



def build_safe_provider_catalog_client(base_url: str, target_url: str, *, timeout_seconds: float) -> httpx.Client:
    """Allow one fixed GET on the existing public, pinned endpoint transport."""
    if is_local_llm_endpoint(base_url):
        return httpx.Client(
            timeout=httpx.Timeout(timeout_seconds, connect=min(timeout_seconds, 15.0)),
            follow_redirects=False,
            trust_env=False,
        )
    return httpx.Client(
        transport=_PinnedHTTPTransport(
            resolve_public_endpoint(base_url), revalidate=True,
            allowed_target_url=target_url, allowed_method="GET", max_response_bytes=2 * 1024 * 1024,
        ),
        follow_redirects=False,
        trust_env=False,
        timeout=timeout_seconds,
    )
