# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

A2A Registry is a live, API-driven directory of AI agents implementing the A2A Protocol. Agents self-register via a REST API. A background worker health-checks and validates conformance every 30 minutes.

**Stack**: FastAPI + PostgreSQL (Cloud SQL) + Astro 7 with React islands, deployed on GKE Autopilot via Helm.

## Repository Structure

```
backend/          # FastAPI API + MCP server + background worker
  app/            # Routes, models, repositories, validators, MCP
  migrations/     # asyncpg schema migrations
  worker.py       # Health check + conformance worker
  tests/          # pytest unit + smoke tests
website/          # Astro 7 frontend with small React islands
client-python/    # Python SDK (a2a-registry-client on PyPI)
hello-world-agent/ # Example A2A agent deployed on Cloudflare Workers
helm/a2aregistry/ # Kubernetes Helm chart
.github/workflows/
  deploy-backend.yml        # test → build → deploy pipeline (main branch)
  deploy-hello-world-agent.yml  # deploys hello-world-agent to Cloudflare Workers
  publish.yml               # PyPI client publish
```

## Common Commands

### Backend
```bash
cd backend
uv run uvicorn app.main:app --reload   # dev server
uv run --extra dev pytest tests/ -v    # run tests
```

### Frontend
```bash
cd website
npm install && npm run dev             # dev server at http://localhost:5173
npm run build                          # production build → docs/
```

### Python Client
```bash
cd client-python
uv run pytest tests/
uv build
```

## Key Endpoints (production)

- Website: `https://a2aregistry.org`
- API: `https://a2aregistry.org/api`
- API docs: `https://a2aregistry.org/api/docs`
- MCP server: `https://a2aregistry.org/mcp/`
- PyPI: `pip install a2a-registry-client`

## Architecture Notes

- Agent registration: `POST /api/agents/register` with `{"wellKnownURI": "..."}` — backend fetches the agent card automatically
- Conformance: `true` = strict A2A spec compliant, `false` = non-conformant, `null` = not yet checked. Worker updates on each health check cycle.
- Trust evidence is rendered as four independent observations: card fetched, schema conformant, reachable, and task verified. A failed conformance check is an amber caveat, not a reason to hide later evidence.
- Frontend visual authority is the ledger/register system in `website/src/styles/global.css`: warm paper and its true dark inverse, hairline rules, square corners, no shadows, green only for evidence/links, and amber only for caveats. Prefer dense rows and datasheets over dashboard cards.
- IBM Plex Sans is for prose and labels; IBM Plex Mono with tabular figures is for identifiers, URLs, versions, timestamps, JSON, and uptime. Tables become labeled rows below 760px; there, search and category span the filter row and conformance and reachability share one. Maintainer notes are neutral ink unless the agent's task probe failed (then amber), and render only `code` and **bold**. The tag filter is URL-only (`?tag=`); category is the browse filter. Preserve the tokenized dark theme, visible focus outlines, and reduced-motion rules.
- `conformance IS NOT TRUE` = non-standard (includes null/unvalidated)
- Transport policy lives in `backend/app/utils.py`: card-fetch redirects never go from HTTPS to HTTP (registration, chat, refresh and the worker health check via `get_following_safe_redirects`), and chat and task probes use `guarded_httpx_client(https_only=True)`, which refuses every non-HTTPS request including redirect hops and the endpoint the SDK selects. HTTP-only listings stay discoverable and health-checked with `transport: "http"`, but get no chat, no probe (`INSECURE_TRANSPORT`) and no metadata refresh.
- Agent lists take `sort=ranked` (default: verified note, uptime band, newest; its keys move between requests, so offset pages can repeat or skip) or `sort=created` (created_at, id ascending; stable to walk). Full walks use `created`, and the website ranks the complete set once with `rankAgents` in `website/src/lib/registryView.js`, mirroring `AGENT_ORDER` in `backend/app/repositories.py`.
- Rate limits and the Jev spend ceiling live in `backend/app/rate_limits.py`, counted in Postgres (`rate_limit_counters`) so they hold across replicas, the worker and restarts. Clients are keyed on the hop Google's gateway appended (and CF-Connecting-IP only when that hop is Cloudflare and, once `ORIGIN_AUTH_SECRET` is set, the `X-Origin-Auth` header matches it), never on client-supplied X-Forwarded-For. Every Jev request goes through `assess(..., budget=JevBudget(...))`; a refused budget raises before any request is sent, the API answers 429 with Retry-After and the worker defers the card to a later cycle.
- Agent Card abuse classification is automated only through Jev (`backend/app/card_classifier.py`, pinned `jev-1.13.0`, registry-policy preamble, strongest-question score, threshold 0.45). The stored record plus live card is scored before any write, and metadata plus verdict land in one guarded UPDATE. Public reads require `hidden = false` AND `PUBLIC_REVIEW_SQL`; moderation never writes `hidden`. New or changed content that is flagged or unscorable is held (`pending`/`unscored`) until `POST /admin/agents/{id}/review` with the queue's `card_sha256`; unchanged pre-existing cards are only `flagged`. The `/audit-agent-cards` skill stays as a manual check.
- MCP server (`backend/app/mcp_server.py`) is mounted at `/mcp/` via `mcp.http_app(stateless_http=True)` — created fresh per lifespan to avoid SessionManager reuse issues in tests
- No `agents/` directory — the old "Git as database" model was replaced by the live API + PostgreSQL backend

## CI/CD

`deploy-backend.yml` runs on push to `main` when `backend/`, `website/`, or `helm/` changes:
1. **Test** — `uv run --extra dev pytest tests/ -v` (uses `astral-sh/setup-uv@v7`)
2. **Build & Push** — Docker images to GCR (api, worker, frontend)
3. **Deploy** — Helm upgrade on GKE cluster `clusterkit` in `us-central1`
4. **Purge** — Cloudflare cache purge after deploy

## Deployment

GKE Autopilot, namespace `a2aregistry`, 1 replica each (api, worker, frontend).
Resources are right-sized for a personal project — see `helm/a2aregistry/values-prod.yaml`.
Health check interval: 1800s (30 min).

## Agent Categories

Jev assigns each agent a category in the same request as moderation (primary plus an optional secondary). `backend/app/categories.py` is the single source of truth: Jev's question is built from it, `GET /api/categories` serves it, and the website renders filters and labels from that endpoint. To change categories, edit only that file, then check accuracy with `cd backend && uv run python ../scripts/jev_eval/categories.py` against `scripts/jev_eval/category_labels.json`. Categories never affect moderation or visibility.

## Review Queue

Jev's flags and holds are worked with `/generate-notes` (`.claude/skills/generate-notes/SKILL.md`): decide each queued agent against the registry policy via the admin API, write human maintainer notes only where they add something, and record each decision in `scripts/jev_eval/labels.json`. `scripts/jev_eval/evaluate.py` measures prompt changes against those labels plus synthetic policy cards.

## Agent Card Security Audit

Run `/audit-agent-cards` periodically and after any poisoning or prompt-injection report. The skill is defined in `.claude/skills/audit-agent-cards/SKILL.md`; its default command is:

```bash
uv run scripts/audit_agent_cards.py --output /tmp/a2a-agent-card-audit.json
```

The audit is read-only and redacts card-authored prose by default. Findings are heuristic leads for human review—never automatically hide, edit, or delete an agent from a scan result.

The skill requires two layers: the fast deterministic scan above and an isolated multilingual semantic review of every current card. Preview semantic coverage before authorizing its bounded model cost:

```bash
uv run scripts/semantic_review_agent_cards.py --output /tmp/a2a-agent-card-semantic-review.json
```
