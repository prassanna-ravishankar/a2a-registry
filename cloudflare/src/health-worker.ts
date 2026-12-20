import { parseCardJson } from "./canonical";
import { normalizeCard, validateCard, type Card } from "./cards";
import { boundedJson, guardedFetch } from "./outbound";
import { last24, timestamp, visible, type AgentRow } from "./registry";
import { probeUpdate, runProbe, scheduledReview, type Env } from "./writes";

export interface HealthJob {
  kind: "cards" | "tasks" | "maintenance";
  scheduledTime: number;
  ids: string[];
}

const day = 86_400_000;
const halfHour = 1_800_000;

export async function scheduled(event: ScheduledController, env: Env & { HEALTH_QUEUE: Queue<HealthJob> }) {
  if (env.WRITE_FENCE === "1") return;
  const { scheduledTime, cron } = event;
  const daily = cron === "15 0 * * *";
  const jobs: HealthJob[] = [];
  if (daily) jobs.push({ kind: "maintenance", scheduledTime, ids: [] });
  // Midnight includes persistently failing listings for their daily retry.
  const retryDead = scheduledTime % day === 0;
  const eligible = daily ? `${visible} AND (task_conformance_checked_at IS NULL OR task_conformance_checked_at <= ?1)`
    : retryDead ? "hidden = 0" : `hidden = 0 AND id NOT IN (
      SELECT agent_id FROM health_checks WHERE checked_at > ?1
      GROUP BY agent_id HAVING count(*) >= 5 AND sum(success) = 0)`;
  const query = env.DB.prepare(`SELECT id FROM agents WHERE ${eligible} ORDER BY id`);
  const { results } = await (retryDead && !daily ? query : query.bind(timestamp(scheduledTime - day)))
    .all<{ id: string }>();
  for (let offset = 0; offset < results.length; offset += 25) {
    jobs.push({ kind: daily ? "tasks" : "cards", scheduledTime,
      ids: results.slice(offset, offset + 25).map(row => row.id) });
  }
  for (let offset = 0; offset < jobs.length; offset += 100) {
    await env.HEALTH_QUEUE.sendBatch(jobs.slice(offset, offset + 100).map(body => ({ body })));
  }
}

async function maintain(db: D1Database, scheduledTime: number) {
  const ago = (days: number) => timestamp(scheduledTime - days * day);
  // Any successful check, including a manual restore, vetoes automatic hiding.
  await db.batch([
    db.prepare(`UPDATE agents SET hidden = 1 WHERE hidden = 0 AND id IN (
      SELECT agent_id FROM health_checks WHERE checked_at > ?
      GROUP BY agent_id HAVING sum(success) = 0
        AND count(*) FILTER (WHERE source = 'worker') >= 5
        AND count(DISTINCT substr(checked_at,1,10)) FILTER (WHERE source = 'worker') >= 4
        AND min(checked_at) FILTER (WHERE source = 'worker') < ?
        AND max(checked_at) FILTER (WHERE source = 'worker') > ?
    )`).bind(ago(7), ago(6), ago(2)),
    db.prepare("DELETE FROM rate_limit_counters WHERE window_end <= ?").bind(Math.floor(scheduledTime / 1000)),
  ]);
  // Each deletion also maintains the uptime rollup. Keep individual writes bounded.
  for (;;) {
    const result = await db.prepare(`DELETE FROM health_checks WHERE id IN (
      SELECT id FROM health_checks WHERE checked_at < ? ORDER BY checked_at LIMIT 1000)`)
      .bind(ago(90)).run();
    if (!result.meta.changes) break;
  }
}

async function checkCard(uri: string) {
  const start = Date.now();
  const signal = AbortSignal.timeout(10_000);
  let status: number | null = null;
  let elapsed: number | undefined;
  try {
    const response = await guardedFetch(signal, false)(uri, {
      headers: { accept: "application/json", "user-agent": "A2A-Registry-HealthCheck/1.0" },
    });
    status = response.status;
    elapsed = Date.now() - start;
    if (!response.ok) {
      await response.body?.cancel();
      return { status, elapsed, errors: null, error: null };
    }
    const type = response.headers.get("content-type")?.split(";")[0].trim().toLowerCase();
    if (!type || !(type === "application/json" || type.endsWith("+json"))) {
      await response.body?.cancel();
      throw new Error("Non-JSON card");
    }
    const card = await boundedJson(response, parseCardJson);
    if (!card || typeof card !== "object" || Array.isArray(card)) throw new Error("Invalid card");
    const errors = validateCard(normalizeCard(card as Record<string, unknown>), true);
    return { status, elapsed, errors, error: null, card: card as Card };
  } catch {
    // Public history must never include raw network exceptions or response bodies.
    const error = signal.aborted ? "Health check timed out" : status === null
      ? "Agent card request failed" : "Agent card endpoint did not return a JSON object";
    return { status, elapsed: elapsed ?? Date.now() - start, errors: null, error };
  }
}

async function processJob(env: Env, job: HealthJob) {
  const { DB: db } = env;
  const { kind, scheduledTime, ids } = job;
  if (Date.now() >= scheduledTime + (kind === "cards" ? halfHour : day)) return;
  if (kind === "maintenance") return maintain(db, scheduledTime);
  // Resolve URLs from D1 at delivery, and skip work already committed on an earlier attempt.
  const due = kind === "tasks"
    ? `${visible} AND (task_conformance_checked_at IS NULL OR task_conformance_checked_at <= ?)`
    : `hidden = 0 AND NOT EXISTS (SELECT 1 FROM health_checks WHERE agent_id = agents.id
        AND source = 'worker' AND checked_at >= ?)`;
  const { results } = await db.prepare(`SELECT * FROM agents WHERE id IN (${ids.map(() => "?").join(",")}) AND ${due}`)
    .bind(...ids, timestamp(kind === "tasks" ? scheduledTime - day : scheduledTime)).all<AgentRow>();
  const writes: D1PreparedStatement[] = [];
  for (let offset = 0; offset < results.length; offset += 6) {
    await Promise.all(results.slice(offset, offset + 6).map(async row => {
      if (kind === "tasks") {
        if (/^https:\/\//i.test(row.well_known_uri) && /^https:\/\//i.test(row.url))
          writes.push(probeUpdate(db, row, await runProbe(row.well_known_uri), timestamp(scheduledTime)));
        return;
      }
      const result = await checkCard(row.well_known_uri);
      const current = `id = ? AND hidden = 0 AND well_known_uri = ? AND review_revision = ?
        AND NOT EXISTS (SELECT 1 FROM health_checks WHERE agent_id = agents.id
          AND source = 'worker' AND checked_at >= ?)`;
      const identity = [row.id, row.well_known_uri, row.review_revision, timestamp(scheduledTime)];
      if (result.errors !== null) {
        const errors = result.errors.length ? JSON.stringify(result.errors) : null;
        writes.push(db.prepare(`UPDATE agents SET conformance = ?, conformance_errors = ? WHERE ${current}
          AND (conformance IS NOT ? OR conformance_errors IS NOT ?)`)
          .bind(Number(!errors), errors, ...identity, Number(!errors), errors));
      }
      writes.push(db.prepare(`INSERT INTO health_checks
        (agent_id, checked_at, status_code, response_time_ms, success, error_message, source)
        SELECT id, ?, ?, ?, ?, ?, 'worker' FROM agents WHERE ${current}`)
        .bind(timestamp(), result.status, result.elapsed, Number(result.errors !== null), result.error, ...identity));
      if (result.card && /^https:\/\//i.test(row.well_known_uri)) {
        try {
          const review = await scheduledReview(env, row, result.card, result.errors.length === 0);
          if (review) writes.push(review);
        } catch (error) {
          // A malformed card or a depleted review budget cannot discard health evidence.
          console.warn("Scheduled review deferred", error instanceof Error ? error.name : "UnknownError");
        }
      }
    }));
  }
  if (!writes.length) return;
  if (kind === "cards") {
    writes.push(db.prepare(`INSERT OR REPLACE INTO agent_health_24h
      SELECT agent_id, min(checked_at), avg(success) * 100,
        coalesce(round(avg(response_time_ms) FILTER (WHERE success = 1)), 0)
      FROM health_checks WHERE agent_id IN (${ids.map(() => "?").join(",")}) AND checked_at > ${last24}
      GROUP BY agent_id`).bind(...ids));
  }
  await db.batch(writes);
}

export async function queue(batch: MessageBatch<HealthJob>, env: Env) {
  // Cover deliveries racing a consumer pause without acknowledging their work.
  if (env.WRITE_FENCE === "1") {
    batch.retryAll({ delaySeconds: 300 });
    return;
  }
  for (const message of batch.messages) {
    await processJob(env, message.body);
    message.ack();
  }
}
