import assert from 'node:assert/strict';
import { test } from 'node:test';
import { matchesRegistryFilters, rowAgent } from './registryView.js';
const card = { id: 'fixture', name: 'Calendar helper', author: 'Independent author', description: `${'x'.repeat(300)} Invoice reconciliation`, provider: { organization: 'Acme Automation' }, url: 'https://fixture.invalid/a2a', wellKnownURI: 'https://cards.invalid/card.json', skills: [{ name: 'Bookkeeping', description: 'Match receipts', tags: ['ledger'] }], capabilities: { streaming: true, pushNotifications: false }, category: 'productivity', category_secondary: 'finance', conformance: true, is_healthy: true };
const matches = (row, q, rest = {}) => matchesRegistryFilters(row, { q, ...rest });
for (const query of ['Calendar', 'independent author', 'invoice reconciliation', 'Acme Automation', 'Bookkeeping', 'Match receipts', 'ledger', 'streaming', 'fixture.invalid', 'cards.invalid']) {
  test(`finds declared ${query}`, () => assert.equal(matches(rowAgent(card), query), true));
}
test('normalizes case and whitespace; retains substring and empty query behavior', () => {
  const row = rowAgent(card);
  for (const q of ['  ACME\t automation ', 'keeping', ' \n ']) assert.equal(matches(row, q), true);
});
test('does not index absent/false capabilities, coercion artifacts or arbitrary fields', () => {
  const row = rowAgent({ ...card, maintainer_notes: 'private-index-sentinel' });
  for (const q of ['pushNotifications', 'nonexistent', '[object Object]', 'undefined', 'private-index-sentinel']) assert.equal(matches(row, q), false, q);
  assert.equal(matches(rowAgent({ id: 'empty' }), 'undefined'), false);
});
test('query intersects all filters, including secondary category and unknown conformance', () => {
  const row = rowAgent(card);
  const filters = { tag: 'ledger', category: 'finance', conformance: 'standard', healthy: 'true' };
  assert.equal(matches(row, 'bookkeeping', filters), true);
  for (const override of [{ tag: 'other' }, { category: 'other' }, { conformance: 'non-standard' }, { healthy: 'false' }]) assert.equal(matches(row, 'bookkeeping', { ...filters, ...override }), false);
  assert.equal(matches(row, 'no-match', filters), false);
  assert.equal(matches(rowAgent({ ...card, conformance: null, is_healthy: false }), 'ledger', { conformance: 'non-standard', healthy: 'false' }), true);
});
test('static JSON serialization and live mapping agree; rendered excerpt remains unchanged', () => {
  const saved = JSON.parse(JSON.stringify(rowAgent(card)));
  const live = rowAgent(JSON.parse(JSON.stringify(card)));
  assert.deepEqual(saved, JSON.parse(JSON.stringify(live)));
  for (const q of ['invoice reconciliation', 'acme', 'bookkeeping', 'ledger', 'streaming', 'missing']) assert.equal(matches(saved, q), matches(live, q));
  assert.equal(saved.description, card.description.slice(0, 300));
  assert.equal('skills' in saved, false);
  assert.equal('capabilities' in saved, false);
});
