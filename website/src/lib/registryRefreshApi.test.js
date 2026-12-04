import assert from 'node:assert/strict';
import { test } from 'node:test';
import { api } from './api.js';
import { startRegistryRefresh } from './registryRefresh.js';

const flush = async () => { for (let n = 0; n < 30; n += 1) await Promise.resolve(); };
for (const status of [200, 503]) test(`actual GET wrapper passes one signal through a hanging ${status} body`, async () => {
  const original = globalThis.fetch;
  const requests = [], commits = [], failures = [];
  let expire, rejectBody;
  const body = new Promise((_, reject) => { rejectBody = reject; });
  globalThis.fetch = async (url, options) => {
    requests.push({ url, ...options });
    return { ok: status === 200, status, json: () => url.endsWith('/categories') ? Promise.resolve([]) : body };
  };
  const cancel = startRegistryRefresh({
    api, mapAgent: (value) => value,
    onAgents: (rows) => commits.push(rows), onCategories: () => {}, onFailure: (error) => failures.push(error),
    timeoutMs: 100, clock: { now: () => 0, setTimeout: (fn) => { expire = fn; return 1; }, clearTimeout: () => {} },
  });
  try {
    await flush();
    assert.equal(requests.length, 2);
    assert.ok(requests.every((r) => r.signal === requests[0].signal));
    assert.ok(requests.every((r) => !r.method || r.method === 'GET'));
    expire(); await flush();
    assert.equal(requests[0].signal.aborted, true);
    assert.equal(failures.length, 1); assert.deepEqual(commits, []);
    rejectBody(new DOMException('Late body abort', 'AbortError')); await flush();
    assert.equal(failures.length, 1); assert.equal(requests.length, 2);
  } finally { cancel(); globalThis.fetch = original; }
});
