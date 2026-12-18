-- Autonomous dispatcher (docs/design/conversation-rooms.md, milestone 3).
--
-- dispatcher_leases: at most one dispatcher drives rooms at a time. A
-- dispatcher holds the lease while it runs and renews it; another may take
-- over only after it expires, and must then recover the previous holder's
-- claimed deliveries before claiming anything new.
--
-- rooms.deadline_at: optional wall-clock end for a room (owner decision 4).
--
-- room_alerts: persistent notices for the owner (owner decision 1) when a
-- room needs a person: it is blocked, stalled or failed, or a turn's outcome
-- is uncertain. Alerts are kept; acknowledging one records who and when and
-- changes nothing else.

-- quorumgit-statement
CREATE TABLE dispatcher_leases (
    name TEXT PRIMARY KEY CHECK (name <> ''),
    holder TEXT NOT NULL CHECK (holder <> ''),
    acquired_at INTEGER NOT NULL DEFAULT (unixepoch()),
    expires_at INTEGER NOT NULL
);

-- quorumgit-statement
ALTER TABLE rooms ADD COLUMN deadline_at INTEGER;

-- quorumgit-statement
CREATE TABLE room_alerts (
    id INTEGER PRIMARY KEY,
    room_id INTEGER NOT NULL REFERENCES rooms(id),
    kind TEXT NOT NULL CHECK (kind IN ('blocked', 'stalled', 'failed', 'uncertain')),
    detail TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(detail)),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    acknowledged_at INTEGER,
    acknowledged_by_agent_id INTEGER REFERENCES agents(id),
    CHECK ((acknowledged_at IS NULL) = (acknowledged_by_agent_id IS NULL))
);

-- quorumgit-statement
CREATE INDEX room_alerts_open ON room_alerts(room_id) WHERE acknowledged_at IS NULL;

-- quorumgit-statement
CREATE TRIGGER room_alerts_acknowledge_only
BEFORE UPDATE ON room_alerts
WHEN OLD.acknowledged_at IS NOT NULL
  OR NEW.id IS NOT OLD.id
  OR NEW.room_id IS NOT OLD.room_id
  OR NEW.kind IS NOT OLD.kind
  OR NEW.detail IS NOT OLD.detail
  OR NEW.created_at IS NOT OLD.created_at
BEGIN
    SELECT RAISE(ABORT, 'room alerts can only be acknowledged, once');
END;

-- quorumgit-statement
CREATE TRIGGER room_alerts_no_delete
BEFORE DELETE ON room_alerts
BEGIN
    SELECT RAISE(ABORT, 'room alerts are never deleted');
END;
