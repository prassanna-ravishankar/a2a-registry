import { execFileSync } from 'node:child_process';
import { mkdir, mkdtemp, readFile, readdir, realpath, rename, rm, rmdir, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join, resolve, sep } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parseArgs } from 'node:util';
import { refresh } from './d1-refresh.mjs';
import { registrySnapshot, visible } from '../src/registry.ts';

const website = fileURLToPath(new URL('../../website/', import.meta.url));
const { values } = parseArgs({ options: {
  'private-dir': { type: 'string' },
  d1: { type: 'boolean' },
  output: { type: 'string' },
} });

async function localSnapshot() {
  const { getPlatformProxy } = await import('wrangler');
  const platform = await getPlatformProxy({ remoteBindings: false, envFiles: [] });
  try {
    return await registrySnapshot(platform.env.DB);
  } finally {
    await platform.dispose();
  }
}

// Only the D1 read methods used by registrySnapshot. Numbered parameters
// can recur in the same SQL statement, so bind them by name.
function snapshotReader(db) {
  return {
    prepare(sql) {
      const statement = db.prepare(sql);
      let params = [];
      return {
        bind(...args) {
          params = sql.includes('?1')
            ? [Object.fromEntries(args.map((value, i) => ['?' + (i + 1), value]))]
            : args;
          return this;
        },
        first: () => statement.get(...params),
        all: () => ({ results: statement.all(...params) }),
      };
    },
    batch: statements => statements.map(statement => statement.all()),
  };
}

async function privateSnapshot(directory) {
  const { DatabaseSync } = await import('node:sqlite');
  const path = join(directory, 'registry.sqlite');
  const { watermark } = JSON.parse(await readFile(join(directory, 'manifest.json'), 'utf8'));
  if (typeof watermark !== 'string' || !/(Z|[+-]\d\d:\d\d)$/.test(watermark) || !Number.isFinite(Date.parse(watermark))) {
    throw new Error('Missing or invalid snapshot watermark');
  }
  execFileSync('python3', ['scripts/full_transfer.py', directory, '--verify', path], {
    stdio: 'inherit', env: { PATH: process.env.PATH },
  });
  const db = new DatabaseSync(path, { readOnly: true });
  try {
    // Limit unscoped health aggregates to the same visible population.
    db.exec(`CREATE TEMP VIEW health_checks AS
      SELECT h.* FROM main.health_checks h JOIN main.agents a ON a.id = h.agent_id WHERE ${visible};
      PRAGMA query_only = ON;
      BEGIN;`);
    const snapshot = await registrySnapshot(snapshotReader(db));
    snapshot.generated_at = watermark;
    return snapshot;
  } finally {
    db.close();
  }
}

async function build(snapshot, dir, out) {
  const file = join(dir, 'snapshot.json');
  await writeFile(file, JSON.stringify(snapshot), { mode: 0o600 });
  const env = {
    PATH: process.env.PATH,
    HOME: dir,
    npm_config_offline: 'true',
    npm_config_update_notifier: 'false',
    ASTRO_TELEMETRY_DISABLED: '1',
    REGISTRY_SNAPSHOT_FILE: file,
    ASTRO_OUT_DIR: out,
  };
  for (const key of ['PUBLIC_API_URL', 'PUBLIC_POSTHOG_KEY', 'PUBLIC_POSTHOG_HOST']) {
    if (process.env[key]) env[key] = process.env[key];
  }
  execFileSync('npm', ['run', 'build'], { cwd: website, env, stdio: 'inherit' });
}

const dir = await mkdtemp(join(tmpdir(), 'registry-build-'));
try {
  if (Object.keys(values).length) {
    if (Boolean(values['private-dir']) === Boolean(values.d1) || !values.output)
      throw new Error('Supply --output and either --private-dir or --d1');
    // A successful build becomes a new release. Never overlay a previous
    // asset tree, where a hidden agent's old page could survive.
    const out = resolve(values.output);
    if ((await readdir(website)).some(name => /^\.env(?:$|\.(?:local|production|production\.local)$)/.test(name))) {
      throw new Error('Use a clean website checkout without local environment files');
    }
    const source = values.d1 ? null : await realpath(values['private-dir']);
    if (source?.startsWith(await realpath(website) + sep)) throw new Error('Keep private data outside the website');
    const { snapshot, verify } = values.d1 ? await refresh() : { snapshot: await privateSnapshot(source) };
    if (!snapshot.total || snapshot.total !== snapshot.stats.total_agents ||
        snapshot.agents.some(agent => agent.hidden || !/^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/.test(agent.id))) {
      throw new Error('Invalid public listing set');
    }
    await mkdir(dirname(out), { recursive: true });
    const parent = await realpath(dirname(out));
    if (source && (parent === source || parent.startsWith(source + sep))) throw new Error('Keep assets separate from private data');
    const staging = await mkdtemp(join(dirname(out), '.site-'));
    try {
      await build(snapshot, dir, join(staging, 'assets'));
      if (verify) {
        execFileSync('python3', ['scripts/check-projection.py', join(staging, 'assets'), join(dir, 'snapshot.json')],
          { stdio: 'inherit', env: { PATH: process.env.PATH } });
        await verify();
      }
      await mkdir(out);
      try {
        await rename(join(staging, 'assets'), out);
      } catch (error) {
        await rmdir(out);
        throw error;
      }
    } finally {
      await rm(staging, { recursive: true, force: true });
    }
  } else {
    await build(await localSnapshot(), dir, process.env.ASTRO_OUT_DIR || '../cloudflare/.wrangler/site');
  }
} finally {
  await rm(dir, { recursive: true, force: true });
}
