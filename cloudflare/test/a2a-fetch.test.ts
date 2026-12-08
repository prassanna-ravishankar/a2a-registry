import { Role } from "@a2a-js/sdk";
import {
  ClientFactory,
  DefaultAgentCardResolver,
  JsonRpcTransportFactory,
  RestTransportFactory,
} from "@a2a-js/sdk/client";
import { expect, test, vi } from "vitest";

const origin = "https://agent.example";
const legacyCompat = { enabled: true };

test.each(["JSONRPC", "HTTP+JSON"])("injects fetch for card discovery and legacy %s", async (transport) => {
  const endpoint = `${origin}/endpoint`;
  const stopped = new Error("intercepted by registry fetch");
  const fetchImpl = vi.fn<typeof fetch>(async (input, init) => {
    const request = new Request(input, init);
    if (request.method === "POST") {
      expect(request.url).toBe(transport === "JSONRPC" ? endpoint : `${endpoint}/v1/message:send`);
      throw stopped;
    }
    expect(request.url).toBe(`${origin}/.well-known/agent-card.json`);
    return Response.json({
      protocolVersion: "0.3.0",
      preferredTransport: transport,
      name: "Local test agent",
      description: "SDK compatibility fixture",
      url: endpoint,
      version: "1.0.0",
      capabilities: {},
      defaultInputModes: ["text/plain"],
      defaultOutputModes: ["text/plain"],
      skills: [],
    });
  });

  const factory = new ClientFactory({
    cardResolver: new DefaultAgentCardResolver({ fetchImpl, legacyCompat }),
    transports: [
      new JsonRpcTransportFactory({ fetchImpl, legacyCompat }),
      new RestTransportFactory({ fetchImpl, legacyCompat }),
    ],
  });
  const client = await factory.createFromUrl(origin);
  await expect(client.sendMessage({
    message: {
      messageId: "test",
      role: Role.ROLE_USER,
      parts: [{ content: { $case: "text", value: "test" }, metadata: undefined, filename: "", mediaType: "" }],
      contextId: "",
      taskId: "",
      metadata: undefined,
      extensions: [],
      referenceTaskIds: [],
    },
    tenant: "",
    configuration: undefined,
    metadata: undefined,
  })).rejects.toThrow(stopped.message);
  expect(fetchImpl).toHaveBeenCalledTimes(2);
});
