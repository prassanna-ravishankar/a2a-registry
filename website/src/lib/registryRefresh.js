import { rankAgents } from './registryView.js';

export const REGISTRY_REFRESH_BUDGET_MS = 15_000;

// One public GET refresh attempt. The agents walk publishes once; categories
// remain independently best-effort. Cleanup aborts both, including body reads.
export function startRegistryRefresh({
  api, mapAgent, onAgents, onCategories, onFailure,
  timeoutMs = REGISTRY_REFRESH_BUDGET_MS,
  clock = { now: () => performance.now(), setTimeout: (fn, ms) => globalThis.setTimeout(fn, ms), clearTimeout: (id) => globalThis.clearTimeout(id) },
}) {
  const controller = new AbortController();
  const { signal } = controller;
  const deadline = clock.now() + timeoutMs;
  const timeout = new DOMException('Registry refresh budget expired', 'TimeoutError');
  let active = true;
  let rejectAborted;
  const aborted = new Promise((_, reject) => { rejectAborted = reject; });
  // The deadline can be reached before any request attaches its race handler.
  void aborted.catch(() => {});
  const onAbort = () => rejectAborted(signal.reason);
  signal.addEventListener('abort', onAbort, { once: true });
  const timer = clock.setTimeout(() => controller.abort(timeout), timeoutMs);
  function dispose() { clock.clearTimeout(timer); signal.removeEventListener('abort', onAbort); }
  function check() {
    if (!signal.aborted && clock.now() >= deadline) controller.abort(timeout);
    if (signal.aborted) throw signal.reason;
  }
  function request(operation) {
    try {
      check();
      // Race as well as abort: a late/noncooperative transport cannot keep this
      // attempt alive or publish after its deadline. Its rejection is consumed.
      return Promise.race([Promise.resolve(operation()), aborted]);
    } catch (error) { return Promise.reject(error); }
  }
  const categories = request(() => api.getCategories({ signal })).then((value) => {
    if (!active) return;
    try { check(); } catch { return; }
    if (Array.isArray(value) && value.every((c) => c && typeof c.slug === 'string' && typeof c.label === 'string')) onCategories(value);
  }, () => {});
  const agents = (async () => {
    const all = [];
    for (let offset = 0; ; offset += 100) {
      // sort=created: a stable walk, ranked once below. Offset pages are still
      // observations, not a transactional catalog snapshot.
      const page = await request(() => api.getAgents({ limit: 100, offset, sort: 'created' }, { signal }));
      check();
      all.push(...page.agents);
      if (page.agents.length < 100 || all.length >= page.total) break;
    }
    const unique = [...new Map(all.map((agent) => [agent.id, agent])).values()];
    check();
    return rankAgents(unique).map(mapAgent);
  })().then((rows) => {
    if (!active) return;
    try { check(); } catch (error) { onFailure(error); return; }
    onAgents(rows);
  }, (error) => { if (active) onFailure(error); });
  // Callback/DOM errors are not reclassified as transport errors. All branches
  // settle or hit the one deadline, even if the other branch already succeeded.
  void Promise.allSettled([agents, categories]).then(dispose);
  return () => { active = false; controller.abort(new DOMException('Refresh cancelled', 'AbortError')); dispose(); };
}
