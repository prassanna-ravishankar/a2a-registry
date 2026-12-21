// Read the private registry through Cloudflare's query endpoint. The dedicated
// CI identity needs D1 Read only. No dashboard, export or deployment credentials.
import { listAgents, registrySnapshot, visible } from '../src/registry.ts';

async function reader() {
  const { CLOUDFLARE_ACCOUNT_ID: account, REGISTRY_PRIVATE_D1_ID: id, REGISTRY_D1_READ_TOKEN: token } = process.env;
  if (!/^[a-f0-9]{32}$/.test(account) || !/^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/.test(id) || !token?.trim())
    throw new Error('Missing D1 read configuration');
  const url = `https://api.cloudflare.com/client/v4/accounts/${account}/d1/database/${id}`;
  async function request(query) {
    const response = await fetch(url + (query ? '/query' : ''), {
      method: query ? 'POST' : 'GET', redirect: 'error', signal: AbortSignal.timeout(60_000),
      headers: { authorization: 'Bearer ' + token, 'content-type': 'application/json' },
      body: query && JSON.stringify(query),
    });
    if (!response.ok) throw new Error(`D1 read failed (HTTP ${response.status})`);
    const data = await response.json();
    if (data.success !== true) throw new Error('D1 read failed');
    return data.result;
  }
  const database = await request();
  if (database.uuid !== id || database.name !== 'a2a-registry-private') throw new Error('Wrong registry database');
  return {
    prepare(sql) {
      if (!/^\s*(SELECT|WITH)\b/i.test(sql) || /;|\b(DELETE|INSERT|REPLACE|UPDATE|DROP|ALTER|CREATE|PRAGMA)\b/i.test(sql))
        throw new Error('Expected one registry read');
      let params = [];
      return {
        bind(...args) { params = args; return this; },
        async all() {
          const result = await request({ sql, params });
          if (result?.length !== 1 || result[0].success !== true || !Array.isArray(result[0].results) ||
              result[0].meta?.changed_db || result[0].meta?.rows_written > 0) throw new Error('Invalid D1 read result');
          return result[0];
        },
        async first() { return (await this.all()).results[0]; },
      };
    },
    async batch(statements) {
      const results = [];
      for (const statement of statements) results.push(await statement.all());
      return results;
    },
  };
}

export async function refresh() {
  const db = await reader();
  const revisions = async () => (await db.prepare(
    `SELECT id, updated_at, review_revision FROM agents WHERE ${visible} ORDER BY id`
  ).all()).results.map(row => [row.id, row.updated_at, row.review_revision]);
  const start = await revisions();
  const remaining = new Set(start.map(([id]) => id));
  const agents = [];
  for (let offset = 0; offset < start.length; offset += 50) {
    const page = await listAgents(db, { sort: 'created', limit: 50, offset });
    if (page.total !== start.length || page.agents.length !== Math.min(50, start.length - offset) ||
        page.agents.some(agent => !remaining.delete(agent.id))) throw new Error('Listing set changed during refresh');
    agents.push(...page.agents);
  }
  const snapshot = await registrySnapshot(db, agents);
  async function verify() {
    // REST calls do not share a transaction. Fail closed if a listing was
    // edited, hidden, withdrawn or added before the staged build is ready.
    if (JSON.stringify(await revisions()) !== JSON.stringify(start))
      throw new Error('Listing revisions changed during refresh');
  }
  await verify();
  return { snapshot, verify };
}

// Recheck the staged version after upload while the deploy token is absent.
export async function assertCurrent(snapshot) {
  const db = await reader();
  const result = await db.prepare(`SELECT id, updated_at FROM agents WHERE ${visible} ORDER BY id`).all();
  const staged = new Map(snapshot.agents.map(agent => [agent.id, agent.updated_at]));
  if (!staged.size || staged.size !== snapshot.total || result.results.length !== staged.size ||
      result.results.some(row => staged.get(row.id) !== row.updated_at.replace(/\.000000Z$/, 'Z')))
    throw new Error('Public listings changed after upload');
}
