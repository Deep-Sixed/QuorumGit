"""Dispatcher recovery hardening, ticket 1: what recovery must never do.

The rule these tests hold the dispatcher to: preventing the termination of an
unrelated process takes precedence over cleaning up an orphaned agent. A
number stored in the database says nothing about which process holds it now,
so recovery sends no signal at all; it settles the turn, says plainly that
cleanup is unverified, and requires a person to acknowledge that before the
turn can be re-queued.

Every process these tests start is a disposable child of the test itself (or
the fake agent), and each is stopped before the test ends.
"""

from __future__ import annotations

import os
import signal
import sqlite3
import subprocess
import sys
import time

import pytest
import test_dispatcher as td
from test_process_cleanup import SignalLog, exited_children_not_kept, sleeper, stop

from quorumgit import adapters, audit, dispatcher, registry, rooms, store
from quorumgit.config import Config

env = td.env
OPERATOR = td.OPERATOR
POSIX = os.name == "posix"


# ------------------------------------------------------------------ helpers


def _dead_dispatcher_claim(conn, *, pgid: int | None = None) -> dict:
    """A claim left by a dispatcher that is gone, as a store written before
    this ticket would hold it: no invocation record, optionally a stored
    process-group number."""
    claimed = rooms.claim(conn, "r", claimed_by="dead-dispatcher", lease_seconds=600)
    assert claimed is not None
    if pgid is not None:
        conn.execute("UPDATE room_deliveries SET worker_pgid = ? WHERE id = ?",
                     (pgid, claimed["id"]))
    conn.commit()
    return claimed


def _orphaned_worker(conn, **identity) -> dict:
    claimed = rooms.claim(conn, "r", claimed_by="dead-dispatcher", lease_seconds=600)
    assert claimed is not None
    worker = rooms.open_worker(conn, claimed["id"], claimed["fence"],
                               launched_by="dead-dispatcher", identity=identity)
    return worker


def _events(conn, kind: str) -> list[dict]:
    return [e for e in audit.events(conn, limit=500) if e["event_type"] == kind]


def _workers(conn) -> list[dict]:
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM room_workers ORDER BY id")]
    finally:
        conn.row_factory = None


def _expire_lease(conn) -> None:
    conn.execute("UPDATE dispatcher_leases SET expires_at = unixepoch() - 1")
    conn.commit()


def _take_over_lease(cfg: Config) -> None:
    """Another dispatcher takes the lease, as it may once the lease expires."""
    other = store.connect(cfg)
    try:
        other.execute("UPDATE dispatcher_leases SET holder = 'successor', "
                      "expires_at = unixepoch() + 600")
        other.commit()
    finally:
        other.close()


# --------------------------------------- F1/F3: no signal from a stored number


def test_recovery_does_not_kill_the_process_holding_a_stored_number(env):
    """The number recorded for a dead dispatcher's agent now belongs to an
    unrelated process. Recovery must leave it running."""
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"})
    bystander = sleeper()
    try:
        _dead_dispatcher_claim(conn, pgid=bystander.pid)
        results = td._drain(cfg)
        time.sleep(1.0)
        assert bystander.poll() is None, "recovery killed an unrelated process"
        assert [(r.agent, r.outcome) for r in results] == [("alpha", "uncertain")]
        assert td._room_state(cfg)["live_delivery"]["state"] == "uncertain"
        assert [a["kind"] for a in rooms.alerts(conn)] == ["uncertain"]
    finally:
        stop(bystander)


def test_recovery_sends_no_signal_of_any_kind(env, monkeypatch):
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"})
    _dead_dispatcher_claim(conn, pgid=2_000_000_000)  # no such process anywhere
    log = SignalLog(monkeypatch)
    td._drain(cfg)
    assert log.calls == []


def test_no_helper_that_signals_by_stored_number_remains():
    assert not hasattr(adapters, "kill_process_group")
    assert not hasattr(adapters, "boot_time")
    assert "kill_process_group" not in adapters.__all__


# -------------------------------- F2: identity never crosses claims or requeues


def test_a_retry_does_not_inherit_the_previous_attempts_process_number(env):
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"})
    first = _dead_dispatcher_claim(conn, pgid=4242)
    rooms.fail(conn, first["id"], first["fence"], "crashed")  # back to pending
    conn.commit()
    second = rooms.claim(conn, "r", claimed_by="next-dispatcher", lease_seconds=600)
    assert second is not None and second["fence"] == first["fence"] + 1
    assert conn.execute("SELECT worker_pgid FROM room_deliveries WHERE id = ?",
                        (second["id"],)).fetchone()[0] is None


def test_a_requeued_delivery_does_not_inherit_a_process_number(env):
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"})
    first = _dead_dispatcher_claim(conn, pgid=4242)
    rooms.fail(conn, first["id"], first["fence"], "timed out", uncertain=True)
    conn.execute("UPDATE room_deliveries SET state = 'pending' WHERE id = ?",
                 (first["id"],))  # what requeue does, without its checks
    conn.commit()
    second = rooms.claim(conn, "r", claimed_by="next-dispatcher", lease_seconds=600)
    assert second is not None
    assert conn.execute("SELECT worker_pgid FROM room_deliveries WHERE id = ?",
                        (second["id"],)).fetchone()[0] is None


# ----------------------- F4: a worker whose delivery was cancelled is examined


def _recorded_pid(conn) -> int | None:
    has_workers = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name = 'room_workers'").fetchone()
    if has_workers:
        row = conn.execute("SELECT pid FROM room_workers ORDER BY id DESC").fetchone()
    else:
        row = conn.execute("SELECT worker_pgid FROM room_deliveries").fetchone()
    conn.commit()
    return row[0] if row else None


def test_recovery_reports_a_worker_whose_room_closed_after_the_dispatcher_died(env):
    """A dispatcher is killed mid-turn; its agent keeps running. The room is
    then closed, which cancels the delivery. The next dispatcher must still
    notice that an agent process may be running, and must not signal it."""
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "HANG", "beta": "CONTINUE"})
    proc = td._start_cli_dispatcher(cfg)
    agent_pid = None
    try:
        td._wait_for(prompts / "alpha-1.txt")
        td._wait_until(lambda: _recorded_pid(conn))
        agent_pid = _recorded_pid(conn)
        assert agent_pid is not None
        proc.kill()  # the dispatcher dies without a chance to clean up
        proc.communicate(timeout=30)
        assert td._alive(agent_pid), "the fake agent should have outlived its dispatcher"
        rooms.close_room(conn, "r", actor=OPERATOR)
        _expire_lease(conn)

        assert td._drain(cfg) is not None  # recovery runs and does not abort
        assert td._alive(agent_pid), "recovery signalled the orphaned agent"
        alerts = rooms.alerts(conn)
        assert [a["kind"] for a in alerts] == ["uncertain"]
        assert alerts[0]["detail"]["cleanup"] == "unverified"
        recovered = _events(conn, "room.worker_recovered")
        assert len(recovered) == 1
        assert recovered[0]["detail"]["delivery_state"] == "cancelled"
        assert recovered[0]["detail"]["cleanup"] == "unverified"
        assert td._room_state(cfg)["room"]["outcome"] == "closed_by_owner"
    finally:
        if proc.poll() is None:
            proc.kill()
        # The test's own disposable agent, recorded seconds ago by its own
        # dispatcher on this runner.
        if agent_pid and td._alive(agent_pid):
            os.kill(agent_pid, getattr(signal, "SIGKILL", signal.SIGTERM))


# -------------------------------------- F5: recovery tolerates a stale delivery


def test_recovery_survives_a_room_closed_while_it_runs(env, monkeypatch):
    """Recovery lists what needs settling, and the room is closed before it
    settles it. That must not abort the dispatcher's start."""
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONSENSUS"})
    rooms.create_room(conn, "next", "Next queued room", owner=OPERATOR,
                      seats=[("beta", "beta"), ("alpha", "manual")])
    rooms.post(conn, "next", "Process this after recovery", author=OPERATOR)
    conn.commit()
    _dead_dispatcher_claim(conn)
    closed = {"done": False}

    def close_after(listing):
        def wrapper(c, *args, **kwargs):
            found = listing(c, *args, **kwargs)
            if found and not closed["done"]:
                closed["done"] = True
                with store.session(cfg) as other:
                    rooms.close_room(other, "r", actor=OPERATOR)
            return found
        return wrapper

    for name in ("claimed_deliveries", "unresolved_workers"):
        if hasattr(rooms, name):
            monkeypatch.setattr(rooms, name, close_after(getattr(rooms, name)))

    results = td._drain(cfg)  # must not raise
    assert closed["done"]
    assert ("next", "completed") in [(r.room, r.outcome) for r in results]
    assert [e["detail"]["after"] for e in td._stale_events(conn)] == ["recovery"]
    assert conn.execute("SELECT count(*) FROM dispatcher_leases").fetchone()[0] == 0


# ------------------------------ lease: an expired dispatcher starts no workers


def test_a_dispatcher_that_lost_its_lease_does_not_start_the_agent(env, monkeypatch):
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"})
    real_run = adapters.run

    def run(*args, **kwargs):
        _take_over_lease(cfg)  # between the claim and the launch
        return real_run(*args, **kwargs)

    monkeypatch.setattr(adapters, "run", run)
    with pytest.raises(dispatcher.DispatcherError, match="taken over"):
        td._drain(cfg)
    assert not (prompts / "alpha-1.txt").exists(), "an agent was started without the lease"
    view = td._room_state(cfg)
    assert [m for m in view["messages"] if m["turn"]] == []
    # Its own claim is settled, as a turn for which no process was started.
    assert view["live_delivery"]["state"] == "uncertain"
    assert "no process was started" in view["live_delivery"]["error"]
    worker = _workers(conn)[0]
    assert (worker["state"], worker["cleanup"], worker["end_reason"], worker["pid"]) == (
        "ended", "complete", "not_started", None)
    rooms.requeue(conn, "r", actor=OPERATOR)  # nothing to acknowledge
    conn.rollback()


def test_an_agent_is_not_started_under_a_lease_it_would_outlive(env, monkeypatch):
    """Still the holder, but the lease ends before the agent's timeout would:
    a successor could take over while the agent runs."""
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"}, timeout=30)
    real_run = adapters.run

    def run(*args, **kwargs):
        other = store.connect(cfg)
        try:
            other.execute("UPDATE dispatcher_leases SET expires_at = unixepoch() + 29")
            other.commit()
        finally:
            other.close()
        return real_run(*args, **kwargs)

    monkeypatch.setattr(adapters, "run", run)
    with pytest.raises(dispatcher.DispatcherError, match="taken over"):
        td._drain(cfg)
    assert not (prompts / "alpha-1.txt").exists()


def test_a_claim_is_not_kept_if_the_lease_went_before_it(env, monkeypatch):
    """The lease is checked in the claim's own transaction: without it there
    is no claim and no worker record, and so nothing for a successor to find."""
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"})
    real_claim = rooms.claim

    def claim(c, *args, **kwargs):
        _take_over_lease(cfg)  # after this dispatcher's renewal, before its claim
        return real_claim(c, *args, **kwargs)

    monkeypatch.setattr(rooms, "claim", claim)
    with pytest.raises(dispatcher.DispatcherError, match="taken over"):
        td._drain(cfg)
    assert not (prompts / "alpha-1.txt").exists()
    live = td._room_state(cfg)["live_delivery"]
    assert (live["state"], live["fence"], live["attempts"]) == ("pending", 0, 0)
    assert _workers(conn) == []


def test_an_agent_started_as_the_lease_is_lost_is_stopped_at_once(env, monkeypatch):
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "HANG", "beta": "CONTINUE"}, timeout=4)
    real_run = adapters.run
    pids: list[int] = []

    def run(*args, on_start, **kwargs):
        def started(pid):
            pids.append(pid)
            _take_over_lease(cfg)  # between the launch and recording it
            on_start(pid)
        return real_run(*args, on_start=started, **kwargs)

    monkeypatch.setattr(adapters, "run", run)
    began = time.monotonic()
    with pytest.raises(dispatcher.DispatcherError, match="taken over"):
        td._drain(cfg)
    assert pids and not td._alive(pids[0])
    if POSIX:
        assert time.monotonic() - began < 4, "the agent ran on to its timeout"
    worker = _workers(conn)[0]
    assert (worker["state"], worker["end_reason"], worker["pid"]) == (
        "ended", "terminated", None)  # stopped before it could be recorded
    assert worker["cleanup"] == ("complete" if POSIX else "unverified")
    live = td._room_state(cfg)["live_delivery"]
    assert live["state"] == "uncertain" and "stopped at once" in live["error"]


@pytest.mark.parametrize("contained", [True, False])
def test_a_successors_settlement_stands_when_the_old_dispatcher_reports_late(
        env, monkeypatch, contained):
    """The old dispatcher lost its lease; its successor's recovery settled the
    worker as unverified before the old one could report. The first
    settlement stands, and the owner hears of it once, whatever the old
    dispatcher would have reported."""
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "HANG", "beta": "CONTINUE"}, timeout=4)
    if not contained:
        _uncontained_kill(monkeypatch)
    real_run = adapters.run

    def run(*args, on_start, **kwargs):
        def started(pid):
            _take_over_lease(cfg)
            successor = dispatcher.Dispatcher(cfg, holder="successor")
            try:
                assert [r.outcome for r in successor.recover()] == ["uncertain"]
            finally:
                successor.close()
            on_start(pid)
        return real_run(*args, on_start=started, **kwargs)

    monkeypatch.setattr(adapters, "run", run)
    with pytest.raises(dispatcher.DispatcherError, match="taken over"):
        td._drain(cfg)
    worker = _workers(conn)[0]
    assert (worker["state"], worker["cleanup"], worker["end_reason"]) == (
        "ended", "unverified", "dispatcher_gone")
    assert len(rooms.alerts(conn)) == 1
    assert len(_events(conn, "room.worker_recovered")) == 1
    assert [e["detail"]["after"] for e in td._stale_events(conn)] == ["lease_lost"]


# -------------------------- D4: re-queuing after unverified cleanup needs a yes


def _recovered_uncertain_turn(env) -> None:
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"})
    _dead_dispatcher_claim(conn)
    assert [(r.agent, r.outcome) for r in td._drain(cfg)] == [("alpha", "uncertain")]


def test_requeue_after_unverified_cleanup_requires_acknowledgement(env):
    _cfg, conn, _prompts = env
    _recovered_uncertain_turn(env)
    with pytest.raises(rooms.RoomError, match="acknowledge"):
        rooms.requeue(conn, "r", actor=OPERATOR)
    conn.rollback()
    live = rooms.live_delivery(conn, rooms.get_room(conn, "r")["id"])
    assert live is not None and live["state"] == "uncertain"

    done = rooms.requeue(conn, "r", actor=OPERATOR, acknowledge_unverified_cleanup=True)
    conn.commit()
    assert done["state"] == "pending"
    worker = _workers(conn)[-1]
    assert worker["cleanup"] == "unverified" and worker["acknowledged_at"] is not None
    requeued = _events(conn, "room.requeued")
    assert requeued[0]["detail"]["acknowledged_unverified_cleanup"] == [worker["id"]]
    assert requeued[0]["agent"] == OPERATOR


def test_cli_requeue_needs_the_acknowledgement_flag(env):
    cfg, conn, _prompts = env
    _recovered_uncertain_turn(env)
    base = [sys.executable, "-m", "quorumgit", "room", "requeue", "r", "--agent", OPERATOR]
    run_env = {**os.environ, "QUORUMGIT_DATA_DIR": str(cfg.data_dir)}
    listed = subprocess.run([sys.executable, "-m", "quorumgit", "room", "alerts"],
                            env=run_env, capture_output=True, text=True, check=False)
    assert "may still be running" in listed.stdout
    assert "cleanup unverified" in listed.stdout
    assert "--acknowledge-unverified-cleanup" in listed.stdout
    refused = subprocess.run(base, env=run_env, capture_output=True, text=True, check=False)
    assert refused.returncode != 0
    assert "--acknowledge-unverified-cleanup" in refused.stderr + refused.stdout
    accepted = subprocess.run([*base, "--acknowledge-unverified-cleanup"], env=run_env,
                              capture_output=True, text=True, check=False)
    assert accepted.returncode == 0, accepted.stderr
    live = rooms.live_delivery(conn, rooms.get_room(conn, "r")["id"])
    assert live is not None and live["state"] == "pending"


def test_only_owner_or_operator_can_acknowledge(env):
    _cfg, conn, _prompts = env
    _recovered_uncertain_turn(env)
    with pytest.raises(rooms.RoomError, match="owner"):
        rooms.requeue(conn, "r", actor="alpha", acknowledge_unverified_cleanup=True)
    conn.rollback()
    assert _workers(conn)[-1]["acknowledged_at"] is None


# ------------------------------------------- idempotent, crash-consistent recovery


def test_recovery_is_idempotent(env):
    cfg, conn, _prompts = env
    _recovered_uncertain_turn(env)

    def counts():
        return (
            len(rooms.alerts(conn, include_acknowledged=True)),
            len(_events(conn, "room.worker_recovered")),
            len(_events(conn, "room.delivery_failed")),
            len(_workers(conn)),
        )

    first = counts()
    assert first == (1, 1, 1, 1)
    assert td._drain(cfg) == []
    assert td._drain(cfg) == []
    assert counts() == first


def test_recovery_settles_each_worker_in_one_transaction(env, monkeypatch):
    """If recovery dies between classifying a worker and raising its alert,
    nothing of that worker's settlement may be left behind: the next start
    must find it untouched and settle it once."""
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"})
    _dead_dispatcher_claim(conn)
    real_alert = rooms._alert

    def crash(*args, **kwargs):
        raise RuntimeError("power cut")

    monkeypatch.setattr(rooms, "_alert", crash)
    with pytest.raises(RuntimeError, match="power cut"):
        td._drain(cfg)
    assert rooms.alerts(conn) == []
    assert _events(conn, "room.worker_recovered") == []
    assert td._room_state(cfg)["live_delivery"]["state"] == "claimed"
    assert [w["state"] for w in _workers(conn)] == []

    monkeypatch.setattr(rooms, "_alert", real_alert)
    _expire_lease(conn)
    assert [(r.agent, r.outcome) for r in td._drain(cfg)] == [("alpha", "uncertain")]
    assert len(rooms.alerts(conn)) == 1
    assert len(_events(conn, "room.worker_recovered")) == 1


def _settled_while_listed(cfg, monkeypatch, *, holder: str, take_over: bool) -> dict:
    """A second connection settles the listed claim, worker record and all,
    between the dispatcher under test listing it and reaching it."""
    real = rooms.claimed_deliveries
    settled = {"done": False}

    def listing(c):
        found = real(c)
        if found and not settled["done"]:
            settled["done"] = True
            if take_over:
                _take_over_lease(cfg)
            other = dispatcher.Dispatcher(cfg, holder=holder)
            try:
                assert [r.outcome for r in other.recover()] == ["uncertain"]
            finally:
                other.close()
        return found

    monkeypatch.setattr(rooms, "claimed_deliveries", listing)
    return settled


def test_recovery_skips_a_claim_settled_since_it_was_listed(env, monkeypatch):
    """The claim is settled, under the same lease, between recovery listing
    it and reaching it: there is nothing left to do, and no error."""
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"})
    _dead_dispatcher_claim(conn)
    settled = _settled_while_listed(cfg, monkeypatch, holder="main", take_over=False)
    main = dispatcher.Dispatcher(cfg, holder="main", base_env=dict(os.environ))
    assert main.run(once=True) == []
    assert settled["done"]
    assert len(rooms.alerts(conn)) == 1
    assert len(_events(conn, "room.worker_recovered")) == 1
    assert td._stale_events(conn) == []


def test_recovery_stops_when_a_successor_has_settled_what_it_listed(env, monkeypatch):
    """A successor takes the lease and settles the claim first. This
    dispatcher stops; it does not go on to settle anything, twice or at all."""
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"})
    _dead_dispatcher_claim(conn)
    settled = _settled_while_listed(cfg, monkeypatch, holder="successor", take_over=True)
    with pytest.raises(dispatcher.DispatcherError, match="taken over"):
        td._drain(cfg)
    assert settled["done"]
    assert len(rooms.alerts(conn)) == 1
    assert len(_events(conn, "room.worker_recovered")) == 1
    assert td._stale_events(conn) == []


def test_a_worker_opened_after_the_first_pass_is_settled_as_a_worker(env, monkeypatch):
    """A claim found on the second pass has an unsettled worker record after
    all: it is settled through that record, once, not as a legacy claim."""
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"})
    _orphaned_worker(conn)
    conn.commit()
    monkeypatch.setattr(rooms, "unresolved_workers", lambda c: [])  # first pass sees none
    assert [(r.agent, r.outcome) for r in td._drain(cfg)] == [("alpha", "uncertain")]
    worker = _workers(conn)[0]
    assert (worker["state"], worker["cleanup"], worker["end_reason"]) == (
        "ended", "unverified", "dispatcher_gone")
    assert len(rooms.alerts(conn)) == 1
    monkeypatch.undo()
    assert td._drain(cfg) == []
    assert len(rooms.alerts(conn)) == 1


def test_a_worker_listed_twice_is_settled_once(env, monkeypatch):
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"})
    _orphaned_worker(conn)
    conn.commit()
    real = rooms.unresolved_workers
    monkeypatch.setattr(rooms, "unresolved_workers", lambda c: real(c) * 2)
    assert [(r.agent, r.outcome) for r in td._drain(cfg)] == [("alpha", "uncertain")]
    assert len(rooms.alerts(conn)) == 1
    assert len(_events(conn, "room.worker_recovered")) == 1
    assert len(_events(conn, "room.delivery_failed")) == 1


def test_ending_a_worker_twice_keeps_the_first_settlement(env):
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"})
    worker = _orphaned_worker(conn)
    assert rooms.end_worker(conn, worker, cleanup="unverified", reason="dispatcher_gone")
    assert rooms.end_worker(conn, worker, cleanup="complete", reason="exited") is False
    conn.commit()
    assert [(w["cleanup"], w["end_reason"]) for w in _workers(conn)] == [
        ("unverified", "dispatcher_gone")]


def test_requeue_is_refused_while_a_worker_record_is_unsettled(env):
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"})
    worker = _orphaned_worker(conn)
    rooms.fail(conn, worker["delivery_id"], worker["fence"], "settled by hand",
               uncertain=True)
    conn.commit()
    for acknowledge in (False, True):
        with pytest.raises(rooms.RoomError, match="not settled"):
            rooms.requeue(conn, "r", actor=OPERATOR,
                          acknowledge_unverified_cleanup=acknowledge)
        conn.rollback()


def _uncontained_kill(monkeypatch) -> None:
    """Make kill_group behave as it does where descendants cannot be bound to
    the kill (Windows): the process is stopped, the result says 'not contained'."""
    real = adapters.kill_group

    def kill_group(proc):
        real(proc)
        return False

    monkeypatch.setattr(adapters, "kill_group", kill_group)


def test_an_uncontained_timeout_is_unverified_and_needs_acknowledgement(env, monkeypatch):
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "HANG", "beta": "CONTINUE"}, timeout=2)
    _uncontained_kill(monkeypatch)
    results = td._drain(cfg)
    assert [r.outcome for r in results] == ["uncertain"]
    assert "descendants" in results[0].detail
    if POSIX:  # the agent itself was stopped, and the alert does not say less
        assert "is no longer running" in results[0].detail
    worker = _workers(conn)[0]
    assert (worker["cleanup"], worker["end_reason"]) == ("unverified", "terminated")
    assert "descendants" in store.json_loads(worker["detail"], {})["limitation"]
    alert = rooms.alerts(conn)[0]
    assert alert["detail"]["cleanup"] == "unverified"
    assert alert["detail"]["requeue_requires_acknowledgement"] is True
    with pytest.raises(rooms.RoomError, match="acknowledge"):
        rooms.requeue(conn, "r", actor=OPERATOR)
    conn.rollback()


def test_an_uncontained_timeout_in_a_closed_room_still_alerts(env, monkeypatch):
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "HANG", "beta": "CONTINUE"}, timeout=2)
    td._close_room_when_worker_starts(monkeypatch, cfg)
    _uncontained_kill(monkeypatch)
    assert [r.outcome for r in td._drain(cfg)] == ["stale"]
    alerts = rooms.alerts(conn)
    assert [a["kind"] for a in alerts] == ["uncertain"]
    assert alerts[0]["detail"]["cleanup"] == "unverified"
    stale = td._stale_events(conn)
    assert [(e["detail"]["after"], e["detail"]["cleanup"]) for e in stale] == [
        ("timeout", "unverified")]
    assert _workers(conn)[0]["cleanup"] == "unverified"


@pytest.mark.parametrize(("seen", "expected"), [
    ({}, ("complete", "not_started")),
    ({"stage": "starting"}, ("unverified", "start_unknown")),
    ({"stage": "started"}, ("unverified", "start_unknown")),
    ({"stage": "started", "pid": 7}, ("unverified", "not_reaped")),
    ({"stage": "started", "pid": 7, "reaped": True}, ("unverified", "exited")),
    ({"stage": "started", "pid": 7, "reaped": True, "contained": True},
     ("complete", "exited")),
    ({"stage": "started", "pid": 7, "reaped": True, "unchecked": True},
     ("unverified", "exited")),
    ({"stage": "started", "pid": 7, "reaped": True, "terminated": True,
      "unchecked": True}, ("unverified", "terminated")),
    ({"stage": "started", "pid": 7, "reaped": True, "terminated": True,
      "contained": True}, ("complete", "terminated")),
    ({"stage": "started", "pid": 7, "reaped": True, "terminated": True},
     ("unverified", "terminated")),
    ({"stage": "started", "pid": 7, "terminated": True, "contained": True},
     ("unverified", "not_reaped")),
])
def test_cleanup_is_complete_only_when_the_dispatcher_established_it(seen, expected):
    cleanup, reason, detail = dispatcher.cleanup_of(adapters.Invocation(**seen))
    assert (cleanup, reason) == expected
    assert bool(detail.get("limitation")) is (cleanup == "unverified")


# ---------- F8: a retry never starts beside what the failed attempt left running


@pytest.mark.skipif(not POSIX, reason="POSIX process groups")
def test_a_retry_never_starts_beside_the_failed_attempts_descendant(env):
    """The agent fails, leaving a child in its own process group that holds
    none of its streams. The retry must not find that child still running."""
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "LINGER,CONSENSUS", "beta": "CONSENSUS"},
             max_attempts=3)
    lingering = None
    try:
        results = td._drain(cfg)
        lingering = int((prompts / "linger.alpha.1.pid").read_text())
        assert [(r.agent, r.outcome) for r in results][:2] == [
            ("alpha", "retry"), ("alpha", "completed")]
        assert list(prompts.glob("overlap.*")) == [], (
            "the retry started while the first attempt's descendant was running")
        assert not td._alive(lingering)
        first = _workers(conn)[0]
        assert (first["cleanup"], first["end_reason"]) == ("complete", "exited")
        assert rooms.alerts(conn) == []
    finally:
        if lingering is None and (prompts / "linger.alpha.1.pid").exists():
            lingering = int((prompts / "linger.alpha.1.pid").read_text())
        if lingering and td._alive(lingering):
            os.kill(lingering, getattr(signal, "SIGKILL", signal.SIGTERM))


def _unchecked_group(monkeypatch) -> None:
    """kill_group cannot establish that the agent's group is its own (as when
    the child was collected behind its back): the process is collected and
    the answer is 'not contained'."""
    def kill_group(proc):
        proc.wait()
        return False

    monkeypatch.setattr(adapters, "kill_group", kill_group)


@pytest.mark.skipif(not POSIX, reason="POSIX process groups")
def test_a_failed_turn_is_not_retried_when_its_process_group_could_not_be_checked(
        env, monkeypatch):
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CRASH", "beta": "CONTINUE"}, max_attempts=3)
    _unchecked_group(monkeypatch)
    results = td._drain(cfg)
    assert [(r.agent, r.outcome) for r in results] == [("alpha", "uncertain")]
    assert not (prompts / "alpha-2.txt").exists()
    worker = _workers(conn)[0]
    assert (worker["cleanup"], worker["end_reason"]) == ("unverified", "exited")
    alerts = rooms.alerts(conn)
    assert [a["kind"] for a in alerts] == ["uncertain"]
    assert alerts[0]["detail"]["cleanup"] == "unverified"
    with pytest.raises(rooms.RoomError, match="acknowledge"):
        rooms.requeue(conn, "r", actor=OPERATOR)
    conn.rollback()


@pytest.mark.skipif(not POSIX, reason="POSIX process groups")
def test_a_reply_is_kept_but_alerted_when_its_process_group_could_not_be_checked(
        env, monkeypatch):
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONSENSUS", "beta": "CONSENSUS"})
    _unchecked_group(monkeypatch)
    results = td._drain(cfg)
    assert [r.outcome for r in results] == ["completed", "completed"]
    assert [w["cleanup"] for w in _workers(conn)] == ["unverified", "unverified"]
    alerts = rooms.alerts(conn)
    assert [a["kind"] for a in alerts] == ["uncertain", "uncertain"]
    assert all(a["detail"]["cleanup"] == "unverified" for a in alerts)


# -------- F10: a retry never starts beside a helper the group kill did not reach


@pytest.mark.skipif(not POSIX, reason="POSIX process groups")
def test_a_retry_does_not_start_beside_a_member_the_group_kill_did_not_reach(
        env, monkeypatch):
    """The agent fails, leaving a child in its group that the group signal
    does not reach (as when it runs as another user). The signal reports no
    error. The turn must not be retried beside it, and the owner must hear."""
    from test_process_cleanup import _leader_only
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "LINGER,CONSENSUS", "beta": "CONSENSUS"},
             max_attempts=3)
    _leader_only(monkeypatch)
    monkeypatch.setattr(adapters, "GROUP_EXIT_SECONDS", 1.0, raising=False)
    lingering = None
    try:
        results = td._drain(cfg)
        monkeypatch.undo()
        lingering = int((prompts / "linger.alpha.1.pid").read_text())
        assert td._alive(lingering), "the test's precondition: the child survived"
        assert [(r.agent, r.outcome) for r in results] == [("alpha", "uncertain")]
        assert not (prompts / "alpha-2.txt").exists()
        worker = _workers(conn)[0]
        assert (worker["cleanup"], worker["end_reason"]) == ("unverified", "exited")
        alerts = rooms.alerts(conn)
        assert [a["kind"] for a in alerts] == ["uncertain"]
        assert alerts[0]["detail"]["cleanup"] == "unverified"
        with pytest.raises(rooms.RoomError, match="acknowledge"):
            rooms.requeue(conn, "r", actor=OPERATOR)
        conn.rollback()
    finally:
        monkeypatch.undo()
        if lingering is None and (prompts / "linger.alpha.1.pid").exists():
            lingering = int((prompts / "linger.alpha.1.pid").read_text())
        if lingering and td._alive(lingering):
            os.kill(lingering, getattr(signal, "SIGKILL", signal.SIGTERM))


# ------- Windows: no automatic retry where an exit cannot be verified at all


def _exit_cannot_be_verified(monkeypatch) -> None:
    """Leave each invocation as Windows leaves it when the agent exits by
    itself: collected, with nothing known about what it started. On Windows
    that is simply what happens; elsewhere it is imposed here."""
    if not POSIX:
        return
    real_run = adapters.run

    def run(*args, invocation=None, **kwargs):
        track = invocation if invocation is not None else adapters.Invocation()
        try:
            return real_run(*args, invocation=track, **kwargs)
        finally:
            if track.stage == "started" and not track.terminated:
                track.contained, track.unchecked = False, True

    monkeypatch.setattr(adapters, "run", run)


def test_a_failed_turn_is_not_retried_where_an_exit_cannot_be_verified(env, monkeypatch):
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CRASH,CONSENSUS", "beta": "CONSENSUS"},
             max_attempts=3)
    _exit_cannot_be_verified(monkeypatch)
    results = td._drain(cfg)
    assert [(r.agent, r.outcome) for r in results] == [("alpha", "uncertain")]
    assert not (prompts / "alpha-2.txt").exists()
    worker = _workers(conn)[0]
    assert (worker["cleanup"], worker["end_reason"]) == ("unverified", "exited")
    detail = store.json_loads(worker["detail"], {})
    assert detail["descendants"] == "not_checked" and detail["limitation"]
    alerts = rooms.alerts(conn)
    assert [a["kind"] for a in alerts] == ["uncertain"]
    assert alerts[0]["detail"]["cleanup"] == "unverified"
    assert alerts[0]["detail"]["requeue_requires_acknowledgement"] is True
    with pytest.raises(rooms.RoomError, match="acknowledge"):
        rooms.requeue(conn, "r", actor=OPERATOR)
    conn.rollback()
    rooms.requeue(conn, "r", actor=OPERATOR, acknowledge_unverified_cleanup=True)
    conn.commit()
    assert td._room_state(cfg)["live_delivery"]["state"] == "pending"


def test_a_reply_is_kept_without_an_alert_where_no_exit_can_be_verified(env, monkeypatch):
    """Where nothing can ever be checked, a successful turn's record says so
    and no alert is raised for it: an alert on every turn would say nothing
    and bury the ones that matter."""
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONSENSUS", "beta": "CONSENSUS"})
    _exit_cannot_be_verified(monkeypatch)
    results = td._drain(cfg)
    assert [r.outcome for r in results] == ["completed", "completed"]
    workers = _workers(conn)
    assert [(w["cleanup"], w["end_reason"]) for w in workers] == [
        ("unverified", "exited"), ("unverified", "exited")]
    assert all(store.json_loads(w["detail"], {})["descendants"] == "not_checked"
               for w in workers)
    assert rooms.alerts(conn) == []


# ------------------ F7: a dispatcher that cannot contain agents does not start any


@pytest.mark.skipif(not POSIX, reason="POSIX child collection")
def test_the_dispatcher_refuses_to_run_where_it_cannot_contain_agents(env):
    """With SIGCHLD ignored no agent could be stopped safely on a timeout, so
    none is started: the dispatcher says why and stops before claiming."""
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"})
    with exited_children_not_kept(), pytest.raises(
            dispatcher.DispatcherError, match="SIGCHLD"):
        td._drain(cfg)
    assert not (prompts / "alpha-1.txt").exists()
    live = td._room_state(cfg)["live_delivery"]
    assert (live["state"], live["fence"]) == ("pending", 0)
    assert conn.execute("SELECT count(*) FROM dispatcher_leases").fetchone()[0] == 0
    assert _events(conn, "dispatcher.started") == []  # refused before the lease


@pytest.mark.skipif(not POSIX, reason="POSIX child collection")
def test_a_turn_is_not_started_once_containment_is_lost(env):
    """The same check guards each turn, not only the start."""
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"})
    running = dispatcher.Dispatcher(cfg, base_env=dict(os.environ))
    try:
        running.acquire()
        with exited_children_not_kept(), pytest.raises(
                dispatcher.DispatcherError, match="SIGCHLD"):
            running.step()
        assert not (prompts / "alpha-1.txt").exists()
        assert td._room_state(cfg)["live_delivery"]["state"] == "pending"
    finally:
        running.release()
        running.close()


# -------------------- F9: recovery acts only under the lease, like everything else


def _successors_running_turn(cfg, conn):
    """A legitimate successor holds the lease and has an agent running."""
    successor = dispatcher.Dispatcher(cfg, holder="successor")
    successor.acquire()
    successor.close()
    claimed = rooms.claim(conn, "r", claimed_by="successor", lease_seconds=600)
    assert claimed is not None
    worker = rooms.open_worker(conn, claimed["id"], claimed["fence"],
                               launched_by="successor",
                               identity=dispatcher.host_identity())
    agent = sleeper()
    rooms.start_worker(conn, worker, pid=agent.pid,
                       process_start=adapters.process_start_time(agent.pid))
    conn.commit()
    return agent


def test_recovery_by_a_dispatcher_that_lost_its_lease_touches_nothing(env):
    """A dispatcher's lease expired before it recovered; a successor took
    over and is running a turn. The expired dispatcher's recovery must not
    settle the successor's live worker."""
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"})
    expired = dispatcher.Dispatcher(cfg, holder="expired")
    agent = None
    try:
        expired.acquire()
        _expire_lease(conn)
        agent = _successors_running_turn(cfg, conn)
        with pytest.raises(dispatcher.DispatcherError, match="taken over"):
            expired.recover()
        worker = _workers(conn)[0]
        assert (worker["state"], worker["cleanup"]) == ("running", None)
        assert td._room_state(cfg)["live_delivery"]["state"] == "claimed"
        assert rooms.alerts(conn) == []
        assert _events(conn, "room.worker_recovered") == []
        assert agent.poll() is None
    finally:
        expired.close()
        if agent is not None:
            stop(agent)


def test_the_lease_is_checked_inside_the_transaction_that_settles(env, monkeypatch):
    """The successor takes the lease after recovery has listed its work and
    just before it opens the transaction to settle it. A check made any
    earlier than that transaction would pass."""
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"})
    _dead_dispatcher_claim(conn)
    recovering = dispatcher.Dispatcher(cfg, holder="recovering")
    real_begin = dispatcher.begin_immediate
    taken = {"done": False}

    def begin(c):
        if c is recovering.conn and not taken["done"]:
            taken["done"] = True
            _take_over_lease(cfg)
        real_begin(c)

    try:
        recovering.acquire()
        monkeypatch.setattr(dispatcher, "begin_immediate", begin)
        with pytest.raises(dispatcher.DispatcherError, match="taken over"):
            recovering.recover()
        assert taken["done"]
        assert td._room_state(cfg)["live_delivery"]["state"] == "claimed"
        assert rooms.alerts(conn) == []
        assert _events(conn, "room.worker_recovered") == []
    finally:
        recovering.close()


def test_recovery_does_not_act_on_a_lease_that_has_expired(env):
    """Expired and not yet taken: a successor may take it at any moment, so
    the dispatcher has stopped being the one to settle anything."""
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"})
    _dead_dispatcher_claim(conn)
    recovering = dispatcher.Dispatcher(cfg, holder="recovering")
    try:
        recovering.acquire()
        _expire_lease(conn)
        with pytest.raises(dispatcher.DispatcherError, match="lease"):
            recovering.recover()
        assert td._room_state(cfg)["live_delivery"]["state"] == "claimed"
        assert rooms.alerts(conn) == []
    finally:
        recovering.close()


def test_recovery_stops_as_soon_as_the_lease_is_taken_over(env, monkeypatch):
    """Two claims to settle; the lease goes after the first. The first
    settlement stands (it was made under the lease); the second is left."""
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"})
    rooms.create_room(conn, "second", "Another room", owner=OPERATOR,
                      seats=[("beta", "beta"), ("alpha", "alpha")])
    rooms.post(conn, "second", "A second turn in flight", author=OPERATOR)
    for name in ("r", "second"):
        claimed = rooms.claim(conn, name, claimed_by="dead-dispatcher", lease_seconds=600)
        assert claimed is not None
    conn.commit()
    recovering = dispatcher.Dispatcher(cfg, holder="recovering")
    real_fail = rooms.fail
    settled = []

    def fail(c, *args, **kwargs):
        outcome = real_fail(c, *args, **kwargs)
        settled.append(args[0])
        return outcome

    real_commit = recovering._settle
    seen = {"n": 0}

    def settle(step):
        done = real_commit(step)
        seen["n"] += 1
        if seen["n"] == 1:
            _take_over_lease(cfg)
        return done

    monkeypatch.setattr(rooms, "fail", fail)
    monkeypatch.setattr(recovering, "_settle", settle)
    try:
        recovering.acquire()
        with pytest.raises(dispatcher.DispatcherError, match="taken over"):
            recovering.recover()
        assert len(settled) == 1
        states = [row[0] for row in conn.execute(
            "SELECT state FROM room_deliveries ORDER BY id")]
        assert states == ["uncertain", "claimed"]
        assert len(rooms.alerts(conn)) == 1
    finally:
        recovering.close()


# ------------------------------------------------- invocation-specific records


@td.retries_automatically
def test_each_invocation_gets_its_own_record(env):
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CRASH", "beta": "CONTINUE"}, max_attempts=2)
    results = td._drain(cfg)
    assert [r.outcome for r in results] == ["retry", "failed"]
    workers = _workers(conn)
    assert [(w["fence"], w["state"], w["cleanup"], w["end_reason"]) for w in workers] == [
        (1, "ended", "complete", "exited"), (2, "ended", "complete", "exited"),
    ]
    assert len({w["invocation"] for w in workers}) == 2
    assert all(w["launched_by"] and len(w["invocation"]) == 32 for w in workers)
    assert conn.execute("SELECT worker_pgid FROM room_deliveries").fetchone()[0] is None


def test_a_completed_turn_ends_its_record_as_complete(env):
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONSENSUS", "beta": "CONSENSUS"})
    td._drain(cfg)
    # Windows: nothing the agent started can be checked once it has exited.
    cleanup = "complete" if td.VERIFIES_EXIT else "unverified"
    assert [(w["state"], w["cleanup"], w["end_reason"]) for w in _workers(conn)] == [
        ("ended", cleanup, "exited"), ("ended", cleanup, "exited"),
    ]
    assert rooms.alerts(conn) == []


def test_a_timed_out_turn_records_what_cleanup_could_establish(env):
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "HANG", "beta": "CONTINUE"}, timeout=2)
    assert [r.outcome for r in td._drain(cfg)] == ["uncertain"]
    worker = _workers(conn)[0]
    assert (worker["state"], worker["end_reason"]) == ("ended", "terminated")
    alert = rooms.alerts(conn)[0]
    if POSIX:
        # The whole process group was killed while its leader was unreaped.
        assert worker["cleanup"] == "complete"
        rooms.requeue(conn, "r", actor=OPERATOR)
    else:
        # Windows: only the agent process itself can be terminated safely.
        assert worker["cleanup"] == "unverified"
        assert alert["detail"]["cleanup"] == "unverified"
        with pytest.raises(rooms.RoomError, match="acknowledge"):
            rooms.requeue(conn, "r", actor=OPERATOR)
    conn.rollback()


def test_a_missing_profile_starts_no_process_and_leaves_no_record(env):
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"})
    (adapters.profiles_dir(cfg) / "alpha.toml").unlink()
    td._drain(cfg)
    assert _workers(conn) == []


def test_worker_updates_are_bound_to_the_exact_invocation(env):
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"})
    claimed = rooms.claim(conn, "r", claimed_by="d1", lease_seconds=600)
    assert claimed is not None
    worker = rooms.open_worker(conn, claimed["id"], claimed["fence"], launched_by="d1")
    conn.commit()
    rooms.start_worker(conn, worker, pid=4242, process_start=None)
    with pytest.raises(rooms.RoomError, match="only be recorded once"):
        rooms.start_worker(conn, worker, pid=4242, process_start=None)
    conn.rollback()
    impostor = {**worker, "invocation": "0" * 32}
    with pytest.raises(rooms.RoomError, match="invocation"):
        rooms.start_worker(conn, impostor, pid=4242, process_start=None)
    with pytest.raises(rooms.RoomError, match="invocation"):
        rooms.end_worker(conn, impostor, cleanup="complete", reason="exited")
    conn.rollback()
    assert _workers(conn)[0]["state"] == "launching"
    # One record per claim: the same claim cannot open a second.
    with pytest.raises(sqlite3.IntegrityError):
        rooms.open_worker(conn, claimed["id"], claimed["fence"], launched_by="d1")
    conn.rollback()
    # And none for a claim that is not current.
    with pytest.raises(rooms.StaleResult):
        rooms.open_worker(conn, claimed["id"], claimed["fence"] + 1, launched_by="d1")
    conn.rollback()


def test_an_unverified_invocation_is_never_retried_automatically(env):
    """rooms.fail would normally return a failed first attempt to 'pending'.
    It must not when that attempt's cleanup is unverified or unsettled."""
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"}, max_attempts=3)
    claimed = rooms.claim(conn, "r", claimed_by="d1", lease_seconds=600)
    assert claimed is not None
    worker = rooms.open_worker(conn, claimed["id"], claimed["fence"], launched_by="d1")
    rooms.start_worker(conn, worker, pid=4242, process_start=None)
    rooms.end_worker(conn, worker, cleanup="unverified", reason="terminated")
    assert rooms.fail(conn, claimed["id"], claimed["fence"], "exited 3")["state"] == "uncertain"
    conn.commit()
    alert = rooms.alerts(conn)[0]
    assert alert["detail"]["cleanup"] == "unverified"
    assert td._drain(cfg) == []  # and the dispatcher does not pick it up


def test_an_unsettled_invocation_is_never_retried_automatically(env):
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"}, max_attempts=3)
    claimed = rooms.claim(conn, "r", claimed_by="d1", lease_seconds=600)
    assert claimed is not None
    rooms.open_worker(conn, claimed["id"], claimed["fence"], launched_by="d1")
    assert rooms.fail(conn, claimed["id"], claimed["fence"], "exited 3")["state"] == "uncertain"
    conn.rollback()


# ------------------------------------- legacy, missing, malformed, unverifiable


@pytest.mark.parametrize("case", ["legacy", "never_recorded", "malformed", "other_host",
                                  "other_namespace", "live_lookalike"])
def test_every_unestablished_identity_is_settled_unverified_without_a_signal(
        env, monkeypatch, case):
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"})
    bystander = sleeper()
    try:
        here = dispatcher.host_identity()
        if case == "legacy":
            _dead_dispatcher_claim(conn, pgid=bystander.pid)
        elif case == "never_recorded":
            _orphaned_worker(conn, **here)  # died before the process was recorded
        else:
            identity = {
                "malformed": {"host_id": "\x00not-a-host", "boot_id": "", "pid_namespace": "?"},
                "other_host": {**here, "host_id": "f" * 64},
                "other_namespace": {**here, "pid_namespace": "pid:[1]"},
                "live_lookalike": here,
            }[case]
            worker = _orphaned_worker(conn, **identity)
            rooms.start_worker(
                conn, worker, pid=bystander.pid,
                process_start="not-a-number" if case == "malformed"
                else adapters.process_start_time(bystander.pid))
        conn.commit()
        log = SignalLog(monkeypatch)
        results = td._drain(cfg)
        monkeypatch.undo()
        assert log.calls == []
        assert bystander.poll() is None
        assert [(r.agent, r.outcome) for r in results] == [("alpha", "uncertain")]
        worker = _workers(conn)[-1]
        assert (worker["state"], worker["cleanup"]) == ("ended", "unverified")
        assert worker["origin"] == ("recovery" if case == "legacy" else "dispatcher")
        alert = rooms.alerts(conn)[0]
        assert alert["detail"]["cleanup"] == "unverified"
        with pytest.raises(rooms.RoomError, match="acknowledge"):
            rooms.requeue(conn, "r", actor=OPERATOR)
        conn.rollback()
    finally:
        stop(bystander)


# ------------------------------------------------------- schema guarantees


def _ended_worker(conn, cleanup: str) -> dict:
    claimed = rooms.claim(conn, "r", claimed_by="d1", lease_seconds=600)
    assert claimed is not None
    worker = rooms.open_worker(conn, claimed["id"], claimed["fence"], launched_by="d1")
    rooms.start_worker(conn, worker, pid=4242, process_start="77")
    rooms.end_worker(conn, worker, cleanup=cleanup, reason="terminated")
    conn.commit()
    return worker


@pytest.mark.parametrize("statement", [
    "DELETE FROM room_workers",
    "UPDATE room_workers SET pid = 1",
    "UPDATE room_workers SET process_start = '1'",
    "UPDATE room_workers SET invocation = '" + "a" * 32 + "'",
    "UPDATE room_workers SET fence = fence + 1",
    "UPDATE room_workers SET host_id = 'elsewhere'",
    "UPDATE room_workers SET boot_id = 'elsewhere'",
    "UPDATE room_workers SET pid_namespace = 'elsewhere'",
    "UPDATE room_workers SET launched_by = 'someone'",
    "UPDATE room_workers SET cleanup = 'complete'",
    ("UPDATE room_workers SET state = 'running', cleanup = NULL, ended_at = NULL, "
    "end_reason = NULL"),
    "UPDATE room_workers SET end_reason = 'exited'",
    "UPDATE room_workers SET detail = '{\"x\":1}'",
])
def test_an_ended_worker_record_cannot_be_rewritten(env, statement):
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"})
    _ended_worker(conn, "unverified")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(statement)
    conn.rollback()


def test_an_unverified_cleanup_is_acknowledged_once_and_a_complete_one_never(env):
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"})
    _ended_worker(conn, "unverified")
    operator = registry.get_agent(conn, OPERATOR)["id"]
    ack = ("UPDATE room_workers SET acknowledged_at = unixepoch(), "
           "acknowledged_by_agent_id = ?")
    conn.execute(ack, (operator,))
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(ack, (operator,))
    conn.rollback()


def test_a_complete_cleanup_cannot_be_acknowledged(env):
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"})
    _ended_worker(conn, "complete")
    operator = registry.get_agent(conn, OPERATOR)["id"]
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE room_workers SET acknowledged_at = unixepoch(), "
                     "acknowledged_by_agent_id = ?", (operator,))
    conn.rollback()


@pytest.mark.parametrize("statement", [
    # not for a current claim
    "INSERT INTO room_workers (delivery_id, fence, invocation, launched_by) "
    "VALUES (1, 7, '" + "b" * 32 + "', 'd1')",
    # not opened as 'launching'
    "INSERT INTO room_workers (delivery_id, fence, invocation, launched_by, state, pid, "
    "started_at) VALUES (1, 1, '" + "b" * 32 + "', 'd1', 'running', 4242, 1)",
    # a malformed invocation marker
    ("INSERT INTO room_workers (delivery_id, fence, invocation, launched_by) "
    "VALUES (1, 1, 'short', 'd1')"),
])
def test_a_worker_record_can_only_be_opened_for_a_current_claim(env, statement):
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"})
    claimed = rooms.claim(conn, "r", claimed_by="d1", lease_seconds=600)
    assert claimed is not None and (claimed["id"], claimed["fence"]) == (1, 1)
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(statement)
    conn.rollback()


def test_the_state_machine_holds_without_the_other_guards(env):
    """The transition trigger on its own, with the triggers that would also
    object removed: a worker never moves backwards."""
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"})
    claimed = rooms.claim(conn, "r", claimed_by="d1", lease_seconds=600)
    assert claimed is not None
    worker = rooms.open_worker(conn, claimed["id"], claimed["fence"], launched_by="d1")
    rooms.start_worker(conn, worker, pid=4242, process_start="77")
    conn.commit()
    conn.execute("DROP TRIGGER room_workers_identity_is_immutable")
    conn.execute("DROP TRIGGER room_workers_ended_is_final")
    with pytest.raises(sqlite3.IntegrityError, match="invalid room worker state"):
        conn.execute("UPDATE room_workers SET state = 'launching', pid = NULL, "
                     "process_start = NULL, started_at = NULL")
    rooms.end_worker(conn, worker, cleanup="unverified", reason="terminated")
    for back in ("running", "launching"):
        with pytest.raises(sqlite3.IntegrityError, match="invalid room worker state"):
            conn.execute(
                "UPDATE room_workers SET state = ?, cleanup = NULL, ended_at = NULL, "
                "end_reason = NULL, pid = CASE ? WHEN 'running' THEN pid END, "
                "process_start = CASE ? WHEN 'running' THEN process_start END, "
                "started_at = CASE ? WHEN 'running' THEN started_at END",
                (back, back, back, back))
    conn.rollback()


def test_a_running_worker_cannot_go_back_or_change_its_process(env):
    cfg, conn, prompts = env
    td._room(conn, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"})
    claimed = rooms.claim(conn, "r", claimed_by="d1", lease_seconds=600)
    assert claimed is not None
    worker = rooms.open_worker(conn, claimed["id"], claimed["fence"], launched_by="d1")
    rooms.start_worker(conn, worker, pid=4242, process_start="77")
    conn.commit()
    for statement in (
        "UPDATE room_workers SET pid = 4243",
        "UPDATE room_workers SET process_start = '78'",
        ("UPDATE room_workers SET state = 'launching', pid = NULL, process_start = NULL, "
        "started_at = NULL"),
    ):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(statement)
        conn.rollback()


# ----------------------------------------------------------- 014 -> 015 upgrade


def _store_at_014(cfg: Config) -> sqlite3.Connection:
    conn = store.open_connection(cfg)
    conn.execute(store.SCHEMA_MIGRATIONS_DDL)
    for mig in store._migration_files():
        if mig.name >= "015":
            continue
        for statement in store._migration_statements(mig.read_text(encoding="utf-8")):
            conn.execute(statement)
        conn.execute("INSERT INTO schema_migrations (version) VALUES (?)", (mig.name,))
    conn.commit()
    return conn


def test_upgrade_from_014_carries_no_process_number_into_recovery(tmp_path):
    cfg = Config(data_dir=tmp_path / "data", agent=None)
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    adapters.profiles_dir(cfg).mkdir(parents=True)
    if POSIX:
        os.chmod(adapters.profiles_dir(cfg), 0o755)
    bystander = sleeper()
    old = _store_at_014(cfg)
    try:
        # A 014 store with a turn in flight: claimed, with a stored number.
        registry.add_agent(old, OPERATOR)
        registry.set_agent_role(old, OPERATOR, "operator", actor=None)
        td._room(old, cfg, prompts, {"alpha": "CONTINUE", "beta": "CONTINUE"})
        old.execute(
            "UPDATE room_deliveries SET state = 'claimed', fence = 1, attempts = 1, "
            "claimed_by = 'old-dispatcher', lease_expires_at = unixepoch() + 600, "
            "worker_pgid = ?", (bystander.pid,))
        old.execute("UPDATE rooms SET turns_reserved = 1")
        old.commit()
        old.close()

        assert store.migrate(cfg) == ["015_room_workers.sql"]
        assert store.migrate(cfg) == []
        conn = store.connect(cfg)  # the full contract holds after the upgrade
        try:
            assert _workers(conn) == []  # nothing is backfilled from the old column
            assert conn.execute("SELECT worker_pgid FROM room_deliveries").fetchone()[0] \
                == bystander.pid  # the old value is kept as history, never used
            results = td._drain(cfg)
            time.sleep(1.0)
            assert bystander.poll() is None
            assert [(r.agent, r.outcome) for r in results] == [("alpha", "uncertain")]
            worker = _workers(conn)[0]
            assert (worker["origin"], worker["state"], worker["cleanup"], worker["pid"]) == (
                "recovery", "ended", "unverified", None)
            assert worker["end_reason"] == "no_invocation_record"
            with pytest.raises(rooms.RoomError, match="acknowledge"):
                rooms.requeue(conn, "r", actor=OPERATOR)
            conn.rollback()
            rooms.requeue(conn, "r", actor=OPERATOR, acknowledge_unverified_cleanup=True)
            conn.commit()
            # The re-queued turn runs normally under the new records.
            assert td._drain(cfg)[0].outcome == "completed"
            assert conn.execute(
                "SELECT worker_pgid FROM room_deliveries WHERE id = 1").fetchone()[0] is None
        finally:
            conn.close()
    finally:
        stop(bystander)
        store.destroy(cfg)


def test_contract_requires_the_worker_table_and_its_triggers(env):
    _cfg, conn, _prompts = env
    conn.execute("DROP TRIGGER room_workers_ended_is_final")
    conn.commit()
    with pytest.raises(store.ContractViolation):
        store.verify_contract(conn)
