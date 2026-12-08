import { env } from "cloudflare:workers";
import { applyD1Migrations } from "cloudflare:test";
import { beforeAll, expect, test } from "vitest";

const { DB } = env;

beforeAll(async () => {
  await applyD1Migrations(DB, env.TEST_MIGRATIONS);
});

test("imports existing records and allocates new IDs above the imported high-water mark", async () => {
  await DB.prepare(`INSERT INTO agents (
    id, protocol_version, name, description, author, well_known_uri, url,
    version, capabilities, default_input_modes, default_output_modes, skills
  ) VALUES ('agent', '0.3.0', 'Demo', '', '', 'https://example.test/card',
    'https://example.test', '1', '{}', '[]', '[]', '[]')`).run();

  expect(await DB.prepare("SELECT created_at FROM agents").first("created_at"))
    .toMatch(/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z$/);

  await DB.batch([
    DB.prepare("INSERT INTO health_checks (id, agent_id, checked_at, success) VALUES (100, 'agent', '2026-01-01T00:00:00.012345Z', 1)"),
    DB.prepare("INSERT INTO agent_flags (agent_id, ip_address) VALUES ('agent', '2001:db8::1')"),
    DB.prepare("INSERT INTO admin_actions (agent_id, action, card_sha256) VALUES ('agent', 'approve', 'hash')"),
  ]);
  await DB.prepare("DELETE FROM health_checks WHERE id = 100").run();
  expect(await DB.prepare("INSERT INTO health_checks (agent_id, success) VALUES ('agent', 0) RETURNING id, source").first())
    .toEqual({ id: 101, source: "worker" });
  await expect(DB.prepare("UPDATE agents SET skills = 'invalid JSON'").run()).rejects.toThrow(/constraint/i);
  await expect(DB.prepare("UPDATE agents SET review_status = 'invalid'").run()).rejects.toThrow(/constraint/i);

  await DB.prepare("DELETE FROM agents WHERE id = 'agent'").run();
  for (const table of ["health_checks", "agent_flags", "admin_actions"]) {
    expect(await DB.prepare(`SELECT count(*) AS count FROM ${table}`).first("count")).toBe(0);
  }
});

test("atomically enforces the fixed-window limit", async () => {
  const increment = DB.prepare(`INSERT INTO rate_limit_counters VALUES ('test', 100, 1)
    ON CONFLICT (scope, window_end) DO UPDATE SET used = used + 1
    WHERE used < 2 RETURNING used`);
  expect(await increment.first("used")).toBe(1);
  expect(await increment.first("used")).toBe(2);
  expect(await increment.first("used")).toBeNull();
});
