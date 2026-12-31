"""Mutation testing for the ticket 1 safety guards: each mutant removes or
weakens one guard; the regression tests must fail (the mutant is 'killed')."""
import subprocess, sys, pathlib, time
ROOT = pathlib.Path("/home/user/workspace/QuorumGit")
PY = "/tmp/qg-venv/bin/python"
A, C, D, R, M = ("src/quorumgit/adapters.py", "src/quorumgit/capabilities.py",
                 "src/quorumgit/dispatcher.py", "src/quorumgit/rooms.py",
                 "src/quorumgit/migrations/015_room_workers.sql")
T = "tests/test_recovery_hardening.py tests/test_process_cleanup.py tests/test_adapters.py tests/test_dispatcher.py"
MUTANTS = [
 # --- recovery never signals
 ("recovery signals the recorded pid", D,
  '        seen = observe_worker(worker, here)\n',
  '        seen = observe_worker(worker, here)\n        if worker["pid"]:\n            try:\n                os.kill(worker["pid"], 15)\n            except OSError:\n                pass\n'),
 ("recovery signals the legacy stored number", D,
  '        if delivery["legacy_worker_pgid"] is not None:\n',
  '        if delivery["legacy_worker_pgid"] is not None:\n            try:\n                os.kill(delivery["legacy_worker_pgid"], 15)\n            except OSError:\n                pass\n'),
 ("recovery classifies a gone dispatcher's worker as complete", D,
  'rooms.end_worker(self.conn, worker, cleanup="unverified",\n                         reason="dispatcher_gone"',
  'rooms.end_worker(self.conn, worker, cleanup="complete",\n                         reason="dispatcher_gone"'),
 ("recovery classifies a legacy claim as complete", D,
  'rooms.end_worker(self.conn, worker, cleanup="unverified",\n                             reason="no_invocation_record"',
  'rooms.end_worker(self.conn, worker, cleanup="complete",\n                             reason="no_invocation_record"'),
 ("recovery ignores workers of cancelled deliveries (only claimed ones)", R,
  "FROM room_workers w WHERE w.state <> 'ended' \"\n        \"ORDER BY w.id\"",
  "FROM room_workers w JOIN room_deliveries d ON d.id = w.delivery_id AND d.state = 'claimed' WHERE w.state <> 'ended' \"\n        \"ORDER BY w.id\""),
 ("recovery raises no alert for an unaccounted process on a stale delivery", D,
  '            if cleanup != "complete":\n                rooms.recovery_alert(self.conn, delivery["room"], {',
  '            if False:\n                rooms.recovery_alert(self.conn, delivery["room"], {'),
 ("recovery does not roll back a half-settled worker", D,
  '        try:\n            result = settle()\n        except BaseException:\n            self.conn.rollback()\n            raise\n',
  '        result = settle()\n'),
 ("recovery re-settles a worker that was already ended", D,
  '        if worker is None or worker["state"] == "ended":\n            return None  # settled since it was listed\n',
  '        if worker is None:\n            return None\n'),
 ("recovery aborts on a claim settled since it was listed", D,
  '        if not current and worker is not None:\n            return None  # settled, with its worker, since it was listed\n',
  '        if not current and worker is not None:\n            rooms.fail(self.conn, listed["id"], listed["fence"], "x", uncertain=True)\n'),
 ("recovery skips claims without a worker record", D,
  '        for delivery in rooms.claimed_deliveries(self.conn):\n            results += self._settle(lambda d=delivery: self._recover_claim(d, here))\n',
  ''),
 ("a claim with an unsettled worker is settled as if it had none", D,
  '        if worker is not None and worker["state"] != "ended":\n            return self._recover_worker(worker, here)  # opened since the first pass\n',
  ''),
 # --- identity isolation
 ("claim keeps the previous claim's stored number", R,
  "            worker_pgid = NULL\n", "            worker_pgid = worker_pgid\n"),
 ("worker updates accept any invocation marker", R,
  'if row is None or row[3] != worker.get("invocation"):', 'if row is None:'),
 ("open_worker does not require a current claim", R,
  '    begin_immediate(conn)\n    _require_current_claim(conn, delivery_id, fence)\n    identity = identity or {}\n',
  '    begin_immediate(conn)\n    identity = identity or {}\n'),
 ("a process can be recorded twice", R,
  '    if current["state"] != "launching":\n        raise RoomError(',
  '    if False:\n        raise RoomError('),
 ("ending a worker twice overwrites the first settlement", R,
  '    if current["state"] == "ended":\n        return False\n',
  '    if current["state"] == "ended":\n        conn.execute("UPDATE room_workers SET acknowledged_at = NULL WHERE id = ?", (current["id"],))\n        return True\n'),
 # --- no automatic retry / acknowledgement
 ("fail() retries an invocation whose cleanup is unverified", R,
  '    unverified = worker is not None and worker["cleanup"] != "complete"\n',
  '    unverified = False\n'),
 ("fail() treats an unsettled worker as verified", R,
  '    unverified = worker is not None and worker["cleanup"] != "complete"\n',
  '    unverified = worker is not None and worker["cleanup"] == "unverified"\n'),
 ("requeue needs no acknowledgement", R,
  '        if not acknowledge_unverified_cleanup:\n            raise RoomError(',
  '        if False:\n            raise RoomError('),
 ("requeue does not record the acknowledgement", R,
  '        for worker_id in pending:\n            conn.execute(', '        for worker_id in []:\n            conn.execute('),
 ("requeue allowed while a worker record is unsettled", R,
  '    if unsettled:\n        raise RoomError(', '    if False:\n        raise RoomError('),
 ("requeue ignores unverified workers already... treats acknowledged as pending forever", R,
  'if w["cleanup"] == "unverified" and w["acknowledged_at"] is None]', 'if w["cleanup"] == "unverified" and False]'),
 # --- lease fencing
 ("no lease check in the claim transaction", D,
  '            if not self._holds_lease():\n                raise LeaseLost(LEASE_LOST)\n            if profile is None:',
  '            if profile is None:'),
 ("no lease check before starting the agent", D,
  '            if not self._holds_lease(margin=profile.timeout_seconds):\n                raise LeaseLost(LEASE_LOST)\n',
  '            pass\n'),
 ("lease check before start has no margin", D,
  'self._holds_lease(margin=profile.timeout_seconds)', 'self._holds_lease()'),
 ("no lease check when recording the started agent", D,
  '                if not self._holds_lease():\n                    raise LeaseLost(LEASE_LOST)\n                rooms.start_worker',
  '                rooms.start_worker'),
 ("lease check ignores who holds it", D,
  'return row is not None and row[0] == self.holder and row[1] > margin', 'return row is not None and row[1] > margin'),
 ("lease check ignores expiry", D,
  'return row is not None and row[0] == self.holder and row[1] > margin', 'return row is not None and row[0] == self.holder'),
 ("before_start is not called by run()", A,
  '        if before_start is not None:\n            before_start()\n', ''),
 # --- cleanup classification
 ("an uncontained kill is recorded as complete", D,
  '    if track.contained:\n        return "complete", "terminated", {}\n', '    if True:\n        return "complete", "terminated", {}\n'),
 ("an unreaped process is recorded as complete", D,
  '    if not track.reaped:\n        return "unverified", "not_reaped", {', '    if False:\n        return "unverified", "not_reaped", {'),
 ("an unknown start is recorded as not started", D,
  '    if track.stage != "started" or track.pid is None:\n        return "unverified", "start_unknown", {',
  '    if track.stage != "started" or track.pid is None:\n        return "complete", "not_started", {}\n    if False:\n        return "unverified", "start_unknown", {'),
 ("no alert for an unverified cleanup on a cancelled delivery", D,
  '            if cleanup == "unverified":\n                record["cleanup"] = cleanup\n                rooms.recovery_alert(',
  '            if cleanup == "unverified":\n                record["cleanup"] = cleanup\n            if False:\n                rooms.recovery_alert('),
 ("the worker record is not closed when a result is stale", D,
  '            cleanup = end() if end is not None else None\n', '            cleanup = None\n'),
 ("a late report overrides a successor's settlement in alerts", D,
  '            return cleanup if closed else None\n', '            return cleanup\n'),
 # --- F6: kill_group
 ("kill_group signals a process it has already reaped", A,
  '    if proc.returncode is not None:\n        return False\n    # sys.platform', '    # sys.platform'),
 ("kill_group reaps before the final SIGKILL (the baseline defect)", A,
  '    while time.monotonic() < deadline and not _exited_unreaped(proc):\n        time.sleep(0.05)\n',
  '    try:\n        proc.wait(timeout=KILL_GRACE_SECONDS)\n    except subprocess.TimeoutExpired:\n        pass\n'),
 ("kill_group skips the final SIGKILL", A,
  '    try:\n        os.killpg(proc.pid, signal.SIGKILL)\n    except (ProcessLookupError, PermissionError):\n        pass\n    proc.wait()\n    return True\n',
  '    proc.wait()\n    return True\n'),
 ("kill_group reports containment it did not achieve (reaped)", A,
  '    if proc.returncode is not None:\n        return False\n    # sys.platform', '    if proc.returncode is not None:\n        return True\n    # sys.platform'),
 ("wait_unreaped collects the process", A,
  '    if sys.platform != "win32" and getattr(os, "waitid", None) is not None:\n        deadline', '    if False:\n        deadline'),
 ("version probe signals a reaped process's number", C,
  'if sys.platform != "win32" and proc.returncode is None:', 'if sys.platform != "win32":'),
 ("the agent's timeout restarts after on_start", A,
  'remaining = profile.timeout_seconds - (time.monotonic() - started)', 'remaining = profile.timeout_seconds'),
 ("a timeout is reported as contained whatever kill_group said", A,
  '        except subprocess.TimeoutExpired:\n            track.terminated = True\n            track.contained = kill_group(proc)',
  '        except subprocess.TimeoutExpired:\n            track.terminated = True\n            kill_group(proc)\n            track.contained = True'),
 ("an interrupted run is not marked terminated", A,
  '            # running orphaned. Stop it before letting the interruption through.\n            track.terminated = True\n',
  '            # running orphaned. Stop it before letting the interruption through.\n'),
 # --- schema guards (migration 015)
 ("schema: a worker can be opened for a claim that is not current", M,
  "WHEN NEW.state <> 'launching'\n  OR NOT EXISTS (\n        SELECT 1 FROM room_deliveries d\n        WHERE d.id = NEW.delivery_id AND d.state = 'claimed' AND d.fence = NEW.fence\n     )",
  "WHEN NEW.state <> 'launching'"),
 ("schema: a worker can be opened already running", M,
  "WHEN NEW.state <> 'launching'\n  OR NOT EXISTS (", "WHEN NOT EXISTS ("),
 ("schema: a recorded pid can be changed", M,
  "          NEW.pid IS NOT OLD.pid\n       OR NEW.process_start IS NOT OLD.process_start\n       OR NEW.started_at IS NOT OLD.started_at))\n  OR (OLD.state = 'launching'",
  "          NEW.process_start IS NOT OLD.process_start\n       OR NEW.started_at IS NOT OLD.started_at))\n  OR (OLD.state = 'launching'"),
 ("schema: a recorded process start can be changed", M,
  "       OR NEW.process_start IS NOT OLD.process_start\n       OR NEW.started_at IS NOT OLD.started_at))\n  OR (OLD.state = 'launching'",
  "       OR NEW.started_at IS NOT OLD.started_at))\n  OR (OLD.state = 'launching'"),
 ("schema: the invocation marker can be changed", M, "  OR NEW.invocation IS NOT OLD.invocation\n", ""),
 ("schema: the fence can be changed", M, "  OR NEW.fence IS NOT OLD.fence\n", ""),
 ("schema: the host identity can be changed", M, "  OR NEW.host_id IS NOT OLD.host_id\n", ""),
 ("schema: the boot identity can be changed", M, "  OR NEW.boot_id IS NOT OLD.boot_id\n", ""),
 ("schema: the pid namespace can be changed", M, "  OR NEW.pid_namespace IS NOT OLD.pid_namespace\n", ""),
 ("schema: launched_by can be changed", M, "  OR NEW.launched_by IS NOT OLD.launched_by\n", ""),
 ("schema: an ended worker's cleanup can be upgraded", M,
  "       NEW.cleanup IS NOT OLD.cleanup\n    OR NEW.end_reason IS NOT OLD.end_reason\n", "       NEW.end_reason IS NOT OLD.end_reason\n"),
 ("schema: an ended worker can be reopened", M,
  "    OR (OLD.state = 'running'   AND NEW.state = 'ended')", "    OR (OLD.state = 'running'   AND NEW.state = 'ended')\n    OR OLD.state = 'ended'"),
 ("schema: an ended worker's reason can be rewritten", M, "    OR NEW.end_reason IS NOT OLD.end_reason\n", ""),
 ("schema: an ended worker's detail can be rewritten", M, "    OR NEW.detail IS NOT OLD.detail\n", ""),
 ("schema: an acknowledgement can be repeated", M, "    OR OLD.acknowledged_at IS NOT NULL\n", ""),
 ("schema: a running worker can go back to launching", M,
  "       (OLD.state = 'launching' AND NEW.state IN ('running', 'ended'))\n    OR (OLD.state = 'running'   AND NEW.state = 'ended')",
  "       (OLD.state = 'launching' AND NEW.state IN ('running', 'ended'))\n    OR (OLD.state = 'running'   AND NEW.state IN ('ended', 'launching'))"),
 ("schema: worker rows can be deleted", M,
  "BEFORE DELETE ON room_workers\nBEGIN\n    SELECT RAISE(ABORT, 'room_workers rows are never deleted');",
  "BEFORE DELETE ON room_workers\nWHEN 0\nBEGIN\n    SELECT RAISE(ABORT, 'room_workers rows are never deleted');"),
 ("schema: a complete cleanup can be acknowledged", M,
  "    CHECK (acknowledged_at IS NULL OR cleanup = 'unverified')\n", "    CHECK (acknowledged_at IS NULL OR cleanup IS NOT NULL)\n"),
 ("schema: two worker records for one claim", M, "    UNIQUE (delivery_id, fence),\n", ""),
]
only = sys.argv[1:]
killed = survived = 0
for i, (name, path, old, new) in enumerate(MUTANTS, 1):
    if only and str(i) not in only:
        continue
    f = ROOT / path
    src = f.read_text()
    if src.count(old) != 1:
        print(f"{i:02d} SETUP-ERROR ({src.count(old)} matches): {name}"); survived += 1; continue
    f.write_text(src.replace(old, new))
    try:
        t0 = time.time()
        r = subprocess.run(f"{PY} -m pytest {T} -x -q -p no:cacheprovider --tb=line 2>&1 | tail -4",
                           shell=True, cwd=ROOT, capture_output=True, text=True, timeout=900)
        out = r.stdout
        failed = [l for l in out.splitlines() if l.startswith(("FAILED", "ERROR"))]
        if failed or " failed" in out or " error" in out:
            killed += 1
            print(f"{i:02d} KILLED   {name}\n       by {failed[0].split('::')[-1][:110] if failed else out.strip().splitlines()[-1][:110]}  ({time.time()-t0:.0f}s)")
        else:
            survived += 1
            print(f"{i:02d} SURVIVED {name}\n       {out.strip().splitlines()[-1][:120]}")
    finally:
        f.write_text(src)
    sys.stdout.flush()
print(f"\n{killed} killed, {survived} survived, of {killed+survived}")
