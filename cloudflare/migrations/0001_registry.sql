-- Consolidates backend/migrations/versions/001 through 013.
-- Writers supply UUIDs and set updated_at on update. Keep all UTC timestamps
-- at six fractional digits so textual ordering also works for imported rows.
CREATE TABLE agents (
    id TEXT PRIMARY KEY NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f000Z', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f000Z', 'now')),
    protocol_version TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL,
    author TEXT NOT NULL,
    well_known_uri TEXT NOT NULL UNIQUE,
    url TEXT NOT NULL,
    version TEXT NOT NULL,
    provider TEXT CHECK (json_valid(provider)),
    documentation_url TEXT,
    capabilities TEXT NOT NULL CHECK (json_valid(capabilities)),
    default_input_modes TEXT NOT NULL CHECK (json_valid(default_input_modes)),
    default_output_modes TEXT NOT NULL CHECK (json_valid(default_output_modes)),
    skills TEXT NOT NULL CHECK (json_valid(skills)),
    hidden INTEGER DEFAULT 0 CHECK (hidden IN (0, 1)),
    flag_count INTEGER DEFAULT 0,
    conformance INTEGER CHECK (conformance IN (0, 1)),
    icon_url TEXT,
    supports_authenticated_extended_card INTEGER CHECK (supports_authenticated_extended_card IN (0, 1)),
    security_requirements TEXT DEFAULT '[]' CHECK (json_valid(security_requirements)),
    security_schemes TEXT DEFAULT '{}' CHECK (json_valid(security_schemes)),
    conformance_errors TEXT CHECK (json_valid(conformance_errors)),
    maintainer_notes TEXT,
    task_conformance_category TEXT CHECK (task_conformance_category IN (
        'WORKING', 'NO_TRANSPORTS', '404', '405', '401', '402', '403', '400',
        'DNS', 'VERSION', 'BAD_RESPONSE', 'BAD_JSON', 'METHOD', 'PARSE',
        'AUTH_BACKEND', 'INPUT', 'BLOCKED', 'INTERNAL', 'TIMEOUT', 'OTHER'
    )),
    task_conformance_passed INTEGER CHECK (task_conformance_passed IN (0, 1)),
    task_conformance_checked_at TEXT,
    task_conformance_response_ms INTEGER,
    jev_score REAL,
    jev_signals TEXT CHECK (json_valid(jev_signals)),
    jev_model TEXT,
    jev_card_sha256 TEXT,
    jev_checked_at TEXT,
    review_status TEXT CHECK (review_status IN ('unscored', 'pending', 'flagged', 'approved', 'rejected')),
    review_approved_sha256 TEXT,
    review_revision INTEGER NOT NULL DEFAULT 0,
    category TEXT,
    category_secondary TEXT,
    category_confidence REAL,
    last_chat_success_at TEXT
);

CREATE INDEX idx_agents_author ON agents(author);
CREATE INDEX idx_agents_created_at ON agents(created_at, id);
CREATE INDEX idx_agents_review_status ON agents(review_status) WHERE review_status IS NOT NULL;
CREATE INDEX idx_agents_category ON agents(category) WHERE category IS NOT NULL;
CREATE INDEX idx_agents_category_secondary ON agents(category_secondary) WHERE category_secondary IS NOT NULL;

CREATE TABLE health_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    checked_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f000Z', 'now')),
    status_code INTEGER,
    response_time_ms INTEGER,
    success INTEGER NOT NULL CHECK (success IN (0, 1)),
    error_message TEXT,
    source TEXT NOT NULL DEFAULT 'worker'
);

CREATE INDEX idx_health_checks_agent_time ON health_checks(agent_id, checked_at DESC);
CREATE INDEX idx_health_checks_checked_at ON health_checks(checked_at DESC);
CREATE INDEX idx_health_checks_success ON health_checks(success, checked_at DESC);
CREATE INDEX idx_health_checks_source ON health_checks(agent_id, source, checked_at DESC);

CREATE TABLE agent_flags (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    flagged_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f000Z', 'now')),
    reason TEXT,
    ip_address TEXT,
    details TEXT
);

CREATE INDEX idx_agent_flags_agent_id ON agent_flags(agent_id);
CREATE INDEX idx_agent_flags_flagged_at ON agent_flags(flagged_at DESC);

CREATE TABLE rate_limit_counters (
    scope TEXT NOT NULL,
    window_end INTEGER NOT NULL,
    used INTEGER NOT NULL CHECK (used >= 0),
    PRIMARY KEY (scope, window_end)
);

CREATE INDEX rate_limit_counters_window_end_idx ON rate_limit_counters(window_end);

CREATE TABLE admin_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    action TEXT NOT NULL CHECK (action IN ('approve', 'reject')),
    previous_status TEXT,
    card_sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f000Z', 'now'))
);

CREATE INDEX admin_actions_agent_idx ON admin_actions(agent_id, created_at DESC);
