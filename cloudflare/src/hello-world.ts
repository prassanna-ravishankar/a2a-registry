import { AgentCard, Role, TaskState } from "@a2a-js/sdk";
import { writesPaused, type WriteFence } from "./write-fence";
import { LegacyJsonRpcTransportHandler } from "@a2a-js/sdk/compat/v0_3/server";
import {
  AgentEvent, DefaultRequestHandler, InMemoryTaskStore, JsonRpcTransportHandler,
  ServerCallContext, type AgentExecutor,
} from "@a2a-js/sdk/server";

type DemoEnv = WriteFence & { AGENT_URL: string };

function demoCard(url: string) {
  return {
    name: "Hello World Agent",
    description: "A simple A2A agent that responds with 'Hello World' to any request",
    supportedInterfaces: [{ url, protocolBinding: "JSONRPC", protocolVersion: "1.0" }],
    provider: {
      url: "https://github.com/prassanna-ravishankar/a2a-registry",
      organization: "A2A Registry Team",
    },
    version: "1.0.0",
    capabilities: { streaming: false, pushNotifications: false },
    defaultInputModes: ["text/plain", "application/json"],
    defaultOutputModes: ["text/plain", "application/json"],
    skills: [{
      id: "hello", name: "Say Hello",
      description: "Responds with a friendly 'Hello World' message",
      tags: ["greeting", "hello", "simple"],
      examples: ["Say hello", "Greet me", "Hello"],
    }],
  };
}

const executor: AgentExecutor = {
  async execute({ taskId, contextId, userMessage }, bus) {
    const text = userMessage.parts.flatMap(({ content }) =>
      content?.$case === "text" && content.value ? [content.value] : []).join(" ") || "Hello";
    bus.publish(AgentEvent.task({
      id: taskId, contextId, artifacts: [], metadata: undefined,
      history: [{ ...userMessage, taskId, contextId }],
      status: {
        state: TaskState.TASK_STATE_COMPLETED,
        timestamp: new Date().toISOString(),
        message: {
          role: Role.ROLE_AGENT, messageId: crypto.randomUUID(), taskId: "", contextId: "",
          extensions: [], referenceTaskIds: [], metadata: undefined,
          parts: [{ content: { $case: "text", value: `Hello World! You said: "${text}"` }, filename: "", mediaType: "", metadata: undefined }],
        },
      },
    }));
    bus.finished();
  },
  async cancelTask() {},
};

export default {
  async fetch(request: Request, env: DemoEnv) {
    const { pathname } = new URL(request.url);
    if (request.method === "GET" && pathname === "/health") return Response.json({ status: "ok" });
    const card = demoCard(env.AGENT_URL);
    if (request.method === "GET" && pathname === "/.well-known/agent-card.json") return Response.json(card);
    if (request.method !== "POST" || pathname !== "/") return new Response("Not Found", { status: 404 });
    if (env.WRITE_FENCE === "1") return writesPaused();

    // The demo finishes synchronously. Keep submitted messages local to this request.
    const handler = new DefaultRequestHandler(AgentCard.fromJSON(card), new InMemoryTaskStore(), executor);
    const version = request.headers.get("A2A-Version") ?? "0.3";
    const rpc = version === "0.3" ? new LegacyJsonRpcTransportHandler(handler) : new JsonRpcTransportHandler(handler);
    const response = await rpc.handle(await request.text(), new ServerCallContext({ requestedVersion: version }));
    if (Symbol.asyncIterator in response) {
      return Response.json({ jsonrpc: "2.0", id: null, error: { code: -32004, message: "Streaming is unsupported" } });
    }
    return Response.json(response);
  },
} satisfies ExportedHandler<DemoEnv>;
