import { Role, type SendMessageRequest } from "@a2a-js/sdk";
import { ClientFactory, DefaultAgentCardResolver, JsonRpcTransportFactory, RestTransportFactory } from "@a2a-js/sdk/client";
import ipaddr from "ipaddr.js";
import { parseCardJson } from "./canonical";
import { agentHttpError } from "./registry";
import { normalizeCard, type Card } from "./cards";
export type { Card } from "./cards";

export class ApiError extends Error {
  constructor(public status: number, message: string, public headers?: HeadersInit) {
    super(message);
  }
}

const privateSuffixes = [".localhost", ".local", ".internal", ".svc", ".cluster.local", ".home.arpa"];
const registryCardHosts = new Set(["a2aregistry.org", "www.a2aregistry.org"]);
const legacyCompat = { enabled: true };
export const plainHttp = "This agent is listed over plain HTTP. The registry only sends messages to agents over HTTPS.";

export function agentUrl(input: string, httpsOnly: boolean, card = false): URL {
  let url: URL;
  try {
    url = new URL(input);
  } catch {
    throw new ApiError(400, "Invalid agent URL");
  }
  const host = url.hostname.toLowerCase().replace(/\.+$/, "").replace(/^\[|\]$/g, "");
  if (!["http:", "https:"].includes(url.protocol) || url.username || url.password ||
      (!host.includes(".") && !host.includes(":")) || (card && registryCardHosts.has(host)) ||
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
export class AgentNetworkError extends ApiError {
  constructor(public category: "DNS" | "BLOCKED") {
    super(category === "BLOCKED" ? 400 : 502,
      category === "BLOCKED" ? "Agent endpoint is not publicly reachable" : "Agent host could not be resolved");
  }
}

function platformResponseError(response: Response) {
  if (response.ok || !response.headers.has("cf-error-origin")) return;
  const code = response.headers.get("cf-error-type");
  if (code === "1002") return new AgentNetworkError("BLOCKED");
  if (code === "1001" || code === "1016") return new AgentNetworkError("DNS");
}

type OutboundPurpose = "card" | "chat" | "probe";

export function guardedFetch(signal: AbortSignal, httpsOnly: boolean, purpose: OutboundPurpose = "card"): typeof fetch {
  return async (input, init) => {
    const request = new Request(input, { ...init, signal });
    const card = purpose === "card";
    let url = agentUrl(request.url, httpsOnly, card);
    const headers = new Headers(request.headers);
    const method = request.method;
    const canReplay = purpose === "probe" && method === "POST";
    const body = canReplay ? await request.arrayBuffer() : request.body;
    for (let hop = 0; hop < 6; hop++) {
      let response: Response;
      try {
        response = await fetch(url.href, { method, headers, body, signal, redirect: "manual" });
      } catch (error) {
        // workerd emits this lookup failure before an HTTP response exists.
        if (error instanceof Error && error.message.includes("failed to lookup address information"))
          throw new AgentNetworkError("DNS");
        throw error;
      }
      const platformError = platformResponseError(response);
      if (platformError) {
        await response.body?.cancel();
        throw platformError;
      }
      if (![301, 302, 303, 307, 308].includes(response.status)) return response;
      const location = response.headers.get("location");
      await response.body?.cancel();
      if (!location) throw new ApiError(502, "Agent redirect did not include a location");
      const next = agentUrl(new URL(location, url).href, httpsOnly || url.protocol === "https:", card);
      const safeProbeRedirect = canReplay && url.origin === next.origin && [307, 308].includes(response.status);
      if (method !== "GET" && method !== "HEAD" && !safeProbeRedirect)
        throw new ApiError(502, "Agent redirected the message request");
      if (url.origin !== next.origin) {
        headers.delete("authorization");
        headers.delete("cookie");
      }
      url = next;
    }
    throw new ApiError(502, "Too many redirects");
  };
}

export async function boundedJson(response: Response, parse: (text: string) => unknown = JSON.parse, limit = 1_048_576): Promise<unknown> {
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
    return parse(body + decoder.decode());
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
  const card = await boundedJson(res, parseCardJson);
  if (!card || typeof card !== "object" || Array.isArray(card)) {
    throw new ApiError(502, "Agent card must be a JSON object");
  }
  return card as Card;
}

export async function sendAgentMessage(card: Card, message: string, context_id: string, signal: AbortSignal, purpose: "chat" | "probe" = "chat") {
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
      const response = await guardedFetch(signal, true, purpose)(input, init);
      if (!response.ok) {
        await response.body?.cancel();
        throw new ApiError(response.status, agentHttpError(response.status));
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
