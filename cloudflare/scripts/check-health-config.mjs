import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { tmpdir } from 'node:os';
import { resolve } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { activeConfig } from './health-config.mjs';

const root = fileURLToPath(new URL('../', import.meta.url));
const require = createRequire(import.meta.url);
const { Miniflare, Log, LogLevel, convertV4MiniflareOptions } = createRequire(require.resolve('wrangler'))('miniflare');
const resources = {
  private_d1_id: '11111111-1111-4111-8111-111111111111', private_d1_name: 'a2a-registry-private',
  d1_database_id: '22222222-2222-4222-8222-222222222222',
  queue: 'a2a-registry-health', dead_letter: 'a2a-registry-health-dlq',
};

test('refuses partial, shadow, placeholder and mismatched Terraform inputs', () => {
  for (const bad of [{ private_d1_name: 'a2a-registry' }, { private_d1_id: resources.d1_database_id },
    { private_d1_id: '00000000-0000-0000-0000-000000000000' }, { private_d1_id: undefined },
    { queue: 'other' }, { dead_letter: resources.queue }, { dead_letter: undefined }]) {
    assert.throws(() => activeConfig({ ...resources, ...bad }, 'out.json'));
  }
});

test('both states bundle privately and exhausted deliveries reach the isolated DLQ', async t => {
  const temp = mkdtempSync(resolve(tmpdir(), 'registry-health-'));
  t.after(() => rmSync(temp, { recursive: true, force: true }));
  const options = { cwd: root, encoding: 'utf8', env: { PATH: process.env.PATH, HOME: temp,
    WRANGLER_SEND_METRICS: 'false', WRANGLER_LOG: 'error', npm_config_offline: 'true', CI: 'true' } };
  const input = resolve(temp, 'resources.json'), output = resolve(temp, 'active.json');
  writeFileSync(input, JSON.stringify(resources));
  const generate = (...args) => execFileSync(process.execPath, ['scripts/health-config.mjs', ...args], {
    ...options, stdio: 'pipe',
  });
  assert.throws(() => generate(input, output));
  generate('--after-google-drain', input, output);
  assert.throws(() => generate('--after-google-drain', input, output));
  const off = resolve(root, 'wrangler.health.jsonc');
  for (const [file, mode] of [[off, 'off'], [output, 'on']]) {
    const config = JSON.parse(readFileSync(file, 'utf8'));
    assert.equal(config.workers_dev, false);
    assert.equal(config.preview_urls, false);
    assert.deepEqual(config.routes, []);
    if (mode === 'off') {
      assert.deepEqual(config.triggers.crons, []);
      assert.deepEqual(config.queues, { producers: [], consumers: [] });
      assert.deepEqual(config.d1_databases, []);
      assert.deepEqual(config.vars, { WRITE_FENCE: '1', HEALTH_ENABLED: '0' });
    }
    execFileSync(resolve(root, 'node_modules/.bin/wrangler'), [
      'deploy', '--dry-run', '--config', file, '--outdir', resolve(temp, mode),
    ], options);
  }
  const config = JSON.parse(readFileSync(output, 'utf8'));
  assert.deepEqual(config.vars, { WRITE_FENCE: '0', HEALTH_ENABLED: '1' });
  assert.deepEqual(config.triggers.crons, ['*/30 * * * *', '15 0 * * *']);
  assert.deepEqual(config.secrets.required, ['JEV_API_KEY']);
  assert.equal(config.d1_databases[0].database_id, resources.private_d1_id);
  const [consumer] = config.queues.consumers;
  assert.equal(consumer.queue, config.queues.producers[0].queue);
  assert.deepEqual(consumer, { queue: resources.queue, dead_letter_queue: resources.dead_letter,
    max_batch_size: 1, max_batch_timeout: 1, max_concurrency: 4, max_retries: 3, retry_delay: 60 });

  // Exercise the real bundle. Only the local retry delay is shortened.
  const observed = Promise.withResolvers();
  const mf = new Miniflare(convertV4MiniflareOptions({
    log: new Log(LogLevel.NONE), workers: [{
      name: config.name, compatibilityDate: config.compatibility_date,
      compatibilityFlags: config.compatibility_flags, modules: true, script: readFileSync(resolve(temp, 'on/health-entry.js'), 'utf8'),
      bindings: { ...config.vars, JEV_API_KEY: 'synthetic' }, d1Databases: ['DB'],
      queueProducers: { HEALTH_QUEUE: consumer.queue },
      queueConsumers: { [consumer.queue]: { maxBatchSize: 1, maxRetries: consumer.max_retries,
        deadLetterQueue: consumer.dead_letter_queue, retryDelay: 0 } },
      outboundService: () => { throw new Error('No external requests permitted'); },
    }, {
      name: 'local-dlq-observer', modules: true, compatibilityDate: config.compatibility_date,
      queueConsumers: { [consumer.dead_letter_queue]: { maxBatchSize: 1 } },
      script: `export default { async queue(batch, env) {
        await env.OBSERVE.fetch('https://fixture.invalid', { method:'POST',
          body:JSON.stringify({queue:batch.queue, body:batch.messages[0].body}) });
      } };`,
      serviceBindings: { OBSERVE: async req => { observed.resolve(await req.json()); return new Response(); } },
    }],
  }));
  try {
    const queue = await mf.getQueueProducer('HEALTH_QUEUE', config.name);
    const bad = { kind: 'maintenance', ids: [], scheduledTime: Date.now() + 86400000 };
    await queue.send(bad);
    const timer = setTimeout(() => observed.reject(new Error('Local DLQ timeout')), 10000);
    try {
      assert.deepEqual(await observed.promise, { queue: resources.dead_letter, body: bad });
    } finally { clearTimeout(timer); }
  } finally { await mf.dispose(); }
});
