import { test } from 'node:test';
import assert from 'node:assert/strict';
import { api } from './api.js';

test('admin reads keep credentials on the protected origin and refuse redirects', async t => {
  const prior = Object.getOwnPropertyDescriptor(globalThis, 'location');
  t.after(() => {
    if (prior) Object.defineProperty(globalThis, 'location', prior);
    else delete globalThis.location;
  });
  const request = t.mock.method(globalThis, 'fetch', async () => Response.json({ flags: [] }));
  for (const [origin, base] of [
    ['https://admin.a2aregistry.org', '/api'],
    ['https://a2aregistry.org', 'https://a2aregistry.org/api'],
  ]) {
    Object.defineProperty(globalThis, 'location', { configurable: true, value: { origin } });
    await api.listFlags('fixture');
    const [url, options] = request.mock.calls.at(-1).arguments;
    assert.equal(url, base + '/admin/flags?limit=100&offset=0');
    assert.equal(options.redirect, 'error');
    assert.equal(options.headers['X-Admin-Key'], 'fixture');
  }
});
