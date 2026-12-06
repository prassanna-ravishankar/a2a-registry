"""Per-client request limits and the service-wide Jev spend ceiling.

Counters live in Postgres, so every limit holds across API replicas, the
worker and restarts. Each limit is a fixed window; a request that would take
any counter past its limit is refused with the seconds until that window ends.
"""

import hmac
import ipaddress
import math
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Optional, Sequence

from fastapi import Request

from .config import settings

# Source of every request that reaches the API through the GKE gateway. Only
# from these peers is X-Forwarded-For trusted, and only the hop Google appended.
# https://cloud.google.com/load-balancing/docs/https#source_ip_addresses
GOOGLE_FRONTENDS = tuple(ipaddress.ip_network(n) for n in ("35.191.0.0/16", "130.211.0.0/22"))

# https://www.cloudflare.com/ips/ (October 2026). A request whose gateway hop is
# one of these came through Cloudflare, which overwrites CF-Connecting-IP.
CLOUDFLARE = tuple(ipaddress.ip_network(n) for n in (
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22", "141.101.64.0/18",
    "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20", "197.234.240.0/22", "198.41.128.0/17",
    "162.158.0.0/15", "104.16.0.0/13", "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
    "2400:cb00::/32", "2606:4700::/32", "2803:f800::/32", "2405:b500::/32", "2405:8100::/32",
    "2a06:98c0::/29", "2c0f:f248::/32",
))


@dataclass(frozen=True)
class Limit:
    name: str
    count: int
    seconds: int
    message: str

    def of(self, key: str) -> "Limit":
        return replace(self, name=f"{self.name}:{key}")


class RateLimitError(Exception):
    """A limit tripped. The API answers 429 with Retry-After."""

    def __init__(self, limit: Limit, retry_after: int):
        super().__init__(limit.name)
        self.limit = limit
        self.retry_after = retry_after


class LimitsUnavailableError(Exception):
    """The counters could not be read or written, so the request is refused
    rather than let through unmetered. The API answers 503."""


class RescoreCooldownError(Exception):
    """A changed card was scored too recently; the worker re-scores it later."""


# Outcomes that must stop a classification without any write: neither a
# classifier failure nor a reason to store "unscored".
NOT_SENT = (RateLimitError, LimitsUnavailableError, RescoreCooldownError)


_CLIENT = "Too many requests from this address. Retry after the time in the Retry-After header."
_CAPACITY = (
    "The registry has reached its review capacity for now, so it is not accepting submissions."
    " Retry after the time in the Retry-After header."
)

HOUR, DAY = 3600, 86400

# Per client. Both registration endpoints share SUBMIT.
SUBMIT = (Limit("submit", 10, HOUR, _CLIENT), Limit("submit-day", 30, DAY, _CLIENT))
PREVIEW = (Limit("preview", 30, HOUR, _CLIENT),)
RECHECK = (Limit("recheck", 5, HOUR, _CLIENT),)
RECHECK_AGENT = Limit("recheck-agent", 4, HOUR, "This agent was rechecked recently. Retry after the time in the Retry-After header.")
FLAG = (Limit("flag", 5, HOUR, _CLIENT),)
CHAT = (Limit("chat", 30, 60, _CLIENT),)


def registration_limits() -> tuple[Limit, ...]:
    """Service-wide registration attempts across both register endpoints.

    Counted after the cheap checks (URI format, duplicates) and before the first
    card fetch or probe, so junk cannot use up everyone's allowance but anything
    that costs outbound work or a classification does.
    """
    return (
        Limit("registrations-hour", settings.registration_hourly_limit, HOUR, _CAPACITY),
        Limit("registrations", settings.registration_daily_limit, DAY, _CAPACITY),
    )


def refresh_limits(agent_id: str) -> tuple[Limit, ...]:
    """Self-service refreshes and moves of listed agents (#208): their own
    service-wide budget, so refreshing existing listings can never use up the
    allowance for new registrations, and a per-listing cap."""
    return (
        Limit("refresh-agent", settings.refresh_agent_daily_limit, DAY,
              "This listing was refreshed recently. Retry after the time in the Retry-After header.").of(agent_id),
        Limit("refreshes", settings.refresh_daily_limit, DAY, _CAPACITY),
    )


def jev_limits(client: Optional[str]) -> tuple[Limit, ...]:
    """Jev requests one classification may draw on, counted per request (card window).

    Every Jev request counts against the daily ceiling, which is split into two
    shares: public submissions (with a per-client allowance inside it) and the
    worker plus admin. Neither can use the other's share, so a flood cannot
    starve changed-card reviews and a busy worker day cannot refuse submitters.
    """
    ceiling = Limit("jev", settings.jev_daily_requests, DAY, _CAPACITY)
    if client is None:
        background = settings.jev_daily_requests - settings.jev_submission_daily_requests
        return (Limit("jev-background", background, DAY, _CAPACITY), ceiling)
    return (
        Limit("jev-client", settings.jev_client_daily_requests, DAY, _CLIENT).of(client),
        Limit("jev-submissions-hour", settings.jev_submission_hourly_requests, HOUR, _CAPACITY),
        Limit("jev-submissions", settings.jev_submission_daily_requests, DAY, _CAPACITY),
        ceiling,
    )


def _ip(value: str) -> Optional[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    try:
        return ipaddress.ip_address(value.strip())
    except ValueError:
        return None


def _within(ip, networks) -> bool:
    return ip is not None and any(ip in network for network in networks)


def _from_our_zone(request: Request) -> bool:
    secret = settings.origin_auth_secret
    if not secret:
        return True
    sent = request.headers.get("x-origin-auth", "")
    return hmac.compare_digest(sent.encode(), secret.encode())


def client_key(request: Request) -> str:
    """The address a limit is keyed on, which a client cannot choose.

    Behind the gateway the last X-Forwarded-For entry is Google's and the one
    before it is the peer Google saw. That peer is Cloudflare for proxied traffic,
    whose CF-Connecting-IP is then the client; otherwise it is the client, who
    reached the gateway directly. Everything earlier in the header is the
    client's to forge and is ignored. IPv6 clients are keyed by /64.

    Any Cloudflare account can reach the gateway from a Cloudflare address, so
    with ORIGIN_AUTH_SECRET set CF-Connecting-IP is believed only when our own
    zone's X-Origin-Auth header matches it; otherwise the edge address is the key.
    """
    peer = request.client.host if request.client else ""
    ip = _ip(peer)
    if _within(ip, GOOGLE_FRONTENDS):
        hops = request.headers.get("x-forwarded-for", "").split(",")
        edge = _ip(hops[-2]) if len(hops) >= 2 else None
        if _within(edge, CLOUDFLARE) and _from_our_zone(request):
            ip = _ip(request.headers.get("cf-connecting-ip", "")) or edge
        elif edge is not None:
            ip = edge
    if ip is None:
        return peer or "unknown"
    if ip.version == 6:
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)


TAKE_SQL = """
    INSERT INTO rate_limit_counters (scope, window_end, used) VALUES ($1, $2, $3)
    ON CONFLICT (scope, window_end) DO UPDATE SET used = rate_limit_counters.used + EXCLUDED.used
        WHERE rate_limit_counters.used + EXCLUDED.used <= $4
    RETURNING used
"""
GIVE_BACK_SQL = "UPDATE rate_limit_counters SET used = used - $3 WHERE scope = $1 AND window_end = $2"
USED_SQL = "SELECT used FROM rate_limit_counters WHERE scope = $1 AND window_end = $2"
PRUNE_SQL = "DELETE FROM rate_limit_counters WHERE window_end <= $1"


def _window_end(limit: Limit, now: float) -> int:
    return (int(now) // limit.seconds + 1) * limit.seconds


def _refusal(limit: Limit, now: float) -> RateLimitError:
    return RateLimitError(limit, max(1, math.ceil(_window_end(limit, now) - now)))


@contextmanager
def _counters():
    """Any failure other than a refusal means the counters are unavailable."""
    try:
        yield
    except RateLimitError:
        raise
    except Exception as exc:
        raise LimitsUnavailableError(type(exc).__name__) from exc


async def take(db, limits: Sequence[Limit], cost: int = 1) -> None:
    """Count `cost` against every limit, or against none and raise RateLimitError."""
    with _counters():
        await _take(db, limits, cost)


async def _take(db, limits: Sequence[Limit], cost: int) -> None:
    now = time.time()
    taken: list[Limit] = []
    for limit in limits:
        used = None
        if cost <= limit.count:
            used = await db.fetchval(TAKE_SQL, limit.name, _window_end(limit, now), cost, limit.count)
        if used is None:
            for done in taken:
                await db.execute(GIVE_BACK_SQL, done.name, _window_end(done, now), cost)
            raise _refusal(limit, now)
        taken.append(limit)


async def ensure_available(db, limits: Sequence[Limit]) -> None:
    """Raise RateLimitError if any limit is already used up, without counting."""
    now = time.time()
    with _counters():
        for limit in limits:
            used = await db.fetchval(USED_SQL, limit.name, _window_end(limit, now)) or 0
            if used >= limit.count:
                raise _refusal(limit, now)


async def limit_client(db, request: Request, limits: Sequence[Limit]) -> None:
    if settings.rate_limit_enabled:
        await take(db, [limit.of(client_key(request)) for limit in limits])


async def prune(db) -> None:
    await db.execute(PRUNE_SQL, int(time.time()))


class JevBudget:
    """Meters Jev requests for one caller: the worker or admin (client None), or a public submitter."""

    def __init__(self, db, client: Optional[str] = None):
        self.db = db
        self.limits = jev_limits(client)

    async def ensure_available(self) -> None:
        await ensure_available(self.db, self.limits)

    async def reserve(self, requests: int) -> None:
        await take(self.db, self.limits, requests)
