import { expect, test, vi } from "vitest";
import { listAgents } from "../src/registry";

const filters = { limit: 50, offset: 0, sort: "created" } as const;

function listingDB(batch: ReturnType<typeof vi.fn>) {
  return { prepare: () => ({ bind: () => ({}) }), batch } as unknown as D1Database;
}

test("listing retries the same read batch after transient D1 overload", async () => {
  const batch = vi.fn().mockRejectedValueOnce(new Error("D1_ERROR: database is overloaded"))
    .mockResolvedValue([{ results: [{ n: 0 }] }, { results: [] }]);
  await expect(listAgents(listingDB(batch), filters)).resolves.toEqual({ ...filters, agents: [], total: 0 });
  expect(batch).toHaveBeenCalledTimes(2);
  expect(batch.mock.calls[0]).toEqual(batch.mock.calls[1]);
});

test("listing fails immediately for other D1 errors", async () => {
  const batch = vi.fn().mockRejectedValue(new Error("D1_ERROR: SQL error"));
  await expect(listAgents(listingDB(batch), filters)).rejects.toThrow("SQL error");
  expect(batch).toHaveBeenCalledTimes(1);
});

test("a sustained overload cannot loop forever", async () => {
  const batch = vi.fn().mockRejectedValue(new Error("D1_ERROR: overloaded"));
  await expect(listAgents(listingDB(batch), filters)).rejects.toThrow("overloaded");
  expect(batch).toHaveBeenCalledTimes(4);
}, 10000);
