#!/usr/bin/env python3
"""Health check worker - background service to monitor agent health"""

import asyncio
import json
import time
from collections import Counter
from datetime import timedelta
from pathlib import Path
from typing import Any, Optional

import aiohttp
from pydantic import HttpUrl, TypeAdapter

from app.agent_card import extract_agent_url, extract_protocol_version
from app.card_classifier import assess, card_record, review_document
from app.config import settings
from app.database import db
from app.logging_config import configure_logging, get_logger
from app.models import AgentCreate, Capabilities
from app.rate_limits import NOT_SENT, JevBudget, prune
from app.repositories import AgentRepository, HealthCheckRepository
from app.smoke_test import TASK_PROBE_USER_AGENT, refresh_recovery_notes, smoke_test
from app.utils import get_following_safe_redirects, is_https
from app.validators import _normalise_fields, validate_agent_card

HEARTBEAT_FILE = Path("/tmp/worker-heartbeat")

# Cycle counter for throttling dead agent checks
_cycle_count = 0
# Check dead agents every N cycles (e.g. 48 cycles * 30 min = ~daily)
DEAD_AGENT_CHECK_INTERVAL = 48
# Task probe staleness: re-probe an agent if its last `message/send` check is
# older than this. DB-backed (task_conformance_checked_at), so the schedule
# survives worker restarts — every cycle re-evaluates which agents are stale.
TASK_PROBE_STALENESS = "24 hours"

configure_logging(json_logs=True)
logger = get_logger(__name__)


# Agent Card fields the worker keeps in sync with the live card. Excludes
# wellKnownURI (only the admin PUT changes discovery URLs) and registry-owned
# extensions such as author/contact/license/pricing.
_REFRESHED_FIELDS = (
    "name",
    "version",
    "url",
    "protocolVersion",
    "description",
    "provider",
    "security",
    "securitySchemes",
    "documentationUrl",
    "iconUrl",
    "supportsAuthenticatedExtendedCard",
    "capabilities",
    "defaultInputModes",
    "defaultOutputModes",
    "skills",
)


# Coerce candidate URLs the same way the stored record does on read (the `url`
# column round-trips through AgentBase.url: HttpUrl). Without this, a card URL
# of "https://x.com" diffs forever against the stored "https://x.com/" that
# HttpUrl produces, causing a rewrite every cycle.
_HTTP_URL_ADAPTER = TypeAdapter(HttpUrl)


def _canonical_url(value: str) -> str:
    """Render a URL in the same canonical form HttpUrl uses, or return it
    unchanged if it can't be parsed (the strict-validity gate already ran)."""
    try:
        return str(_HTTP_URL_ADAPTER.validate_python(value))
    except Exception:
        return value


def _raw_str(value) -> bool:
    """True if `value` is a present, non-empty string."""
    return isinstance(value, str) and bool(value.strip())


def _raw_has(raw_card: dict, *keys: str) -> bool:
    """True if the RAW card carries a present, non-empty string under any of the
    given key spellings.

    Presence is judged against the raw (pre-normalisation) card on purpose:
    _normalise_fields injects defaults (e.g. version='1.0.0' via setdefault),
    so a normalised card always *looks* like it has a version even when the live
    card omitted it. Reading presence from the raw card is what stops a default
    from clobbering real stored data (PR #154 BLOCKING #1)."""
    return any(_raw_str(raw_card.get(key)) for key in keys)


def _first_interface(raw_card: dict) -> Optional[dict]:
    """The first declared interface entry in a v1.0 card (interfaces[] or
    supportedInterfaces[]), or None for a v0.3 (top-level url) card.

    Mirrors how app.agent_card's extractors locate the interface so presence
    detection and value extraction agree on the same source.
    """
    for key in ("interfaces", "supportedInterfaces"):
        entries = raw_card.get(key)
        if isinstance(entries, list) and entries and isinstance(entries[0], dict):
            return entries[0]
    return None


def _raw_has_endpoint(raw_card: dict) -> bool:
    """True if the RAW card declares a usable endpoint URL — top-level `url`
    (v0.3) OR a nested interfaces[0].url (v1.0). A list under `interfaces` is
    not itself a string, so _raw_has can't see it; this is the #127-class
    top-level-vs-nested trap the worker must handle for v1.0 cards."""
    if _raw_str(raw_card.get("url")):
        return True
    iface = _first_interface(raw_card)
    return iface is not None and _raw_str(iface.get("url"))


def _raw_has_protocol_version(raw_card: dict) -> bool:
    """True if the RAW card declares a protocol version — top-level (either
    spelling, v0.3) OR a nested interfaces[0].protocolVersion (v1.0)."""
    if _raw_has(raw_card, "protocolVersion", "protocol_version"):
        return True
    iface = _first_interface(raw_card)
    return iface is not None and _raw_str(iface.get("protocolVersion"))


def _present_card_fields(raw_card: dict, normalised: dict) -> dict:
    """The displayed fields actually present (non-empty) in the live card.

    Presence is decided from `raw_card` (so injected defaults never count);
    values come from `normalised` (so snake_case spellings and v0.3/v1.0 shape
    differences are already resolved by _normalise_fields, which lifts a v1.0
    interfaces[0].url/protocolVersion to top level). A field absent from the raw
    card is omitted entirely — never written with a default.
    """
    fields: dict[str, Any] = {}

    if _raw_has(raw_card, "name"):
        fields["name"] = normalised["name"]
    if _raw_has(raw_card, "version"):
        fields["version"] = normalised["version"]
    # description may legitimately be empty; only a present non-empty string is
    # authoritative, so we never blank a real stored description.
    if _raw_has(raw_card, "description"):
        fields["description"] = normalised["description"]

    # url present iff the card declares an endpoint, top-level OR nested (v1.0).
    if _raw_has_endpoint(raw_card):
        try:
            url = extract_agent_url(normalised)
            if _raw_str(url):
                # Canonicalise so it compares/writes stably against the stored
                # HttpUrl form (avoids per-cycle rewrites on a trailing slash).
                fields["url"] = _canonical_url(url)
        except KeyError:
            pass

    # protocolVersion present iff declared top-level OR nested (v1.0).
    if _raw_has_protocol_version(raw_card):
        protocol_version = extract_protocol_version(normalised)
        # Sentinel 'unknown' means we couldn't actually read one — don't write it.
        if isinstance(protocol_version, str) and protocol_version not in ("", "unknown"):
            fields["protocolVersion"] = protocol_version

    # These optional structures are authoritative when explicitly present on a
    # strict-valid card. Absence is not treated as a deletion: that preserves a
    # previously stored declaration if an agent temporarily serves a partial card.
    if isinstance(normalised.get("provider"), dict):
        fields["provider"] = normalised["provider"]
    if isinstance(normalised.get("security"), list):
        fields["security"] = normalised["security"]
    if isinstance(normalised.get("securitySchemes"), dict):
        fields["securitySchemes"] = normalised["securitySchemes"]

    for raw_keys, field in (
        (("documentationUrl", "documentation_url"), "documentationUrl"),
        (("iconUrl", "icon_url"), "iconUrl"),
    ):
        if _raw_has(raw_card, *raw_keys) and _raw_str(normalised.get(field)):
            fields[field] = _canonical_url(normalised[field])

    capabilities = raw_card.get("capabilities")
    if isinstance(capabilities, dict):
        fields["capabilities"] = Capabilities.model_validate(
            normalised["capabilities"]
        ).model_dump(mode="json", exclude_none=True)
    if isinstance(normalised.get("supportsAuthenticatedExtendedCard"), bool) and (
        "supportsAuthenticatedExtendedCard" in raw_card
        or "supports_authenticated_extended_card" in raw_card
        or (
            isinstance(capabilities, dict)
            and isinstance(capabilities.get("extendedAgentCard"), bool)
        )
    ):
        fields["supportsAuthenticatedExtendedCard"] = normalised[
            "supportsAuthenticatedExtendedCard"
        ]

    for raw_keys, field in (
        (("defaultInputModes", "default_input_modes"), "defaultInputModes"),
        (("defaultOutputModes", "default_output_modes"), "defaultOutputModes"),
        (("skills",), "skills"),
    ):
        if any(key in raw_card for key in raw_keys) and isinstance(
            normalised.get(field), list
        ):
            fields[field] = normalised[field]

    return fields


def _jsonable(value):
    """Recursively convert model-backed JSON values to plain Python values."""
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json", exclude_none=True)
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    return value


def _comparable(value):
    """Return a stable representation for comparing model-backed JSON fields."""
    value = _jsonable(value)
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True, separators=(",", ":"))
    return str(value)


def _material_changes(stored, changed: dict) -> tuple[dict, dict]:
    """Drop phantom changes and return the candidate record in stored form.

    Cards often carry keys our models discard (e.g. provider.location, extra
    skill fields). Raw comparison then reports the same change every cycle
    although the stored record would not change. Validating the candidate
    through the model, as a write would, keeps only fields whose stored form
    actually differs, and gives a candidate that fingerprints stably.
    """
    try:
        before = card_record(stored)
    except Exception:
        before = {}
    merged = {**before, **{field: _jsonable(value) for field, value in changed.items()}}
    try:
        after = card_record(AgentCreate.model_validate(merged))
    except Exception:
        # Not representable as a stored record: keep the raw diff and let the
        # guarded write and classification decide.
        return changed, merged
    return {field: value for field, value in changed.items() if after.get(field) != before.get(field)}, after


async def refresh_agent_metadata(
    stored,
    card_data: dict,
    agent_repo: AgentRepository,
    *,
    conformance_errors: Optional[list] = None,
    classify: bool = False,
) -> bool:
    """Re-sync displayed card metadata (name/version/url/protocolVersion/
    description and other explicit Agent Card declarations) from the live card
    when they have drifted.

    Safety invariants (data-integrity, see PR #154 review):
    - Only refreshes from a STRICT-valid card. If the live card has any
      conformance errors, we skip — a degraded-but-parseable card must not
      overwrite good stored data. Pass the strict-validation result in via
      `conformance_errors`; when omitted we compute it here.
    - Writes only the explicit Agent Card whitelist via a column-scoped patch,
      never registry-owned fields or the full record.
    - Never writes a missing/empty card field over a stored value (see
      _present_card_fields) and never changes wellKnownURI.
    - With `classify`, the record as it would read after this refresh, plus
      the live card, is classified by Jev BEFORE anything is written, and the
      metadata and its review land in one guarded statement. The first score
      of an already-published agent only flags it. A degraded card
      refreshes no metadata but is still classified, because callers read it.

    Returns True if an update was written.
    """
    state: dict = {}
    if classify:
        # Diff and classify against a fresh snapshot of the record and its
        # review state, never the copy loaded at the start of the cycle.
        snapshot = await agent_repo.get_review_snapshot(stored.id)
        if snapshot is None:
            return False
        stored, state = snapshot
        if state.get("review_status") == "rejected":
            # A rejection is sticky, so scoring could only spend; and a rejected
            # listing's record is not refreshed from its card.
            return False

    # _normalise_fields returns a new dict (it does not mutate card_data), so
    # card_data stays the RAW live card for presence detection.
    normalised = _normalise_fields(card_data)

    errors = conformance_errors
    if errors is None:
        errors = validate_agent_card(card_data, strict=True)
    changed: dict = {}
    if not errors:
        # A degraded card refreshes nothing. Conformance is recorded separately.
        present = _present_card_fields(card_data, normalised)
        changed = {
            field: value
            for field, value in present.items()
            if _comparable(getattr(stored, field, None)) != _comparable(value)
        }
    changed, candidate = _material_changes(stored, changed)

    review = None
    if classify:
        # An agent's first score in the worker is flag-only, whether or not the
        # refresh sees changes: provider/skills comparisons can report drift on
        # every cycle for an unchanged card, so "no changes" cannot identify
        # pre-existing content. New registrations and PUTs never take this path.
        review = await assess(
            state, review_document(candidate, card_data), budget=JevBudget(db), may_grandfather=True,
            cooldown=timedelta(hours=settings.rescore_cooldown_hours),
        )
    if not changed and review is None:
        return False

    written = await agent_repo.update_card_metadata(
        stored.id, changed, review=review, expect_revision=state.get("review_revision") if classify else None,
    )
    if review is not None:
        logger.info(
            "card_review",
            agent_id=stored.id,
            review_status=review.status,
            scored=review.verdict is not None,
            written=written,
        )
    if written and changed and (review is None or review.verdict is not None):
        logger.info(
            "agent_metadata_refreshed",
            agent_id=stored.id,
            fields=sorted(changed.keys()),
            name_change=(stored.name, changed["name"]) if "name" in changed else None,
            version_change=(stored.version, changed["version"]) if "version" in changed else None,
        )
    return written


def health_check_session() -> aiohttp.ClientSession:
    """One session for a cycle's card GETs, closing each connection after its response.

    Every agent is a different host fetched once per cycle, so a kept-alive
    connection is never reused; it only sits in the pool for aiohttp's 15s
    keepalive holding its TLS buffers (256 KiB read buffer each in CPython).
    With batches of 50 a second apart that pool reached ~400 idle connections
    and OOMKilled the 256Mi worker.
    """
    return aiohttp.ClientSession(connector=aiohttp.TCPConnector(force_close=True))


async def check_agent_health(
    agent,
    session: aiohttp.ClientSession,
    health_repo: HealthCheckRepository,
    agent_repo: AgentRepository,
):
    """
    Check health of a single agent by pinging its wellKnownURI.

    Args:
        agent: The stored agent record (AgentPublic) to check and, if healthy,
            refresh displayed metadata for.
        session: Aiohttp session for making requests
        health_repo: Repository for recording results
        agent_repo: Repository for recording conformance/metadata updates

    Returns the reason a card review was deferred (no Jev request sent), else None.
    """
    agent_id = agent.id
    well_known_uri = str(agent.wellKnownURI)
    bound_logger = logger.bind(agent_id=agent_id)
    start_time = time.time()
    status_code = None
    error_message = None

    try:
        async with get_following_safe_redirects(
            session,
            well_known_uri,
            timeout=aiohttp.ClientTimeout(total=settings.health_check_timeout_seconds),
            headers={
                "User-Agent": "A2A-Registry-HealthCheck/1.0",
                "Accept": "application/json",
            },
        ) as response:
            status_code = response.status
            response_time_ms = int((time.time() - start_time) * 1000)

            if not (200 <= status_code < 300):
                # Non-2xx: unhealthy
                await health_repo.create(
                    agent_id=agent_id,
                    status_code=status_code,
                    response_time_ms=response_time_ms,
                    success=False,
                    error_message=None,
                )
                bound_logger.warning("health_check_degraded", status_code=status_code)
                return

            # 2xx response — now validate it's actually a JSON agent card
            content_type = response.headers.get("Content-Type", "")
            card_data = None
            try:
                card_data = await response.json()
            except Exception:
                pass

            if card_data is None or not isinstance(card_data, dict):
                # 200 but not valid JSON — likely HTML page, not a real agent card
                error_message = f"Agent card endpoint returned {status_code} but response is not valid JSON (Content-Type: {content_type[:50]})"
                await health_repo.create(
                    agent_id=agent_id,
                    status_code=status_code,
                    response_time_ms=response_time_ms,
                    success=False,
                    error_message=error_message,
                )
                bound_logger.warning("health_check_not_json", status_code=status_code, content_type=content_type[:50])
                return

            # Valid JSON response — mark healthy
            await health_repo.create(
                agent_id=agent_id,
                status_code=status_code,
                response_time_ms=response_time_ms,
                success=True,
                error_message=None,
            )
            bound_logger.debug("health_check_ok", status_code=status_code, response_time_ms=response_time_ms)

            # Re-validate conformance from the live agent card
            strict_errors: Optional[list] = None
            try:
                strict_errors = validate_agent_card(card_data, strict=True)
                conformance = len(strict_errors) == 0
                await agent_repo.update_conformance(agent_id, conformance, errors=strict_errors if strict_errors else None)
                bound_logger.debug("conformance_updated", conformance=conformance, errors=strict_errors[:3] if strict_errors else [])
            except Exception as conf_err:
                bound_logger.warning("conformance_check_failed", error=str(conf_err))

            # Refresh explicit Agent Card metadata from the live card. Only from
            # a strict-valid card, and only the whitelisted card columns — never
            # the full record — so degraded/partial cards cannot overwrite good
            # stored data or registry-owned fields. See #153/#158/#166 and the
            # PR #154 review. If validation above raised, strict_errors stays None
            # and refresh_agent_metadata re-validates.
            deferral = None
            try:
                # Plain-HTTP listings stay discoverable and health-checked, but
                # their displayed metadata is only ever refreshed over HTTPS.
                if is_https(str(response.url)):
                    await refresh_agent_metadata(
                        agent, card_data, agent_repo, conformance_errors=strict_errors, classify=True,
                    )
                else:
                    bound_logger.debug("metadata_refresh_skipped_plain_http")
            except NOT_SENT as deferred:
                # Nothing was written; the changed card is classified on a later
                # cycle. The cycle logs one count per reason instead of a line each.
                bound_logger.debug("card_review_deferred", reason=type(deferred).__name__)
                deferral = type(deferred).__name__
            except Exception as refresh_err:
                bound_logger.warning("metadata_refresh_failed", error=str(refresh_err))

            # Reconcile system-note wording every health cycle as well as after
            # task probes. This updates renamed category guidance promptly while
            # preserving the last measured category and all human-authored notes.
            task_conformance = getattr(agent, "task_conformance", None)
            if task_conformance:
                try:
                    await refresh_recovery_notes(
                        agent,
                        task_conformance.category,
                        agent_repo,
                    )
                except Exception as note_err:
                    bound_logger.warning("system_notes_refresh_failed", error=str(note_err))
            return deferral

    except asyncio.TimeoutError:
        response_time_ms = int((time.time() - start_time) * 1000)
        error_message = f"Timeout after {response_time_ms}ms"
        await health_repo.create(
            agent_id=agent_id,
            status_code=None,
            response_time_ms=response_time_ms,
            success=False,
            error_message=error_message,
        )
        bound_logger.warning("health_check_timeout", response_time_ms=response_time_ms)

    except aiohttp.ClientError as e:
        response_time_ms = int((time.time() - start_time) * 1000)
        error_message = f"Network error: {type(e).__name__}: {str(e)[:100]}"
        await health_repo.create(
            agent_id=agent_id,
            status_code=None,
            response_time_ms=response_time_ms,
            success=False,
            error_message=error_message,
        )
        bound_logger.warning("health_check_network_error", error=error_message)

    except ValueError as e:
        # A redirect the card-fetch rules refuse (HTTPS to HTTP, to the registry,
        # no Location, too many hops): the card is not reachable on those terms.
        response_time_ms = int((time.time() - start_time) * 1000)
        error_message = str(e)[:200]
        await health_repo.create(
            agent_id=agent_id,
            status_code=None,
            response_time_ms=response_time_ms,
            success=False,
            error_message=error_message,
        )
        bound_logger.warning("health_check_redirect_refused", error=error_message)

    except Exception as e:
        response_time_ms = int((time.time() - start_time) * 1000)
        error_message = f"Unexpected error: {type(e).__name__}: {str(e)[:100]}"
        await health_repo.create(
            agent_id=agent_id,
            status_code=None,
            response_time_ms=response_time_ms,
            success=False,
            error_message=error_message,
        )
        bound_logger.error("health_check_error", error=error_message)


async def _agents_needing_task_probe(agents) -> set:
    """
    Return the set of agent_ids whose last task probe is stale (or never run).

    A single query keeps this cheap regardless of agent count. We pass in the
    candidate set so we only ever consider live (non-dead) agents.
    """
    if not agents:
        return set()
    agent_ids = [a.id for a in agents]
    rows = await db.fetch(
        f"""
        SELECT id FROM agents
        WHERE id = ANY($1::uuid[])
          AND (task_conformance_checked_at IS NULL
               OR task_conformance_checked_at < NOW() - INTERVAL '{TASK_PROBE_STALENESS}')
        """,
        agent_ids,
    )
    return {row["id"] for row in rows}


async def probe_one_task(agent, agent_repo: AgentRepository) -> str:
    """Send an A2A message/send to one agent and persist the result category."""
    bound_logger = logger.bind(agent_id=agent.id)
    try:
        category, _note, response_ms = await smoke_test(
            str(agent.wellKnownURI),
            user_agent=TASK_PROBE_USER_AGENT,
        )
        await agent_repo.update_task_conformance(agent.id, category, response_ms)
        # Keep any system-authored category note aligned with the live result.
        try:
            await refresh_recovery_notes(agent, category, agent_repo)
        except Exception as note_err:
            bound_logger.warning("recovery_notes_refresh_failed", error=str(note_err))
        bound_logger.debug("task_probe_done", category=category, response_ms=response_ms)
        return category
    except Exception as exc:
        # Don't let one probe failure crash the batch.
        bound_logger.warning("task_probe_error", error=str(exc)[:120])
        return "OTHER"


async def run_task_probes(agent_repo: AgentRepository, agents) -> int:
    """
    Probe every supplied agent for A2A `message/send` conformance.

    Smaller batches than the GET health cycle (probes are slower and hit a
    real endpoint, not just an agent-card JSON file).
    """
    batch_size = 10
    pause_s = 2

    total = 0
    batch: list = []
    for agent in agents:
        batch.append(probe_one_task(agent, agent_repo))
        if len(batch) >= batch_size:
            await asyncio.gather(*batch, return_exceptions=True)
            total += len(batch)
            batch = []
            await asyncio.sleep(pause_s)
    if batch:
        await asyncio.gather(*batch, return_exceptions=True)
        total += len(batch)
    return total


# An agent is hidden once the worker has seen it fail throughout a whole week.
# A dead agent is checked only daily (DEAD_AGENT_CHECK_INTERVAL), about 7 times
# a week, so the rule asks for a week-long run of worker failures rather than a
# fixed count: at least 5, spread over at least 4 days, the oldest over 6 days
# ago and the latest within 2 days (still failing now). Any success in the
# week, from the worker, a chat or an admin restore, vetoes.
HIDE_DEAD_AGENTS_SQL = """
    UPDATE agents SET hidden = true
    WHERE hidden = false
      AND id IN (
        SELECT agent_id FROM health_checks
        WHERE checked_at > NOW() - INTERVAL '7 days'
        GROUP BY agent_id
        HAVING COUNT(*) FILTER (WHERE success = true) = 0
           AND COUNT(*) FILTER (WHERE source = 'worker') >= 5
           AND COUNT(DISTINCT date_trunc('day', checked_at AT TIME ZONE 'UTC')) FILTER (WHERE source = 'worker') >= 4
           AND MIN(checked_at) FILTER (WHERE source = 'worker') < NOW() - INTERVAL '6 days'
           AND MAX(checked_at) FILTER (WHERE source = 'worker') > NOW() - INTERVAL '2 days'
      )
"""


async def hide_dead_agents(db) -> str:
    return await db.execute(HIDE_DEAD_AGENTS_SQL)


async def health_check_cycle():
    """Run a single health check cycle for all agents"""
    global _cycle_count
    _cycle_count += 1
    logger.info("health_check_cycle_start", cycle=_cycle_count)
    start_time = time.time()

    agent_repo = AgentRepository(db)
    health_repo = HealthCheckRepository(db)

    try:
        await prune(db)
    except Exception as prune_err:
        logger.warning("rate_limit_prune_failed", error=str(prune_err))

    # Get all active agents
    try:
        agents, invalid_agent_ids = await agent_repo.list_agents_for_health_checks()
        total = len(agents) + len(invalid_agent_ids)
        for invalid_agent_id in invalid_agent_ids:
            logger.warning(
                "health_check_agent_skipped_invalid_record",
                agent_id=invalid_agent_id,
            )

        # Identify agents that have failed every check in the last 24h (dead agents)
        # Only re-check these once a day instead of every cycle
        dead_agent_ids = set()
        if _cycle_count % DEAD_AGENT_CHECK_INTERVAL != 0:
            rows = await db.fetch("""
                SELECT agent_id FROM (
                    SELECT agent_id,
                           COUNT(*) FILTER (WHERE success = true) as successes
                    FROM health_checks
                    WHERE checked_at > NOW() - INTERVAL '24 hours'
                    GROUP BY agent_id
                    HAVING COUNT(*) >= 5 AND COUNT(*) FILTER (WHERE success = true) = 0
                ) dead
            """)
            dead_agent_ids = {row["agent_id"] for row in rows}

        check_agents = [a for a in agents if a.id not in dead_agent_ids]
        skipped_dead = len(agents) - len(check_agents)
        logger.info(
            "health_check_cycle_agents",
            total=total,
            checking=len(check_agents),
            skipped_dead=skipped_dead,
            skipped_invalid=len(invalid_agent_ids),
        )

        deferred: Counter[str] = Counter()
        async with health_check_session() as session:
            # Batches of 50, a second apart, so a cycle never floods the network or the DB pool.
            for start in range(0, len(check_agents), 50):
                if start:
                    await asyncio.sleep(1)
                results = await asyncio.gather(
                    *(
                        check_agent_health(agent, session=session, health_repo=health_repo, agent_repo=agent_repo)
                        for agent in check_agents[start:start + 50]
                    ),
                    return_exceptions=True,
                )
                for result in results:
                    if isinstance(result, Exception):
                        logger.error("health_check_task_error", error=str(result))
                    elif isinstance(result, str):
                        deferred[result] += 1
        if deferred:
            logger.info("card_reviews_deferred", **deferred)

        # Task probes: real A2A message/send via the SDK, persisted as a
        # structured category. DB-driven (re-probe agents whose last probe is
        # >24h old) instead of a cycle-counter — survives worker restarts.
        try:
            stale_ids = await _agents_needing_task_probe(check_agents)
            stale_agents = [a for a in check_agents if a.id in stale_ids]
            if stale_agents:
                probed = await run_task_probes(agent_repo, stale_agents)
                logger.info("task_probe_cycle_done", probed=probed, eligible=len(stale_agents))
        except Exception as probe_err:
            logger.warning("task_probe_cycle_failed", error=str(probe_err))

        # Prune health_checks older than 90 days
        try:
            deleted = await db.execute(
                "DELETE FROM health_checks WHERE checked_at < NOW() - INTERVAL '90 days'"
            )
            logger.info("health_check_pruned", deleted=deleted)
        except Exception as prune_err:
            logger.warning("health_check_prune_failed", error=str(prune_err))

        # Auto-hide agents that have failed every health check for a week
        try:
            hidden = await hide_dead_agents(db)
            if hidden and hidden != "UPDATE 0":
                logger.info("auto_hidden_dead_agents", result=hidden)
        except Exception as hide_err:
            logger.warning("auto_hide_failed", error=str(hide_err))

        elapsed = time.time() - start_time
        logger.info("health_check_cycle_done", elapsed_s=round(elapsed, 1))

        # Write heartbeat for liveness probe
        HEARTBEAT_FILE.write_text(str(time.time()))

    except Exception as e:
        logger.error("health_check_cycle_failed", error=str(e))


async def health_check_worker():
    """Main worker loop - runs health checks at configured interval"""
    logger.info("worker_starting")
    logger.info("worker_config", check_interval=settings.health_check_interval_seconds, timeout=settings.health_check_timeout_seconds)

    # Connect to database
    await db.connect()
    logger.info("database_connected")

    try:
        while True:
            try:
                await health_check_cycle()
            except Exception as e:
                logger.error("health_check_cycle_error", error=str(e))

            # Wait for next cycle
            logger.info("worker_sleeping", seconds=settings.health_check_interval_seconds)
            await asyncio.sleep(settings.health_check_interval_seconds)

    except KeyboardInterrupt:
        logger.info("worker_shutdown")
    finally:
        await db.disconnect()
        logger.info("database_disconnected")


if __name__ == "__main__":
    logger.info("worker_init")
    asyncio.run(health_check_worker())
