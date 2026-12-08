"""Utility functions for agent validation and tracking"""

import asyncio
import contextlib
import ipaddress
import json
import logging
import socket
from typing import Any, AsyncIterator, Optional, Tuple
from urllib.parse import urljoin, urlparse

import aiohttp
import httpcore
import httpx
from aiohttp.abc import AbstractResolver

from .config import settings
from .validators import _normalise_fields, is_registry_url, validate_agent_card

logger = logging.getLogger(__name__)

try:
    from posthog import Posthog

    posthog_client = (
        Posthog(settings.posthog_api_key, host=settings.posthog_host)
        if settings.posthog_enabled and settings.posthog_api_key
        else None
    )
except Exception:
    posthog_client = None


_BLOCKED_HOSTS = frozenset({
    "localhost",
    "metadata.google.internal",
    "metadata.google",
    "kubernetes.default.svc",
})

_BLOCKED_SUFFIXES = (".internal", ".local", ".svc", ".cluster.local")
_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")
_MAX_AGENT_CARD_REDIRECTS = 3


class InsecureTransportError(ValueError):
    """A request the registry refuses to send without TLS."""


PLAIN_HTTP_MESSAGE = (
    "This agent is listed over plain HTTP. The registry only sends messages to agents over HTTPS."
)


def is_https(url: str) -> bool:
    return urlparse(url).scheme == "https"


def require_https(url: str, what: str = "Agent URL") -> None:
    if not is_https(url):
        raise InsecureTransportError(f"{what} must use HTTPS")
_MAX_AGENT_CARD_BYTES = 1_048_576
_AGENT_CARD_CHUNK_BYTES = 65_536


def _is_private_address(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.version == 4 and ip in _CGNAT_NETWORK:
        return True
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def _is_blocked_hostname(hostname: str) -> bool:
    host = hostname.rstrip(".").lower()
    return host in _BLOCKED_HOSTS or any(host.endswith(suffix) for suffix in _BLOCKED_SUFFIXES)


class _PinnedResolver(AbstractResolver):
    """aiohttp resolver that reuses the addresses already passed by the SSRF guard."""

    def __init__(self, hostname: str, records: list[dict[str, Any]]):
        self.hostname = hostname.rstrip(".").lower()
        self.records = records

    async def resolve(
        self,
        host: str,
        port: int = 0,
        family: socket.AddressFamily = socket.AF_INET,
    ) -> list[dict[str, Any]]:
        if host.rstrip(".").lower() != self.hostname:
            raise OSError(f"Unexpected host during guarded fetch: {host}")
        if family not in (socket.AF_UNSPEC, 0):
            filtered = [record for record in self.records if record["family"] == family]
            if filtered:
                return filtered
        return self.records

    async def close(self) -> None:
        pass


async def _resolve_public_addresses(hostname: str, port: int) -> list[dict[str, Any]]:
    if _is_blocked_hostname(hostname):
        raise ValueError(f"Host '{hostname}' is not publicly reachable")

    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(
            hostname,
            port,
            family=socket.AF_UNSPEC,
            type=socket.SOCK_STREAM,
        )
    except socket.gaierror as exc:
        raise ValueError(f"Could not resolve host '{hostname}'") from exc

    records: list[dict[str, Any]] = []
    seen: set[tuple[int, str, int]] = set()
    for family, _, proto, _, address in infos:
        if family == socket.AF_INET6:
            resolved_host, resolved_port = address[:2]
        elif family == socket.AF_INET:
            resolved_host, resolved_port = address
        else:
            continue

        if _is_private_address(resolved_host):
            raise ValueError(f"Host '{hostname}' resolves to a non-public address")

        key = (family, resolved_host, resolved_port)
        if key in seen:
            continue
        seen.add(key)
        records.append(
            {
                "hostname": hostname,
                "host": resolved_host,
                "port": resolved_port,
                "family": family,
                "proto": proto,
                "flags": socket.AI_NUMERICHOST,
            }
        )

    if not records:
        raise ValueError(f"Could not resolve host '{hostname}'")
    return records


class _GuardedNetworkBackend(httpcore.AsyncNetworkBackend):
    """httpcore backend that only connects to public addresses, pinned at connect time.

    Every TCP connection, including each redirect hop and whatever transport
    URL an Agent Card names, is resolved through the same guard as card
    fetches, and the socket connects to the address that passed, so DNS cannot
    change between the check and the connection. TLS still uses the request's
    hostname for SNI and certificate checks.
    """

    def __init__(self) -> None:
        self._inner = httpcore.AnyIOBackend()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        records = await _resolve_public_addresses(host, port)
        error: Exception | None = None
        for record in records:
            try:
                return await self._inner.connect_tcp(
                    record["host"], port, timeout=timeout, local_address=local_address, socket_options=socket_options,
                )
            except Exception as exc:  # try the next public address
                error = exc
        raise error or ValueError(f"Could not connect to '{host}'")

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise ValueError("Unix sockets are not allowed")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _HttpsOnlyTransport(httpx.AsyncBaseTransport):
    """Refuses every request that is not HTTPS. httpx sends each redirect hop as
    a new request through the transport, so no hop can drop to plain HTTP."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.scheme != "https":
            raise InsecureTransportError("Agent endpoint must use HTTPS")
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def guarded_httpx_client(*, https_only: bool = False, **kwargs: Any) -> httpx.AsyncClient:
    """An httpx client that can only reach public addresses (see _GuardedNetworkBackend).

    Used wherever the registry talks to an agent through the A2A SDK. Proxy
    settings from the environment are ignored so they cannot bypass the guard.
    With https_only, every request, including card fetches, redirect hops and
    the endpoint the SDK selects, must use HTTPS.
    """
    transport: httpx.AsyncBaseTransport = httpx.AsyncHTTPTransport()
    # httpx exposes no public hook for the network backend; the pool reads it
    # when opening each connection.
    transport._pool._network_backend = _GuardedNetworkBackend()
    if https_only:
        transport = _HttpsOnlyTransport(transport)
    return httpx.AsyncClient(transport=transport, trust_env=False, **kwargs)


async def _guarded_connector_for_url(url: str) -> aiohttp.TCPConnector:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("Agent card URL must use http or https")
    if not parsed.hostname:
        raise ValueError("Agent card URL must include a hostname")

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    records = await _resolve_public_addresses(parsed.hostname, port)
    return aiohttp.TCPConnector(
        resolver=_PinnedResolver(parsed.hostname, records),
        family=socket.AF_UNSPEC,
    )


def _redirect_url(current_url: str, location: str | None) -> str:
    if not location:
        raise ValueError("Redirect response missing Location header")
    next_url = urljoin(current_url, location)
    parsed = urlparse(next_url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("Redirect target must use http or https")
    if is_https(current_url) and parsed.scheme != "https":
        raise InsecureTransportError("Redirect from HTTPS to plain HTTP refused")
    if is_registry_url(next_url):
        # A card URL elsewhere must not bounce to the registry's own records.
        raise ValueError("Redirect target must not be the registry itself")
    return next_url


@contextlib.asynccontextmanager
async def get_following_safe_redirects(
    session: aiohttp.ClientSession, url: str, **kwargs: Any,
) -> AsyncIterator[aiohttp.ClientResponse]:
    """GET through a shared session, following redirects one hop at a time
    under the card-fetch rules: never from HTTPS to HTTP, never to the registry.
    The final response's .url says where the body came from."""
    current_url = url
    for _redirect_count in range(_MAX_AGENT_CARD_REDIRECTS + 1):
        async with session.get(current_url, allow_redirects=False, **kwargs) as response:
            if 300 <= response.status < 400 and response.status != 304:
                current_url = _redirect_url(current_url, response.headers.get("Location"))
                continue
            yield response
            return
    raise ValueError("Too many redirects while fetching agent card")


async def _read_bounded_body(content: Any, max_bytes: int) -> bytes | None:
    """Read a streamed response to EOF without allowing it to exceed max_bytes."""
    payload = bytearray()
    async for chunk in content.iter_chunked(_AGENT_CARD_CHUNK_BYTES):
        payload.extend(chunk)
        if len(payload) > max_bytes:
            return None
    return bytes(payload)


async def _get_guarded_json(
    url: str, *, user_agent: str, https_only: bool = False,
) -> Tuple[Optional[dict[str, Any]], Optional[str]]:
    if https_only:
        require_https(url, "Agent card URL")
    current_url = url
    for _redirect_count in range(_MAX_AGENT_CARD_REDIRECTS + 1):
        connector = await _guarded_connector_for_url(current_url)
        async with aiohttp.ClientSession(connector=connector) as session:
            async with session.get(
                current_url,
                timeout=aiohttp.ClientTimeout(total=settings.health_check_timeout_seconds),
                headers={
                    "User-Agent": user_agent,
                    "Accept": "application/json",
                },
                allow_redirects=False,
            ) as response:
                if 300 <= response.status < 400:
                    current_url = _redirect_url(current_url, response.headers.get("Location"))
                    continue
                if response.status != 200:
                    return None, f"Agent card endpoint returned HTTP {response.status}"

                if (
                    response.content_length is not None
                    and response.content_length > _MAX_AGENT_CARD_BYTES
                ):
                    return None, f"Agent card exceeds {_MAX_AGENT_CARD_BYTES} byte limit"

                try:
                    payload = await _read_bounded_body(
                        response.content,
                        _MAX_AGENT_CARD_BYTES,
                    )
                    if payload is None:
                        return None, f"Agent card exceeds {_MAX_AGENT_CARD_BYTES} byte limit"
                    return json.loads(payload), None
                except Exception as e:
                    return None, f"Invalid JSON in agent card: {e}"

    return None, "Too many redirects while fetching agent card"


async def fetch_agent_card(
    well_known_uri: str, *, https_only: bool = False,
) -> Tuple[Optional[dict[str, Any]], Optional[str]]:
    """
    Fetch an agent card from a wellKnownURI.

    A redirect never goes from HTTPS to plain HTTP. With https_only the URL
    itself must be HTTPS too.

    Args:
        well_known_uri: The URL to fetch the agent card from

    Returns:
        Tuple of (agent_card_dict or None, error_message or None)
    """
    try:
        agent_card, error = await _get_guarded_json(
            well_known_uri,
            user_agent="A2A-Registry/1.0",
            https_only=https_only,
        )
        if error:
            return None, error
        if agent_card is None:
            return None, "Internal error: agent card fetch returned no data"

        normalised = _normalise_fields(agent_card)
        validation_errors = validate_agent_card(normalised)
        if validation_errors:
            return None, "Agent card validation failed: " + "; ".join(validation_errors)

        return normalised, None

    except ValueError as e:
        return None, str(e)
    except aiohttp.ClientError as e:
        return None, f"Network error fetching agent card: {e}"
    except Exception:
        logger.exception("agent_card_fetch_unexpected_error")
        return None, "Unexpected error while fetching the agent card"


def track_event(event_name: str, properties: dict | None = None):
    """Track an event to PostHog"""
    if posthog_client and settings.posthog_enabled:
        try:
            posthog_client.capture(event_name, distinct_id="api_user", properties=properties or {})
        except Exception:
            # Silently fail - analytics shouldn't break the app
            pass


def track_api_query(endpoint: str, **kwargs):
    """Track an API query"""
    track_event(
        "api_query",
        {
            "endpoint": endpoint,
            **kwargs,
        },
    )
