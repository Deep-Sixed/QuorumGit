"""Stopping a process the caller started: never by a number it no longer owns.

A process number is safe to signal only while the process is the caller's own
unreaped child; once it has been reaped the kernel may hand the number, which
is also its process-group number, to anything. These tests hold
``adapters.kill_group`` and its callers to that.

Every process started here is a disposable child of the test, and each is
stopped before the test ends.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time

import pytest
import test_dispatcher as td

from quorumgit import adapters, dispatcher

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


@pytest.mark.skipif(not POSIX, reason="POSIX process groups")
def test_a_reaped_process_is_not_signalled_even_if_its_number_is_a_child_again(monkeypatch):
    """After the reap the number can be given to another child of this very
    process, and the kernel would then answer "yes, a child of yours" for
    it. What Popen has collected is never asked about, and never signalled."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    proc.wait()
    if getattr(os, "waitid", None) is not None:
        monkeypatch.setattr(os, "waitid", lambda *_: None)  # "running, and yours"
    else:
        monkeypatch.setattr(adapters, "_LIBC_WAITID", lambda *_: (0, 0, 0))
    log = SignalLog(monkeypatch)
    assert adapters.kill_group(proc) is False
    assert adapters.wait_unreaped(proc, 0.2) is True
    assert log.calls == []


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


@pytest.mark.skipif(not POSIX, reason="POSIX process groups")
def test_version_probe_stops_what_its_command_leaves_in_its_group(tmp_path):
    """The version command prints its version and exits, leaving a child in
    its process group that holds none of its streams."""
    from quorumgit import capabilities
    pidfile = tmp_path / "left.pid"
    script = tmp_path / "version.py"
    script.write_text(
        "import subprocess, sys\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],\n"
        "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"open({str(pidfile)!r}, 'w').write(str(child.pid))\n"
        "print('tool 1.2.3')\n", encoding="utf-8")
    profile = adapters.parse_profile("ver", (
        f"executable = '{sys.executable}'\nnew_session_args = []\ntimeout_seconds = 5\n"
        "[result]\nsource = 'stdout_json'\npath = '$.result'\n"
        f"[observe]\nversion_command = ['{sys.executable}', '{script}']\n"
    ))
    left = None
    try:
        value = capabilities.cli_version(profile, cwd=tmp_path)
        left = pid = int(pidfile.read_text())
        assert value["value"] == "1.2.3"
        td._wait_until(lambda: not td._alive(pid), timeout=5)
    finally:
        if left is None and pidfile.exists():
            left = int(pidfile.read_text())
        if left and td._alive(left):
            os.kill(left, SIGKILL)  # the test's own grandchild


@pytest.mark.skipif(not POSIX, reason="POSIX child collection")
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


# -------- F7: a child the kernel no longer keeps for this process is never signalled


@contextlib.contextmanager
def exited_children_not_kept():
    """SIGCHLD ignored: the kernel collects this process's children itself the
    moment they exit, so an exited child pins nothing and Popen never learns
    of it. A dispatcher inherits this disposition from whatever started it."""
    sigchld = getattr(signal, "SIGCHLD")  # noqa: B009 - absent on Windows
    previous = signal.signal(sigchld, signal.SIG_IGN)
    try:
        yield
    finally:
        signal.signal(sigchld, previous)


def _wait_gone(pid: int, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.02)
    raise AssertionError(f"process {pid} never went away")


@pytest.mark.skipif(not POSIX, reason="POSIX child collection")
def test_kill_group_sends_nothing_once_the_kernel_has_collected_the_child(monkeypatch):
    """The child has exited and the kernel has collected it, but
    Popen.returncode is still None. Its number is no longer this process's:
    nothing may be signalled, and nothing may be reported as contained."""
    with exited_children_not_kept():
        proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
        _wait_gone(proc.pid)
        assert proc.returncode is None
        log = SignalLog(monkeypatch)
        contained = adapters.kill_group(proc)
        monkeypatch.undo()
    assert log.calls == [], "a number the kernel had released was signalled"
    assert contained is False


@pytest.mark.skipif(not POSIX, reason="POSIX child collection")
def test_kill_group_sends_nothing_once_something_else_has_collected_the_child(monkeypatch):
    """The same, with the default disposition: another part of the process
    collected the child behind Popen's back."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    os.waitpid(proc.pid, 0)
    assert proc.returncode is None
    log = SignalLog(monkeypatch)
    contained = adapters.kill_group(proc)
    assert log.calls == [], "a collected child's number was signalled"
    assert contained is False


@pytest.mark.skipif(not POSIX, reason="POSIX child collection")
def test_kill_group_does_not_signal_a_running_child_it_cannot_pin(monkeypatch):
    """Still running, but with SIGCHLD ignored it will be collected by the
    kernel the instant it exits: between any check and the signal its number
    can change hands. So nothing is signalled, and it is not waited for."""
    with exited_children_not_kept():
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(6)"],
                                start_new_session=True)
        log = SignalLog(monkeypatch)
        began = time.monotonic()
        contained = adapters.kill_group(proc)
        took = time.monotonic() - began
        monkeypatch.undo()
        assert log.calls == []
        assert contained is False
        assert took < 3, "kill_group waited for a process it had not stopped"
        proc.wait()  # the test's own short-lived child


@pytest.mark.skipif(not POSIX, reason="POSIX child collection")
def test_a_child_lost_during_the_grace_period_is_not_sent_the_final_signal(monkeypatch):
    """Owned when SIGTERM was sent; collected by something else before the
    SIGKILL. The second signal must not follow the first."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                            start_new_session=True)
    sent: list[int] = []
    real_killpg = getattr(os, "killpg", None)
    assert real_killpg is not None

    def killpg(pgid, sig):
        sent.append(sig)
        if sig == signal.SIGTERM:
            real_killpg(pgid, sig)
            os.waitpid(pgid, 0)  # collected behind kill_group's back

    monkeypatch.setattr(os, "killpg", killpg)
    assert adapters.kill_group(proc) is False
    assert sent == [signal.SIGTERM]


@pytest.mark.skipif(not POSIX, reason="POSIX child collection")
def test_a_child_lost_as_the_final_signal_is_sent_is_not_reported_contained(monkeypatch):
    """Still owned before the SIGKILL, collected by something else around it:
    the signal may have gone to a number that was no longer the child's, so
    the kill is not reported as contained."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                            start_new_session=True)
    real_killpg = getattr(os, "killpg", None)
    assert real_killpg is not None

    def killpg(pgid, sig):
        try:
            # macOS refuses (EPERM) a group whose only member has exited.
            real_killpg(pgid, sig)
        finally:
            if sig == SIGKILL:
                os.waitpid(pgid, 0)  # collected behind kill_group's back

    monkeypatch.setattr(os, "killpg", killpg)
    assert adapters.kill_group(proc) is False


@pytest.mark.skipif(not POSIX, reason="POSIX child collection")
def test_a_sigchld_handler_is_not_trusted_to_keep_exited_children(monkeypatch):
    """A handler may collect children itself (the usual reason to have one),
    and it runs between any two steps here. Only the default disposition
    keeps an exited child for kill_group."""
    sigchld = getattr(signal, "SIGCHLD")  # noqa: B009 - absent on Windows
    previous = signal.signal(sigchld, lambda *_: None)
    proc = sleeper()
    try:
        problem = adapters.containment_problem()
        assert problem is not None and "SIGCHLD" in problem
        log = SignalLog(monkeypatch)
        assert adapters.kill_group(proc) is False
        monkeypatch.undo()
        assert log.calls == []
        assert proc.poll() is None  # untouched
    finally:
        signal.signal(sigchld, previous)
        stop(proc)


@pytest.mark.skipif(not POSIX, reason="POSIX child collection")
def test_wait_unreaped_and_kill_group_agree_on_a_child_that_is_gone(monkeypatch):
    with exited_children_not_kept():
        proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
        _wait_gone(proc.pid)
        assert adapters.wait_unreaped(proc, 5) is True  # it is not running...
        log = SignalLog(monkeypatch)
        assert adapters.kill_group(proc) is False       # ...and it is not ours to signal
        monkeypatch.undo()
    assert log.calls == []


@pytest.mark.skipif(not POSIX, reason="POSIX child collection")
def test_containment_is_refused_where_exited_children_are_not_kept():
    assert adapters.containment_problem() is None
    with exited_children_not_kept():
        problem = adapters.containment_problem()
    assert problem is not None and "SIGCHLD" in problem


# ------- F10: a group is contained only if nothing is seen to be left running in it


LEADER_WITH_CHILD = (
    "import subprocess, sys, time\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],\n"
    "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
    "print(child.pid, flush=True)\n"
    "time.sleep(120)\n"
)


def _leader_only(monkeypatch) -> None:
    """A group signal that reaches the leader and nothing else: what the
    kernel does, without an error, when the other members belong to another
    user (an agent's `sudo` helper)."""
    def killpg(pgid, sig):
        os.kill(pgid, sig)

    monkeypatch.setattr(os, "killpg", killpg)


@pytest.mark.skipif(not POSIX, reason="POSIX process groups")
def test_kill_group_does_not_claim_a_group_it_could_not_empty(monkeypatch):
    proc = subprocess.Popen([sys.executable, "-c", LEADER_WITH_CHILD],
                            start_new_session=True, stdout=subprocess.PIPE, text=True)
    assert proc.stdout is not None
    child = int(proc.stdout.readline())
    try:
        _leader_only(monkeypatch)
        monkeypatch.setattr(adapters, "GROUP_EXIT_SECONDS", 1.0, raising=False)
        began = time.monotonic()
        contained = adapters.kill_group(proc)
        took = time.monotonic() - began
        monkeypatch.undo()
        assert td._alive(child), "the test's precondition: a member survived the kill"
        assert contained is False, "containment reported with a group member still running"
        assert proc.returncode is not None  # the agent itself was stopped and collected
        assert took < 10
    finally:
        monkeypatch.undo()
        if td._alive(child):
            os.kill(child, SIGKILL)  # the test's own grandchild
        proc.stdout.close()
        stop(proc)


@pytest.mark.skipif(not POSIX, reason="POSIX process groups")
def test_kill_group_reports_a_group_it_emptied():
    """The other side: a member that ignores SIGTERM is killed, the group is
    seen empty, and only then is it reported as contained."""
    proc = subprocess.Popen([sys.executable, "-c", LEADER_WITH_STUBBORN_CHILD],
                            stdout=subprocess.PIPE, start_new_session=True, text=True)
    assert proc.stdout is not None
    child = int(proc.stdout.readline())
    try:
        assert adapters.kill_group(proc) is True
        assert not td._alive(child)
        assert proc.returncode is not None
    finally:
        if td._alive(child):
            os.kill(child, SIGKILL)  # the test's own grandchild
        proc.stdout.close()
        stop(proc)


def test_the_group_is_given_time_to_empty_and_no_longer(monkeypatch):
    """Killed members take a moment to go. The group is looked at again
    until it is empty, up to the deadline and not beyond."""
    listings = [[41, 42], [42], []]
    monkeypatch.setattr(adapters, "_live_group_members", lambda pgid: listings.pop(0))
    assert adapters._group_emptied(7, time.monotonic() + 5) is True
    assert listings == []

    looks: list[int] = []

    def never_empty(pgid):
        looks.append(pgid)
        return [42]

    monkeypatch.setattr(adapters, "_live_group_members", never_empty)
    began = time.monotonic()
    assert adapters._group_emptied(7, began + 0.3) is False
    assert 0.25 < time.monotonic() - began < 3
    assert len(looks) > 1


@pytest.mark.skipif(not POSIX, reason="POSIX child collection")
def test_an_empty_listing_does_not_stand_in_for_holding_the_child(monkeypatch):
    """The child is collected by something else around the final signal, and
    the listing (which then describes whatever has that number now) happens
    to show nothing running. Not held means not contained, whatever it shows."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                            start_new_session=True)
    real_killpg = getattr(os, "killpg", None)
    assert real_killpg is not None

    def killpg(pgid, sig):
        try:
            real_killpg(pgid, sig)
        finally:
            if sig == SIGKILL:
                os.waitpid(pgid, 0)  # collected behind kill_group's back

    monkeypatch.setattr(os, "killpg", killpg)
    monkeypatch.setattr(adapters, "_live_group_members", lambda pgid: [])
    assert adapters.kill_group(proc) is False


def _passwordless_sudo() -> bool:
    try:
        return subprocess.run(["sudo", "-n", "true"], capture_output=True, timeout=10,
                              stdin=subprocess.DEVNULL, check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


LEADER_WITH_PRIVILEGED_HELPER = (
    "import subprocess, time\n"
    "out = subprocess.run(['sudo', '-n', 'sh', '-c', 'sleep 20 >/dev/null 2>&1 & echo $!'],\n"
    "    stdin=subprocess.DEVNULL, capture_output=True, text=True).stdout\n"
    "print(out.strip() or 0, flush=True)\n"
    "time.sleep(120)\n"
)


@pytest.mark.skipif(not POSIX, reason="POSIX process groups")
def test_kill_group_does_not_claim_a_group_with_a_member_it_may_not_signal(monkeypatch):
    """The real thing: the agent leaves a helper running as another user in
    its own process group. The group signal succeeds (the agent itself can be
    signalled) and the helper is untouched. The helper is a `sleep 20` this
    test starts; it is left to end by itself."""
    if not _passwordless_sudo():
        pytest.skip("needs passwordless sudo to start a process as another user")
    proc = subprocess.Popen([sys.executable, "-c", LEADER_WITH_PRIVILEGED_HELPER],
                            start_new_session=True, stdout=subprocess.PIPE, text=True)
    assert proc.stdout is not None
    try:
        helper = int(proc.stdout.readline())
        getpgid = getattr(os, "getpgid", None)
        assert getpgid is not None
        try:
            same_group = helper > 0 and getpgid(helper) == proc.pid
        except OSError:
            same_group = False
        if not same_group:
            pytest.skip("sudo here does not leave its command in the caller's process group")
        monkeypatch.setattr(adapters, "GROUP_EXIT_SECONDS", 1.0, raising=False)
        contained = adapters.kill_group(proc)
        try:
            os.kill(helper, 0)
        except PermissionError:
            pass  # it exists, and it is not ours to signal: the precondition
        except ProcessLookupError:
            pytest.skip("the helper ended before it could be observed")
        else:
            pytest.skip("the helper could be signalled after all")
        assert contained is False, (
            "containment reported with another user's process still running in the group")
    finally:
        proc.stdout.close()
        stop(proc)


@pytest.mark.skipif(not POSIX, reason="POSIX process groups")
def test_a_group_that_cannot_be_listed_is_not_reported_contained(monkeypatch):
    """Where there is no trustworthy way to see what is left in the group,
    the answer is "not contained", never a guess."""
    proc = sleeper()
    monkeypatch.setattr(adapters, "_live_group_members", lambda pgid: None, raising=False)
    monkeypatch.setattr(adapters, "GROUP_EXIT_SECONDS", 1.0, raising=False)
    try:
        assert adapters.kill_group(proc) is False
        assert proc.returncode is not None  # stopped and collected all the same
    finally:
        stop(proc)


@pytest.mark.skipif(not POSIX, reason="POSIX process groups")
def test_the_listing_sees_what_is_left_in_a_group_and_nothing_else():
    proc = subprocess.Popen([sys.executable, "-c", LEADER_WITH_CHILD],
                            start_new_session=True, stdout=subprocess.PIPE, text=True)
    bystander = sleeper()
    assert proc.stdout is not None
    child = int(proc.stdout.readline())
    try:
        assert adapters._live_group_members(proc.pid) == sorted([proc.pid, child])
        os.kill(proc.pid, SIGKILL)  # the leader exits and stays uncollected
        assert adapters.wait_unreaped(proc, 10) is True
        assert adapters._live_group_members(proc.pid) == [child]
        os.kill(child, SIGKILL)
        td._wait_until(lambda: adapters._live_group_members(proc.pid) == [], timeout=10)
    finally:
        if td._alive(child):
            os.kill(child, SIGKILL)
        proc.stdout.close()
        stop(proc)
        stop(bystander)


@pytest.mark.skipif(not POSIX, reason="POSIX process groups")
def test_the_listing_is_refused_once_the_leader_is_no_longer_there_to_pin_the_group():
    """Without the uncollected leader the group number may be anyone's, and
    an empty listing would say nothing about the agent's group."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    proc.wait()
    assert adapters._live_group_members(proc.pid) is None


@pytest.mark.skipif(not POSIX, reason="POSIX process groups")
def test_kill_group_does_not_wait_for_a_leader_its_signals_did_not_stop(monkeypatch):
    """If even the agent is still running after the final signal, the answer
    is "not contained", within the bound: it is not waited for."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(15)"],
                            start_new_session=True)
    try:
        monkeypatch.setattr(os, "killpg", lambda pgid, sig: None)  # nothing arrives
        monkeypatch.setattr(adapters, "KILL_GRACE_SECONDS", 0.5)
        monkeypatch.setattr(adapters, "GROUP_EXIT_SECONDS", 0.5, raising=False)
        began = time.monotonic()
        assert adapters.kill_group(proc) is False
        assert time.monotonic() - began < 8
        assert proc.returncode is None
    finally:
        monkeypatch.undo()
        stop(proc)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux /proc")
@pytest.mark.parametrize("fault", ["hidden", "foreign"])
def test_a_proc_that_cannot_be_trusted_makes_the_listing_unusable(monkeypatch, fault):
    proc = sleeper()
    try:
        assert adapters._live_group_members(proc.pid) == [proc.pid]
        if fault == "hidden":   # mounted so as to hide other users' processes
            monkeypatch.setattr(adapters, "_proc_hides_processes", lambda mounts: True)
        else:                   # describes another set of processes than this one's
            real = os.getpid()
            monkeypatch.setattr(os, "getpid", lambda: real + 1)
        assert adapters._live_group_members(proc.pid) is None
    finally:
        monkeypatch.undo()
        stop(proc)


@pytest.mark.skipif(not POSIX, reason="POSIX process groups")
def test_the_ps_listing_tells_running_members_from_exited_ones():
    """The listing macOS depends on, checked wherever there is a ps."""
    if not os.path.exists(adapters._PS):
        pytest.skip("no ps at the path the listing uses")
    proc = subprocess.Popen([sys.executable, "-c", LEADER_WITH_CHILD],
                            start_new_session=True, stdout=subprocess.PIPE, text=True)
    assert proc.stdout is not None
    child = int(proc.stdout.readline())
    try:
        assert adapters._ps_group(proc.pid) == {proc.pid: True, child: True}
        os.kill(proc.pid, SIGKILL)  # the leader exits and stays uncollected
        assert adapters.wait_unreaped(proc, 10) is True
        assert adapters._ps_group(proc.pid) == {proc.pid: False, child: True}
    finally:
        if td._alive(child):
            os.kill(child, SIGKILL)
        proc.stdout.close()
        stop(proc)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux /proc")
def test_a_member_whose_first_thread_has_exited_is_still_running():
    """/proc shows such a process as a zombie although its other threads run."""
    code = ("import ctypes, threading, time\n"
            "threading.Thread(target=time.sleep, args=(30,)).start()\n"
            "print('up', flush=True)\n"
            "ctypes.CDLL(None).pthread_exit(None)\n")
    proc = subprocess.Popen([sys.executable, "-c", code], start_new_session=True,
                            stdout=subprocess.PIPE, text=True)
    assert proc.stdout is not None
    try:
        proc.stdout.readline()

        def first_thread_gone() -> bool:
            with open(f"/proc/{proc.pid}/stat", encoding="utf-8") as fh:
                return fh.read().rsplit(")", 1)[1].split()[0] == "Z"

        td._wait_until(first_thread_gone, timeout=10)
        assert adapters._live_group_members(proc.pid) == [proc.pid]
    finally:
        proc.stdout.close()
        stop(proc)


@pytest.mark.parametrize(("mounts", "hidden"), [
    ("proc /proc proc rw,nosuid,nodev,noexec,relatime 0 0\n", False),
    ("proc /proc proc rw,relatime,hidepid=0 0 0\n", False),
    ("proc /proc proc rw,relatime,hidepid=off 0 0\n", False),
    ("proc /proc proc rw,relatime,hidepid=2 0 0\n", True),
    ("proc /proc proc rw,relatime,hidepid=invisible 0 0\n", True),
    ("proc /proc proc rw,relatime,hidepid=noaccess,gid=5 0 0\n", True),
    ("proc /proc proc rw,relatime,hidepid=ptraceable 0 0\n", True),
    ("proc /proc proc rw,relatime 0 0\nproc /proc proc rw,hidepid=2 0 0\n", True),
    ("tmpfs /proc tmpfs rw 0 0\n", True),   # /proc is not a process listing
    ("sysfs /sys sysfs rw 0 0\n", True),    # no /proc at all
    ("", True),
])
def test_a_proc_that_hides_other_users_processes_is_not_trusted(mounts, hidden):
    """Such a /proc hides exactly the members a group signal cannot reach."""
    assert adapters._proc_hides_processes(mounts) is hidden


# ---------- F8: nothing of the agent's process group outlives a normal exit


def _linger_profile(cfg, tmp_path, *, ok: bool):
    from test_adapters import _install, _profile_text
    pidfile = tmp_path / "lingering.pid"
    text = _profile_text("linger", extra=(
        "[env]\nset = { FAKE_LINGER_OK = '1' }" if ok else "")).replace(
        "'--workdir', '{workdir}'", f"'--workdir', '{{workdir}}', '--pidfile', '{pidfile}'")
    return _install(cfg, "fake-linger", text), pidfile


@pytest.fixture()
def cfg(tmp_path):
    from quorumgit.config import Config
    cfg = Config(data_dir=tmp_path / "data", agent=None)
    adapters.profiles_dir(cfg).mkdir(parents=True)
    if POSIX:
        os.chmod(adapters.profiles_dir(cfg), 0o755)
    return cfg


@pytest.fixture()
def workdir(tmp_path):
    path = tmp_path / "room-workdir"
    path.mkdir()
    return path


@pytest.mark.skipif(not POSIX, reason="POSIX process groups")
@pytest.mark.parametrize("ok", [False, True])
def test_a_normal_exit_stops_what_is_left_of_the_agents_process_group(
        cfg, workdir, tmp_path, ok):
    """The agent exits (with an error, or with a reply) leaving a child in its
    process group that holds none of its streams. Nothing would notice it;
    a retry would start beside it. It is stopped while the group is still
    certainly the agent's: before the agent is collected."""
    profile, pidfile = _linger_profile(cfg, tmp_path, ok=ok)
    track = adapters.Invocation()
    lingering = None
    try:
        if ok:
            adapters.run(profile, "x", workdir=workdir, invocation=track)
        else:
            with pytest.raises(adapters.InvocationFailed, match="exited 3"):
                adapters.run(profile, "x", workdir=workdir, invocation=track)
        lingering = left = int(pidfile.read_text())
        td._wait_until(lambda: not td._alive(left), timeout=5)
        assert (track.reaped, track.terminated, track.contained) == (True, False, True)
        assert dispatcher.cleanup_of(track)[:2] == ("complete", "exited")
    finally:
        if lingering is None and pidfile.exists():
            lingering = int(pidfile.read_text())
        if lingering and td._alive(lingering):
            os.kill(lingering, SIGKILL)  # the fake agent's own child


@pytest.mark.skipif(not POSIX, reason="POSIX child collection")
@pytest.mark.parametrize("ok", [False, True])
def test_an_agent_whose_exit_status_was_lost_is_not_taken_at_its_word(
        cfg, workdir, tmp_path, monkeypatch, ok):
    """Collected by the kernel, the agent's exit status is gone and Popen
    reports 0 whatever it was. Its reply is not accepted on that, its group
    is not signalled, and its cleanup is not called complete."""
    profile, pidfile = _linger_profile(cfg, tmp_path, ok=ok)
    track = adapters.Invocation()
    lingering = None
    try:
        with exited_children_not_kept():
            log = SignalLog(monkeypatch)
            with pytest.raises(adapters.InvocationFailed, match="exit status"):
                adapters.run(profile, "x", workdir=workdir, invocation=track)
            monkeypatch.undo()
        assert log.calls == []
        assert (track.reaped, track.terminated, track.contained) == (True, False, False)
        assert dispatcher.cleanup_of(track)[:2] == ("unverified", "exited")
    finally:
        if pidfile.exists():
            lingering = int(pidfile.read_text())
        if lingering and td._alive(lingering):
            os.kill(lingering, SIGKILL)  # the fake agent's own child


def test_an_agent_that_closes_its_streams_and_keeps_running_still_times_out(cfg, workdir):
    """The end of its output is not the end of the agent: the timeout covers
    the process, and what it reports is a timeout."""
    from test_adapters import _install, _profile_text
    profile = _install(cfg, "fake-mute", _profile_text(
        "mute", timeout=2, extra="[env]\nset = { FAKE_HANG_SECONDS = '30' }"))
    track = adapters.Invocation()
    began = time.monotonic()
    with pytest.raises(adapters.AdapterTimeout, match="exceeded 2s"):
        adapters.run(profile, "x", workdir=workdir, invocation=track)
    assert time.monotonic() - began < 15
    assert (track.terminated, track.reaped) == (True, True)
    assert track.contained is POSIX


def test_a_timeout_that_cannot_be_enforced_safely_is_reported_not_claimed(cfg, workdir):
    """Where the agent cannot be stopped safely, the timeout still ends the
    turn on time, and says the agent may be running: it is not waited for and
    not reported as stopped."""
    if not POSIX:
        pytest.skip("POSIX child collection")
    from test_adapters import _install, _profile_text
    profile = _install(cfg, "fake-hang", _profile_text(
        "hang", timeout=1, extra="[env]\nset = { FAKE_HANG_SECONDS = '6' }"))
    track = adapters.Invocation()
    with exited_children_not_kept():
        began = time.monotonic()
        with pytest.raises(adapters.AdapterTimeout,
                           match="could not be stopped safely; it and its descendants"):
            adapters.run(profile, "x", workdir=workdir, invocation=track)
        assert time.monotonic() - began < 4
        assert (track.terminated, track.contained, track.reaped) == (True, False, False)
        assert dispatcher.cleanup_of(track)[0] == "unverified"
        assert track.pid is not None
        _wait_gone(track.pid, timeout=15)  # it ends by itself; nothing was sent
