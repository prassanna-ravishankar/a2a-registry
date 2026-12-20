import { requireAccess } from "./access";
import registry from "./index";
import type { Env } from "./writes";

// Dedicated migration reader. Never dispatch writes, scheduled work or public API traffic.
export default {
  async fetch(request: Request, env: Env, ctx: ExecutionContext) {
    const url = new URL(request.url);
    if (url.origin !== "https://admin.a2aregistry.org") return new Response(null, { status: 403 });
    if (request.method !== "GET") return new Response(null, { status: 405 });
    let response: Response;
    if (url.pathname === "/api/admin/flags") {
      // The registry verifies both the signed Access assertion and the admin key.
      response = await registry.fetch(request, env, ctx);
    } else {
      try {
        await requireAccess(request, env);
      } catch {
        return new Response(null, { status: 403 });
      }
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
} satisfies ExportedHandler<Env>;
