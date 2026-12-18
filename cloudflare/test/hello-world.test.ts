import { expect, test, vi } from "vitest";
import demo from "../src/hello-world";
import { sendAgentMessage } from "../src/outbound";

const AGENT_URL = "https://hello.a2aregistry.org";
const request = (path: string, init?: RequestInit) =>
  demo.fetch(new Request(AGENT_URL + path, init), { AGENT_URL });

test("the registry SDK selects the demo card's JSON-RPC endpoint and receives the greeting", async () => {
  expect(await (await request("/health")).json()).toEqual({ status: "ok" });
  const card = await (await request("/.well-known/agent-card.json")).json<Record<string, unknown>>();
  expect(card.supportedInterfaces).toEqual([{ url: AGENT_URL, protocolBinding: "JSONRPC", protocolVersion: "1.0" }]);
  const transport = vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    const req = new Request(input, init);
    expect(req.url).toEqual(AGENT_URL + "/");
    return demo.fetch(req, { AGENT_URL });
  });
  try {
    const result = await sendAgentMessage(card, "Hi", "context", AbortSignal.timeout(3000));
    expect(result).toMatchObject({
      contextId: "context",
      status: { message: { parts: [{ content: { $case: "text", value: 'Hello World! You said: "Hi"' } }] } },
    });
  } finally {
    transport.mockRestore();
  }
});

test("v0.3 messages join text parts and return a completed task", async () => {
  const response = await request("/", {
    method: "POST", headers: { "content-type": "application/json" },
    body: JSON.stringify({ jsonrpc: "2.0", method: "message/send", id: 12, params: {
      message: { kind: "message", messageId: "test", role: "user", parts: [
        { kind: "text", text: "Hello" }, { kind: "text", text: "again" },
      ] },
    } }),
  });
  expect(await response.json()).toMatchObject({
    id: 12, result: { kind: "task", status: {
      state: "completed", message: { role: "agent", parts: [{ kind: "text", text: 'Hello World! You said: "Hello again"' }] },
    } },
  });
});
