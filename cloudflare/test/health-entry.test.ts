import { applyD1Migrations, createExecutionContext, createMessageBatch, createScheduledController, getQueueResult } from "cloudflare:test";
import { env } from "cloudflare:workers";
import { afterEach, beforeAll, beforeEach, expect, test, vi } from "vitest";
import health from "../src/health-entry";
import type { HealthJob } from "../src/health-worker";

const id = "12345678-0000-4000-9000-000000000001";
const name = "a2a-registry-health";
const slot = Math.floor(Date.now() / 1_800_000) * 1_800_000;
const day = 86_400_000;
const daily = Math.floor((Date.now() - 900_000) / day) * day + 900_000;
const cards = { kind: "cards" as const, scheduledTime: slot, ids: [id] };
const batch = (job: HealthJob, queue = name) => createMessageBatch(queue, [{
  id: "fixture", timestamp: Date.now(), attempts: 1, body: job,
}]);
const jobs: HealthJob[] = [];
const enabled = {
  DB: env.DB, JEV_API_KEY: "synthetic", HEALTH_ENABLED: "1", WRITE_FENCE: "0",
  HEALTH_QUEUE: { async sendBatch(messages: MessageSendRequest<HealthJob>[]) {
    jobs.push(...messages.map(message => message.body));
  } } as Queue<HealthJob>,
};

beforeAll(() => applyD1Migrations(env.DB, env.TEST_MIGRATIONS));
beforeEach(async () => {
  jobs.length = 0;
  vi.spyOn(globalThis, "fetch").mockImplementation(async () => new Response(null, { status: 503 }));
  await env.DB.prepare("DELETE FROM agents").run();
  await env.DB.prepare(`INSERT INTO agents (id,protocol_version,name,description,author,well_known_uri,
    url,version,capabilities,default_input_modes,default_output_modes,skills) VALUES
    (?, '1','test','demo','author','https://fixture.example/card','https://fixture.example/','1','{}','[]','[]','[]')`)
    .bind(id).run();
});
afterEach(() => vi.restoreAllMocks());

test("no HTTP, and a missing or paused activation never probes, produces or acknowledges", async () => {
  expect(health).not.toHaveProperty("fetch");
  for (const binding of [{}, { ...enabled, WRITE_FENCE: "1" }, { ...enabled, HEALTH_ENABLED: undefined },
    { ...enabled, WRITE_FENCE: undefined }]) {
    await health.scheduled(createScheduledController({ cron: "*/30 * * * *", scheduledTime: slot }), binding);
    const delivery = batch(cards);
    await health.queue(delivery, binding);
    expect(await getQueueResult(delivery, createExecutionContext())).toMatchObject({
      explicitAcks: [], retryBatch: { retry: true },
    });
  }
  expect(jobs).toHaveLength(0);
  expect(fetch).not.toHaveBeenCalled();
});

test("only configured UTC slots produce card checks, maintenance and task probes", async () => {
  const event = createScheduledController({ cron: "*/30 * * * *", scheduledTime: slot });
  await expect(health.scheduled(event, { ...enabled, JEV_API_KEY: "" })).rejects.toThrow("bindings");
  await expect(health.scheduled(createScheduledController({ cron: "* * * * *" }), enabled)).rejects.toThrow("schedule");
  await health.scheduled(event, enabled);
  await health.scheduled(createScheduledController({ cron: "15 0 * * *", scheduledTime: daily }), enabled);
  expect(jobs).toEqual([cards, { kind: "maintenance", scheduledTime: daily, ids: [] },
    { kind: "tasks", scheduledTime: daily, ids: [id] }]);
  expect(fetch).not.toHaveBeenCalled();
});

test("acknowledge a replay and expired jobs without repeating a probe or writing duplicate history", async () => {
  for (const job of [cards, cards, { ...cards, scheduledTime: slot - 1_800_000 }]) {
    const delivery = batch(job);
    await health.queue(delivery, enabled);
    expect(await getQueueResult(delivery, createExecutionContext())).toMatchObject({ explicitAcks: ["fixture"] });
  }
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(await env.DB.prepare("SELECT count(*) n FROM health_checks").first()).toEqual({ n: 1 });
  expect(await env.DB.prepare("SELECT checks FROM uptime_daily").first()).toEqual({ checks: 1 });
});

test("misrouted or invalid deliveries fail before outbound calls or destructive maintenance", async () => {
  for (const delivery of [batch(cards, name + "-dlq"), batch({ ...cards, ids: [id, id] }),
    batch({ ...cards, scheduledTime: slot + day }), batch({ ...cards, ids: ["invalid"] }),
    batch({ kind: "maintenance", scheduledTime: slot, ids: [] })]) {
    await expect(health.queue(delivery, enabled)).rejects.toThrow("Unexpected health delivery");
  }
  expect(fetch).not.toHaveBeenCalled();
});
