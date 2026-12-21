// Production site refresh only. Routes, triggers, secrets and environment
// configuration stay owned by the separately approved production release.
import { execFileSync } from 'node:child_process';
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { setTimeout as sleep } from 'node:timers/promises';

const worker = 'a2a-registry-site';
const host = 'a2aregistry.org';
const uuid = /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/;
const root = '.wrangler/site-refresh';
const read = file => JSON.parse(readFileSync(file, 'utf8'));
const save = (file, value) => writeFileSync(file, JSON.stringify(value), { mode: 0o600, flag: 'wx' });
const snapshot = () => read(root + '/assets/registry-snapshot.json');

function check(ok, reason) {
  if (!ok) throw new Error(reason);
}

export function gate(env) {
  check(env.CF_SITE_REFRESH_ENABLED === 'true' && env.GITHUB_REF === 'refs/heads/main' &&
    /^[a-f0-9]{40}$/.test(env.GITHUB_SHA) && env.GITHUB_SHA === env.CF_SITE_APPROVED_SHA,
    'Refresh disabled or commit not approved');
  check(/^[0-9a-f]{32}$/.test(env.CLOUDFLARE_ACCOUNT_ID) && uuid.test(env.REGISTRY_PRIVATE_D1_ID),
    'Invalid production identifiers');
}

export function config(database) {
  const local = read('wrangler.site.jsonc');
  return {
    name: worker, main: '../../src/index.ts',
    compatibility_date: local.compatibility_date, compatibility_flags: local.compatibility_flags,
    workers_dev: false, preview_urls: false, routes: [], triggers: { crons: [] },
    keep_vars: true,
    assets: { directory: './assets', binding: 'ASSETS', run_worker_first: true, not_found_handling: '404-page' },
    d1_databases: [{ binding: 'DB', database_name: 'a2a-registry-private', database_id: database }],
  };
}

export function fingerprint(version, database) {
  const { bindings, script, script_runtime: runtime } = version.resources;
  const byName = new Map(bindings.map(binding => [binding.name, binding]));
  const db = byName.get('DB');
  const fence = byName.get('WRITE_FENCE');
  check(byName.size === bindings.length && byName.size === (byName.has('POSTHOG_API_KEY') ? 5 : 4) &&
    db?.type === 'd1' && (db.id ?? db.database_id) === database && (db.database_id ?? db.id) === database &&
    byName.get('ASSETS')?.type === 'assets' &&
    byName.get('JEV_API_KEY')?.type === 'secret_text' &&
    (!byName.has('POSTHOG_API_KEY') || byName.get('POSTHOG_API_KEY').type === 'secret_text') &&
    fence?.type === 'plain_text' && fence.text === '0', 'Unexpected bindings or active write fence');
  const expected = config(database);
  check(script.etag && runtime.compatibility_date === expected.compatibility_date &&
    JSON.stringify([...runtime.compatibility_flags].sort()) === JSON.stringify([...expected.compatibility_flags].sort()),
    'Unexpected site runtime');
  return JSON.stringify([script.etag, byName.has('POSTHOG_API_KEY')]);
}

async function api(path, body, attempt = 0) {
  const response = await fetch('https://api.cloudflare.com/client/v4' + path, {
    method: body ? 'POST' : 'GET', body: body && JSON.stringify(body), redirect: 'error',
    headers: { authorization: 'Bearer ' + process.env.CLOUDFLARE_API_TOKEN, 'content-type': 'application/json' },
    signal: AbortSignal.timeout(60000),
  });
  // A freshly uploaded version can briefly return 404 on the read API.
  // Never retry promotion, purge, or any other mutation.
  if (!body && response.status === 404 && path.includes('/versions/') && attempt < 4) {
    await response.body?.cancel();
    await sleep(1000 * (2 ** attempt));
    return api(path, body, attempt + 1);
  }
  check(response.ok, 'Cloudflare API failed: HTTP ' + response.status);
  const data = await response.json();
  check(data.success === true, 'Cloudflare API refused request');
  return data.result;
}

export function release(env, call = api) {
  gate(env);
  const base = '/accounts/' + env.CLOUDFLARE_ACCOUNT_ID + '/workers/scripts/' + worker;
  async function version(id) {
    check(uuid.test(id), 'Missing Worker version');
    const data = await call(base + '/versions/' + id);
    check(data.id === id, 'Unexpected Worker version');
    return fingerprint(data, env.REGISTRY_PRIVATE_D1_ID);
  }
  async function current() {
    const domain = await call(base + '/subdomain');
    const triggers = await call(base + '/schedules');
    check(domain.enabled === false && domain.previews_enabled === false && triggers.schedules.length === 0,
      'Unexpected Worker previews, subdomain or schedules');
    const [active] = (await call(base + '/deployments')).deployments;
    check(active?.id && active.versions.length === 1 && active.versions[0].percentage === 100,
      'Expected a single production version');
    const live = active.versions[0].version_id;
    return { deployment: active.id, live, code: await version(live) };
  }
  async function unchanged(start) {
    check(JSON.stringify(await current()) === JSON.stringify(start), 'Production changed during refresh');
  }
  async function promote(start, candidate) {
    const zones = await call('/zones?name=' + host);
    check(zones.length === 1 && zones[0].name === host && /^[0-9a-f]{32}$/.test(zones[0].id) &&
      zones[0].account.id === env.CLOUDFLARE_ACCOUNT_ID, 'Unexpected purge zone');
    check(candidate !== start.live && await version(candidate) === start.code, 'Candidate code or secrets changed');
    await unchanged(start);
    await call(base + '/deployments', {
      strategy: 'percentage', versions: [{ version_id: candidate, percentage: 100 }],
      annotations: { 'workers/message': 'Static refresh ' + env.GITHUB_SHA },
    });
    check((await current()).live === candidate, 'Deployment outcome uncertain. Inspect before retrying');
    await call('/zones/' + zones[0].id + '/purge_cache', { purge_everything: true });
  }
  return { current, unchanged, promote };
}

export async function smoke(expected, request = fetch, local = file => readFileSync(root + '/assets/' + file, 'utf8')) {
  const get = async path => {
    const response = await request('https://' + host + path, { redirect: 'error', signal: AbortSignal.timeout(15000) });
    check(response.status === 200, 'Smoke response not OK');
    return response;
  };
  const id = expected.agents[0].id;
  check(uuid.test(id), 'Invalid smoke listing');
  for (let attempt = 0; ; attempt++) {
    try {
      check((await (await get('/api/health')).json()).status === 'healthy', 'Health check failed');
      const published = await (await get('/registry-snapshot.json')).json();
      check(published.generated_at === expected.generated_at && published.total === expected.total,
        'Stale snapshot');
      for (const [path, file] of [['/', 'index.html'], ['/sitemap-index.xml', 'sitemap-index.xml'],
        ['/agents/' + id + '/', 'agents/' + id + '/index.html']]) {
        check((await (await get(path)).text()) === local(file),
          'Stale public asset');
      }
      return;
    } catch (error) {
      if (attempt === 4) throw error;
      await sleep(10000);
    }
  }
}

async function run(mode) {
  const env = process.env;
  gate(env);
  const git = (...args) => execFileSync('git', args, { encoding: 'utf8' }).trim();
  check(git('rev-parse', 'HEAD') === env.GITHUB_SHA, 'Wrong checkout');
  git('diff', '--quiet', 'HEAD', '--', '.', '../website');
  const job = release(env);
  const state = root + '/start.json';
  if (mode === 'verify') {
    check(!env.CLOUDFLARE_API_TOKEN, 'Separate deploy and read credentials');
    const { assertCurrent } = await import('./d1-refresh.mjs');
    return assertCurrent(snapshot());
  }
  check(env.CLOUDFLARE_API_TOKEN && !env.REGISTRY_D1_READ_TOKEN, 'Expected only deploy credentials');
  if (mode === 'start') {
    mkdirSync(root, { recursive: true });
    const start = await job.current();
    save(state, start);
    console.log('Previous production version', start.live);
  } else if (mode === 'stage') {
    await job.unchanged(read(state));
    const file = root + '/wrangler.json';
    save(file, config(env.REGISTRY_PRIVATE_D1_ID));
    const output = resolve(root, 'upload.jsonl');
    execFileSync('node_modules/.bin/wrangler', ['versions', 'upload', '--config', file,
      '--keep-vars', '--message', 'Static refresh ' + env.GITHUB_SHA], {
      stdio: 'inherit', env: { ...env, WRANGLER_OUTPUT_FILE_PATH: output, WRANGLER_SEND_METRICS: 'false' },
    });
    const uploads = readFileSync(output, 'utf8').trim().split('\n').map(line => JSON.parse(line))
      .filter(event => event.type === 'version-upload');
    check(uploads.length === 1 && uploads[0].worker_name === worker && uuid.test(uploads[0].version_id),
      'Unexpected upload output');
    save(root + '/candidate.json', uploads[0].version_id);
  } else if (mode === 'promote') {
    await job.promote(read(state), read(root + '/candidate.json'));
    await smoke(snapshot());
  } else throw new Error('Unknown release step');
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) await run(process.argv[2]);
