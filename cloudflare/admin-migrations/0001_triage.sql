CREATE TABLE triage (
    agent_id TEXT PRIMARY KEY NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('open','follow_up','reviewed')),
    note TEXT NOT NULL CHECK(length(note) <= 1000),
    revision INTEGER NOT NULL CHECK(revision > 0),
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
