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
    with pytest.raises(adapters.InvocationFailed, match="exited 3.*simulated crash"):
        adapters.run(profile, "x", workdir=workdir)


def test_nonzero_exit_with_empty_stderr_reports_stdout(cfg, workdir):
    # A CLI in JSON mode that reports its error on stdout (alert 1 on Friday:
    # an exhausted usage limit, recorded as "exited 1: " with no cause).
    profile = _install(cfg, "fake-jsonfail", _profile_text("jsonfail"))
    with pytest.raises(adapters.InvocationFailed,
                       match=r"exited 1: \(stdout\) .*usage limit reached"):
        adapters.run(profile, "x", workdir=workdir)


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
    with pytest.raises(adapters.AdapterTimeout):
        adapters.run(profile, "x", workdir=workdir, on_start=started.append)
    assert started and isinstance(started[0], int)
    grandchild = int(pidfile.read_text())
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
    proc.wait()

    def zombie_group(pgid, sig):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(adapters.os, "killpg", zombie_group)
    adapters.kill_group(proc)  # must not raise
    assert proc.returncode is not None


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
    second = adapters.run(profile, "again", workdir=workdir, session="s-42")
    assert second.native_session == "s-42"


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
    (iso_home / "rollout-a.jsonl").write_text("clean", encoding="utf-8")
    for bad in ("*", "../a", "a/b", None):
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

