-- Store sufficient statistics so a multi-day average weights each timed
-- success equally. Failed checks and successes without timings have no weight.
CREATE TABLE uptime_daily (
    agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    day TEXT NOT NULL,
    checks INTEGER NOT NULL,
    successes INTEGER NOT NULL,
    timed INTEGER NOT NULL,
    elapsed INTEGER NOT NULL,
    PRIMARY KEY (agent_id, day)
) WITHOUT ROWID;

CREATE VIEW uptime_samples AS
SELECT agent_id, substr(checked_at, 1, 10) AS day, checked_at, success,
       CASE WHEN success THEN response_time_ms END AS latency
FROM health_checks;

INSERT INTO uptime_daily
SELECT agent_id, day, count(*), sum(success), count(latency), coalesce(sum(latency), 0)
FROM uptime_samples GROUP BY agent_id, day;

CREATE TRIGGER uptime_insert AFTER INSERT ON health_checks
BEGIN
    INSERT INTO uptime_daily VALUES (
        NEW.agent_id, substr(NEW.checked_at, 1, 10), 1, NEW.success,
        NEW.success AND NEW.response_time_ms IS NOT NULL,
        NEW.success * coalesce(NEW.response_time_ms, 0)
    )
    ON CONFLICT(agent_id, day) DO UPDATE SET
        checks = checks + 1,
        successes = successes + excluded.successes,
        timed = timed + excluded.timed,
        elapsed = elapsed + excluded.elapsed;
END;

CREATE TRIGGER uptime_delete AFTER DELETE ON health_checks
BEGIN
    UPDATE uptime_daily SET
        checks = checks - 1,
        successes = successes - OLD.success,
        timed = timed - (OLD.success AND OLD.response_time_ms IS NOT NULL),
        elapsed = elapsed - OLD.success * coalesce(OLD.response_time_ms, 0)
    WHERE agent_id = OLD.agent_id AND day = substr(OLD.checked_at, 1, 10);
    DELETE FROM uptime_daily
    WHERE agent_id = OLD.agent_id AND day = substr(OLD.checked_at, 1, 10) AND checks = 0;
END;

-- Corrections can move a sample between agents or days. Recompute just
-- those buckets from the underlying rows, including an emptied source.
CREATE TRIGGER uptime_correct AFTER UPDATE OF agent_id, checked_at, success, response_time_ms ON health_checks
BEGIN
    DELETE FROM uptime_daily
    WHERE (agent_id, day) IN ((OLD.agent_id, substr(OLD.checked_at, 1, 10)),
                              (NEW.agent_id, substr(NEW.checked_at, 1, 10)));
    INSERT INTO uptime_daily
    SELECT agent_id, day, count(*), sum(success), count(latency), coalesce(sum(latency), 0)
    FROM uptime_samples
    WHERE (agent_id, day) IN ((OLD.agent_id, substr(OLD.checked_at, 1, 10)),
                              (NEW.agent_id, substr(NEW.checked_at, 1, 10)))
    GROUP BY agent_id, day;
END;
