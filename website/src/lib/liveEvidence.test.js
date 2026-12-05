import assert from 'node:assert/strict';
import { test } from 'node:test';
import { api } from './api.js';
import { startLiveEvidenceRead } from './liveEvidence.js';

const saved = { id: 'A', is_healthy: true, conformance: true, last_health_check: '2026-12-04T17:00:00Z' };
const flush = async () => { for (let n = 0; n < 10; n += 1) await Promise.resolve(); };
const deferred = () => { let resolve, reject; const promise = new Promise((yes, no) => { resolve = yes; reject = no; }); return { promise, resolve, reject }; };

async function withFetch(fetch, run) {
  const original = globalThis.fetch;
  globalThis.fetch = fetch;
  try { await run(); } finally { globalThis.fetch = original; }
}

for (const [name, response, expected] of [
  ['404', { ok: false, status: 404, json: async () => ({ detail: 'Agent not found' }) }, 'unavailable'],
  ['404 non-JSON error body', { ok: false, status: 404, json: async () => { throw new SyntaxError('bad body'); } }, 'unavailable'],
  ['503', { ok: false, status: 503, json: async () => ({ detail: 'unavailable' }) }, 'saved'],
  ['403', { ok: false, status: 403, json: async () => ({}) }, 'saved'],
  ['invalid success JSON', { ok: true, json: async () => { throw new SyntaxError('bad body'); } }, 'saved'],
]) test(`${name} keeps the saved record and its observation time, without retry`, async () => {
  const states = [], requests = [];
  await withFetch(async (url, options) => { requests.push({ url, options }); return response; }, async () => {
    const dispose = startLiveEvidenceRead({ api, initialAgent: saved, onState: (state) => states.push(state) });
    await flush(); dispose();
  });
  assert.deepEqual(states.map((s) => s.status), ['checking', expected]);
  assert.ok(states.every((s) => s.id === saved.id && s.agent === saved));
  assert.equal(states.at(-1).agent.last_health_check, saved.last_health_check);
  assert.equal(requests.length, 1);
  assert.ok(requests[0].url.endsWith('/agents/A'));
  assert.ok(!requests[0].options.method || requests[0].options.method === 'GET');
});

test('network rejection retains saved evidence without an unavailable-listing inference', async () => {
  const states = [];
  await withFetch(async () => { throw new TypeError('offline'); }, async () => {
    const dispose = startLiveEvidenceRead({ api, initialAgent: saved, onState: (s) => states.push(s) });
    await flush(); dispose();
  });
  assert.equal(states.at(-1).status, 'saved');
  assert.equal(states.at(-1).agent, saved);
});

for (const body of [null, [], {}, { id: 'B' }, 'wrong', 42]) test(`invalid/mismatched 200 record ${JSON.stringify(body)} is a generic saved failure`, async () => {
  const states = [];
  await withFetch(async () => ({ ok: true, json: async () => body }), async () => {
    const dispose = startLiveEvidenceRead({ api, initialAgent: saved, onState: (s) => states.push(s) });
    await flush(); dispose();
  });
  assert.equal(states.at(-1).status, 'saved');
  assert.equal(states.at(-1).agent, saved);
});

test('a matching 200 record replaces the cache while retaining its stored time', async () => {
  const live = { ...saved, is_healthy: false, last_health_check: '2026-12-05T01:00:00Z' }, states = [];
  const dispose = startLiveEvidenceRead({ api: { getAgent: async () => live }, initialAgent: saved, onState: (s) => states.push(s) });
  await flush(); dispose();
  assert.deepEqual(states.at(-1), { id: 'A', agent: live, status: 'available' });
});

test('A to B cleanup suppresses late A and publishes only the requested B record', async () => {
  const a = deferred(), b = deferred(), states = [], requests = [];
  const client = { getAgent: (id) => { requests.push(id); return id === 'A' ? a.promise : b.promise; } };
  const disposeA = startLiveEvidenceRead({ api: client, initialAgent: saved, onState: (s) => states.push(s) });
  disposeA();
  const seedB = { id: 'B' };
  const disposeB = startLiveEvidenceRead({ api: client, initialAgent: seedB, onState: (s) => states.push(s) });
  a.resolve(saved); b.resolve({ id: 'B', is_healthy: true }); await flush(); disposeB();
  assert.deepEqual(requests, ['A', 'B']);
  assert.deepEqual(states.map((s) => [s.id, s.status]), [['A', 'checking'], ['B', 'checking'], ['B', 'available']]);
});

for (const reject of [false, true]) test(`unmount suppresses late ${reject ? 'rejection' : 'success'} without claiming transport abort`, async () => {
  const pending = deferred(), states = [];
  const dispose = startLiveEvidenceRead({ api: { getAgent: () => pending.promise }, initialAgent: saved, onState: (s) => states.push(s) });
  dispose();
  if (reject) pending.reject({ status: 404 }); else pending.resolve(saved);
  await flush(); assert.equal(states.length, 1);
});

test('a late A 404 cannot replace an already available B record', async () => {
  const a = deferred(), b = deferred(), states = [];
  const client = { getAgent: (id) => id === 'A' ? a.promise : b.promise };
  const disposeA = startLiveEvidenceRead({ api: client, initialAgent: saved, onState: (s) => states.push(s) });
  disposeA();
  const disposeB = startLiveEvidenceRead({ api: client, initialAgent: { id: 'B' }, onState: (s) => states.push(s) });
  const liveB = { id: 'B', last_health_check: '2026-12-05T01:00:00Z' };
  b.resolve(liveB); await flush(); a.reject({ status: 404 }); await flush(); disposeB();
  assert.deepEqual(states.map((s) => [s.id, s.status]), [['A', 'checking'], ['B', 'checking'], ['B', 'available']]);
  assert.equal(states.at(-1).agent, liveB);
});
