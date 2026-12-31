"""Stopping a process the caller started: never by a number it no longer owns.

A process number is safe to signal only while the process is the caller's own
unreaped child; once it has been reaped the kernel may hand the number, which
is also its process-group number, to anything. These tests hold
``adapters.kill_group`` and its callers to that.

Every process started here is a disposable child of the test, and each is
stopped before the test ends.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys

import pytest
import test_dispatcher as td

from quorumgit import adapters

POSIX = os.name == "posix"
# Looked up by name: neither exists on Windows, where these tests are skipped.
SIGKILL = getattr(signal, "SIGKILL", signal.SIGTERM)


def sleeper() -> subprocess.Popen:
    """A disposable process in its own group, standing in for 'someone else'."""
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=POSIX,
        creationflags=0 if POSIX else getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )


def stop(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=10)


class SignalLog:
    """Record every way the dispatcher could signal a process, without sending."""

    def __init__(self, monkeypatch) -> None:
        self.calls: list[tuple] = []
        real_run = subprocess.run

        def killpg(pgid, sig):
            self.calls.append(("killpg", pgid, sig))

        def kill(pid, sig):
            self.calls.append(("kill", pid, sig))

        def run(argv, *args, **kwargs):
            if argv and str(argv[0]).lower().startswith("taskkill"):
                self.calls.append(("taskkill", *argv[1:]))
                return subprocess.CompletedProcess(argv, 0, b"", b"")
            return real_run(argv, *args, **kwargs)

        if hasattr(os, "killpg"):
            monkeypatch.setattr(os, "killpg", killpg)
        monkeypatch.setattr(os, "kill", kill)
        monkeypatch.setattr(subprocess, "run", run)


# ---------------------------------- F6: the normal timeout path reaps too early


LEADER_WITH_STUBBORN_CHILD = (
    "import subprocess, sys, time\n"
    "child = subprocess.Popen([sys.executable, '-c', "
    "'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "print(1, flush=True); time.sleep(120)'], stdout=subprocess.PIPE)\n"
    "child.stdout.readline()\n"
    "print(child.pid, flush=True)\n"
    "time.sleep(120)\n"
)


@pytest.mark.skipif(not POSIX, reason="POSIX process groups")
def test_kill_group_never_signals_a_group_whose_leader_it_has_reaped(monkeypatch):
    """The leader exits on SIGTERM; a group member ignores it. The follow-up
    SIGKILL must be sent while the leader is still unreaped: once reaped, its
    number can belong to an unrelated process group."""
    proc = subprocess.Popen([sys.executable, "-c", LEADER_WITH_STUBBORN_CHILD],
                            stdout=subprocess.PIPE, start_new_session=True)
    assert proc.stdout is not None
    child = int(proc.stdout.readline())
    seen: list[tuple[int, int | None]] = []
    real_killpg = getattr(os, "killpg", None)
    assert real_killpg is not None

    def killpg(pgid, sig):
        seen.append((sig, proc.returncode))
        real_killpg(pgid, sig)

    monkeypatch.setattr(os, "killpg", killpg)
    try:
        adapters.kill_group(proc)
        sent = [sig for sig, _ in seen if sig != 0]
        assert SIGKILL in sent
        assert all(returncode is None for sig, returncode in seen if sig != 0), (
            f"a signal was sent to the group after its leader was reaped: {seen}")
        assert proc.returncode is not None  # and it is reaped in the end
        td._wait_until(lambda: not td._alive(child), timeout=10)
    finally:
        monkeypatch.undo()
        if td._alive(child):
            os.kill(child, SIGKILL)  # the test's own grandchild
        proc.stdout.close()


@pytest.mark.skipif(not POSIX, reason="POSIX process groups")
def test_kill_group_sends_nothing_for_a_process_already_reaped(monkeypatch):
    proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    proc.wait()
    log = SignalLog(monkeypatch)
    result = adapters.kill_group(proc)
    assert log.calls == [], "a reaped process's number was signalled"
    assert result is False


# ----------------------------------------- the same defect in the version probe


def test_version_probe_does_not_signal_a_process_it_has_reaped(tmp_path, monkeypatch):
    """Where the probe can only wait by collecting the process (no os.waitid),
    it must not go on to signal that process's number."""
    from quorumgit import capabilities

    def reaping_wait(proc, timeout):
        proc.wait(timeout=timeout)
        return True

    monkeypatch.setattr(adapters, "wait_unreaped", reaping_wait, raising=False)
    profile = adapters.parse_profile("ver", (
        f"executable = '{sys.executable}'\nnew_session_args = []\ntimeout_seconds = 5\n"
        "[result]\nsource = 'stdout_json'\npath = '$.result'\n"
        f"[observe]\nversion_command = ['{sys.executable}', '-c', 'print(\"tool 1.2.3\")']\n"
    ))
    log = SignalLog(monkeypatch)
    value = capabilities.cli_version(profile, cwd=tmp_path)
    assert log.calls == []
    assert value["value"] == "1.2.3"


@pytest.mark.skipif(not hasattr(os, "waitid"), reason="needs os.waitid")
def test_wait_unreaped_leaves_the_process_uncollected():
    proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    try:
        assert adapters.wait_unreaped(proc, 10) is True
        assert proc.returncode is None  # exited, and still this process's to signal
        assert adapters.kill_group(proc) is True
        assert proc.returncode == 0
    finally:
        proc.wait()


def test_wait_unreaped_times_out_on_a_running_process():
    proc = sleeper()
    try:
        assert adapters.wait_unreaped(proc, 0.3) is False
        assert proc.poll() is None
    finally:
        stop(proc)
