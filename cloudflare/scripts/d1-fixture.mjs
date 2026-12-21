// Loaded only by test_site_build.py. No request can leave this process.
import assert from 'node:assert/strict';
import cp from 'node:child_process';
import { syncBuiltinESMExports } from 'node:module';
import { DatabaseSync } from 'node:sqlite';

const db = new DatabaseSync(process.env.TEST_SQLITE, { readOnly: true });
const id = process.env.REGISTRY_PRIVATE_D1_ID;
const url = 'https://api.cloudflare.com/client/v4/accounts/' + process.env.CLOUDFLARE_ACCOUNT_ID + '/d1/database/' + id;
const original = cp.execFileSync;
cp.execFileSync = (command, args, options) => {
  assert.ok(['npm', 'python3'].includes(command));
  assert.equal(options.env.REGISTRY_D1_READ_TOKEN, undefined);
  assert.equal(options.env.CLOUDFLARE_ACCOUNT_ID, undefined);
  assert.equal(options.env.TEST_SQLITE, undefined);
  return original(command, args, options);
};
syncBuiltinESMExports();
let scans = 0;
globalThis.fetch = async (target, options) => {
  assert.equal(options.redirect, 'error');
  assert.equal(options.headers.authorization, 'Bearer SYNTHETIC_READ_TOKEN');
  if (target === url) {
    assert.equal(options.method, 'GET');
    return Response.json({ success: true, result: { uuid: id,
      name: process.env.TEST_MODE === 'shadow' ? 'a2a-registry' : 'a2a-registry-private' } });
  }
  assert.equal(target, url + '/query');
  assert.equal(options.method, 'POST');
  const { sql, params } = JSON.parse(options.body);
  const statement = db.prepare(sql);
  const args = sql.includes('?1') ? [Object.fromEntries(params.map((v, i) => ['?' + (i + 1), v]))] : params;
  const results = statement.all(...args);
  if (sql.includes('ORDER BY id') && ++scans === 3 && process.env.TEST_MODE === 'drift') results.pop();
  if (sql.includes('AS total_agents')) assert.equal(results[0].avg_response_time_ms, 12);
  return Response.json({ success: true, result: [{ success: true, results, meta: { rows_written: 0 } }] });
};
