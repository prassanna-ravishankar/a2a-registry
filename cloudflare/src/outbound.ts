import { Role, type SendMessageRequest } from "@a2a-js/sdk";
import { ClientFactory, DefaultAgentCardResolver, JsonRpcTransportFactory, RestTransportFactory } from "@a2a-js/sdk/client";
import ipaddr from "ipaddr.js";
import { normalizeCard, type Card } from "./cards";
export type { Card } from "./cards";

export class ApiError extends Error {
  constructor(public status: number, message: string, public headers?: HeadersInit) {
    super(message);
  }
}

const privateSuffixes = [".localhost", ".local", ".internal", ".svc", ".cluster.local", ".home.arpa"];
const registryDomain = "a2aregistry.org";
const legacyCompat = { enabled: true };
export const plainHttp = "This agent is listed over plain HTTP. The registry only sends messages to agents over HTTPS.";

export function agentUrl(input: string, httpsOnly: boolean): URL {
  let url: URL;
  try {
    url = new URL(input);
  } catch {
    throw new ApiError(400, "Invalid agent URL");
  }
  const host = url.hostname.toLowerCase().replace(/\.+$/, "").replace(/^\[|\]$/g, "");
  if (!["http:", "https:"].includes(url.protocol) || url.username || url.password ||
      (!host.includes(".") && !host.includes(":")) || (host === registryDomain || host.endsWith("." + registryDomain)) ||
      privateSuffixes.some(suffix => host.endsWith(suffix)) ||
      (ipaddr.isValid(host) && ipaddr.process(host).range() !== "unicast")) {
    throw new ApiError(400, "Agent endpoint is not publicly reachable");
  }
  if (httpsOnly && url.protocol !== "https:") {
    throw new ApiError(400, "Agent endpoint does not use HTTPS. The registry only sends messages to agents over HTTPS.");
  }
  return url;
}

// Workers' global_fetch_strictly_public handles public DNS routing. Validate
// the initial URL and every redirect before the platform opens a connection.
export function guardedFetch(signal: AbortSignal, httpsOnly: boolean): typeof fetch {
  return async (input, init) => {
    const request = new Request(input, { ...init, signal });
    let url = agentUrl(request.url, httpsOnly);
    const headers = new Headers(request.headers);
    const method = request.method;
    for (let hop = 0; hop < 6; hop++) {
      const response = await fetch(url.href, { method, headers, body: request.body, signal, redirect: "manual" });
      if (![301, 302, 303, 307, 308].includes(response.status)) return response;
      const location = response.headers.get("location");
      await response.body?.cancel();
      if (!location) throw new ApiError(502, "Agent redirect did not include a location");
      const next = agentUrl(new URL(location, url).href, httpsOnly || url.protocol === "https:");
      // Never replay a message that may already have caused an action.
      if (method !== "GET" && method !== "HEAD") throw new ApiError(502, "Agent redirected the message request");
      if (url.origin !== next.origin) {
        headers.delete("authorization");
        headers.delete("cookie");
      }
      url = next;
    }
    throw new ApiError(502, "Too many redirects");
  };
}

export async function boundedJson(response: Response, limit = 1_048_576): Promise<unknown> {
  const reader = response.body?.getReader();
  if (!reader) throw new ApiError(502, "Agent returned an empty response");
  const decoder = new TextDecoder("utf-8", { fatal: true, ignoreBOM: false });
  let body = "", size = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.length;
      if (size > limit) throw new ApiError(502, "Agent response exceeds the size limit");
      body += decoder.decode(value, { stream: true });
    }
    return JSON.parse(body + decoder.decode());
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

export async function fetchCard(uri: string, signal: AbortSignal, httpsOnly = false): Promise<Card> {
  const res = await guardedFetch(signal, httpsOnly)(uri, {
    headers: { accept: "application/json", "user-agent": "A2ARegistry/1.0" },
  });
  if (!res.ok) {
    await res.body?.cancel();
    throw new ApiError(502, `HTTP ${res.status}`);
  }
  const card = await boundedJson(res);
  if (!card || typeof card !== "object" || Array.isArray(card)) {
    throw new ApiError(502, "Agent card must be a JSON object");
  }
  return card as Card;
}

export async function sendAgentMessage(card: Card, message: string, context_id: string, signal: AbortSignal) {
  const canonical = normalizeCard(card);
  // Keep the v1 interface array authoritative when both representations exist.
  const interfaces = card.supportedInterfaces ?? card.interfaces;
  const source = Array.isArray(interfaces)
    ? { ...canonical, supportedInterfaces: interfaces }
    : canonical;
  const agentCard = new DefaultAgentCardResolver({ legacyCompat }).normalizeAgentCard(source);
  const options = {
    legacyCompat,
    fetchImpl: (async (input, init) => {
      const response = await guardedFetch(signal, true)(input, init);
      if (!response.ok) {
        await response.body?.cancel();
        throw new ApiError(response.status, `Agent returned ${response.status} ${response.statusText || "Unknown"}`);
      }
      return Response.json(await boundedJson(response), { status: response.status });
    }) satisfies typeof fetch,
  };
  const factory = new ClientFactory({
    transports: [new JsonRpcTransportFactory(options), new RestTransportFactory(options)],
    preferredTransports: ["JSONRPC", "HTTP+JSON"],
  });
  const client = await factory.createFromAgentCard(agentCard);
  const request: SendMessageRequest = {
    message: {
      messageId: crypto.randomUUID(), contextId: context_id, taskId: "", role: Role.ROLE_USER,
      parts: [{ content: { $case: "text", value: message }, metadata: undefined, filename: "", mediaType: "" }],
      metadata: undefined, extensions: [], referenceTaskIds: [],
    },
    tenant: "", configuration: undefined, metadata: undefined,
  };
  return client.sendMessage(request, { signal });
}
