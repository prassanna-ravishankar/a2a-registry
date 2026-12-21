import { STATUS_CODES } from "node:http";
import categoryDefinitions from "./contracts/categories.json" with { type: "json" };

export const visible = "(hidden = 0 AND (review_status IS NULL OR review_status IN ('flagged', 'approved')))";
const day = 86_400_000;
export const timestamp = (ms = Date.now()) => new Date(ms).toISOString().replace(/Z$/, "000Z");
export const timeAgo = (days: number) => timestamp(Date.now() - days * day);
const naiveTime = () => timestamp().slice(0, -1);
export const categorySlugs = new Set(categoryDefinitions.map(({ slug }) => slug));

export interface AgentRow {
  id: string;
  protocol_version: string;
  name: string;
  description: string;
  author: string;
  well_known_uri: string;
  url: string;
  version: string;
  created_at: string;
  updated_at: string;
  hidden: number;
  flag_count: number;
  provider: string | null;
  documentation_url: string | null;
  icon_url: string | null;
  supports_authenticated_extended_card: number | null;
  security_requirements: string | null;
  security_schemes: string | null;
  capabilities: string;
  default_input_modes: string;
  default_output_modes: string;
  skills: string;
  conformance: number | null;
  conformance_errors: string | null;
  maintainer_notes: string | null;
  category: string | null;
  category_secondary: string | null;
  task_conformance_category: string | null;
  task_conformance_passed: number | null;
  task_conformance_checked_at: string | null;
  task_conformance_response_ms: number | null;
  last_chat_success_at: string | null;
  review_status: string | null;
  review_revision: number;
  review_approved_sha256: string | null;
  jev_card_sha256: string | null;
  jev_checked_at: string | null;
  uptime_percentage?: number;
  avg_response_time_ms?: number;
  last_health_check?: string | null;
  is_healthy?: number | null;
  worker_successes?: string;
  chat_errors?: string;
}

export function capabilities(raw: Record<string, unknown> = {}) {
  return {
    streaming: raw.streaming ?? false,
    pushNotifications: raw.pushNotifications ?? false,
    stateTransitionHistory: raw.stateTransitionHistory ?? false,
    extensions: raw.extensions ?? null,
  };
}

export function skill(raw: Record<string, unknown>) {
  return {
    id: raw.id, name: raw.name, description: raw.description,
    tags: raw.tags ?? [],
    examples: raw.examples === undefined ? [] : raw.examples,
    inputModes: raw.inputModes === undefined ? [] : raw.inputModes,
    outputModes: raw.outputModes === undefined ? [] : raw.outputModes,
  };
}

const bool = (value: number | null | undefined) => value == null ? null : Boolean(value);
const apiTime = (value: string | null | undefined) => value?.replace(/\.000000Z$/, "Z") ?? null;
const pyRound = (value: number) => value % 2 === .5 ? Math.floor(value) : Math.round(value);
const httpUrl = (value: string | null) => value && /^https?:\/\/[^/?#]+$/i.test(value) ? value + "/" : value;

export function agentHttpError(status: number) {
  return `Agent returned ${status} ${STATUS_CODES[status] ?? "Unknown"}`;
}

// Older checks may contain upstream response text, URLs or exception details.
// Only publish diagnostics whose entire content is controlled by the registry.
const publicDiagnostics = new Set([
  "Agent request timed out", "Agent unreachable", "Agent returned an unexpected error",
  "Health check timed out", "Agent card request failed", "Agent card endpoint did not return a JSON object",
  "Invalid agent URL", "Agent endpoint is not publicly reachable", "Agent redirect did not include a location",
  "Agent redirected the message request", "Too many redirects", "Agent returned an empty response",
  "Agent response exceeds the size limit", "Agent card must be a JSON object",
  "Agent endpoint does not use HTTPS. The registry only sends messages to agents over HTTPS.",
]);

function publicDiagnostic(message: string | null) {
  if (!message || publicDiagnostics.has(message) || /^Timeout after \d{1,9}ms$/.test(message)) return message;
  const status = /^Agent returned ([1-5]\d\d)\b/.exec(message);
  if (status) return agentHttpError(Number(status[1]));
  const prefix = "Could not load agent card: ";
  if (message.startsWith(prefix)) {
    const reason = message.slice(prefix.length);
    if (publicDiagnostics.has(reason) || /^(no data|HTTP [1-5]\d\d)$/.test(reason)) return message;
    return "Agent card request failed";
  }
  if (message.startsWith("Agent card endpoint returned ")) return "Agent card endpoint did not return a JSON object";
  return "Agent request failed";
}

export function publicAgent(row: AgentRow) {
  const uptime = row.uptime_percentage ?? null;
  const errors: string[] | null = row.conformance_errors ? JSON.parse(row.conformance_errors) : null;
  const status_notes: string[] = [];
  if (uptime !== null && uptime < 80)
    status_notes.push(`${uptime < 50 ? "Low" : "Degraded"} uptime: ${pyRound(uptime)}% in the last 24h`);
  const worker = JSON.parse(row.worker_successes ?? "[]") as number[];
  if (worker.length && !worker.some(Boolean)) status_notes.push("Consistently unreachable during health checks");
  const chat = (JSON.parse(row.chat_errors ?? "[]") as (string | null)[]).find(Boolean);
  if (chat) status_notes.push(`Returning errors when contacted by users (${publicDiagnostic(chat)})`);
  if (row.conformance === 0)
    status_notes.push(...(errors?.length ? errors.slice(0, 3).map(error => `A2A conformance: ${error}`) : ["Non-conformant with A2A spec"]));
  if (row.flag_count >= 3) status_notes.push(`Flagged by ${row.flag_count} users`);

  const provider = row.provider ? JSON.parse(row.provider) : null;
  return {
    protocolVersion: row.protocol_version, name: row.name, description: row.description, author: row.author,
    wellKnownURI: httpUrl(row.well_known_uri)!, url: httpUrl(row.url)!, version: row.version,
    provider: provider && { organization: provider.organization ?? null, url: httpUrl(provider.url ?? null) },
    documentationUrl: httpUrl(row.documentation_url), iconUrl: httpUrl(row.icon_url),
    supportsAuthenticatedExtendedCard: bool(row.supports_authenticated_extended_card),
    security: JSON.parse(row.security_requirements ?? "[]"), securitySchemes: JSON.parse(row.security_schemes ?? "{}"),
    capabilities: capabilities(JSON.parse(row.capabilities)),
    defaultInputModes: JSON.parse(row.default_input_modes) as string[],
    defaultOutputModes: JSON.parse(row.default_output_modes) as string[],
    skills: (JSON.parse(row.skills) as Record<string, unknown>[]).map(skill),
    conformance: bool(row.conformance), conformance_errors: errors,
    homepage: null, repository: null, license: null, pricing: null, contact: null,
    id: row.id, created_at: apiTime(row.created_at), updated_at: apiTime(row.updated_at),
    hidden: Boolean(row.hidden), flag_count: row.flag_count, maintainer_notes: row.maintainer_notes,
    category: row.category, category_secondary: row.category_secondary,
    uptime_percentage: uptime, avg_response_time_ms: row.avg_response_time_ms ?? null,
    last_health_check: apiTime(row.last_health_check), is_healthy: bool(row.is_healthy), status_notes,
    task_conformance: row.task_conformance_category && row.task_conformance_checked_at ? {
      category: row.task_conformance_category, passed: Boolean(row.task_conformance_passed),
      checked_at: apiTime(row.task_conformance_checked_at), response_ms: row.task_conformance_response_ms,
    } : null,
    transport: row.well_known_uri.startsWith("https:") && row.url.startsWith("https:") ? "https" : "http",
  };
}

export const last24 = "strftime('%Y-%m-%dT%H:%M:%f000Z','now','-24 hours')";
const currentChecks = `agent_id = a.id AND checked_at > ${last24}`;
const latest = `(SELECT success FROM health_checks WHERE ${currentChecks} ORDER BY checked_at DESC, id DESC LIMIT 1)`;
// Filter successes inside avg so SQLite uses the per-agent time index instead
// of scanning all recent successful checks for each listing.
const healthColumns = `
  coalesce((SELECT uptime FROM agent_health_24h WHERE agent_id = a.id AND oldest > ${last24}),
    (SELECT avg(success) * 100 FROM health_checks WHERE ${currentChecks}), 0) AS uptime_percentage,
  coalesce((SELECT latency FROM agent_health_24h WHERE agent_id = a.id AND oldest > ${last24}),
    (SELECT round(avg(CASE WHEN success = 1 THEN response_time_ms END)) FROM health_checks WHERE ${currentChecks}), 0) AS avg_response_time_ms,
  (SELECT max(checked_at) FROM health_checks WHERE ${currentChecks}) AS last_health_check,
  ${latest} AS is_healthy`;
const ranked = `CASE WHEN substr(a.maintainer_notes, 1, 16) = 'Verified working' THEN 0 ELSE 1 END,
  CASE WHEN uptime_percentage < 50 THEN 2 WHEN uptime_percentage < 80 THEN 1 ELSE 0 END,
  a.created_at DESC, a.id`;

export interface Filters {
  limit: number;
  offset: number;
  sort: "ranked" | "created";
  search?: string;
  skill?: string;
  capability?: string;
  author?: string;
  conformance?: string;
  healthy?: boolean;
  task_verified?: boolean;
  category?: string;
}

// Large pages can briefly saturate D1's response budget. Retry the
// read-only count and page together. Never replay a mutation or a request.
async function readListing(db: D1Database, count: D1PreparedStatement, page: D1PreparedStatement) {
  const delays = [400, 1400, 3000];
  for (let attempt = 0; ; attempt++) {
    try {
      return await db.batch<AgentRow & { n: number }>([count, page]);
    } catch (error) {
      if (!(error instanceof Error) || attempt >= delays.length) throw error;
      const message = error.message + " " + String(error.cause);
      if (!/D1_ERROR/i.test(message) || !/overloaded/i.test(message)) throw error;
      const delay = delays[attempt] * (1 + Math.random() * 0.2);
      await new Promise(resolve => setTimeout(resolve, delay));
    }
  }
}

export async function listAgents(db: D1Database, filters: Filters) {
  const { limit, offset, sort, search, skill, capability, author, conformance, healthy, task_verified, category } = filters;
  if (capability && !["streaming", "pushNotifications", "stateTransitionHistory"].includes(capability))
    return { agents: [], total: 0, limit, offset, sort };
  const clauses = [visible];
  const params: (number | string)[] = [];
  const bind = (value: string | number) => `?${params.push(value)}`;
  if (skill) clauses.push(`EXISTS (SELECT 1 FROM json_each(a.skills) s, json_each(s.value, '$.tags') t WHERE t.value = ${bind(skill)})`);
  if (capability) clauses.push(`json_extract(a.capabilities, ${bind("$." + capability)}) = 1`);
  if (author) clauses.push(`a.author LIKE ${bind("%" + author + "%")} ESCAPE char(92)`);
  if (search) {
    const term = bind("%" + search + "%");
    const fields = ["a.name", "a.description", "a.author", "a.well_known_uri", "a.url"].map(field => `${field} LIKE ${term} ESCAPE char(92)`);
    clauses.push(`(${fields.join(" OR ")} OR EXISTS (
      SELECT 1 FROM json_each(a.skills) s WHERE json_extract(s.value,'$.name') LIKE ${term} ESCAPE char(92)
      OR json_extract(s.value,'$.description') LIKE ${term} ESCAPE char(92)
      OR EXISTS (SELECT 1 FROM json_each(s.value,'$.tags') t WHERE t.value LIKE ${term} ESCAPE char(92))
    ))`);
  }
  if (conformance === "standard") clauses.push("conformance = 1");
  if (conformance === "non-standard") clauses.push("conformance IS NOT 1");
  if (category) {
    const slug = bind(category);
    clauses.push(`(category = ${slug} OR category_secondary = ${slug})`);
  }
  if (healthy !== undefined) clauses.push(`${latest} IS ${healthy ? "" : "NOT "}1`);
  if (task_verified !== undefined) clauses.push(`task_conformance_passed IS ${task_verified ? "" : "NOT "}1`);
  const where = clauses.join(" AND ");
  const count = db.prepare(`SELECT count(*) AS n FROM agents a WHERE ${where}`).bind(...params);
  const limitParam = bind(limit), offsetParam = bind(offset);
  const order = sort === "created" ? "a.created_at, a.id" : ranked;
  const page = db.prepare(`SELECT a.*, ${healthColumns} FROM agents a WHERE ${where}
    ORDER BY ${order} LIMIT ${limitParam} OFFSET ${offsetParam}`).bind(...params);
  const [counts, rows] = await readListing(db, count, page);
  return { agents: rows.results.map(publicAgent), total: counts.results[0].n, limit, offset, sort };
}

export async function snapshotAgents(db: D1Database) {
  const rows = await db.prepare(`SELECT a.*, ${healthColumns} FROM agents a
    WHERE ${visible} ORDER BY ${ranked}`).all<AgentRow>();
  return rows.results.map(publicAgent);
}

export async function getAgent(db: D1Database, id: string) {
  const row = await db.prepare(`SELECT a.*, ${healthColumns},
    (SELECT json_group_array(success) FROM (
      SELECT success FROM health_checks WHERE agent_id = a.id AND source = 'worker'
      ORDER BY checked_at DESC, id DESC LIMIT 5)) AS worker_successes,
    (SELECT json_group_array(error_message) FROM (
      SELECT error_message FROM health_checks WHERE agent_id = a.id AND source = 'chat' AND success = 0
      AND checked_at > ?2 AND (a.last_chat_success_at IS NULL OR checked_at > a.last_chat_success_at)
      ORDER BY checked_at DESC, id DESC LIMIT 10)) AS chat_errors
    FROM agents a WHERE id = ?1 AND ${visible}`).bind(id, timeAgo(7)).first<AgentRow>();
  return row ? publicAgent(row) : null;
}

export async function categories(db: D1Database) {
  const rows = await db.prepare(`SELECT slug, count(*) AS n FROM (
    SELECT id, category AS slug FROM agents WHERE ${visible}
    UNION SELECT id, category_secondary FROM agents WHERE ${visible}
  ) WHERE slug IS NOT NULL GROUP BY slug`).all<{slug: string; n: number}>();
  const counts = new Map(rows.results.map(({ slug, n }) => [slug, n]));
  return categoryDefinitions.map(category => ({ ...category, agent_count: counts.get(category.slug) ?? 0 }));
}

const healthAggregate = `count(*) AS total_checks, count(*) FILTER (WHERE success = 1) AS successful_checks,
  coalesce(avg(success) * 100, 0) AS uptime_percentage,
  coalesce(round(avg(response_time_ms) FILTER (WHERE success = 1)), 0) AS avg_response_time_ms,
  max(checked_at) AS last_check`;

interface HealthAggregate {
  total_checks: number;
  successful_checks: number;
  uptime_percentage: number;
  avg_response_time_ms: number;
  last_check: string;
}

export async function health(db: D1Database, id: string) {
  const row = await db.prepare(`SELECT ${healthAggregate} FROM health_checks WHERE agent_id = ?1 AND checked_at > ${last24}
    AND EXISTS (SELECT 1 FROM agents WHERE id = ?1 AND ${visible})`)
    .bind(id).first<HealthAggregate>();
  return row?.total_checks ? { agent_id: id, ...row, last_check: apiTime(row.last_check), is_healthy: row.successful_checks > 0 } : null;
}

interface HealthPoint {
  id: number; agent_id: string; checked_at: string; status_code: number | null;
  response_time_ms: number | null; success: number; error_message: string | null;
}

// Keep the cutoff strictly exclusive, including microseconds. Only its
// partial UTC day needs raw samples. Later days include checks through now.
function uptimeCounts(filter: string, cutoff: string) {
  return `SELECT agent_id, sum(checks) AS total_checks, sum(successes) AS successful_checks,
      1.0 * sum(successes) / sum(checks) * 100 AS uptime_percentage,
      coalesce(round(1.0 * sum(elapsed) / sum(timed)), 0) AS avg_response_time_ms,
      (SELECT max(checked_at) FROM health_checks WHERE agent_id = parts.agent_id) AS last_check
    FROM (
      SELECT agent_id, checks, successes, timed, elapsed FROM uptime_daily
      WHERE ${filter} AND day > substr(${cutoff}, 1, 10)
      UNION ALL
      SELECT agent_id, count(*), sum(success), count(latency), coalesce(sum(latency), 0)
      FROM uptime_samples
      WHERE ${filter} AND checked_at > ${cutoff}
        AND checked_at < date(substr(${cutoff}, 1, 10), '+1 day')
      GROUP BY agent_id
    ) AS parts GROUP BY agent_id`;
}

export async function uptime(db: D1Database, id: string, period_days: number) {
  const cutoff = timeAgo(period_days);
  const filter = `agent_id = ?1 AND EXISTS (SELECT 1 FROM agents WHERE id = ?1 AND ${visible})`;
  const aggregate = db.prepare(uptimeCounts(filter, "?2")).bind(id, cutoff);
  const recent = db.prepare(`SELECT id, agent_id, checked_at, status_code, response_time_ms, success, error_message
    FROM health_checks WHERE ${filter} AND checked_at > ?2 ORDER BY checked_at DESC, id DESC LIMIT 100`).bind(id, cutoff);
  const result = await db.batch([aggregate, recent]);
  const row = result[0].results[0] as unknown as HealthAggregate;
  if (!row?.total_checks) return null;
  const history = (result[1].results as unknown as HealthPoint[])
    .map(point => ({ ...point, checked_at: apiTime(point.checked_at), success: Boolean(point.success),
      error_message: publicDiagnostic(point.error_message) }));
  return { agent_id: id, period_days, ...row, last_check: apiTime(row.last_check),
    failed_checks: row.total_checks - row.successful_checks, history };
}

export async function uptimeSummaries(db: D1Database, ids: string[], period_days: number) {
  if (!ids.length) return {};
  // Group the aggregate and cap the per-agent history in SQL. Bind at most
  // 50 IDs per statement to stay below D1's 100-parameter limit.
  const cutoff = timeAgo(period_days);
  const statements = [];
  for (let offset = 0; offset < ids.length; offset += 50) {
    const batch = ids.slice(offset, offset + 50);
    const idsFilter = `agent_id IN (${batch.map((_, index) => "?" + (index + 2)).join(",")})`;
    statements.push(db.prepare(`
      WITH counts AS (${uptimeCounts(idsFilter, "?1")})
      SELECT counts.*, (SELECT json_group_array(json_object('checked_at', checked_at, 'success', success))
        FROM (SELECT checked_at, success FROM health_checks
          WHERE agent_id = counts.agent_id AND checked_at > ?1 ORDER BY checked_at DESC, id DESC LIMIT 100)
      ) AS history FROM counts`).bind(cutoff, ...batch));
  }
  const results = await db.batch<HealthAggregate & { agent_id: string; history: string }>(statements);
  return Object.fromEntries(results.flatMap(result => result.results).map(({ agent_id, history, ...row }) => [
    agent_id, { ...row, last_check: apiTime(row.last_check), period_days,
      failed_checks: row.total_checks - row.successful_checks,
      history: (JSON.parse(history) as Pick<HealthPoint, "checked_at" | "success">[])
        .map(point => ({ checked_at: apiTime(point.checked_at), success: Boolean(point.success) })),
    },
  ]));
}

export async function skillCounts(db: D1Database, limit: number) {
  const rows = await db.prepare(`SELECT json_extract(s.value, '$.id') AS id, count(*) AS count
    FROM agents a, json_each(a.skills) s WHERE ${visible} AND json_extract(s.value, '$.id') IS NOT NULL
    GROUP BY 1 ORDER BY count DESC, id LIMIT ?`).bind(limit).all<{ id: string; count: number }>();
  return rows.results;
}

export async function stats(db: D1Database, visibleOnly = false) {
  const overview = await db.prepare(`SELECT count(*) total_agents,
    count(*) FILTER (WHERE id IN (SELECT agent_id FROM health_checks WHERE checked_at > ?1 AND success = 1)) healthy_agents,
    count(*) FILTER (WHERE created_at > ?2) new_agents_this_week,
    count(*) FILTER (WHERE created_at > ?3) new_agents_this_month,
    (SELECT count(DISTINCT json_extract(s.value, '$.id')) FROM agents, json_each(skills) s WHERE ${visible}) total_skills,
    (SELECT coalesce(round(avg(response_time_ms)), 0) FROM health_checks WHERE checked_at > ${last24} AND success = 1
      ${visibleOnly ? `AND agent_id IN (SELECT id FROM agents WHERE ${visible})` : ""}) avg_response_time_ms
    FROM agents WHERE ${visible}`).bind(timeAgo(1 / 24), timeAgo(7), timeAgo(30)).first<{
      total_agents: number; healthy_agents: number; new_agents_this_week: number;
      new_agents_this_month: number; total_skills: number; avg_response_time_ms: number;
    }>();
  return { ...overview!, health_percentage: overview!.total_agents ? overview!.healthy_agents / overview!.total_agents * 100 : 0,
    trending_skills: await skillCounts(db, 10), generated_at: naiveTime() };
}

export async function registrySnapshot(db: D1Database, listing?: Awaited<ReturnType<typeof snapshotAgents>>) {
  const agents = listing ?? await snapshotAgents(db);
  return {
    generated_at: timestamp(),
    total: agents.length,
    agents,
    uptime: await uptimeSummaries(db, agents.map(agent => agent.id), 30),
    stats: await stats(db, listing !== undefined),
    categories: await categories(db),
  };
}
