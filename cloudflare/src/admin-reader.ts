import { requireAccess } from "./access";
import { queue } from "./triage";
import type { AccessConfig } from "./access";

interface ReaderEnv extends AccessConfig {
  DB: D1Database;
  TRIAGE?: D1Database;
  ASSETS?: Fetcher;
}

// The only writes are private triage updates on the separate admin binding.
export default {
  async fetch(request: Request, env: ReaderEnv, _ctx: ExecutionContext) {
    const url = new URL(request.url);
    if (url.origin !== "https://admin.a2aregistry.org") return new Response(null, { status: 403 });
    const item = /^\/api\/admin\/queue\/([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})$/.exec(url.pathname);
    if (request.method !== "GET" && !(item && request.method === "PUT")) return new Response(null, { status: 405 });
    try {
      await requireAccess(request, env);
    } catch {
      return new Response(null, { status: 403 });
    }
    let response: Response;
    if (url.pathname === "/api/admin/queue" || item) {
      if (!env.TRIAGE) return new Response(null, { status: 503 });
      response = await queue(request, env.DB, env.TRIAGE, item?.[1]);
    } else if (url.pathname === "/api/admin/flags") {
      const limit = Number(url.searchParams.get("limit") ?? 100);
      const offset = Number(url.searchParams.get("offset") ?? 0);
      if (!Number.isSafeInteger(limit) || limit < 1 || limit > 100 ||
          !Number.isSafeInteger(offset) || offset < 0) return new Response(null, { status: 422 });
      const { results } = await env.DB.prepare(
        `SELECT f.id, a.name AS agent_name, f.agent_id, f.reason, f.details, f.flagged_at, f.ip_address
         FROM agent_flags f LEFT JOIN agents a ON a.id = f.agent_id
         ORDER BY f.flagged_at DESC, f.id DESC LIMIT ? OFFSET ?`
      ).bind(limit, offset).all();
      response = Response.json({ flags: results });
    } else {
      if (!env.ASSETS) return new Response(null, { status: 503 });
      if (["/", "/admin", "/admin/"].includes(url.pathname)) url.pathname = "/";
      else if (!/^\/assets\/[\w.-]+\.(js|css)$/.test(url.pathname)) return new Response(null, { status: 404 });
      // Keep Access cookies and credentials out of the static asset request.
      response = await env.ASSETS.fetch(url.href);
    }
    const result = new Response(response.body, response);
    result.headers.set("Cache-Control", "private, no-store");
    result.headers.set("X-Robots-Tag", "noindex, nofollow");
    result.headers.set("Referrer-Policy", "no-referrer");
    result.headers.set("X-Content-Type-Options", "nosniff");
    result.headers.set("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'none'");
    return result;
  },
} satisfies ExportedHandler<ReaderEnv>;
