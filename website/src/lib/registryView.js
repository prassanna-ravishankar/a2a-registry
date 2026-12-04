const normalizeSearch = (value) => String(value ?? '').toLowerCase().replace(/\s+/g, ' ').trim();

// Derive this before compacting rows: the display excerpt is deliberately short,
// but discovery must include the full declared description and skills.
function agentSearchText(agent) {
  return normalizeSearch([
    agent.name, agent.description, agent.author, agent.provider?.organization,
    agent.url, agent.wellKnownURI,
    ...(agent.tags || []),
    ...(agent.skills || []).flatMap((skill) => [skill.name, skill.description, ...(skill.tags || [])]),
    ...Object.entries(agent.capabilities || {}).filter(([, enabled]) => enabled === true).map(([name]) => name),
  ].filter((value) => value != null).join(' '));
}

export function matchesRegistryFilters(agent, filters) {
  const query = normalizeSearch(filters.q);
  const tagged = !filters.tag || (agent.tags || []).includes(filters.tag);
  const conformant = !filters.conformance || (filters.conformance === 'standard' ? agent.conformance === true : agent.conformance !== true);
  const healthy = !filters.healthy || String(agent.is_healthy) === filters.healthy;
  const categorised = !filters.category || agent.category === filters.category || agent.category_secondary === filters.category;
  return (!query || agent.searchText.includes(query)) && tagged && conformant && healthy && categorised;
}

export function rowAgent(agent) {
  const fields = ['id', 'name', 'author', 'provider', 'protocolVersion', 'uptime_percentage', 'is_healthy', 'conformance', 'task_conformance', 'last_health_check', 'wellKnownURI', 'category', 'category_secondary'];
  return { searchText: agentSearchText(agent), ...Object.fromEntries(fields.map((key) => [key, agent[key]])), description: String(agent.description || '').slice(0, 300), tags: agent.tags || [...new Set((agent.skills || []).flatMap((skill) => skill.tags || []))] };
}

export function lastSweep(agents) {
  const times = agents.map((agent) => Date.parse(agent.last_health_check)).filter(Number.isFinite);
  return times.length ? new Date(Math.max(...times)).toISOString() : null;
}

export function relativeCheck(value) {
  const time = Date.parse(value);
  if (!Number.isFinite(time)) return 'not checked';
  const minutes = Math.max(0, Math.floor((Date.now() - time) / 60000));
  if (minutes < 1) return 'just now';
  if (minutes < 60) return `${minutes} min ago`;
  if (minutes < 1440) return `${Math.floor(minutes / 60)} hr ago`;
  const days = Math.floor(minutes / 1440);
  return `${days} day${days === 1 ? '' : 's'} ago`;
}
