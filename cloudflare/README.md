# Cloudflare migration foundation

The Wrangler configuration uses a placeholder D1 ID and runs locally. From this directory with Node.js 22.12+:

```sh
npm ci
npm run db:migrate
npm test
```

The baseline migration consolidates the 13 PostgreSQL migrations. It preserves primary keys, nullable fields and defaults, moderation revisions, foreign keys and cascade behavior. Writers supply UUIDs. The second migration provides the `agents.updated_at` trigger. Normalize imported timestamps to UTC with six fractional digits before insert. D1 stores JSON as text and PostgreSQL `INET` values as text. Migration 0003 backfills UTC daily uptime totals and maintains them through D1 triggers on inserts, corrections and deletes. Use INSERT or UPSERT on health checks because SQLite REPLACE can skip delete triggers.

## Registry contract

`contract/gke-stable.json` is the stable contract captured from the original FastAPI registry before cutover. From the repository root, check a registry against it using Python 3.9+.

```sh
python3 cloudflare/contract/registry.py https://a2aregistry.org \
  --alias https://www.a2aregistry.org --stable --against cloudflare/contract/gke-stable.json
```

Stable mode checks slash redirects, route boundaries, CORS, validation, denied admin reads, discovery documents and MCP initialization and tool schemas. It hashes canonical OpenAPI JSON and captures status and media type for HTML pages. The slash redirects produced an HTTP `Location` on the original registry. The capture records the scheme and the path without following redirects. The `www` check verifies that the HTTPS apex redirect preserves the path and query.

Capture live values to a private directory for comparison with an equivalent registry.

```sh
capture_dir=$(mktemp -d)
python3 cloudflare/contract/registry.py https://a2aregistry.org \
  --alias https://www.a2aregistry.org --out "$capture_dir/live.json"
```

The default sample exercises public API reads and calls every MCP tool. `--full` walks every public agent in created order and captures detail, health, and 30- and 90-day uptime responses. Use it on the source and target at the same data watermark. Keep these files outside the repository. Run the target against the file with `--against`, using the same mode and alias coverage. The comparator reports changed field paths, preserves array ordering, and ignores JSON object key order. Live data and generated timestamps can differ between captures. The data PR will define the watermark and account for approved cutover differences.

A live run sends GET, OPTIONS and read-only MCP RPCs. Successful writes are covered by the seeded Miniflare suite.

## Foundation spikes

- **A2A SDK**. `test/a2a-fetch.test.ts` verifies injected `fetchImpl` for discovery and for both legacy JSON-RPC and HTTP+JSON chat in the Workers runtime. Pass the guarded implementation to the card resolver and both transport factories. The HTTPS rules will use #259 as their spec.
- **Jev**. Run `uv run --locked python cloudflare/spikes/jev_wire.py` from the root. The mocked SDK sends a bearer-authenticated JSON POST to `https://api.typesafe.ai/v1/systemone` with `state`, `model`, and a map of named `questions`. The response has `model`, named `answers`, and token `usage`. Port how the classifier consumes Noul probabilities and category Choice probabilities. [TypeSafe Python SDK](https://jev.pro/api/python-sdk/)
- **Snapshot build credential**. Cloudflare documents `D1 Read` for REST queries and requires `D1 Write` for export. Use a separate read-scoped token for CI queries and verify the scope on the approved database. [D1 query API](https://developers.cloudflare.com/api/resources/d1/subresources/database/methods/query/) · [D1 export permissions](https://developers.cloudflare.com/d1/observability/debug-d1/#error-10000)
- **Health history import**. Run `npm run bench:import` from this directory. It imports 2.6 million synthetic health checks on local D1 and verifies the resulting row count. The local spike loaded 266.7 MB of SQL in 182.8 seconds (14,223 rows/s), excluding SQL generation. Measure hosted timing during the approved shadow import. [D1 import limits](https://developers.cloudflare.com/d1/platform/limits/)

## Worker API and MCP

Start Wrangler on loopback after applying the local migrations. From this directory:

```sh
npm ci
npm run db:migrate
npm exec -- wrangler d1 execute DB --local --file contract/local-agent.sql
npm run typecheck
npm test
npm run dev -- --ip 127.0.0.1 --port 8767
```

Run the stable contract against the Worker from a second terminal in this directory:

```sh
python3 contract/registry.py http://127.0.0.1:8767 \
  --api-only --stable --against contract/gke-stable.json
```

The API-only check covers the Worker routes and compares paths for origin-generated redirects and 404s. The stable fixture contains no imported production data. The seeded Miniflare suite exercises D1 values, the Python client's `limit=200` request, authenticated writes, moderation, flags, and HTTPS agent RPC. It mocks every third-party call.

The uptime endpoint and snapshot combine daily totals with raw checks on the partial cutoff day. They use successful, timed checks for average latency and return up to 100 raw history points. The D1 update trigger advances `updated_at` on ordinary updates and preserves a timestamp explicitly supplied by an importer. Admin review writes record the decision and update the agent in one D1 transaction.

The files in `src/contracts` are the source of truth for the OpenAPI document, discovery documents, MCP metadata, categories, probe notes and Jev questions. They were exported once from the retired FastAPI registry (its code remains in git history at 6df225a) and are now edited directly. The deployed Worker serves them alongside its live handlers, and `scripts/jev_eval` scores the same Jev questions. Full parity requires a common data watermark. SQLite LIKE folds ASCII case only. This affects search, author filters, and host duplicate matching. Count non-ASCII names, authors, and hosts in the import verification and compare those cases explicitly. The source only sorts skills by count, so compare tied skills separately. Snapshot responses are generated on demand using a single ranked agent selection and remain private.

The API uses `JEV_API_KEY` and optional `POSTHOG_API_KEY` Worker bindings at runtime. Local integration tests supply synthetic values. The checked-in Wrangler target uses a local D1 placeholder. The first use of the Terraform-minted deploy credential is the authorized hosted shadow deployment and D1 import.

Task probes follow same-origin HTTPS 307 and 308 responses with the original POST. User chat and other POST redirects stop at the redirect response. The probe maps Cloudflare's documented DNS and prohibited-address diagnostics to the registry categories. Verify any opaque runtime refusal in the hosted shadow. [Cloudflare debug headers](https://developers.cloudflare.com/support/troubleshooting/http-status-codes/cloudflare-error-headers/) · [Cloudflare prohibited IP error](https://developers.cloudflare.com/support/troubleshooting/http-status-codes/cloudflare-1xxx-errors/error-1002/)

The synthetic card's reference review hash in the Worker test is a fixed vector produced by the retired Python registry. The test compares with it and covers integral floats, wide integers, high-precision decimals, and Unicode keys.

### Cutover write fence

Set the string binding `WRITE_FENCE="1"` on every registry API deployment,
including the operator origin, and on the separate Hello World Worker.
Confirm the binding is present on every active version. API mutations, preview,
chat, rechecks and Hello World RPCs return 503 with `Retry-After: 60` and
`Cache-Control: no-store`. Reads, preflight, discovery and read-only MCP stay
available. The independent admin reader uses its own triage store.

Pause health consumers and disable cron triggers before the freeze. With the
fence active, scheduled events enqueue nothing and a racing delivery retries
the whole batch after five minutes. Repeated retries can exhaust the queue
budget. Drain earlier invocations and verify a stable watermark before copying.
Remove the binding to resume writes on the selected origin, then enable only
its consumers and schedules.

### Scheduled health checks

The local Wrangler configuration binds the Worker to the same queue as producer and consumer. Every 30 minutes the scheduler sends groups of up to 25 IDs. Each message resolves current listings from D1, checks at most six cards concurrently and commits the results in a single batch. Midnight UTC includes agents that failed at least five times without a success in the past day. Replayed messages skip recorded samples, and expired card jobs yield to the next half-hour slot.

A JSON object served with a JSON media type counts as reachable. Strict conformance is measured separately. Only HTTPS cards qualify for a metadata review. Background classification requires the Jev binding and observes the six-hour rescore cooldown. An existing public listing flagged on its first score stays visible. The 00:15 UTC schedule sends due HTTPS task probes and queues maintenance for week-long failures, 90-day history retention and expired rate counters. Scheduled task evidence uses its UTC slot so delivery latency does not skip the following day.

Jev allows 2,000 background units and 200 public submission units per UTC day, with a combined ceiling of 2,200. Each text window reserves one unit before dispatch. Larger cards use multiple units. The counters reset at midnight UTC and measure reservations, not billing. When increasing these limits, deploy the site first, then the operator, then the health Worker. This keeps the old submission path from refusing requests once background usage crosses the previous combined ceiling.

Migration 0004 adds a 24-hour cache for agent ranking. Checks from chat and administrative restores invalidate the cache. Once its oldest sample ages out, reads use indexed history until the next health batch refreshes it.

Run `npm test` for synthetic D1 checks with mocked outbound calls. The hosted shadow still needs its own queue, D1 binding and credentials. Keep scheduled triggers off during the shadow comparison to avoid duplicate third-party probes and preserve the common data watermark.

### Local static site

Install dependencies in both `website/` and `cloudflare/` with `npm ci`. From `cloudflare/`, run `npm run db:migrate` and seed the local contract agent as above, then `npm run build:website`. The build reads the local D1 binding directly with the same snapshot query as the admin API. Astro reads a temporary file and writes static assets to `cloudflare/.wrangler/site/`. A missing or malformed file fails the build. The regular website build retains its API source when no snapshot file is supplied.

### Build a versioned site from a private transfer

Run in a clean checkout with both dependency trees installed and Node 22.13+ or 24+. Keep the prepared `full_transfer.py` output outside the checkout, immutable and readable only by the build account. It must contain `registry.sqlite` and its matching `manifest.json`. Use a fresh release path for each watermark. Run from `cloudflare/`.

```sh
python3 scripts/test_site_build.py
npm run build:website -- --private-dir "$PREPARED" --output "$RELEASE/assets"
```

The private path verifies all four source counts and digests before reading SQLite in read-only mode. It uses the registry's public fields and visibility rules, restricts health aggregates to visible listings and records the source watermark in `registry-snapshot.json`. Public maintainer notes remain visible. Health windows use the build clock, so use a fresh transfer for each refresh.

Astro receives a temporary projection and an allowlisted environment. Optional public settings are `PUBLIC_API_URL`, `PUBLIC_POSTHOG_KEY` and `PUBLIC_POSTHOG_HOST`. Keep credentials, mounted secrets and environment files out of the build checkout. Run one build per checkout to isolate Astro's cache. An empty public registry, failed verification or existing output path stops the build. The synthetic regression builds two releases, checks the removed listing disappears from the pages, snapshot and sitemap, and rejects a tampered transfer.

Pass only the successful assets directory to a separate release job. Keep Worker-first routing and the previous asset version for rollback. The refresh scheduler, hosted read identity, deployment and cache purge require separate setup. After switching versions verify that the removed page returns 404 and the sitemap and snapshot match the new watermark.

### Hourly refresh after cutover

Keep one refresh running at a time, at minute 17 UTC each hour. In a clean checkout install both dependency trees before injecting credentials. Give only the following command the account ID (`CLOUDFLARE_ACCOUNT_ID`), private database UUID (`REGISTRY_PRIVATE_D1_ID`) and dedicated D1 Read token (`REGISTRY_D1_READ_TOKEN`). Do not supply Worker deployment or administrator credentials.

```sh
node --experimental-strip-types scripts/build-website.mjs --d1 --output "$RELEASE/assets"
```

The reader verifies the private database identity, walks visible listings 50 at a time and builds public health summaries. The REST reads are separate queries. Listing IDs, update timestamps and moderation revisions must agree before reading, before building and after building. Changed listings, incomplete pages or failed requests stop the release. Retry with a fresh output directory. Health windows reflect the time of each query.

Hand only the new assets directory to the separate publisher. Replace the whole asset version, retain the previous version and purge stale page and sitemap caches. The command creates an artifact only. The optional GitHub workflow below handles publication. Run `python3 scripts/test_site_build.py` for the offline mock D1 and Astro regression.

#### Enable the GitHub refresh

`refresh-cloudflare-site.yml` runs on main at minute 17 or by manual dispatch, under the production environment and `deploy-production` lock. Keep `CF_SITE_REFRESH_ENABLED` unset until the public site is active with `WRITE_FENCE=0`. Set repository variables `REGISTRY_PRIVATE_D1_ID` and `CF_SITE_APPROVED_SHA` to the verified private database and exact reviewed main commit. Provision `REGISTRY_D1_READ_TOKEN` in production and the existing `CLOUDFLARE_ACCOUNT_ID` and `CLOUDFLARE_API_TOKEN` secrets. The latter must support Worker versions and deployments, zone lookup and purge. Optional `VITE_POSTHOG_KEY` is public browser configuration. Enable with the exact repository value `CF_SITE_REFRESH_ENABLED=true` and dispatch once.

The job checks generated pages, sitemap and snapshot against the public projection. Wrangler uploads an inactive version with the existing secrets and variables preserved. The job rechecks visible IDs and timestamps, Worker script ETag, runtime, exact database and binding names, fence and active deployment before promotion. It leaves routes and schedules unchanged. Promotion purges the registry zone cache and checks the public home, API health, sitemap index, snapshot and a listing. A failed post-promotion check requires inspection of the live version. The job logs the prior version for rollback.

Before a fence, manual release or rollback, disable the job and drain pending and running refreshes. External operators must observe the same exclusion window. An API preflight cannot prevent concurrent writes by an outside deployer after the final check. Update the approved SHA after a reviewed main change and verify the site Worker code independently before re-enabling refresh.

### Hello World demo

From `cloudflare/`, run `npm exec -- wrangler dev --local --config wrangler.hello.jsonc --ip 127.0.0.1 --port 8788`. The demo serves `/health`, `/.well-known/agent-card.json` and JSON-RPC at `/`. The agent card advertises the configured `AGENT_URL`, which is loopback for local development. Set this to `https://hello.a2aregistry.org` in the hosted configuration.

The SDK completes each task in the send response. Task history lives only for that request. The registry integration test sends a message through the actual SDK client with an in-process transport and checks the v0.3 compatibility handler separately.

### Private shadow rehearsal

`wrangler.shadow.jsonc` declares a private Worker with D1 as its only binding. It allows registry reads, browser preflight and MCP. It has no scheduled events, telemetry keys, administration or public hostname. Use a separate local state directory for each rehearsal. From `cloudflare/`:

```sh
npx wrangler d1 migrations apply DB --local --config wrangler.shadow.jsonc --persist-to .wrangler/stable
npx wrangler d1 execute DB --local --config wrangler.shadow.jsonc --persist-to .wrangler/stable --file contract/local-agent.sql
npx wrangler dev --local --config wrangler.shadow.jsonc --persist-to .wrangler/stable --ip 127.0.0.1 --port 18767
```

Compare from a second shell using `python3 contract/registry.py http://127.0.0.1:18767 --api-only --stable --against contract/gke-stable.json`.

The PostgreSQL rehearsal tests use a disposable database supplied through `TEST_DATABASE_URL`. The root `pyproject.toml` provides their only third-party dependency, asyncpg, and `postgres-migrations/` holds the PostgreSQL schema they apply. Run `uv run --locked python cloudflare/scripts/test_shadow.py` from the repository root. Tests create and remove a private test schema, apply all source migrations and verify a re-import using the D1 schema.

The separate read-only source tool takes `REGISTRY_SOURCE_DSN` from the process environment. Run `uv run --locked python cloudflare/scripts/shadow.py --preflight` for aggregate counts. No source values or IDs appear in the report. Field counts overlap when the same agent triggers multiple checks. The scan is conservative. Matches need review and clean results still require review before a hosted load.

After approval, `--output /private/new-directory` creates a local SQLite copy, manifest and ordered SQL files for an empty shadow. It rejects flagged listings by default. Explicit `--quarantine` skips each entire flagged listing and its health checks, recording the parity gap in the manifest. The same read-only repeatable-read transaction selects both tables at one watermark. Counts and SHA-256 digests cover rows ordered by primary key, with sorted JSON keys and UTC timestamps at microsecond precision. Import SQL files in lexical order into a fresh migrated D1. A failed import requires fresh state before retry.

The projection contains public listing fields listed in `COLUMNS` and 90 days of health samples. Held and hidden agents, private notes, security definitions, raw errors, flags, moderation decisions and rate counters remain outside the projection. A shadow is never a full backup or a cutover source. Compare projected rows only. Production transfer requires separate approval for private operational records, a full archive, a frozen source delta and a rehearsed rollback.

### Rollback rehearsal

The Worker validates fetched listing fields against PostgreSQL character limits before persistence. Names and authors allow 255 characters each, protocol versions 20 and agent versions 50. An oversized field fails preview and registration with HTTP 400. A scheduled refresh retains the previous listing metadata and still records the health sample.

Stored card fields, including nested JSON keys and strings, flag details and maintainer notes must contain valid Unicode without NUL. The Worker checks decoded text before storage. Escaped text that spells a literal backslash followed by u0000 is allowed. Existing rows still require a typed rehearsal before rollback. Recovery temporarily moves changed card URIs within the PostgreSQL transaction so listings can exchange addresses without violating uniqueness.

Use two complete local SQLite copies of the D1 schema, one at the cutover freeze and one at the rollback freeze. The partial public shadow omits operational records and cannot be used here. With `TEST_DATABASE_URL` pointing to disposable PostgreSQL 16, run from the repository root:

```sh
uv run --locked python cloudflare/scripts/test_reverse.py
uv run --locked python cloudflare/scripts/reverse_rehearsal.py baseline.sqlite current.sqlite
```

The rehearsal creates a fresh PostgreSQL schema inside a transaction, loads the baseline and replays new registrations, listing updates, flags and moderation actions. It checks typed results, reports the next minimum sequence IDs and always rolls back. PostgreSQL generates `updated_at` on update. Hard deletions, edits to append-only records, schema drift and incompatible column values block the rehearsal. Before a live rollback, independently verify that the old PostgreSQL baseline is still frozen, including sequence positions. Health samples and transient rate counters stay outside this reverse delta.

### Combined site and admin checks

After building the local D1 website, run `npx wrangler dev --local --config wrangler.site.jsonc --ip 127.0.0.1 --port 8767`. In another shell under `cloudflare/`, run `node scripts/check-site.mjs http://127.0.0.1:8767`. PR CI uses the synthetic contract seed and exercises the same combined Worker. The site configuration binds the local D1 database and the generated asset directory. Run the Worker first on every request so static HTML never skips the admin gate. [Cloudflare static asset routing](https://developers.cloudflare.com/workers/static-assets/binding/)

For a hosted setup, configure Cloudflare Access for the dashboard, its `/assets/Admin.*.js` entry chunk and the admin API. Set `ACCESS_TEAM_DOMAIN` to the HTTPS team origin without a trailing slash and `ACCESS_AUD` to the application audience. The Worker checks the signed Access assertion, issuer, expiration and audience. Missing settings deny access. The separate reader verifies this assertion for each asset and flag read. The main Worker denies privileged API calls unless a distinct `ACCESS_OPERATOR_AUD` is configured and the assertion matches it. Mutations also require `X-Registry-Action: moderate` and reject foreign browser origins. Keep operator access unconfigured on the public deployment. The OpenAPI contract in `src/contracts/openapi.json` still describes the original registry's key-based admin endpoints. Revise and publish it separately. [Cloudflare Access JWT validation](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/authorization-cookie/validating-json/)

Before switching operator automation, verify the approved Access service-token flow also covers PUT and DELETE on agent records and PATCH on agent notes, while keeping public GETs available. The local CI rehearsal requires no account credentials. A production rollout also needs a private D1 build source, verified asset upload and the hosted account bindings.

### Full private transfer

This path carries hidden and held listings, private notes, moderation evidence, requester IPs and the full health history. Use a private destination and a directory outside the checkout with process umask 077. Keep each snapshot and its readback private. Freeze writers for the final watermark. A copy made while the old service accepts writes needs reconciliation before switching traffic.

The source runner uses one PostgreSQL connection in a single read-only, repeatable-read transaction. Load `scripts/full_transfer.py` in the runner, obtain the transaction timestamp once, then iterate `TABLES` in order. For each table, stream `encode_row(row)` for every `row` from `iter_rows(pg, table)` into its own gzip member, named `<table>.jsonl.gz`. Record the count and SHA-256 over those same uncompressed bytes, including each LF. The accompanying `manifest.json` has a `watermark` string and one object per table keyed by table name, with `count` and `sha256`. Keep credentials out of arguments and logs.

| Source | Destination |
| --- | --- |
| agents, agent_flags, admin_actions, health_checks | Every column with its original name in migration 0001 order, rows ordered by primary key |
| UUID and INET | Text, omitting only single-host subnet suffixes |
| timestamptz | UTC ISO 8601 with six fractional digits and Z |
| JSONB | PostgreSQL text representation to preserve decimal precision |
| Boolean, BIGINT, REAL | 0 or 1, exact SQLite integer, PostgreSQL float32 precision |
| SQL NULL | SQL NULL |
| Rate counters and derived uptime tables | Local counter windows start fresh and D1 recomputes uptime from checks |

From `cloudflare/`, run `python3 scripts/full_transfer.py INPUT --output NEW_DIRECTORY`. This reconstructs and verifies `registry.sqlite` before publishing any chunks. Each manifest entry has a filename, byte count and SHA-256. Load into empty, migrated tables with scheduled work paused. Check each file digest and process files sequentially in manifest order. Record success before advancing. After an ambiguous response, inspect the destination before retrying. Inserts deliberately fail on duplicate IDs.

SQL files are at most 8 MB, with individual statements under 95 KB. Large rows use a transient parts table and one final insertion so partial JSON never lands in a registry column. Each staged row fits in one file. Rows beyond the conservative 1,999,000-byte budget stop preparation. [D1 limits](https://developers.cloudflare.com/d1/platform/limits/)

Use the four-table data-only export for independent readback. For a local rehearsal with the private Worker configuration:

```sh
npx wrangler d1 export DB --config wrangler.shadow.jsonc --local --no-schema \
  --table agents --table agent_flags --table admin_actions --table health_checks \
  --output PRIVATE/readback.sql
python3 scripts/full_transfer.py NEW_DIRECTORY --verify-export PRIVATE/readback.sql
```

For an approved hosted readback use `--remote` in place of `--local`. Verification restores the data-only statements into a temporary local database, checks foreign keys, and compares all four digests and counts. Check the target has no leftover `_registry_load_parts` table. An existing local SQLite readback can be checked with `--verify PRIVATE/readback.sqlite`. A successful transfer confirms a single source watermark. Keep rollback evidence until the warm period ends.

### Reconcile the frozen source after a warm load

Keep D1 private and stop all destination writers, including scheduled and queued work. Verify the four-table readback against the warm manifest and confirm migrations 0001 through 0004 are applied. Check that neither `_stage` nor `_registry_load_parts` exists. Freeze PostgreSQL writers, drain in-flight transactions and capture another complete source stream as above. Keep both snapshots and the rollback evidence in private storage.

```sh
python3 scripts/full_transfer.py WARM --verify-export PRIVATE/warm-readback.sql
python3 scripts/final_delta.py WARM FROZEN DELTA
```

`WARM` is the prepared full transfer directory. `FROZEN` holds either four gzip streams plus their manifest or a prepared snapshot. Use a later timezone-aware ISO timestamp as its watermark. Supply a fresh `DELTA` path and enough private scratch space alongside it for two SQLite copies. Preparation compares every field by primary key, including removed history, then rehearses all SQL on a disposable warm copy and verifies the four resulting digests. The manifest records baseline proofs, final proofs, per-table change counts and ordered chunks. Transient rate counters are outside both snapshots.

Review removal and update counts before importing. Keep traffic off D1 throughout, since intermediate chunks can contain staged agents and missing children. Verify chunk hashes and apply once in manifest order. No chunks means no changes. On any uncertain write, keep the source frozen and inspect destination state before continuing. Never restart from chunk zero against a partially changed database. Recover a verified warm copy in a fresh private destination if the checkpoint is uncertain.

Repeat the four-table export to a fresh file and run `python3 scripts/full_transfer.py DELTA --verify-export PRIVATE/final-readback.sql`. Require matching counts and digests, clean foreign keys, no staging tables and separate uptime aggregate checks before handoff.

### Read-only migration dashboard

The separate admin Worker serves a review queue. Registry data is read from private D1. The console shows when the queue was loaded. Private notes and triage status persist across devices in a separate database.
Build from website/ after verifying the private D1 binding.

```sh
./node_modules/.bin/vite build --config admin/vite.config.js
```

Deploy src/admin-reader.ts as a2a-registry-admin with the private D1 binding,
ASSETS from .wrangler/admin, run_worker_first enabled, no public previews,
no cron or queue, and the Access issuer and audience from the admin application.
Bind TRIAGE to the dedicated a2a-registry-triage database after applying
admin-migrations/0001_triage.sql there. Never bind TRIAGE on the public Worker.
The dashboard loads reports from the same origin after Access sign-in. It
lists agent reports and held cases at GET /api/admin/queue. An individual
case supports GET and PUT on /api/admin/queue/{agent_id}. PUT requires a
matching Origin, X-Registry-Action set to triage, JSON state, note and the
last read revision. HTTP 409 requires reloading the case. A triage save
never changes public visibility, review decisions or the registry snapshot.
Keep the admin hostname behind the single-owner Access application and
verify the queue load timestamp and the data source together.
