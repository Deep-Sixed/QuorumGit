"""The optional room dispatcher: runs agents' turns so rooms proceed unattended.

`quorumgit dispatch` is the only long-running QuorumGit process, and nothing
else depends on it: governance commands stay short-lived transactions, and if
no dispatcher runs, rooms simply wait.

Each turn is three steps, and no database transaction is open while an agent
runs:

1. CLAIM    (one transaction) claim the room's pending delivery, reserve the
            turn, advance the fence, render the prompt from the store.
2. INVOKE   (no transaction) run the seat's adapter profile; the agent's
            process group is recorded as soon as it starts.
3. FINALIZE (one transaction) accept the reply only if the delivery is still
            claimed with the same fence; otherwise discard it.

Failure handling (docs/design/conversation-rooms.md §5):

- timeout            the adapter stops the agent; the turn becomes `uncertain`
                     and an owner alert is raised. It is never retried
                     automatically.
- session lost       the native session is forgotten and the turn is retried
                     with a fresh briefing (counts as an attempt).
- other failure      retried until the room's max_attempts, then the room fails.

Every agent process has its own worker record (migration 015), opened in the
claim's transaction before the process exists and closed with what this
dispatcher could establish about stopping it: `complete` (it exited and was
reaped here, or its whole process group was killed while this dispatcher
still held it unreaped) or `unverified` (anything else). A turn whose cleanup
is unverified is never retried automatically, and re-queuing it needs an
explicit acknowledgement.

Only one dispatcher runs at a time (`dispatcher_leases`), and a dispatcher
starts an agent only while it holds a lease that outlasts the agent's
timeout. On start it recovers what the previous holder left behind.

Recovery sends no signal, on any platform. All it has of the previous
holder's agents is numbers in a database, and a number says nothing about
which process holds it now: acting on one could terminate an unrelated
process, and preventing that takes precedence over cleaning up an orphan.
So recovery settles the turn as `uncertain`, records the cleanup as
`unverified`, and alerts the owner that the agent may still be running. This
removes the unsafe behaviour; it does not clean up orphans. That needs a
mechanism that owns the process rather than remembers its number (a
per-invocation supervisor), which is separate, later work.
"""

from __future__ import annotations

import hashlib
import os
import socket
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import adapters, audit, rooms, store
from .config import Config
from .store import Connection, begin_immediate

LEASE_NAME = "main"
DEFAULT_LEASE_SECONDS = 60
DEFAULT_POLL_SECONDS = 2.0
CLAIM_GRACE_SECONDS = 30


class DispatcherError(RuntimeError):
    pass


class DispatcherBusy(DispatcherError):
    """Another dispatcher holds an unexpired lease."""


class LeaseLost(DispatcherError):
    """This dispatcher no longer holds a lease it may start or keep an agent under."""


LEASE_LOST = "The dispatcher lease was taken over; stopping."


@dataclass
class TurnResult:
    room: str
    agent: str
    outcome: str  # completed | retry | failed | uncertain | stale | skipped
    detail: str = ""


def status(conn: Connection) -> dict:
    """What an operator needs to see: the lease, waiting rooms, open alerts."""
    now_row = conn.execute("SELECT unixepoch()").fetchone()
    assert now_row is not None
    lease = conn.execute(
        "SELECT holder, acquired_at, expires_at FROM dispatcher_leases WHERE name = ?",
        (LEASE_NAME,),
    ).fetchone()
    return {
        "now": now_row[0],
        "lease": None if lease is None else {
            "holder": lease[0], "acquired_at": lease[1], "expires_at": lease[2],
            "live": lease[2] > now_row[0],
        },
        "waiting_rooms": rooms.rooms_with_pending_turns(conn),
        "open_alerts": len(rooms.alerts(conn)),
    }


def default_holder() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def _read_line(path: str) -> str | None:
    try:
        with open(path, encoding="ascii", errors="replace") as fh:
            return fh.read(256).strip() or None
    except OSError:
        return None


def host_identity() -> dict[str, str | None]:
    """Where this dispatcher runs, as far as the platform says (Linux only).

    Stored on each worker record as evidence for whoever reads an alert. It
    is never used to decide that a process may be signalled, and never to
    conclude that one has stopped: a cloned machine id or a shared kernel
    would make either conclusion wrong.
    """
    machine = _read_line("/etc/machine-id")
    try:
        namespace = os.readlink("/proc/self/ns/pid")
    except (OSError, NotImplementedError):
        namespace = None
    return {
        "host_id": hashlib.sha256(machine.encode()).hexdigest() if machine else None,
        "boot_id": _read_line("/proc/sys/kernel/random/boot_id"),
        "pid_namespace": namespace,
    }


def observe_worker(worker: Mapping[str, Any], here: Mapping[str, str | None]) -> dict:
    """What can be seen of a recorded process without touching it.

    Read-only and bounded: at most one small file is read. The result is
    reported to the owner and decides nothing: "not seen" does not show that
    the agent's descendants have stopped, and "seen" is not ownership.
    """
    seen: dict[str, Any] = {}
    for key in rooms.IDENTITY_KEYS:
        recorded, current = worker.get(key), here.get(key)
        seen[f"same_{key.removesuffix('_id')}"] = (
            recorded == current if recorded and current else None)
    pid, start = worker.get("pid"), worker.get("process_start")
    if not isinstance(pid, int) or pid <= 0:
        seen["process"] = "never_recorded"
    elif not (isinstance(start, str) and start.isdigit()) or not all(seen[f"same_{key.removesuffix('_id')}"] for key in rooms.IDENTITY_KEYS):
        seen["process"] = "not_checked"
    else:
        seen["process"] = ("seen_running" if adapters.process_start_time(pid) == start
                           else "not_seen")
    return seen


def cleanup_of(track: adapters.Invocation) -> tuple[str, str, dict[str, Any]]:
    """(cleanup, reason, detail) for an invocation this dispatcher ran itself."""
    if track.stage == "not_started":
        return "complete", "not_started", {}
    if track.stage != "started" or track.pid is None:
        return "unverified", "start_unknown", {
            "limitation": "the dispatcher was interrupted while starting the agent "
                          "and cannot say whether a process exists"}
    if not track.reaped:
        return "unverified", "not_reaped", {
            "limitation": "the agent process was not collected by this dispatcher"}
    reason = "terminated" if track.terminated else "exited"
    if track.contained:
        return "complete", reason, {}
    if track.terminated:
        return "unverified", reason, {
            "limitation": "the agent's process group could not be stopped while "
                          "known to be the agent's; its descendants, and where "
                          "nothing could be signalled the agent itself, may "
                          "still be running"}
    if track.unchecked:
        # Windows: the agent exited by itself and nothing can be said about
        # what it started. Not verified, so not retried automatically.
        return "unverified", reason, {
            "descendants": "not_checked",
            "limitation": "this platform offers no way to check or stop what "
                          "an agent started once the agent has exited; it may "
                          "still be running"}
    return "unverified", reason, {
        "limitation": "the agent exited, but its process group could not be "
                      "checked or stopped while known to be the agent's; what "
                      "it started may still be running"}


def room_workdir(cfg: Config, room_id: int) -> Path:
    path = cfg.data_dir / "rooms" / str(room_id)
    path.mkdir(parents=True, exist_ok=True)
    return path


class Dispatcher:
    def __init__(
        self,
        cfg: Config,
        *,
        holder: str | None = None,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
        base_env: Mapping[str, str] | None = None,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self.cfg = cfg
        self.holder = holder or default_holder()
        self.lease_seconds = lease_seconds
        self.base_env = base_env
        self.log = log or (lambda message: None)
        self.conn: Connection = store.connect(cfg)

    # ------------------------------------------------------------ lease

    def _now(self) -> int:
        row = self.conn.execute("SELECT unixepoch()").fetchone()
        assert row is not None
        return row[0]

    def acquire(self) -> None:
        begin_immediate(self.conn)
        row = self.conn.execute(
            "SELECT holder, expires_at FROM dispatcher_leases WHERE name = ?",
            (LEASE_NAME,),
        ).fetchone()
        now = self._now()
        if row is not None and row[0] != self.holder and row[1] > now:
            self.conn.rollback()
            raise DispatcherBusy(
                f"Another dispatcher ({row[0]}) holds the lease for "
                f"{row[1] - now}s more."
            )
        self.conn.execute(
            """
            INSERT INTO dispatcher_leases (name, holder, expires_at)
            VALUES (?, ?, unixepoch() + ?)
            ON CONFLICT (name) DO UPDATE SET holder = excluded.holder,
                acquired_at = unixepoch(), expires_at = excluded.expires_at
            """,
            (LEASE_NAME, self.holder, self.lease_seconds),
        )
        audit.record(self.conn, "dispatcher.started", "dispatcher", None,
                     detail={"holder": self.holder,
                             "previous": row[0] if row else None})
        self.conn.commit()

    def renew(self, seconds: int | None = None) -> None:
        begin_immediate(self.conn)
        cursor = self.conn.execute(
            "UPDATE dispatcher_leases SET expires_at = unixepoch() + ? "
            "WHERE name = ? AND holder = ?",
            (seconds or self.lease_seconds, LEASE_NAME, self.holder),
        )
        self.conn.commit()
        if cursor.rowcount != 1:
            raise DispatcherError("The dispatcher lease was taken over; stopping.")

    def release(self) -> None:
        begin_immediate(self.conn)
        self.conn.execute(
            "DELETE FROM dispatcher_leases WHERE name = ? AND holder = ?",
            (LEASE_NAME, self.holder),
        )
        audit.record(self.conn, "dispatcher.stopped", "dispatcher", None,
                     detail={"holder": self.holder})
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def _holds_lease(self, *, margin: int = 0) -> bool:
        """Is the lease this dispatcher's, with more than ``margin`` seconds left?"""
        row = self.conn.execute(
            "SELECT holder, expires_at - unixepoch() FROM dispatcher_leases "
            "WHERE name = ?",
            (LEASE_NAME,),
        ).fetchone()
        return row is not None and row[0] == self.holder and row[1] > margin

    # --------------------------------------------------------- recovery

    def recover(self) -> list[TurnResult]:
        """Settle what a previous dispatcher left behind. Sends no signal.

        Each worker is settled in one transaction: its record is ended as
        ``unverified``, its delivery (if still claimed) is marked
        ``uncertain``, and one audit event and one owner alert are written.
        Either all of that is committed or none of it, so an interrupted
        recovery leaves the worker exactly as it found it, and running
        recovery again settles nothing twice.
        """
        results: list[TurnResult] = []
        here = host_identity()
        for worker in rooms.unresolved_workers(self.conn):
            results += self._settle(lambda w=worker: self._recover_worker(w, here))
        # Claims with no unsettled worker record: left by a dispatcher from
        # before worker records existed, or one that died around its claim.
        for delivery in rooms.claimed_deliveries(self.conn):
            results += self._settle(lambda d=delivery: self._recover_claim(d, here))
        return results

    def _settle(self, settle: Callable[[], TurnResult | None]) -> list[TurnResult]:
        begin_immediate(self.conn)
        try:
            # Checked inside the transaction that settles: a dispatcher whose
            # lease expired may have been replaced, and what it finds then is
            # its successor's live work, not something left behind.
            if not self._holds_lease():
                raise LeaseLost(LEASE_LOST)
            result = settle()
        except BaseException:
            self.conn.rollback()
            raise
        self.conn.commit()
        if result is None:
            return []
        self.log(f"recovered {result.room}: {result.agent}'s turn; {result.detail}")
        return [result]

    def _recover_worker(self, listed: dict, here: Mapping[str, str | None]) -> TurnResult | None:
        worker = rooms.get_worker(self.conn, listed["id"])
        if worker is None or worker["state"] == "ended":
            return None  # settled since it was listed
        seen = observe_worker(worker, here)
        rooms.end_worker(self.conn, worker, cleanup="unverified",
                         reason="dispatcher_gone", detail={"observed": seen})
        worker = rooms.get_worker(self.conn, worker["id"])
        assert worker is not None
        delivery = rooms.delivery_context(self.conn, worker["delivery_id"])
        error = (
            (f"agent process (recorded as {worker['pid']})" if worker["pid"]
             else "an agent process")
            + " may still be running: the dispatcher stopped mid-turn and "
              "nothing was signalled."
        )
        return self._report_recovery(delivery, worker, error, seen)

    def _recover_claim(self, listed: dict,
                       here: Mapping[str, str | None]) -> TurnResult | None:
        delivery = rooms.delivery_context(self.conn, listed["id"])
        current = delivery["state"] == "claimed" and delivery["fence"] == listed["fence"]
        worker = rooms.get_worker_for_claim(self.conn, listed["id"], listed["fence"])
        if worker is not None and worker["state"] != "ended":
            return self._recover_worker(worker, here)  # opened since the first pass
        if not current and worker is not None:
            return None  # settled, with its worker, since it was listed
        seen: dict[str, Any] = {"process": "never_recorded"}
        if delivery["legacy_worker_pgid"] is not None:
            # Reported so a person can look; never used.
            seen["legacy_worker_pgid"] = delivery["legacy_worker_pgid"]
        if current and worker is None:
            worker = rooms.open_worker(
                self.conn, listed["id"], listed["fence"],
                launched_by=listed["claimed_by"] or "unknown", origin="recovery")
            rooms.end_worker(self.conn, worker, cleanup="unverified",
                             reason="no_invocation_record", detail={"observed": seen})
            worker = rooms.get_worker(self.conn, worker["id"])
        if worker is not None and worker["cleanup"] == "complete":
            error = ("dispatcher stopped before recording this turn's outcome; "
                     "its agent process had been stopped.")
        else:
            error = ("an agent process may still be running: the dispatcher "
                     "stopped while this turn was claimed and left no record of "
                     "one; nothing was signalled.")
        return self._report_recovery(delivery, worker, error, seen,
                                     listed_fence=listed["fence"])

    def _report_recovery(self, delivery: dict, worker: dict | None, error: str,
                         seen: dict[str, Any], *,
                         listed_fence: int | None = None) -> TurnResult:
        fence = worker["fence"] if worker is not None else listed_fence
        cleanup = worker["cleanup"] if worker is not None else "unverified"
        current = delivery["state"] == "claimed" and delivery["fence"] == fence
        detail = {
            "room": delivery["room"], "delivery_id": delivery["id"],
            "delivery_state": delivery["state"], "fence": fence,
            "worker": worker["id"] if worker is not None else None,
            "invocation": worker["invocation"] if worker is not None else None,
            "origin": worker["origin"] if worker is not None else None,
            "launched_by": worker["launched_by"] if worker is not None else None,
            "pid": worker["pid"] if worker is not None else None,
            "cleanup": cleanup, "observed": seen, "signalled": False,
        }
        if current:
            assert fence is not None
            rooms.fail(self.conn, delivery["id"], fence, error, uncertain=True)
            outcome = "uncertain"
        else:
            # Cancelled or settled since: nothing to mark, but the process is
            # not accounted for, and the owner must hear of it.
            audit.record(self.conn, "room.stale_result", "room", delivery["room_id"],
                         agent=delivery["agent"],
                         detail={"room": delivery["room"], "delivery_id": delivery["id"],
                                 "after": "recovery", "error": error})
            if cleanup != "complete":
                rooms.recovery_alert(self.conn, delivery["room"], {
                    "delivery": delivery["id"], "agent": delivery["agent"],
                    "error": error, "cleanup": cleanup,
                    "worker": detail["worker"], "delivery_state": delivery["state"]})
            outcome = "stale"
        audit.record(self.conn, "room.worker_recovered", "room", delivery["room_id"],
                     agent=delivery["agent"], detail=detail)
        return TurnResult(delivery["room"], delivery["agent"], outcome,
                          f"recovered after dispatcher restart; cleanup {cleanup}")

    # ------------------------------------------------------------- turns

    @staticmethod
    def _require_containment() -> None:
        """Start no agent that could not be stopped safely afterwards."""
        problem = adapters.containment_problem()
        if problem is not None:
            raise DispatcherError(f"Refusing to start agents: {problem}.")

    def step(self, room_name: str | None = None) -> TurnResult | None:
        """Run at most one turn. Returns None when no room is waiting."""
        candidates = [room_name] if room_name else rooms.rooms_with_pending_turns(self.conn)
        for name in candidates:
            result = self._turn(name)
            if result is not None:
                return result
        return None

    def _turn(self, name: str) -> TurnResult | None:
        # 1. CLAIM
        self._require_containment()
        room = rooms.get_room(self.conn, name)
        live = rooms.live_delivery(self.conn, room["id"])
        if live is None or live["state"] != "pending":
            return None
        seat = rooms.participant(self.conn, live["participant_id"])
        if seat["adapter_profile"] == rooms.MANUAL_PROFILE:
            return None  # a manual seat answers for itself; never the dispatcher's turn
        try:
            profile = adapters.load_profile(self.cfg, seat["adapter_profile"])
        except adapters.ProfileError as exc:
            profile = None
            profile_error = str(exc)
        else:
            profile_error = ""
        timeout = profile.timeout_seconds if profile else 1
        self.renew(max(self.lease_seconds, timeout + CLAIM_GRACE_SECONDS))
        claimed = rooms.claim(self.conn, name, claimed_by=self.holder,
                              lease_seconds=timeout + CLAIM_GRACE_SECONDS)
        if claimed is None:
            self.conn.commit()  # e.g. the room closed on its deadline
            return TurnResult(name, seat["agent"], "skipped", "room no longer runnable")
        delivery_id, fence = claimed["id"], claimed["fence"]
        try:
            # In the claim's own transaction: a claim, and the record of the
            # agent about to be started for it, exist only under the lease.
            if not self._holds_lease():
                raise LeaseLost(LEASE_LOST)
            if profile is None:
                # No process will be started, so there is no worker record.
                return self._failed(room, seat, delivery_id, fence, profile_error)
            worker = rooms.open_worker(self.conn, delivery_id, fence,
                                       launched_by=self.holder,
                                       identity=host_identity())
            prompt = rooms.render_prompt(self.conn, delivery_id)
        except BaseException:
            self.conn.rollback()
            raise
        self.conn.commit()

        # 2. INVOKE (no transaction open)
        track = adapters.Invocation()

        def before_start() -> None:
            # The lease must outlast the agent's whole timeout: an agent is
            # never started by a dispatcher another may be about to replace.
            if not self._holds_lease(margin=profile.timeout_seconds):
                raise LeaseLost(LEASE_LOST)

        def started(pid: int) -> None:
            begin_immediate(self.conn)
            try:
                if not self._holds_lease():
                    raise LeaseLost(LEASE_LOST)
                rooms.start_worker(self.conn, worker, pid=pid,
                                   process_start=adapters.process_start_time(pid))
            except BaseException:
                self.conn.rollback()
                raise
            self.conn.commit()

        def end() -> str | None:
            """Close the worker record; call inside the settling transaction.

            Returns the cleanup recorded; or "unchecked" for one recorded as
            unverified only because this platform can never check an exit
            (a failed turn is still not retried, but there is nothing to
            alert the owner to on every turn); or None if the record had
            already been closed (by a successor's recovery, which has
            reported it).
            """
            cleanup, reason, detail = cleanup_of(track)
            closed = rooms.end_worker(self.conn, worker, cleanup=cleanup,
                                      reason=reason, detail=detail)
            if not closed:
                return None
            return "unchecked" if track.unchecked else cleanup

        self.log(f"{name}: {seat['agent']} ({profile.name}) turn starting")
        try:
            result = adapters.run(
                profile, prompt, workdir=room_workdir(self.cfg, room["id"]),
                session=seat["native_session"], before_start=before_start,
                on_start=started, base_env=self.base_env, invocation=track,
            )
        except adapters.AdapterTimeout as exc:
            try:
                end()
                rooms.fail(self.conn, delivery_id, fence, str(exc), uncertain=True)
            except rooms.StaleResult as stale:
                # The delivery was cancelled (e.g. the room closed) while the
                # agent ran: record why the timeout was dropped, then carry
                # on with the next room.
                self._record_stale(room, seat, delivery_id, stale, after="timeout",
                                   end=end, timeout_seconds=profile.timeout_seconds)
                self.log(f"{name}: {seat['agent']} timed out after its delivery "
                         "was cancelled; result discarded")
                return TurnResult(name, seat["agent"], "stale", str(stale))
            self.conn.commit()
            self.log(f"{name}: {seat['agent']} timed out; turn uncertain, owner alerted")
            return TurnResult(name, seat["agent"], "uncertain", str(exc))
        except adapters.SessionLost as exc:
            rooms.reset_session(self.conn, seat["id"])
            return self._failed(room, seat, delivery_id, fence, str(exc), end=end)
        except adapters.AdapterError as exc:
            return self._failed(room, seat, delivery_id, fence, str(exc), end=end)
        except LeaseLost as exc:
            # Another dispatcher has, or may take, the lease. Whatever this
            # one started has been stopped by the adapter; settle its own
            # claim if it is still current, then stop.
            started_one = track.stage != "not_started"
            error = ("dispatcher lost its lease "
                     + ("as the agent was started; the agent was stopped at once."
                        if started_one else
                        "before starting the agent; no process was started."))
            try:
                end()
                rooms.fail(self.conn, delivery_id, fence, error, uncertain=True)
            except rooms.StaleResult as stale:
                self._record_stale(room, seat, delivery_id, stale, after="lease_lost",
                                   end=end)
            else:
                self.conn.commit()
            self.log(f"{name}: {error}")
            raise DispatcherError(str(exc)) from None
        except BaseException as exc:
            # Interrupted mid-turn (a second stop signal, Ctrl-C): the adapter
            # has stopped the agent, which may already have had effects.
            try:
                end()
                rooms.fail(self.conn, delivery_id, fence,
                           f"dispatcher interrupted ({type(exc).__name__}); "
                           "agent stopped mid-turn", uncertain=True)
            except rooms.StaleResult as stale:
                # The room closed first: nothing to mark, and the interrupt
                # must still reach the caller as itself.
                self._record_stale(room, seat, delivery_id, stale, after="interrupt",
                                   end=end)
                self.log(f"{name}: interrupted; {seat['agent']}'s delivery was "
                         "already cancelled")
                raise exc from None
            self.conn.commit()
            self.log(f"{name}: interrupted; {seat['agent']}'s turn marked uncertain")
            raise

        # 3. FINALIZE
        try:
            cleanup = end()
            done = rooms.complete(self.conn, delivery_id, fence, result.text,
                                  native_session=result.native_session)
            if cleanup == "unverified":
                # The reply stands, but what the agent started may still be
                # running beside whatever is started next: the owner hears.
                rooms.recovery_alert(self.conn, name, {
                    "delivery": delivery_id, "agent": seat["agent"],
                    "error": "the agent replied and exited, but its process "
                             "group could not be checked or stopped safely; "
                             "what it started may still be running.",
                    "cleanup": cleanup, "worker": worker["id"],
                    "delivery_state": "completed"})
        except rooms.StaleResult as exc:
            self._record_stale(room, seat, delivery_id, exc, after="reply", end=end)
            return TurnResult(name, seat["agent"], "stale", str(exc))
        self.conn.commit()
        self.log(f"{name}: turn {done['turn']} by {seat['agent']} [{done['status']}]"
                 + (f" -> room {done['outcome']}" if done["outcome"] else ""))
        return TurnResult(name, seat["agent"], "completed",
                          done["outcome"] or done["status"])

    def _record_stale(self, room: dict, seat: dict, delivery_id: int,
                      stale: rooms.StaleResult, *, after: str,
                      end: Callable[[], str | None] | None = None,
                      **detail: object) -> None:
        """Audit a result dropped because its delivery was already cancelled.

        The worker record is still closed, in the same transaction; and if
        its cleanup is unverified the owner is alerted, because a cancelled
        delivery does not make a running process any less running.
        """
        self.conn.rollback()
        begin_immediate(self.conn)
        try:
            cleanup = end() if end is not None else None
            record = {"room": room["name"], "delivery_id": delivery_id,
                      "after": after, **detail, "error": str(stale)}
            if cleanup == "unverified":
                record["cleanup"] = cleanup
                rooms.recovery_alert(self.conn, room["name"], {
                    "delivery": delivery_id, "agent": seat["agent"],
                    "error": "the agent process started for a delivery that was "
                             "since cancelled was not shown to be stopped and may "
                             "still be running.",
                    "cleanup": cleanup})
            audit.record(self.conn, "room.stale_result", "room", room["id"],
                         agent=seat["agent"], detail=record)
        except BaseException:
            self.conn.rollback()
            raise
        self.conn.commit()

    def _failed(self, room: dict, seat: dict, delivery_id: int, fence: int,
                error: str, *,
                end: Callable[[], str | None] | None = None) -> TurnResult:
        name = room["name"]
        try:
            if end is not None:
                end()
            state = rooms.fail(self.conn, delivery_id, fence, error)["state"]
        except rooms.StaleResult as exc:
            self._record_stale(room, seat, delivery_id, exc, after="failure",
                               end=end, failure=error[:500])
            self.log(f"{name}: {seat['agent']} failed after its delivery was "
                     "cancelled; result discarded")
            return TurnResult(name, seat["agent"], "stale", str(exc))
        self.conn.commit()
        outcome = {"pending": "retry", "uncertain": "uncertain"}.get(state, "failed")
        self.log(f"{name}: {seat['agent']} turn failed ({outcome}): {error[:200]}")
        return TurnResult(name, seat["agent"], outcome, error)

    # -------------------------------------------------------------- loop

    def run(
        self,
        *,
        once: bool = False,
        room_name: str | None = None,
        poll_seconds: float = DEFAULT_POLL_SECONDS,
        should_stop: Callable[[], bool] | None = None,
    ) -> list[TurnResult]:
        """Acquire the lease, recover, then run turns.

        ``once``: stop when no room has a pending turn (drain and exit).
        Otherwise poll until ``should_stop`` returns true or the process is
        interrupted. The lease is released on the way out.
        """
        stop = should_stop or (lambda: False)
        self._require_containment()
        self.acquire()
        results: list[TurnResult] = []
        try:
            results += self.recover()
            while not stop():
                result = self.step(room_name)
                if result is not None:
                    results.append(result)
                    continue
                if once:
                    break
                self.renew()
                time.sleep(poll_seconds)
        finally:
            try:
                self.release()
            finally:
                self.close()
        return results
