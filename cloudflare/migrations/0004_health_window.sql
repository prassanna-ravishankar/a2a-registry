-- A cached window is exact until its oldest sample drops out. Any other
-- writer invalidates it and reads fall back to the indexed history.
CREATE TABLE agent_health_24h (
    agent_id TEXT PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
    oldest TEXT NOT NULL,
    uptime REAL NOT NULL,
    latency INTEGER NOT NULL
) WITHOUT ROWID;

CREATE TRIGGER window_insert AFTER INSERT ON health_checks
BEGIN
    DELETE FROM agent_health_24h WHERE agent_id = NEW.agent_id;
END;

CREATE TRIGGER window_change AFTER UPDATE OF agent_id, checked_at, success, response_time_ms ON health_checks
BEGIN
    DELETE FROM agent_health_24h WHERE agent_id IN (OLD.agent_id, NEW.agent_id);
END;

CREATE TRIGGER window_delete AFTER DELETE ON health_checks
BEGIN
    DELETE FROM agent_health_24h WHERE agent_id = OLD.agent_id AND oldest <= OLD.checked_at;
END;
