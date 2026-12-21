import { applyD1Migrations, createExecutionContext } from "cloudflare:test";
import { env } from "cloudflare:workers";
import { expect, test, vi } from "vitest";
import shadow from "../src/shadow";

test("the shadow exposes only registry reads and the MCP transport", async () => {
  await applyD1Migrations(env.DB, env.TEST_MIGRATIONS);
  const outbound = vi.spyOn(globalThis, "fetch").mockRejectedValue(new Error("network disabled"));
  try {
    const request = (path: string, method = "GET") => shadow.fetch(
      new Request("https://shadow.example" + path, { method }), env, createExecutionContext(),
    );
    expect((await request("/api/agents")).status).toBe(200);
    expect((await request("/api/admin/snapshot")).status).toBe(403);
    for (const method of ["POST", "PUT", "DELETE"]) {
      expect((await request("/api/agents/register", method)).status).toBe(405);
    }
    expect(Object.keys(shadow)).toEqual(["fetch"]);
    expect(outbound).not.toHaveBeenCalled();
  } finally {
    outbound.mockRestore();
  }
});
