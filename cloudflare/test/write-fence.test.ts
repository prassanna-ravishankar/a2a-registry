import { applyD1Migrations, createExecutionContext, createMessageBatch, createScheduledController, getQueueResult } from "cloudflare:test";
import { env } from "cloudflare:workers";
import { beforeAll, expect, test, vi } from "vitest";
import worker from "../src";
import hello from "../src/hello-world";
import type { HealthJob } from "../src/health-worker";

const id = "12345678-0000-4000-9000-000000000001";
const origin = "https://a2aregistry.org";
const fenced = { DB: env.DB, WRITE_FENCE: "1" };

beforeAll(() => applyD1Migrations(env.DB, env.TEST_MIGRATIONS));

function expectPaused(response: Response) {
  expect(response.status).toBe(503);
  expect(response.headers.get("retry-after")).toBe("60");
  expect(response.headers.get("cache-control")).toBe("no-store");
}

test("all registry mutations stop before validation, D1 or outbound work", async () => {
  const unexpected = vi.fn(() => { throw new Error("unexpected access"); });
  const network = vi.spyOn(globalThis, "fetch").mockImplementation(unexpected);
  const binding = { ...fenced, DB: { prepare: unexpected, batch: unexpected } as unknown as D1Database, POSTHOG_API_KEY: "test" };
  try {
    for (const [method, path] of [
      ["POST", "/api/agents"], ["POST", "/api/agents/register"], ["POST", "/api/agents/preview"],
      ["POST", "/api/agents/" + id + "/chat"], ["POST", "/api/agents/" + id + "/recheck"],
      ["POST", "/api/agents/" + id + "/flag"], ["PATCH", "/api/agents/" + id + "/notes"],
      ["PUT", "/api/agents/" + id], ["DELETE", "/api/agents/" + id],
      ["POST", "/api/admin/agents/" + id + "/review"], ["POST", "/api/admin/agents/" + id + "/restore"],
    ]) {
      const request = new Request(origin + path, { method, headers: { Origin: origin }, body: "invalid" });
      const response = await worker.fetch(request, binding, createExecutionContext());
      expectPaused(response);
      expect(response.headers.get("access-control-allow-origin")).toBe(origin);
    }
    expect(unexpected).not.toHaveBeenCalled();
  } finally {
    network.mockRestore();
  }
});

test("read-only API, discovery, preflight and MCP tools remain usable", async () => {
  const call = (path: string, init?: RequestInit) =>
    worker.fetch(new Request(origin + path, init), fenced, createExecutionContext());
  expect((await call("/api/agents")).status).toBe(200);
  expect((await call("/.well-known/ai-plugin.json")).status).toBe(200);
  expect((await call("/api/agents", { method: "OPTIONS", headers: {
    origin, "access-control-request-method": "POST",
  } })).status).toBe(200);
  const rpc = {
    method: "POST", headers: { "content-type": "application/json", accept: "application/json, text/event-stream" },
    body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "tools/call", params: { name: "get_agent", arguments: { agent_id: id } } }),
  };
  expect((await call("/mcp", rpc)).status).toBe(307);
  const result = await call("/mcp/", rpc);
  expect(result.status).toBe(200);
  expect(await result.text()).toContain('"structuredContent":{"result":null}');
});

test("a fenced demo still serves its card and health", async () => {
  const demo = { AGENT_URL: "https://hello.a2aregistry.org", WRITE_FENCE: "1" };
  const call = (path: string, method = "GET") => hello.fetch(new Request(demo.AGENT_URL + path, { method }), demo);
  expect((await call("/health")).status).toBe(200);
  expect((await call("/.well-known/agent-card.json")).status).toBe(200);
  expectPaused(await call("/", "POST"));
});

test("cron stops producing and in-transit jobs retry without writes or acknowledgements", async () => {
  const unexpected = vi.fn(() => { throw new Error("unexpected access"); });
  const binding = { ...fenced, DB: { prepare: unexpected, batch: unexpected } as unknown as D1Database,
    HEALTH_QUEUE: { sendBatch: unexpected } as unknown as Queue<HealthJob> };
  for (const cron of ["15 0 * * *", "*/30 * * * *"]) {
    await worker.scheduled(createScheduledController({ cron }), binding);
  }
  const scheduledTime = Date.now();
  const kinds: HealthJob["kind"][] = ["cards", "tasks", "maintenance"];
  const batch = createMessageBatch("local-health", kinds.map(kind => ({
    id: crypto.randomUUID(), timestamp: scheduledTime, attempts: 1, body: { kind, ids: [id], scheduledTime },
  })));
  const retry = vi.spyOn(batch, "retryAll");
  await worker.queue(batch, binding);
  expect(retry).toHaveBeenCalledWith({ delaySeconds: 300 });
  expect(await getQueueResult(batch, createExecutionContext())).toMatchObject({
    ackAll: false, explicitAcks: [], retryBatch: { retry: true },
  });
  expect(unexpected).not.toHaveBeenCalled();
});
