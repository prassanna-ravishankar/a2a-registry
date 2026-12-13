import { env } from "cloudflare:workers";
import { applyD1Migrations, createExecutionContext } from "cloudflare:test";
import { afterEach, beforeAll, beforeEach, expect, test, vi } from "vitest";
import worker from "../src";
import { agentUrl, guardedFetch } from "../src/outbound";
import questions from "../src/contracts/jev-questions.json";

const agentId = "12345678-0000-4000-9000-000000000001";
const otherId = "12345678-0000-4000-9000-000000000002";
const uri = "https://agent.example/.well-known/agent-card.json";
const endpoint = "https://api.agent.example/rpc";
const card = {
  protocolVersion: "0.3.0", preferredTransport: "JSONRPC", name: "Agent tool",
  description: "Utility search", url: endpoint, version: "1.0.0",
  capabilities: { streaming: true }, defaultInputModes: ["text/plain"], defaultOutputModes: ["text/plain"],
  skills: [{ id: "lookup", name: "Lookup", description: "Find records", tags: ["search"] }],
  provider: { organization: "Original Author" },
};

const binding = { DB: env.DB, ADMIN_API_KEY: "test-admin", JEV_API_KEY: "mock-jev" };
const ctx = createExecutionContext();
const admin = { "X-Admin-Key": "test-admin" };

function request(path: string, method = "GET", body?: unknown, headers = {}) {
  return worker.fetch(new Request("https://registry.example" + path, {
    method, body: body === undefined ? undefined : JSON.stringify(body),
    headers: { ...(body === undefined ? {} : { "content-type": "application/json" }), ...headers },
  }), binding, ctx);
}

async function seed(id = agentId, cardUri = uri, url = endpoint, reviewStatus: string | null = null) {
  await env.DB.prepare(`INSERT INTO agents (id, protocol_version, name, description, author, well_known_uri, url, version,
    capabilities, default_input_modes, default_output_modes, skills, conformance, updated_at, review_status, category)
    VALUES (?, '0.3.0', 'Agent tool', 'Utility search', 'Original Author', ?, ?, '1.0.0',
    ?, '["text/plain"]', '["text/plain"]', ?, 1, '2000-01-01T12:00:00.000000Z', ?, 'developer-tools')`)
    .bind(id, cardUri, url, JSON.stringify(card.capabilities), JSON.stringify(card.skills), reviewStatus).run();
}

function mockOutbound(opts: { score?: number; cardUrl?: string; downgrade?: boolean; failJev?: boolean } = {}) {
  return vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    const req = new Request(input, init);
    if (req.url === uri) return Response.json({ ...card, url: opts.cardUrl ?? endpoint });
    if (req.url === endpoint && opts.downgrade)
      return new Response(null, { status: 307, headers: { location: "http://api.agent.example/insecure" } });
    if (req.url === endpoint) {
      const rpc = await req.json() as { id: string; method: string };
      expect(req.method).toBe("POST");
      expect(rpc.method).toBe("message/send");
      return Response.json({ jsonrpc: "2.0", id: rpc.id, result: {
        kind: "message", role: "agent", messageId: "message-1", parts: [{ kind: "text", text: "Agent answer" }],
      } });
    }
    if (req.url === "https://api.typesafe.ai/v1/systemone") {
      if (opts.failJev) return Response.json({}, { status: 500 });
      const body = await req.json() as { model: string };
      expect(body.model).toBe("jev-1.13.0");
      return Response.json({ model: body.model, answers: Object.fromEntries(Object.keys(questions).map(name => [
        name, name === "category" ? { probabilities: { "developer-tools": 0.9, productivity: 0.1 } }
          : { noul: opts.score ?? 0.01 },
      ])) });
    }
    throw new Error("Unexpected network request");
  });
}

beforeAll(async () => {
  await applyD1Migrations(env.DB, env.TEST_MIGRATIONS);
});

beforeEach(async () => {
  await env.DB.batch(["DELETE FROM agents", "DELETE FROM rate_limit_counters"].map(sql => env.DB.prepare(sql)));
});

afterEach(() => vi.restoreAllMocks());

test("keeps limit=200 compatible and excludes held rows from filters and categories", async () => {
  await seed();
  await seed(otherId, "https://other.example/agent-card.json", "https://other.example/", "pending");
  await env.DB.prepare("INSERT INTO health_checks(agent_id,status_code,success,response_time_ms) VALUES (?,200,1,14)").bind(agentId).run();
  const response = await request("/api/agents?limit=200&sort=created&search=search&skill=search&capability=streaming&healthy=true&author=original&category=developer-tools");
  expect(response.status).toBe(200);
  const page = await response.json();
  expect(page).toMatchObject({ limit: 100, total: 1, offset: 0, sort: "created",
    agents: [{ id: agentId, is_healthy: true, uptime_percentage: 100, avg_response_time_ms: 14, transport: "https" }] });
  expect(await (await request("/api/categories")).json()).toContainEqual(expect.objectContaining({
    slug: "developer-tools", agent_count: 1,
  }));
  const history = await (await request(`/api/agents/${agentId}/uptime?period_days=365`)).json();
  expect(history).toMatchObject({ period_days: 90, total_checks: 1, history: [{ success: true }] });
});

test("updates the D1 timestamp, keeps notes protected, and records approval atomically", async () => {
  await seed(agentId, uri, endpoint, "pending");
  await env.DB.prepare("UPDATE agents SET jev_card_sha256 = 'fingerprint', updated_at = '2001-01-01T12:00:00.000000Z' WHERE id = ?").bind(agentId).run();
  const review = `/api/admin/agents/${agentId}/review`;
  expect((await request(review)).status).toBe(403);
  expect((await request(review, "POST", { decision: "approve", card_sha256: "stale" }, admin)).status).toBe(409);
  const response = await request(review, "POST", { decision: "approve", card_sha256: "fingerprint" }, admin);
  expect(response.status).toBe(200);
  const row = await env.DB.prepare("SELECT updated_at, review_revision FROM agents WHERE id = ?").bind(agentId).first();
  expect(row).toMatchObject({ updated_at: expect.stringMatching(/^20[2-9]\d-/), review_revision: 1 });
  expect(await env.DB.prepare("SELECT action, previous_status, card_sha256 FROM admin_actions").first()).toEqual({
    action: "approve", previous_status: "pending", card_sha256: "fingerprint",
  });
  expect((await request(`/api/agents/${agentId}/notes`, "PATCH", { notes: "new" })).status).toBe(403);
});

test("registers the fetched record, then refreshes an unchanged listing without charging for Jev again", async () => {
  const outbound = mockOutbound();
  const post = () => request("/api/agents/register", "POST", { wellKnownURI: uri, author: "Claimed Author" });
  const first = await post();
  expect(first.status, await first.clone().text()).toBe(201);
  expect(await first.json()).toMatchObject({ author: "Original Author", task_conformance: { passed: true } });
  const second = await post();
  expect(second.status, await second.clone().text()).toBe(200);
  expect(outbound.mock.calls.filter(([url]) => url === "https://api.typesafe.ai/v1/systemone")).toHaveLength(1);
});

test.each([{ score: 0.9 }, { failJev: true }])("holds cards when moderation flags or cannot classify them (%j)", async options => {
  mockOutbound(options);
  const response = await request("/api/agents/register", "POST", { wellKnownURI: uri });
  expect(response.status, await response.clone().text()).toBe(202);
  const agent = await response.json() as { id: string; status: string };
  expect(agent.status).toBe("under_review");
  expect((await request("/api/agents/" + agent.id)).status).toBe(404);
});

test("relays HTTPS chat replies and records successful contact", async () => {
  await seed();
  mockOutbound();
  const response = await request(`/api/agents/${agentId}/chat`, "POST", { message: "test", context_id: "continued" });
  expect(response.status, await response.clone().text()).toBe(200);
  expect(await response.json()).toEqual({ response: "Agent answer", context_id: "continued" });
  expect(await env.DB.prepare("SELECT last_chat_success_at FROM agents WHERE id = ?").bind(agentId).first("last_chat_success_at"))
    .toBeTruthy();
});

test.each([{ cardUrl: "http://api.agent.example/rpc" }, { downgrade: true }])(
  "rejects HTTPS downgrade before sending any HTTP request (%j)", async options => {
    await seed();
    const outbound = mockOutbound(options);
    const response = await request(`/api/agents/${agentId}/chat`, "POST", { message: "hello" });
    expect(response.status).toBe(400);
    expect(outbound.mock.calls.every(([input]) => String(input).startsWith("https://"))).toBe(true);
  },
);

test("records a valid flag and rate limits further requests across Worker requests", async () => {
  await seed();
  for (let i = 0; i < 5; i++) {
    const response = await request(`/api/agents/${agentId}/flag`, "POST", { agent_id: agentId, reason: "spam" });
    expect(response.status).toBe(201);
  }
  const response = await request(`/api/agents/${agentId}/flag`, "POST", { agent_id: agentId, reason: "spam" });
  expect(response.status).toBe(429);
  expect(Number(response.headers.get("retry-after"))).toBeGreaterThan(0);
  expect(await env.DB.prepare("SELECT flag_count FROM agents WHERE id = ?").bind(agentId).first("flag_count")).toBe(5);
});

test("MCP tools read D1 and retain the untrusted metadata label", async () => {
  await seed();
  const response = await request("/mcp/", "POST", { jsonrpc: "2.0", id: 1, method: "tools/call",
    params: { name: "get_agent", arguments: { agent_id: agentId } } }, { accept: "application/json, text/event-stream" });
  expect(response.status).toBe(200);
  expect(response.headers.get("content-type")).toBe("text/event-stream");
  const data = (await response.text()).split("\n").find(line => line.startsWith("data: "))!;
  expect(JSON.parse(data.slice(6)).result.structuredContent).toMatchObject({
    id: agentId, _meta: { content_trust: "untrusted_third_party" },
  });
});

test("a capped agent snapshot reads history and keeps the response private", async () => {
  await seed();
  await env.DB.prepare("INSERT INTO health_checks(agent_id,status_code,success,response_time_ms) VALUES (?,200,1,24)").bind(agentId).run();
  const response = await request("/api/admin/snapshot", "GET", undefined, admin);
  expect(response.status, await response.clone().text()).toBe(200);
  expect(response.headers.get("cache-control")).toBe("no-store");
  expect(await response.json()).toMatchObject({
    total: 1, agents: [{ id: agentId }], uptime: {
      [agentId]: { period_days: 30, total_checks: 1, history: [{ success: true }] },
    },
  });
});

test("refuses a plain-HTTP listing before looking up its card or sending a message", async () => {
  await seed(agentId, uri.replace("https:", "http:"), endpoint);
  const outbound = mockOutbound();
  const response = await request("/api/agents/" + agentId + "/chat", "POST", { message: "hello" });
  expect(response.status).toBe(400);
  expect(outbound).not.toHaveBeenCalled();
});

test("records a restore and its successful health observation together", async () => {
  await seed();
  await env.DB.prepare("UPDATE agents SET hidden = 1 WHERE id = ?").bind(agentId).run();
  mockOutbound();
  const response = await request("/api/admin/agents/" + agentId + "/restore", "POST", undefined, admin);
  expect(response.status, await response.clone().text()).toBe(200);
  expect(await response.json()).toEqual({ id: agentId, hidden: false, public: true });
  expect(await env.DB.prepare("SELECT source, status_code, success FROM health_checks WHERE agent_id = ?").bind(agentId).first())
    .toEqual({ source: "admin", status_code: 200, success: 1 });
});

test("repeated writes advance the watermark even within one SQLite millisecond", async () => {
  await seed();
  const update = env.DB.prepare("UPDATE agents SET flag_count = flag_count + 1 WHERE id = ?").bind(agentId);
  const read = env.DB.prepare("SELECT updated_at FROM agents WHERE id = ?").bind(agentId);
  const [, first, , second] = await env.DB.batch<{ updated_at: string }>([update, read, update, read]);
  expect(second.results[0].updated_at > first.results[0].updated_at).toBe(true);
});

test.each(["https://127.0.0.1/card", "https://[::ffff:127.0.0.1]/card", "https://admin.a2aregistry.org/card"])(
  "rejects nonpublic or registry-owned targets before fetch (%s)", async url => {
    const outbound = vi.spyOn(globalThis, "fetch");
    expect(() => agentUrl(url, true)).toThrow(/not publicly reachable/);
    await expect(guardedFetch(AbortSignal.timeout(5000), true)(url)).rejects.toThrow(/not publicly reachable/);
    expect(outbound).not.toHaveBeenCalled();
  },
);

test.each(["https://127.0.0.1/card", "http://agent.example/next"])(
  "does not follow a blocked or insecure card redirect (%s)", async location => {
    const outbound = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(null, { status: 302, headers: { location } }),
    );
    await expect(guardedFetch(AbortSignal.timeout(5000), true)(uri)).rejects.toThrow();
    expect(outbound).toHaveBeenCalledTimes(1);
  },
);

test("returns 422 for malformed percent encoding in agent IDs", async () => {
  for (const endpoint of ["/api/agents/%ZZ", "/api/admin/agents/%C0/review"]) {
    const result = await request(endpoint, "GET", undefined, admin);
    expect(result.status).toBe(422);
    expect(await result.json()).toMatchObject({ detail: [{ type: "uuid_parsing", loc: ["path", "agent_id"] }] });
  }
});

test("requires admin authentication for refresh, retire, restore, and snapshot", async () => {
  await seed();
  for (const [method, path] of [
    ["PUT", "/api/agents/" + agentId], ["DELETE", "/api/agents/" + agentId],
    ["POST", "/api/admin/agents/" + agentId + "/restore"], ["GET", "/api/admin/snapshot"],
  ]) expect((await request(path, method)).status).toBe(403);
});

test.each(["hidden", "held"])("excludes %s records and their health history from public reads", async kind => {
  await seed(agentId, uri, endpoint, kind === "held" ? "pending" : null);
  if (kind === "hidden") await env.DB.prepare("UPDATE agents SET hidden = 1 WHERE id = ?").bind(agentId).run();
  await env.DB.prepare("INSERT INTO health_checks(agent_id,status_code,success,response_time_ms) VALUES (?,200,1,25)").bind(agentId).run();
  for (const suffix of ["", "/health", "/uptime"])
    expect((await request("/api/agents/" + agentId + suffix)).status).toBe(404);
  const result = await request("/mcp/", "POST", { jsonrpc: "2.0", id: 2, method: "tools/call",
    params: { name: "get_agent", arguments: { agent_id: agentId } } }, { accept: "application/json, text/event-stream" });
  expect((await result.text()).split("\n").find(line => line.startsWith("data: ")))
    .toContain('"structuredContent":{"result":null}');
});

test("uses the same LIKE escape for name, description, and tags inside skills", async () => {
  await seed();
  const skills = [{ id: "token", name: "literal_name", description: "literal%description", tags: ["literal\\tag"] }];
  await env.DB.prepare("UPDATE agents SET skills = ? WHERE id = ?").bind(JSON.stringify(skills), agentId).run();
  for (const search of ["literal\\_name", "literal\\%description", "literal\\\\tag"]) {
    const response = await request("/api/agents?search=" + encodeURIComponent(search));
    expect(response.status).toBe(200);
    expect(await response.json()).toMatchObject({ total: 1 });
  }
});

test("matches exact Unicode names and documents SQLite's ASCII case folding", async () => {
  await seed();
  await env.DB.prepare("UPDATE agents SET name = ?, author = ? WHERE id = ?").bind("ÄB", "Équipe", agentId).run();
  for (const [query, total] of [["search=ÄB", 1], ["search=äb", 0], ["author=Équipe", 1], ["author=équipe", 0]] as const) {
    const response = await request("/api/agents?" + encodeURI(query));
    expect(response.status).toBe(200);
    expect(await response.json()).toMatchObject({ total });
  }
});
