import React from 'react';
import { trustLevel, TRUST_LEVELS } from '@/lib/trust';

export default function EvidenceLadder({ agent, compact = false, className = '', historical = false }) {
  const trust = trustLevel(agent);
  const detail = TRUST_LEVELS.map((item, index) => {
    if (index === 1) return `${item.label}: ${agent?.conformance === false ? 'failed' : agent?.conformance === true ? 'yes' : 'not checked'}`;
    return `${item.label}: ${trust.evidence[index] ? 'yes' : 'not observed'}`;
  }).join(', ');

  return (
    <span
      className={`evidence-ladder ${compact ? 'evidence-ladder--compact' : ''} ${className}`.trim()}
      role={historical ? 'img' : undefined}
      aria-label={`${historical ? 'Historical evidence' : 'Evidence'} level: ${trust.label}. ${detail}`}
      title={historical ? `Historical saved observations. ${detail}` : detail}
    >
      <span className="evidence-ladder__marks" aria-hidden="true">
        {TRUST_LEVELS.map((item, index) => (
          <span
            key={item.key}
            className={`evidence-ladder__mark ${trust.evidence[index] ? 'is-filled' : ''} ${index === 1 && agent?.conformance === false ? 'is-caveat' : ''}`}
          />
        ))}
      </span>
      <span className="evidence-ladder__label">{trust.label}</span>
    </span>
  );
}
