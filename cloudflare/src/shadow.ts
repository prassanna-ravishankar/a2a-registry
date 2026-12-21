import registry from "./index";

// Private service binding only. Do not expose scheduled handlers, queues,
// administration, telemetry or any path that contacts third-party agents.
export default {
  async fetch(request: Request, env: { DB: D1Database }, ctx: ExecutionContext) {
    const { pathname } = new URL(request.url);
    const mcp = pathname === "/mcp/" || pathname === "/mcp";
    if (pathname.startsWith("/api/admin/")) return Response.json({ detail: "Forbidden" }, { status: 403 });
    if (request.method !== "GET" && request.method !== "OPTIONS" && !(mcp && request.method === "POST"))
      return new Response(null, { status: 405 });
    return registry.fetch(request, { DB: env.DB }, ctx);
  },
} satisfies ExportedHandler<{ DB: D1Database }>;
