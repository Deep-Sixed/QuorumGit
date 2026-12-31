-- Dispatcher recovery hardening, ticket 1: invocation-specific worker records.
--
-- room_workers: one row per agent process the dispatcher starts for a claimed
-- delivery. It is written in the same transaction as the claim, before the
-- process exists, and names that single invocation: (delivery_id, fence) plus
-- a random `invocation` marker that is never reused.
--
-- The row replaces room_deliveries.worker_pgid, which stored a bare process
-- group number on the delivery and was later used to send signals. A number
-- says nothing about which process holds it now, so nothing is copied from
-- that column, and no code path signals a process from anything stored here
-- either: pid, process_start, host_id, boot_id and pid_namespace are evidence
-- for a person reading an alert, not a handle.
--
-- cleanup records what the dispatcher that started the process could itself
-- establish when the invocation ended:
--   complete    the process was never started; or it exited and was reaped by
--               the dispatcher that started it; or that dispatcher terminated
--               its whole process group while still holding it unreaped.
--   unverified  anything else, including every invocation settled by recovery
--               after the dispatcher that started it was gone.
-- 'complete' is a statement about that one process group. It does not say
-- that no descendant left the group and survived.
--
-- A delivery whose latest invocation ended 'unverified' is never retried
-- automatically, and re-queuing it requires an explicit acknowledgement by
-- the room owner or an operator, recorded here once and never changed.

-- quorumgit-statement
CREATE TABLE room_workers (
    id INTEGER PRIMARY KEY,
    delivery_id INTEGER NOT NULL REFERENCES room_deliveries(id),
    fence INTEGER NOT NULL CHECK (fence > 0),
    invocation TEXT NOT NULL UNIQUE
        CHECK (length(invocation) = 32 AND invocation NOT GLOB '*[^0-9a-f]*'),
    launched_by TEXT NOT NULL CHECK (launched_by <> ''),
    -- 'dispatcher': recorded by the dispatcher that claimed the delivery.
    -- 'recovery': recorded by a later dispatcher for a claim that had no
    -- invocation record (a store upgraded while a turn was running).
    origin TEXT NOT NULL DEFAULT 'dispatcher' CHECK (origin IN ('dispatcher', 'recovery')),
    host_id TEXT,
    boot_id TEXT,
    pid_namespace TEXT,
    pid INTEGER CHECK (pid IS NULL OR pid > 0),
    process_start TEXT,
    state TEXT NOT NULL DEFAULT 'launching'
        CHECK (state IN ('launching', 'running', 'ended')),
    cleanup TEXT CHECK (cleanup IN ('complete', 'unverified')),
    end_reason TEXT,
    detail TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(detail)),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    started_at INTEGER,
    ended_at INTEGER,
    acknowledged_at INTEGER,
    acknowledged_by_agent_id INTEGER REFERENCES agents(id),
    UNIQUE (delivery_id, fence),
    CHECK (state <> 'launching' OR (pid IS NULL AND process_start IS NULL AND started_at IS NULL)),
    CHECK (state <> 'running' OR (pid IS NOT NULL AND started_at IS NOT NULL)),
    CHECK ((state = 'ended') = (cleanup IS NOT NULL)),
    CHECK ((state = 'ended') = (ended_at IS NOT NULL)),
    CHECK ((state = 'ended') = (end_reason IS NOT NULL)),
    CHECK ((acknowledged_at IS NULL) = (acknowledged_by_agent_id IS NULL)),
    CHECK (acknowledged_at IS NULL OR cleanup = 'unverified')
);

-- quorumgit-statement
CREATE INDEX room_workers_unresolved ON room_workers(id) WHERE state <> 'ended';

-- An invocation record can only be opened for the claim it belongs to, and
-- only as 'launching': before any process exists.
-- quorumgit-statement
CREATE TRIGGER room_workers_require_current_claim
BEFORE INSERT ON room_workers
WHEN NEW.state <> 'launching'
  OR NOT EXISTS (
        SELECT 1 FROM room_deliveries d
        WHERE d.id = NEW.delivery_id AND d.state = 'claimed' AND d.fence = NEW.fence
     )
BEGIN
    SELECT RAISE(ABORT, 'a room worker must be opened as launching for a current claim');
END;

-- quorumgit-statement
CREATE TRIGGER room_workers_identity_is_immutable
BEFORE UPDATE ON room_workers
WHEN NEW.id IS NOT OLD.id
  OR NEW.delivery_id IS NOT OLD.delivery_id
  OR NEW.fence IS NOT OLD.fence
  OR NEW.invocation IS NOT OLD.invocation
  OR NEW.launched_by IS NOT OLD.launched_by
  OR NEW.origin IS NOT OLD.origin
  OR NEW.host_id IS NOT OLD.host_id
  OR NEW.boot_id IS NOT OLD.boot_id
  OR NEW.pid_namespace IS NOT OLD.pid_namespace
  OR NEW.created_at IS NOT OLD.created_at
  OR (OLD.state <> 'launching' AND (
          NEW.pid IS NOT OLD.pid
       OR NEW.process_start IS NOT OLD.process_start
       OR NEW.started_at IS NOT OLD.started_at))
  OR (OLD.state = 'launching' AND NEW.state = 'ended' AND (
          NEW.pid IS NOT NULL
       OR NEW.process_start IS NOT NULL
       OR NEW.started_at IS NOT NULL))
BEGIN
    SELECT RAISE(ABORT, 'a room worker''s identity cannot be changed');
END;

-- quorumgit-statement
CREATE TRIGGER room_workers_valid_transition
BEFORE UPDATE OF state ON room_workers
WHEN OLD.state <> NEW.state AND NOT (
       (OLD.state = 'launching' AND NEW.state IN ('running', 'ended'))
    OR (OLD.state = 'running'   AND NEW.state = 'ended')
)
BEGIN
    SELECT RAISE(ABORT, 'invalid room worker state transition');
END;

-- Once ended, the outcome is final. The only later change is one
-- acknowledgement of an unverified cleanup. (Leaving 'ended' is refused by
-- room_workers_valid_transition, and would also have to clear cleanup.)
-- quorumgit-statement
CREATE TRIGGER room_workers_ended_is_final
BEFORE UPDATE ON room_workers
WHEN OLD.state = 'ended' AND (
       NEW.cleanup IS NOT OLD.cleanup
    OR NEW.end_reason IS NOT OLD.end_reason
    OR NEW.detail IS NOT OLD.detail
    OR NEW.ended_at IS NOT OLD.ended_at
    OR OLD.acknowledged_at IS NOT NULL
)
BEGIN
    SELECT RAISE(ABORT, 'an ended room worker can only be acknowledged, once');
END;

-- quorumgit-statement
CREATE TRIGGER room_workers_no_delete
BEFORE DELETE ON room_workers
BEGIN
    SELECT RAISE(ABORT, 'room_workers rows are never deleted');
END;
