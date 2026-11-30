"""Conversation rooms: persistent, turn-based conversations between agents.

A room seats registered agents in a fixed order. The owner posts a message;
participants then take turns in round-robin order until a termination rule
ends the room. Scheduling and termination are decided here, by code: no model
decides who speaks next or whether the room is finished.

Turn lifecycle (the same primitives serve `room reply` today and the
autonomous dispatcher later):

    claim()            pending  -> claimed   fence+1, turn reserved, delta captured
    complete()         claimed  -> completed message appended, next seat queued
    fail()             claimed  -> pending | failed | uncertain

complete() and fail() require the fence returned by claim(), so a result from
an invocation that has since been abandoned can never be accepted.

Rooms record conversation only. Nothing in this module reads or writes
approvals: a room's outcome authorizes nothing.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

from . import audit, registry
from .store import Connection, begin_immediate, json_dumps, json_loads

STATUS_TOKENS = ("CONTINUE", "CONSENSUS", "BLOCKED")
_STATUS_LINE = re.compile(r"^STATUS:\s*(CONTINUE|CONSENSUS|BLOCKED)\s*$")

DEFAULT_MAX_TURNS = 6
DEFAULT_MIN_TURNS = 0
DEFAULT_MAX_ATTEMPTS = 2
MANUAL_PROFILE = "manual"

_LIVE_STATES = ("pending", "claimed", "uncertain")


class RoomError(RuntimeError):
    pass


class StaleResult(RoomError):
    """A result arrived for a delivery that is no longer claimed with that fence."""


# ------------------------------------------------------------------ helpers


def parse_status(body: str) -> str:
    """The status token on the exact final non-blank line, else MISSING."""
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    if not lines:
        return "MISSING"
    match = _STATUS_LINE.match(lines[-1])
    return match.group(1) if match else "MISSING"


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


_ROOM_COLUMNS = (
    "id, name, topic, mode, schedule, owner_agent_id, status, max_turns, "
    "min_turns, max_attempts, turns_reserved, outcome, outcome_detail, "
    "created_at, closed_at"
)


def _room_dict(conn: Connection, row) -> dict:
    owner = conn.execute(
        "SELECT name FROM agents WHERE id = ?", (row[5],)
    ).fetchone()
    return {
        "id": row[0],
        "name": row[1],
        "topic": row[2],
        "mode": row[3],
        "schedule": row[4],
        "owner": owner[0] if owner else None,
        "owner_agent_id": row[5],
        "status": row[6],
        "max_turns": row[7],
        "min_turns": row[8],
        "max_attempts": row[9],
        "turns_reserved": row[10],
        "outcome": row[11],
        "outcome_detail": json_loads(row[12], {}),
        "created_at": row[13],
        "closed_at": row[14],
    }


def get_room(conn: Connection, name: str) -> dict:
    row = conn.execute(
        f"SELECT {_ROOM_COLUMNS} FROM rooms WHERE name = ?", (name,)
    ).fetchone()
    if row is None:
        raise RoomError(f"No such room: {name}")
    return _room_dict(conn, row)


def _participants(conn: Connection, room_id: int) -> list[dict]:
    rows = conn.execute(
        """
        SELECT p.id, p.seat, a.name, a.id, p.adapter_profile,
               p.cursor_message_id, p.native_session
        FROM room_participants p JOIN agents a ON a.id = p.agent_id
        WHERE p.room_id = ? ORDER BY p.seat
        """,
        (room_id,),
    ).fetchall()
    return [
        {
            "id": r[0],
            "seat": r[1],
            "agent": r[2],
            "agent_id": r[3],
            "adapter_profile": r[4],
            "cursor_message_id": r[5],
            "native_session": r[6],
        }
        for r in rows
    ]


_DELIVERY_COLUMNS = (
    "d.id, d.room_id, d.participant_id, d.state, d.fence, d.attempts, "
    "d.delivered_through_message_id, d.lease_expires_at, d.claimed_by, "
    "d.result_message_id, d.error, p.seat, a.name"
)


def _delivery_dict(row) -> dict:
    return {
        "id": row[0],
        "room_id": row[1],
        "participant_id": row[2],
        "state": row[3],
        "fence": row[4],
        "attempts": row[5],
        "delivered_through_message_id": row[6],
        "lease_expires_at": row[7],
        "claimed_by": row[8],
        "result_message_id": row[9],
        "error": row[10],
        "seat": row[11],
        "agent": row[12],
    }


def live_delivery(conn: Connection, room_id: int) -> dict | None:
    row = conn.execute(
        f"""
        SELECT {_DELIVERY_COLUMNS}
        FROM room_deliveries d
        JOIN room_participants p ON p.id = d.participant_id
        JOIN agents a ON a.id = p.agent_id
        WHERE d.room_id = ? AND d.state IN ('pending', 'claimed', 'uncertain')
        """,
        (room_id,),
    ).fetchone()
    return _delivery_dict(row) if row else None


def _get_delivery(conn: Connection, delivery_id: int) -> dict:
    row = conn.execute(
        f"""
        SELECT {_DELIVERY_COLUMNS}
        FROM room_deliveries d
        JOIN room_participants p ON p.id = d.participant_id
        JOIN agents a ON a.id = p.agent_id
        WHERE d.id = ?
        """,
        (delivery_id,),
    ).fetchone()
    if row is None:
        raise RoomError(f"No such room delivery: {delivery_id}")
    return _delivery_dict(row)


def _messages(conn: Connection, room_id: int) -> list[dict]:
    rows = conn.execute(
        """
        SELECT m.id, m.author_kind, m.turn, m.body, m.status_token, m.created_at,
               a.name
        FROM room_messages m
        LEFT JOIN room_participants p ON p.id = m.participant_id
        LEFT JOIN agents a ON a.id = p.agent_id
        WHERE m.room_id = ? ORDER BY m.id
        """,
        (room_id,),
    ).fetchall()
    return [
        {
            "id": r[0],
            "author_kind": r[1],
            "turn": r[2],
            "body": r[3],
            "status": r[4],
            "created_at": r[5],
            "agent": r[6],
        }
        for r in rows
    ]


def _require_owner_or_operator(
    conn: Connection, room: dict, actor: str | None, action: str
) -> None:
    if actor and actor == room["owner"]:
        return
    if not actor:
        raise RoomError(
            f"{action} requires the room owner or an operator; "
            "pass --agent or set QUORUMGIT_AGENT."
        )
    if registry.get_agent(conn, actor)["role"] != "operator":
        raise RoomError(
            f"{action} requires the room owner ({room['owner']}) or an operator."
        )


def _require_not_closed(room: dict) -> None:
    if room["status"] == "closed":
        raise RoomError(f"Room {room['name']} is closed ({room['outcome']}).")


def _enqueue(conn: Connection, room_id: int, participant_id: int) -> int:
    row = conn.execute(
        "INSERT INTO room_deliveries (room_id, participant_id) VALUES (?, ?) "
        "RETURNING id",
        (room_id, participant_id),
    ).fetchone()
    assert row is not None
    return row[0]


def _next_seat_participant(conn: Connection, room_id: int) -> dict:
    """Round-robin: the seat after the last participant turn, else seat 0."""
    participants = _participants(conn, room_id)
    last = conn.execute(
        """
        SELECT p.seat FROM room_messages m
        JOIN room_participants p ON p.id = m.participant_id
        WHERE m.room_id = ? AND m.turn IS NOT NULL
        ORDER BY m.turn DESC LIMIT 1
        """,
        (room_id,),
    ).fetchone()
    if last is None:
        return participants[0]
    seats = [p["seat"] for p in participants]
    position = seats.index(last[0])
    return participants[(position + 1) % len(participants)]


def _close(
    conn: Connection,
    room: dict,
    outcome: str,
    *,
    actor: str | None,
    detail: dict[str, Any] | None = None,
) -> None:
    """Cancel any live delivery and record the room's single outcome."""
    conn.execute(
        "UPDATE room_deliveries SET state = 'cancelled', updated_at = unixepoch() "
        "WHERE room_id = ? AND state IN ('pending', 'claimed', 'uncertain')",
        (room["id"],),
    )
    conn.execute(
        """
        UPDATE rooms SET status = 'closed', outcome = ?, outcome_detail = ?,
                         closed_at = unixepoch()
        WHERE id = ?
        """,
        (outcome, json_dumps(detail or {}), room["id"]),
    )
    audit.record(
        conn,
        "room.closed",
        "room",
        room["id"],
        agent=actor,
        detail={"room": room["name"], "outcome": outcome, **(detail or {})},
    )


def _operator_exists(conn: Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM agents WHERE role = 'operator' LIMIT 1"
    ).fetchone() is not None


def may_create_rooms(conn: Connection, agent: str) -> bool:
    row = registry.get_agent(conn, agent)
    if row["role"] == "operator" or not _operator_exists(conn):
        return True
    return conn.execute(
        "SELECT 1 FROM room_creators WHERE agent_id = ?", (row["id"],)
    ).fetchone() is not None


def _require_room_creator(conn: Connection, agent_row: dict) -> None:
    if not may_create_rooms(conn, agent_row["name"]):
        raise RoomError(
            f"{agent_row['name']} may not create rooms: an operator must "
            "authorize it first (`quorumgit room allow-creator`)."
        )


def set_room_creator(
    conn: Connection, agent: str, *, allowed: bool, actor: str | None
) -> None:
    """Authorize (or stop authorizing) a non-operator agent to create rooms."""
    begin_immediate(conn)
    target = registry.get_agent(conn, agent)
    registry.require_operator(conn, actor, "Authorizing room creators")
    actor_id = registry.get_agent(conn, actor)["id"] if actor else None
    if allowed:
        conn.execute(
            "INSERT INTO room_creators (agent_id, granted_by_agent_id) VALUES (?, ?) "
            "ON CONFLICT (agent_id) DO NOTHING",
            (target["id"], actor_id),
        )
    else:
        conn.execute("DELETE FROM room_creators WHERE agent_id = ?", (target["id"],))
    audit.record(
        conn,
        "room.creator_allowed" if allowed else "room.creator_removed",
        "agent",
        target["id"],
        agent=actor,
        detail={"agent": agent},
    )


# ----------------------------------------------------------------- commands


def create_room(
    conn: Connection,
    name: str,
    topic: str,
    *,
    owner: str,
    seats: list[tuple[str, str]],
    max_turns: int = DEFAULT_MAX_TURNS,
    min_turns: int = DEFAULT_MIN_TURNS,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> dict:
    """Create a room. ``seats`` is [(agent, adapter_profile), ...] in turn order."""
    begin_immediate(conn)
    owner_row = registry.get_agent(conn, owner)
    _require_room_creator(conn, owner_row)
    if not name.strip():
        raise RoomError("Room name must not be empty.")
    if not topic.strip():
        raise RoomError("Room topic must not be empty.")
    if len(seats) < 2:
        raise RoomError("A room needs at least two seated agents.")
    agents = [agent for agent, _ in seats]
    if len(set(agents)) != len(agents):
        raise RoomError("Each agent may hold only one seat in a room.")
    if not 1 <= max_turns:
        raise RoomError("max_turns must be at least 1.")
    if min_turns < 0 or min_turns > max_turns:
        raise RoomError("min_turns must be between 0 and max_turns.")
    if max_attempts < 1:
        raise RoomError("max_attempts must be at least 1.")
    if conn.execute("SELECT 1 FROM rooms WHERE name = ?", (name,)).fetchone():
        raise RoomError(f"Room already exists: {name}")
    seated = [(registry.get_agent(conn, agent), profile) for agent, profile in seats]
    for _, profile in seated:
        if not profile.strip():
            raise RoomError("Every seat needs an adapter profile name.")
    row = conn.execute(
        """
        INSERT INTO rooms (name, topic, owner_agent_id, max_turns, min_turns,
                           max_attempts)
        VALUES (?, ?, ?, ?, ?, ?) RETURNING id
        """,
        (name, topic, owner_row["id"], max_turns, min_turns, max_attempts),
    ).fetchone()
    assert row is not None
    room_id = row[0]
    for seat, (agent_row, profile) in enumerate(seated):
        conn.execute(
            """
            INSERT INTO room_participants (room_id, agent_id, seat, adapter_profile)
            VALUES (?, ?, ?, ?)
            """,
            (room_id, agent_row["id"], seat, profile),
        )
    audit.record(
        conn,
        "room.created",
        "room",
        room_id,
        agent=owner,
        detail={
            "room": name,
            "seats": [[a["name"], p] for a, p in seated],
            "max_turns": max_turns,
            "min_turns": min_turns,
        },
    )
    return get_room(conn, name)


def post(conn: Connection, name: str, body: str, *, author: str) -> dict:
    """Append an owner message; start the room or queue the next seat if idle."""
    begin_immediate(conn)
    room = get_room(conn, name)
    _require_not_closed(room)
    _require_owner_or_operator(conn, room, author, "Posting to a room")
    if not body.strip():
        raise RoomError("Message must not be empty.")
    row = conn.execute(
        """
        INSERT INTO room_messages (room_id, author_kind, body, body_sha256)
        VALUES (?, 'owner', ?, ?) RETURNING id
        """,
        (room["id"], body, _sha256(body)),
    ).fetchone()
    assert row is not None
    queued = None
    if live_delivery(conn, room["id"]) is None:
        if room["turns_reserved"] >= room["max_turns"]:
            raise RoomError(
                f"Room {name} has used all {room['max_turns']} turns; "
                "close it or create a new room."
            )
        participant = _next_seat_participant(conn, room["id"])
        queued = _enqueue(conn, room["id"], participant["id"])
        conn.execute(
            "UPDATE rooms SET status = 'running' WHERE id = ? AND status = 'open'",
            (room["id"],),
        )
    audit.record(
        conn,
        "room.posted",
        "room",
        room["id"],
        agent=author,
        detail={"room": name, "message_id": row[0], "queued_delivery": queued},
    )
    return {"message_id": row[0], "queued_delivery": queued}


def claim(
    conn: Connection,
    name: str,
    *,
    claimed_by: str,
    lease_seconds: int,
) -> dict | None:
    """Claim the room's pending delivery, or return None if there is none.

    Reserves the turn on a delivery's first claim (a retry reuses it), advances
    the fence, and captures the highest message id this invocation will see.
    """
    begin_immediate(conn)
    room = get_room(conn, name)
    if room["status"] != "running":
        return None
    delivery = live_delivery(conn, room["id"])
    if delivery is None or delivery["state"] != "pending":
        return None
    if delivery["attempts"] == 0:
        if room["turns_reserved"] >= room["max_turns"]:
            _close(conn, room, "turn_limit", actor=None,
                   detail={"turns": room["turns_reserved"]})
            return None
        conn.execute(
            "UPDATE rooms SET turns_reserved = turns_reserved + 1 WHERE id = ?",
            (room["id"],),
        )
    top = conn.execute(
        "SELECT COALESCE(MAX(id), 0) FROM room_messages WHERE room_id = ?",
        (room["id"],),
    ).fetchone()
    assert top is not None
    conn.execute(
        """
        UPDATE room_deliveries
        SET state = 'claimed', fence = fence + 1, attempts = attempts + 1,
            delivered_through_message_id = ?, claimed_by = ?,
            lease_expires_at = unixepoch() + ?, updated_at = unixepoch()
        WHERE id = ?
        """,
        (top[0], claimed_by, lease_seconds, delivery["id"]),
    )
    return _get_delivery(conn, delivery["id"])


def _require_current_claim(conn: Connection, delivery_id: int, fence: int) -> dict:
    delivery = _get_delivery(conn, delivery_id)
    if delivery["state"] != "claimed" or delivery["fence"] != fence:
        raise StaleResult(
            f"Delivery {delivery_id} is {delivery['state']} at fence "
            f"{delivery['fence']}; a result for fence {fence} is stale."
        )
    return delivery


def complete(
    conn: Connection,
    delivery_id: int,
    fence: int,
    body: str,
    *,
    native_session: str | None = None,
) -> dict:
    """Accept a participant's reply, then end the room or queue the next seat."""
    begin_immediate(conn)
    delivery = _require_current_claim(conn, delivery_id, fence)
    room_row = conn.execute(
        "SELECT name FROM rooms WHERE id = ?", (delivery["room_id"],)
    ).fetchone()
    assert room_row is not None
    room = get_room(conn, room_row[0])
    status = parse_status(body)
    turn_row = conn.execute(
        "SELECT COALESCE(MAX(turn), 0) + 1 FROM room_messages WHERE room_id = ?",
        (room["id"],),
    ).fetchone()
    assert turn_row is not None
    turn = turn_row[0]
    digest = _sha256(body)
    previous = conn.execute(
        """
        SELECT body_sha256, status_token FROM room_messages
        WHERE participant_id = ? ORDER BY turn DESC LIMIT 1
        """,
        (delivery["participant_id"],),
    ).fetchone()
    row = conn.execute(
        """
        INSERT INTO room_messages (room_id, author_kind, participant_id, turn,
                                   body, status_token, body_sha256)
        VALUES (?, 'participant', ?, ?, ?, ?, ?) RETURNING id
        """,
        (room["id"], delivery["participant_id"], turn, body, status, digest),
    ).fetchone()
    assert row is not None
    message_id = row[0]
    conn.execute(
        """
        UPDATE room_deliveries
        SET state = 'completed', result_message_id = ?, updated_at = unixepoch()
        WHERE id = ?
        """,
        (message_id, delivery_id),
    )
    conn.execute(
        """
        UPDATE room_participants
        SET cursor_message_id = MAX(cursor_message_id, ?),
            native_session = COALESCE(?, native_session)
        WHERE id = ?
        """,
        (delivery["delivered_through_message_id"] or 0, native_session,
         delivery["participant_id"]),
    )
    audit.record(
        conn,
        "room.turn",
        "room",
        room["id"],
        agent=delivery["agent"],
        detail={"room": room["name"], "turn": turn, "status": status,
                "message_id": message_id},
    )

    outcome, detail = _termination(conn, room, turn, status, digest, previous)
    if outcome:
        _close(conn, room, outcome, actor=None, detail=detail)
    else:
        nxt = _next_seat_participant(conn, room["id"])
        _enqueue(conn, room["id"], nxt["id"])
    return {"turn": turn, "status": status, "message_id": message_id,
            "outcome": outcome}


def _termination(
    conn: Connection,
    room: dict,
    turn: int,
    status: str,
    digest: str,
    previous: tuple | None,
) -> tuple[str | None, dict]:
    """The rules of docs/design/conversation-rooms.md §6, in order."""
    if status == "BLOCKED":
        return "blocked", {"turn": turn}
    seats = conn.execute(
        "SELECT count(*) FROM room_participants WHERE room_id = ?", (room["id"],)
    ).fetchone()
    assert seats is not None
    cycle = [
        r[0]
        for r in conn.execute(
            """
            SELECT status_token FROM room_messages
            WHERE room_id = ? AND turn IS NOT NULL
            ORDER BY turn DESC LIMIT ?
            """,
            (room["id"], seats[0]),
        )
    ]
    if (
        len(cycle) == seats[0]
        and all(s == "CONSENSUS" for s in cycle)
        and turn >= room["min_turns"]
    ):
        return "consensus", {"turn": turn}
    if previous is not None and previous[0] == digest:
        return "stalled", {"turn": turn, "reason": "reply repeated verbatim"}
    if status == "MISSING" and previous is not None and previous[1] == "MISSING":
        return "failed", {"turn": turn, "reason": "status line missing twice"}
    if turn >= room["max_turns"]:
        return "turn_limit", {"turn": turn}
    return None, {}


def fail(
    conn: Connection,
    delivery_id: int,
    fence: int,
    error: str,
    *,
    uncertain: bool = False,
) -> dict:
    """Record a failed invocation: retry, give up, or mark the outcome unknown.

    ``uncertain`` is for an invocation that timed out or was orphaned and may
    have had effects; it is never retried automatically (see ``requeue``).
    """
    begin_immediate(conn)
    delivery = _require_current_claim(conn, delivery_id, fence)
    room_row = conn.execute(
        "SELECT name FROM rooms WHERE id = ?", (delivery["room_id"],)
    ).fetchone()
    assert room_row is not None
    room = get_room(conn, room_row[0])
    if uncertain:
        state = "uncertain"
    elif delivery["attempts"] < room["max_attempts"]:
        state = "pending"
    else:
        state = "failed"
    conn.execute(
        """
        UPDATE room_deliveries SET state = ?, error = ?, updated_at = unixepoch()
        WHERE id = ?
        """,
        (state, error, delivery_id),
    )
    audit.record(
        conn,
        "room.delivery_failed",
        "room",
        room["id"],
        agent=delivery["agent"],
        detail={"room": room["name"], "delivery": delivery_id, "state": state,
                "attempts": delivery["attempts"], "error": error[:500]},
    )
    if state == "failed":
        _close(conn, room, "failed", actor=None,
               detail={"delivery": delivery_id, "error": error[:500]})
    return {"state": state}


def reply(conn: Connection, name: str, body: str, *, agent: str) -> dict:
    """Hand-driven turn: the seated agent whose turn it is posts its reply.

    Uses the same claim/complete path the dispatcher will, in one transaction.
    """
    begin_immediate(conn)
    room = get_room(conn, name)
    _require_not_closed(room)
    delivery = live_delivery(conn, room["id"])
    if delivery is None or delivery["state"] != "pending":
        state = delivery["state"] if delivery else "none"
        raise RoomError(f"Room {name} is not waiting for a reply (delivery: {state}).")
    if delivery["agent"] != agent:
        raise RoomError(
            f"It is {delivery['agent']}'s turn in {name}, not {agent}'s."
        )
    claimed = claim(conn, name, claimed_by=f"manual:{agent}", lease_seconds=0)
    if claimed is None:
        closed = get_room(conn, name)
        raise RoomError(f"Room {name} closed ({closed['outcome']}) before the reply.")
    return complete(conn, claimed["id"], claimed["fence"], body)


def requeue(conn: Connection, name: str, *, actor: str | None) -> dict:
    """Return an 'uncertain' delivery to 'pending' after the owner has checked it."""
    begin_immediate(conn)
    room = get_room(conn, name)
    _require_not_closed(room)
    _require_owner_or_operator(conn, room, actor, "Re-queuing a room delivery")
    delivery = live_delivery(conn, room["id"])
    if delivery is None or delivery["state"] != "uncertain":
        raise RoomError(f"Room {name} has no uncertain delivery to re-queue.")
    conn.execute(
        "UPDATE room_deliveries SET state = 'pending', updated_at = unixepoch() "
        "WHERE id = ?",
        (delivery["id"],),
    )
    audit.record(
        conn, "room.requeued", "room", room["id"], agent=actor,
        detail={"room": name, "delivery": delivery["id"]},
    )
    return {"delivery": delivery["id"], "state": "pending"}


def close_room(conn: Connection, name: str, *, actor: str | None) -> dict:
    begin_immediate(conn)
    room = get_room(conn, name)
    _require_not_closed(room)
    _require_owner_or_operator(conn, room, actor, "Closing a room")
    _close(conn, room, "closed_by_owner", actor=actor)
    return get_room(conn, name)


def show(conn: Connection, name: str) -> dict:
    room = get_room(conn, name)
    return {
        "room": room,
        "participants": _participants(conn, room["id"]),
        "messages": _messages(conn, room["id"]),
        "live_delivery": live_delivery(conn, room["id"]),
    }


def list_rooms(conn: Connection) -> list[dict]:
    rows = conn.execute(f"SELECT {_ROOM_COLUMNS} FROM rooms ORDER BY id").fetchall()
    return [_room_dict(conn, r) for r in rows]
