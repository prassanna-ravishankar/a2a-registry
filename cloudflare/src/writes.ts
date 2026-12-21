import { checkStoredText } from "./stored-text";
import type { AccessConfig } from "./access";
import type { WriteFence } from "./write-fence";
import { Role, TaskState, type Part } from "@a2a-js/sdk";
import { AgentNetworkError, ApiError, agentUrl, fetchCard, plainHttp, sendAgentMessage, type Card } from "./outbound";
import { clientAddress, clientKey, jevLimits, meter, meterClient, recheck, refresh, registration } from "./limits";
import { assess, held } from "./moderation";
import { capabilities, getAgent, publicAgent, skill, timestamp, visible, type AgentRow } from "./registry";
import { normalizeCard, object, validateCard } from "./cards";
import probeNotes from "./contracts/probe-notes.json";

export interface Env extends AccessConfig, WriteFence {
  DB: D1Database;
  ACCESS_OPERATOR_AUD?: string;
  JEV_API_KEY?: string;
  ASSETS?: Fetcher;
  POSTHOG_API_KEY?: string;
}

export const rootPaths = ["/.well-known/agent-card.json", "/.well-known/agent.json"];
const cardPathError = "wellKnownURI must end with a valid agent card path: /.well-known/agent.json or /.well-known/agent-card.json";
const conflict = "Agent changed while it was being reviewed; retry";
const missingAgent = () => new ApiError(404, "Agent not found");
const pending = (id: string) => Response.json({
  id, status: "under_review", message: "Registered. This listing is held for review before it appears in the registry.",
}, { status: 202 });

function validCardUri(input: string, requireCardPath: boolean) {
  const url = agentUrl(input, false, true);
  if (requireCardPath && ![...rootPaths, "/agent-card.json", "/agent.json"].some(path => url.href.endsWith(path)))
    throw new ApiError(400, cardPathError);
  return url.href;
}

function cardString(value: unknown, name: string, max: number, fallback?: string) {
  const input = value ?? fallback;
  if (typeof input !== "string" || [...input].length > max)
    throw new ApiError(400, `Invalid agent card: ${name} must be a string of at most ${max} characters`);
  return input;
}

function strings(value: unknown, label: string, max: number, fallback: string[] = []) {
  if (value === undefined) return fallback;
  if (!Array.isArray(value) || value.length > max || !value.every(v => typeof v === "string"))
    throw new ApiError(400, `Invalid agent card: ${label} must contain at most ${max} strings`);
  return value as string[];
}

function endpoint(card: Card) {
  const interfaces = card.interfaces ?? card.supportedInterfaces;
  return cardString(card.url ?? (Array.isArray(interfaces) ? object(interfaces[0]).url : undefined), "url", 2083);
}

function optionalUrl(input: unknown) {
  if (input == null) return null;
  try {
    const url = new URL(cardString(input, "URL", 2083));
    if (url.protocol !== "https:" && url.protocol !== "http:") throw new Error("Invalid URL scheme");
    return url.href;
  } catch {
    throw new ApiError(400, "Invalid agent card: expected an HTTP or HTTPS URL");
  }
}

export function cardRecord(card: Card, uri: string, fallback: string) {
  const interfaces = card.interfaces ?? card.supportedInterfaces;
  const first = Array.isArray(interfaces) ? object(interfaces[0]) : {};
  const provider = card.provider == null ? null : {
    organization: typeof object(card.provider).organization === "string" ? object(card.provider).organization as string : null,
    url: optionalUrl(object(card.provider).url),
  };
  const rawSkills = card.skills ?? [];
  if (!Array.isArray(rawSkills) || rawSkills.length > 200) throw new ApiError(400, "Invalid agent card: too many skills");
  const flags = object(card.capabilities);
  for (const key of ["streaming", "pushNotifications", "stateTransitionHistory", "extendedAgentCard"]) {
    if (flags[key] !== undefined && typeof flags[key] !== "boolean") throw new ApiError(400, "Invalid agent card: invalid capability");
  }
  const skills = rawSkills.map(raw => {
    const item = object(raw);
    return skill({
      id: cardString(item.id, "skill id", 200), name: cardString(item.name, "skill name", 300),
      description: cardString(item.description, "skill description", 4096),
      tags: strings(item.tags, "skill tags", 100),
      examples: item.examples === null ? null : strings(item.examples, "examples", 50),
      inputModes: item.inputModes === null ? null : strings(item.inputModes, "input modes", 50),
      outputModes: item.outputModes === null ? null : strings(item.outputModes, "output modes", 50),
    });
  });
  // D1 TEXT has no width limit. Keep the four bounded columns restorable
  // into PostgreSQL (001_initial_schema.sql), including scheduled refreshes.
  const record = {
    protocolVersion: cardString(card.protocolVersion ?? first.protocolVersion, "protocolVersion", 20, "unknown"),
    name: cardString(card.name, "name", 255), description: cardString(card.description, "description", 32768, ""),
    author: cardString(provider?.organization?.trim() || fallback, "author", 255),
    wellKnownURI: uri, url: optionalUrl(endpoint(card))!, version: cardString(card.version, "version", 50, "1.0.0"),
    provider, documentationUrl: optionalUrl(card.documentationUrl), iconUrl: optionalUrl(card.iconUrl),
    supportsAuthenticatedExtendedCard: (card.supportsAuthenticatedExtendedCard ?? flags.extendedAgentCard ?? null) as boolean | null,
    security: card.security ?? card.securityRequirements ?? null, securitySchemes: card.securitySchemes ?? null,
    capabilities: capabilities(flags), defaultInputModes: strings(card.defaultInputModes, "input modes", 50, ["text/plain"]),
    defaultOutputModes: strings(card.defaultOutputModes, "output modes", 50, ["text/plain"]), skills,
    homepage: null, repository: null, license: null, pricing: null, contact: null,
  };
  // Only the projected fields are stored. Ignore unused live extensions.
  checkStoredText(record);
  return record;
}

function cardColumns(record: ReturnType<typeof cardRecord>) {
  return {
    protocol_version: record.protocolVersion, name: record.name, description: record.description, author: record.author,
    well_known_uri: record.wellKnownURI, url: record.url, version: record.version,
    provider: record.provider && JSON.stringify(record.provider), documentation_url: record.documentationUrl, icon_url: record.iconUrl,
    supports_authenticated_extended_card: record.supportsAuthenticatedExtendedCard === null ? null : Number(record.supportsAuthenticatedExtendedCard),
    security_requirements: JSON.stringify(record.security ?? []), security_schemes: JSON.stringify(record.securitySchemes ?? {}),
    capabilities: JSON.stringify(record.capabilities), default_input_modes: JSON.stringify(record.defaultInputModes),
    default_output_modes: JSON.stringify(record.defaultOutputModes), skills: JSON.stringify(record.skills),
  };
}

// A background check can refresh declared metadata, never registry ownership.
// A missing field on a partial live card must not replace a stored value.
export async function scheduledReview(env: Env, row: AgentRow, raw: Card, conforming: boolean) {
  if (!env.JEV_API_KEY || row.review_status === "rejected") return;
  if (row.review_status !== "unscored" && row.jev_checked_at &&
      Date.now() - Date.parse(row.jev_checked_at) < 6 * 3_600_000) return;

  const stored = publicAgent(row);
  const candidate: Card = { ...stored };
  if (conforming) {
    const live = normalizeCard(raw);
    for (const key of ["name", "version", "description", "url", "protocolVersion", "documentationUrl", "iconUrl"]) {
      if (key === "version" && !raw.version) continue;
      const value = live[key];
      if (typeof value === "string" && value.trim() && !(key === "protocolVersion" && value === "unknown"))
        candidate[key] = value;
    }
    for (const key of ["provider", "securitySchemes", "capabilities"]) {
      const value = live[key];
      if (value && typeof value === "object" && !Array.isArray(value)) candidate[key] = value;
    }
    for (const key of ["security", "skills", "defaultInputModes", "defaultOutputModes"]) {
      if (Array.isArray(live[key])) candidate[key] = live[key];
    }
    if (typeof live.supportsAuthenticatedExtendedCard === "boolean")
      candidate.supportsAuthenticatedExtendedCard = live.supportsAuthenticatedExtendedCard;
  }
  const record = cardRecord(candidate, row.well_known_uri, row.author);
  record.author = row.author;
  const review = await assess(env.DB, env.JEV_API_KEY, record, raw, row);
  if (!review) return;
  const scored = "jev_card_sha256" in review;
  if (row.jev_card_sha256 === null && row.review_status === null) {
    if (!scored) return;
    if (review.review_status === "pending") review.review_status = "flagged";
  }
  const changes = { ...(scored && conforming ? cardColumns(record) : {}), ...review };
  return env.DB.prepare(`UPDATE agents SET ${Object.keys(changes).map(name => name + " = ?").join(", ")}
    WHERE id = ? AND hidden = 0 AND review_revision = ? AND well_known_uri = ?`)
    .bind(...Object.values(changes), row.id, row.review_revision, row.well_known_uri);
}

async function submittedCard(uri: string) {
  try {
    const card = normalizeCard(await fetchCard(uri, AbortSignal.timeout(20_000)));
    const errors = validateCard(card);
    if (errors.length) throw new ApiError(400, "Agent card validation failed: " + errors.join("; "));
    return card;
  } catch (error) {
    throw new ApiError(400, "Failed to fetch agent card: " + (error instanceof ApiError ? error.message : "Network error fetching agent card"));
  }
}

export async function runProbe(uri: string) {
  const start = Date.now(), signal = AbortSignal.timeout(25_000);
  let category: keyof typeof probeNotes = "WORKING";
  try {
    await sendAgentMessage(await fetchCard(uri, signal, true), "Hello, what can you do?", crypto.randomUUID(), signal, "probe");
  } catch (error) {
    const status = error instanceof ApiError ? error.status : null;
    const message = error instanceof Error ? error.message : "";
    if (signal.aborted) category = "TIMEOUT";
    else if (error instanceof AgentNetworkError) category = error.category;
    else if (message.includes("does not use HTTPS")) category = "INSECURE_TRANSPORT";
    else if (message.includes("not publicly reachable")) category = "BLOCKED";
    else if (/no compatible transport/i.test(message)) category = "NO_TRANSPORTS";
    else if (/unsupported.*version/i.test(message)) category = "VERSION";
    else if (error && typeof error === "object" && "code" in error && error.code === -32601) category = "METHOD";
    else if (error && typeof error === "object" && "code" in error && error.code === -32602) category = "INPUT";
    else if (error && typeof error === "object" && "code" in error && error.code === -32603)
      category = message.includes("authentication_error") ? "AUTH_BACKEND" : "INTERNAL";
    else if (status && String(status) in probeNotes) category = String(status) as keyof typeof probeNotes;
    else if (error instanceof SyntaxError) category = "BAD_JSON";
    else if (error instanceof TypeError) category = "BAD_RESPONSE";
    else category = "OTHER";
  }
  return { category, passed: category === "WORKING", response_ms: category === "INSECURE_TRANSPORT" ? null : Date.now() - start,
    note: probeNotes[category] };
}

function probeColumns(probe: Awaited<ReturnType<typeof runProbe>>) {
  // The schema's historic taxonomy lacks the non-probe reason. Preserve it
  // in the note and leave task evidence unset when no request was sent.
  if (probe.category === "INSECURE_TRANSPORT") return {
    task_conformance_category: null, task_conformance_passed: null,
    task_conformance_checked_at: null, task_conformance_response_ms: null,
  };
  return {
    task_conformance_category: probe.category, task_conformance_passed: Number(probe.passed),
    task_conformance_checked_at: timestamp(), task_conformance_response_ms: probe.response_ms,
  };
}

const load = (db: D1Database, id: string) => db.prepare("SELECT * FROM agents WHERE id = ?").bind(id).first<AgentRow>();

async function cardReply(db: D1Database, id: string, status: string | null, code: number) {
  if (status && held.has(status)) return pending(id);
  const agent = await getAgent(db, id);
  if (!agent) throw new ApiError(409, conflict);
  return Response.json(agent, { status: code });
}

async function applyCard(env: Env, row: AgentRow, uri: string, card: Card, client?: string, restoreMs?: number) {
  const record = cardRecord(card, uri, row.author);
  const review = await assess(env.DB, env.JEV_API_KEY, record, card, row, client);
  const restore = restoreMs !== undefined;
  if (review || restore) {
    const cols: Record<string, string | number | null> = review ? { ...cardColumns(record), ...review } : {};
    if (restore) {
      cols.hidden = 0;
      cols.review_revision = row.review_revision + 1;
    }
    const update = env.DB.prepare(`UPDATE agents SET ${Object.keys(cols).map(name => name + " = ?").join(", ")}
      WHERE id = ? AND review_revision = ? AND hidden = ? RETURNING id`)
      .bind(...Object.values(cols), row.id, row.review_revision, row.hidden);
    const updated = restore
      ? (await env.DB.batch([
        env.DB.prepare(`INSERT INTO health_checks (agent_id,status_code,response_time_ms,success,source)
          SELECT id,200,?,1,'admin' FROM agents WHERE id = ? AND review_revision = ? AND hidden = 1`)
          .bind(restoreMs, row.id, row.review_revision),
        update,
      ]))[1].results[0]
      : await update.first();
    if (!updated) throw new ApiError(409, conflict);
  }
  return review ? review.review_status : row.review_status;
}

interface Registration {
  wellKnownURI: string;
  author?: string | null;
}

export async function preview(env: Env, request: Request, body: Registration) {
  const uri = validCardUri(body.wellKnownURI, true);
  await meterClient(env.DB, request, "preview");
  const card = await submittedCard(uri);
  const agent = cardRecord(card, uri, body.author || "Unknown");
  const errors = validateCard(card, true);
  return Response.json({ agent: { ...agent, conformance: null, conformance_errors: null },
    evidence: { fetched: true, conformant: !errors.length, errors } });
}

export async function register(env: Env, request: Request, body: Registration, requireCardPath: boolean) {
  const db = env.DB, client = clientKey(request);
  const uri = validCardUri(body.wellKnownURI, requireCardPath);
  await meterClient(db, request, "submit");
  await meter(db, jevLimits(client), 0);
  const hostname = new URL(uri).hostname;
  const listed = await db.prepare(`SELECT * FROM agents WHERE well_known_uri = ?1
    OR (hidden = 0 AND well_known_uri LIKE ?2) ORDER BY (well_known_uri = ?1) DESC LIMIT 1`)
    .bind(uri, `%://${hostname}/%`).first<AgentRow>();
  if (listed) checkRefresh(listed);
  await meter(db, listed ? refresh(listed.id) : registration(), 1);
  const card = await submittedCard(uri);
  const record = cardRecord(card, uri, body.author || "Unknown");
  const duplicateRows = await db.prepare(`SELECT * FROM agents WHERE hidden = 0 AND
    (rtrim(url,'/') = rtrim(?,'/') OR (lower(trim(name)) = lower(trim(?)) AND lower(trim(author)) = lower(trim(?)))) LIMIT 2`)
    .bind(record.url, record.name, record.author).all<AgentRow>();
  const matches = new Map([...(listed ? [listed] : []), ...duplicateRows.results].map(row => [row.id, row]));
  if (matches.size > 1) throw new ApiError(409, "This card matches more than one existing listing; open an issue so a maintainer can resolve it.");
  const existing = matches.values().next().value;
  if (existing) {
    checkRefresh(existing);
    if (!listed) await meter(db, refresh(existing.id), 1);
    if (existing.well_known_uri !== uri) await proveMove(existing, uri);
    return cardReply(db, existing.id, await applyCard(env, existing, uri, card, client), 200);
  }

  const probe = await runProbe(uri);
  if (["NO_TRANSPORTS", "VERSION", "BLOCKED"].includes(probe.category)) throw new ApiError(400, probe.note);
  const review = await assess(db, env.JEV_API_KEY, record, card, undefined, client);
  const id = crypto.randomUUID();
  const columns = { id, ...cardColumns(record), ...review,
    ...probeColumns(probe), maintainer_notes: probe.note };
  try {
    const inserted = await db.prepare(`INSERT INTO agents (${Object.keys(columns).join(", ")})
      SELECT ${Object.keys(columns).map(() => "?").join(", ")}
      WHERE NOT EXISTS (SELECT 1 FROM agents WHERE well_known_uri = ? OR
        (hidden = 0 AND (rtrim(url,'/') = rtrim(?,'/') OR
         (lower(trim(name)) = lower(trim(?)) AND lower(trim(author)) = lower(trim(?)))))) RETURNING id`)
      .bind(...Object.values(columns), uri, record.url, record.name, record.author).first();
    if (!inserted) throw new ApiError(409, "An agent already owns this listing");
  } catch (error) {
    if (error instanceof ApiError) throw error;
    throw new ApiError(500, "Failed to create agent");
  }
  return cardReply(db, id, review?.review_status ?? null, 201);
}

function checkRefresh(row: AgentRow) {
  if (row.hidden || row.review_status === "rejected")
    throw new ApiError(409, "This listing cannot be refreshed through registration.");
}

async function proveMove(row: AgentRow, uri: string) {
  const next = new URL(uri);
  if (next.protocol === "https:" && !next.port && !next.search && !next.hash && rootPaths.includes(next.pathname)) {
    try {
      const oldCard = normalizeCard(await fetchCard(row.well_known_uri, AbortSignal.timeout(15_000)));
      const previous = new URL(endpoint(oldCard));
      if (!previous.username && !previous.password && previous.origin === next.origin) return;
    } catch { /* An unavailable card cannot establish ownership. */ }
  }
  throw new ApiError(409, `This agent is already listed (id=${row.id}) with wellKnownURI ${row.well_known_uri}. A listing moves only to the root card (/.well-known/agent-card.json or /.well-known/agent.json) on the host of the endpoint that the card at the registered URL declares. Update that card's url, or open an issue.`);
}

export async function changeAgent(env: Env, id: string, method: string, body: Card) {
  const db = env.DB, stored = await load(db, id);
  if (!stored || stored.hidden) throw missingAgent();
  if (method === "DELETE") {
    await db.prepare("UPDATE agents SET hidden = 1, review_revision = review_revision + 1 WHERE id = ?").bind(id).run();
    return new Response(null, { status: 204 });
  }
  await meter(db, jevLimits(), 0);
  const next = typeof body.wellKnownURI === "string" && body.wellKnownURI ? body.wellKnownURI : stored.well_known_uri;
  const uri = validCardUri(next, next !== stored.well_known_uri);
  if (uri !== stored.well_known_uri) {
    const owner = await db.prepare("SELECT id, well_known_uri, name FROM agents WHERE id != ? AND (well_known_uri = ? OR (hidden = 0 AND well_known_uri LIKE ?)) LIMIT 1")
      .bind(id, uri, `%://${new URL(uri).hostname}/%`).first<{id: string; well_known_uri: string; name: string}>();
    if (owner) throw new ApiError(409, owner.well_known_uri === uri
      ? `That wellKnownURI is already registered to a different agent (id=${owner.id}).`
      : `An agent from this host is already registered: '${owner.name}' (id=${owner.id}).`);
  }
  return cardReply(db, id, await applyCard(env, stored, uri, await submittedCard(uri)), 200);
}

export async function restoreAgent(env: Env, id: string) {
  const db = env.DB, row = await load(db, id);
  if (!row?.hidden) throw new ApiError(404, "No hidden agent with this id");
  await meter(db, jevLimits(), 0);
  const start = Date.now();
  let card;
  try { card = await submittedCard(row.well_known_uri); }
  catch (error) { throw new ApiError(409, `The agent's card is not reachable, so it stays hidden: ${(error as Error).message}`); }
  const status = await applyCard(env, row, row.well_known_uri, card, undefined, Date.now() - start);
  return Response.json({ id, hidden: false, public: !status || !held.has(status) });
}

export async function reviewAgent(db: D1Database, id: string, decision: "approve" | "reject", hash: string) {
  const next = decision === "approve" ? "approved" : "rejected";
  const allowed = decision === "approve" ? "review_status IN ('pending','flagged')" : "review_status IS NOT 'rejected'";
  const [audit, update] = await db.batch([
    db.prepare(`INSERT INTO admin_actions (agent_id, action, previous_status, card_sha256)
      SELECT id, ?1, review_status, ?3 FROM agents WHERE id = ?2 AND jev_card_sha256 = ?3 AND ${allowed}`)
      .bind(decision, id, hash),
    db.prepare(`UPDATE agents SET review_status = ?1,
      review_approved_sha256 = CASE WHEN ?1 = 'approved' THEN ?3 ELSE review_approved_sha256 END,
      review_revision = review_revision + 1 WHERE id = ?2 AND jev_card_sha256 = ?3 AND ${allowed} RETURNING id`)
      .bind(next, id, hash),
  ]);
  const updated = audit.meta.changes === 1 && update.results.length === 1;
  if (!updated) throw new ApiError(409, "Agent cannot take this decision (already decided, not queued for approval, or unscored), or its card changed since this review");
  return Response.json({ id, review_status: next });
}

export async function flagAgent(db: D1Database, request: Request, id: string, reason: string, details: string | null) {
  checkStoredText(details);
  await meterClient(db, request, "flag");
  if (!await load(db, id)) throw new ApiError(500, "Internal server error");
  await db.batch([
    db.prepare("INSERT INTO agent_flags (agent_id,reason,ip_address,details) VALUES (?,?,?,?)").bind(id, reason, clientAddress(request), details),
    db.prepare("UPDATE agents SET flag_count = flag_count + 1 WHERE id = ?").bind(id),
  ]);
  return Response.json({ message: "Flag recorded" }, { status: 201 });
}

export async function checkAgent(db: D1Database, request: Request, id: string) {
  await meterClient(db, request, "recheck");
  const row = await db.prepare(`SELECT * FROM agents WHERE id = ? AND ${visible}`).bind(id).first<AgentRow>();
  if (!row) throw missingAgent();
  await meter(db, recheck(id), 1);
  const result = await runProbe(row.well_known_uri);
  await probeUpdate(db, row, result).run();
  const { note, ...task_conformance } = result;
  return Response.json({ id, task_conformance, note });
}

export function probeUpdate(db: D1Database, row: AgentRow, result: Awaited<ReturnType<typeof runProbe>>, scheduledAt?: string) {
  const columns = probeColumns(result);
  // Use the daily slot so normal queue latency never skips the next day.
  if (scheduledAt && columns.task_conformance_checked_at) columns.task_conformance_checked_at = scheduledAt;
  const current = row.maintainer_notes?.trim();
  const recovery = !!current && (Object.values(probeNotes).includes(current) ||
    current === "Agent's gRPC/protobuf response includes a field not defined in the A2A schema. Align response with the latest A2A spec.");
  return db.prepare(`UPDATE agents SET ${Object.keys(columns).map(key => key + " = ?").join(", ")},
    maintainer_notes = CASE WHEN ? AND maintainer_notes IS ? THEN ? ELSE maintainer_notes END
    WHERE id = ? AND review_revision = ? AND hidden = 0 AND task_conformance_checked_at IS ?`)
    .bind(...Object.values(columns), Number(recovery), row.maintainer_notes, result.note, row.id, row.review_revision, row.task_conformance_checked_at);
}

function partsText(parts: Part[] = []) {
  return parts.map(part => part.content?.$case === "text" ? part.content.value : "").join("");
}

export async function chat(db: D1Database, request: Request, id: string, message: string, suppliedContext?: string) {
  await meterClient(db, request, "chat");
  const agent = await getAgent(db, id);
  if (!agent) throw missingAgent();
  agentUrl(agent.url, false);
  if (agent.transport !== "https") throw new ApiError(400, plainHttp);
  const context_id = suppliedContext || crypto.randomUUID(), start = Date.now();
  const signal = AbortSignal.timeout(60_000);
  let response: string;
  try {
    let card;
    try { card = await fetchCard(agent.wellKnownURI, signal, true); }
    catch (error) {
      if (signal.aborted) throw error;
      throw new ApiError(502, "Could not load agent card: " + (error instanceof ApiError ? error.message : "no data"));
    }
    const result = await sendAgentMessage(card, message, context_id, signal);
    response = "parts" in result ? partsText(result.parts)
      : result.artifacts.map(item => partsText(item.parts)).join("") || partsText(result.status?.message?.parts)
        || [...result.history].reverse().filter(item => item.role === Role.ROLE_AGENT).map(item => partsText(item.parts)).find(Boolean)
        || `Task ${TaskState[result.status?.state ?? 0]}`;
  } catch (error) {
    const failure = signal.aborted ? new ApiError(504, "Agent request timed out")
      : error instanceof ApiError ? error : new ApiError(502, "Agent returned an unexpected error");
    await db.prepare("INSERT INTO health_checks (agent_id,status_code,response_time_ms,success,error_message,source) VALUES (?,?,?,0,?,'chat')")
      .bind(id, failure.status, Date.now() - start, failure.message).run();
    throw failure;
  }
  if (response && !response.startsWith("Task TASK_STATE_"))
    await db.prepare("UPDATE agents SET last_chat_success_at = ? WHERE id = ?").bind(timestamp(), id).run().catch(() => {});
  return Response.json({ response: response || "No response", context_id });
}
