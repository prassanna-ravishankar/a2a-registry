import { env } from "cloudflare:workers";
import { applyD1Migrations, createExecutionContext } from "cloudflare:test";
import { afterEach, beforeAll, beforeEach, expect, test, vi } from "vitest";
import worker from "../src";
import { getAgent, registrySnapshot, uptime } from "../src/registry";

const id = "12345678-0000-4000-9000-000000000001";
const endpoint = "https://agent.example/rpc";
const uri = "https://agent.example/.well-known/agent-card.json";

beforeAll(async () => applyD1Migrations(env.DB, env.TEST_MIGRATIONS));
beforeEach(async () => {
  await env.DB.prepare("DELETE FROM agents").run();
  await env.DB.prepare(`INSERT INTO agents (id, protocol_version, name, description, author,
    well_known_uri, url, version, capabilities, default_input_modes, default_output_modes, skills, maintainer_notes)
    VALUES (?, '0.3.0', 'Example', 'Example', 'Author', ?, ?, '1.0', '{}', '[]', '[]', '[]', 'Public note')`)
    .bind(id, uri, endpoint).run();
});
afterEach(() => vi.restoreAllMocks());

test("the snapshot and detail agree on review visibility and preserve public notes", async () => {
  for (const status of [null, "flagged", "approved", "pending", "unscored", "rejected", "hidden"]) {
    await env.DB.prepare("UPDATE agents SET review_status = ?, hidden = ?")
      .bind(status === "hidden" ? "approved" : status, Number(status === "hidden")).run();
    const listed = status === null || status === "flagged" || status === "approved";
    const snapshot = await registrySnapshot(env.DB);
    expect(snapshot.total).toBe(Number(listed));
    expect(snapshot.agents.map(agent => agent.maintainer_notes)).toEqual(listed ? ["Public note"] : []);
    expect((await getAgent(env.DB, id))?.maintainer_notes).toBe(listed ? "Public note" : undefined);
  }
});

test("imported errors cannot leak into public status notes or uptime history", async () => {
  for (const message of [null, "Timeout after 123ms", "Agent request timed out", "Network error: PRIVATE",
    "Could not load agent card: PRIVATE", "Agent returned 502 PRIVATE"]) {
    await env.DB.prepare("INSERT INTO health_checks(agent_id,success,error_message,source) VALUES (?,0,?,'chat')")
      .bind(id, message).run();
  }
  const agent = await getAgent(env.DB, id);
  expect(agent?.status_notes).toContain("Returning errors when contacted by users (Agent returned 502 Bad Gateway)");
  const history = await uptime(env.DB, id, 30);
  expect(history?.history.map(point => point.error_message)).toEqual([
    "Agent returned 502 Bad Gateway", "Agent card request failed", "Agent request failed",
    "Agent request timed out", "Timeout after 123ms", null,
  ]);
  expect(JSON.stringify([agent, history, await registrySnapshot(env.DB)])).not.toContain("PRIVATE");
});

test("an upstream reason phrase is discarded before responding or persisting chat failures", async () => {
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    const request = new Request(input, init);
    if (request.url === uri) return Response.json({
      protocolVersion: "0.3.0", preferredTransport: "JSONRPC", name: "Example", description: "Example",
      url: endpoint, version: "1.0", capabilities: {}, defaultInputModes: ["text/plain"],
      defaultOutputModes: ["text/plain"], skills: [],
    });
    if (request.url === endpoint) return new Response(null, { status: 503, statusText: "PRIVATE" });
    throw new Error("Unexpected request");
  });
  const response = await worker.fetch(new Request(`https://registry.example/api/agents/${id}/chat`, {
    method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ message: "hello" }),
  }), { DB: env.DB }, createExecutionContext());
  expect(response.status).toBe(503);
  expect(await response.text()).toContain("Agent returned 503 Service Unavailable");
  expect(await env.DB.prepare("SELECT status_code, error_message FROM health_checks WHERE source = 'chat'").first())
    .toEqual({ status_code: 503, error_message: "Agent returned 503 Service Unavailable" });
});
