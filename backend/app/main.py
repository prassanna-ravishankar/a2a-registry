"""FastAPI application - main entry point"""

import asyncio
import contextlib
import ipaddress
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from http import HTTPStatus
from typing import Any, Literal, Optional
from urllib.parse import urlparse
from uuid import UUID

import httpx
import structlog
from a2a.client import ClientConfig, ClientFactory
from a2a.client.card_resolver import parse_agent_card
from a2a.types import Message, Part, Role, SendMessageRequest, Task, TaskState
from fastapi import APIRouter, FastAPI, Header, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel
from pydantic_core import to_json
from starlette.routing import Mount

from .agent_card import agent_create_from_card, extract_agent_url
from .card_classifier import HELD_STATUSES, assess, card_record, review_document
from .categories import CATEGORIES, CATEGORY_SLUGS
from .config import settings
from .database import db
from .mcp_server import mcp
from .models import (
    AgentCreate,
    AgentFlag,
    AgentPublic,
    AgentRegister,
    AgentSort,
    CategoryInfo,
    HealthStatus,
    PaginatedAgents,
    RegistrySnapshot,
    RegistryStats,
    UptimeMetrics,
)
from .rate_limits import (
    CHAT,
    FLAG,
    NOT_SENT,
    PREVIEW,
    RECHECK,
    RECHECK_AGENT,
    SUBMIT,
    JevBudget,
    LimitsUnavailableError,
    RateLimitError,
    client_key,
    limit_client,
    prune,
    refresh_limits,
    registration_limits,
    take,
)
from .repositories import AgentRepository, FlagRepository, HealthCheckRepository, StatsRepository
from .single_flight import SingleFlightCache
from .smoke_test import (
    SUPPORTED_BINDINGS,
    TASK_PROBE_USER_AGENT,
    refresh_recovery_notes,
    rejection_message,
    should_reject,
    smoke_test,
)
from .utils import (
    PLAIN_HTTP_MESSAGE,
    InsecureTransportError,
    fetch_agent_card,
    guarded_httpx_client,
    track_api_query,
)
from .validators import (
    REGISTRY_URL_ERROR,
    is_registry_url,
    validate_agent_card,
    validate_well_known_uri,
)


def _agent_create_from_card(
    agent_card: dict[str, Any],
    well_known_uri: str,
    *,
    author_override: Optional[str] = None,
    author_fallback: str = "Unknown",
) -> AgentCreate:
    """HTTP wrapper around agent_card.agent_create_from_card.

    Maps the transport-agnostic ValueError to a 400 so registration/PUT keep
    their existing API contract. The actual card-parsing logic is shared with
    the worker (see app.agent_card).
    """
    try:
        return agent_create_from_card(
            agent_card,
            well_known_uri,
            author_override=author_override,
            author_fallback=author_fallback,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


UNDER_REVIEW_MESSAGE = "Registered. This listing is held for review before it appears in the registry."


async def _submission_budget(request: Request) -> JevBudget:
    """Refuse a submission before any fetch or probe if it could not be classified."""
    await limit_client(db, request, SUBMIT)
    budget = JevBudget(db, client_key(request))
    await budget.ensure_available()
    return budget


async def _create_reviewed(
    agent_repo: AgentRepository, agent_data: AgentCreate, live_card: dict[str, Any], budget: JevBudget,
):
    """Classify the record and live card before inserting, in the same INSERT.

    Fails closed: if Jev cannot classify, the agent is stored as unscored and
    held until the worker scores it. If the budget cannot cover it, nothing is
    stored and the refusal (NOT_SENT) propagates.
    """
    review = await assess(
        {},
        review_document(card_record(agent_data), live_card),
        budget=budget,
        may_grandfather=False,
        deadline=settings.jev_deadline_seconds,
    )
    if review.verdict is None:
        logger.warning("card_classification_failed", well_known_uri=str(agent_data.wellKnownURI))
    created = await agent_repo.create(agent_data, review=review)
    return created, review.status


def _under_review(agent_id) -> JSONResponse:
    # Deliberately says nothing about why, so card authors cannot tune against the classifier.
    return JSONResponse(
        status_code=202,
        content={"id": str(agent_id), "status": "under_review", "message": UNDER_REVIEW_MESSAGE},
    )


async def _prune_counters():
    """Delete ended rate-limit windows hourly, so expiry does not depend on the worker."""
    while True:
        try:
            await prune(db)
        except Exception as exc:
            logger.warning("rate_limit_prune_failed", error=str(exc))
        await asyncio.sleep(3600)


def _make_mcp_app():
    return mcp.http_app(path="/", stateless_http=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup and shutdown events"""
    _mcp = _make_mcp_app()
    # Replace, not append: a mount left by an earlier lifespan (tests run several) would
    # shadow this one with a session manager whose task group has stopped.
    app.router.routes[:] = [r for r in app.router.routes if not (isinstance(r, Mount) and r.path == "/mcp")]
    app.mount("/mcp", _mcp)
    async with _mcp.lifespan(app):
        await db.connect()
        print("✅ Database connected")
        pruning = asyncio.create_task(_prune_counters())
        yield
        pruning.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await pruning
        await db.disconnect()
        print("👋 Database disconnected")


app = FastAPI(
    title="A2A Registry API",
    description="Community-driven directory of AI agents using the A2A Protocol",
    version="1.0.0",
    lifespan=lifespan,
    docs_url="/api/docs",
    redoc_url="/api/redoc",
    openapi_url="/api/openapi.json",
)


@app.exception_handler(RateLimitError)
async def rate_limited_handler(request: Request, exc: RateLimitError):
    logger.info("rate_limited", scope=exc.limit.name.split(":", 1)[0], path=request.url.path)
    return JSONResponse(
        status_code=429,
        content={"detail": exc.limit.message},
        headers={"Retry-After": str(exc.retry_after)},
    )


@app.exception_handler(LimitsUnavailableError)
async def limits_unavailable_handler(request: Request, exc: LimitsUnavailableError):
    logger.error("rate_limits_unavailable", error=str(exc), path=request.url.path)
    return JSONResponse(
        status_code=503,
        content={"detail": "Temporarily unavailable. Retry after the time in the Retry-After header."},
        headers={"Retry-After": "60"},
    )

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Compress responses over 1 KB (GET /snapshot is ~9 MB of JSON). Starlette leaves
# text/event-stream alone, so MCP's SSE replies still stream; nothing else streams.
# Level 6 halves the CPU of the default 9 on the snapshot for ~3% more bytes.
app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=6)

# Create router for all API endpoints
logger = structlog.get_logger()
router = APIRouter()


@router.get("/")
async def root():
    """API root - basic info"""
    return {
        "name": "A2A Registry API",
        "version": "1.0.0",
        "docs": "/docs",
        "endpoints": {
            "agents": "/agents",
            "stats": "/stats",
        },
    }


@router.get("/health")
async def health_check():
    """Health check endpoint for k8s"""
    return {"status": "healthy"}


# ============================================================================
# Agent Endpoints
# ============================================================================


@router.post("/agents/preview")
async def preview_agent(registration: AgentRegister, request: Request):
    """Fetch and validate an Agent Card without registering it."""
    await limit_client(db, request, PREVIEW)
    well_known_uri = str(registration.wellKnownURI)
    uri_errors = validate_well_known_uri(well_known_uri)
    if uri_errors:
        raise HTTPException(status_code=400, detail="; ".join(uri_errors))

    agent_card, error = await fetch_agent_card(well_known_uri)
    if error:
        raise HTTPException(status_code=400, detail=f"Failed to fetch agent card: {error}")
    if agent_card is None:
        raise HTTPException(status_code=500, detail="Internal error: agent card fetch returned no data")

    agent = _agent_create_from_card(
        agent_card, well_known_uri, author_override=registration.author,
    )
    conformance_errors = validate_agent_card(agent_card, strict=True)
    return {
        "agent": agent.model_dump(mode="json", by_alias=True),
        "evidence": {"fetched": True, "conformant": not conformance_errors, "errors": conformance_errors},
    }


async def _apply_card(
    agent_repo: AgentRepository, existing, state: dict, well_known_uri: str, agent_card: dict, budget,
):
    """Write a freshly fetched card over an existing listing (and move it to
    `well_known_uri` if that differs). Shared by admin PUT and self-service
    re-registration, so both go through the same classification and guard.

    `state` is the review state read together with `existing`; its revision
    guards the write, so a listing that changed since is never overwritten."""
    agent_id = existing.id
    agent_data = _agent_create_from_card(
        agent_card, well_known_uri, author_fallback=existing.author,
    )

    # Classify the new content first, then write it and its review in one
    # statement guarded by the revision in `state`, so changed content is never
    # public unscored and a concurrent write is never overwritten.
    review = await assess(
        state,
        review_document(card_record(agent_data), agent_card),
        budget=budget,
        may_grandfather=False,
        deadline=settings.jev_deadline_seconds,
    )
    review_status = review.status if review else state.get("review_status")
    if review is None:
        # Byte-identical to the content already scored: nothing to write.
        if review_status in HELD_STATUSES:
            return _under_review(agent_id)
        return await agent_repo.get_by_id(agent_id)
    try:
        updated = await agent_repo.update(agent_id, agent_data, review=review)
    except Exception as e:
        logger.error("update_agent_failed", error=str(e), exc_info=e)
        raise HTTPException(status_code=500, detail="Failed to update agent")
    if updated is None:
        raise HTTPException(status_code=409, detail="Agent changed while it was being reviewed; retry")
    if review_status in HELD_STATUSES:
        return _under_review(agent_id)
    try:
        return await agent_repo.get_by_id(agent_id)
    except Exception as e:
        logger.error("update_agent_failed", error=str(e), exc_info=e)
        raise HTTPException(status_code=500, detail="Failed to update agent")


_ROOT_CARD_PATHS = ("/.well-known/agent-card.json", "/.well-known/agent.json")


def _host(url: str) -> str:
    host = urlparse(url).hostname or ""
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        pass
    return host.lower().rstrip(".")


def _plain_https_origin(url) -> bool:
    """HTTPS on the default port with no credentials: an origin whose root is
    one operator's, not one selected by a port or by Basic-auth userinfo."""
    try:
        port = url.port
    except ValueError:
        return False
    return url.scheme == "https" and port in (None, 443) and url.username is None and url.password is None


async def _registered_card_names(registered_uri: str, new_uri: str) -> bool:
    """Continuity proof for moving a listing (#208): the card served at the
    URL the listing is registered at names an endpoint, and the new card URL is
    the root well-known card of that endpoint's own host.

    Only the agent's operator controls the root of the host its own card points
    to (on a multi-tenant platform the root belongs to the platform), so a copy
    of someone else's card served elsewhere cannot move their listing.

    This delegates to whoever runs that origin's root; it is not a general
    proof of ownership. A platform operator could move its tenants' listings,
    as it already controls their endpoints.
    """
    new = urlparse(new_uri)
    if not _plain_https_origin(new) or new.query or new.path not in _ROOT_CARD_PATHS:
        return False
    registered_card, error = await fetch_agent_card(registered_uri)
    if error or registered_card is None:
        return False
    try:
        endpoint = extract_agent_url(registered_card)
    except (KeyError, ValueError):
        return False
    # Same origin, not just the same host name: a service on another port of
    # the host may have another operator.
    return bool(endpoint) and _plain_https_origin(urlparse(endpoint)) and _host(endpoint) == _host(new_uri)


def _refreshed(result):
    """A self-service refresh answers 200 (or 202 while held), not 201 Created."""
    if isinstance(result, JSONResponse):
        return result
    return JSONResponse(status_code=200, content=jsonable_encoder(result, by_alias=True))


async def _refreshable(agent_repo: AgentRepository, agent_id) -> tuple:
    """The listing's record and review state read together, or 409 if it may not
    be refreshed: deleted (hidden) and rejected listings stay as they are."""
    snapshot = await agent_repo.get_review_snapshot(agent_id)
    if snapshot is None or snapshot[1].get("review_status") == "rejected":
        raise HTTPException(status_code=409, detail="This listing cannot be refreshed through registration.")
    return snapshot


async def _self_service(agent_repo: AgentRepository, snapshot: tuple, well_known_uri: str, agent_card: dict, budget):
    """Re-registration of a listed agent: refresh it from its registered card,
    or move it to a new card URL when continuity is proven (#208). Authority is
    checked against, and the write guarded by, the same snapshot."""
    stored, state = snapshot
    current_uri = str(stored.wellKnownURI)
    if well_known_uri != current_uri and not await _registered_card_names(current_uri, well_known_uri):
        raise HTTPException(
            status_code=409,
            detail=(
                f"This agent is already listed (id={stored.id}) with wellKnownURI {current_uri}. A listing moves "
                "only to the root card (/.well-known/agent-card.json or /.well-known/agent.json) on the host of the "
                "endpoint that the card at the registered URL declares. Update that card's url, or open an issue."
            ),
        )
    logger.info("agent_self_service", agent_id=str(stored.id),
                kind="refresh" if well_known_uri == current_uri else "move")
    return _refreshed(await _apply_card(agent_repo, stored, state, well_known_uri, agent_card, budget))


async def _register(request: Request, well_known_uri: str, author_claim: Optional[str], *, card_path_rule: bool):
    """Register an agent from its live card. Every stored field comes from the
    card the registry fetched; the submitter supplies only the card URL and an
    author claim, which the card's own provider overrides."""
    budget = await _submission_budget(request)

    if card_path_rule:
        uri_errors = validate_well_known_uri(well_known_uri)
        if uri_errors:
            raise HTTPException(status_code=400, detail="; ".join(uri_errors))
    elif is_registry_url(well_known_uri):
        # POST /agents has always accepted any card path; only the host rule applies.
        raise HTTPException(status_code=400, detail=REGISTRY_URL_ERROR)

    # An agent already listed at this URL, or on this host, is refreshed or
    # moved rather than registered twice (#208).
    agent_repo = AgentRepository(db)
    listed = await agent_repo.get_by_well_known_uri(well_known_uri)
    hostname = urlparse(well_known_uri).hostname or ""
    if listed is None and hostname:
        listed = await agent_repo.get_by_host(hostname)
    # Refused before any outbound work if the listing may not be refreshed.
    snapshot = await _refreshable(agent_repo, listed.id) if listed else None

    # Counted before any outbound work: a refresh of a listed agent against its
    # own budget, anything else as a new registration.
    await take(db, refresh_limits(str(listed.id)) if listed else registration_limits())

    # Fetch the agent card from the wellKnownURI
    agent_card, error = await fetch_agent_card(well_known_uri)
    if error:
        raise HTTPException(status_code=400, detail=f"Failed to fetch agent card: {error}")
    if agent_card is None:
        raise HTTPException(status_code=500, detail="Internal error: agent card fetch returned no data")

    agent_data = _agent_create_from_card(agent_card, well_known_uri, author_override=author_claim)

    # The same agent may already be listed under another card URL: same
    # endpoint (#192), or the same card served from another host.
    matches = {
        match.id: match
        for match in (
            listed,
            await agent_repo.get_by_endpoint_url(str(agent_data.url)),
            await agent_repo.get_by_name_and_author(agent_data.name, agent_data.author),
        )
        if match is not None
    }
    if len(matches) > 1:
        raise HTTPException(
            status_code=409,
            detail="This card matches more than one existing listing; open an issue so a maintainer can resolve it.",
        )
    if matches:
        match = next(iter(matches.values()))
        if snapshot is None:
            # Found only by its card's endpoint or name: this attempt already
            # counted as a registration, and is also charged as a refresh, so the
            # per-listing cap holds whichever way a listing is reached.
            snapshot = await _refreshable(agent_repo, match.id)
            await take(db, refresh_limits(str(match.id)))
        return await _self_service(agent_repo, snapshot, well_known_uri, agent_card, budget)

    # Smoke test: send a real `message/send` to confirm the card actually leads
    # to a working endpoint. Hard-reject categories that indicate a broken card.
    smoke_category, smoke_note, smoke_ms = await smoke_test(well_known_uri)
    if should_reject(smoke_category):
        raise HTTPException(status_code=400, detail=rejection_message(smoke_category) or "Agent failed smoke test")

    # Create agent, then attach smoke-test result as initial maintainer note
    # AND as the first task_conformance datapoint.
    try:
        created_agent, review_status = await _create_reviewed(agent_repo, agent_data, agent_card, budget)
        await agent_repo.update_maintainer_notes(created_agent.id, smoke_note)
        await agent_repo.update_task_conformance(created_agent.id, smoke_category, smoke_ms)
        logger.info("agent_registered", well_known_uri=well_known_uri, smoke=smoke_category, review=review_status)
        if review_status in HELD_STATUSES:
            return _under_review(created_agent.id)
        return await agent_repo.get_by_id(created_agent.id)
    except NOT_SENT:
        raise
    except Exception as e:
        logger.error("create_agent_failed", error=str(e), exc_info=e)
        raise HTTPException(status_code=500, detail="Failed to create agent")


@router.post("/agents/register", response_model=AgentPublic, status_code=201)
async def register_agent_simple(registration: AgentRegister, request: Request):
    """
    Register an agent by its wellKnownURI.

    Just provide the wellKnownURI and we'll fetch the agent card automatically.
    The agent card must be accessible and contain valid A2A Protocol fields.
    """
    well_known_uri = str(registration.wellKnownURI)
    track_api_query("POST /agents/register", wellKnownURI=well_known_uri)
    return await _register(request, well_known_uri, registration.author, card_path_rule=True)


@router.post("/agents", response_model=AgentPublic, status_code=201)
async def register_agent_full(agent: AgentCreate, request: Request):
    """
    Register an agent, accepting a full card payload for compatibility.

    Only `wellKnownURI` and `author` are taken from the payload. Every stored
    field comes from the card fetched from `wellKnownURI`, exactly as with
    POST /agents/register, so a payload cannot publish content its card does
    not declare.
    """
    track_api_query("POST /agents", author=agent.author)
    return await _register(request, str(agent.wellKnownURI), agent.author, card_path_rule=False)


@router.get("/agents", response_model=PaginatedAgents)
async def list_agents(
    skill: Optional[str] = None,
    capability: Optional[str] = None,
    author: Optional[str] = None,
    search: Optional[str] = None,
    conformance: Optional[str] = None,
    healthy: Optional[bool] = None,
    task_verified: Optional[bool] = None,
    category: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    sort: AgentSort = "ranked",
):
    """
    List agents with optional filtering and pagination.

    Query parameters:
    - search: Full-text search across name, description, and author
    - skill: Filter by skill ID
    - capability: Filter by A2A capability (e.g., "streaming")
    - author: Filter by author name (case-insensitive partial match)
    - conformance: Filter by conformance ("standard" or "non-standard")
    - healthy: Filter by health status (true = healthy, false = unhealthy)
    - task_verified: true = only agents whose last A2A message/send probe passed
    - category: category slug from GET /categories (matches primary or secondary)
    - limit: Max results to return (default: 50, max: 100)
    - offset: Pagination offset (default: 0)
    - sort: "ranked" (default) lists verified, reliable agents first. Its order
      follows live notes and uptime, so it is not stable across pages. To walk
      every page, pass sort=created: oldest first by keys that never change.
    """
    # Validate limit
    if limit > 100:
        limit = 100

    # Validate conformance param
    if conformance not in (None, "standard", "non-standard"):
        conformance = None

    if category is not None and category not in CATEGORY_SLUGS:
        raise HTTPException(status_code=400, detail="Unknown category; see GET /categories")

    agent_repo = AgentRepository(db)
    agents, total = await agent_repo.list_agents(
        skill=skill,
        capability=capability,
        author=author,
        search=search,
        conformance=conformance,
        healthy=healthy,
        task_verified=task_verified,
        category=category,
        limit=limit,
        offset=offset,
        sort=sort,
    )

    return PaginatedAgents(
        agents=agents,
        total=total,
        limit=limit,
        offset=offset,
        sort=sort,
    )


@router.get("/categories", response_model=list[CategoryInfo])
async def list_categories():
    """The registry's agent categories with how many public agents are in each.

    Defined in one place (app/categories.py); the website and Jev both use it.
    """
    return await _category_infos()


async def _category_infos() -> list[CategoryInfo]:
    counts = await AgentRepository(db).count_by_category()
    return [
        CategoryInfo(slug=c.slug, label=c.label, description=c.description, agent_count=counts.get(c.slug, 0))
        for c in CATEGORIES
    ]


# Far above the registry's size; the build fails loudly if a snapshot ever holds fewer than `total`.
SNAPSHOT_MAX_AGENTS = 10000

# The snapshot is the API's heaviest read. One rendered body serves every caller for a
# minute, so a burst of edge-cache misses costs one computation, not one each.
SNAPSHOT_TTL_SECONDS = 60
snapshot_cache: SingleFlightCache[bytes] = SingleFlightCache(SNAPSHOT_TTL_SECONDS)


async def _render_snapshot() -> bytes:
    """The RegistrySnapshot document as JSON bytes, serialized once from the repositories'
    results (no intermediate RegistrySnapshot model or str copy) to keep the render's peak
    memory low on a small pod."""
    agents, total = await AgentRepository(db).list_agents(limit=SNAPSHOT_MAX_AGENTS, offset=0)
    return to_json(
        {
            "generated_at": datetime.now(timezone.utc),
            "total": total,
            "agents": agents,
            "uptime": await HealthCheckRepository(db).get_public_uptime_summaries(period_days=30),
            "stats": await StatsRepository(db).get_registry_stats(),
            "categories": await _category_infos(),
        },
        by_alias=True,
    )


@router.get("/admin/snapshot", response_model=RegistrySnapshot)
async def get_registry_snapshot(x_admin_key: Optional[str] = Header(default=None)):
    """Everything the static site build reads, in one response. Admin only (X-Admin-Key):
    it is the API's heaviest read, so bots get the paginated public endpoints instead.

    `agents` are every public agent as GET /agents returns them (same visibility and order);
    `uptime` maps agent id to its 30-day uptime as GET /agents/{id}/uptime reports it, with
    history trimmed to checked_at and success (agents with no checks are absent); `stats` and
    `categories` match GET /stats and GET /categories. Rendered at most once a minute;
    `generated_at` says when.
    """
    _require_admin(x_admin_key)
    return Response(
        content=await snapshot_cache.get(_render_snapshot),
        media_type="application/json",
        headers={"Cache-Control": "no-store"},  # an admin response must never sit in a shared cache
    )


@router.get("/agents/{agent_id}", response_model=AgentPublic)
async def get_agent(agent_id: UUID):
    """Get a single agent by ID with health metrics"""
    agent_repo = AgentRepository(db)
    agent = await agent_repo.get_by_id(agent_id)

    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")

    return agent


@router.post("/agents/{agent_id}/recheck")
async def recheck_agent(agent_id: UUID, request: Request):
    """Re-run the A2A `message/send` probe for a listed agent now.

    For operators who fixed their agent and do not want to wait for the daily
    probe. It only probes the agent's registered wellKnownURI and updates its
    task result and any registry-written note; it cannot change the listing's
    URL or content. Card metadata already refreshes from the live card every
    health cycle (30 min).
    """
    await limit_client(db, request, RECHECK)
    track_api_query("POST /agents/{id}/recheck", agent_id=str(agent_id))
    agent_repo = AgentRepository(db)
    agent = await agent_repo.get_by_id(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    # Per agent as well, so rotating addresses cannot turn the registry into a
    # stream of probes at one third-party endpoint.
    if settings.rate_limit_enabled:
        await take(db, [RECHECK_AGENT.of(str(agent_id))])
    category, note, response_ms = await smoke_test(str(agent.wellKnownURI), user_agent=TASK_PROBE_USER_AGENT)
    await agent_repo.update_task_conformance(agent_id, category, response_ms)
    await refresh_recovery_notes(agent, category, agent_repo)
    return {
        "id": str(agent_id),
        "task_conformance": {"category": category, "passed": category == "WORKING", "response_ms": response_ms},
        "note": note,
    }


@router.put("/agents/{agent_id}", response_model=AgentPublic)
async def update_agent(
    agent_id: UUID,
    request: Request,
    x_admin_key: Optional[str] = Header(default=None),
):
    """
    Re-fetch and update an agent's metadata from its wellKnownURI.

    By default re-fetches the agent's current wellKnownURI. To point the agent
    at a new discovery URL (e.g. its old host rotated or 404s), send a JSON body
    `{"wellKnownURI": "https://new-host/.well-known/agent-card.json"}`. The new
    URL is fetched, validated, and persisted on success. With no body the
    existing URI is used (backward compatible).
    """
    _require_admin(x_admin_key)
    track_api_query("PUT /agents/{id}", agent_id=str(agent_id))
    # Admin updates skip per-client limits but still count against the Jev ceiling.
    budget = JevBudget(db)
    await budget.ensure_available()

    agent_repo = AgentRepository(db)
    existing = await agent_repo.get_by_id(agent_id, include_held=True)
    if not existing:
        raise HTTPException(status_code=404, detail="Agent not found")

    # Optionally accept a new wellKnownURI from the request body. Tolerate an
    # absent/empty/non-JSON body so a plain PUT (re-fetch existing) still works.
    new_uri = None
    if request.headers.get("content-type", "").startswith("application/json"):
        try:
            body = await request.json()
        except Exception:
            body = {}
        if isinstance(body, dict):
            new_uri = body.get("wellKnownURI") or None

    existing_uri = str(existing.wellKnownURI)
    if new_uri and str(new_uri) != existing_uri:
        well_known_uri = str(new_uri)
        uri_errors = validate_well_known_uri(well_known_uri)
        if uri_errors:
            raise HTTPException(status_code=400, detail="; ".join(uri_errors))

        # Don't let a URI change collide with a *different* agent's record.
        uri_owner = await agent_repo.get_by_well_known_uri(well_known_uri)
        if uri_owner and uri_owner.id != agent_id:
            raise HTTPException(
                status_code=409,
                detail=f"That wellKnownURI is already registered to a different agent (id={uri_owner.id}).",
            )
        hostname = urlparse(well_known_uri).hostname or ""
        if hostname:
            host_owner = await agent_repo.get_by_host(hostname)
            if host_owner and host_owner.id != agent_id:
                raise HTTPException(
                    status_code=409,
                    detail=f"An agent from this host is already registered: '{host_owner.name}' (id={host_owner.id}).",
                )
    else:
        well_known_uri = existing_uri

    agent_card, error = await fetch_agent_card(well_known_uri)
    if error:
        raise HTTPException(status_code=400, detail=f"Failed to fetch agent card: {error}")
    if agent_card is None:
        raise HTTPException(status_code=500, detail="Internal error: agent card fetch returned no data")

    state = await agent_repo.get_review_state(agent_id) or {}
    return await _apply_card(agent_repo, existing, state, well_known_uri, agent_card, budget)


@router.delete("/agents/{agent_id}", status_code=204)
async def delete_agent(agent_id: UUID, x_admin_key: Optional[str] = Header(default=None)):
    """Delete an agent (admin only)."""
    _require_admin(x_admin_key)
    track_api_query("DELETE /agents/{id}", agent_id=str(agent_id))

    agent_repo = AgentRepository(db)
    agent = await agent_repo.get_by_id(agent_id, include_held=True)

    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")

    await agent_repo.delete(agent_id)
    return JSONResponse(status_code=204, content={})


@router.post("/admin/agents/{agent_id}/restore")
async def restore_agent(agent_id: UUID, x_admin_key: Optional[str] = Header(default=None)):
    """Un-hide an agent that was deleted or auto-hidden as dead (admin only).

    The card must be reachable now, and it is reviewed like any refresh while
    the agent is still hidden: unchanged content is restored as it was,
    changed content is classified first and lands with its review in the same
    statement that un-hides it, so a card that changed while hidden is never
    published unreviewed. The fetch is recorded as a successful health check
    so the dead-agent rule does not hide it again before the next worker check.
    The final write is guarded by the snapshot's revision, so a retire in between wins.
    """
    _require_admin(x_admin_key)
    agent_repo = AgentRepository(db)
    snapshot = await agent_repo.get_hidden_snapshot(agent_id)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="No hidden agent with this id")
    stored, state = snapshot
    well_known_uri = str(stored.wellKnownURI)
    budget = JevBudget(db)
    await budget.ensure_available()

    start = time.monotonic()
    agent_card, error = await fetch_agent_card(well_known_uri)
    if error or agent_card is None:
        raise HTTPException(status_code=409, detail=f"The agent's card is not reachable, so it stays hidden: {error}")
    elapsed_ms = int((time.monotonic() - start) * 1000)
    agent_data = _agent_create_from_card(agent_card, well_known_uri, author_fallback=stored.author)
    review = await assess(
        state,
        review_document(card_record(agent_data), agent_card),
        budget=budget,
        may_grandfather=False,
        deadline=settings.jev_deadline_seconds,
    )

    await HealthCheckRepository(db).create(agent_id, 200, elapsed_ms, True, None, source="admin")
    if review is None:
        restored = await agent_repo.restore(agent_id, state["review_revision"])
        status = state.get("review_status")
    else:
        restored = await agent_repo.update(agent_id, agent_data, review=review, unhide=True) is not None
        status = review.status
    if not restored:
        raise HTTPException(status_code=409, detail="Agent changed while it was being restored; retry")
    logger.info("admin_agent_restored", agent_id=str(agent_id), rescored=review is not None)
    return {"id": str(agent_id), "hidden": False, "public": status not in HELD_STATUSES}


# ============================================================================
# Health Check Endpoints
# ============================================================================


@router.get("/agents/{agent_id}/health", response_model=HealthStatus)
async def get_agent_health(agent_id: UUID):
    """Get current health status for an agent (last 24 hours)"""
    health_repo = HealthCheckRepository(db)
    status = await health_repo.get_health_status(agent_id)

    if not status:
        raise HTTPException(status_code=404, detail="No health check data available")

    return status


@router.get("/agents/{agent_id}/uptime", response_model=UptimeMetrics)
async def get_agent_uptime(agent_id: UUID, period_days: int = 30):
    """Get historical uptime metrics for an agent"""
    # Validate period
    if period_days > 90:
        period_days = 90

    health_repo = HealthCheckRepository(db)
    metrics = await health_repo.get_uptime_metrics(agent_id, period_days)

    if not metrics:
        raise HTTPException(status_code=404, detail="No uptime data available")

    return metrics


# ============================================================================
# Stats Endpoints
# ============================================================================


@router.get("/stats", response_model=RegistryStats)
async def get_registry_stats():
    """Get registry-wide statistics"""
    stats_repo = StatsRepository(db)
    return await stats_repo.get_registry_stats()


# ============================================================================
# Moderation Endpoints
# ============================================================================


@router.post("/agents/{agent_id}/flag", status_code=201)
async def flag_agent(agent_id: UUID, flag: AgentFlag, request: Request):
    """Community flag/report an agent"""
    await limit_client(db, request, FLAG)
    track_api_query("POST /agents/{id}/flag", agent_id=str(agent_id))

    client_ip = client_key(request)

    flag_repo = FlagRepository(db)
    await flag_repo.create_flag(agent_id, flag.reason.value, client_ip, flag.details)

    agent_repo = AgentRepository(db)
    await agent_repo.increment_flag_count(agent_id)

    return {"message": "Flag recorded"}


# ============================================================================
# Chat Proxy Endpoint
# ============================================================================


class ChatRequest(BaseModel):
    message: str
    context_id: Optional[str] = None


_BLOCKED_HOSTS = frozenset({
    "localhost",
    "metadata.google.internal",
    "metadata.google",
    "kubernetes.default.svc",
})

_BLOCKED_SUFFIXES = (".internal", ".local", ".svc", ".cluster.local")


def _is_private_url(url: str) -> bool:
    """Return True if the URL resolves to a private/internal address (SSRF guard)."""
    try:
        host = urlparse(url).hostname or ""
        addr = ipaddress.ip_address(host)
        return addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved
    except ValueError:
        # hostname — block well-known internal names
        return host in _BLOCKED_HOSTS or any(host.endswith(s) for s in _BLOCKED_SUFFIXES)


def _client_target_url(client) -> Optional[str]:
    """The URL the SDK client's transport will POST to, or None if it can't be
    determined.

    Used to re-run the SSRF guard against the actual send target after the card
    is (re)fetched at chat time. Callers MUST fail closed on None: if we can't
    read the target a future SDK change could hide from us, we must not send,
    rather than fall back to a stale guard.
    """
    transport = getattr(client, "_transport", None) or getattr(client, "transport", None)
    return getattr(transport, "url", None) if transport else None


def _extract_text_from_parts(parts) -> str:
    """Join text content from a list of Part messages."""
    return "".join(p.text for p in parts if p.text)


def _extract_text(result) -> str:
    """Extract text from a StreamResponse."""
    if isinstance(result, Message):
        return _extract_text_from_parts(result.parts)
    if isinstance(result, Task):
        # Check artifacts first
        if result.artifacts:
            text = "".join(
                _extract_text_from_parts(artifact.parts)
                for artifact in result.artifacts
            )
            if text:
                return text
        # Fallback: status message
        if result.status.HasField("message"):
            text = _extract_text_from_parts(result.status.message.parts)
            if text:
                return text
        # Fallback: last agent message in history
        if result.history:
            for msg in reversed(result.history):
                if msg.role == Role.ROLE_AGENT:
                    text = _extract_text_from_parts(msg.parts)
                    if text:
                        return text
        return f"Task {TaskState.Name(result.status.state)}"
    return "No response"


# One budget for card fetch and SDK consumption, below the 100s gateway timeout.
CHAT_DEADLINE_SECONDS = 60.0


@router.post("/agents/{agent_id}/chat")
async def chat_with_agent(agent_id: UUID, body: ChatRequest, request: Request):
    """Proxy a chat message to an agent via the a2a-sdk."""
    await limit_client(db, request, CHAT)
    agent_repo = AgentRepository(db)
    agent = await agent_repo.get_by_id(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")

    if _is_private_url(str(agent.url)):
        raise HTTPException(status_code=400, detail="Agent URL is not publicly reachable")
    # A listing's own state, shown on its record: refused before any network call.
    if agent.transport != "https":
        raise HTTPException(status_code=400, detail=PLAIN_HTTP_MESSAGE)

    context_id = body.context_id or str(uuid.uuid4())
    message = Message(
        message_id=str(uuid.uuid4()),
        context_id=context_id,
        role=Role.ROLE_USER,
        parts=[Part(text=body.message)],
    )

    health_repo = HealthCheckRepository(db)
    start = time.monotonic()
    try:
        async with asyncio.timeout(CHAT_DEADLINE_SECONDS):
            # Build the client from the agent's *card*, not the wellKnownURI host.
            # Many agents publish their card on a public domain but run the actual
            # A2A handler elsewhere (Cloudflare Workers, etc.); the card's `url`
            # (mapped by parse_agent_card into supportedInterfaces[0].url) is the
            # real endpoint. Deriving the base from the wellKnownURI host instead
            # sent JSON-RPC POSTs to the wrong host and 502'd (#135).
            #
            # The card is refetched from the agent's stored, already-validated
            # wellKnownURI — never from request-controlled input.
            card_dict, card_error = await fetch_agent_card(str(agent.wellKnownURI), https_only=True)
            if card_error or card_dict is None:
                elapsed_ms = int((time.monotonic() - start) * 1000)
                detail = f"Could not load agent card: {card_error or 'no data'}"
                await health_repo.create(agent_id, 502, elapsed_ms, False, detail, source='chat')
                raise HTTPException(status_code=502, detail=detail)

            # https_only: the endpoint the SDK selects, and any redirect from it,
            # must use HTTPS too, or nothing is sent.
            async with guarded_httpx_client(https_only=True, timeout=30.0) as http_client:
                factory = ClientFactory(
                    ClientConfig(
                        httpx_client=http_client, streaming=False, supported_protocol_bindings=SUPPORTED_BINDINGS,
                    ),
                )
                client = factory.create(parse_agent_card(card_dict))

                # SSRF guard on the ACTUAL send target. The stored agent.url was
                # checked above, but #135 refetches the card at chat time, so the
                # transport may target a different (freshly parsed) url. Re-check it
                # so a card that rotated to a private/internal address (127.0.0.1,
                # the GCP metadata host, etc.) can't be used to pivot.
                #
                # Fail closed: if we can't read the actual target (None), reject
                # rather than send — a future SDK that hides the transport url must
                # not silently bypass this guard.
                target_url = _client_target_url(client)
                if target_url is None or _is_private_url(target_url):
                    elapsed_ms = int((time.monotonic() - start) * 1000)
                    await health_repo.create(
                        agent_id, 400, elapsed_ms, False,
                        "Agent endpoint is not publicly reachable", source='chat',
                    )
                    raise HTTPException(status_code=400, detail="Agent endpoint is not publicly reachable")

                send_request = SendMessageRequest(message=message)
                response_text = ""
                async with contextlib.aclosing(client.send_message(send_request)) as events:
                    async for event in events:
                        if event.HasField("task"):
                            response_text = _extract_text(event.task)
                        elif event.HasField("message"):
                            response_text = _extract_text(event.message)
                # Real text from the agent, not a bare task state or nothing at all.
                answered = bool(response_text) and not response_text.startswith("Task TASK_STATE_")
                response_text = response_text or "No response"
    except InsecureTransportError:
        elapsed_ms = int((time.monotonic() - start) * 1000)
        detail = "Agent endpoint does not use HTTPS. The registry only sends messages to agents over HTTPS."
        await health_repo.create(agent_id, 400, elapsed_ms, False, detail, source='chat')
        raise HTTPException(status_code=400, detail=detail)
    except (TimeoutError, httpx.TimeoutException):
        elapsed_ms = int((time.monotonic() - start) * 1000)
        await health_repo.create(agent_id, 504, elapsed_ms, False, "Agent request timed out", source='chat')
        raise HTTPException(status_code=504, detail="Agent request timed out")
    except httpx.HTTPStatusError as exc:
        elapsed_ms = int((time.monotonic() - start) * 1000)
        code = exc.response.status_code
        try:
            phrase = HTTPStatus(code).phrase
        except ValueError:
            phrase = "Unknown"
        error_msg = f"Agent returned {code} {phrase}"
        await health_repo.create(agent_id, code, elapsed_ms, False, error_msg, source='chat')
        raise HTTPException(status_code=code, detail=error_msg)
    except httpx.RequestError as exc:
        elapsed_ms = int((time.monotonic() - start) * 1000)
        logger.warning("chat_agent_unreachable", agent_id=str(agent_id), error=str(exc))
        await health_repo.create(agent_id, 502, elapsed_ms, False, "Agent unreachable", source='chat')
        raise HTTPException(status_code=502, detail="Agent unreachable")
    except HTTPException:
        # Already-formed HTTP errors (e.g. card-load failure above) carry their
        # own status/detail and a health row was already recorded — re-raise as-is.
        raise
    except Exception:
        elapsed_ms = int((time.monotonic() - start) * 1000)
        logger.exception("chat_proxy_error", agent_id=str(agent_id))
        await health_repo.create(agent_id, 502, elapsed_ms, False, "Agent returned an unexpected error", source='chat')
        raise HTTPException(status_code=502, detail="Agent returned an unexpected error")

    if answered:
        # Best effort: the agent has already answered (and may have acted), so a
        # failed bookkeeping write must never turn that into an error.
        try:
            await agent_repo.record_chat_success(agent_id)
        except Exception as exc:
            logger.warning("chat_success_record_failed", agent_id=str(agent_id), error=type(exc).__name__)
    return {"response": response_text, "context_id": context_id}


# ============================================================================
# Admin Endpoints
# ============================================================================


def _require_admin(x_admin_key: Optional[str]):
    if not settings.admin_api_key or x_admin_key != settings.admin_api_key:
        raise HTTPException(status_code=403, detail="Forbidden")


class MaintainerNotesUpdate(BaseModel):
    notes: Optional[str] = None


@router.patch("/agents/{agent_id}/notes", status_code=200)
async def update_maintainer_notes(
    agent_id: UUID,
    body: MaintainerNotesUpdate,
    x_admin_key: Optional[str] = Header(default=None),
):
    """Set or clear maintainer notes for an agent (admin only). Supports markdown."""
    _require_admin(x_admin_key)

    agent_repo = AgentRepository(db)
    updated = await agent_repo.update_maintainer_notes(agent_id, body.notes)
    if not updated:
        raise HTTPException(status_code=404, detail="Agent not found")
    return {"message": "Maintainer notes updated", "maintainer_notes": body.notes}


@router.get("/admin/flags")
async def list_flags(x_admin_key: Optional[str] = Header(default=None), limit: int = 100, offset: int = 0):
    """List all agent flags (admin only)"""
    _require_admin(x_admin_key)
    flag_repo = FlagRepository(db)
    flags = await flag_repo.list_flags(limit=limit, offset=offset)
    return {"flags": [f.model_dump(mode="json") for f in flags]}


class ReviewDecision(BaseModel):
    decision: Literal["approve", "reject"]
    card_sha256: str  # jev_card_sha256 from the review queue entry being decided


@router.get("/admin/review")
async def list_review_queue(x_admin_key: Optional[str] = Header(default=None)):
    """Agents Jev flagged or could not classify, highest score first (admin only)."""
    _require_admin(x_admin_key)
    queue = await AgentRepository(db).list_review_queue()
    return {"agents": jsonable_encoder(queue)}


@router.post("/admin/agents/{agent_id}/review")
async def decide_review(agent_id: UUID, body: ReviewDecision, x_admin_key: Optional[str] = Header(default=None)):
    """Approve (publish) a queued agent, or reject (hide) any agent (admin only).

    Approval covers the scored content named by `card_sha256`; a later change
    is classified again. Unscored agents cannot be approved. Rejection works on
    any agent with a scored fingerprint that is not already rejected,
    including one Jev scored clean. Every
    decision is recorded in admin_actions.
    """
    _require_admin(x_admin_key)
    approve = body.decision == "approve"
    decided = await AgentRepository(db).decide_review(agent_id, approve, body.card_sha256)
    if not decided:
        raise HTTPException(
            status_code=409,
            detail="Agent cannot take this decision (already decided, not queued for approval, or unscored), "
            "or its card changed since this review",
        )
    logger.info("admin_review_decision", agent_id=str(agent_id), decision=body.decision)
    return {"id": str(agent_id), "review_status": "approved" if approve else "rejected"}


@router.get("/admin/agents/{agent_id}/review")
async def get_admin_review(agent_id: UUID, x_admin_key: Optional[str] = Header(default=None)):
    """Review status and fingerprint of one agent, held or not (admin only).

    Gives the `card_sha256` a decision needs for agents outside the queue.
    """
    _require_admin(x_admin_key)
    state = await AgentRepository(db).get_admin_review(agent_id)
    if not state:
        raise HTTPException(status_code=404, detail="Agent not found")
    return {"id": str(state["id"]), "review_status": state["review_status"],
            "card_sha256": state["jev_card_sha256"], "review_revision": state["review_revision"]}


# ============================================================================
# Mount router at both / and /api prefixes for GKE Gateway compatibility
# ============================================================================

# Include router at root (for direct access and docker-compose)
app.include_router(router)

# Include router at /api prefix (for GKE Gateway HTTPRoute)
app.include_router(router, prefix="/api")

# MCP is mounted dynamically inside lifespan() to get a fresh instance each time


# ============================================================================
# AI Discoverability Endpoints
# ============================================================================


@app.get("/.well-known/ai-plugin.json", include_in_schema=False)
async def ai_plugin():
    """OpenAI plugin manifest for AI system auto-discovery"""
    return {
        "schema_version": "v1",
        "name_for_human": "A2A Registry",
        "name_for_model": "a2a_registry",
        "description_for_human": "Community-driven directory of AI agents implementing the A2A Protocol.",
        "description_for_model": (
            "Search and discover AI agents that implement the A2A (Agent-to-Agent) Protocol. "
            "You can list agents, filter by skill or capability, search by keyword, and retrieve "
            "detailed agent cards including endpoints, supported modes, and conformance status. "
            "Agents self-register via a REST API and are health-checked every 30 minutes."
        ),
        "auth": {"type": "none"},
        "api": {
            "type": "openapi",
            "url": "https://a2aregistry.org/api/openapi.json",
        },
        "logo_url": "https://a2aregistry.org/logo.png",
        "contact_email": "hello@a2aregistry.org",
        "legal_info_url": "https://a2aregistry.org",
    }


@app.get("/llms.txt", response_class=PlainTextResponse, include_in_schema=False)
async def llms_txt():
    """Plain-text description of the registry for LLMs that crawl for context"""
    return """\
# A2A Registry

A2A Registry (https://a2aregistry.org) is a live, public directory of AI agents
that implement the A2A (Agent-to-Agent) Protocol — an open standard for
interoperable AI agent communication.

## What is the A2A Protocol?

The A2A Protocol defines a standard way for AI agents to advertise their
capabilities, accept tasks, and communicate with each other. Each agent publishes
an "agent card" at a well-known URI (e.g. https://example.com/.well-known/agent.json)
describing its name, description, skills, supported input/output modes, and
A2A capabilities (streaming, push notifications, state transition history).

## Registry API

Base URL: https://a2aregistry.org/api

### Key Endpoints

- GET  /agents              List/search agents (params: search, skill, capability, author, conformance, healthy, limit, offset)
- GET  /agents/{id}         Get a single agent by UUID (includes health metrics, maintainer notes)
- POST /agents/register     Register an agent by providing its wellKnownURI
- GET  /agents/{id}/health  Current health status (last 24 hours)
- GET  /agents/{id}/uptime  Historical uptime metrics
- GET  /agents/{id}/chat    Send a message to an agent via the A2A chat proxy
- GET  /stats               Registry-wide statistics (total agents, trending skills, health %)

### Filtering

- ?search=<keyword>         Full-text search across name, description, author, skill names, and skill tags
- ?skill=<skill-id>         Filter agents that have a specific skill tag
- ?capability=streaming     Filter by A2A capability (streaming | pushNotifications | stateTransitionHistory)
- ?conformance=standard     Only strict A2A spec-compliant agents
- ?conformance=non-standard Non-conformant or unvalidated agents
- ?healthy=true             Only agents that passed their last health check

### OpenAPI / Interactive Docs

Full OpenAPI spec: https://a2aregistry.org/api/openapi.json
Interactive docs:  https://a2aregistry.org/api/docs

## MCP Server

The registry also exposes an MCP (Model Context Protocol) server at:
  https://a2aregistry.org/mcp/

MCP tools available:
- search_agents(query, limit)                          Search agents by keyword
- list_agents(skill, capability, author, conformance)  List with filters
- get_agent(agent_id)                                  Get agent by UUID
- list_skills(limit)                                   List all skills by popularity
- get_registry_stats()                                 Registry-wide statistics

## Registering an Agent

POST https://a2aregistry.org/api/agents/register
Content-Type: application/json

{"wellKnownURI": "https://your-agent.example.com/.well-known/agent.json"}

The registry fetches the agent card automatically and validates A2A conformance.
Health checks run every 30 minutes.

## Conformance

- conformance: true  = strict A2A spec compliant (validated by the worker)
- conformance: false = non-conformant
- conformance: null  = not yet validated
"""


# ============================================================================
# Error Handlers
# ============================================================================


@app.exception_handler(404)
async def not_found_handler(request: Request, exc: HTTPException):
    """Custom 404 handler"""
    return JSONResponse(
        status_code=404,
        content={"detail": "Resource not found", "path": str(request.url)},
    )


@app.exception_handler(500)
async def internal_error_handler(request: Request, exc: Exception):
    """Custom 500 handler.

    Log the exception server-side; never return the raw exception text to the
    client (it can leak stack/DB internals, paths, and secrets). See #140.
    """
    logger.error("internal_error", path=str(request.url), error=str(exc), exc_info=exc)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error"},
    )
