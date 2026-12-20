import assert from 'node:assert/strict';
import { readdir } from 'node:fs/promises';

const origin = new URL(process.argv[2]);
assert.equal(origin.hostname, '127.0.0.1');

async function check(path, status) {
  const response = await fetch(new URL(path, origin), { redirect: 'manual' });
  assert.equal(response.status, status, path);
  return response;
}

const snapshot = await (await check('/registry-snapshot.json', 200)).json();
assert.equal(snapshot.total, 1);
const [agent] = snapshot.agents;
assert.equal(agent.id, '7f3ae170-56f2-4cf2-a497-6e5cbbf72501');
assert.equal((await (await check('/api/agents', 200)).json()).agents[0].id, agent.id);
for (const path of ['/', '/agents/' + agent.id + '/']) {
  assert.ok((await (await check(path, 200)).text()).includes(agent.name), path);
}
assert.equal((await check('/agents/', 301)).headers.get('location'), '/');
await check('/agents/missing/', 404);
const files = await readdir('.wrangler/site/assets');
const adminScripts = files.filter(name => /^Admin\..*\.js$/.test(name));
assert.ok(adminScripts.length);
for (const path of ['/admin', '/admin/', '/admin/index.html', '/%61dmin', '/api/admin/snapshot']) {
  await check(path, 403);
}
for (const script of adminScripts) await check('/assets/' + script, 403);
console.log('D1 fixture, static pages, redirects and private admin paths passed');
