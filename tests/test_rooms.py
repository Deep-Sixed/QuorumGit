"""Conversation rooms (milestone 1): store schema, turn lifecycle, termination.

Real SQLite store, no mocks. Turns are driven through the same claim /
complete / fail primitives a dispatcher will use.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import uuid

import pytest

from quorumgit import audit, registry, rooms, store
from quorumgit.config import Config
from tests.conftest import ensure_agent

C = "STATUS: CONTINUE"
OK = "STATUS: CONSENSUS"
BLOCK = "STATUS: BLOCKED"


ADMIN = "room-admin"


def _authorize(conn, agent: str) -> None:
    ensure_agent(conn, ADMIN, "operator")
    rooms.set_room_creator(conn, agent, allowed=True, actor=ADMIN)


def _room(conn, *, seats=("alpha", "beta"), owner="owner", **limits) -> str:
    for agent in (owner, *seats):
        ensure_agent(conn, agent)
    _authorize(conn, owner)
    name = f"room-{uuid.uuid4().hex[:8]}"
    rooms.create_room(
        conn, name, "Choose a storage engine", owner=owner,
        seats=[(s, "manual") for s in seats], **limits,
    )
    return name


def _start(conn, **kw) -> str:
    name = _room(conn, **kw)
    rooms.post(conn, name, "Question for the room", author=kw.get("owner", "owner"))
    return name


def _live(conn, name: str) -> dict:
    live = rooms.live_delivery(conn, rooms.get_room(conn, name)["id"])
    assert live is not None
    return live


def _claim(conn, name: str) -> dict:
    claimed = rooms.claim(conn, name, claimed_by="d1", lease_seconds=60)
    assert claimed is not None
    return claimed


def _say(conn, name: str, text: str, status: str) -> dict:
    agent = _live(conn, name)["agent"]
    return rooms.reply(conn, name, f"{text}\n{status}", agent=agent)


# ----------------------------------------------------------------- status


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("text\nSTATUS: CONTINUE", "CONTINUE"),
        ("text\nSTATUS: CONSENSUS\n\n  ", "CONSENSUS"),
        ("STATUS:BLOCKED", "BLOCKED"),
        ("STATUS: CONSENSUS\nmore text after", "MISSING"),
        ("text\nstatus: consensus", "MISSING"),
        ("text\nSTATUS: AGREED", "MISSING"),
        ("", "MISSING"),
    ],
)
def test_status_token_must_be_the_exact_final_line(body, expected):
    assert rooms.parse_status(body) == expected


# --------------------------------------------------------------- creation


def test_create_requires_two_distinct_seats_and_registered_agents(conn):
    ensure_agent(conn, "owner")
    ensure_agent(conn, "alpha")
    _authorize(conn, "owner")
    with pytest.raises(rooms.RoomError, match="at least two"):
        rooms.create_room(conn, "r-one", "t", owner="owner", seats=[("alpha", "m")])
    with pytest.raises(rooms.RoomError, match="only one seat"):
        rooms.create_room(conn, "r-dup", "t", owner="owner",
                          seats=[("alpha", "m"), ("alpha", "m")])
    with pytest.raises(Exception, match="not registered"):
        rooms.create_room(conn, "r-ghost", "t", owner="owner",
                          seats=[("alpha", "m"), ("ghost", "m")])


def test_posting_starts_the_room_at_seat_zero(conn):
    name = _room(conn)
    assert rooms.get_room(conn, name)["status"] == "open"
    rooms.post(conn, name, "Go", author="owner")
    room = rooms.get_room(conn, name)
    live = _live(conn, name)
    assert room["status"] == "running"
    assert (live["agent"], live["state"]) == ("alpha", "pending")


# ------------------------------------------------------------ round robin


def test_turns_rotate_in_seat_order_and_out_of_turn_replies_are_refused(conn):
    name = _start(conn, seats=("alpha", "beta", "gamma"), max_turns=6)
    with pytest.raises(rooms.RoomError, match="alpha's turn"):
        rooms.reply(conn, name, f"x\n{C}", agent="beta")
    speakers = []
    for _ in range(4):
        live = _live(conn, name)
        speakers.append(live["agent"])
        _say(conn, name, f"from {live['agent']}", C)
    assert speakers == ["alpha", "beta", "gamma", "alpha"]
    turns = [m["turn"] for m in rooms.show(conn, name)["messages"] if m["turn"]]
    assert turns == [1, 2, 3, 4]


def test_owner_message_mid_room_reaches_the_next_seat_without_a_new_delivery(conn):
    name = _start(conn)
    _say(conn, name, "first", C)
    result = rooms.post(conn, name, "Owner adds a constraint", author="owner")
    assert result["queued_delivery"] is None  # beta's delivery already pending
    live = _live(conn, name)
    assert live["agent"] == "beta"


# ------------------------------------------------------------- termination


def test_consensus_needs_every_seat_in_the_last_cycle(conn):
    name = _start(conn, max_turns=6)
    assert _say(conn, name, "I agree already", OK)["outcome"] is None
    assert _say(conn, name, "So do I", OK)["outcome"] == "consensus"
    assert rooms.get_room(conn, name)["status"] == "closed"


def test_consensus_is_not_accepted_before_min_turns(conn):
    name = _start(conn, max_turns=6, min_turns=4)
    _say(conn, name, "a", OK)
    assert _say(conn, name, "b", OK)["outcome"] is None
    _say(conn, name, "c", OK)
    assert _say(conn, name, "d", OK)["outcome"] == "consensus"


def test_turn_limit_closes_the_room_and_cancels_nothing_live(conn):
    name = _start(conn, max_turns=3)
    _say(conn, name, "a", C)
    _say(conn, name, "b", C)
    assert _say(conn, name, "c", C)["outcome"] == "turn_limit"
    room = rooms.get_room(conn, name)
    assert room["turns_reserved"] == 3
    assert rooms.live_delivery(conn, room["id"]) is None
    with pytest.raises(rooms.RoomError, match="closed"):
        rooms.post(conn, name, "more?", author="owner")


def test_blocked_stops_immediately(conn):
    name = _start(conn)
    assert _say(conn, name, "Need the owner", BLOCK)["outcome"] == "blocked"


def test_verbatim_repeat_by_the_same_participant_is_stalled(conn):
    name = _start(conn, max_turns=6)
    _say(conn, name, "same words", C)
    _say(conn, name, "other words", C)
    assert _say(conn, name, "same words", C)["outcome"] == "stalled"


def test_two_missing_status_lines_from_one_participant_fail_the_room(conn):
    name = _start(conn, max_turns=6)
    rooms.reply(conn, name, "no status", agent="alpha")
    _say(conn, name, "fine", C)
    result = rooms.reply(conn, name, "still no status", agent="alpha")
    assert result["status"] == "MISSING"
    assert result["outcome"] == "failed"


# ------------------------------------------------ claim / fence / failures


def test_claim_reserves_one_turn_and_a_retry_does_not_reserve_another(conn):
    name = _start(conn, max_turns=4, max_attempts=3)
    first = _claim(conn, name)
    assert rooms.get_room(conn, name)["turns_reserved"] == 1
    assert rooms.fail(conn, first["id"], first["fence"], "crashed")["state"] == "pending"
    second = _claim(conn, name)
    assert second["fence"] == first["fence"] + 1
    assert second["attempts"] == 2
    assert rooms.get_room(conn, name)["turns_reserved"] == 1


def test_stale_fence_is_rejected_and_nothing_is_recorded(conn):
    name = _start(conn, max_attempts=3)
    old = _claim(conn, name)
    rooms.fail(conn, old["id"], old["fence"], "timed out")
    new = _claim(conn, name)
    with pytest.raises(rooms.StaleResult):
        rooms.complete(conn, old["id"], old["fence"], f"late reply\n{C}")
    assert [m for m in rooms.show(conn, name)["messages"] if m["turn"]] == []
    rooms.complete(conn, new["id"], new["fence"], f"current reply\n{C}")
    assert [m["turn"] for m in rooms.show(conn, name)["messages"] if m["turn"]] == [1]


def test_exhausted_attempts_fail_the_room(conn):
    name = _start(conn, max_attempts=1)
    claimed = _claim(conn, name)
    assert rooms.fail(conn, claimed["id"], claimed["fence"], "boom")["state"] == "failed"
    room = rooms.get_room(conn, name)
    assert (room["status"], room["outcome"]) == ("closed", "failed")


def test_uncertain_is_never_retried_until_requeued_by_owner(conn):
    name = _start(conn)
    claimed = _claim(conn, name)
    rooms.fail(conn, claimed["id"], claimed["fence"], "timeout", uncertain=True)
    assert rooms.claim(conn, name, claimed_by="d1", lease_seconds=60) is None
    ensure_agent(conn, "stranger")
    with pytest.raises(rooms.RoomError, match="owner"):
        rooms.requeue(conn, name, actor="stranger")
    rooms.requeue(conn, name, actor="owner")
    assert rooms.claim(conn, name, claimed_by="d1", lease_seconds=60) is not None


def test_cursor_advances_only_to_what_the_claim_delivered(conn):
    name = _start(conn)
    claimed = _claim(conn, name)
    through = claimed["delivered_through_message_id"]
    late = rooms.post(conn, name, "posted while alpha runs", author="owner")
    rooms.complete(conn, claimed["id"], claimed["fence"], f"reply\n{C}")
    alpha = next(p for p in rooms.show(conn, name)["participants"] if p["agent"] == "alpha")
    assert alpha["cursor_message_id"] == through
    assert alpha["cursor_message_id"] < late["message_id"]


def test_native_session_is_recorded_on_completion(conn):
    name = _start(conn)
    claimed = _claim(conn, name)
    rooms.complete(conn, claimed["id"], claimed["fence"], f"r\n{C}", native_session="s-123")
    alpha = next(p for p in rooms.show(conn, name)["participants"] if p["agent"] == "alpha")
    assert alpha["native_session"] == "s-123"


# ------------------------------------------------------------ permissions


def test_only_operators_and_authorized_agents_may_create_rooms(conn):
    ensure_agent(conn, ADMIN, "operator")
    for agent in ("worker-x", "a1", "a2"):
        ensure_agent(conn, agent)
    seats = [("a1", "manual"), ("a2", "manual")]
    with pytest.raises(rooms.RoomError, match="must authorize"):
        rooms.create_room(conn, "r-denied", "t", owner="worker-x", seats=seats)
    with pytest.raises(Exception, match="requires an operator"):
        rooms.set_room_creator(conn, "worker-x", allowed=True, actor="a1")
    rooms.set_room_creator(conn, "worker-x", allowed=True, actor=ADMIN)
    rooms.create_room(conn, "r-allowed", "t", owner="worker-x", seats=seats)
    rooms.set_room_creator(conn, "worker-x", allowed=False, actor=ADMIN)
    assert not rooms.may_create_rooms(conn, "worker-x")
    rooms.create_room(conn, "r-by-operator", "t", owner=ADMIN, seats=seats)


def test_bootstrap_store_without_operators_allows_room_creation(tmp_path):
    local = Config(data_dir=tmp_path / "bootstrap", agent=None)
    store.migrate(local)
    conn = store.connect(local)
    try:
        for agent in ("first", "a1", "a2"):
            registry.add_agent(conn, agent)
        rooms.create_room(conn, "r", "t", owner="first",
                          seats=[("a1", "manual"), ("a2", "manual")])
    finally:
        conn.close()
        store.destroy(local)



def test_only_owner_or_operator_may_post_or_close(conn):
    name = _room(conn)
    ensure_agent(conn, "stranger")
    with pytest.raises(rooms.RoomError, match="owner"):
        rooms.post(conn, name, "hi", author="stranger")
    with pytest.raises(rooms.RoomError, match="owner"):
        rooms.close_room(conn, name, actor="stranger")
    ensure_agent(conn, "an-operator", "operator")
    rooms.post(conn, name, "hi", author="an-operator")
    closed = rooms.close_room(conn, name, actor="an-operator")
    assert closed["outcome"] == "closed_by_owner"
    assert rooms.live_delivery(conn, closed["id"]) is None


def test_room_events_are_audited(conn):
    name = _start(conn)
    _say(conn, name, "a", OK)
    _say(conn, name, "b", OK)
    room_id = rooms.get_room(conn, name)["id"]
    types = [e["event_type"] for e in audit.events(conn, entity="room",
                                                   entity_id=room_id, limit=50)]
    assert set(types) >= {"room.created", "room.posted", "room.turn", "room.closed"}


# ------------------------------------------------- engine-level guarantees


def test_transcript_is_append_only(conn):
    name = _start(conn)
    room_id = rooms.get_room(conn, name)["id"]
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE room_messages SET body = 'x' WHERE room_id = ?", (room_id,))
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM room_messages WHERE room_id = ?", (room_id,))


def test_delivery_state_machine_is_enforced_by_the_engine(conn):
    name = _start(conn)
    live = _live(conn, name)
    with pytest.raises(sqlite3.IntegrityError, match="invalid room delivery"):
        conn.execute("UPDATE room_deliveries SET state = 'uncertain' WHERE id = ?",
                     (live["id"],))
    with pytest.raises(sqlite3.IntegrityError, match="advance its fence"):
        conn.execute("UPDATE room_deliveries SET state = 'claimed' WHERE id = ?",
                     (live["id"],))
    conn.execute("UPDATE room_deliveries SET state = 'cancelled' WHERE id = ?",
                 (live["id"],))
    with pytest.raises(sqlite3.IntegrityError, match="invalid room delivery"):
        conn.execute("UPDATE room_deliveries SET state = 'pending' WHERE id = ?",
                     (live["id"],))
    # A terminal row cannot be edited at all, not just moved to another state.
    with pytest.raises(sqlite3.IntegrityError, match="terminal"):
        conn.execute("UPDATE room_deliveries SET error = 'rewritten' WHERE id = ?",
                     (live["id"],))
    with pytest.raises(sqlite3.IntegrityError, match="never deleted"):
        conn.execute("DELETE FROM room_deliveries WHERE id = ?", (live["id"],))


def test_engine_allows_only_one_live_delivery_per_room(conn):
    name = _start(conn)
    room = rooms.get_room(conn, name)
    participant = rooms.show(conn, name)["participants"][1]
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        conn.execute(
            "INSERT INTO room_deliveries (room_id, participant_id) VALUES (?, ?)",
            (room["id"], participant["id"]),
        )


def test_engine_refuses_more_turns_than_max_turns(conn):
    name = _start(conn, max_turns=2)
    room_id = rooms.get_room(conn, name)["id"]
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        conn.execute("UPDATE rooms SET turns_reserved = 3 WHERE id = ?", (room_id,))


# ------------------------------------------------------------------- CLI


def _cli(cfg, *args: str, agent: str | None = None, stdin: str | None = None):
    env = {**os.environ, "QUORUMGIT_DATA_DIR": str(cfg.data_dir)}
    env.pop("QUORUMGIT_AGENT", None)
    if agent:
        env["QUORUMGIT_AGENT"] = agent
    return subprocess.run(
        [sys.executable, "-m", "quorumgit", *args],
        capture_output=True, text=True, env=env, input=stdin, check=False,
    )


def test_cli_late_reply_refuses_and_persists_closure(committed_conn, cfg):
    name = _start(committed_conn)
    committed_conn.execute("UPDATE rooms SET deadline_at = unixepoch() - 1 WHERE name = ?",
                          (name,))
    committed_conn.commit()

    reply = _cli(cfg, "room", "reply", name, f"too late\n{OK}", agent="alpha")
    assert reply.returncode == 1
    assert "closed (turn_limit) before the reply" in reply.stderr
    view = rooms.show(committed_conn, name)
    assert (view["room"]["status"], view["room"]["outcome"]) == ("closed", "turn_limit")
    assert view["live_delivery"] is None
    assert [message for message in view["messages"] if message["turn"]] == []


def test_cli_late_reply_after_turn_limit_refuses_and_persists_closure(committed_conn, cfg):
    name = _start(committed_conn)
    committed_conn.execute("UPDATE rooms SET turns_reserved = max_turns WHERE name = ?",
                          (name,))
    committed_conn.commit()

    reply = _cli(cfg, "room", "reply", name, f"too late\n{OK}", agent="alpha")
    assert reply.returncode == 1
    assert "closed (turn_limit) before the reply" in reply.stderr
    view = rooms.show(committed_conn, name)
    assert (view["room"]["status"], view["room"]["outcome"]) == ("closed", "turn_limit")
    assert "reason" not in view["room"]["outcome_detail"]  # the turn limit, not a deadline
    assert view["live_delivery"] is None
    assert [message for message in view["messages"] if message["turn"]] == []
    assert rooms.alerts(committed_conn) == []


def test_cli_room_round_trip(committed_conn, cfg):
    for agent in ("cli-owner", "cli-a", "cli-b"):
        ensure_agent(committed_conn, agent)
    _authorize(committed_conn, "cli-owner")
    committed_conn.commit()
    name = f"cli-{uuid.uuid4().hex[:8]}"
    created = _cli(cfg, "room", "create", name, "--topic", "t",
                   "--seat", "cli-a", "--seat", "cli-b:other", agent="cli-owner")
    assert created.returncode == 0, created.stderr
    assert _cli(cfg, "room", "post", name, "Go", agent="cli-owner").returncode == 0
    wrong = _cli(cfg, "room", "reply", name, f"x\n{OK}", agent="cli-b")
    assert wrong.returncode == 1
    assert "cli-a's turn" in wrong.stderr
    assert _cli(cfg, "room", "reply", name, "-", agent="cli-a",
                stdin=f"yes\n{OK}\n").returncode == 0
    last = _cli(cfg, "room", "reply", name, f"agreed\n{OK}", agent="cli-b")
    assert last.returncode == 0, last.stderr
    assert "room closed: consensus" in last.stdout
    shown = _cli(cfg, "room", "show", name)
    assert "closed: consensus" in shown.stdout
    assert "1=cli-b(other)" in shown.stdout
    listed = _cli(cfg, "room", "list")
    assert name in listed.stdout
