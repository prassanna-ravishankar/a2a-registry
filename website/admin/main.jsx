import React, { useEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import './reader.css';

const states = { open: 'Open', follow_up: 'Follow up', reviewed: 'Reviewed' };
const formatter = new Intl.DateTimeFormat('en-GB', { dateStyle: 'medium', timeStyle: 'short', timeZone: 'UTC' });

function Time({ value }) {
  const date = new Date(value);
  return value && Number.isFinite(date.getTime())
    ? <time dateTime={date.toISOString()}>{formatter.format(date)} UTC</time>
    : <span>{value || 'Unavailable'}</span>;
}

async function request(path, options) {
  const response = await fetch('/api/admin/queue' + path, {
    credentials: 'same-origin', cache: 'no-store', redirect: 'error', ...options,
  });
  if (!response.ok) throw response;
  return response.json();
}

function CopyId({ id }) {
  const [message, setMessage] = useState('');
  async function copy() {
    try {
      await navigator.clipboard.writeText(id);
      setMessage('Copied');
    } catch {
      setMessage('Select the ID below to copy it manually.');
    }
  }
  return <div className="copy">
    <button className="quiet" onClick={copy}>Copy agent ID</button>
    <span role="status">{message}</span>
    {message && message !== 'Copied' && <code>{id}</code>}
  </div>;
}

function CaseDetails({ item, onChange, onSave, onReload, onBack, saving, error }) {
  const { agent, flags, state, note } = item;
  const heading = useRef(null);
  useEffect(() => { heading.current.focus(); }, [agent.id]);
  return <>
    <button className="quiet back" onClick={onBack} disabled={saving}>← Back to queue</button>
    <header className="case-head">
      <div className="labels">
        <span className={agent.hidden ? 'hidden' : 'label'}>{agent.hidden ? 'Hidden' : 'Registry review'}</span>
        <span>{agent.review_status || 'Unrated'}</span>
        {agent.category && <span>{agent.category}</span>}
      </div>
      <h2 tabIndex="-1" ref={heading}>{agent.name}</h2>
      <div className="row"><span>By {agent.author}</span><CopyId id={agent.id} /></div>
      <p>{agent.description}</p>
      <details>
        <summary>Listing details</summary>
        <dl>
          <dt>Agent ID</dt><dd><code>{agent.id}</code></dd>
          <dt>Card URL</dt><dd>{agent.well_known_uri}</dd>
          <dt>Task check</dt><dd>{agent.task_conformance_category || 'Unchecked'}</dd>
          <dt>Updated</dt><dd><Time value={agent.updated_at} /></dd>
          {agent.maintainer_notes && <><dt>Public note</dt><dd>{agent.maintainer_notes}</dd></>}
        </dl>
      </details>
    </header>
    <section className="reports">
      <h3>Reports <span>{flags.length}</span></h3>
      {!flags.length && <p>No reports submitted.</p>}
      {flags.map(flag => <article key={flag.id}>
        <div className="row"><strong>{flag.reason}</strong><Time value={flag.flagged_at} /></div>
        {flag.details && <p>{flag.details}</p>}
        <details><summary>Reporter IP</summary><code>{flag.ip_address || 'Unavailable'}</code></details>
      </article>)}
    </section>
    <form onSubmit={onSave} autoComplete="off">
      <fieldset disabled={saving}>
        <legend>Triage status</legend>
        <div className="choices">
          {Object.entries(states).map(([key, text]) => <label key={key} className={key}>
            <input type="radio" name="state" checked={state === key} value={key}
              onChange={() => onChange({ state: key })} />{text}
          </label>)}
        </div>
        <div className="row">
          <label htmlFor="note">Internal note</label><small>{note.length} / 1000</small>
        </div>
        <textarea id="note" rows="4" maxLength="1000" value={note} spellCheck="false"
          placeholder="Add context for the next reviewer…" onChange={event => onChange({ note: event.target.value })} />
      </fieldset>
      {error && <div role="alert">{error === 409
        ? <>Someone else updated this case. Copy any notes you want to keep before reloading.
          <button type="button" onClick={onReload}>Reload latest</button></>
        : 'Save failed. Your edits are still here. Check your connection and try again.'}</div>}
      <div className="row actions">
        <span role="status">{saving ? 'Saving…' : item.dirty ? 'Unsaved changes' : item.saved ? 'Changes saved' : 'Triage only · Listing stays as is'}</span>
        <button className="primary" disabled={!item.dirty || saving || error === 409}>Save changes</button>
      </div>
    </form>
  </>;
}

function Console() {
  const [loadedAt, setLoadedAt] = useState(null);
  const [agents, setAgents] = useState(null);
  const [query, setQuery] = useState('');
  const [filter, setFilter] = useState('all');
  const [selected, setSelected] = useState(null);
  const [item, setItem] = useState(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState(null);
  const [loadError, setLoadError] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [loading, setLoading] = useState(true);
  const trigger = useRef(null);

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    setLoading(true);
    setLoadError(false);
    request(selected ? '/' + encodeURIComponent(selected) : '', { signal }).then(data => {
      if (signal.aborted) return;
      if (!selected) {
        if (!Array.isArray(data.agents)) throw new Error();
        setAgents(data.agents);
        setLoadedAt(new Date().toISOString());
      } else {
        if (data.agent?.id !== selected || !Array.isArray(data.flags)) throw new Error();
        const original = { state: data.state, note: data.note ?? '' };
        setItem({ ...data, ...original, original });
        setAgents(rows => rows.map(row => row.id === selected
          ? { ...row, state: data.state, revision: data.revision, report_count: data.flags.length } : row));
      }
    }).catch(() => { if (!signal.aborted) setLoadError(true); })
      .finally(() => { if (!signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [selected, refresh]);

  useEffect(() => {
    if (!item?.dirty) return;
    function warn(event) {
      event.preventDefault();
      event.returnValue = true;
    }
    window.addEventListener('beforeunload', warn);
    return () => window.removeEventListener('beforeunload', warn);
  }, [item?.dirty]);

  function select(id, button) {
    if (saving || (item?.dirty && !window.confirm('Discard your unsaved changes?'))) return;
    if (button) trigger.current = button;
    setItem(null);
    setError(null);
    setLoadError(false);
    setSelected(id);
    if (id === selected) setRefresh(n => n + 1);
    if (!id) requestAnimationFrame(() => (trigger.current?.isConnected ? trigger.current : document.querySelector('input[type=search]'))?.focus());
  }

  function edit(changes) {
    const next = { ...item, ...changes };
    next.dirty = next.state !== item.original.state || next.note !== item.original.note;
    setItem(next);
    if (error !== 409) setError(null);
  }

  async function save(event) {
    event.preventDefault();
    if (saving || !item.dirty || error === 409) return;
    setSaving(true);
    setError(null);
    try {
      const { state, note, revision } = await request('/' + encodeURIComponent(selected), {
        method: 'PUT', headers: { 'Content-Type': 'application/json', 'X-Registry-Action': 'triage' },
        body: JSON.stringify({ state: item.state, note: item.note, revision: item.revision }),
      });
      if (!Object.hasOwn(states, state) || typeof note !== 'string' || !Number.isInteger(revision)) throw new Error();
      setItem({ ...item, state, note, revision, original: { state, note }, dirty: false, saved: true });
      setAgents(rows => rows.map(row => row.id === selected ? { ...row, state, revision } : row));
    } catch (failure) {
      setError(failure.status || 500);
    } finally {
      setSaving(false);
    }
  }

  const search = query.trim().toLowerCase();
  const matches = (agents || []).filter(agent => [agent.name, agent.author, agent.category, agent.id]
    .some(field => field?.toLowerCase().includes(search)));
  const visible = matches.filter(agent => filter === 'all' || agent.state === filter);
  const retry = <div role="alert">Couldn’t load {selected ? 'this case' : 'the queue'}. Check your sign-in.
    <button onClick={() => setRefresh(n => n + 1)}>Retry</button></div>;

  return <>
    <header className="top">
      <strong><b>A2A</b> Registry</strong>
      {loadedAt && <span>Queue loaded <Time value={loadedAt} /></span>}
    </header>
    <main className={selected ? 'has-detail' : ''}>
      <section className="queue" aria-label="Moderation queue">
        <div className="tools">
          <div className="row"><h1>Moderation</h1>
            <button className="quiet" disabled={saving || loading} onClick={() => select(null)}>Refresh queue</button>
          </div>
          <input type="search" aria-label="Search agents" placeholder="Search name, author, category or ID"
            value={query} onChange={event => setQuery(event.target.value)} />
          <div className="filters">
            {Object.entries({ all: 'All', ...states }).map(([key, name]) =>
              <button key={key} aria-pressed={filter === key} onClick={() => setFilter(key)}>
                {name} <span>{key === 'all' ? matches.length : matches.filter(row => row.state === key).length}</span>
              </button>)}
          </div>
        </div>
        <div className="list">
          {!selected && loadError ? retry : !agents ? <p role="status">Loading queue…</p>
            : !visible.length ? <p role="status">{agents.length ? 'No matching agents.' : 'The queue is empty.'}</p>
            : visible.map(row => <button key={row.id} className="queue-item" aria-current={row.id === selected}
                disabled={saving} onClick={event => { if (selected !== row.id) select(row.id, event.currentTarget); }}>
              <span className="row"><strong>{row.name}</strong><span className={'state ' + row.state}>{states[row.state]}</span></span>
              <span className="author">{row.author}{row.category && ' · ' + row.category}</span>
              <span className="row meta"><span>{row.hidden ? 'Hidden · ' : ''}{row.report_count} {row.report_count === 1 ? 'report' : 'reports'}</span>
                <Time value={row.last_report || row.updated_at} /></span>
            </button>)}
        </div>
      </section>
      <section className="detail" aria-label="Agent review" key={selected}>
        {!selected ? <div className="empty"><h2>Select an agent</h2><p>Review reports and record a triage decision.</p></div>
          : item ? <CaseDetails item={item} onChange={edit} onSave={save} onReload={() => select(selected)}
              onBack={() => select(null)} saving={saving} error={error} />
          : <><button className="quiet back" onClick={() => select(null)}>← Back to queue</button>
            {loadError ? retry : <p role="status">Loading case…</p>}</>}
      </section>
    </main>
  </>;
}

createRoot(document.getElementById('root')).render(<Console />);
