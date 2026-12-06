import React, { useEffect, useState } from 'react';
import EvidenceLadder from './EvidenceLadder';
import { api } from '@/lib/api';
import { relativeCheck } from '@/lib/registryView';
import { startLiveEvidenceRead } from '@/lib/liveEvidence';

const savedState = (agent) => ({ id: agent.id, agent, status: 'checking' });
const STATUS_TEXT = {
  checking: 'Historical saved observations. Checking the current registry…',
  unavailable: 'Listing unavailable in the current registry. Showing historical saved observations.',
  saved: 'Live evidence unavailable. Showing historical saved observations.',
};

export default function LiveEvidence({ initialAgent }) {
  const [state, setState] = useState(() => savedState(initialAgent));
  useEffect(() => {
    // One lookup per ID. Same-ID prop replacements do not discard a loaded
    // record or replace the saved seed of an in-flight lookup.
    return startLiveEvidenceRead({ api, initialAgent, onState: setState });
  }, [initialAgent.id]);
  // On an ID change, render the new saved seed even before its effect runs.
  const view = state.id === initialAgent.id ? state : savedState(initialAgent);
  const historical = view.status !== 'available';
  const storedTime = view.agent.last_health_check;
  const checked = typeof storedTime === 'string' && Number.isFinite(Date.parse(storedTime)) ? storedTime : null;
  return <div aria-live="polite">
    {STATUS_TEXT[view.status] && <p className="page-status">{STATUS_TEXT[view.status]}</p>}
    <EvidenceLadder agent={view.agent} historical={historical} />
    <p className="mono checked-at">{checked ? <>Last recorded sweep <time dateTime={checked} title={checked}>{relativeCheck(checked)}</time></> : 'Observation time unavailable'}</p>
    {view.status === 'unavailable' && <a href="/">Back to register</a>}
  </div>;
}
