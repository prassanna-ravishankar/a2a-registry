import { exportJWK, generateKeyPair, SignJWT } from "jose";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";
import { env } from "cloudflare:workers";
import { applyD1Migrations, createExecutionContext, createMessageBatch, createScheduledController } from "cloudflare:test";
import { afterEach, beforeAll, beforeEach, expect, test, vi } from "vitest";
import { jevLimits, meter } from "../src/limits";
import worker from "../src";
import { cardRecord } from "../src/writes";
import type { HealthJob } from "../src/health-worker";
import { uptime, uptimeSummaries } from "../src/registry";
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

const access = { ACCESS_TEAM_DOMAIN: "https://test.cloudflareaccess.com", ACCESS_AUD: "registry-admin" };
const binding = { DB: env.DB, ACCESS_OPERATOR_AUD: "operators", JEV_API_KEY: "mock-jev", ...access };
const ctx = createExecutionContext();
const viewer = { "Cf-Access-Jwt-Assertion": "" };
const admin = { "X-Registry-Action": "moderate", "Cf-Access-Jwt-Assertion": "" };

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
  const { publicKey, privateKey } = await generateKeyPair("RS256");
  const key = { ...await exportJWK(publicKey), kid: "local" };
  admin["Cf-Access-Jwt-Assertion"] = await new SignJWT({})
    .setProtectedHeader({ alg: "RS256", kid: key.kid }).setIssuer(access.ACCESS_TEAM_DOMAIN)
    .setAudience(binding.ACCESS_OPERATOR_AUD).setExpirationTime("10m").sign(privateKey);
  viewer["Cf-Access-Jwt-Assertion"] = await new SignJWT({})
    .setProtectedHeader({ alg: "RS256", kid: key.kid }).setIssuer(access.ACCESS_TEAM_DOMAIN)
    .setAudience(access.ACCESS_AUD).setExpirationTime("10m").sign(privateKey);
  const certs = vi.spyOn(globalThis, "fetch").mockResolvedValue(Response.json({ keys: [key] }));
  try {
    expect((await request("/api/admin/flags", "GET", undefined, admin)).status).toBe(200);
    expect(String(certs.mock.calls[0][0])).toBe(access.ACCESS_TEAM_DOMAIN + "/cdn-cgi/access/certs");
  } finally {
    certs.mockRestore();
  }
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

test("checks stored card text including JSONB keys without rejecting literal escapes or unused extensions", () => {
  for (const patch of [
    { description: "embedded\0zero" },
    { skills: [{ ...card.skills[0], tags: ["tag\0"] }] },
    { securitySchemes: { "bad\0key": {} } },
    { security: [{ oauth: ["\uD800"] }] },
  ]) {
    expect(() => cardRecord({ ...card, ...patch }, uri, "")).toThrow("Stored text");
  }
  const description = "🌐 literal \\u0000";
  expect(cardRecord({ ...card, description, unused: "\0" }, uri, "")).toMatchObject({ description });
});

test("rejects embedded NUL in flag details and operator notes before any registry update", async () => {
  await seed();
  const path = `/api/agents/${agentId}`;
  const report = (details: string) => request(path + "/flag", "POST", { agent_id: agentId, details });
  const note = (notes: string) => request(path + "/notes", "PATCH", { notes }, admin);
  expect((await report("bad\0text")).status).toBe(400);
  expect((await note("bad\0text")).status).toBe(400);
  expect(await env.DB.prepare("SELECT flag_count, maintainer_notes FROM agents").first())
    .toEqual({ flag_count: 0, maintainer_notes: null });
  expect(await env.DB.prepare("SELECT count(*) n FROM agent_flags").first()).toEqual({ n: 0 });
  const literal = "🌐 \\u0000";
  expect((await report(literal)).status).toBe(201);
  expect((await note(literal)).status).toBe(200);
  expect(await env.DB.prepare("SELECT details FROM agent_flags").first("details")).toBe(literal);
  expect(await env.DB.prepare("SELECT maintainer_notes FROM agents").first("maintainer_notes")).toBe(literal);
});

test("card metadata fits PostgreSQL rollback columns by Unicode character count", () => {
  const name = "🌐".repeat(255), author = "🌱".repeat(255);
  const protocolVersion = "1".repeat(20), version = "2".repeat(50);
  const boundary = { ...card, name, provider: { organization: author }, protocolVersion, version };
  expect(cardRecord(boundary, uri, "")).toMatchObject({ name, author, protocolVersion, version });
  for (const [field, value] of Object.entries({ name, protocolVersion, version })) {
    expect(() => cardRecord({ ...boundary, [field]: value + "x" }, uri, "")).toThrow(field);
  }
  expect(() => cardRecord({ ...card, provider: { organization: author + "x" } }, uri, "")).toThrow("author");
  expect(() => cardRecord({ ...card, provider: null }, uri, author + "x")).toThrow("author");
});

test("oversized fetched metadata cannot enter the registry through registration or scheduled refresh", async () => {
  const outbound = vi.spyOn(globalThis, "fetch").mockImplementation(async () =>
    Response.json({ ...card, name: "x".repeat(256) }));
  const response = await request("/api/agents/register", "POST", { wellKnownURI: uri });
  expect(response.status).toBe(400);
  expect(await response.json()).toMatchObject({ detail: expect.stringContaining("255") });
  expect(await env.DB.prepare("SELECT count(*) n FROM agents").first()).toEqual({ n: 0 });
  await seed();
  await deliver({ kind: "cards", ids: [agentId], scheduledTime: Date.now() - 1000 }, binding);
  expect(await env.DB.prepare("SELECT name,review_revision FROM agents").first())
    .toEqual({ name: card.name, review_revision: 0 });
  expect(await env.DB.prepare("SELECT count(*) n FROM health_checks").first()).toEqual({ n: 1 });
  expect(outbound).toHaveBeenCalledTimes(2);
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
    const headers = i % 2 ? { "CF-Connecting-IP": "malformed" } : {};
    const response = await request(`/api/agents/${agentId}/flag`, "POST", { agent_id: agentId, reason: "spam" }, headers);
    expect(response.status).toBe(201);
  }
  const response = await request(`/api/agents/${agentId}/flag`, "POST", { agent_id: agentId, reason: "spam" });
  expect(response.status).toBe(429);
  expect(Number(response.headers.get("retry-after"))).toBeGreaterThan(0);
  expect(await env.DB.prepare("SELECT flag_count FROM agents WHERE id = ?").bind(agentId).first("flag_count")).toBe(5);
  expect(await env.DB.prepare("SELECT count(*) n FROM agent_flags WHERE ip_address IS NULL").first()).toEqual({ n: 5 });
  expect(await env.DB.prepare("SELECT scope,used FROM rate_limit_counters").first()).toEqual({ scope: "flag:unknown", used: 5 });
});

test("Jev preserves 200 submission units after 2000 background checks per UTC day", async () => {
  const reserve = (units: number, client?: string) => meter(env.DB, jevLimits(client), units);
  const started = Date.now();
  const clock = vi.spyOn(Date, "now");
  try {
    const midnight = Math.floor(started / 86_400_000) * 86_400_000;
    clock.mockReturnValue(midnight);
    await reserve(1000);
    await reserve(1000);
    await expect(reserve(1)).rejects.toMatchObject({ status: 429 });
    for (let hour = 0; hour < 4; hour++) {
      clock.mockReturnValue(midnight + hour * 3_600_000);
      await reserve(50, "client-" + hour);
    }
    await expect(reserve(1, "other")).rejects.toMatchObject({ status: 429 });
    expect(await env.DB.prepare("SELECT used FROM rate_limit_counters WHERE scope = 'jev'").first("used")).toBe(2200);
    clock.mockReturnValue(midnight + 86_400_000);
    await reserve(1);
    await reserve(1, "other");
  } finally {
    clock.mockRestore();
  }
});

test("reported addresses and metering keep the same IPv4 and IPv6 normalization", async () => {
  await seed();
  for (const address of ["192.0.2.1", "::ffff:192.0.2.1", "2001:db8::1234", "2001:db8::5678"]) {
    const response = await request(`/api/agents/${agentId}/flag`, "POST", { agent_id: agentId },
      { "CF-Connecting-IP": address });
    expect(response.status).toBe(201);
  }
  expect(await env.DB.prepare("SELECT ip_address FROM agent_flags ORDER BY id").raw()).toEqual([
    ["192.0.2.1"], ["192.0.2.1"], ["2001:db8::/64"], ["2001:db8::/64"],
  ]);
  expect(await env.DB.prepare("SELECT scope,used FROM rate_limit_counters ORDER BY scope").raw()).toEqual([
    ["flag:192.0.2.1", 2], ["flag:2001:db8::/64", 2],
  ]);
});

test("MCP tools read D1 and retain the untrusted metadata label", async () => {
  await seed();
  const client = new Client({ name: "registry-test", version: "1.0.0" }, {});
  const transport = new StreamableHTTPClientTransport(new URL("https://registry.example/mcp/"), {
    fetch: (input, init) => worker.fetch(new Request(input, init), binding, ctx),
  });
  try {
    await client.connect(transport);
    await client.listTools();
    const result = await client.callTool({ name: "get_agent", arguments: { agent_id: agentId } });
    expect(result.structuredContent).toMatchObject({
      result: { id: agentId, _meta: { content_trust: "untrusted_third_party" } },
    });
  } finally {
    await client.close();
  }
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

test.each(["https://127.0.0.1/card", "https://[::ffff:127.0.0.1]/card", "https://a2aregistry.org/card", "https://www.a2aregistry.org/card"])(
  "rejects nonpublic or registry-owned targets before fetch (%s)", async url => {
    const outbound = vi.spyOn(globalThis, "fetch");
    expect(() => agentUrl(url, true, true)).toThrow(/not publicly reachable/);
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

test("allows the hello agent subdomain for cards and messaging", async () => {
  const hello = "https://hello.a2aregistry.org";
  const helloCard = hello + "/.well-known/agent-card.json";
  const helloEndpoint = hello + "/rpc";
  await seed(agentId, helloCard, helloEndpoint);
  const outbound = vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    const req = new Request(input, init);
    if (req.url === helloCard) return Response.json({ ...card, url: helloEndpoint });
    expect(req.url).toBe(helloEndpoint);
    const rpc = await req.json() as { id: number };
    return Response.json({ jsonrpc: "2.0", id: rpc.id, result: {
      kind: "message", role: "agent", messageId: "hello", parts: [{ kind: "text", text: "hello" }],
    } });
  });
  expect((await request("/api/agents/" + agentId + "/chat", "POST", { message: "test" })).status).toBe(200);
  expect((await request("/api/agents/" + agentId + "/recheck", "POST")).status).toBe(200);
  expect(outbound).toHaveBeenCalledTimes(4);
});

test.each([
  [{ wellKnownURI: "relative" }, "url_parsing", "wellKnownURI"],
  [{ wellKnownURI: "ftp://example.com/agent.json" }, "url_scheme", "wellKnownURI"],
  [{ wellKnownURI: "https://example.com/" + "a".repeat(2083) }, "url_too_long", "wellKnownURI"],
  [{ wellKnownURI: uri, author: 4 }, "string_type", "author"],
  [{ wellKnownURI: uri, author: "a".repeat(301) }, "string_too_long", "author"],
] as const)("validates registration body before metering (%j)", async (body, type, field) => {
  const outbound = vi.spyOn(globalThis, "fetch");
  for (const path of ["/api/agents/register", "/api/agents/preview"]) {
    const result = await request(path, "POST", body);
    expect(result.status).toBe(422);
    expect(await result.json()).toMatchObject({ detail: [{ type, loc: ["body", field], input: body[field] }] });
  }
  expect(await env.DB.prepare("SELECT count(*) AS n FROM rate_limit_counters").first("n")).toBe(0);
  expect(outbound).not.toHaveBeenCalled();
});

test("checks types and nested array members of a full submission before metering", async () => {
  const outbound = vi.spyOn(globalThis, "fetch");
  const result = await request("/api/agents", "POST", { ...card, wellKnownURI: uri, author: "Fixture",
    name: 42, capabilities: [], defaultInputModes: [false], skills: [null] });
  expect(result.status).toBe(422);
  expect(await result.json()).toMatchObject({ detail: [
    { type: "string_type", loc: ["body", "name"] },
    { type: "model_type", loc: ["body", "capabilities"] },
    { type: "string_type", loc: ["body", "defaultInputModes", 0] },
    { type: "model_type", loc: ["body", "skills", 0] },
  ] });
  expect(await env.DB.prepare("SELECT count(*) AS n FROM rate_limit_counters").first("n")).toBe(0);
  expect(outbound).not.toHaveBeenCalled();
});

test.each([307, 308])("only replays same-origin HTTPS probe POSTs on %i", async status => {
  const sent: Array<{ url: string; body: string }> = [];
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    const req = new Request(input, init);
    sent.push({ url: req.url, body: await req.text() });
    return req.url === endpoint ? new Response(null, { status, headers: { location: "/moved" } }) : Response.json({});
  });
  const signal = AbortSignal.timeout(5000);
  const init = { method: "POST", body: "probe" };
  expect((await guardedFetch(signal, true, "probe")(endpoint, init)).status).toBe(200);
  expect(sent).toEqual([
    { url: endpoint, body: "probe" }, { url: "https://api.agent.example/moved", body: "probe" },
  ]);
  await expect(guardedFetch(signal, true, "chat")(endpoint, init)).rejects.toThrow(/redirected/);
  expect(sent).toHaveLength(3);
});

test.each([[302, "/moved"], [307, "https://elsewhere.example/moved"], [308, "http://api.agent.example/moved"]] as const)(
  "refuses other probe POST redirects before replay (%i, %s)", async (status, location) => {
    const network = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(null, { status, headers: { location } }));
    await expect(guardedFetch(AbortSignal.timeout(5000), true, "probe")(endpoint, { method: "POST", body: "probe" })).rejects.toThrow();
    expect(network).toHaveBeenCalledTimes(1);
  },
);

test.each([["1016", "DNS"], ["1002", "BLOCKED"]])("classifies the documented Cloudflare diagnostic %s as %s", async (code, category) => {
  await seed();
  vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(null, { status: 530,
    headers: { "cf-error-type": code, "cf-error-origin": "cloudflare" } }));
  const result = await request("/api/agents/" + agentId + "/recheck", "POST");
  expect(result.status).toBe(200);
  expect(await result.json()).toMatchObject({ task_conformance: { category, passed: false } });
});

test("classifies the local workerd DNS exception without exposing its raw message", async () => {
  await seed();
  const message = "Network connection failed: failed to lookup address information: nodename nor servname provided, or not known";
  vi.spyOn(globalThis, "fetch").mockRejectedValue(new Error(message));
  const result = await request("/api/agents/" + agentId + "/recheck", "POST");
  expect(result.status).toBe(200);
  expect(await result.json()).toMatchObject({ task_conformance: { category: "DNS", passed: false } });
});

test("combines daily uptime with a strict partial day and tracks late corrections", async () => {
  await seed();
  vi.spyOn(Date, "now").mockReturnValue(Date.parse("2026-03-03T12:00:00Z"));
  const insert = (time: string, success: number, latency: number | null) =>
    env.DB.prepare("INSERT INTO health_checks(agent_id,checked_at,success,response_time_ms) VALUES (?,?,?,?)")
      .bind(agentId, time, success, latency);
  await env.DB.batch([
    insert("2026-03-01T12:00:00.000000Z", 1, 1500),
    insert("2026-03-02T00:00:00.000000Z", 1, 10),
    insert("2026-03-02T01:00:00.000000Z", 1, 20),
    insert("2026-03-02T02:00:00.000000Z", 1, null),
    insert("2026-03-02T03:00:00.000000Z", 0, 900),
    insert("2026-03-01T12:00:00.000001Z", 1, 60),
  ]);
  const expected = { total_checks: 5, successful_checks: 4, uptime_percentage: 80, avg_response_time_ms: 30 };
  expect(await uptime(env.DB, agentId, 2)).toMatchObject(expected);
  expect((await uptimeSummaries(env.DB, [agentId], 2))[agentId]).toMatchObject(expected);
  await env.DB.prepare("UPDATE health_checks SET checked_at = '2026-03-03T01:00:00.000000Z', success = 1 WHERE success = 0").run();
  expect(await uptime(env.DB, agentId, 2)).toMatchObject({
    total_checks: 5, successful_checks: 5, avg_response_time_ms: 248,
  });
  await env.DB.prepare("DELETE FROM health_checks WHERE response_time_ms = 900").run();
  expect(await uptime(env.DB, agentId, 2)).toMatchObject({
    total_checks: 4, successful_checks: 4, avg_response_time_ms: 30,
  });
});

async function scheduledJobs(cron: string, scheduledTime: number) {
  const jobs: HealthJob[] = [];
  const sendBatch = vi.fn(async (messages: MessageSendRequest<HealthJob>[]) => {
    jobs.push(...messages.map(message => message.body));
  });
  await worker.scheduled(createScheduledController({ cron, scheduledTime }),
    { ...binding, HEALTH_QUEUE: { sendBatch } as unknown as Queue<HealthJob> });
  return jobs;
}

async function deliver(job: HealthJob, bindings = { DB: env.DB }) {
  await worker.queue(createMessageBatch("local-health", [{
    id: crypto.randomUUID(), timestamp: Date.now(), attempts: 1, body: job,
  }]), bindings);
}

test("scheduled card checks preserve public health, detect conformance separately and deduplicate replay", async () => {
  await seed();
  await seed(otherId, "http://legacy.example/card", "http://legacy.example/");
  const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(async input =>
    Response.json(String(input) === uri ? card : {}));
  const scheduledTime = Date.now() - 1_000;
  const [job] = await scheduledJobs("*/30 * * * *", scheduledTime);
  expect(job.ids).toEqual([agentId, otherId]);
  await deliver(job);
  await deliver(job);
  expect(fetch).toHaveBeenCalledTimes(2);
  expect((await env.DB.prepare("SELECT conformance FROM agents ORDER BY id").all()).results)
    .toEqual([{ conformance: 1 }, { conformance: 0 }]);
  expect(await env.DB.prepare("SELECT count(*) n FROM agent_health_24h WHERE uptime = 100").first()).toEqual({ n: 2 });
  await env.DB.prepare("INSERT INTO health_checks(agent_id,success,source) VALUES (?,0,'chat')").bind(agentId).run();
  expect(await env.DB.prepare("SELECT count(*) n FROM agent_health_24h").first()).toEqual({ n: 1 });
  expect(await (await request(`/api/agents/${agentId}`)).json()).toMatchObject({ uptime_percentage: 50 });
});

test("card failures stay isolated and HTTP downgrade redirects stop before the second hop", async () => {
  await seed();
  await seed(otherId, "https://other.example/card");
  const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(async input =>
    String(input) === uri ? Response.redirect("http://legacy.example/card") : new Response("<html/>"));
  await deliver({ kind: "cards", ids: [agentId, otherId], scheduledTime: Date.now() - 1000 });
  expect(fetch).toHaveBeenCalledTimes(2);
  expect((await env.DB.prepare("SELECT status_code, success FROM health_checks ORDER BY agent_id").all()).results)
    .toEqual([{ status_code: null, success: 0 }, { status_code: 200, success: 0 }]);
});

test("daily task probes respect HTTPS, prior results and human-authored notes", async () => {
  await seed();
  await seed(otherId, "http://legacy.example/card", "http://legacy.example/");
  await env.DB.prepare("UPDATE agents SET maintainer_notes = 'Personal note'").run();
  const fetch = mockOutbound();
  const jobs = await scheduledJobs("15 0 * * *", Date.now() - 1000);
  const job = jobs.find(job => job.kind === "tasks")!;
  await deliver(job);
  await deliver(job);
  expect(fetch).toHaveBeenCalledTimes(2);
  expect((await env.DB.prepare("SELECT task_conformance_category, maintainer_notes FROM agents ORDER BY id").all()).results)
    .toEqual([{ task_conformance_category: "WORKING", maintainer_notes: "Personal note" },
      { task_conformance_category: null, maintainer_notes: "Personal note" }]);
});

test("maintenance respects recovery, removes expired history and retries dead agents at midnight", async () => {
  await seed();
  await seed(otherId, "https://other.example/card");
  const now = Date.parse("2026-03-10T12:00:00Z");
  vi.spyOn(Date, "now").mockReturnValue(now);
  for (const id of [agentId, otherId]) {
    const times = [91, 6.5, 5, 4, 3, 1, .9, .8, .7, .6, .5];
    await env.DB.batch(times.map(days => env.DB.prepare(
      "INSERT INTO health_checks(agent_id,checked_at,success) VALUES (?,?,0)")
      .bind(id, new Date(now - days * 86_400_000).toISOString())));
  }
  expect(await scheduledJobs("*/30 * * * *", now)).toEqual([]);
  expect((await scheduledJobs("*/30 * * * *", now - 43_200_000))[0].ids).toEqual([agentId, otherId]);
  await env.DB.prepare("INSERT INTO health_checks(agent_id,success,source,checked_at) VALUES (?,1,'admin',?)")
    .bind(otherId, new Date(now).toISOString()).run();
  await deliver({ kind: "maintenance", scheduledTime: now, ids: [] });
  expect((await env.DB.prepare("SELECT hidden FROM agents ORDER BY id").all()).results)
    .toEqual([{ hidden: 1 }, { hidden: 0 }]);
  expect(await env.DB.prepare("SELECT count(*) n FROM health_checks").first()).toEqual({ n: 21 });
});

test("first scheduled review flags existing listings and preserves omitted metadata", async () => {
  await seed();
  await env.DB.prepare("UPDATE agents SET icon_url = 'https://agent.example/old.png'").run();
  mockOutbound({ score: .88 });
  await deliver({ kind: "cards", ids: [agentId], scheduledTime: Date.now() - 1000 }, binding);
  expect(await env.DB.prepare("SELECT review_status, author, icon_url, review_revision FROM agents").first())
    .toEqual({ review_status: "flagged", author: "Original Author", icon_url: "https://agent.example/old.png", review_revision: 1 });
});

test("in-flight card checks cannot overwrite a listing moved to a new endpoint", async () => {
  await seed();
  vi.spyOn(globalThis, "fetch").mockImplementation(async () => {
    await env.DB.prepare("UPDATE agents SET well_known_uri = 'https://moved.example/card', review_revision = 1").run();
    return Response.json({});
  });
  await deliver({ kind: "cards", ids: [agentId], scheduledTime: Date.now() - 1000 });
  expect(await env.DB.prepare("SELECT count(*) n FROM health_checks").first()).toEqual({ n: 0 });
  expect(await env.DB.prepare("SELECT conformance FROM agents").first()).toEqual({ conformance: 1 });
});

test("requires a valid Access assertion for dashboard assets and privileged methods", async () => {
  const fetch = vi.fn(async () => new Response("private"));
  const assets = { ...binding, ASSETS: { fetch } as unknown as Fetcher };
  for (const path of ["/admin", "/admin/", "/admin/index.html", "/%61dmin", "/assets/Admin.abc.js"]) {
    const target = new Request("https://registry.example" + path);
    expect((await worker.fetch(target, assets, ctx)).status).toBe(403);
  }
  expect(fetch).not.toHaveBeenCalled();
  const asserted = viewer;
  const page = await worker.fetch(new Request("https://registry.example/admin/", { headers: asserted }), assets, ctx);
  expect(page.status).toBe(200);
  expect(page.headers.get("cache-control")).toBe("private, no-store");
  expect((await request("/api/admin/flags", "GET", undefined, asserted)).status).toBe(403);
  const wrongSignature = await new SignJWT({}).setProtectedHeader({ alg: "RS256", kid: "local" })
    .setIssuer(access.ACCESS_TEAM_DOMAIN).setAudience(binding.ACCESS_OPERATOR_AUD).setExpirationTime("10m")
    .sign((await generateKeyPair("RS256")).privateKey);
  for (const invalid of ["malformed", wrongSignature]) {
    const headers = { ...admin, "Cf-Access-Jwt-Assertion": invalid };
    expect((await request("/api/admin/flags", "GET", undefined, headers)).status).toBe(403);
  }
  for (const overrides of [{ ACCESS_OPERATOR_AUD: "" }, { ACCESS_OPERATOR_AUD: "other" }, { ACCESS_OPERATOR_AUD: access.ACCESS_AUD }, { ACCESS_TEAM_DOMAIN: undefined }]) {
    const target = new Request("https://registry.example/api/admin/snapshot", { headers: admin });
    expect((await worker.fetch(target, { ...binding, ...overrides }, ctx)).status).toBe(403);
  }
  for (const method of ["PUT", "DELETE", "PATCH"]) {
    const path = "/api/agents/" + agentId + (method === "PATCH" ? "/notes" : "");
    expect((await request(path, method, {}, { "X-Admin-Key": "test-admin" })).status).toBe(403);
  }
});

test("admin reader allows only signed static reads and signed flag reads", async () => {
  const { default: reader } = await import("../src/admin-reader");
  const origin = "https://admin.a2aregistry.org";
  const assets = vi.fn(async () => new Response("dashboard"));
  const runtime = { ...binding, ASSETS: { fetch: assets } as unknown as Fetcher };
  const read = (path: string, headers = viewer, method = "GET") =>
    reader.fetch(new Request(origin + path, { method, headers }), runtime, createExecutionContext());
  const signed = viewer;
  expect((await read("/admin", { ...admin, "Cf-Access-Jwt-Assertion": "" })).status).toBe(403);
  expect(assets).not.toHaveBeenCalled();
  expect((await read("/admin", signed)).headers.get("Cache-Control")).toBe("private, no-store");
  expect(assets).toHaveBeenCalledWith(origin + "/");
  expect((await read("/api/admin/flags", admin)).status).toBe(403);
  expect((await read("/api/admin/flags", { "Cf-Access-Jwt-Assertion": "" })).status).toBe(403);
  expect((await read("/api/admin/flags?limit=-1")).status).toBe(422);
  await seed();
  await env.DB.prepare("INSERT INTO agent_flags(agent_id,reason) VALUES (?,?)").bind(agentId, "spam").run();
  const flags = await read("/api/admin/flags");
  expect(flags.status).toBe(200);
  expect(flags.headers.get("cache-control")).toBe("private, no-store");
  expect(await flags.json()).toMatchObject({ flags: [{ reason: "spam", agent_name: "Agent tool" }] });
  expect((await read("/api/admin/snapshot")).status).toBe(404);
  expect((await read("/api/admin/flags", admin, "POST")).status).toBe(405);
  expect((await reader.fetch(new Request("https://a2aregistry.org/", { headers: admin }), runtime, createExecutionContext())).status).toBe(403);
});

test("reader sessions and cross-origin requests cannot authorize changes", async () => {
  const path = "/api/agents/" + agentId;
  for (const headers of [
    { ...admin, ...viewer },
    { ...admin, Origin: "https://other.example" },
    { ...admin, "X-Registry-Action": "" },
  ]) expect((await request(path, "DELETE", undefined, headers)).status).toBe(403);
});

test("owner triage persists independently and rejects stale or cross-site saves", async () => {
  const { default: reader } = await import("../src/admin-reader");
  await applyD1Migrations(env.TRIAGE, env.TRIAGE_MIGRATIONS);
  await seed();
  await seed(otherId, "https://other.example/agent", "https://other.example", "pending");
  const runtime = { ...binding, TRIAGE: env.TRIAGE };
  const origin = "https://admin.a2aregistry.org";
  const call = (path: string, data?: object, extra = {}) => reader.fetch(
    new Request(origin + "/api/admin/queue" + path, {
      method: data ? "PUT" : "GET",
      headers: { ...viewer, Origin: origin, "X-Registry-Action": "triage", "Content-Type": "application/json", ...extra },
      body: data ? JSON.stringify(data) : undefined,
    }), runtime, createExecutionContext());
  const id = "/" + otherId;
  const body = { note: "Check version", state: "follow_up", revision: 0 };
  expect((await call("/" + agentId, body)).status).toBe(404);
  expect((await call(id, body, { Origin: "https://other.example" })).status).toBe(403);
  expect((await call(id, body, { "X-Registry-Action": "" })).status).toBe(403);
  expect((await call(id, body, { "Cf-Access-Jwt-Assertion": "" })).status).toBe(403);
  expect((await call(id, { ...body, note: "a".repeat(1001) })).status).toBe(422);
  expect((await call(id, { ...body, hidden: 1 })).status).toBe(422);
  expect(await (await call(id, body)).json()).toEqual({ ...body, revision: 1 });
  expect((await call(id, body)).status).toBe(409);
  expect(await (await call("")).json()).toMatchObject({ agents: [{ id: otherId, revision: 1, state: "follow_up" }] });
  expect(await (await call(id)).json()).toMatchObject({ ...body, revision: 1, flags: [] });
  expect(await (await call(id, { ...body, revision: 1, state: "reviewed" })).json()).toMatchObject({ revision: 2, state: "reviewed" });
  expect((await call(id, { ...body, revision: 1 })).status).toBe(409);
  expect(await env.DB.prepare("SELECT review_status,hidden FROM agents WHERE id=?").bind(otherId).first()).toEqual({review_status:"pending",hidden:0});
  expect(await env.DB.prepare("SELECT name FROM sqlite_master WHERE name='triage'").first()).toBeNull();
});
