import React, { useEffect, useState } from 'react';
import { createRoot } from 'react-dom/client';
import './reader.css';

const snapshot = import.meta.env.VITE_REGISTRY_SNAPSHOT;
const date = new Intl.DateTimeFormat('en-GB', { dateStyle: 'medium', timeStyle: 'short', timeZone: 'UTC' });

function Reader() {
  const [flags, setFlags] = useState(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    async function read() {
      const reports = [];
      for (;;) {
        const response = await fetch('/api/admin/flags?limit=100&offset=' + reports.length, {
          credentials: 'same-origin', cache: 'no-store', redirect: 'error', signal: controller.signal,
        });
        if (!response.ok) throw new Error();
        const page = await response.json();
        if (!Array.isArray(page.flags)) throw new Error();
        reports.push(...page.flags);
        if (page.flags.length < 100) break;
      }
      setFlags(reports);
    }
    read().catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, []);
  return <main>
    <header>
      <span>A2A Registry / Admin</span>
      <h1>Flagged agents</h1>
      <p>Read-only snapshot · {snapshot}</p>
    </header>
    {failed ? <section role="alert">Couldn’t load reports. Reload to check your sign-in.
      <button onClick={() => location.reload()}>Reload</button></section>
      : flags === null ? <p role="status">Loading reports…</p>
      : <><p role="status">{flags.length === 0 ? 'No reports' : flags.length + (flags.length === 1 ? ' report' : ' reports')} · Newest first</p>
        {flags.map(flag => <article key={flag.id}>
          <div><strong>{flag.reason || 'Other'}</strong>
            <time dateTime={flag.flagged_at}>{date.format(new Date(flag.flagged_at))} UTC</time></div>
          <h2>{flag.agent_name || flag.agent_id}</h2>
          {flag.details && <p>{flag.details}</p>}
          <details><summary>Report details</summary>
            <p>Agent ID · {flag.agent_id}</p><p>Reporter IP · {flag.ip_address || 'Unavailable'}</p>
          </details>
        </article>)}</>}
  </main>;
}

createRoot(document.getElementById('root')).render(<Reader />);
