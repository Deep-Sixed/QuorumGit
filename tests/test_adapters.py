"""Generic CLI adapter: profile validation, invocation, parsing, cleanup.

Every invocation runs tests/fake_agent.py through the current interpreter, so
the suite never needs a real agent CLI, network access, or credentials.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from quorumgit import adapters
from quorumgit.config import Config

FAKE = str(Path(__file__).with_name("fake_agent.py"))

JSON_RESULT = """
[result]
source = "stdout_json"
path = "$.result"
error_path = "$.is_error"

[session]
source = "stdout_json"
path = "$.session_id"
"""

JSONL_RESULT = """
[result]
source = "stdout_jsonl"
path = "$.text"
match = { type = "turn.completed" }

[session]
source = "stdout_jsonl"
path = "$.thread_id"
match = { type = "thread.started" }
"""

OUTFILE_RESULT = """
[result]
source = "out_file"

[session]
source = "stdout_jsonl"
path = "$.thread_id"
match = { type = "thread.started" }
"""


def _toml_list(items: list[str]) -> str:
    return "[" + ", ".join(f"'{i}'" for i in items) + "]"


def _profile_text(mode: str, extraction: str = JSON_RESULT, *, timeout: int = 30,
                  extra: str = "", out: bool = False) -> str:
    base = [FAKE, "--mode", mode, "--workdir", "{workdir}"]
    if out:
        base += ["--out", "{out_file}"]
    return (
        f"executable = '{sys.executable}'\n"
        f"new_session_args = {_toml_list(base)}\n"
        f"resume_args = {_toml_list([*base, '--resume', '{session}'])}\n"
        f"timeout_seconds = {timeout}\n"
        f"{extra}\n{extraction}"
    )


@pytest.fixture()
def cfg(tmp_path) -> Config:
    cfg = Config(data_dir=tmp_path / "data", agent=None)
    adapters.profiles_dir(cfg).mkdir(parents=True)
    if os.name == "posix":
        os.chmod(adapters.profiles_dir(cfg), 0o755)
    return cfg


def _install(cfg: Config, name: str, text: str) -> adapters.Profile:
    path = adapters.profiles_dir(cfg) / f"{name}.toml"
    path.write_text(text, encoding="utf-8")
    if os.name == "posix":
        os.chmod(path, 0o644)
    return adapters.load_profile(cfg, name)


@pytest.fixture()
def workdir(tmp_path) -> Path:
    path = tmp_path / "room-workdir"
    path.mkdir()
    return path


# ----------------------------------------------------------------- parsing


def test_json_output_new_session_then_resume(cfg, workdir):
    profile = _install(cfg, "fake-json", _profile_text("json"))
    first = adapters.run(profile, "hello", workdir=workdir)
    assert first.text.startswith("Received 5 chars (new session) in room-workdir.")
    assert first.text.endswith("STATUS: CONTINUE")
    assert first.native_session == "session-new-1"
    second = adapters.run(profile, "again", workdir=workdir, session="s-42")
    assert "resumed s-42" in second.text
    assert second.native_session == "s-42"


def test_jsonl_output_ignores_unknown_events_and_non_json_lines(cfg, workdir):
    profile = _install(cfg, "fake-jsonl", _profile_text("jsonl", JSONL_RESULT))
    result = adapters.run(profile, "x", workdir=workdir)
    assert "draft that must be ignored" not in result.text
    assert result.text.startswith("Received 1 chars")
    assert result.native_session == "session-new-1"


def test_out_file_reply_uses_an_absolute_normalized_path(cfg, workdir):
    profile = _install(cfg, "fake-out", _profile_text("outfile", OUTFILE_RESULT, out=True))
    result = adapters.run(profile, "abc", workdir=workdir / ".." / workdir.name)
    assert result.text.startswith("Received 3 chars")
    assert result.native_session == "session-new-1"


def test_reported_error_is_a_failure(cfg, workdir):
    profile = _install(cfg, "fake-error", _profile_text("error"))
    with pytest.raises(adapters.InvocationFailed, match="quota exhausted"):
        adapters.run(profile, "x", workdir=workdir)


def test_missing_reply_is_a_failure(cfg, workdir):
    profile = _install(cfg, "fake-noreply", _profile_text("noreply"))
    with pytest.raises(adapters.InvocationFailed, match="no reply"):
        adapters.run(profile, "x", workdir=workdir)


def test_nonzero_exit_is_a_failure_with_stderr(cfg, workdir):
    profile = _install(cfg, "fake-crash", _profile_text("crash"))
    with pytest.raises(
        adapters.InvocationFailed,
        match=r"exited 3: unclassified_error: CLI exited with error \(stderr omitted\)",
    ) as exc_info:
        adapters.run(profile, "x", workdir=workdir)
    assert "simulated crash" not in str(exc_info.value)


def test_nonzero_exit_with_empty_stderr_reports_sanitized_classification(cfg, workdir):
    # A CLI in JSON mode that reports its error on stdout (alert 1 on Friday:
    # an exhausted usage limit, recorded as "exited 1: " with no cause).
    profile = _install(cfg, "fake-jsonfail", _profile_text("jsonfail"))
    with pytest.raises(
        adapters.InvocationFailed,
        match=r"exited 1: usage_limit: quota exhausted or usage limit reached",
    ) as exc_info:
        adapters.run(profile, "x", workdir=workdir)
    assert "session-new-1" not in str(exc_info.value)
    assert "(stdout)" not in str(exc_info.value)


def test_lost_session_is_distinguished_from_failure(cfg, workdir):
    profile = _install(cfg, "fake-lost", _profile_text(
        "lost", extra='[session_lost]\nstderr_contains = ["no session found"]'))
    with pytest.raises(adapters.SessionLost):
        adapters.run(profile, "x", workdir=workdir, session="gone")
    assert adapters.run(profile, "x", workdir=workdir).text  # new session still works


# ---------------------------------------------------------------- env


def test_env_unset_and_set_are_applied(cfg, workdir):
    profile = _install(cfg, "fake-env", _profile_text("env", extra=(
        "[env]\nunset = ['FAKE_SECRET']\nset = { FAKE_HOME = '/isolated/home' }")))
    result = adapters.run(profile, "x", workdir=workdir,
                          base_env={**os.environ, "FAKE_SECRET": "s", "FAKE_KEEP": "k"})
    assert "FAKE_HOME" in result.text
    assert "FAKE_KEEP" in result.text
    assert "FAKE_SECRET" not in result.text


# ------------------------------------------------------- timeout / cleanup


def _alive(pid: int) -> bool:
    if os.name == "posix":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        # A reaped-late zombie still answers kill(0); it is not running.
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
                return fh.read().split(")")[-1].split()[0] != "Z"
        except OSError:
            return True
    out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                         capture_output=True, text=True, check=False).stdout
    return str(pid) in out


def test_timeout_kills_the_whole_process_tree(cfg, workdir, tmp_path):
    pidfile = tmp_path / "grandchild.pid"
    text = _profile_text("spawn", timeout=2).replace(
        "'--workdir', '{workdir}'", f"'--workdir', '{{workdir}}', '--pidfile', '{pidfile}'")
    profile = _install(cfg, "fake-spawn", text)
    started = []
    with pytest.raises(adapters.AdapterTimeout) as timed_out:
        adapters.run(profile, "x", workdir=workdir, on_start=started.append)
    assert started and isinstance(started[0], int)
    grandchild = int(pidfile.read_text())
    if sys.platform == "win32":
        # Windows finds a process's descendants only by parent-process number,
        # which is bound to nothing: a kill that follows it can land on an
        # unrelated process. So only the agent itself is terminated (through
        # its handle), and the survivors are reported rather than hunted.
        import signal
        try:
            assert "descendants" in str(timed_out.value)
            assert not _alive(started[0])
            assert _alive(grandchild)
        finally:
            os.kill(grandchild, signal.SIGTERM)  # the test's own grandchild
        return
    assert "process group" in str(timed_out.value)
    deadline = time.monotonic() + 10
    while _alive(grandchild) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not _alive(grandchild), "a descendant of a timed-out run survived"


@pytest.mark.skipif(sys.platform == "win32", reason="process groups are POSIX-only")
def test_kill_group_treats_eperm_from_an_exited_group_as_gone(monkeypatch):
    """macOS answers EPERM, not ESRCH, when signalling a group whose remaining
    members have all exited but are not yet reaped. That must not escape from
    kill_group: the timeout and interrupt paths call it while a turn is ending,
    and the leader must still be reaped."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    assert adapters.wait_unreaped(proc, 10) or proc.returncode is not None

    def zombie_group(pgid, sig):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(adapters.os, "killpg", zombie_group)
    adapters.kill_group(proc)  # must not raise
    assert proc.returncode is not None


def test_timeout_is_measured_from_the_start_of_the_process(cfg, workdir):
    """Work done between starting the agent and waiting for it (recording it,
    which can block on the store) must not extend the agent's deadline."""
    profile = _install(cfg, "fake-hang", _profile_text("hang", timeout=2))
    began = time.monotonic()
    with pytest.raises(adapters.AdapterTimeout):
        adapters.run(profile, "x", workdir=workdir, on_start=lambda pid: time.sleep(1.5))
    assert time.monotonic() - began < 3.2


def test_before_start_can_refuse_the_launch(cfg, workdir):
    profile = _install(cfg, "fake-json", _profile_text("json"))
    track = adapters.Invocation()
    started = []

    def refuse():
        raise RuntimeError("not now")

    with pytest.raises(RuntimeError, match="not now"):
        adapters.run(profile, "x", workdir=workdir, before_start=refuse,
                     on_start=started.append, invocation=track)
    assert started == []
    assert (track.stage, track.pid, track.reaped) == ("not_started", None, False)


def test_invocation_reports_what_became_of_the_process(cfg, workdir):
    done = adapters.Invocation()
    adapters.run(_install(cfg, "fake-json", _profile_text("json")), "x",
                 workdir=workdir, invocation=done)
    assert (done.stage, done.reaped, done.terminated) == ("started", True, False)
    assert isinstance(done.pid, int)

    hung = adapters.Invocation()
    with pytest.raises(adapters.AdapterTimeout) as timed_out:
        adapters.run(_install(cfg, "fake-hang", _profile_text("hang", timeout=1)), "x",
                     workdir=workdir, invocation=hung)
    assert (hung.stage, hung.reaped, hung.terminated) == ("started", True, True)
    # POSIX: the whole group was killed while its leader was unreaped.
    # Windows: only the process itself can be terminated safely.
    assert hung.contained is (sys.platform != "win32")
    assert ("process group" in str(timed_out.value)) is (sys.platform != "win32")

    missing = adapters.Invocation()
    absent = _install(cfg, "fake-absent", _profile_text("json").replace(
        f"executable = '{sys.executable}'", "executable = '/nonexistent/agent-cli'"))
    with pytest.raises(adapters.InvocationFailed):
        adapters.run(absent, "x", workdir=workdir, invocation=missing)
    assert (missing.stage, missing.pid) == ("not_started", None)


def test_scratch_directory_is_removed(cfg, workdir, tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setenv("TEMP", str(tmp_path))
    monkeypatch.setenv("TMP", str(tmp_path))
    import tempfile
    monkeypatch.setattr(tempfile, "tempdir", None)
    profile = _install(cfg, "fake-out2", _profile_text("outfile", OUTFILE_RESULT, out=True))
    adapters.run(profile, "x", workdir=workdir)
    assert not list(tmp_path.glob("quorumgit-adapter-*"))


# ------------------------------------------------------ profile validation


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("new_session_args = []\ntimeout_seconds = 5\n" + JSON_RESULT, "absolute path"),
        (f"executable = '{sys.executable}'\nnew_session_args = []\n" + JSON_RESULT,
         "timeout_seconds is mandatory"),
        (f"executable = '{sys.executable}'\nnew_session_args = []\n"
         "timeout_seconds = 0\n" + JSON_RESULT, "timeout_seconds is mandatory"),
        (f"executable = '{sys.executable}'\nnew_session_args = ['{{oops}}']\n"
         "timeout_seconds = 5\n" + JSON_RESULT, "unknown placeholders"),
        (f"executable = '{sys.executable}'\nnew_session_args = ['{{session}}']\n"
         "timeout_seconds = 5\n" + JSON_RESULT, "unknown placeholders"),
        (f"executable = '{sys.executable}'\nnew_session_args = []\n"
         "resume_args = ['x']\ntimeout_seconds = 5\n" + JSON_RESULT,
         "must include {session}"),
        (f"executable = '{sys.executable}'\nnew_session_args = []\n"
         "timeout_seconds = 5\n" + OUTFILE_RESULT, "needs {out_file}"),
        (f"executable = '{sys.executable}'\nnew_session_args = []\n"
         "timeout_seconds = 5\nshell = true\n" + JSON_RESULT, "unknown keys"),
        ((f"executable = '{sys.executable}'\nnew_session_args = []\n"
          "timeout_seconds = 5\n[result]\nsource = 'stdout_json'\npath = 'result'\n"),
         "JSON path"),
        (f"executable = '{sys.executable}'\nnew_session_args = []\n"
         "timeout_seconds = 5\nprompt = 'argv'\n" + JSON_RESULT, "prompt must be"),
    ],
)
def test_invalid_profiles_are_refused(text, message):
    with pytest.raises(adapters.ProfileError, match=message):
        adapters.parse_profile("bad", text)


@pytest.mark.parametrize("name", ["../escape", "a/b", "", ".hidden", "x" * 80])
def test_profile_names_cannot_escape_the_profiles_directory(cfg, name):
    with pytest.raises(adapters.ProfileError, match="Invalid profile name"):
        adapters.load_profile(cfg, name)


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_profile_writable_by_others_is_refused(cfg):
    path = adapters.profiles_dir(cfg) / "loose.toml"
    path.write_text(_profile_text("json"), encoding="utf-8")
    os.chmod(path, 0o666)
    with pytest.raises(adapters.ProfileError, match="writable by other users"):
        adapters.load_profile(cfg, "loose")
    os.chmod(path, 0o644)
    os.chmod(adapters.profiles_dir(cfg), 0o777)
    with pytest.raises(adapters.ProfileError, match="writable by other users"):
        adapters.load_profile(cfg, "loose")


def test_check_reports_missing_executable_and_credential_like_env(cfg, tmp_path):
    missing = tmp_path / "nonexistent" / "agent-cli"  # absolute on every OS
    profile = adapters.parse_profile("p", (
        f"executable = '{missing}'\nnew_session_args = []\n"
        "timeout_seconds = 5\n[env]\nset = { SERVICE_API_KEY = 'x' }\n" + JSON_RESULT))
    problems = adapters.check(profile)
    assert any("executable not found" in p for p in problems)
    assert any("looks like a credential" in p for p in problems)


def test_list_profiles(cfg):
    _install(cfg, "b-profile", _profile_text("json"))
    _install(cfg, "a-profile", _profile_text("json"))
    assert adapters.list_profiles(cfg) == ["a-profile", "b-profile"]


def test_resume_without_resume_args_is_refused(cfg, workdir):
    profile = adapters.parse_profile("noresume", (
        f"executable = '{sys.executable}'\n"
        f"new_session_args = {_toml_list([FAKE, '--mode', 'json'])}\n"
        "timeout_seconds = 5\n" + JSON_RESULT))
    with pytest.raises(adapters.ProfileError, match="cannot resume"):
        adapters.run(profile, "x", workdir=workdir, session="s")


@pytest.mark.parametrize(
    "path", sorted((Path(__file__).parent.parent / "docs" / "adapters").glob("*.toml")),
    ids=lambda p: p.stem,
)
def test_documented_example_profiles_are_valid(path, tmp_path):
    # The examples' executables are POSIX placeholders the operator replaces
    # (not absolute on Windows); everything else must parse as written.
    replacement = f"executable = '{sys.executable}'"
    text = re.sub(r"(?m)^executable = .*$", lambda _: replacement,  # literal: no escapes
                  path.read_text(encoding="utf-8"))
    # So is the program that reports the CLI version.
    text = re.sub(r'(?m)^version_command = \["[^"]*"',
                  lambda _: f"version_command = ['{sys.executable}'", text)
    if os.name != "posix":
        # Isolation homes are POSIX placeholders too.
        text = text.replace("/home/USER", tmp_path.as_posix())
    profile = adapters.parse_profile(path.stem, text)
    assert profile.resume_args is not None
    assert profile.session_lost_markers
    assert profile.env_unset, "examples must drop provider API keys"
    # Every example runs in its own home and checks its session record.
    assert profile.isolation is not None and profile.isolation.records
    # Every example says where its CLI reports its version and token counters,
    # both per turn and per session, so the counter semantics can be verified.
    observe = profile.observe
    assert observe is not None and observe.version_command
    assert observe.turn_tokens is not None and observe.session_tokens is not None


def test_cli_adapter_list_and_check(cfg):
    _install(cfg, "fake-json", _profile_text("json"))
    env = {**os.environ, "QUORUMGIT_DATA_DIR": str(cfg.data_dir)}

    def cli(*args):
        return subprocess.run([sys.executable, "-m", "quorumgit", *args],
                              capture_output=True, text=True, env=env, check=False)

    listed = cli("adapter", "list")
    assert listed.returncode == 0 and "fake-json" in listed.stdout
    checked = cli("adapter", "check", "fake-json")
    assert checked.returncode == 0, checked.stderr
    assert '"--resume", "<session>"' in checked.stdout
    assert checked.stdout.rstrip().endswith("ok")
    missing = cli("adapter", "check", "absent")
    assert missing.returncode == 1 and "not found" in missing.stderr


def test_interrupted_run_kills_the_agent_before_propagating(cfg, workdir):
    profile = _install(cfg, "fake-hang-int", _profile_text("hang"))
    pids: list[int] = []

    def interrupt(pid: int) -> None:
        pids.append(pid)
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        adapters.run(profile, "x", workdir=workdir, on_start=interrupt)
    deadline = time.monotonic() + 10
    while _alive(pids[0]) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not _alive(pids[0]), "an interrupted run left its agent running"


def test_probe_runs_the_profile_once_in_its_own_workdir(cfg, tmp_path):
    profile = _install(cfg, "fake-probe", _profile_text("json"))
    result = adapters.probe(profile, tmp_path / "probe-dir")
    assert (tmp_path / "probe-dir").is_dir()
    assert f"Received {len(adapters.PROBE_PROMPT)} chars" in result.text
    assert result.native_session == "session-new-1"
    env = {**os.environ, "QUORUMGIT_DATA_DIR": str(cfg.data_dir)}
    cli = subprocess.run([sys.executable, "-m", "quorumgit", "adapter", "probe",
                          "fake-probe"], capture_output=True, text=True, env=env,
                         check=False)
    assert cli.returncode == 0, cli.stderr
    assert "replied in" in cli.stdout and "session reported" in cli.stdout


def test_reported_error_in_a_json_lines_result_is_a_failure(cfg):
    """error_path applies to the JSON-lines event the reply comes from."""
    profile = _install(cfg, "fake-jsonl-err", _profile_text(
        "jsonl", JSONL_RESULT.replace(
            'match = { type = "turn.completed" }',
            'match = { type = "turn.completed" }\nerror_path = "$.is_error"', 1)))
    started = json.dumps({"type": "thread.started", "thread_id": "t-1"})

    def done(text: str, is_error: bool) -> str:
        return json.dumps({"type": "turn.completed", "text": text, "is_error": is_error})

    failed = "\n".join([started, done("quota exhausted", True)])
    with pytest.raises(adapters.InvocationFailed, match="quota exhausted"):
        adapters.parse_output(profile, failed, out_file_text=None)
    # Only the event the reply is taken from counts: an earlier error event
    # followed by a successful final one is a success.
    recovered = "\n".join([started, done("retrying", True),
                           done("Answer.\nSTATUS: CONTINUE", False)])
    text, session = adapters.parse_output(profile, recovered, out_file_text=None)
    assert text == "Answer.\nSTATUS: CONTINUE" and session == "t-1"


# --------------------------------------------------------- instruction isolation

FORBID = ("AGENTS.md", "RULES.md", "INSTRUCTIONS.md")


def _isolated_text(home: Path, *, records: bool = True, extra: str = "",
                   record_text: str | None = None) -> str:
    env = {"FAKE_HOME": str(home), "FAKE_RECORD_DIR": str(home / "sessions")}
    if record_text is not None:
        env["FAKE_RECORD_TEXT"] = record_text
    env_set = ", ".join(f"{k} = '{v}'" for k, v in env.items())
    iso = f"[isolation]\nhome = '{home}'\nforbid = {_toml_list(list(FORBID))}\n" + extra
    if records:
        iso += ("records = ['sessions/rollout-{session}.jsonl']\n"
                "record_forbid = ['<user_instructions>', 'user_global']\n")
    return _profile_text("json", extra=f"[env]\nset = {{ {env_set} }}\n{iso}")


@pytest.fixture()
def iso_home(tmp_path) -> Path:
    home = tmp_path / "agent-home"
    home.mkdir()
    if os.name == "posix":
        os.chmod(home, 0o700)
    (home / "auth.json").write_text("{}", encoding="utf-8")
    return home


def test_isolated_profile_runs_and_checks_its_session_record(cfg, workdir, iso_home):
    profile = _install(cfg, "iso", _isolated_text(iso_home))
    assert profile.isolation is not None
    assert profile.isolation.forbid == FORBID
    assert adapters.check(profile) == []
    first = adapters.run(profile, "hello", workdir=workdir)
    assert first.native_session == "session-new-1"
    second = adapters.run(profile, "again", workdir=workdir, session=first.native_session)
    assert second.native_session == first.native_session


@pytest.mark.parametrize("where", ["AGENTS.md", "config/RULES.md", "rules/INSTRUCTIONS.md"])
def test_instruction_file_in_home_refuses_the_turn_before_it_starts(
        cfg, workdir, iso_home, where):
    target = iso_home / where
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("host instructions", encoding="utf-8")
    profile = _install(cfg, "iso", _isolated_text(iso_home))
    with pytest.raises(adapters.InstructionLeak, match="instruction file in isolation home"):
        adapters.run(profile, "hello", workdir=workdir)
    # Nothing ran: the agent never wrote a session record.
    assert not (iso_home / "sessions").exists()
    assert any(where.split("/")[-1] in p for p in adapters.check(profile))


def test_instruction_file_in_working_directory_refuses_the_turn(cfg, workdir, iso_home):
    (workdir / "AGENTS.md").write_text("project rules", encoding="utf-8")
    profile = _install(cfg, "iso", _isolated_text(iso_home))
    with pytest.raises(adapters.InstructionLeak, match="working directory"):
        adapters.run(profile, "hello", workdir=workdir)


def test_ignored_subtree_is_not_scanned(cfg, workdir, iso_home):
    vendor = iso_home / "skills" / ".system"
    vendor.mkdir(parents=True)
    (vendor / "AGENTS.md").write_text("vendor-shipped", encoding="utf-8")
    profile = _install(cfg, "iso", _isolated_text(iso_home, extra="ignore = ['skills/.system']\n"))
    assert adapters.run(profile, "hello", workdir=workdir).text
    (iso_home / "skills" / "AGENTS.md").write_text("user skill", encoding="utf-8")
    with pytest.raises(adapters.InstructionLeak):
        adapters.run(profile, "hello", workdir=workdir)


def test_injected_instructions_in_the_record_discard_the_reply(cfg, workdir, iso_home):
    profile = _install(cfg, "iso", _isolated_text(
        iso_home, record_text='{"base_instructions": "<user_instructions> NEXUS"}'))
    with pytest.raises(adapters.InstructionLeak, match="loaded host instructions"):
        adapters.run(profile, "hello", workdir=workdir)


def test_missing_session_record_fails_closed(cfg, workdir, iso_home):
    text = _isolated_text(iso_home).replace(
        "sessions/rollout-{session}.jsonl", "elsewhere/rollout-{session}.jsonl")
    profile = _install(cfg, "iso", text)
    with pytest.raises(adapters.InstructionLeak, match="no session record found"):
        adapters.run(profile, "hello", workdir=workdir)


def test_session_id_cannot_widen_the_record_glob(iso_home):
    iso = adapters.Isolation(home=iso_home, forbid=FORBID,
                             records=("rollout-{session}.jsonl",), record_forbid=("x",))
    (iso_home / "rollout-a.jsonl").write_text('{"type": "turn"}\n', encoding="utf-8")
    for bad in ("*", "../a", "a/b", "a..b", "a\n", None):
        with pytest.raises(adapters.InstructionLeak):
            adapters.verify_session_record(iso, bad)
    adapters.verify_session_record(iso, "a")


def test_isolation_check_without_records_only_scans_files(cfg, workdir, iso_home):
    profile = _install(cfg, "iso", _isolated_text(iso_home, records=False))
    assert profile.isolation is not None and profile.isolation.records == ()
    assert adapters.run(profile, "hello", workdir=workdir).text


@pytest.mark.parametrize(("extra", "message"), [
    ("home = 'relative/home'", "absolute path"),
    ("home = '{other}'", "value in env.set"),
    ("home = '{home}'", "list of strings"),
    ("home = '{home}'\nforbid = []", "plain file names"),
    ("home = '{home}'\nforbid = ['dir/AGENTS.md']", "plain file names"),
    ("home = '{home}'\nforbid = ['A.md']\nignore = ['../outside']", "without '..'"),
    ("home = '{home}'\nforbid = ['A.md']\nrecords = ['s/{{session}}.log']", "go together"),
    ("home = '{home}'\nforbid = ['A.md']\nrecord_forbid = ['x']", "go together"),
    ("home = '{home}'\nforbid = ['A.md']\nrecords = ['s/fixed.log']\nrecord_forbid = ['x']", "{session}"),
    ("home = '{home}'\nforbid = ['A.md']\nrecords = ['s/{{workdir}}-{{session}}']\nrecord_forbid = ['x']",
     "{session}"),
    ("home = '{home}'\nforbid = ['A.md']\nrecord_forbid = ['']\nrecords = ['s/{{session}}']", "empty marker"),
    ("home = '{home}'\nforbid = ['A.md']\nunexpected = 1", "unknown keys"),
])
def test_isolation_section_is_validated(tmp_path, extra, message):
    home = tmp_path / "h"
    body = extra.format(home=home, other=tmp_path / "other")
    text = _profile_text("json", extra=f"[env]\nset = {{ FAKE_HOME = '{home}' }}\n"
                                        f"[isolation]\n{body}\n")
    with pytest.raises(adapters.ProfileError, match=re.escape(message)):
        adapters.parse_profile("p", text)


def test_isolation_records_need_a_session_source(tmp_path):
    home = tmp_path / "h"
    text = (f"executable = '{sys.executable}'\nnew_session_args = []\n"
            "timeout_seconds = 5\n"
            f"[env]\nset = {{ FAKE_HOME = '{home}' }}\n"
            f"[isolation]\nhome = '{home}'\nforbid = ['A.md']\nrecords = ['{{session}}']\n"
            "record_forbid = ['x']\n"
            "[result]\nsource = 'stdout_json'\npath = '$.result'\n")
    with pytest.raises(adapters.ProfileError, match="needs a \\[session\\] source"):
        adapters.parse_profile("p", text)


def test_check_reports_missing_or_shared_isolation_home(cfg, tmp_path):
    home = tmp_path / "missing-home"
    profile = _install(cfg, "iso", _isolated_text(home))
    assert any("does not exist" in p for p in adapters.check(profile))
    if os.name == "posix":
        home.mkdir()
        os.chmod(home, 0o777)
        assert any("writable by other users" in p for p in adapters.check(profile))


def test_many_instruction_files_are_summarized(cfg, workdir, iso_home):
    for n in range(8):
        (iso_home / f"plugin-{n}").mkdir()
        (iso_home / f"plugin-{n}" / "AGENTS.md").write_text("x", encoding="utf-8")
    profile = _install(cfg, "iso", _isolated_text(iso_home))
    with pytest.raises(adapters.InstructionLeak, match="and 3 more$"):
        adapters.run(profile, "hello", workdir=workdir)


# ---------------------------------------------- QG-01..QG-07 regression tests


def _iso_profile_with_env(
    cfg,
    name: str,
    home: Path,
    extra_env: dict[str, str],
    *,
    mode: str = "json",
    records: list[str] | None = None,
    record_forbid: list[str] | None = None,
    extra_iso: str = "",
) -> adapters.Profile:
    env = {"FAKE_HOME": str(home), "FAKE_RECORD_DIR": str(home / "sessions"), **extra_env}
    env_set = ", ".join(f"{k} = '{v}'" for k, v in env.items())
    rec_list = records if records is not None else ["sessions/rollout-{session}.jsonl"]
    forbid_list = record_forbid if record_forbid is not None else ["<user_instructions>", "user_global"]
    iso = (
        f"[isolation]\nhome = '{home}'\nforbid = {_toml_list(list(FORBID))}\n"
        f"records = {_toml_list(rec_list)}\n"
        f"record_forbid = {_toml_list(forbid_list)}\n"
        + extra_iso
    )
    result_block = JSONL_RESULT if mode == "jsonl" else JSON_RESULT
    return _install(cfg, name, _profile_text(mode, result_block, extra=f"[env]\nset = {{ {env_set} }}\n{iso}"))


# --- QG-01: strict session identity matching, fail closed ---


def test_qg01_resume_mismatched_session_id_fails_closed(cfg, workdir, iso_home):
    p_first = _iso_profile_with_env(cfg, "qg01-a", iso_home, {})
    first = adapters.run(p_first, "turn 1", workdir=workdir)
    assert first.native_session == "session-new-1"
    # Even if session-other has a clean record, returning it on resume of session-new-1 must fail.
    p_drift = _iso_profile_with_env(
        cfg, "qg01-drift", iso_home,
        {"FAKE_REPORT_SESSION": "session-other", "FAKE_RECORD_SESSION": "session-other"},
    )
    with pytest.raises(adapters.InstructionLeak, match="returned different session id"):
        adapters.run(p_drift, "turn 2", workdir=workdir, session=first.native_session)


@pytest.mark.parametrize("env_override", [
    {"FAKE_NO_SESSION": "1"},
    {"FAKE_NO_SESSION": "1", "FAKE_NULL_SESSION": "1"},
    {"FAKE_REPORT_SESSION": ""},
])
def test_qg01_missing_or_empty_session_id_fails_closed(cfg, workdir, iso_home, env_override):
    p_init = _iso_profile_with_env(cfg, "qg01-init", iso_home, {})
    first = adapters.run(p_init, "init", workdir=workdir)

    p_fresh = _iso_profile_with_env(
        cfg, "qg01-miss-fresh", iso_home,
        {**env_override, "FAKE_RECORD_SESSION": "session-fresh-2"},
    )
    with pytest.raises(adapters.InstructionLeak, match="valid session id"):
        adapters.run(p_fresh, "fresh", workdir=workdir)

    p_res = _iso_profile_with_env(cfg, "qg01-miss-res", iso_home, env_override)
    with pytest.raises(adapters.InstructionLeak, match="valid session id"):
        adapters.run(p_res, "resume", workdir=workdir, session=first.native_session)


@pytest.mark.parametrize("raw_json", ["123", "true", '["s1"]', '{"id":"s1"}'])
def test_qg01_non_string_session_id_rejected_before_coercion(cfg, workdir, iso_home, raw_json):
    p = _iso_profile_with_env(cfg, "qg01-nonstr", iso_home, {"FAKE_REPORT_SESSION_JSON": raw_json})
    with pytest.raises(adapters.InstructionLeak, match="must be a string"):
        adapters.run(p, "hello", workdir=workdir)


def test_qg01_conflicting_jsonl_session_ids_rejected(cfg, workdir, iso_home):
    p = _iso_profile_with_env(
        cfg, "qg01-conflict", iso_home,
        {"FAKE_CONFLICT_SESSION": "session-conflict-2"},
        mode="jsonl",
    )
    with pytest.raises(adapters.InstructionLeak, match="conflicting session ids"):
        adapters.run(p, "hello", workdir=workdir)


def test_qg01_session_lost_still_raised_on_missing_session_stderr(cfg, workdir, iso_home):
    env = {"FAKE_HOME": str(iso_home), "FAKE_RECORD_DIR": str(iso_home / "sessions")}
    env_set = ", ".join(f"{k} = '{v}'" for k, v in env.items())
    iso = (
        '[session_lost]\nstderr_contains = ["no session found"]\n'
        f"[isolation]\nhome = '{iso_home}'\nforbid = {_toml_list(list(FORBID))}\n"
        "records = ['sessions/rollout-{session}.jsonl']\nrecord_forbid = ['x']\n"
    )
    p = _install(cfg, "qg01-lost", _profile_text("lost", extra=f"[env]\nset = {{ {env_set} }}\n{iso}"))
    with pytest.raises(adapters.SessionLost):
        adapters.run(p, "resume", workdir=workdir, session="session-gone-1")


# --- QG-02: pre/post snapshots with ownership verification ---


def test_qg02_fresh_session_claiming_preexisting_record_fails(cfg, workdir, iso_home):
    (iso_home / "sessions").mkdir()
    (iso_home / "sessions" / "rollout-session-new-1.jsonl").write_text(
        '{"type":"turn","agents_md":{}}\n', encoding="utf-8"
    )
    p = _iso_profile_with_env(cfg, "qg02-pre", iso_home, {"FAKE_SKIP_RECORD": "1"})
    with pytest.raises(adapters.InstructionLeak, match="pre-existing record"):
        adapters.run(p, "hello", workdir=workdir)


def test_qg02_resumed_session_unchanged_record_fails(cfg, workdir, iso_home):
    p_ok = _iso_profile_with_env(cfg, "qg02-ok", iso_home, {})
    first = adapters.run(p_ok, "turn 1", workdir=workdir)
    p_stale = _iso_profile_with_env(cfg, "qg02-stale", iso_home, {"FAKE_SKIP_RECORD": "1"})
    with pytest.raises(adapters.InstructionLeak, match="not updated during resumed turn"):
        adapters.run(p_stale, "turn 2", workdir=workdir, session=first.native_session)


def test_qg02_resumed_session_wal_only_update_establishes_freshness(iso_home):
    conv = iso_home / "conversations"
    conv.mkdir()
    db = conv / "sess-wal.db"
    wal = conv / "sess-wal.db-wal"
    db.write_bytes(b"SQLite format 3\x00clean-db")
    iso = adapters.Isolation(
        home=iso_home,
        forbid=FORBID,
        records=("conversations/{session}.db", "conversations/{session}.db-wal"),
        record_forbid=("user_global",),
    )
    before = adapters._snapshot_records(iso, "sess-wal")
    # Unchanged DB with no WAL fails resumed freshness.
    with pytest.raises(adapters.InstructionLeak, match="not updated"):
        adapters._verify_turn_record(iso, "sess-wal", before_snapshot=before, is_resume=True)
    # Creating a clean WAL while DB stays identical satisfies resumed freshness.
    wal.write_bytes(b"clean-wal-turn-2")
    adapters._verify_turn_record(iso, "sess-wal", before_snapshot=before, is_resume=True)


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership and permissions")
def test_qg02_foreign_owner_and_unsafe_record_permissions_rejected(iso_home, monkeypatch):
    rec = iso_home / "rollout-s1.jsonl"
    rec.write_text('{"type":"turn"}\n', encoding="utf-8")
    iso = adapters.Isolation(
        home=iso_home, forbid=FORBID,
        records=("rollout-{session}.jsonl",), record_forbid=("x",),
    )
    # World-writable record always rejected even under chmod 700 home.
    os.chmod(rec, 0o666)
    with pytest.raises(adapters.InstructionLeak, match="writable by other users"):
        adapters.verify_session_record(iso, "s1")

    # Group-writable record under group-traversable home (0750) rejected.
    os.chmod(iso_home, 0o750)
    os.chmod(rec, 0o660)
    with pytest.raises(adapters.InstructionLeak, match="writable by other users"):
        adapters.verify_session_record(iso, "s1")

    # Restore safe modes and verify foreign UID is rejected in both preflight and record check.
    os.chmod(iso_home, 0o700)
    os.chmod(rec, 0o600)
    monkeypatch.setattr(os, "geteuid", lambda: 999999)
    assert any("not owned" in p for p in adapters.isolation_problems(iso))
    with pytest.raises(adapters.InstructionLeak, match="not owned"):
        adapters.verify_session_record(iso, "s1")


# --- QG-03: exactly one primary record + optional associated WAL ---


def test_qg03_ambiguous_records_and_wal_rules(iso_home):
    sess_dir = iso_home / "sessions"
    sess_dir.mkdir()
    iso_codex = adapters.Isolation(
        home=iso_home, forbid=FORBID,
        records=("sessions/rollout-*-{session}.jsonl",), record_forbid=("bad",),
    )
    (sess_dir / "rollout-1-s1.jsonl").write_text('{"ok":1}\n', encoding="utf-8")
    adapters.verify_session_record(iso_codex, "s1")
    # Duplicate primary fails.
    (sess_dir / "rollout-2-s1.jsonl").write_text('{"ok":2}\n', encoding="utf-8")
    with pytest.raises(adapters.InstructionLeak, match="ambiguous"):
        adapters.verify_session_record(iso_codex, "s1")

    # Same file matched by two patterns is deduplicated and accepted.
    iso_dedup = adapters.Isolation(
        home=iso_home, forbid=FORBID,
        records=("sessions/rollout-1-{session}.jsonl", "sessions/*1-{session}.jsonl"),
        record_forbid=("bad",),
    )
    adapters.verify_session_record(iso_dedup, "s1")

    # DB + WAL combinations.
    conv = iso_home / "conv"
    conv.mkdir()
    iso_db = adapters.Isolation(
        home=iso_home, forbid=FORBID,
        records=("conv/{session}.db", "conv/{session}.db-wal"),
        record_forbid=("user_global",),
    )
    db = conv / "c1.db"
    wal = conv / "c1.db-wal"
    # Orphan WAL alone fails.
    wal.write_bytes(b"clean wal")
    with pytest.raises(adapters.InstructionLeak, match="orphaned WAL"):
        adapters.verify_session_record(iso_db, "c1")
    # DB + clean WAL passes.
    db.write_bytes(b"clean db")
    adapters.verify_session_record(iso_db, "c1")
    # Clean DB + contaminated WAL fails.
    wal.write_bytes(b"contains user_global here")
    with pytest.raises(adapters.InstructionLeak, match="loaded host instructions"):
        adapters.verify_session_record(iso_db, "c1")
    # Contaminated DB + clean WAL fails.
    wal.write_bytes(b"clean wal")
    db.write_bytes(b"contains user_global here")
    with pytest.raises(adapters.InstructionLeak, match="loaded host instructions"):
        adapters.verify_session_record(iso_db, "c1")


# --- QG-04: symlinks, unreadable dirs, ancestor scan ---


@pytest.mark.skipif(os.name != "posix", reason="POSIX symlinks and permissions")
def test_qg04_symlinks_unreadable_dirs_and_ancestors(tmp_path, iso_home, monkeypatch):
    iso = adapters.Isolation(home=iso_home, forbid=FORBID, ignore=("skills/.system",))

    # Documented regular login-file symlink is permitted.
    outside_auth = tmp_path / "real-auth.json"
    outside_auth.write_text('{"token":"x"}', encoding="utf-8")
    (iso_home / "auth.json").unlink()
    (iso_home / "auth.json").symlink_to(outside_auth)
    assert adapters.isolation_problems(iso) == []

    # Symlinked isolation home root is rejected.
    home_link = tmp_path / "home-link"
    home_link.symlink_to(iso_home)
    iso_link = adapters.Isolation(home=home_link, forbid=FORBID)
    assert any("must not be a symlink" in p for p in adapters.isolation_problems(iso_link))

    # Symlink replacing ignored subtree is rejected.
    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    (iso_home / "skills").mkdir()
    (iso_home / "skills" / ".system").symlink_to(outside_dir)
    assert any("directory symlink" in p for p in adapters.isolation_problems(iso))
    (iso_home / "skills" / ".system").unlink()

    # Dangling symlink with forbidden name is rejected.
    (iso_home / "AGENTS.md").symlink_to(tmp_path / "does-not-exist")
    assert any("instruction file" in p for p in adapters.isolation_problems(iso))
    (iso_home / "AGENTS.md").unlink()

    # Inherited instruction file in parent of workdir is rejected; sibling is fine.
    parent = tmp_path / "room-parent"
    wd = parent / "nested" / "room"
    sibling = parent / "other-room"
    wd.mkdir(parents=True)
    sibling.mkdir(parents=True)
    (sibling / "AGENTS.md").write_text("sibling only", encoding="utf-8")
    assert adapters.isolation_problems(iso, wd) == []
    (parent / "AGENTS.md").write_text("inherited!", encoding="utf-8")
    assert any("inherited instruction file" in p for p in adapters.isolation_problems(iso, wd))

    # Unreadable directory error surfaced via os.walk onerror.
    real_walk = os.walk

    def walk_with_err(top, *args, onerror=None, **kwargs):
        if onerror is not None:
            onerror(PermissionError(13, "Permission denied", str(Path(top) / "locked")))
        yield from real_walk(top, *args, onerror=onerror, **kwargs)

    monkeypatch.setattr(os, "walk", walk_with_err)
    assert any("unreadable directory" in p for p in adapters.isolation_problems(iso))


@pytest.mark.skipif(os.name != "posix", reason="POSIX symlinks")
def test_qg04_record_through_symlinked_parent_rejected(tmp_path, iso_home):
    outside = tmp_path / "outside-sessions"
    outside.mkdir()
    (outside / "rollout-s1.jsonl").write_text('{"ok":1}\n', encoding="utf-8")
    (iso_home / "sessions").symlink_to(outside)
    iso = adapters.Isolation(
        home=iso_home, forbid=FORBID,
        records=("sessions/rollout-{session}.jsonl",), record_forbid=("x",),
    )
    with pytest.raises(adapters.InstructionLeak, match="symlinked directory"):
        adapters.verify_session_record(iso, "s1")


# --- QG-05: literal home paths & strict session-ID validation ---


def test_qg05_home_with_glob_metacharacters_matched_literally(tmp_path):
    literal_home = tmp_path / "home[1]"
    neighbor_home = tmp_path / "home1"
    literal_home.mkdir()
    neighbor_home.mkdir()
    if os.name == "posix":
        os.chmod(literal_home, 0o700)
        os.chmod(neighbor_home, 0o700)
    # Clean record ONLY in neighbor_home must NOT satisfy literal_home's verification.
    (neighbor_home / "rollout-s1.jsonl").write_text('{"ok":1}\n', encoding="utf-8")
    iso = adapters.Isolation(
        home=literal_home, forbid=FORBID,
        records=("rollout-{session}.jsonl",), record_forbid=("x",),
    )
    with pytest.raises(adapters.InstructionLeak, match="no session record found"):
        adapters.verify_session_record(iso, "s1")
    (literal_home / "rollout-s1.jsonl").write_text('{"ok":1}\n', encoding="utf-8")
    adapters.verify_session_record(iso, "s1")


@pytest.mark.parametrize("bad_home", ["~/agent-home", "/tmp/$HOME/agent", "/tmp/a/../b"])
def test_qg05_non_literal_home_rejected_at_parse(bad_home):
    text = _profile_text(
        "json",
        extra=f"[env]\nset = {{ H = '{bad_home}' }}\n[isolation]\nhome = '{bad_home}'\nforbid = ['A.md']\n",
    )
    with pytest.raises(adapters.ProfileError, match="literal absolute path"):
        adapters.parse_profile("p", text)


def test_qg05_home_trailing_slash_normalized_against_env_set(tmp_path):
    home = tmp_path / "h"
    text = _profile_text(
        "json",
        extra=f"[env]\nset = {{ H = '{home}/' }}\n[isolation]\nhome = '{home}'\nforbid = ['A.md']\n",
    )
    prof = adapters.parse_profile("p", text)
    assert prof.isolation is not None and prof.isolation.home == home


def test_qg05_invalid_requested_resume_id_blocks_before_launch(cfg, workdir, iso_home):
    p = _iso_profile_with_env(cfg, "qg05-pre", iso_home, {})
    for bad in ("a..b", "s1\n", "../x", "a" * 129, ""):
        with pytest.raises(adapters.InstructionLeak, match="invalid requested session id"):
            adapters.run(p, "hello", workdir=workdir, session=bad)
    assert not (iso_home / "sessions").exists()
    # Boundary length 128 is accepted by validator.
    assert adapters._valid_session_id("a" * 128)
    assert not adapters._valid_session_id("a" * 129)


# --- QG-06: file types and bounded reads ---


@pytest.mark.skipif(os.name != "posix", reason="POSIX FIFO and symlinks")
def test_qg06_non_regular_records_and_bounded_reads(tmp_path, iso_home):
    iso = adapters.Isolation(
        home=iso_home, forbid=FORBID,
        records=("rec-{session}.dat",), record_forbid=("SECRET_MARKER",),
    )
    # Symlink record rejected.
    target = tmp_path / "real.dat"
    target.write_bytes(b"clean")
    (iso_home / "rec-sym.dat").symlink_to(target)
    with pytest.raises(adapters.InstructionLeak, match="must not be a symlink"):
        adapters.verify_session_record(iso, "sym")

    # Directory masquerading as record rejected.
    (iso_home / "rec-dir.dat").mkdir()
    with pytest.raises(adapters.InstructionLeak, match="not a regular file"):
        adapters.verify_session_record(iso, "dir")

    # FIFO rejected promptly without hanging.
    fifo = iso_home / "rec-fifo.dat"
    mkfifo = getattr(os, "mkfifo", None)
    assert mkfifo is not None
    mkfifo(fifo)
    t0 = time.monotonic()
    with pytest.raises(adapters.InstructionLeak, match="not a regular file"):
        adapters.verify_session_record(iso, "fifo")
    assert time.monotonic() - t0 < 2.0

    # Exact cap passes; cap + 1 fails closed.
    bounded = iso_home / "rec-cap.dat"
    bounded.write_bytes(b"a" * 1024)
    adapters._verify_turn_record(iso, "cap", max_bytes=1024)
    bounded.write_bytes(b"a" * 1025)
    with pytest.raises(adapters.InstructionLeak, match="exceeds 1024 byte limit"):
        adapters._verify_turn_record(iso, "cap", max_bytes=1024)

    # Marker straddling the 64 KiB read chunk boundary is detected.
    chunk_rec = iso_home / "rec-chunk.dat"
    pad = adapters._READ_CHUNK_BYTES - 5
    chunk_rec.write_bytes(b"x" * pad + b"SECRET_MARKER" + b"y" * 20)
    with pytest.raises(adapters.InstructionLeak, match="loaded host instructions"):
        adapters.verify_session_record(iso, "chunk")


# --- QG-07: bounded JSONL structural validation & marker parse rules ---


@pytest.mark.parametrize("bad_marker", ["line1\nline2", "line1\rline2"])
def test_qg07_newline_marker_rejected_at_parse(tmp_path, bad_marker):
    home = tmp_path / "h"
    text = _profile_text(
        "json",
        extra=(
            f"[env]\nset = {{ H = '{home}' }}\n"
            f"[isolation]\nhome = '{home}'\nforbid = ['A.md']\n"
            f"records = ['{{session}}.jsonl']\nrecord_forbid = [{json.dumps(bad_marker)}]\n"
        ),
    )
    with pytest.raises(adapters.ProfileError, match="must not contain newlines"):
        adapters.parse_profile("p", text)


def test_qg07_jsonl_structural_agents_md_and_escaped_markers(iso_home):
    iso = adapters.Isolation(
        home=iso_home, forbid=FORBID,
        records=("rollout-{session}.jsonl",),
        record_forbid=("<user_instructions>", '"agents_md":{"text"'),
    )
    # Empty agents_md passes.
    (iso_home / "rollout-clean.jsonl").write_text(
        '{"type": "turn_context", "payload": {"agents_md": {}}}\n', encoding="utf-8"
    )
    adapters.verify_session_record(iso, "clean")

    # Pretty/whitespace-varied populated agents_md caught structurally even when raw substring differs.
    (iso_home / "rollout-ws.jsonl").write_text(
        '{"type": "turn_context", "payload": {"agents_md": { "text" : "injected" }}}\n',
        encoding="utf-8",
    )
    with pytest.raises(adapters.InstructionLeak, match="non-empty agents_md"):
        adapters.verify_session_record(iso, "ws")

    # JSON-escaped marker caught after decoding.
    (iso_home / "rollout-esc.jsonl").write_text(
        '{"msg": "\\u003cuser_instructions\\u003e hidden"}\n', encoding="utf-8"
    )
    with pytest.raises(adapters.InstructionLeak, match="decoded markers"):
        adapters.verify_session_record(iso, "esc")

    # Malformed JSONL fails closed.
    (iso_home / "rollout-badjson.jsonl").write_text("not-json-at-all\n", encoding="utf-8")
    with pytest.raises(adapters.InstructionLeak, match="malformed JSONL"):
        adapters.verify_session_record(iso, "badjson")


def test_qg01_dispatcher_preserves_session_on_identity_mismatch(tmp_path, iso_home):
    """A rejected QG-01 mismatch fails the turn without advancing or resetting the seat's session."""
    from quorumgit import dispatcher, registry, rooms, store

    cfg = Config(data_dir=tmp_path / "data", agent=None)
    store.migrate(cfg)
    adapters.profiles_dir(cfg).mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(adapters.profiles_dir(cfg), 0o755)
    conn = store.connect(cfg)
    try:
        registry.add_agent(conn, "op")
        registry.set_agent_role(conn, "op", "operator", actor=None)
        registry.add_agent(conn, "agent-a")
        registry.add_agent(conn, "agent-b")

        _iso_profile_with_env(cfg, "p-a", iso_home, {})
        iso_home_b = tmp_path / "agent-home-b"
        iso_home_b.mkdir()
        if os.name == "posix":
            os.chmod(iso_home_b, 0o700)
        _iso_profile_with_env(cfg, "p-b", iso_home_b, {})

        rooms.create_room(
            conn, "r1", "check", owner="op",
            seats=[("agent-a", "p-a"), ("agent-b", "p-b")],
        )
        rooms.post(conn, "r1", "start", author="op")
        conn.commit()

        disp = dispatcher.Dispatcher(cfg, base_env=dict(os.environ))
        disp.acquire()
        try:
            r1 = disp.step()
            assert r1 is not None and r1.outcome == "completed"
            r2 = disp.step()
            assert r2 is not None and r2.outcome == "completed"
            sessions_before = {
                p["agent"]: p["native_session"] for p in rooms.show(conn, "r1")["participants"]
            }
            assert sessions_before["agent-a"] == "session-new-1"

            # Swap agent-a's profile to report a different session id on resume.
            _iso_profile_with_env(
                cfg, "p-a", iso_home,
                {"FAKE_REPORT_SESSION": "session-hijack", "FAKE_RECORD_SESSION": "session-hijack"},
            )
            r3 = disp.step()
            assert r3 is not None and r3.outcome == "retry"
            assert "different session id" in r3.detail
            # Seat session must remain unchanged (neither hijacked nor cleared as SessionLost).
            sessions_after = {
                p["agent"]: p["native_session"] for p in rooms.show(conn, "r1")["participants"]
            }
            assert sessions_after["agent-a"] == "session-new-1"
        finally:
            disp.release()
            disp.conn.close()
    finally:
        conn.close()
        store.destroy(cfg)


# --- Adjudicated re-review regression tests (B-01..B-10, Copilot B-1) ---


def test_b01_mixed_null_missing_and_duplicate_key_session_ids_rejected(cfg, iso_home):
    p_jsonl = _iso_profile_with_env(cfg, "b01-jsonl", iso_home, {}, mode="jsonl")
    p_json = _iso_profile_with_env(cfg, "b01-json", iso_home, {}, mode="json")
    done_line = json.dumps({"type": "turn.completed", "text": "ok\nSTATUS: CONTINUE"})

    # Null session id followed by valid id in matching JSONL events must fail closed.
    null_then_valid = (
        '{"type": "thread.started", "thread_id": null}\n'
        '{"type": "thread.started", "thread_id": "s1"}\n'
        f"{done_line}"
    )
    with pytest.raises(adapters.InstructionLeak, match="missing"):
        adapters.parse_output(p_jsonl, null_then_valid, out_file_text=None)

    # Missing session id followed by valid id must fail closed.
    missing_then_valid = (
        '{"type": "thread.started"}\n'
        '{"type": "thread.started", "thread_id": "s1"}\n'
        f"{done_line}"
    )
    with pytest.raises(adapters.InstructionLeak, match="missing"):
        adapters.parse_output(p_jsonl, missing_then_valid, out_file_text=None)

    # Duplicate JSON keys in JSONL session event must fail closed.
    dup_jsonl = (
        '{"type": "thread.started", "thread_id": "other", "thread_id": "s1"}\n'
        f"{done_line}"
    )
    with pytest.raises(adapters.InstructionLeak, match="duplicate JSON key"):
        adapters.parse_output(p_jsonl, dup_jsonl, out_file_text=None)

    # Duplicate JSON keys in stdout_json session output must fail closed.
    dup_json = '{"result": "ok\\nSTATUS: CONTINUE", "is_error": false, "session_id": "other", "session_id": "s1"}'
    with pytest.raises(adapters.InstructionLeak, match="duplicate JSON key"):
        adapters.parse_output(p_json, dup_json, out_file_text=None)

    # Oversized numeric session id (> Python's 4,300-digit int limit) must fail closed,
    # never be silently discarded as an interleaved non-JSON line.
    huge_int = "1" * 4301
    huge_jsonl = (
        f'{{"type": "thread.started", "thread_id": {huge_int}}}\n'
        '{"type": "thread.started", "thread_id": "s1"}\n'
        f"{done_line}"
    )
    with pytest.raises(adapters.InstructionLeak, match="invalid JSONL event"):
        adapters.parse_output(p_jsonl, huge_jsonl, out_file_text=None)

    huge_json = (
        f'{{"result": "ok\\nSTATUS: CONTINUE", "is_error": false, "session_id": {huge_int}}}'
    )
    with pytest.raises(adapters.InstructionLeak, match="invalid JSON output"):
        adapters._extract_session_strict(p_json.session, huge_json)
    with pytest.raises(adapters.InvocationFailed):
        adapters.parse_output(p_json, huge_json, out_file_text=None)


def test_b02_snapshot_failure_metadata_only_zero_wal_and_rename_rejected(iso_home, monkeypatch):
    conv = iso_home / "conv"
    conv.mkdir()
    db = conv / "s1.db"
    wal = conv / "s1.db-wal"
    db.write_bytes(b"SQLite format 3\x00initial")
    iso = adapters.Isolation(
        home=iso_home,
        forbid=FORBID,
        records=("conv/{session}.db", "conv/{session}.db-wal"),
        record_forbid=("user_global",),
    )

    # 1. Snapshot open error must fail closed (never produce digest=None).
    real_open = os.open

    def deny_open(path, flags, *args, **kwargs):
        if Path(path) == db:
            raise PermissionError(13, "Permission denied", str(path))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", deny_open)
    with pytest.raises(adapters.InstructionLeak, match="cannot open"):
        adapters._snapshot_records(iso, "s1")
    monkeypatch.setattr(os, "open", real_open)

    before = adapters._snapshot_records(iso, "s1")

    # 2. Metadata/timestamp-only change does not establish resumed freshness.
    st = db.stat()
    os.utime(db, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    with pytest.raises(adapters.InstructionLeak, match="not updated during resumed turn"):
        adapters._verify_turn_record(iso, "s1", before_snapshot=before, is_resume=True)

    # 3. Creating a zero-byte WAL alongside an unchanged primary does not establish freshness.
    wal.write_bytes(b"")
    with pytest.raises(adapters.InstructionLeak, match="not updated during resumed turn"):
        adapters._verify_turn_record(iso, "s1", before_snapshot=before, is_resume=True)
    wal.unlink()

    # 4. Renaming a pre-existing snapshotted primary to a new session name fails fresh verification.
    before_fresh = adapters._snapshot_records(iso, None)
    renamed = conv / "s-renamed.db"
    os.replace(db, renamed)
    with pytest.raises(adapters.InstructionLeak, match="reused pre-existing record inode"):
        adapters._verify_turn_record(iso, "s-renamed", before_snapshot=before_fresh, is_resume=False)


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits")
def test_b03_other_traversable_home_rejects_group_writable_record(iso_home):
    rec = iso_home / "rollout-s1.jsonl"
    rec.write_text('{"type":"turn"}\n', encoding="utf-8")
    iso = adapters.Isolation(
        home=iso_home, forbid=FORBID,
        records=("rollout-{session}.jsonl",), record_forbid=("x",),
    )
    # 0700 home permits 0660 UPG-umask child.
    os.chmod(iso_home, 0o700)
    os.chmod(rec, 0o660)
    adapters.verify_session_record(iso, "s1")

    # 0701 home (S_IXOTH traversable) MUST reject 0660 child.
    os.chmod(iso_home, 0o701)
    with pytest.raises(adapters.InstructionLeak, match="writable by other users"):
        adapters.verify_session_record(iso, "s1")


def test_b04_wal_and_directory_inspection_errors_fail_closed(iso_home, monkeypatch):
    conv = iso_home / "conv"
    conv.mkdir()
    db = conv / "s1.db"
    wal = conv / "s1.db-wal"
    db.write_bytes(b"clean db")
    wal.write_bytes(b"contains user_global")
    iso = adapters.Isolation(
        home=iso_home,
        forbid=FORBID,
        records=("conv/{session}.db", "conv/{session}.db-wal"),
        record_forbid=("user_global",),
    )

    real_lstat = os.lstat

    def deny_wal_lstat(path, *args, **kwargs):
        if Path(path) == wal:
            raise PermissionError(13, "Permission denied", str(path))
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", deny_wal_lstat)
    with pytest.raises(adapters.InstructionLeak, match="cannot inspect record path"):
        adapters.verify_session_record(iso, "s1")
    with pytest.raises(adapters.InstructionLeak, match="cannot inspect record path"):
        adapters._snapshot_records(iso, "s1")
    monkeypatch.setattr(os, "lstat", real_lstat)

    # Wildcard pattern over unreadable directory also fails closed.
    iso_wild = adapters.Isolation(
        home=iso_home, forbid=FORBID,
        records=("conv/*-{session}.jsonl",), record_forbid=("x",),
    )
    real_scandir = os.scandir

    def deny_scandir(path, *args, **kwargs):
        if Path(path) == conv:
            raise PermissionError(13, "Permission denied", str(path))
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", deny_scandir)
    with pytest.raises(adapters.InstructionLeak, match="cannot scan record directory"):
        adapters.verify_session_record(iso_wild, "s1")


@pytest.mark.skipif(os.name != "posix", reason="POSIX symlinks and permissions")
def test_b05_inaccessible_and_dangling_symlinks_fail_closed(tmp_path, iso_home):
    iso = adapters.Isolation(home=iso_home, forbid=FORBID)

    # Inaccessible directory behind a 0000 parent must fail preflight.
    private = tmp_path / "outside" / "private"
    secret_dir = private / "directory"
    secret_dir.mkdir(parents=True)
    link = iso_home / "redirect"
    link.symlink_to(secret_dir)
    os.chmod(private, 0o000)
    try:
        probs = adapters.isolation_problems(iso)
        assert any("unverifiable symlink" in p for p in probs), probs
    finally:
        os.chmod(private, 0o700)
        link.unlink()

    # Dangling non-forbidden symlink also fails closed.
    dangling = iso_home / "dangling-link"
    dangling.symlink_to(tmp_path / "never-existed")
    probs = adapters.isolation_problems(iso)
    assert any("unverifiable symlink" in p for p in probs), probs


def test_b06_case_insensitive_forbidden_and_reparse_points(tmp_path, iso_home, monkeypatch):
    iso = adapters.Isolation(home=iso_home, forbid=FORBID)

    # Lowercase variant of AGENTS.md caught in home, workdir, and ancestor.
    (iso_home / "agents.md").write_text("sneaky", encoding="utf-8")
    assert any("instruction file" in p for p in adapters.isolation_problems(iso))
    (iso_home / "agents.md").unlink()

    parent = tmp_path / "case-parent"
    wd = parent / "room"
    wd.mkdir(parents=True)
    (wd / "agents.md").write_text("sneaky", encoding="utf-8")
    assert any("instruction file in working directory" in p for p in adapters.isolation_problems(iso, wd))
    (wd / "agents.md").unlink()

    (parent / "agents.md").write_text("sneaky ancestor", encoding="utf-8")
    assert any("inherited instruction file" in p for p in adapters.isolation_problems(iso, wd))
    (parent / "agents.md").unlink()

    # Simulated Windows reparse point (junction) on subdir and record parent rejected cross-platform.
    sub = iso_home / "sessions"
    sub.mkdir()
    rec = sub / "rollout-s1.jsonl"
    rec.write_text('{"ok":1}\n', encoding="utf-8")
    iso_rec = adapters.Isolation(
        home=iso_home, forbid=FORBID,
        records=("sessions/rollout-{session}.jsonl",), record_forbid=("x",),
    )

    real_lstat = os.lstat

    class _FakeReparseStat:
        def __init__(self, inner: os.stat_result) -> None:
            self._inner = inner
            self.st_file_attributes = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT
            self.st_reparse_tag = 0xA0000003  # IO_REPARSE_TAG_MOUNT_POINT

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

    def fake_lstat(path, *args, **kwargs):
        st = real_lstat(path, *args, **kwargs)
        if Path(path) == sub:
            return _FakeReparseStat(st)
        return st

    monkeypatch.setattr(os, "lstat", fake_lstat)
    assert any("directory symlink" in p for p in adapters.isolation_problems(iso_rec))
    with pytest.raises(adapters.InstructionLeak, match="symlinked directory"):
        adapters.verify_session_record(iso_rec, "s1")


@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows NTFS directory junction")
def test_b06_windows_native_directory_junction_rejected(tmp_path, iso_home):
    outside = tmp_path / "outside-target"
    outside.mkdir()
    (outside / "rollout-s1.jsonl").write_text('{"ok":1}\n', encoding="utf-8")
    junction = iso_home / "sessions"
    res = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
        capture_output=True, text=True, check=False,
    )
    assert res.returncode == 0, res.stderr
    iso = adapters.Isolation(
        home=iso_home, forbid=FORBID,
        records=("sessions/rollout-{session}.jsonl",), record_forbid=("x",),
    )
    assert any("directory symlink" in p for p in adapters.isolation_problems(iso))
    with pytest.raises(adapters.InstructionLeak, match="symlinked directory"):
        adapters.verify_session_record(iso, "s1")


def test_b07_env_set_parent_traversal_rejected_before_normpath(tmp_path):
    home = tmp_path / "home"
    traversed = f"{tmp_path}/link/../home"
    text = _profile_text(
        "json",
        extra=(
            f"[env]\nset = {{ H = '{traversed}' }}\n"
            f"[isolation]\nhome = '{home}'\nforbid = ['A.md']\n"
        ),
    )
    with pytest.raises(adapters.ProfileError, match="value in env.set"):
        adapters.parse_profile("p", text)


def test_b08_mid_read_in_place_and_replacement_modification_rejected(iso_home, monkeypatch):
    iso = adapters.Isolation(
        home=iso_home, forbid=FORBID,
        records=("rec-{session}.dat",), record_forbid=("BAD",),
    )
    rec = iso_home / "rec-inplace.dat"
    rec.write_bytes(b"ok!")

    real_read = os.read
    rewritten = False

    def mutate_in_place(fd: int, n: int) -> bytes:
        nonlocal rewritten
        chunk = real_read(fd, n)
        if chunk and not rewritten:
            rewritten = True
            before_st = rec.stat()
            with open(rec, "r+b") as fh:
                fh.seek(0)
                fh.write(b"BAD")
            # Ensure mtime advances even on filesystems with coarse timestamp resolution.
            after_st = rec.stat()
            if after_st.st_mtime_ns == before_st.st_mtime_ns:
                os.utime(rec, ns=(after_st.st_atime_ns, before_st.st_mtime_ns + 1_000_000_000))
        return chunk

    monkeypatch.setattr(os, "read", mutate_in_place)
    with pytest.raises(adapters.InstructionLeak, match="changed during verification"):
        adapters.verify_session_record(iso, "inplace")
    monkeypatch.setattr(os, "read", real_read)

    # Atomic path replacement during read is also rejected.
    rec2 = iso_home / "rec-replace.dat"
    rec2.write_bytes(b"ok!")
    if os.name == "posix":
        replaced = False

        def replace_mid_read(fd: int, n: int) -> bytes:
            nonlocal replaced
            chunk = real_read(fd, n)
            if chunk and not replaced:
                replaced = True
                alt = iso_home / "rec-alt.tmp"
                alt.write_bytes(b"BAD")
                os.replace(alt, rec2)
            return chunk

        monkeypatch.setattr(os, "read", replace_mid_read)
        with pytest.raises(adapters.InstructionLeak, match="changed during verification"):
            adapters.verify_session_record(iso, "replace")
    else:
        # Windows prevents os.replace over an open handle; verify inode-change detection directly.
        real_lstat = os.lstat
        read_happened = False

        class _SwappedInodeStat:
            def __init__(self, inner: os.stat_result) -> None:
                self._inner = inner
                self.st_ino = inner.st_ino + 1

            def __getattr__(self, name: str):
                return getattr(self._inner, name)

        def track_read(fd: int, n: int) -> bytes:
            nonlocal read_happened
            chunk = real_read(fd, n)
            if chunk:
                read_happened = True
            return chunk

        def swapped_lstat(path, *args, **kwargs):
            st = real_lstat(path, *args, **kwargs)
            if read_happened and Path(path) == rec2:
                return _SwappedInodeStat(st)
            return st

        monkeypatch.setattr(os, "read", track_read)
        monkeypatch.setattr(os, "lstat", swapped_lstat)
        with pytest.raises(adapters.InstructionLeak, match="changed during verification"):
            adapters.verify_session_record(iso, "replace")


def test_b09_filesystem_errors_wrapped_as_instruction_leak(iso_home, monkeypatch):
    iso = adapters.Isolation(
        home=iso_home, forbid=FORBID,
        records=("rec-{session}.dat",), record_forbid=("BAD",),
    )
    rec = iso_home / "rec-s1.dat"
    rec.write_bytes(b"clean")

    # os.fstat failure becomes InstructionLeak with OSError cause (and close error does not mask it).
    real_fstat = os.fstat
    real_close = os.close

    def fail_fstat(fd: int):
        raise OSError(5, "simulated fstat I/O error")

    def fail_close(fd: int):
        real_close(fd)
        raise OSError(5, "simulated close error")

    monkeypatch.setattr(os, "fstat", fail_fstat)
    monkeypatch.setattr(os, "close", fail_close)
    with pytest.raises(adapters.InstructionLeak, match="cannot stat open session record") as exc_info:
        adapters.verify_session_record(iso, "s1")
    assert isinstance(exc_info.value.__cause__, OSError)

    # Close failure alone (when body succeeds) also becomes InstructionLeak.
    monkeypatch.setattr(os, "fstat", real_fstat)
    with pytest.raises(adapters.InstructionLeak, match="error closing session record") as exc_info2:
        adapters.verify_session_record(iso, "s1")
    assert isinstance(exc_info2.value.__cause__, OSError)
    monkeypatch.setattr(os, "close", real_close)

    # Home lstat failure inside _verify_turn_record becomes InstructionLeak.
    real_lstat = os.lstat

    def fail_home_lstat(path, *args, **kwargs):
        if Path(path) == iso_home:
            raise OSError(13, "simulated home lstat error")
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", fail_home_lstat)
    with pytest.raises(adapters.InstructionLeak, match="cannot inspect home") as exc_info3:
        adapters.verify_session_record(iso, "s1")
    assert isinstance(exc_info3.value.__cause__, OSError)


def test_b10_and_copilot_b1_strict_jsonl_and_unicode_line_separators(iso_home):
    iso = adapters.Isolation(
        home=iso_home, forbid=FORBID,
        records=("rollout-{session}.jsonl",),
        record_forbid=("<user_instructions>",),
    )

    # Duplicate key concealing populated agents_md must fail closed.
    (iso_home / "rollout-dup.jsonl").write_text(
        '{"agents_md": {"text": "host"}, "agents_md": {}}\n', encoding="utf-8"
    )
    with pytest.raises(adapters.InstructionLeak, match="duplicate JSON key"):
        adapters.verify_session_record(iso, "dup")

    # Nonstandard JSON constants (NaN / Infinity) must fail closed.
    (iso_home / "rollout-nan.jsonl").write_text('{"n": NaN}\n', encoding="utf-8")
    with pytest.raises(adapters.InstructionLeak, match="nonstandard JSON constant"):
        adapters.verify_session_record(iso, "nan")

    # Excessive nesting (including 1,100 nested arrays) must raise InstructionLeak, not RecursionError.
    deep_payload = '{"a":' + "[" * 1100 + "]" * 1100 + "}\n"
    (iso_home / "rollout-deep.jsonl").write_text(deep_payload, encoding="utf-8")
    with pytest.raises(adapters.InstructionLeak, match="nesting depth"):
        adapters.verify_session_record(iso, "deep")

    # Escaped marker hidden in a JSON object key must be caught.
    (iso_home / "rollout-key.jsonl").write_text(
        '{"\\u003cuser_instructions\\u003e": "ok"}\n', encoding="utf-8"
    )
    with pytest.raises(adapters.InstructionLeak, match="decoded markers"):
        adapters.verify_session_record(iso, "key")

    # Copilot B-1: valid JSONL with raw U+2028 and U+0085 inside strings must be accepted.
    (iso_home / "rollout-unicode.jsonl").write_text(
        '{"type": "msg", "text": "line\u2028sep and \u0085nel"}\r\n', encoding="utf-8"
    )
    adapters.verify_session_record(iso, "unicode")


# ------------------------------------------- Wave 2 PR #51 regressions


def test_pr51_stdout_failure_never_exposes_raw_prompts_replies_or_secrets(cfg, workdir):
    profile = _install(cfg, "fake-jsonfail", _profile_text("jsonfail"))

    # Arbitrary non-error JSON with echoed prompt must not leak canary or misclassify.
    env_prompt = {
        **os.environ,
        "FAKE_JSONFAIL_STDOUT": json.dumps(
            {"prompt": "usage limit reached PRIVATE_CANARY sk-ant-secret1234567890"}
        ),
    }
    with pytest.raises(adapters.InvocationFailed) as exc1:
        adapters.run(profile, "x", workdir=workdir, base_env=env_prompt)
    msg1 = str(exc1.value)
    assert "unclassified_error" in msg1
    assert "PRIVATE_CANARY" not in msg1
    assert "sk-ant-secret" not in msg1

    # Structured error JSON with unrecognized text must not leak raw error message.
    env_unknown_err = {
        **os.environ,
        "FAKE_JSONFAIL_STDOUT": json.dumps({
            "type": "result",
            "is_error": True,
            "session_id": "12345678-1234-1234-1234-1234567890ab",
            "result": "weird provider text PRIVATE_CANARY user@example.com sk-ant-secret1234567890",
        }),
    }
    with pytest.raises(adapters.InvocationFailed) as exc2:
        adapters.run(profile, "x", workdir=workdir, base_env=env_unknown_err)
    msg2 = str(exc2.value)
    assert "unclassified_error" in msg2
    for secret in ("PRIVATE_CANARY", "user@example.com", "sk-ant-secret", "12345678-1234"):
        assert secret not in msg2

    # Exit-0 reported error (`parse_output`) must also never leak raw error details.
    with pytest.raises(adapters.InvocationFailed) as exc3:
        adapters.parse_output(
            profile,
            json.dumps({
                "type": "result",
                "is_error": True,
                "result": "internal text PRIVATE_CANARY Bearer secret_token_xyz99",
            }),
            out_file_text=None,
        )
    msg3 = str(exc3.value)
    assert "unclassified_error" in msg3
    assert "PRIVATE_CANARY" not in msg3
    assert "secret_token_xyz99" not in msg3

    # Plain non-JSON stdout with sensitive text must not leak into InvocationFailed.
    env_plain = {**os.environ, "FAKE_JSONFAIL_STDOUT": "partial reply PRIVATE_CANARY"}
    with pytest.raises(adapters.InvocationFailed) as exc4:
        adapters.run(profile, "x", workdir=workdir, base_env=env_plain)
    msg4 = str(exc4.value)
    assert "unclassified_error" in msg4
    assert "PRIVATE_CANARY" not in msg4

    # Unclassified stderr with credentials (Basic auth, quoted JSON tokens, Bearer,
    # env vars, emails) must never expose raw stderr anywhere in failure reporting.
    crash_profile = _install(cfg, "fake-crash-redact", _profile_text("crash"))
    env_crash = {
        **os.environ,
        "FAKE_CRASH_STDERR": (
            'Authorization: Basic YWxpY2U6c2VjcmV0 {"token":"PRIVATE_CANARY"} '
            "ops@example.com Bearer eyJhbGciOiJIUzI1NiJ9.abcdefghijkl.mnopqr "
            "ANTHROPIC_API_KEY=sk-ant-secret9876543210"
        ),
    }
    with pytest.raises(adapters.InvocationFailed) as exc5:
        adapters.run(crash_profile, "x", workdir=workdir, base_env=env_crash)
    msg5 = str(exc5.value)
    assert "unclassified_error: CLI exited with error (stderr omitted)" in msg5
    for secret in (
        "YWxpY2U6c2VjcmV0",
        "PRIVATE_CANARY",
        "ops@example.com",
        "eyJhbGciOi",
        "sk-ant-secret9876543210",
        "Authorization",
    ):
        assert secret not in msg5


def test_pr51_unclassified_stderr_credentials_never_reach_db_audit_logs_or_alerts(
    cfg, capsys, monkeypatch
):
    from quorumgit import audit, cli, dispatcher, rooms, store
    from tests.conftest import ensure_agent

    _install(cfg, "claude-code", _profile_text("crash"))
    store.migrate(cfg)
    with store.session(cfg) as conn:
        ensure_agent(conn, "owner", "operator")
        ensure_agent(conn, "seat-a")
        ensure_agent(conn, "seat-b")
        rooms.set_room_creator(conn, "owner", allowed=True, actor="owner")
        rooms.create_room(
            conn,
            "stderr-leak-check",
            "brief",
            owner="owner",
            seats=[("seat-a", "claude-code"), ("seat-b", "manual")],
            max_attempts=1,
        )
        rooms.post(conn, "stderr-leak-check", "prompt", author="owner")
        conn.commit()

    monkeypatch.setenv(
        "FAKE_CRASH_STDERR",
        'Authorization: Basic YWxpY2U6c2VjcmV0 {"token":"PRIVATE_CANARY"}',
    )
    logs: list[str] = []
    disp = dispatcher.Dispatcher(cfg, holder="test-holder", log=logs.append)
    try:
        disp.acquire()
        turn = disp.step("stderr-leak-check")
        assert turn is not None
        assert turn.outcome == "failed"
        assert "unclassified_error: CLI exited with error (stderr omitted)" in turn.detail
        for secret in ("YWxpY2U6c2VjcmV0", "PRIVATE_CANARY", "Basic"):
            assert secret not in turn.detail
    finally:
        disp.release()
        disp.close()

    with store.session(cfg) as conn:
        delivery_err = conn.execute(
            "SELECT error FROM room_deliveries ORDER BY id DESC LIMIT 1"
        ).fetchone()[0]
        assert "unclassified_error: CLI exited with error (stderr omitted)" in delivery_err
        for secret in ("YWxpY2U6c2VjcmV0", "PRIVATE_CANARY", "Basic"):
            assert secret not in delivery_err

        for event in audit.events(conn, limit=50):
            detail_json = json.dumps(event["detail"])
            for secret in ("YWxpY2U6c2VjcmV0", "PRIVATE_CANARY", "Basic"):
                assert secret not in detail_json

    log_text = "\n".join(logs)
    assert "unclassified_error: CLI exited with error (stderr omitted)" in log_text
    for secret in ("YWxpY2U6c2VjcmV0", "PRIVATE_CANARY", "Basic"):
        assert secret not in log_text

    monkeypatch.setenv("QUORUMGIT_DATA_DIR", str(cfg.data_dir))
    rc = cli.main(["room", "alerts"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "unclassified_error: CLI exited with error (stderr omitted)" in out
    for secret in ("YWxpY2U6c2VjcmV0", "PRIVATE_CANARY", "Basic"):
        assert secret not in out


def test_pr51_jsonl_failure_classification_is_linear_time():
    profile = adapters.parse_profile(
        "jsonl-perf",
        (
            f"executable = '{sys.executable}'\n"
            f"new_session_args = {_toml_list([FAKE, '--mode', 'jsonl'])}\n"
            "timeout_seconds = 5\n"
            "[result]\nsource = 'stdout_jsonl'\npath = '$.text'\n"
            "[session]\nsource = 'none'\n"
        ),
    )
    lines = [json.dumps({"type": "progress", "seq": i}) for i in range(4000)]
    lines.append(json.dumps({"type": "error", "error": "weekly usage limit reached"}))
    stdout = "\n".join(lines)
    started = time.monotonic()
    detail = adapters._failure_detail("", stdout, profile=profile)
    elapsed = time.monotonic() - started
    assert detail == "usage_limit: quota exhausted or usage limit reached"
    assert elapsed < 1.0, f"JSONL failure classification too slow: {elapsed:.3f}s"


def test_pr51_long_trailing_metadata_and_uuid_session_survive_room_alerts(
    cfg, workdir, capsys, monkeypatch
):
    from quorumgit import audit, cli, rooms, store
    from tests.conftest import ensure_agent

    profile = _install(cfg, "claude-code", _profile_text("jsonfail"))
    uuid_session = "12345678-1234-4321-8765-1234567890ab"
    payload = json.dumps({
        "type": "result",
        "is_error": True,
        "session_id": uuid_session,
        "result": "weekly usage limit reached for user@example.com PRIVATE_CANARY",
        "trailing_metadata": "m" * 1000,
    })
    with pytest.raises(adapters.InvocationFailed) as exc_info:
        adapters.run(
            profile,
            "x",
            workdir=workdir,
            base_env={**os.environ, "FAKE_JSONFAIL_STDOUT": payload},
        )
    err_msg = str(exc_info.value)
    assert "usage_limit: quota exhausted or usage limit reached" in err_msg
    for secret in ("PRIVATE_CANARY", "user@example.com", uuid_session, "mmmm"):
        assert secret not in err_msg

    # Verify persistence through rooms.fail(), audit log, and `quorumgit room alerts` 120-char output.
    store.migrate(cfg)
    with store.session(cfg) as conn:
        ensure_agent(conn, "owner", "operator")
        ensure_agent(conn, "seat-a")
        ensure_agent(conn, "seat-b")
        rooms.set_room_creator(conn, "owner", allowed=True, actor="owner")
        rooms.create_room(
            conn,
            "alert-check",
            "brief",
            owner="owner",
            seats=[("seat-a", "manual"), ("seat-b", "manual")],
            max_attempts=1,
        )
        rooms.post(conn, "alert-check", "prompt", author="owner")
        claimed = rooms.claim(conn, "alert-check", claimed_by="test-dispatcher", lease_seconds=60)
        assert claimed is not None
        rooms.fail(conn, claimed["id"], fence=claimed["fence"], error=err_msg)
        conn.commit()

        delivery_err = conn.execute(
            "SELECT error FROM room_deliveries WHERE id = ?", (claimed["id"],)
        ).fetchone()[0]
        assert "usage_limit: quota exhausted or usage limit reached" in delivery_err
        assert "PRIVATE_CANARY" not in delivery_err
        assert uuid_session not in delivery_err

        for event in audit.events(conn, limit=50):
            detail_json = json.dumps(event["detail"])
            assert "PRIVATE_CANARY" not in detail_json
            assert "user@example.com" not in detail_json
            assert uuid_session not in detail_json

    monkeypatch.setenv("QUORUMGIT_DATA_DIR", str(cfg.data_dir))
    rc = cli.main(["room", "alerts"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "usage_limit: quota exhausted or usage limit reached" in out
    assert "PRIVATE_CANARY" not in out
    assert uuid_session not in out
    assert "alert-check" in out


@pytest.mark.parametrize(
    "line",
    [
        '{"type":"instructions"}',
        '{"type": "instructions"}',
        '{"type" : "instructions"}',
        '{"Type": "instructions"}',
        '{"TYPE": "INSTRUCTIONS"}',
        '{"type": "\\u0069nstructions"}',
        '{"a":[{"t\\u0079pe" : "\\u0069NsTructions"}]}',
        '{"type": "user", "attachment": {"type": "instructions"}}',
        '{"type": "user", "attachments": [{"Type": "instructions"}]}',
        '{"type": "INSTRUCTIONS"}',
        '{"k": "v"}',
        '{"k": "V"}',
        '{"K": "v"}',
        '{"a": [{"K": "\\u0056"}]}',
    ],
)
def test_pr51_structural_instruction_attachment_detection_across_serializations(iso_home, line):
    iso = adapters.Isolation(
        home=iso_home,
        forbid=FORBID,
        records=("projects/*/{session}.jsonl",),
        record_forbid=(
            '"type":"instructions"',
            '"k":"v"',
            "Codebase and user instructions are shown below",
            "These instructions OVERRIDE any default behavior",
        ),
    )
    proj = iso_home / "projects" / "work"
    proj.mkdir(parents=True)
    (proj / "sess1.jsonl").write_text(line + "\n", encoding="utf-8")
    with pytest.raises(adapters.InstructionLeak):
        adapters.verify_session_record(iso, "sess1")


def test_pr51_claude_example_profile_unsets_conflicting_env_vars_and_keeps_oauth(tmp_path):
    path = Path(__file__).resolve().parent.parent / "docs" / "adapters" / "claude-code.toml"
    replacement = f"executable = '{sys.executable}'"
    text = re.sub(
        r"(?m)^executable = .*$",
        lambda _: replacement,
        path.read_text(encoding="utf-8"),
    )
    text = re.sub(
        r'(?m)^version_command = \["[^"]*"',
        lambda _: f"version_command = ['{sys.executable}'",
        text,
    )
    if os.name != "posix":
        text = text.replace("/home/USER", tmp_path.as_posix())
    profile = adapters.parse_profile("claude-code", text)
    base = {
        "ANTHROPIC_API_KEY": "sk-ant-bad",
        "ANTHROPIC_AUTH_TOKEN": "tok-bad",
        "ANTHROPIC_BASE_URL": "https://evil.example.test",
        "ANTHROPIC_CUSTOM_HEADERS": "X-Foo: bar",
        "CLAUDE_CODE_USE_BEDROCK": "1",
        "CLAUDE_CODE_USE_VERTEX": "1",
        "CLAUDE_CODE_USE_FOUNDRY": "1",
        "CLAUDE_CODE_OAUTH_TOKEN": "oauth-keep-me",
    }
    built = adapters.build_env(profile, base)
    for var in (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_CUSTOM_HEADERS",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
    ):
        assert var not in built
    assert built["CLAUDE_CODE_OAUTH_TOKEN"] == "oauth-keep-me"
    assert profile.isolation is not None
    assert Path(built["CLAUDE_CONFIG_DIR"]) == profile.isolation.home


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")
def test_kill_process_group_tolerates_eperm_for_a_zombie_group(monkeypatch):
    """macOS answers EPERM for a group of unreaped zombies; that means gone."""
    import signal
    calls = []

    def fake_killpg(pgid, sig):
        calls.append(sig)
        if sig == 0:
            raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "killpg", fake_killpg)
    assert adapters.kill_process_group(12345) is True
    assert calls == [signal.SIGTERM, 0]


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")
def test_kill_process_group_reports_a_group_it_may_not_signal(monkeypatch):
    def fake_killpg(pgid, sig):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "killpg", fake_killpg)
    assert adapters.kill_process_group(12345) is False
