import assert from 'node:assert/strict';
import test from 'node:test';
import { execFileSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { config, fingerprint, gate, release, smoke } from './site-release.mjs';

const db = '11111111-1111-4111-8111-111111111111';
const live = '22222222-2222-4222-8222-222222222222';
const candidate = '33333333-3333-4333-8333-333333333333';
const env = { GITHUB_REF: 'refs/heads/main', CF_SITE_REFRESH_ENABLED: 'true', GITHUB_SHA: 'a'.repeat(40),
  CF_SITE_APPROVED_SHA: 'a'.repeat(40), CLOUDFLARE_ACCOUNT_ID: 'b'.repeat(32), REGISTRY_PRIVATE_D1_ID: db };

function version(id) {
  const { compatibility_date, compatibility_flags } = config(db);
  return { id, resources: {
    script: { etag: 'code' }, script_runtime: { compatibility_date, compatibility_flags },
    bindings: [{ type: 'd1', name: 'DB', id: db }, { type: 'assets', name: 'ASSETS' },
      { type: 'plain_text', name: 'WRITE_FENCE', text: '0' }, { type: 'secret_text', name: 'JEV_API_KEY' }],
  } };
}

test('disabled, fenced, wrong code or bindings fail closed', () => {
  for (const bad of [{ GITHUB_REF: 'refs/heads/test' }, { CF_SITE_REFRESH_ENABLED: 'TRUE' },
    { CF_SITE_REFRESH_ENABLED: undefined }, { CF_SITE_APPROVED_SHA: 'c'.repeat(40) }])
    assert.throws(() => gate({ ...env, ...bad }));
  for (const mutate of [
    r => { r.bindings[0].id = candidate; }, r => { r.bindings[0].database_id = candidate; }, r => { r.bindings[2].text = '1'; },
    r => r.bindings.pop(), r => r.bindings.push({ name: 'ACCESS_OPERATOR_AUD', type: 'plain_text' }),
    r => { r.script_runtime.compatibility_flags = []; }, r => { delete r.script.etag; },
  ]) {
    const current = version(live);
    mutate(current.resources);
    assert.throws(() => fingerprint(current, db));
  }
});

test('rejects concurrent deployments, split traffic, secret, fence and bundle drift before promotion', async () => {
  for (const mode of ['split', 'concurrent', 'secret', 'code', 'fence', 'ok']) {
    let checked = false, active = live;
    const writes = [];
    const job = release(env, async (path, body) => {
      if (body) writes.push(path.split('/').at(-1));
      if (path.endsWith('/subdomain')) return { enabled: false, previews_enabled: false };
      if (path.endsWith('/schedules')) return { schedules: [] };
      if (path.startsWith('/zones?')) return [{ name: 'a2aregistry.org', account: { id: env.CLOUDFLARE_ACCOUNT_ID },
        id: 'd'.repeat(32) }];
      if (path.endsWith('/deployments')) {
        if (body) {
          assert.deepEqual(body.versions, [{ version_id: candidate, percentage: 100 }]);
          active = candidate;
        }
        return { deployments: [{ id: checked && mode === 'concurrent' ? 'two' : 'one',
          versions: [{ version_id: active, percentage: checked && mode === 'split' ? 50 : 100 }] }] };
      }
      if (path.includes('/versions/')) {
        const value = version(path.split('/').at(-1));
        if (value.id === candidate && mode === 'code') value.resources.script.etag = 'different';
        if (value.id === candidate && mode === 'secret')
          value.resources.bindings.push({ name: 'POSTHOG_API_KEY', type: 'secret_text' });
        if (checked && value.id === live && mode === 'fence') value.resources.bindings[2].text = '1';
        return value;
      }
      assert.ok(path.endsWith('/purge_cache'));
      assert.deepEqual(body, { purge_everything: true });
    });
    const start = await job.current();
    checked = true;
    if (mode === 'ok') await job.promote(start, candidate);
    else await assert.rejects(job.promote(start, candidate));
    assert.deepEqual(writes, mode === 'ok' ? ['deployments', 'purge_cache'] : []);
  }
});

test('Wrangler bundles a private Worker-first version without routes or schedules', t => {
  mkdirSync('.wrangler', { recursive: true });
  const dir = mkdtempSync('.wrangler/site-test-');
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const file = resolve(dir, 'wrangler.json');
  const spec = config(db);
  assert.equal(spec.workers_dev || spec.preview_urls, false);
  assert.equal(spec.keep_vars && spec.assets.run_worker_first, true);
  assert.deepEqual(spec.routes, []);
  assert.deepEqual(spec.triggers.crons, []);
  assert.equal(spec.d1_databases[0].database_id, db);
  mkdirSync(resolve(dir, 'assets'));
  writeFileSync(resolve(dir, 'assets/index.html'), 'test');
  writeFileSync(file, JSON.stringify(spec));
  execFileSync('node_modules/.bin/wrangler', ['versions','upload','--dry-run','--keep-vars','--config', file],
    { env: { PATH: process.env.PATH, HOME: resolve(dir), WRANGLER_SEND_METRICS: 'false', CI: 'true' } });
});

test('smoke reads only the public site and never sends deployment headers', async () => {
  const snapshot = { agents: [{ id: live }], total: 1, generated_at: 'fixture' };
  const paths = [];
  await smoke(snapshot, async (url, options) => {
    assert.equal(options.headers, undefined);
    assert.equal(options.redirect, 'error');
    assert.equal(new URL(url).origin, 'https://a2aregistry.org');
    const path = new URL(url).pathname;
    paths.push(path);
    if (path === '/api/health') return Response.json({ status: 'healthy' });
    if (path === '/registry-snapshot.json') return Response.json(snapshot);
    return new Response('asset');
  }, () => 'asset');
  assert.deepEqual(paths, ['/api/health', '/registry-snapshot.json', '/', '/sitemap-index.xml', '/agents/' + live + '/']);
});
