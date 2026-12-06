import assert from 'node:assert/strict';
import { test } from 'node:test';
import { startRegistryRefresh } from './registryRefresh.js';

const flush = async () => { for (let n = 0; n < 20; n += 1) await Promise.resolve(); };
function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
function fakeClock() {
  let time = 0, next = 0;
  const timers = new Map();
  return {
    now: () => time,
    setTimeout: (fn, ms) => { const id = ++next; timers.set(id, { fn, at: time + ms }); return id; },
    clearTimeout: (id) => timers.delete(id),
    advance(ms) { time += ms; for (const [id, timer] of timers) if (timer.at <= time) { timers.delete(id); timer.fn(); } },
    pending: () => timers.size,
  };
}
const fullPage = () => Array.from({ length: 100 }, (_, i) => ({ id: `a${i}` }));
function attempt({ agents = async () => ({ agents: [], total: 0 }), categories = async () => [], clock = fakeClock(), onAgents } = {}) {
  const requests = [], commits = [], labels = [], failures = [];
  const cancel = startRegistryRefresh({
    api: {
      getAgents: (params, options) => { requests.push({ ...params, signal: options?.signal }); return agents(params, options); },
      getCategories: (options) => categories(options),
    },
    mapAgent: (agent) => ({ ...agent, mapped: true }),
    onAgents: (rows) => { commits.push(rows); onAgents?.(rows); },
    onCategories: (value) => labels.push(value), onFailure: (error) => failures.push(error),
    timeoutMs: 100, clock,
  });
  return { cancel, requests, commits, labels, failures, clock };
}

test('a never-resolving fetch times out once and aborts without retry or replacing observations', async () => {
  const run = attempt({ agents: () => new Promise(() => {}) });
  await flush(); run.clock.advance(100); await flush();
  assert.equal(run.failures.length, 1);
  assert.equal(run.requests[0].signal.aborted, true);
  assert.equal(run.requests.length, 1);
  assert.deepEqual(run.commits, []);
  assert.equal(run.clock.pending(), 0);
  run.cancel();
});
for (const status of [200, 503]) test(`the overall budget also covers a stalled ${status} JSON body`, async () => {
  const run = attempt({ agents: async () => { const response = { status, json: () => new Promise(() => {}) }; return response.json(); } });
  await flush(); run.clock.advance(100); await flush();
  assert.equal(run.failures.length, 1);
  assert.deepEqual(run.commits, []);
  assert.equal(run.requests[0].signal.aborted, true);
  run.cancel();
});
test('page two uses only the remaining budget and the same abort signal', async () => {
  const page = deferred();
  const run = attempt({ agents: ({ offset }) => offset === 0 ? page.promise : new Promise(() => {}) });
  run.clock.advance(80); page.resolve({ agents: fullPage(), total: 101 }); await flush();
  assert.equal(run.requests.length, 2);
  run.clock.advance(20); await flush();
  assert.equal(run.failures.length, 1);
  assert.ok(run.requests[0].signal);
  assert.equal(run.requests[0].signal, run.requests[1].signal);
  assert.equal(run.requests[1].signal.aborted, true);
  assert.deepEqual(run.commits, []);
  run.cancel();
});
test('a page-two error retains last good data and never publishes page one', async () => {
  const lastGood = [{ id: 'saved' }]; let visible = lastGood;
  const run = attempt({ agents: async ({ offset }) => { if (offset) throw new Error('503'); return { agents: fullPage(), total: 101 }; }, onAgents: (rows) => { visible = rows; } });
  await flush();
  assert.equal(run.failures.length, 1);
  assert.equal(visible, lastGood);
  assert.deepEqual(run.commits, []);
  assert.equal(run.clock.pending(), 0);
  run.cancel();
});
test('unmount aborts a pending body and a late page cannot start the next request', async () => {
  const page = deferred(); const run = attempt({ agents: () => page.promise });
  run.cancel();
  assert.equal(run.requests[0].signal?.aborted, true);
  page.resolve({ agents: fullPage(), total: 101 }); await flush();
  assert.equal(run.requests.length, 1);
  assert.deepEqual(run.commits, []);
  assert.deepEqual(run.failures, []);
  assert.equal(run.clock.pending(), 0);
});
test('late body rejection after cancellation is consumed without callbacks', async () => {
  const body = deferred(); const run = attempt({ agents: () => body.promise });
  run.cancel(); body.reject(new Error('late body failure')); await flush();
  assert.equal(run.requests[0].signal?.aborted, true);
  assert.deepEqual(run.failures, []);
  assert.equal(run.clock.pending(), 0);
});
test('successful agents publish without waiting for hung categories and stay successful', async () => {
  let categorySignal;
  const run = attempt({ agents: async () => ({ agents: [{ id: 'live' }], total: 1 }), categories: (options) => { categorySignal = options?.signal; return new Promise(() => {}); } });
  await flush();
  assert.deepEqual(run.commits, [[{ id: 'live', mapped: true }]]);
  run.clock.advance(100); await flush();
  assert.deepEqual(run.failures, []);
  assert.deepEqual(run.labels, []);
  assert.equal(categorySignal?.aborted, true);
  assert.equal(run.clock.pending(), 0);
  run.cancel();
});
test('category failure retains labels while a completed walk still commits', async () => {
  const run = attempt({ categories: async () => { throw new Error('unavailable'); } });
  await flush();
  assert.deepEqual(run.commits, [[]]);
  assert.deepEqual(run.labels, []);
  assert.deepEqual(run.failures, []);
  assert.equal(run.clock.pending(), 0);
  run.cancel();
});
test('malformed categories cannot replace usable labels', async () => {
  const run = attempt({ categories: async () => ({ unexpected: true }) }); await flush();
  assert.deepEqual(run.labels, []);
  assert.deepEqual(run.commits, [[]]);
  run.cancel();
});
test('a manual retry has a new budget and an old aborted attempt cannot overwrite it', async () => {
  const old = deferred(); let visible = [{ id: 'last-good-live' }];
  const first = attempt({ agents: () => old.promise, onAgents: (rows) => { visible = rows; } });
  first.cancel();
  const second = attempt({ agents: async () => ({ agents: [{ id: 'new' }], total: 1 }), onAgents: (rows) => { visible = rows; } });
  await flush(); old.resolve({ agents: [{ id: 'old' }], total: 1 }); await flush();
  assert.deepEqual(visible, [{ id: 'new', mapped: true }]);
  assert.notEqual(first.requests[0].signal, second.requests[0].signal);
  assert.equal(first.clock.pending(), 0); assert.equal(second.clock.pending(), 0);
  second.cancel();
});
test('completed-walk mapping and existing last-ID-wins dedup semantics are preserved', async () => {
  const run = attempt({ agents: async ({ offset }) => offset === 0 ? { agents: fullPage(), total: 101 } : { agents: [{ id: 'a0', name: 'last' }], total: 101 } });
  await flush();
  assert.equal(run.commits.length, 1); assert.equal(run.commits[0].length, 100);
  assert.deepEqual(run.commits[0][0], { id: 'a0', name: 'last', mapped: true });
  assert.equal(run.requests.length, 2); assert.deepEqual(run.failures, []);
  assert.equal(run.clock.pending(), 0);
  run.cancel();
});

test('good categories remain available even when the agents walk fails', async () => {
  const value = [{ slug: 'tools', label: 'Tools', agent_count: 2 }];
  const run = attempt({ categories: async () => value, agents: async () => { throw new Error('503'); } });
  await flush();
  assert.deepEqual(run.labels, [value]); assert.equal(run.failures.length, 1);
  assert.deepEqual(run.commits, []); assert.equal(run.clock.pending(), 0);
  run.cancel();
});
test('component callback errors are not mislabeled as failed network reads', async () => {
  const run = attempt({ onAgents: () => { throw new Error('render callback'); } });
  await flush();
  assert.equal(run.commits.length, 1); assert.deepEqual(run.failures, []);
  assert.equal(run.clock.pending(), 0); run.cancel();
});
test('a deadline already reached before the first GET settles without leaking rejection', async () => {
  const clock = fakeClock(); const originalNow = clock.now;
  let first = true;
  clock.now = () => { if (first) { first = false; return originalNow(); } return originalNow() + 100; };
  const run = attempt({ clock }); await flush();
  assert.equal(run.requests.length, 0);
  assert.equal(run.failures.length, 1);
  assert.deepEqual(run.commits, []);
  assert.equal(clock.pending(), 0);
  run.cancel();
});
test('the walk asks for the stable created order and commits the ranked set', async () => {
  const pageOne = fullPage().map((agent, i) => ({ ...agent, uptime_percentage: 100, created_at: new Date(Date.UTC(2026, 0, 1, 0, i)).toISOString() }));
  const verified = { id: 'late', uptime_percentage: 0, created_at: '2026-02-01T00:00:00Z', maintainer_notes: 'Verified working at registration.' };
  const run = attempt({ agents: async ({ offset }) => (offset === 0 ? { agents: pageOne, total: 101 } : { agents: [verified], total: 101 }) });
  await flush();
  assert.deepEqual(run.requests.map(({ offset, sort }) => [offset, sort]), [[0, 'created'], [100, 'created']]);
  const [rows] = run.commits;
  assert.equal(rows.length, 101);
  assert.deepEqual(rows.slice(0, 3).map((row) => row.id), ['late', 'a99', 'a98']);
  assert.equal(rows.every((row) => row.mapped), true);
  run.cancel();
});
