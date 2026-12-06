"""Data access layer - repository pattern for database operations"""

import json
from datetime import datetime, timedelta
from typing import Optional
from uuid import UUID

from .card_classifier import PUBLIC_REVIEW_SQL, CardVerdict, ReviewWrite
from .database import Database
from .models import (
    AgentCreate,
    AgentFlagInDB,
    AgentInDB,
    AgentPublic,
    AgentSort,
    HealthCheck,
    HealthStatus,
    RegistryStats,
    TaskConformance,
    UptimeMetrics,
)

AGENT_ORDER: dict[AgentSort, str] = {
    "ranked": """
        CASE WHEN a.maintainer_notes LIKE 'Verified working%' THEN 0 ELSE 1 END ASC,
        CASE
            WHEN hm.uptime_percentage < 50 THEN 2
            WHEN hm.uptime_percentage < 80 THEN 1
            ELSE 0
        END ASC,
        a.created_at DESC,
        a.id ASC""",
    "created": "a.created_at ASC, a.id ASC",
}


class AgentRepository:
    """Repository for agent CRUD operations"""

    def __init__(self, db: Database):
        self.db = db

    async def create(self, agent: AgentCreate, review: Optional[ReviewWrite] = None) -> AgentInDB:
        """Create a new agent with its classification in the same INSERT, so a
        held agent is never publicly readable, not even briefly."""
        query = """
            INSERT INTO agents (
                protocol_version, name, description, author, well_known_uri,
                url, version, provider, documentation_url, capabilities,
                default_input_modes, default_output_modes, skills, conformance,
                icon_url, supports_authenticated_extended_card, security_requirements, security_schemes,
                review_status, jev_score, jev_signals, jev_model, jev_card_sha256,
                category, category_secondary, category_confidence, jev_checked_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18,
                    $19, $20, $21, $22, $23, $24, $25, $26,
                    CASE WHEN $20::real IS NULL THEN NULL ELSE NOW() END)
            RETURNING *
        """

        row = await self.db.fetchrow(
            query,
            agent.protocolVersion,
            agent.name,
            agent.description,
            agent.author,
            str(agent.wellKnownURI),
            str(agent.url),
            agent.version,
            json.dumps(agent.provider.model_dump(mode='json') if agent.provider else None),
            str(agent.documentationUrl) if agent.documentationUrl else None,
            json.dumps(agent.capabilities.model_dump(mode='json')),
            json.dumps(agent.defaultInputModes),
            json.dumps(agent.defaultOutputModes),
            json.dumps([skill.model_dump(mode='json') for skill in agent.skills]),
            agent.conformance,
            str(agent.iconUrl) if agent.iconUrl else None,
            agent.supportsAuthenticatedExtendedCard,
            json.dumps(agent.security or []),
            json.dumps(agent.securitySchemes or {}),
            *self._review_values(review),
        )

        return self._row_to_agent(row)

    @staticmethod
    def _review_values(review: Optional[ReviewWrite]) -> tuple:
        """(review_status, jev_score, jev_signals, jev_model, jev_card_sha256, category,
        category_secondary, category_confidence) for a write.

        A failed classification records only the status: the last score,
        category and fingerprint stay, so the content is classified again next cycle.
        """
        if review is None:
            return (None,) * 8
        if review.verdict is None:
            return (review.status,) + (None,) * 7
        v = review.verdict
        return (
            review.status, v.score, json.dumps(v.signals), v.model, review.sha,
            v.category, v.category_secondary, v.category_confidence,
        )

    @staticmethod
    def _guarded_review(
        review: Optional[ReviewWrite], expect_revision: Optional[int], first: int,
    ) -> tuple[list[str], str, list]:
        """SET fragments, WHERE guard and params for a revision-guarded write.

        Every card-content or review write checks the review_revision of the
        snapshot it was computed from and bumps it, so a write based on stale
        content or state is refused instead of overwriting a newer one.
        """
        revision = review.expect_revision if review is not None else expect_revision
        if revision is None:
            return [], "", []
        sets = ["review_revision = review_revision + 1"]
        params: list = [revision]
        guard = f" AND review_revision = ${first}"
        if review is not None:
            status, score, signals, model, sha, *category = AgentRepository._review_values(review)
            n = first + 1
            sets.append(f"review_status = ${n}")
            params.append(status)
            if review.verdict is not None:
                sets.append(
                    f"jev_score = ${n + 1}, jev_signals = ${n + 2}, jev_model = ${n + 3}, "
                    f"jev_card_sha256 = ${n + 4}, jev_checked_at = NOW(), category = ${n + 5}, "
                    f"category_secondary = ${n + 6}, category_confidence = ${n + 7}"
                )
                params += [score, signals, model, sha, *category]
        return sets, guard, params

    @staticmethod
    def compute_status_notes(
        uptime_percentage: Optional[float],
        last_5_worker_successes: Optional[list],
        last_worker_error: Optional[str],
        last_10_chat_errors: Optional[list],
        conformance: Optional[bool],
        conformance_errors: Optional[list[str]],
        flag_count: int,
    ) -> list[str]:
        """Compute status notes from health data."""
        notes = []
        if uptime_percentage is not None:
            pct = round(uptime_percentage)
            if uptime_percentage < 50:
                notes.append(f"Low uptime: {pct}% in the last 24h")
            elif uptime_percentage < 80:
                notes.append(f"Degraded uptime: {pct}% in the last 24h")
        if last_5_worker_successes and not any(last_5_worker_successes):
            if last_worker_error:
                notes.append(f"Consistently failing health checks ({last_worker_error})")
            else:
                notes.append("Consistently unreachable during health checks")
        if last_10_chat_errors:
            for error_msg in last_10_chat_errors:
                if error_msg:
                    notes.append(f"Returning errors when contacted by users ({error_msg})")
                    break
        if conformance is False:
            if conformance_errors:
                for err in conformance_errors[:3]:
                    notes.append(f"A2A conformance: {err}")
            else:
                notes.append("Non-conformant with A2A spec")
        if flag_count >= 3:
            notes.append(f"Flagged by {flag_count} users")
        return notes

    async def get_by_id(self, agent_id: UUID, include_held: bool = False) -> Optional[AgentPublic]:
        """Get agent by ID with health metrics. Agents held for review are
        excluded unless `include_held` (admin paths only)."""
        query = """
            SELECT
                a.*,
                hm.uptime_percentage,
                hm.avg_response_time_ms,
                hm.last_health_check,
                hm.is_healthy,
                w5.worker_successes,
                ce.chat_errors
            FROM agents a
            LEFT JOIN LATERAL (
                SELECT
                    COALESCE(
                        COUNT(*) FILTER (WHERE success = true)::float / NULLIF(COUNT(*), 0) * 100,
                        0
                    ) as uptime_percentage,
                    COALESCE(AVG(response_time_ms) FILTER (WHERE success = true)::int, 0) as avg_response_time_ms,
                    MAX(checked_at) as last_health_check,
                    (array_agg(success ORDER BY checked_at DESC))[1] as is_healthy
                FROM health_checks hc
                WHERE hc.agent_id = a.id
                  AND hc.checked_at > NOW() - INTERVAL '24 hours'
            ) hm ON true
            LEFT JOIN LATERAL (
                SELECT
                    array_agg(success ORDER BY checked_at DESC) as worker_successes,
                    (SELECT error_message FROM health_checks
                     WHERE agent_id = a.id AND source = 'worker' AND success = false
                     ORDER BY checked_at DESC LIMIT 1) as last_worker_error
                FROM (
                    SELECT success, checked_at FROM health_checks
                    WHERE agent_id = a.id AND source = 'worker'
                    ORDER BY checked_at DESC LIMIT 5
                ) w
            ) w5 ON true
            LEFT JOIN LATERAL (
                SELECT array_agg(error_message ORDER BY checked_at DESC) as chat_errors
                FROM (
                    -- Only failures from the last week that no later successful
                    -- user chat has superseded: one old error must not label an
                    -- agent that answers users today.
                    SELECT error_message, checked_at FROM health_checks
                    WHERE agent_id = a.id AND source = 'chat' AND success = false
                      AND checked_at > NOW() - INTERVAL '7 days'
                      AND (a.last_chat_success_at IS NULL OR checked_at > a.last_chat_success_at)
                    ORDER BY checked_at DESC LIMIT 10
                ) ce
            ) ce ON true
            WHERE a.id = $1 AND a.hidden = false
        """
        if not include_held:
            query += f" AND {PUBLIC_REVIEW_SQL}"

        row = await self.db.fetchrow(query, agent_id)
        if not row:
            return None

        return self._row_to_agent_public(row)

    async def get_by_well_known_uri(self, well_known_uri: str) -> Optional[AgentInDB]:
        """Get agent by wellKnownURI"""
        query = "SELECT * FROM agents WHERE well_known_uri = $1"
        row = await self.db.fetchrow(query, well_known_uri)
        if not row:
            return None
        return self._row_to_agent(row)

    async def get_by_endpoint_url(self, url: str) -> Optional[AgentInDB]:
        """A visible agent serving the same A2A endpoint (trailing slash ignored)."""
        row = await self.db.fetchrow(
            "SELECT * FROM agents WHERE rtrim(url, '/') = rtrim($1, '/') AND hidden = false LIMIT 1",
            url,
        )
        return self._row_to_agent(row) if row else None

    async def get_by_host(self, hostname: str) -> Optional[AgentInDB]:
        """Get an existing agent whose wellKnownURI shares the same hostname."""
        query = """
            SELECT * FROM agents
            WHERE well_known_uri ILIKE $1
              AND hidden = false
            LIMIT 1
        """
        # Match any URI containing this hostname (scheme://hostname/...)
        pattern = f"%://{hostname}/%"
        row = await self.db.fetchrow(query, pattern)
        if not row:
            return None
        return self._row_to_agent(row)

    async def get_by_name_and_author(self, name: str, author: str) -> Optional[AgentInDB]:
        """Find an existing agent with the same (name, author) — case- and whitespace-insensitive.

        Used to catch the same agent card being re-registered under different hostnames
        (a common spam pattern: one card, many parked domains).
        """
        query = """
            SELECT * FROM agents
            WHERE LOWER(TRIM(name)) = LOWER(TRIM($1))
              AND LOWER(TRIM(author)) = LOWER(TRIM($2))
              AND hidden = false
            LIMIT 1
        """
        row = await self.db.fetchrow(query, name, author)
        if not row:
            return None
        return self._row_to_agent(row)

    async def list_agents(
        self,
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
    ) -> tuple[list[AgentPublic], int]:
        """List agents with filtering and pagination (see AgentSort for the orders)"""

        # Build WHERE clauses
        where_clauses = ["a.hidden = false", PUBLIC_REVIEW_SQL]
        params = []
        param_idx = 1

        if skill:
            # Match agents where any skill has the given tag
            where_clauses.append(
                f"EXISTS (SELECT 1 FROM jsonb_array_elements(skills::jsonb) s WHERE s->'tags' @> ${param_idx}::jsonb)"
            )
            params.append(json.dumps([skill]))
            param_idx += 1

        if capability:
            valid_capabilities = {"streaming", "pushNotifications", "stateTransitionHistory"}
            if capability not in valid_capabilities:
                return [], 0
            where_clauses.append(f"capabilities::jsonb ->> ${param_idx} = 'true'")
            params.append(capability)
            param_idx += 1

        if author:
            where_clauses.append(f"author ILIKE ${param_idx}")
            params.append(f"%{author}%")
            param_idx += 1

        if search:
            where_clauses.append(
                f"""(name ILIKE ${param_idx} OR description ILIKE ${param_idx} OR author ILIKE ${param_idx}
                 OR well_known_uri ILIKE ${param_idx} OR url ILIKE ${param_idx}
                 OR EXISTS (
                    SELECT 1 FROM jsonb_array_elements(skills::jsonb) s
                    WHERE s->>'name' ILIKE ${param_idx}
                       OR s->>'description' ILIKE ${param_idx}
                       OR EXISTS (
                          SELECT 1 FROM jsonb_array_elements_text(s->'tags') t
                          WHERE t ILIKE ${param_idx}
                       )
                 ))"""
            )
            params.append(f"%{search}%")
            param_idx += 1

        if conformance == "standard":
            where_clauses.append("conformance = true")
        elif conformance == "non-standard":
            where_clauses.append("conformance IS NOT TRUE")

        if category:
            # Primary or secondary: an agent that clearly does two things is in both.
            where_clauses.append(f"(a.category = ${param_idx} OR a.category_secondary = ${param_idx})")
            params.append(category)
            param_idx += 1

        if task_verified is True:
            where_clauses.append("task_conformance_passed = true")
        elif task_verified is False:
            where_clauses.append("task_conformance_passed IS NOT TRUE")

        # healthy filter uses a correlated subquery on the most recent health check
        if healthy is not None:
            healthy_subq = """
            (SELECT success FROM health_checks hc_filt
             WHERE hc_filt.agent_id = a.id
               AND hc_filt.checked_at > NOW() - INTERVAL '24 hours'
             ORDER BY hc_filt.checked_at DESC LIMIT 1)
            """
            if healthy:
                where_clauses.append(f"{healthy_subq} = true")
            else:
                where_clauses.append(f"{healthy_subq} IS NOT TRUE")

        where_clause = " AND ".join(where_clauses)

        # Count total
        count_query = f"SELECT COUNT(*) FROM agents a WHERE {where_clause}"
        total = await self.db.fetchval(count_query, *params)

        # Fetch paginated results with health metrics
        query = f"""
            SELECT
                a.*,
                hm.uptime_percentage,
                hm.avg_response_time_ms,
                hm.last_health_check,
                hm.is_healthy
            FROM agents a
            LEFT JOIN LATERAL (
                SELECT
                    COALESCE(
                        COUNT(*) FILTER (WHERE success = true)::float / NULLIF(COUNT(*), 0) * 100,
                        0
                    ) as uptime_percentage,
                    COALESCE(AVG(response_time_ms) FILTER (WHERE success = true)::int, 0) as avg_response_time_ms,
                    MAX(checked_at) as last_health_check,
                    (array_agg(success ORDER BY checked_at DESC))[1] as is_healthy
                FROM health_checks hc
                WHERE hc.agent_id = a.id
                  AND hc.checked_at > NOW() - INTERVAL '24 hours'
            ) hm ON true
            WHERE {where_clause}
            ORDER BY {AGENT_ORDER[sort]}
            LIMIT ${param_idx} OFFSET ${param_idx + 1}
        """

        params.extend([limit, offset])
        rows = await self.db.fetch(query, *params)

        agents = [self._row_to_agent_public(row) for row in rows]
        return agents, total

    async def list_agents_for_health_checks(self) -> tuple[list[AgentInDB], list[UUID]]:
        """Load active agents while isolating malformed legacy records.

        Agent cards are untrusted data. A record that no longer validates must
        not abort health checks for every other agent. The invalid IDs are
        returned for structured logging; validation errors are deliberately not
        returned because they can contain attacker-controlled card content.
        """
        rows = await self.db.fetch(
            "SELECT * FROM agents WHERE hidden = false ORDER BY created_at DESC"
        )
        agents: list[AgentInDB] = []
        invalid_ids: list[UUID] = []
        for row in rows:
            try:
                agents.append(self._row_to_agent(row))
            except Exception:
                invalid_ids.append(row["id"])
        return agents, invalid_ids

    async def update_conformance(
        self, agent_id: UUID, conformance: Optional[bool], errors: Optional[list[str]] = None
    ) -> None:
        """Update the conformance status of an agent, optionally storing validation errors."""
        error_json = json.dumps(errors[:10]) if errors else None
        await self.db.execute(
            "UPDATE agents SET conformance = $1, conformance_errors = $2, updated_at = NOW() WHERE id = $3",
            conformance,
            error_json,
            agent_id,
        )

    # Card columns the background worker can safely re-derive from a strict-valid
    # live card. Everything else stays excluded so a partial refresh cannot
    # clobber unrelated registration metadata.
    _WORKER_REFRESHABLE_COLUMNS = {
        "name": "name",
        "version": "version",
        "url": "url",
        "protocolVersion": "protocol_version",
        "description": "description",
        "provider": "provider",
        "security": "security_requirements",
        "securitySchemes": "security_schemes",
        "documentationUrl": "documentation_url",
        "iconUrl": "icon_url",
        "supportsAuthenticatedExtendedCard": "supports_authenticated_extended_card",
        "capabilities": "capabilities",
        "defaultInputModes": "default_input_modes",
        "defaultOutputModes": "default_output_modes",
        "skills": "skills",
    }

    _WORKER_JSON_FIELDS = {
        "provider",
        "security",
        "securitySchemes",
        "capabilities",
        "defaultInputModes",
        "defaultOutputModes",
        "skills",
    }

    async def update_card_metadata(
        self,
        agent_id: UUID,
        fields: dict,
        review: Optional[ReviewWrite] = None,
        expect_revision: Optional[int] = None,
    ) -> bool:
        """Patch only the supplied displayed-metadata columns, preserving all others.

        Used by the health worker to keep name/version/url/protocolVersion/
        description and explicit auth declarations in sync with the live card.
        Unknown keys are rejected to keep the write surface locked to the
        whitelist. With `review` (or `expect_revision`), the write is guarded
        by the snapshot revision and the classification of exactly these new
        values lands in the same statement; a failed classification writes no
        metadata at all. Returns True if a row was updated.
        """
        if review is not None and review.verdict is None:
            fields = {}
        columns = {}
        for key, value in fields.items():
            if key not in self._WORKER_REFRESHABLE_COLUMNS:
                raise ValueError(f"Field '{key}' is not worker-refreshable")
            columns[self._WORKER_REFRESHABLE_COLUMNS[key]] = (
                json.dumps(value) if key in self._WORKER_JSON_FIELDS else value
            )
        if not columns and review is None:
            return False

        set_fragments = []
        params: list = []
        for idx, (column, value) in enumerate(columns.items(), start=1):
            set_fragments.append(f"{column} = ${idx}")
            params.append(value)
        if columns:
            set_fragments.append("updated_at = NOW()")
        review_sets, guard, review_params = self._guarded_review(review, expect_revision, len(params) + 1)
        set_fragments += review_sets
        params += review_params
        params.append(agent_id)
        result = await self.db.execute(
            f"UPDATE agents SET {', '.join(set_fragments)} "
            f"WHERE id = ${len(params)} AND hidden = false{guard}",
            *params,
        )
        return result == "UPDATE 1"

    async def update(
        self,
        agent_id: UUID,
        agent: AgentCreate,
        review: Optional[ReviewWrite] = None,
        expect_revision: Optional[int] = None,
        unhide: bool = False,
    ) -> Optional[AgentInDB]:
        """Update an existing agent's metadata from a re-fetched agent card.

        With `review` (or `expect_revision`), the write is guarded by the
        snapshot revision and the new content's classification lands in the
        same statement. Returns None if the agent is gone or changed since.
        With `unhide`, the agent must be hidden and is restored in the same
        statement (admin restore of changed content, #233).
        """
        query = """
            UPDATE agents SET
                well_known_uri = $1,
                protocol_version = $2,
                name = $3,
                description = $4,
                author = $5,
                url = $6,
                version = $7,
                provider = $8,
                documentation_url = $9,
                capabilities = $10,
                default_input_modes = $11,
                default_output_modes = $12,
                skills = $13,
                icon_url = $14,
                supports_authenticated_extended_card = $15,
                security_requirements = $16,
                security_schemes = $17,
                updated_at = NOW(){unhide_set}{review_set}
            WHERE id = $18 AND hidden = {hidden}{guard}
            RETURNING *
        """
        review_sets, guard, review_params = self._guarded_review(review, expect_revision, 19)
        review_set = "".join(f", {fragment}" for fragment in review_sets)
        row = await self.db.fetchrow(
            query.format(
                review_set=review_set, guard=guard,
                unhide_set=", hidden = false" if unhide else "", hidden="true" if unhide else "false",
            ),
            str(agent.wellKnownURI),
            agent.protocolVersion,
            agent.name,
            agent.description,
            agent.author,
            str(agent.url),
            agent.version,
            json.dumps(agent.provider.model_dump(mode='json') if agent.provider else None),
            str(agent.documentationUrl) if agent.documentationUrl else None,
            json.dumps(agent.capabilities.model_dump(mode='json')),
            json.dumps(agent.defaultInputModes),
            json.dumps(agent.defaultOutputModes),
            json.dumps([skill.model_dump(mode='json') for skill in agent.skills]),
            str(agent.iconUrl) if agent.iconUrl else None,
            agent.supportsAuthenticatedExtendedCard,
            json.dumps(agent.security or []),
            json.dumps(agent.securitySchemes or {}),
            agent_id,
            *review_params,
        )
        if not row:
            return None
        return self._row_to_agent(row)

    async def delete(self, agent_id: UUID) -> bool:
        """Delete an agent (soft delete by marking hidden)"""
        # Advances review_revision so an in-flight restore or guarded write
        # based on an earlier snapshot is refused.
        query = "UPDATE agents SET hidden = true, review_revision = review_revision + 1 WHERE id = $1"
        result = await self.db.execute(query, agent_id)
        return result == "UPDATE 1"

    async def get_hidden_snapshot(self, agent_id: UUID) -> Optional[tuple[AgentInDB, dict]]:
        """A hidden agent's record and review state, read together (for restore)."""
        row = await self.db.fetchrow("SELECT * FROM agents WHERE id = $1 AND hidden = true", agent_id)
        if not row:
            return None
        state = {
            key: row[key]
            for key in (
                "review_status", "jev_card_sha256", "review_approved_sha256", "review_revision", "jev_checked_at",
            )
        }
        return self._row_to_agent(row), state

    async def restore(self, agent_id: UUID, expect_revision: int) -> bool:
        """Un-hide an agent whose content is unchanged since its snapshot. Hiding and
        restoring both advance review_revision, so a restore based on an older
        snapshot never undoes a newer retirement. Moderation is untouched."""
        result = await self.db.execute(
            "UPDATE agents SET hidden = false, review_revision = review_revision + 1 "
            "WHERE id = $1 AND hidden = true AND review_revision = $2",
            agent_id, expect_revision,
        )
        return result == "UPDATE 1"

    async def set_category(self, agent_id: UUID, verdict: CardVerdict, expect_revision: int) -> bool:
        """Write only the category fields (one-off backfill), guarded by the review revision.

        Review status, score and fingerprint are untouched, so this can never
        change an agent's visibility.
        """
        result = await self.db.execute(
            """
            UPDATE agents SET category = $1, category_secondary = $2, category_confidence = $3,
                   review_revision = review_revision + 1
            WHERE id = $4 AND hidden = false AND review_revision = $5
            """,
            verdict.category, verdict.category_secondary, verdict.category_confidence,
            agent_id, expect_revision,
        )
        return result == "UPDATE 1"

    async def count_by_category(self) -> dict[str, int]:
        """Publicly visible agents per category, counting primary and secondary.

        Matches the list filter (primary OR secondary), so a category's count is
        the number of agents its filter returns.
        """
        rows = await self.db.fetch(
            f"""
            SELECT slug, COUNT(DISTINCT id) AS n FROM (
                SELECT id, category AS slug FROM agents
                WHERE hidden = false AND {PUBLIC_REVIEW_SQL}
                UNION
                SELECT id, category_secondary AS slug FROM agents
                WHERE hidden = false AND {PUBLIC_REVIEW_SQL}
            ) categorised
            WHERE slug IS NOT NULL
            GROUP BY slug
            """
        )
        return {row["slug"]: row["n"] for row in rows}

    async def get_review_state(self, agent_id: UUID) -> Optional[dict]:
        """Classification and review fields for one agent, hidden or not."""
        row = await self.db.fetchrow(
            """
            SELECT review_status, jev_card_sha256, review_approved_sha256, review_revision
            FROM agents WHERE id = $1
            """,
            agent_id,
        )
        return dict(row) if row else None

    async def get_review_snapshot(self, agent_id: UUID) -> Optional[tuple[AgentInDB, dict]]:
        """The stored record and its review state, read together in one row.

        Review decisions must pair content and state from the same snapshot;
        its review_revision then guards the write.
        """
        row = await self.db.fetchrow("SELECT * FROM agents WHERE id = $1 AND hidden = false", agent_id)
        if not row:
            return None
        state = {
            key: row[key]
            for key in (
                "review_status", "jev_card_sha256", "review_approved_sha256", "review_revision", "jev_checked_at",
            )
        }
        return self._row_to_agent(row), state

    async def list_review_queue(self) -> list[dict]:
        """Agents awaiting an admin decision, highest score first."""
        rows = await self.db.fetch(
            """
            SELECT id, name, author, well_known_uri, review_status, jev_score, jev_signals,
                   jev_model, jev_card_sha256, jev_checked_at, created_at
            FROM agents
            WHERE hidden = false AND review_status IN ('unscored', 'pending', 'flagged')
            ORDER BY jev_score DESC NULLS LAST, created_at
            """
        )
        return [
            {
                **dict(row),
                "jev_signals": json.loads(row["jev_signals"]) if row["jev_signals"] else None,
            }
            for row in rows
        ]

    async def decide_review(self, agent_id: UUID, approve: bool, card_sha256: str) -> bool:
        """Admin decision on an agent, recorded in admin_actions in the same statement.

        `card_sha256` must match the stored jev_card_sha256, the content the
        admin reviewed; if the card was re-scored in the meantime the decision
        is refused. Approval applies only to a queued (pending or flagged)
        agent. Rejection applies to any agent with a scored fingerprint that is
        not already rejected, including one Jev scored clean or an admin
        approved. A never-scored agent (no jev_card_sha256) cannot be decided. Only the review status
        changes: `hidden` (deletion, dead agents) is never touched.
        """
        if approve:
            eligible = "prev.review_status IN ('pending', 'flagged')"
            update = "review_status = 'approved', review_approved_sha256 = a.jev_card_sha256"
        else:
            eligible = "prev.review_status IS DISTINCT FROM 'rejected'"
            update = "review_status = 'rejected'"
        query = f"""
            WITH prev AS (
                SELECT id, review_status FROM agents WHERE id = $1 FOR UPDATE
            ), decided AS (
                UPDATE agents a SET {update}, review_revision = a.review_revision + 1
                FROM prev
                WHERE a.id = prev.id AND a.jev_card_sha256 = $2 AND {eligible}
                RETURNING a.id, prev.review_status AS previous_status
            )
            INSERT INTO admin_actions (agent_id, action, previous_status, card_sha256)
            SELECT id, $3, previous_status, $2 FROM decided
            RETURNING agent_id
        """
        return await self.db.fetchval(query, agent_id, card_sha256, "approve" if approve else "reject") is not None

    async def get_admin_review(self, agent_id: UUID) -> Optional[dict]:
        """Review state of any agent, held or not, for an admin decision."""
        row = await self.db.fetchrow(
            "SELECT id, review_status, jev_card_sha256, review_revision FROM agents WHERE id = $1 AND hidden = false",
            agent_id,
        )
        return dict(row) if row else None

    async def replace_system_note(self, agent_id: UUID, expected: str | None, notes: str) -> bool:
        """Replace a registry-written note only if it is still exactly `expected`."""
        result = await self.db.execute(
            "UPDATE agents SET maintainer_notes = $1, updated_at = NOW() "
            "WHERE id = $2 AND hidden = false AND maintainer_notes IS NOT DISTINCT FROM $3",
            notes, agent_id, expected,
        )
        return result == "UPDATE 1"

    async def update_maintainer_notes(self, agent_id: UUID, notes: str | None) -> bool:
        """Set or clear maintainer notes for an agent."""
        result = await self.db.execute(
            "UPDATE agents SET maintainer_notes = $1, updated_at = NOW() WHERE id = $2",
            notes,
            agent_id,
        )
        return result == "UPDATE 1"

    async def record_chat_success(self, agent_id: UUID) -> None:
        await self.db.execute("UPDATE agents SET last_chat_success_at = NOW() WHERE id = $1", agent_id)

    async def update_task_conformance(
        self,
        agent_id: UUID,
        category: str,
        response_ms: Optional[int],
    ) -> None:
        """
        Record the result of an A2A `message/send` task probe.

        `passed` is derived: True iff category == 'WORKING'. Category values
        are constrained at the DB level to the smoke_test.py taxonomy.
        """
        passed = category == "WORKING"
        await self.db.execute(
            """
            UPDATE agents
            SET task_conformance_category = $1,
                task_conformance_passed = $2,
                task_conformance_checked_at = NOW(),
                task_conformance_response_ms = $3,
                updated_at = NOW()
            WHERE id = $4
            """,
            category,
            passed,
            response_ms,
            agent_id,
        )

    async def increment_flag_count(self, agent_id: UUID):
        """Increment flag count for an agent"""
        query = "UPDATE agents SET flag_count = flag_count + 1 WHERE id = $1"
        await self.db.execute(query, agent_id)

    def _row_to_agent(self, row) -> AgentInDB:
        """Convert database row to AgentInDB model"""
        return AgentInDB(
            id=row["id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            hidden=row["hidden"],
            flag_count=row["flag_count"],
            protocolVersion=row["protocol_version"],
            name=row["name"],
            description=row["description"],
            author=row["author"],
            wellKnownURI=row["well_known_uri"],
            url=row["url"],
            version=row["version"],
            provider=json.loads(row["provider"]) if row["provider"] else None,
            documentationUrl=row["documentation_url"],
            iconUrl=row.get("icon_url"),
            supportsAuthenticatedExtendedCard=row.get("supports_authenticated_extended_card"),
            security=json.loads(row["security_requirements"]) if row.get("security_requirements") else [],
            securitySchemes=json.loads(row["security_schemes"]) if row.get("security_schemes") else {},
            capabilities=json.loads(row["capabilities"]),
            defaultInputModes=json.loads(row["default_input_modes"]),
            defaultOutputModes=json.loads(row["default_output_modes"]),
            skills=json.loads(row["skills"]),
            conformance=row["conformance"],
            conformance_errors=json.loads(row["conformance_errors"]) if row.get("conformance_errors") else None,
            maintainer_notes=row.get("maintainer_notes"),
            category=row.get("category"),
            category_secondary=row.get("category_secondary"),
        )

    def _row_to_agent_public(self, row) -> AgentPublic:
        """Convert database row to AgentPublic model (includes health metrics)"""
        agent = self._row_to_agent(row)
        status_notes = self.compute_status_notes(
            uptime_percentage=row.get("uptime_percentage"),
            last_5_worker_successes=list(row.get("worker_successes") or []),
            last_worker_error=row.get("last_worker_error"),
            last_10_chat_errors=list(row.get("chat_errors") or []),
            conformance=agent.conformance,
            conformance_errors=agent.conformance_errors,
            flag_count=agent.flag_count,
        )

        task_conformance = None
        tc_category = row.get("task_conformance_category")
        tc_checked = row.get("task_conformance_checked_at")
        if tc_category and tc_checked:
            task_conformance = TaskConformance(
                category=tc_category,
                passed=bool(row.get("task_conformance_passed")),
                checked_at=tc_checked,
                response_ms=row.get("task_conformance_response_ms"),
            )

        return AgentPublic(
            **agent.model_dump(),
            uptime_percentage=row.get("uptime_percentage"),
            avg_response_time_ms=row.get("avg_response_time_ms"),
            last_health_check=row.get("last_health_check"),
            is_healthy=row.get("is_healthy"),
            status_notes=status_notes,
            task_conformance=task_conformance,
        )


class HealthCheckRepository:
    """Repository for health check operations"""

    def __init__(self, db: Database):
        self.db = db

    async def create(
        self,
        agent_id: UUID,
        status_code: Optional[int],
        response_time_ms: Optional[int],
        success: bool,
        error_message: Optional[str] = None,
        source: str = 'worker',
    ) -> HealthCheck:
        """Record a health check"""
        query = """
            INSERT INTO health_checks (agent_id, status_code, response_time_ms, success, error_message, source)
            VALUES ($1, $2, $3, $4, $5, $6)
            RETURNING *
        """

        row = await self.db.fetchrow(
            query, agent_id, status_code, response_time_ms, success, error_message, source
        )

        return HealthCheck(
            id=row["id"],
            agent_id=row["agent_id"],
            checked_at=row["checked_at"],
            status_code=row["status_code"],
            response_time_ms=row["response_time_ms"],
            success=row["success"],
            error_message=row["error_message"],
        )

    async def get_health_status(self, agent_id: UUID) -> Optional[HealthStatus]:
        """Get current health status for an agent (last 24 hours)"""
        # Note: don't SELECT $1 here. Using the same placeholder as both a bare
        # SELECT value (inferred as text) and `WHERE agent_id = $1` (inferred as
        # uuid) makes asyncpg fail with "inconsistent types deduced for
        # parameter $1: uuid versus text". agent_id is already in scope, so just
        # pass it through to the result.
        query = """
            SELECT
                COUNT(*) FILTER (WHERE success = true) > 0 as is_healthy,
                COALESCE(
                    COUNT(*) FILTER (WHERE success = true)::float / NULLIF(COUNT(*), 0) * 100,
                    0
                ) as uptime_percentage,
                COALESCE(
                    AVG(response_time_ms) FILTER (WHERE success = true)::int,
                    0
                ) as avg_response_time_ms,
                MAX(checked_at) as last_check,
                COUNT(*) as total_checks,
                COUNT(*) FILTER (WHERE success = true) as successful_checks
            FROM health_checks
            WHERE agent_id = $1
              AND checked_at > NOW() - INTERVAL '24 hours'
        """

        row = await self.db.fetchrow(query, agent_id)
        if not row or row["total_checks"] == 0:
            return None

        return HealthStatus(
            agent_id=agent_id,
            is_healthy=row["is_healthy"],
            uptime_percentage=row["uptime_percentage"],
            avg_response_time_ms=row["avg_response_time_ms"],
            last_check=row["last_check"],
            total_checks=row["total_checks"],
            successful_checks=row["successful_checks"],
        )

    async def get_uptime_metrics(
        self, agent_id: UUID, period_days: int = 30
    ) -> Optional[UptimeMetrics]:
        """Get historical uptime metrics"""
        cutoff = datetime.now() - timedelta(days=period_days)

        # Get aggregate stats
        stats_query = """
            SELECT
                COALESCE(
                    COUNT(*) FILTER (WHERE success = true)::float / NULLIF(COUNT(*), 0) * 100,
                    0
                ) as uptime_percentage,
                COALESCE(
                    AVG(response_time_ms) FILTER (WHERE success = true)::int,
                    0
                ) as avg_response_time_ms,
                COUNT(*) as total_checks,
                COUNT(*) FILTER (WHERE success = true) as successful_checks,
                COUNT(*) FILTER (WHERE success = false) as failed_checks,
                MAX(checked_at) as last_check
            FROM health_checks
            WHERE agent_id = $1 AND checked_at > $2
        """

        stats_row = await self.db.fetchrow(stats_query, agent_id, cutoff)

        if not stats_row or stats_row["total_checks"] == 0:
            return None

        # Get recent history (last 100 checks)
        history_query = """
            SELECT * FROM health_checks
            WHERE agent_id = $1 AND checked_at > $2
            ORDER BY checked_at DESC
            LIMIT 100
        """

        history_rows = await self.db.fetch(history_query, agent_id, cutoff)
        history = [
            HealthCheck(
                id=row["id"],
                agent_id=row["agent_id"],
                checked_at=row["checked_at"],
                status_code=row["status_code"],
                response_time_ms=row["response_time_ms"],
                success=row["success"],
                error_message=row["error_message"],
            )
            for row in history_rows
        ]

        return UptimeMetrics(
            agent_id=agent_id,
            period_days=period_days,
            uptime_percentage=stats_row["uptime_percentage"],
            avg_response_time_ms=stats_row["avg_response_time_ms"],
            total_checks=stats_row["total_checks"],
            successful_checks=stats_row["successful_checks"],
            failed_checks=stats_row["failed_checks"],
            last_check=stats_row["last_check"],
            history=history,
        )


    async def get_public_uptime_summaries(
        self, period_days: int = 30, history_limit: int = 100
    ) -> dict[str, dict]:
        """get_uptime_metrics for every public agent at once, keyed by agent id and shaped as
        UptimeSummary, but as plain dicts: this feeds one ~10 MB JSON render and ~80k pydantic
        objects cost the API pod's memory headroom. One grouped query for the aggregates and one
        per-agent LATERAL LIMIT for each agent's latest checks, returned as arrays (one row per
        agent). Agents with no checks in the period are absent, as the per-agent endpoint answers
        404 for them."""
        cutoff = datetime.now() - timedelta(days=period_days)
        public = f"a.hidden = false AND {PUBLIC_REVIEW_SQL}"

        stats_rows = await self.db.fetch(f"""
            SELECT
                hc.agent_id,
                COALESCE(
                    COUNT(*) FILTER (WHERE hc.success = true)::float / NULLIF(COUNT(*), 0) * 100,
                    0
                ) as uptime_percentage,
                COALESCE(
                    AVG(hc.response_time_ms) FILTER (WHERE hc.success = true)::int,
                    0
                ) as avg_response_time_ms,
                COUNT(*) as total_checks,
                COUNT(*) FILTER (WHERE hc.success = true) as successful_checks,
                COUNT(*) FILTER (WHERE hc.success = false) as failed_checks,
                MAX(hc.checked_at) as last_check
            FROM health_checks hc
            JOIN agents a ON a.id = hc.agent_id
            WHERE hc.checked_at > $1 AND {public}
            GROUP BY hc.agent_id
        """, cutoff)

        # Per agent, walk idx_health_checks_agent_time and stop at history_limit rows:
        # reads ~78k rows where a window over the whole period sorted ~1.1M.
        history_rows = await self.db.fetch(f"""
            SELECT
                a.id as agent_id,
                array_agg(h.checked_at ORDER BY h.checked_at DESC) as checked_at,
                array_agg(h.success ORDER BY h.checked_at DESC) as success
            FROM agents a
            CROSS JOIN LATERAL (
                SELECT hc.checked_at, hc.success
                FROM health_checks hc
                WHERE hc.agent_id = a.id AND hc.checked_at > $1
                ORDER BY hc.checked_at DESC
                LIMIT $2
            ) h
            WHERE {public}
            GROUP BY a.id
        """, cutoff, history_limit)
        history = {
            row["agent_id"]: [
                {"checked_at": checked_at, "success": success}
                for checked_at, success in zip(row["checked_at"], row["success"])
            ]
            for row in history_rows
        }

        return {
            str(row["agent_id"]): {
                "period_days": period_days,
                "uptime_percentage": row["uptime_percentage"],
                "avg_response_time_ms": row["avg_response_time_ms"],
                "total_checks": row["total_checks"],
                "successful_checks": row["successful_checks"],
                "failed_checks": row["failed_checks"],
                "last_check": row["last_check"],
                "history": history.get(row["agent_id"], []),
            }
            for row in stats_rows
        }


class StatsRepository:
    """Repository for registry statistics"""

    def __init__(self, db: Database):
        self.db = db

    async def get_registry_stats(self) -> RegistryStats:
        """Get registry-wide statistics"""

        # Single query for agent counts (total, healthy, new this week/month)
        basic_stats = await self.db.fetchrow("""
            SELECT
                COUNT(*) as total_agents,
                COUNT(*) FILTER (
                    WHERE id IN (
                        SELECT DISTINCT agent_id
                        FROM health_checks
                        WHERE checked_at > NOW() - INTERVAL '1 hour'
                          AND success = true
                    )
                ) as healthy_agents,
                COUNT(*) FILTER (WHERE created_at > NOW() - INTERVAL '7 days') as new_this_week,
                COUNT(*) FILTER (WHERE created_at > NOW() - INTERVAL '30 days') as new_this_month,
                (SELECT COUNT(DISTINCT skill_id) FROM (
                    SELECT jsonb_array_elements(a2.skills) ->> 'id' as skill_id
                    FROM agents a2 WHERE a2.hidden = false AND {public}
                ) _sk) as total_skills,
                (SELECT COALESCE(AVG(response_time_ms)::int, 0)
                 FROM health_checks
                 WHERE checked_at > NOW() - INTERVAL '24 hours' AND success = true
                ) as avg_response_time
            FROM agents
            WHERE hidden = false AND {public}
        """.format(public=PUBLIC_REVIEW_SQL))

        total_agents = basic_stats["total_agents"]
        healthy_agents = basic_stats["healthy_agents"]
        health_percentage = (healthy_agents / total_agents * 100) if total_agents > 0 else 0
        new_this_week = basic_stats["new_this_week"]
        new_this_month = basic_stats["new_this_month"]
        total_skills = basic_stats["total_skills"]
        avg_response_time = basic_stats["avg_response_time"]

        # Trending skills: top 10 skill IDs by agent count across all live agents
        trending_rows = await self.db.fetch("""
            SELECT
                skill_id,
                COUNT(*) as agent_count
            FROM (
                SELECT jsonb_array_elements(skills) ->> 'id' as skill_id
                FROM agents
                WHERE hidden = false AND {public}
                  AND skills != '[]'::jsonb
            ) s
            WHERE skill_id IS NOT NULL
            GROUP BY skill_id
            ORDER BY agent_count DESC
            LIMIT 10
        """.format(public=PUBLIC_REVIEW_SQL))
        trending_skills = [{"id": row["skill_id"], "count": row["agent_count"]} for row in trending_rows]

        return RegistryStats(
            total_agents=total_agents,
            healthy_agents=healthy_agents,
            health_percentage=health_percentage,
            new_agents_this_week=new_this_week,
            new_agents_this_month=new_this_month,
            total_skills=total_skills,
            trending_skills=trending_skills,
            avg_response_time_ms=avg_response_time,
            generated_at=datetime.now(),
        )


class FlagRepository:
    """Repository for agent flags/reports"""

    def __init__(self, db: Database):
        self.db = db

    async def create_flag(
        self, agent_id: UUID, reason: Optional[str], ip_address: Optional[str], details: Optional[str] = None
    ):
        """Record a community flag"""
        query = """
            INSERT INTO agent_flags (agent_id, reason, details, ip_address)
            VALUES ($1, $2, $3, $4)
            RETURNING *
        """
        await self.db.fetchrow(query, agent_id, reason, details, ip_address)

    async def list_flags(self, limit: int = 100, offset: int = 0) -> list[AgentFlagInDB]:
        """List all flags for admin review"""
        query = """
            SELECT f.*, a.name as agent_name
            FROM agent_flags f
            LEFT JOIN agents a ON a.id = f.agent_id
            ORDER BY f.flagged_at DESC
            LIMIT $1 OFFSET $2
        """
        rows = await self.db.fetch(query, limit, offset)
        return [
            AgentFlagInDB(
                id=row["id"],
                agent_id=row["agent_id"],
                reason=row["reason"],
                details=row.get("details"),
                flagged_at=row["flagged_at"],
                ip_address=str(row["ip_address"]) if row.get("ip_address") else None,
                agent_name=row.get("agent_name"),
            )
            for row in rows
        ]
