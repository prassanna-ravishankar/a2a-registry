// One registry-record lookup. Cleanup suppresses publication; it does not abort
// the HTTP request or impose a transport deadline.
export function startLiveEvidenceRead({ api, initialAgent, onState }) {
  const id = initialAgent.id;
  let active = true;
  onState({ id, agent: initialAgent, status: 'checking' });
  void (async () => {
    let next;
    try {
      const agent = await api.getAgent(id);
      if (!active) return;
      if (!agent || typeof agent !== 'object' || Array.isArray(agent) || agent.id !== id) {
        throw new Error('Registry record did not match the requested listing');
      }
      next = { id, agent, status: 'available' };
    } catch (problem) {
      next = { id, agent: initialAgent, status: problem?.status === 404 ? 'unavailable' : 'saved' };
    }
    if (active) onState(next);
  })();
  return () => { active = false; };
}
