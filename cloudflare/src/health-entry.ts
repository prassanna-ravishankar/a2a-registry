import { queue, scheduled, type HealthJob } from "./health-worker";
import type { Env } from "./writes";

type Bindings = Partial<Env> & { HEALTH_ENABLED?: string; HEALTH_QUEUE?: Queue<HealthJob> };

function active(env: Bindings): env is Env & { HEALTH_QUEUE: Queue<HealthJob> } {
  return env.WRITE_FENCE === "0" && env.HEALTH_ENABLED === "1" &&
    Boolean(env.DB && env.HEALTH_QUEUE && env.JEV_API_KEY?.trim());
}

function slotFor(time: number) {
  if (!Number.isSafeInteger(time) || time <= 0 || time > Date.now() + 60_000) return;
  const slot = new Date(time);
  if (slot.getUTCHours() === 0 && slot.getUTCMinutes() === 15) return "15 0 * * *";
  if (slot.getUTCMinutes() % 30 === 0) return "*/30 * * * *";
}

// Reject malformed or future maintenance jobs before they can prune history.
// Old but well-formed deliveries are expired by the shared consumer.
function valid(job: HealthJob) {
  if (!job || !Array.isArray(job.ids)) return false;
  const cron = slotFor(job.scheduledTime);
  if (job.kind === "maintenance") return cron === "15 0 * * *" && job.ids.length === 0;
  if (job.kind !== "tasks" && job.kind !== "cards") return false;
  if (cron !== (job.kind === "tasks" ? "15 0 * * *" : "*/30 * * * *")) return false;
  return job.ids.length > 0 && job.ids.length <= 25 && new Set(job.ids).size === job.ids.length &&
    job.ids.every(id => typeof id === "string" && /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/.test(id));
}

// No fetch handler. The API deployment and this Worker have separate fences.
export default {
  async scheduled(event: ScheduledController, env: Bindings) {
    if (env.WRITE_FENCE !== "0" || env.HEALTH_ENABLED !== "1") return;
    if (!active(env)) throw new Error("Missing health bindings");
    if (slotFor(event.scheduledTime) !== event.cron) throw new Error("Unexpected health schedule");
    await scheduled(event, env);
  },
  async queue(batch: MessageBatch<HealthJob>, env: Bindings) {
    if (!active(env)) {
      batch.retryAll({ delaySeconds: 300 });
      return;
    }
    if (batch.queue !== "a2a-registry-health" || !batch.messages.every(message => valid(message.body))) {
      throw new Error("Unexpected health delivery");
    }
    await queue(batch, env);
  },
} satisfies ExportedHandler<Bindings, HealthJob>;
