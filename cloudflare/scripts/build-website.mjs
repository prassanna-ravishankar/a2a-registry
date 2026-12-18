import { execFileSync } from 'node:child_process';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { getPlatformProxy } from 'wrangler';
import { registrySnapshot } from '../src/registry.ts';

const dir = await mkdtemp(join(tmpdir(), 'registry-build-'));
const file = join(dir, 'snapshot.json');
try {
  const platform = await getPlatformProxy({ remoteBindings: false, envFiles: [] });
  try {
    const snapshot = await registrySnapshot(platform.env.DB);
    await writeFile(file, JSON.stringify(snapshot), { mode: 0o600 });
  } finally {
    await platform.dispose();
  }

  // The static build only needs the snapshot, never the database credential.
  const env = {
    ...process.env,
    REGISTRY_SNAPSHOT_FILE: file,
    ASTRO_OUT_DIR: process.env.ASTRO_OUT_DIR || '../cloudflare/.wrangler/site',
  };
  delete env.CLOUDFLARE_API_TOKEN;
  delete env.CLOUDFLARE_API_KEY;
  delete env.REGISTRY_ADMIN_KEY;
  execFileSync('npm', ['run', 'build'], {
    cwd: new URL('../../website/', import.meta.url), env, stdio: 'inherit',
  });
} finally {
  await rm(dir, { recursive: true, force: true });
}
