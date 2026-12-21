import registry from "./index";
import { visible } from "./registry";
import type { Env } from "./writes";

// The service identity has a separate Access audience from the human reader.
// Keep public endpoints, including submission and chat, off this origin.
export default {
  async fetch(request: Request, env: Env, ctx: ExecutionContext) {
    const url = new URL(request.url);
    const path = url.pathname;
    const match = /^\/ops\/api\/(admin\/)?agents\/([a-f0-9-]{36})(?:\/(review|restore|notes))?$/i.exec(path);
    const [, admin, , action] = match ?? [];
    const key = [admin ?? "", action ?? "", request.method].join(":");
    if (url.origin !== "https://admin.a2aregistry.org" || !match ||
        !["admin/:review:GET", "admin/:review:POST", "admin/:restore:POST",
          "::PUT", "::DELETE", ":notes:PATCH"].includes(key)) {
      return new Response(null, { status: 404 });
    }
    if (!env.ACCESS_AUD || !env.ACCESS_OPERATOR_AUD || env.ACCESS_AUD === env.ACCESS_OPERATOR_AUD ||
        !request.headers.get("Cf-Access-Jwt-Assertion")) return new Response(null, { status: 403 });
    url.pathname = path.slice(4);
    // index verifies the signed assertion before accessing storage.
    const response = await registry.fetch(new Request(url, request), { ...env, WRITE_FENCE: env.WRITE_FENCE === "0" ? "0" : "1" }, ctx);
    if (request.method === "GET" || !response.ok || response.status === 204) return response;
    const listed = await env.DB.prepare(`SELECT 1 FROM agents WHERE id = ? AND ${visible}`).bind(match[2].toLowerCase()).first();
    const result = await response.json<Record<string, unknown>>();
    return Response.json({ ...result, public: Boolean(listed) }, {
      status: response.status, headers: { "cache-control": "no-store" },
    });
  },
} satisfies ExportedHandler<Env>;
