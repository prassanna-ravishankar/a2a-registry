# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

A2A Registry is a live, API-driven directory of AI agents implementing the A2A Protocol. Agents self-register via a REST API. A background worker health-checks and validates conformance every 30 minutes.

**Stack** — Cloudflare Workers, D1 and Queues with an Astro frontend and React islands.

## Repository structure

- `cloudflare/src/index.ts` serves the API, MCP and static assets. The demo has its own entrypoint in `hello-world.ts`.
- `cloudflare/src/health-entry.ts` handles background checks. Admin reads and operator writes have distinct Access audiences.
- `cloudflare/migrations/` holds D1 migrations. PostgreSQL scripts and historical schema files support offline recovery.
- `website/` builds the registry, agent pages, snapshot and sitemaps.
- `client-python/` contains the separately released SDK.

## Common commands

From the repository root, run `just setup`, then `just db-setup` to prepare local D1. Use `just dev-worker` and `just dev-frontend` in separate terminals. Run `just test-worker`, `just test-frontend` and `just test-tools`. Use a disposable PostgreSQL instance for `just test-recovery`.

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
- See `cloudflare/src/outbound.ts` for outbound request safeguards. Keep the health, probe and card-fetch policies separate.
- Walk lists with `sort=created` because changing rank can move entries between pages. Compare the website ranking in `website/src/lib/registryView.js` with `cloudflare/src/registry.ts`.
- D1 stores request limits and Jev reservations. Check `limits.ts` and `moderation.ts` before changing admission or scoring. Use the shared visibility predicate in `registry.ts` on all public reads. Keep pending, unscored and hidden listings out of snapshots.
- The MCP endpoint is `/mcp/`. Keep its wire contract aligned with `cloudflare/src/contracts/`.

## CI and release

PR CI exercises the Worker, website and recovery tooling. The site refresh workflow builds from private D1 with a read-only identity and only promotes an approved main SHA. Check the reviewed release before advancing `CF_SITE_APPROVED_SHA`. Verify the publication, snapshot, sitemap and API after promotion. Client releases use version tags. Keep Access credentials out of builds and logs.

## Agent Categories

Check both `cloudflare/src/contracts/categories.json` and `jev-questions.json` when changing classification. Compare `GET /api/categories` with the website filters. The evaluation tools under `scripts/jev_eval/` can call a paid provider.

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
