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

- timeout            the adapter has killed the whole process group; the turn
                     becomes `uncertain` and an owner alert is raised. It is
                     never retried automatically.
- session lost       the native session is forgotten and the turn is retried
                     with a fresh briefing (counts as an attempt).
- other failure      retried until the room's max_attempts, then the room fails.

Only one dispatcher runs at a time (`dispatcher_leases`). On start it recovers
the previous holder's claimed deliveries: it kills any recorded process group
that can still be its own, then marks those turns `uncertain`.
"""

from __future__ import annotations

import os
import socket
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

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

    # --------------------------------------------------------- recovery

    def recover(self) -> list[TurnResult]:
        """Settle turns a previous dispatcher left claimed: kill, then mark uncertain."""
        results = []
        booted = adapters.boot_time()
        for delivery in rooms.claimed_deliveries(self.conn):
            claimed_at = self.conn.execute(
                "SELECT updated_at FROM room_deliveries WHERE id = ?", (delivery["id"],)
            ).fetchone()
            pgid = delivery["worker_pgid"]
            killed = False
            # A process group recorded before the last boot cannot be ours any
            # more, and its number may now belong to an unrelated program.
            same_boot = booted is None or (claimed_at and claimed_at[0] >= booted)
            if pgid and same_boot:
                killed = adapters.kill_process_group(pgid)
            rooms.fail(
                self.conn, delivery["id"], delivery["fence"],
                "dispatcher stopped while this turn was running"
                + (f"; process group {pgid} killed" if killed else ""),
                uncertain=True,
            )
            self.conn.commit()
            results.append(TurnResult(delivery["room"], delivery["agent"], "uncertain",
                                      "recovered after dispatcher restart"))
            self.log(f"recovered {delivery['room']}: {delivery['agent']}'s turn "
                     "marked uncertain")
        return results

    # ------------------------------------------------------------- turns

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
        prompt = rooms.render_prompt(self.conn, claimed["id"])
        self.conn.commit()
        delivery_id, fence = claimed["id"], claimed["fence"]

        if profile is None:
            return self._failed(room, seat, delivery_id, fence, profile_error)

        # 2. INVOKE (no transaction open)
        def started(pgid: int) -> None:
            rooms.record_worker(self.conn, delivery_id, fence, pgid)
            self.conn.commit()

        self.log(f"{name}: {seat['agent']} ({profile.name}) turn starting")
        try:
            result = adapters.run(
                profile, prompt, workdir=room_workdir(self.cfg, room["id"]),
                session=seat["native_session"], on_start=started,
                base_env=self.base_env,
            )
        except adapters.AdapterTimeout as exc:
            try:
                rooms.fail(self.conn, delivery_id, fence, str(exc), uncertain=True)
            except rooms.StaleResult as stale:
                # The delivery was cancelled (e.g. the room closed) while the
                # agent ran: no owner alert, but record why the timeout was
                # dropped, then carry on with the next room.
                self._record_stale(room, seat, delivery_id, stale, after="timeout",
                                   timeout_seconds=profile.timeout_seconds)
                self.log(f"{name}: {seat['agent']} timed out after its delivery "
                         "was cancelled; result discarded")
                return TurnResult(name, seat["agent"], "stale", str(stale))
            self.conn.commit()
            self.log(f"{name}: {seat['agent']} timed out; turn uncertain, owner alerted")
            return TurnResult(name, seat["agent"], "uncertain", str(exc))
        except adapters.SessionLost as exc:
            rooms.reset_session(self.conn, seat["id"])
            return self._failed(room, seat, delivery_id, fence, str(exc))
        except adapters.AdapterError as exc:
            return self._failed(room, seat, delivery_id, fence, str(exc))
        except BaseException as exc:
            # Interrupted mid-turn (a second stop signal, Ctrl-C): the adapter
            # has killed the agent, which may already have had effects.
            try:
                rooms.fail(self.conn, delivery_id, fence,
                           f"dispatcher interrupted ({type(exc).__name__}); "
                           "agent stopped mid-turn", uncertain=True)
            except rooms.StaleResult as stale:
                # The room closed first: nothing to mark, and the interrupt
                # must still reach the caller as itself.
                self._record_stale(room, seat, delivery_id, stale, after="interrupt")
                self.log(f"{name}: interrupted; {seat['agent']}'s delivery was "
                         "already cancelled")
                raise exc from None
            self.conn.commit()
            self.log(f"{name}: interrupted; {seat['agent']}'s turn marked uncertain")
            raise

        # 3. FINALIZE
        try:
            done = rooms.complete(self.conn, delivery_id, fence, result.text,
                                  native_session=result.native_session)
        except rooms.StaleResult as exc:
            self.conn.rollback()
            audit.record(self.conn, "room.stale_result", "room", room["id"],
                         agent=seat["agent"], detail={"room": name, "error": str(exc)})
            self.conn.commit()
            return TurnResult(name, seat["agent"], "stale", str(exc))
        self.conn.commit()
        self.log(f"{name}: turn {done['turn']} by {seat['agent']} [{done['status']}]"
                 + (f" -> room {done['outcome']}" if done["outcome"] else ""))
        return TurnResult(name, seat["agent"], "completed",
                          done["outcome"] or done["status"])

    def _record_stale(self, room: dict, seat: dict, delivery_id: int,
                      stale: rooms.StaleResult, *, after: str, **detail: object) -> None:
        """Audit a failure dropped because its delivery was already cancelled."""
        self.conn.rollback()
        audit.record(self.conn, "room.stale_result", "room", room["id"],
                     agent=seat["agent"],
                     detail={"room": room["name"], "delivery_id": delivery_id,
                             "after": after, **detail, "error": str(stale)})
        self.conn.commit()

    def _failed(self, room: dict, seat: dict, delivery_id: int, fence: int,
                error: str) -> TurnResult:
        name = room["name"]
        try:
            state = rooms.fail(self.conn, delivery_id, fence, error)["state"]
        except rooms.StaleResult as exc:
            self._record_stale(room, seat, delivery_id, exc, after="failure",
                               failure=error[:500])
            self.log(f"{name}: {seat['agent']} failed after its delivery was "
                     "cancelled; result discarded")
            return TurnResult(name, seat["agent"], "stale", str(exc))
        self.conn.commit()
        outcome = "retry" if state == "pending" else "failed"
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
