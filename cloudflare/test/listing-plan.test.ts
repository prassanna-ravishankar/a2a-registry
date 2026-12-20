import { env } from "cloudflare:workers";
import { applyD1Migrations } from "cloudflare:test";
import { expect, test } from "vitest";
import { listAgents } from "../src/registry";

test("uncached listing latency searches one agent's time range and averages only timed successes", async () => {
  const { DB } = env;
  await applyD1Migrations(DB, env.TEST_MIGRATIONS);
  await DB.prepare(`INSERT INTO agents(id,protocol_version,name,description,author,well_known_uri,url,
    version,capabilities,default_input_modes,default_output_modes,skills)
    VALUES ('test','1','Test','','','https://fixture.example/card','https://fixture.example','1','{}','[]','[]','[]')`).run();
  await DB.prepare(`INSERT INTO health_checks(agent_id,success,response_time_ms) VALUES
    ('test',1,10),('test',1,21),('test',0,2000),('test',1,NULL)`).run();
  for (const sort of ["created", "ranked"] as const) {
    let query = "";
    const db = {
      prepare(sql: string) {
        if (sql.includes("AS avg_response_time_ms")) query = sql;
        return DB.prepare(sql);
      },
      batch: DB.batch.bind(DB),
    } as D1Database;
    const result = await listAgents(db, { sort, limit: 100, offset: 0 });
    expect(result.agents[0].avg_response_time_ms).toBe(16);
    const plan = await DB.prepare("EXPLAIN QUERY PLAN " + query).bind(100, 0).all<{ detail: string }>();
    const checks = plan.results.map(row => row.detail).filter(detail => detail.includes("health_checks"));
    expect(checks.length).toBeGreaterThanOrEqual(4);
    for (const search of checks) expect(search).toContain("idx_health_checks_agent_time");
  }
});
