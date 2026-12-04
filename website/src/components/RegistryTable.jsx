import React, { useEffect, useMemo, useState } from 'react';
import { api } from '@/lib/api';
import { rowAgent, lastSweep, matchesRegistryFilters } from '@/lib/registryView';
import AgentRow from './AgentRow';
import { startRegistryRefresh } from '@/lib/registryRefresh';
const EMPTY = { q: '', category: '', tag: '', conformance: '', healthy: '' };
function readFilters() { if (typeof window === 'undefined') return EMPTY; const p = new URLSearchParams(location.search); return Object.fromEntries(Object.keys(EMPTY).map((key) => [key, p.get(key) || ''])); }
export default function RegistryTable({ initialAgents, initialCategories = [] }) {
  const [filters, setFilters] = useState(EMPTY);
  const [categories, setCategories] = useState(initialCategories);
  const [records, setRecords] = useState(initialAgents);
  const [refreshState, setRefreshState] = useState('refreshing');
  const [refreshAttempt, setRefreshAttempt] = useState(0);
  useEffect(() => { setFilters(readFilters()); }, []);
  useEffect(() => {
    setRefreshState('refreshing');
    return startRegistryRefresh({
      api, mapAgent: rowAgent, onCategories: setCategories,
      onAgents: (unique) => {
        setRecords(unique);
        setRefreshState('live');
        const count = document.getElementById('registry-count');
        if (count) count.textContent = `${unique.length} agents`;
        const healthy = document.getElementById('registry-healthy');
        if (healthy) healthy.textContent = `${unique.filter((agent) => agent.is_healthy === true).length} reachable`;
        const time = document.getElementById('registry-sweep');
        if (time) {
          const sweep = lastSweep(unique);
          time.textContent = sweep ? `sweep ${sweep.slice(0, 16).replace('T', ' ')} UTC` : 'No sweep recorded';
          if (sweep) { time.dateTime = sweep; time.title = sweep; }
          else { time.removeAttribute('datetime'); time.removeAttribute('title'); }
        }
      },
      onFailure: () => setRefreshState('saved'),
    });
  }, [refreshAttempt]);
  const categoryLabels = useMemo(() => Object.fromEntries(categories.map((c) => [c.slug, c.label])), [categories]);
  const agents = useMemo(() => records.filter((agent) => matchesRegistryFilters(agent, filters)), [filters, records]);
  function update(key, value) { const next = { ...filters, [key]: value }; setFilters(next); const p = new URLSearchParams(); Object.entries(next).forEach(([name, entry]) => entry && p.set(name, entry)); history.replaceState({}, '', `${location.pathname}${p.size ? `?${p}` : ''}`); }
  return <section className="registry-browser">
    <form className="registry-filters" onSubmit={(event) => event.preventDefault()}>
      <label className="registry-search"><span>Search the register</span><input value={filters.q} onChange={(event) => update('q', event.target.value)} placeholder="Agent, provider, or capability" type="search" /></label>
      <label><span>Category</span><select value={filters.category} onChange={(event) => update('category', event.target.value)}><option value="">All categories</option>{categories.filter((c) => c.agent_count > 0 || c.slug === filters.category).map((c) => <option key={c.slug} value={c.slug} title={c.description}>{c.label} ({c.agent_count})</option>)}</select></label>
      <label><span>Conformance</span><select value={filters.conformance} onChange={(event) => update('conformance', event.target.value)}><option value="">Any state</option><option value="standard">Conformant</option><option value="non-standard">Non-conformant</option></select></label>
      <label><span>Reachability</span><select value={filters.healthy} onChange={(event) => update('healthy', event.target.value)}><option value="">Any state</option><option value="true">Reachable</option><option value="false">Unreachable</option></select></label>
    </form>
    <div className="registry-result-line" role="status" aria-live="polite"><span>{agents.length} matching agents{agents.length === records.length ? '' : ` of ${records.length}`}{filters.tag && <> · tag <code>{filters.tag}</code> <button type="button" className="text-action" onClick={() => update('tag', '')}>Clear tag</button></>}</span><span className="page-status">{refreshState === 'saved' ? 'Refresh unavailable. Showing the last available observations.' : refreshState === 'refreshing' ? 'Refreshing observations…' : 'Live observations'}{refreshState === 'saved' && <> <button type="button" className="text-action" onClick={() => setRefreshAttempt((attempt) => attempt + 1)}>Retry refresh</button></>}</span></div>
    <div className="agent-table" aria-label="Registered A2A agents"><div className="agent-table__head" aria-hidden="true"><span>Name / provider</span><span>Protocol</span><span>Uptime</span><span>Evidence</span><span>Last checked</span><span /></div>{agents.map((agent) => <AgentRow key={agent.id} agent={agent} categoryLabel={categoryLabels[agent.category]} />)}</div>
    {agents.length === 0 && <p className="registry-empty">No agents match these parameters. Clear one or more filters.</p>}
  </section>;
}
