-- Conversation rooms (docs/design/conversation-rooms.md, milestone 1).
--
-- A room is a persistent conversation between registered agents who take
-- turns in a fixed seat order. The transcript is append-only. A delivery is
-- the obligation to invoke one participant once; its state machine is
-- enforced here so no caller (CLI, a future dispatcher, a hand-edited script)
-- can move a delivery backwards or out of a terminal state. At most one
-- delivery per room is live at a time, which is what makes turns sequential.
--
-- Rooms record conversation only. Nothing here references or can change an
-- approval: a room's outcome authorizes nothing.

-- quorumgit-statement
CREATE TABLE rooms (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE CHECK (name <> ''),
    topic TEXT NOT NULL CHECK (topic <> ''),
    mode TEXT NOT NULL DEFAULT 'talk' CHECK (mode IN ('talk')),
    schedule TEXT NOT NULL DEFAULT 'round_robin'
        CHECK (schedule IN ('round_robin')),
    owner_agent_id INTEGER NOT NULL REFERENCES agents(id),
    status TEXT NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'running', 'closed')),
    max_turns INTEGER NOT NULL DEFAULT 6 CHECK (max_turns >= 1),
    min_turns INTEGER NOT NULL DEFAULT 0 CHECK (min_turns >= 0),
    max_attempts INTEGER NOT NULL DEFAULT 2 CHECK (max_attempts >= 1),
    -- Turns are reserved when a delivery is claimed, so a crash can waste a
    -- turn but can never exceed max_turns.
    turns_reserved INTEGER NOT NULL DEFAULT 0
        CHECK (turns_reserved >= 0 AND turns_reserved <= max_turns),
    outcome TEXT CHECK (outcome IN (
        'consensus', 'turn_limit', 'blocked', 'stalled', 'failed',
        'closed_by_owner'
    )),
    outcome_detail TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(outcome_detail)),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    closed_at INTEGER,
    CHECK ((status = 'closed') = (outcome IS NOT NULL)),
    CHECK ((status = 'closed') = (closed_at IS NOT NULL))
);

-- Agents an operator has authorized to create rooms. Operators may always
-- create rooms; until the first operator exists the store is in bootstrap
-- mode, as for every other administrative action.
-- quorumgit-statement
CREATE TABLE room_creators (
    agent_id INTEGER PRIMARY KEY REFERENCES agents(id),
    granted_by_agent_id INTEGER REFERENCES agents(id),
    granted_at INTEGER NOT NULL DEFAULT (unixepoch())
);

-- quorumgit-statement
CREATE TABLE room_participants (
    id INTEGER PRIMARY KEY,
    room_id INTEGER NOT NULL REFERENCES rooms(id),
    agent_id INTEGER NOT NULL REFERENCES agents(id),
    seat INTEGER NOT NULL CHECK (seat >= 0),
    -- A seat names an operator-controlled adapter profile and nothing more:
    -- no per-seat command, sandbox, environment or credential override.
    adapter_profile TEXT NOT NULL CHECK (adapter_profile <> ''),
    -- Highest room_messages.id already delivered to this participant.
    cursor_message_id INTEGER NOT NULL DEFAULT 0 CHECK (cursor_message_id >= 0),
    native_session TEXT,
    UNIQUE (room_id, seat),
    UNIQUE (room_id, agent_id)
);

-- quorumgit-statement
CREATE TABLE room_messages (
    id INTEGER PRIMARY KEY,
    room_id INTEGER NOT NULL REFERENCES rooms(id),
    author_kind TEXT NOT NULL CHECK (author_kind IN ('owner', 'participant', 'system')),
    participant_id INTEGER REFERENCES room_participants(id),
    turn INTEGER CHECK (turn >= 1),
    body TEXT NOT NULL,
    status_token TEXT CHECK (status_token IN ('CONTINUE', 'CONSENSUS', 'BLOCKED', 'MISSING')),
    body_sha256 TEXT NOT NULL CHECK (
        length(body_sha256) = 64 AND body_sha256 NOT GLOB '*[^0-9a-f]*'
    ),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    -- A participant message is a numbered turn with a status; nothing else is.
    CHECK ((author_kind = 'participant') = (participant_id IS NOT NULL)),
    CHECK ((author_kind = 'participant') = (turn IS NOT NULL)),
    CHECK ((author_kind = 'participant') = (status_token IS NOT NULL))
);

-- quorumgit-statement
CREATE UNIQUE INDEX room_messages_one_per_turn
    ON room_messages(room_id, turn) WHERE turn IS NOT NULL;

-- quorumgit-statement
CREATE TRIGGER room_messages_no_update
BEFORE UPDATE ON room_messages
BEGIN
    SELECT RAISE(ABORT, 'room_messages is append-only');
END;

-- quorumgit-statement
CREATE TRIGGER room_messages_no_delete
BEFORE DELETE ON room_messages
BEGIN
    SELECT RAISE(ABORT, 'room_messages is append-only');
END;

-- quorumgit-statement
CREATE TABLE room_deliveries (
    id INTEGER PRIMARY KEY,
    room_id INTEGER NOT NULL REFERENCES rooms(id),
    participant_id INTEGER NOT NULL REFERENCES room_participants(id),
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN (
        'pending', 'claimed', 'completed', 'uncertain', 'failed', 'cancelled'
    )),
    -- Incremented on every claim; a finalize must present the fence it
    -- claimed with, so a result from an abandoned invocation is never accepted.
    fence INTEGER NOT NULL DEFAULT 0 CHECK (fence >= 0),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    -- Highest room_messages.id included in the prompt, captured at claim.
    -- On success the participant's cursor moves here, never further, so a
    -- message that lands while the participant is running is delivered next.
    delivered_through_message_id INTEGER,
    lease_expires_at INTEGER,
    claimed_by TEXT,
    worker_pgid INTEGER,
    result_message_id INTEGER REFERENCES room_messages(id),
    error TEXT,
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
    CHECK ((state = 'completed') = (result_message_id IS NOT NULL))
);

-- quorumgit-statement
CREATE UNIQUE INDEX room_deliveries_one_live_per_room
    ON room_deliveries(room_id) WHERE state IN ('pending', 'claimed', 'uncertain');

-- quorumgit-statement
CREATE TRIGGER room_deliveries_terminal_is_final
BEFORE UPDATE ON room_deliveries
WHEN OLD.state IN ('completed', 'failed', 'cancelled')
BEGIN
    SELECT RAISE(ABORT, 'room delivery is in a terminal state');
END;

-- quorumgit-statement
CREATE TRIGGER room_deliveries_valid_transition
BEFORE UPDATE OF state ON room_deliveries
WHEN OLD.state <> NEW.state AND NOT (
       (OLD.state = 'pending'   AND NEW.state IN ('claimed', 'cancelled'))
    OR (OLD.state = 'claimed'   AND NEW.state IN ('completed', 'uncertain', 'failed', 'pending', 'cancelled'))
    OR (OLD.state = 'uncertain' AND NEW.state IN ('pending', 'cancelled'))
)
BEGIN
    SELECT RAISE(ABORT, 'invalid room delivery state transition');
END;

-- quorumgit-statement
CREATE TRIGGER room_deliveries_claim_advances_fence
BEFORE UPDATE OF state ON room_deliveries
WHEN NEW.state = 'claimed' AND OLD.state <> 'claimed' AND NEW.fence <= OLD.fence
BEGIN
    SELECT RAISE(ABORT, 'claiming a room delivery must advance its fence');
END;

-- quorumgit-statement
CREATE TRIGGER room_deliveries_no_delete
BEFORE DELETE ON room_deliveries
BEGIN
    SELECT RAISE(ABORT, 'room_deliveries rows are never deleted');
END;
