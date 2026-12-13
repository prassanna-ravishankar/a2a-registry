-- Preserve timestamps explicitly changed by import. Multiple writes inside a
-- SQLite millisecond still need distinct watermarks for later delta exports.
CREATE TRIGGER agents_set_updated_at
AFTER UPDATE ON agents
FOR EACH ROW WHEN NEW.updated_at = OLD.updated_at
BEGIN
    UPDATE agents
    SET updated_at = CASE
        WHEN OLD.updated_at < strftime('%Y-%m-%dT%H:%M:%f000Z', 'now')
            THEN strftime('%Y-%m-%dT%H:%M:%f000Z', 'now')
        WHEN substr(OLD.updated_at, 21, 6) = '999999'
            THEN strftime('%Y-%m-%dT%H:%M:%S', substr(OLD.updated_at, 1, 19), '+1 second') || '.000000Z'
        ELSE substr(OLD.updated_at, 1, 20) ||
            printf('%06d', cast(substr(OLD.updated_at, 21, 6) AS INTEGER) + 1) || 'Z'
    END
    WHERE id = NEW.id;
END;
