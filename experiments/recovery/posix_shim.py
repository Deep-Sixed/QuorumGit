"""Feasibility prototype of a per-invocation supervisor (POSIX). Experiment code only.

usage: posix_shim.py <lifeline_fd> <deadline_epoch> <report_path> <probe> -- cmd...
probe: how to notice the leader exited WITHOUT reaping it: waitid | ctypes | killpg | none
The leader is never reaped before the final group signal has been sent.
"""
import ctypes, os, select, signal, sys, time

lifeline, deadline, report, probe = int(sys.argv[1]), float(sys.argv[2]), sys.argv[3], sys.argv[4]
cmd = sys.argv[sys.argv.index("--") + 1:]
GRACE = 2.0
child = os.fork()
if child == 0:
    os.setpgid(0, 0)
    os.close(lifeline)
    os.execvp(cmd[0], cmd)
try:
    os.setpgid(child, child)          # also from the parent: closes the race with exec
except OSError:
    pass


def exited_unreaped() -> bool:
    """True once the leader has exited; it stays a zombie (PID pinned) until we reap."""
    if probe == "waitid":
        return os.waitid(os.P_PID, child, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None
    if probe == "ctypes":
        libc = ctypes.CDLL(None, use_errno=True)
        buf = ctypes.create_string_buffer(256)
        flags = os.WEXITED | os.WNOHANG | getattr(os, "WNOWAIT", 0x20 if sys.platform == "darwin" else 0x01000000)
        rc = libc.waitid(1, child, buf, flags)                     # P_PID == 1 on Linux and macOS
        off = 12 if sys.platform == "darwin" else 16                # si_pid offset in siginfo_t
        si_pid = int.from_bytes(buf.raw[off:off + 4], sys.byteorder, signed=True)
        return rc == 0 and si_pid == child
    if probe == "killpg":
        try:
            os.killpg(child, 0)
        except (PermissionError, ProcessLookupError):
            return True                # nothing left in the group that can run
        return False
    return False


def finish(reason: str) -> None:
    sent = []
    try:
        os.killpg(child, signal.SIGTERM); sent.append("TERM")
    except (ProcessLookupError, PermissionError) as exc:
        sent.append(f"TERM:{type(exc).__name__}")
    end = time.time() + GRACE
    while time.time() < end and not exited_unreaped():
        time.sleep(0.05)
    try:
        os.killpg(child, signal.SIGKILL); sent.append("KILL")     # leader still unreaped: number is ours
    except (ProcessLookupError, PermissionError) as exc:
        sent.append(f"KILL:{type(exc).__name__}")
    _, status = os.waitpid(child, 0)                               # reap LAST
    tmp = report + ".tmp"
    with open(tmp, "w") as fh:
        fh.write(f"reason={reason} signals={','.join(sent)} leader_status={status} "
                 "group=signalled_while_leader_unreaped escaped_descendants=unknown\n")
    os.replace(tmp, report)
    os._exit(0)


signal.signal(signal.SIGTERM, lambda *a: finish("SIGTERM"))
while True:
    r, _, _ = select.select([lifeline], [], [], max(0.0, min(0.2, deadline - time.time())))
    if time.time() >= deadline:
        finish("deadline")
    if r and os.read(lifeline, 1) == b"":
        finish("lifeline-eof")
    if exited_unreaped() if probe != "none" else False:
        finish("leader-exited")
    if probe == "none":
        pid, _ = os.waitpid(child, os.WNOHANG)
        if pid == child:
            os._exit(0)
