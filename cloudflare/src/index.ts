import { checkStoredText } from "./stored-text";
import { adminAsset, requireAccess } from "./access";
import { scheduled, queue, type HealthJob } from "./health-worker";
import { mcp } from "./mcp";
import { writesPaused } from "./write-fence";
import { ApiError } from "./outbound";
import { categories, categorySlugs, getAgent, health, listAgents, registrySnapshot, stats, uptime } from "./registry";
import { changeAgent, chat, checkAgent, flagAgent, preview, register, restoreAgent, reviewAgent, type Env } from "./writes";
import { object } from "./cards";
import { InvalidRequest, validateSubmission, type ValidationIssue } from "./submission";
import discovery from "./contracts/discovery.json";
import openapi from "./contracts/openapi.json";

const corsOrigins = new Set(["http://localhost:5173", "https://a2aregistry.org", "https://www.a2aregistry.org"]);
const corsMethods = "DELETE, GET, HEAD, OPTIONS, PATCH, POST, PUT";
const uuidExpression = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function invalid(type: string, loc: ValidationIssue["loc"], msg: string, input: unknown, ctx?: ValidationIssue["ctx"]): never {
  throw new InvalidRequest([{ type, loc, msg, input, ...(ctx ? { ctx } : {}) }]);
}

function uuid(raw: string, field: "path" | "body" = "path") {
  const value = raw.replace(/^urn:uuid:/, "").replace(/^\{(.*)\}$/, "$1");
  const compact = value.replaceAll("-", "");
  if (uuidExpression.test(value) || /^[0-9a-f]{32}$/i.test(value))
    return [compact.slice(0, 8), compact.slice(8, 12), compact.slice(12, 16), compact.slice(16, 20), compact.slice(20)].join("-").toLowerCase();
  const index = value.search(/[^0-9a-f-]/i);
  const error = index >= 0 ? `invalid character: expected an optional prefix of \`urn:uuid:\` followed by [0-9a-fA-F-], found \`${value[index]}\` at ${index + 1}`
    : `invalid length: expected length 32 for simple format, found ${value.length}`;
  invalid("uuid_parsing", [field, "agent_id"], "Input should be a valid UUID, " + error, raw, { error });
}

function pathUuid(raw: string) {
  let decoded = raw;
  try {
    decoded = decodeURIComponent(raw);
  } catch (error) {
    if (!(error instanceof URIError)) throw error;
  }
  return uuid(decoded);
}

async function payload(request: Request, optional = false) {
  if (optional && !request.headers.get("content-type")?.startsWith("application/json")) return {};
  let value: unknown;
  try {
    value = await request.json();
  } catch {
    if (optional) return {};
    invalid("missing", ["body"], "Field required", null);
  }
  if (value == null || typeof value !== "object" || Array.isArray(value)) {
    if (optional) return {};
    invalid("model_attributes_type", ["body"], "Input should be a valid dictionary or object to extract fields from", value);
  }
  return object(value);
}

function requiredString(body: Record<string, unknown>, name: string) {
  if (!Object.hasOwn(body, name)) invalid("missing", ["body", name], "Field required", body);
  const value = body[name];
  if (typeof value !== "string") invalid("string_type", ["body", name], "Input should be a valid string", value);
  return value;
}

function optionalString(body: Record<string, unknown>, name: string) {
  return body[name] == null ? null : requiredString(body, name);
}

function oneOf<T extends string>(value: unknown, values: readonly T[], loc: ValidationIssue["loc"]): T {
  if (values.includes(value as T)) return value as T;
  const expected = values.map(item => "'" + item + "'").join(" or ");
  return invalid("literal_error", loc, "Input should be " + expected, value, { expected });
}

function integer(params: URLSearchParams, key: string, fallback: number) {
  const value = params.get(key);
  if (value === null) return fallback;
  const parsed = Number(value);
  if (!/^[+-]?\d+(?:\.0+)?$/.test(value.trim()) || !Number.isSafeInteger(parsed))
    invalid("int_parsing", ["query", key], "Input should be a valid integer, unable to parse string as an integer", value);
  return parsed;
}

function queryBool(params: URLSearchParams, key: string) {
  const raw = params.get(key);
  if (raw === null) return undefined;
  const val = raw.toLowerCase();
  if (["true", "1", "yes", "on", "t", "y"].includes(val)) return true;
  if (["false", "0", "no", "off", "f", "n"].includes(val)) return false;
  return invalid("bool_parsing", ["query", key], "Input should be a valid boolean, unable to interpret input", raw);
}

async function admin(request: Request, env: Env) {
  // The reader's Access session must never authorize operator endpoints.
  const audience = env.ACCESS_OPERATOR_AUD;
  if (!audience || audience === env.ACCESS_AUD) throw new ApiError(403, "Forbidden");
  if (request.method !== "GET") {
    const origin = request.headers.get("Origin");
    if ((origin !== null && origin !== new URL(request.url).origin) ||
        request.headers.get("X-Registry-Action") !== "moderate")
      throw new ApiError(403, "Forbidden");
  }
  await requireAccess(request, { ACCESS_TEAM_DOMAIN: env.ACCESS_TEAM_DOMAIN, ACCESS_AUD: audience });
}

function readResult(value: unknown) {
  if (value == null) throw new ApiError(404, "Resource not found");
  return Response.json(value);
}

function html(html: string) {
  return new Response(html, { headers: { "content-type": "text/html; charset=utf-8" } });
}

function docs(redoc: boolean) {
  return html(redoc
    ? '<!doctype html><title>A2A Registry API - ReDoc</title><redoc spec-url="/api/openapi.json"></redoc><script src="https://cdn.jsdelivr.net/npm/redoc@2/bundles/redoc.standalone.js"></script>'
    : '<!doctype html><title>A2A Registry API - Swagger UI</title><link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui.css"><div id="swagger-ui"></div><script src="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-bundle.js"></script><script>SwaggerUIBundle({url:"/api/openapi.json",dom_id:"#swagger-ui",deepLinking:true})</script>');
}

function track(env: Env, ctx: ExecutionContext, endpoint: string, id?: string) {
  if (!env.POSTHOG_API_KEY) return;
  ctx.waitUntil(fetch("https://us.posthog.com/capture/", {
    method: "POST", redirect: "error", signal: AbortSignal.timeout(5000),
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      api_key: env.POSTHOG_API_KEY, event: "api_query", distinct_id: "api_user",
      properties: { endpoint, ...(id ? { agent_id: id } : {}) },
    }),
  }).then(response => response.body?.cancel()).catch(() => {}));
}

async function api(request: Request, url: URL, env: Env, ctx: ExecutionContext): Promise<Response> {
  const { DB: db } = env;
  const { pathname, searchParams } = url;
  const method = request.method;
  // Before parsing, metering, telemetry or outbound calls. MCP POSTs are reads.
  if (env.WRITE_FENCE === "1" && (pathname === "/api" || pathname.startsWith("/api/")) &&
      !["GET", "HEAD", "OPTIONS"].includes(method)) return writesPaused();
  if (pathname === "/mcp" || pathname === "/api") return new Response(null, {
    status: 307, headers: { location: pathname + "/" + url.search },
  });
  if (pathname === "/mcp/") return mcp(request, db);
  if (pathname === "/.well-known/ai-plugin.json" && method === "GET") return Response.json(discovery.plugin);
  if (pathname === "/llms.txt" && method === "GET") return new Response(discovery.llms);
  if (!pathname.startsWith("/api/")) {
    if (!env.ASSETS) return new Response("Not Found", { status: 404 });
    if (pathname === "/agents" || pathname === "/agents/") return new Response(null, {
      status: 301, headers: { location: "/" },
    });
    if (!adminAsset(pathname)) return env.ASSETS.fetch(request);
    await requireAccess(request, env);
    const asset = await env.ASSETS.fetch(request);
    const response = new Response(asset.body, asset);
    response.headers.set("cache-control", "private, no-store");
    return response;
  }

  if (method === "GET") {
    switch (pathname) {
      case "/api/": return Response.json({ name: "A2A Registry API", version: "1.0.0",
        docs: "/docs", endpoints: { agents: "/agents", stats: "/stats" } });
      case "/api/health": return Response.json({ status: "healthy" });
      case "/api/docs": return docs(false);
      case "/api/redoc": return docs(true);
      case "/api/openapi.json": return Response.json(openapi);
      case "/api/categories": return Response.json(await categories(db));
      case "/api/stats": return Response.json(await stats(db));
      case "/api/agents": {
        const limit = Math.min(integer(searchParams, "limit", 50), 100);
        const offset = integer(searchParams, "offset", 0);
        const sort = oneOf(searchParams.get("sort") ?? "ranked", ["ranked", "created"], ["query", "sort"]);
        const category = searchParams.get("category") ?? undefined;
        if (category !== undefined && !categorySlugs.has(category)) throw new ApiError(400, "Unknown category; see GET /categories");
        if (limit < 0 || offset < 0) throw new ApiError(500, "Internal server error");
        return Response.json(await listAgents(db, {
          limit, offset, sort, category, healthy: queryBool(searchParams, "healthy"), task_verified: queryBool(searchParams, "task_verified"),
          search: searchParams.get("search") ?? undefined, skill: searchParams.get("skill") ?? undefined,
          capability: searchParams.get("capability") ?? undefined, author: searchParams.get("author") ?? undefined,
          conformance: searchParams.get("conformance") ?? undefined,
        }));
      }
      case "/api/admin/snapshot":
        await admin(request, env);
        return Response.json(await registrySnapshot(db), { headers: { "cache-control": "no-store" } });
      case "/api/admin/flags": {
        await admin(request, env);
        const rows = await db.prepare(`SELECT f.*, a.name AS agent_name FROM agent_flags f
          LEFT JOIN agents a ON a.id = f.agent_id ORDER BY f.flagged_at DESC LIMIT ? OFFSET ?`)
          .bind(integer(searchParams, "limit", 100), integer(searchParams, "offset", 0)).all();
        return Response.json({ flags: rows.results });
      }
      case "/api/admin/review": {
        await admin(request, env);
        const rows = await db.prepare(`SELECT id,name,author,well_known_uri,review_status,jev_score,jev_signals,
          jev_model,jev_card_sha256,jev_checked_at,created_at FROM agents
          WHERE hidden = 0 AND review_status IN ('unscored','pending','flagged') ORDER BY jev_score DESC NULLS LAST, created_at`)
          .all<{ jev_signals: string | null }>();
        return Response.json({ agents: rows.results.map(row => ({ ...row, jev_signals: row.jev_signals ? JSON.parse(row.jev_signals) : null })) });
      }
    }
  }
  if (method === "POST" && ["/api/agents", "/api/agents/register", "/api/agents/preview"].includes(pathname)) {
    const body = validateSubmission(await payload(request), pathname === "/api/agents");
    return pathname.endsWith("/preview") ? preview(env, request, body) : register(env, request, body, pathname.endsWith("/register"));
  }

  const adminMatch = /^\/api\/admin\/agents\/([^/]+)\/(restore|review)$/.exec(pathname);
  if (adminMatch) {
    const [, raw, action] = adminMatch;
    const id = pathUuid(raw);
    await admin(request, env);
    if (method === "POST" && action === "restore") return restoreAgent(env, id);
    if (action === "review") {
      if (method === "POST") {
        const body = await payload(request);
        return reviewAgent(db, id, oneOf(requiredString(body, "decision"), ["approve", "reject"], ["body", "decision"]),
          requiredString(body, "card_sha256"));
      }
      if (method === "GET") return readResult(await db.prepare(
        "SELECT id, review_status, jev_card_sha256 AS card_sha256, review_revision FROM agents WHERE id = ?"
      ).bind(id).first());
    }
  }
  const match = /^\/api\/agents\/([^/]+)(?:\/(health|uptime|flag|chat|recheck|notes))?$/.exec(pathname);
  if (match) {
    const [, raw, action] = match;
    const id = pathUuid(raw);
    if (method === "GET") {
      if (!action) return readResult(await getAgent(db, id));
      if (action === "health") return readResult(await health(db, id));
      if (action === "uptime") return readResult(await uptime(db, id, Math.min(integer(searchParams, "period_days", 30), 90)));
    }
    if (!action && ["PUT", "DELETE"].includes(method)) {
      await admin(request, env);
      track(env, ctx, `${method} /agents/{id}`, id);
      return changeAgent(env, id, method, await payload(request, true));
    }
    if (method === "PATCH" && action === "notes") {
      await admin(request, env);
      const body = await payload(request), notes = optionalString(body, "notes");
      checkStoredText(notes);
      const updated = await db.prepare("UPDATE agents SET maintainer_notes = ? WHERE id = ? RETURNING id").bind(notes, id).first();
      return updated ? Response.json({ message: "Maintainer notes updated", maintainer_notes: notes }) : readResult(null);
    }
    if (method === "POST") {
      if (action === "recheck") {
        track(env, ctx, "POST /agents/{id}/recheck", id);
        return checkAgent(db, request, id);
      }
      if (action === "chat") {
        const body = await payload(request);
        return chat(db, request, id, requiredString(body, "message"), optionalString(body, "context_id") ?? undefined);
      }
      if (action === "flag") {
        const body = await payload(request);
        uuid(requiredString(body, "agent_id"), "body");
        const reason = oneOf(body.reason ?? "other", ["spam", "harmful", "impersonation", "other"], ["body", "reason"]);
        track(env, ctx, "POST /agents/{id}/flag", id);
        return flagAgent(db, request, id, reason, optionalString(body, "details"));
      }
    }
  }

  if (pathname.endsWith("/") && pathname !== "/api/") {
    const candidate = pathname.slice(0, -1);
    if (Object.hasOwn(openapi.paths, candidate))
      return new Response(null, { status: 307, headers: { location: candidate + url.search } });
  }
  if (Object.hasOwn(openapi.paths, pathname) || match || adminMatch)
    throw new ApiError(405, "Method Not Allowed");
  throw new ApiError(404, "Resource not found");
}

function preflight(request: Request, origin: string) {
  const headers = new Headers({ vary: "Origin", "access-control-allow-methods": corsMethods,
    "access-control-max-age": "600", "access-control-allow-credentials": "true" });
  const requestedHeaders = request.headers.get("access-control-request-headers");
  if (requestedHeaders) headers.set("access-control-allow-headers", requestedHeaders);
  const failures = [];
  if (corsOrigins.has(origin)) headers.set("access-control-allow-origin", origin);
  else failures.push("origin");
  if (!corsMethods.split(", ").includes(request.headers.get("access-control-request-method") ?? "")) failures.push("method");
  return new Response(failures.length ? "Disallowed CORS " + failures.join(", ") : "OK",
    { status: failures.length ? 400 : 200, headers });
}

export default {
  scheduled,
  queue,
  async fetch(request: Request, env: Env, ctx: ExecutionContext) {
    const url = new URL(request.url);
    const origin = request.headers.get("origin");
    if (origin && request.method === "OPTIONS" && request.headers.has("access-control-request-method") && url.pathname.startsWith("/api/"))
      return preflight(request, origin);
    let response: Response;
    try {
      response = await api(request, url, env, ctx);
    } catch (error) {
      if (error instanceof InvalidRequest) response = Response.json({ detail: error.issues }, { status: 422 });
      else if (error instanceof ApiError) response = Response.json(error.status === 404
        ? { detail: "Resource not found", path: url.href } : { detail: error.message }, { status: error.status, headers: error.headers });
      else {
        console.error("registry request failed", error instanceof Error ? error.name : "UnknownError");
        response = Response.json({ detail: "Internal server error" }, { status: 500 });
      }
    }
    if (response.ok && url.pathname.startsWith("/api/") && request.headers.has("Cf-Access-Jwt-Assertion"))
      response.headers.set("cache-control", "no-store");
    if (origin && corsOrigins.has(origin) && url.pathname.startsWith("/api/")) {
      response = new Response(response.body, response);
      response.headers.set("access-control-allow-origin", origin);
      response.headers.set("access-control-allow-credentials", "true");
      response.headers.append("Vary", "Origin");
    }
    return response;
  },
} satisfies ExportedHandler<Env & { HEALTH_QUEUE: Queue<HealthJob> }, HealthJob>;
