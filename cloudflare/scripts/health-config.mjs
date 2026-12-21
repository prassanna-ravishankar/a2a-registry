// Render a separate private job Worker. No API calls or credentials.
import { readFileSync, writeFileSync } from 'node:fs';
import { dirname, relative, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = fileURLToPath(new URL('../', import.meta.url));
const uuid = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/;

export function activeConfig(resources, output) {
  const { queue, dead_letter, private_d1_id, private_d1_name, d1_database_id } = resources;
  if (typeof private_d1_id !== 'string' || typeof d1_database_id !== 'string' ||
      private_d1_name !== 'a2a-registry-private' || !uuid.test(private_d1_id) ||
      !uuid.test(d1_database_id) || private_d1_id === d1_database_id ||
      private_d1_id === '00000000-0000-0000-0000-000000000000' ||
      queue !== 'a2a-registry-health' || dead_letter !== queue + '-dlq') {
    throw new Error('Expected separate private and shadow D1 IDs and the registry health queue pair');
  }
  const config = JSON.parse(readFileSync(resolve(root, 'wrangler.health.jsonc'), 'utf8'));
  const local = path => relative(dirname(resolve(output)), resolve(root, path));
  return {
    ...config, $schema: local(config.$schema), main: local(config.main),
    vars: { WRITE_FENCE: '0', HEALTH_ENABLED: '1' },
    secrets: { required: ['JEV_API_KEY'] },
    triggers: { crons: ['*/30 * * * *', '15 0 * * *'] },
    d1_databases: [{ binding: 'DB', database_name: private_d1_name, database_id: private_d1_id }],
    queues: {
      producers: [{ binding: 'HEALTH_QUEUE', queue }],
      consumers: [{
        queue, dead_letter_queue: dead_letter, max_batch_size: 1, max_batch_timeout: 1,
        max_concurrency: 4, max_retries: 3, retry_delay: 60,
      }],
    },
  };
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const [flag, input, output, ...rest] = process.argv.slice(2);
  if (flag !== '--after-google-drain' || !input || !output?.endsWith('.json') || rest.length) {
    throw new Error('Usage: node scripts/health-config.mjs --after-google-drain TERRAFORM_WRANGLER_JSON NEW_CONFIG.json');
  }
  const config = activeConfig(JSON.parse(readFileSync(input, 'utf8')), output);
  writeFileSync(output, JSON.stringify(config, null, 2) + '\n', { flag: 'wx', mode: 0o600 });
}
