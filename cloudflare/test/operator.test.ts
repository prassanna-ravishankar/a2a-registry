import { createExecutionContext } from "cloudflare:test";
import { env } from "cloudflare:workers";
import { expect, test } from "vitest";
import operator from "../src/operator";

test("operator only admits moderation paths and requires a distinct signed audience", async () => {
  const agent = "12345678-0000-0000-0000-000000000001";
  const base = "/ops/api/admin/agents/" + agent;
  const call = (path: string, method = "GET", audience = "operator", host = "admin.a2aregistry.org") =>
    operator.fetch(new Request("https://" + host + path, { method,
      headers: { "Cf-Access-Jwt-Assertion": "invalid", "X-Registry-Action": "moderate" } }),
    { DB: env.DB, ACCESS_AUD: "reader", ACCESS_OPERATOR_AUD: audience }, createExecutionContext());
  for (const path of ["/ops", "/ops/api/admin/snapshot", "/ops/api/agents", "/ops/api/agents/" + agent + "/chat"])
    expect((await call(path)).status).toBe(404);
  expect((await call(base + "/review", "GET", "operator", "a2aregistry.org")).status).toBe(404);
  expect((await call(base + "/review", "GET", "reader")).status).toBe(403);
  expect((await call(base + "/review")).status).toBe(403);
  expect((await call(base + "/restore", "POST")).status).toBe(503);
});
