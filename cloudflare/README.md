# Cloudflare migration foundation

The Wrangler configuration uses a placeholder D1 ID and runs locally. From this directory with Node.js 22.12+:

```sh
npm ci
npm run db:migrate
npm test
```

The baseline migration consolidates the 13 PostgreSQL migrations. It preserves primary keys, nullable fields and defaults, moderation revisions, foreign keys and cascade behavior. Writers supply UUIDs and set `agents.updated_at` on updates. Normalize imported timestamps to UTC with six fractional digits before insert. D1 stores JSON as text and PostgreSQL `INET` values as text. The uptime rollup arrives with the health worker.

## Registry contract

From the repository root, check the stable GKE fixture using Python 3.9+.

```sh
python3 cloudflare/contract/registry.py https://a2aregistry.org \
  --alias https://www.a2aregistry.org --stable --against cloudflare/contract/gke-stable.json
```

Stable mode checks slash redirects, route boundaries, CORS, validation, denied admin reads, discovery documents and MCP initialization and tool schemas. It hashes canonical OpenAPI JSON and captures status and media type for HTML pages. The slash redirects currently produce an HTTP `Location` on GKE. The capture records the scheme and the path without following redirects. The `www` check verifies that the HTTPS apex redirect preserves the path and query.

Capture live values to a private directory for comparison with an equivalent registry.

```sh
capture_dir=$(mktemp -d)
python3 cloudflare/contract/registry.py https://a2aregistry.org \
  --alias https://www.a2aregistry.org --out "$capture_dir/gke.json"
```

The default sample exercises public API reads and calls every MCP tool. `--full` walks every public agent in created order and captures detail, health, and 30- and 90-day uptime responses. Use it on the source and target at the same data watermark. `--admin` includes authenticated snapshot, flag, and review reads on an HTTPS origin using `REGISTRY_CONTRACT_ADMIN_KEY`. Keep these files outside the repository. Run the target against the file with `--against`, using the same mode and alias coverage. The comparator reports changed field paths, preserves array ordering, and ignores JSON object key order. Live data and generated timestamps can differ between captures. The data PR will define the watermark and account for approved cutover differences.

The GKE run sends GET, OPTIONS and read-only MCP RPCs. Successful writes are covered by the isolated FastAPI tests in `backend/tests/test_endpoints.py`, `test_admin_restore.py`, `test_self_service_refresh.py`, and `test_review_visibility_db.py`. Port those cases alongside the Worker write endpoints.

## Foundation spikes

- **A2A SDK**. `test/a2a-fetch.test.ts` verifies injected `fetchImpl` for discovery and for both legacy JSON-RPC and HTTP+JSON chat in the Workers runtime. Pass the guarded implementation to the card resolver and both transport factories. The HTTPS rules will use #259 as their spec.
- **Jev**. Run `uv run --project backend --locked python cloudflare/spikes/jev_wire.py` from the root. The mocked SDK sends a bearer-authenticated JSON POST to `https://api.typesafe.ai/v1/systemone` with `state`, `model`, and a map of named `questions`. The response has `model`, named `answers`, and token `usage`. Port how the classifier consumes Noul probabilities and category Choice probabilities. [TypeSafe Python SDK](https://jev.pro/api/python-sdk/)
- **Snapshot build credential**. Cloudflare documents `D1 Read` for REST queries and requires `D1 Write` for export. Use a separate read-scoped token for CI queries and verify the scope on the approved database. [D1 query API](https://developers.cloudflare.com/api/resources/d1/subresources/database/methods/query/) · [D1 export permissions](https://developers.cloudflare.com/d1/observability/debug-d1/#error-10000)
- **Health history import**. Run `npm run bench:import` from this directory. It imports 2.6 million synthetic health checks on local D1 and verifies the resulting row count. The local spike loaded 266.7 MB of SQL in 182.8 seconds (14,223 rows/s), excluding SQL generation. Measure hosted timing during the approved shadow import. [D1 import limits](https://developers.cloudflare.com/d1/platform/limits/)
