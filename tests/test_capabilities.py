"""Capability probes: [observe] parsing, snapshots, counter verification.

Every probe runs tests/fake_agent.py in its "usage" mode, so the suite never
needs a real agent CLI, network access, or credentials.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from quorumgit import adapters, capabilities
from quorumgit.config import Config

FAKE = str(Path(__file__).with_name("fake_agent.py"))
VERSION = [sys.executable, "-c", 'print("fake-cli 1.2.3")']
RECORD = '{"type":"context","settings":{"effort":"medium"},"model":"model-a"}'


def _toml_list(items: list[str]) -> str:
    return "[" + ", ".join(f"'{i}'" for i in items) + "]"


OBSERVE = f"""
[observe]
version_command = {_toml_list(VERSION)}
requested_effort = "medium"

[observe.model]
source = "stdout_json"
path = "$.by_model.*.name"

[observe.effort]
source = "record"
path = "$.settings.effort"
match = {{ type = "context" }}

[observe.tokens.turn]
source = "stdout_json"
input = "$.usage.in"
output = "$.usage.out"
cache_read = "$.usage.cache_read"

[observe.tokens.session]
source = "stdout_json"
input = "$.by_model.*.in"
output = "$.by_model.*.out"
cache_read = "$.by_model.*.cache_read"
"""


def _text(home: Path, observe: str = OBSERVE, *, env: dict | None = None,
          record: str = RECORD) -> str:
    values = {"FAKE_HOME": str(home), "FAKE_RECORD_DIR": str(home / "sessions"),
              "FAKE_RECORD_TEXT": record, **(env or {})}
    env_set = ", ".join(f"{k} = '{v}'" for k, v in values.items())
    base = [FAKE, "--mode", "usage", "--workdir", "{workdir}"]
    return (
        f"executable = '{sys.executable}'\n"
        f"new_session_args = {_toml_list(base)}\n"
        f"resume_args = {_toml_list([*base, '--resume', '{session}'])}\n"
        "timeout_seconds = 30\n"
        "[result]\nsource = 'stdout_json'\npath = '$.result'\nerror_path = '$.is_error'\n"
        "[session]\nsource = 'stdout_json'\npath = '$.session_id'\n"
        f"[env]\nset = {{ {env_set} }}\n"
        f"[isolation]\nhome = '{home}'\nforbid = ['AGENTS.md']\n"
        "records = ['sessions/rollout-{session}.jsonl']\n"
        "record_forbid = ['user_global']\n"
        f"{observe}"
    )


@pytest.fixture()
def cfg(tmp_path) -> Config:
    cfg = Config(data_dir=tmp_path / "data", agent=None)
    adapters.profiles_dir(cfg).mkdir(parents=True)
    if os.name == "posix":
        os.chmod(adapters.profiles_dir(cfg), 0o755)
    return cfg


@pytest.fixture()
def home(tmp_path) -> Path:
    path = tmp_path / "agent-home"
    path.mkdir()
    if os.name == "posix":
        os.chmod(path, 0o700)
    return path


def _install(cfg: Config, text: str, name: str = "fake") -> adapters.Profile:
    path = adapters.profiles_dir(cfg) / f"{name}.toml"
    path.write_text(text, encoding="utf-8")
    if os.name == "posix":
        os.chmod(path, 0o644)
    return adapters.load_profile(cfg, name)


def _probe(cfg: Config, home: Path, **kwargs) -> dict:
    profile = _install(cfg, _text(home, **kwargs))
    return capabilities.probe_capabilities(profile, cfg.data_dir / "probe")


# ------------------------------------------------------------------ parsing


def test_observe_section_parses(cfg, home):
    profile = _install(cfg, _text(home))
    observe = profile.observe
    assert observe is not None
    assert observe.version_command[0] == sys.executable
    assert observe.requested_model is None and observe.requested_effort == "medium"
    assert observe.model == adapters.Observed("stdout_json", "$.by_model.*.name")
    assert observe.effort is not None and observe.effort.match == {"type": "context"}
    assert observe.turn_tokens is not None
    assert set(observe.turn_tokens.fields) == {"input", "output", "cache_read"}


@pytest.mark.parametrize("observe, message", [
    ("[observe]\nunknown = 1\n", "unknown keys"),
    ("[observe]\nversion_command = ['cli', '--version']\n", "absolute path"),
    ("[observe]\nrequested_model = ''\n", "non-empty string"),
    ("[observe.model]\nsource = 'stdout'\npath = '$.m'\n", "source must be one of"),
    ("[observe.model]\nsource = 'stdout_json'\npath = 'm'\n", "path like"),
    ("[observe.model]\nsource = 'stdout_json'\npath = '$.m..x'\n", "path like"),
    ("[observe.model]\nsource = 'stdout_json'\npath = '$.m'\nmatch = { type = 'x' }\n",
     "event streams only"),
    ("[observe.model]\nsource = 'stdout_jsonl'\npath = '$.m'\nmatch = { 'a b' = 'x' }\n",
     "match must map"),
    ("[observe.model]\nsource = 'stdout_jsonl'\npath = '$.m'\nextra = 1\n",
     "takes source, path and match"),
    ("[observe.tokens]\nhour = {}\n", "only turn and session"),
    ("[observe.tokens.turn]\nsource = 'stdout_json'\n", "names no counter"),
    ("[observe.tokens.turn]\nsource = 'stdout_json'\ntotal = '$.t'\n", "takes source"),
])
def test_bad_observe_sections_are_refused(cfg, home, observe, message):
    with pytest.raises(adapters.ProfileError, match=message):
        _install(cfg, _text(home, observe))


def test_record_source_needs_a_session_record(cfg, home):
    text = (
        f"executable = '{sys.executable}'\nnew_session_args = []\ntimeout_seconds = 5\n"
        "[result]\nsource = 'stdout_json'\npath = '$.result'\n"
        "[observe.effort]\nsource = 'record'\npath = '$.effort'\n"
    )
    with pytest.raises(adapters.ProfileError, match="needs isolation.records"):
        _install(cfg, text)


# ------------------------------------------------------------------ probing


def test_probe_reports_observed_values_and_verifies_counters(cfg, home):
    snapshot = _probe(cfg, home)
    assert snapshot["problems"] == [] and snapshot["notes"] == []
    assert snapshot["snapshot_version"] == capabilities.SNAPSHOT_VERSION
    assert snapshot["cli_version"] == {"status": "observed", "value": "1.2.3",
                                       "method": "cli_report"}
    assert snapshot["model"] == {
        "requested": None, "check": "not_requested",
        "observed": {"status": "observed", "value": "model-a", "method": "cli_report"},
    }
    assert snapshot["effort"] == {
        "requested": "medium", "check": "match",
        "observed": {"status": "observed", "value": "medium",
                     "method": "session_record"},
    }
    assert snapshot["session"] == {"reported": True, "resumed": True,
                                   "resume_keeps_id": True, "record_checked": True}
    turn, session = snapshot["tokens"]["turn"], snapshot["tokens"]["session"]
    assert (turn["semantics"], turn["scope"]) == ("delta", "turn")
    assert (session["semantics"], session["scope"]) == ("cumulative", "session")
    assert turn["semantics_verified"] and session["semantics_verified"]
    assert [t["input"]["value"] for t in turn["turns"]] == [101, 102]
    assert [t["input"]["value"] for t in session["turns"]] == [101, 203]
    # Never reported: unavailable, never zero.
    assert session["turns"][1]["cache_write"] == {"status": "unavailable", "value": None}
    assert snapshot["answers"] == ["OK", "OK"]
    profile_file = adapters.profiles_dir(cfg) / "fake.toml"
    assert len(snapshot["provenance"]["profile_sha256"]) == 64
    assert profile_file.is_file()
    json.dumps(snapshot)  # JSON-ready


def test_record_counters_are_read_after_each_turn(cfg, home):
    # The record holds every turn so far; turn 1 must not be read after turn 2.
    observe = OBSERVE.replace(
        '[observe.tokens.turn]\nsource = "stdout_json"\n',
        '[observe.tokens.turn]\nsource = "record"\nmatch = { type = "usage" }\n')
    assert observe != OBSERVE
    snapshot = _probe(cfg, home, observe=observe)
    turn = snapshot["tokens"]["turn"]
    assert [t["input"]["value"] for t in turn["turns"]] == [101, 102]
    assert turn["method"] == "session_record"
    assert turn["semantics_verified"] and snapshot["problems"] == []


def test_counters_that_are_not_running_totals_are_unknown(cfg, home):
    snapshot = _probe(cfg, home, env={"FAKE_USAGE_BAD": "1"})
    for counter in snapshot["tokens"].values():
        assert counter["semantics"] == "unknown"
        assert counter["semantics_verified"] is False
    assert any("not the running total" in p for p in snapshot["problems"])


def test_one_counter_source_is_declared_but_unverified(cfg, home):
    observe = OBSERVE.split("[observe.tokens.session]")[0]
    snapshot = _probe(cfg, home, observe=observe)
    assert list(snapshot["tokens"]) == ["turn"]
    turn = snapshot["tokens"]["turn"]
    assert turn["semantics"] == "delta" and turn["semantics_verified"] is False
    assert snapshot["problems"] == []


def test_requested_model_that_differs_is_a_problem(cfg, home):
    observe = OBSERVE.replace('requested_effort = "medium"',
                              'requested_model = "model-b"')
    snapshot = _probe(cfg, home, observe=observe)
    assert snapshot["model"]["check"] == "mismatch"
    assert snapshot["problems"] == ["model: requested model-b, observed model-a"]


def test_model_that_changes_between_turns_is_a_problem(cfg, home):
    snapshot = _probe(cfg, home, env={"FAKE_MODEL_LATER": "model-z"})
    assert snapshot["model"]["observed"]["status"] == "unavailable"
    assert snapshot["model"]["check"] == "unverifiable"
    assert "model changed between turns: model-a, model-z" in snapshot["problems"]


def test_effort_missing_from_the_record_is_unavailable(cfg, home):
    snapshot = _probe(cfg, home, record='{"type":"context","model":"model-a"}')
    assert snapshot["effort"]["observed"] == {"status": "unavailable", "value": None}
    assert snapshot["effort"]["check"] == "unverifiable"
    assert snapshot["problems"] == []


def test_profile_without_observe_reports_everything_unavailable(cfg, home):
    snapshot = _probe(cfg, home, observe="")
    assert snapshot["cli_version"]["status"] == "unavailable"
    assert snapshot["model"]["observed"]["status"] == "unavailable"
    assert snapshot["effort"]["observed"]["status"] == "unavailable"
    assert snapshot["tokens"] == {}
    assert snapshot["session"]["resume_keeps_id"] is True


def test_failed_version_command_is_unavailable(cfg, home):
    observe = OBSERVE.replace('print("fake-cli 1.2.3")', "raise SystemExit(2)")
    assert _probe(cfg, home, observe=observe)["cli_version"]["status"] == "unavailable"


def test_ambiguous_wildcard_is_unavailable_with_a_note():
    profile = adapters.parse_profile("x", (
        f"executable = '{sys.executable}'\nnew_session_args = []\ntimeout_seconds = 5\n"
        "[result]\nsource = 'stdout_json'\npath = '$.result'\n"
        "[observe.model]\nsource = 'stdout_json'\npath = '$.by_model.*.name'\n"
    ))
    stdout = json.dumps({"by_model": {"a": {"name": "a"}, "b": {"name": "b"}}})
    notes: list[str] = []
    sources = capabilities._Sources(profile, stdout, None)
    assert profile.observe is not None
    value = capabilities._text_value(sources, profile.observe.model, notes, "model")
    assert value == {"status": "unavailable", "value": None}
    assert notes == ["model: $.by_model.*.name is ambiguous (2 values)"]


def test_jsonl_match_on_nested_fields_takes_the_last_event():
    profile = adapters.parse_profile("x", (
        f"executable = '{sys.executable}'\nnew_session_args = []\ntimeout_seconds = 5\n"
        "[result]\nsource = 'stdout_json'\npath = '$.result'\n"
        "[observe.model]\nsource = 'stdout_jsonl'\npath = '$.payload.model'\n"
        "match = { type = 'event', 'payload.kind' = 'context' }\n"
    ))
    lines = [
        {"type": "event", "payload": {"kind": "context", "model": "first"}},
        {"type": "event", "payload": {"kind": "tools", "model": "not-a-model"}},
        {"type": "event", "payload": {"kind": "context", "model": "second"}},
        {"type": "event", "payload": {"kind": "context"}},
        {"type": "other", "payload": {"kind": "context", "model": "other"}},
    ]
    stdout = "progress\n" + "\n".join(json.dumps(line) for line in lines)
    sources = capabilities._Sources(profile, stdout, None)
    assert profile.observe is not None and profile.observe.model is not None
    assert capabilities._text_value(sources, profile.observe.model, [], "m") == {
        "status": "observed", "value": "second", "method": "cli_report"}


def _tokens(*values: int | None) -> dict:
    names = ("input", "output", "cache_read", "cache_write")
    return {
        n: ({"status": "observed", "value": v, "method": "cli_report"}
            if v is not None else {"status": "unavailable", "value": None})
        for n, v in zip(names, values, strict=True)
    }


def test_verify_counters_needs_tokens_on_both_turns():
    zero = [_tokens(0, 0, None, None), _tokens(5, 0, None, None)]
    totals = [_tokens(0, 0, None, None), _tokens(5, 0, None, None)]
    # The rule holds, but with nothing on turn 1 it cannot tell totals from deltas.
    assert capabilities.verify_counters(zero, totals) == (False, [])
    turns = [_tokens(10, 2, None, None), _tokens(12, 3, None, None)]
    sessions = [_tokens(10, 2, None, None), _tokens(22, 5, None, None)]
    assert capabilities.verify_counters(turns, sessions) == (True, [])
    assert capabilities.verify_counters(turns[:1], sessions[:1]) == (False, [])
    wrong = [_tokens(10, 2, None, None), _tokens(12, 3, None, None)]
    ok, problems = capabilities.verify_counters(turns, wrong)
    assert not ok and len(problems) == 2


def test_cli_capabilities_command(cfg, home):
    _install(cfg, _text(home))
    env = {**os.environ, "QUORUMGIT_DATA_DIR": str(cfg.data_dir)}

    def cli(*args):
        return subprocess.run([sys.executable, "-m", "quorumgit", *args],
                              capture_output=True, text=True, env=env, check=False)

    shown = cli("adapter", "capabilities", "fake")
    assert shown.returncode == 0, shown.stderr
    assert "effort: requested medium; observed medium (session_record); match" in shown.stdout
    assert "delta, verified True" in shown.stdout
    assert shown.stdout.rstrip().endswith("ok")
    as_json = cli("adapter", "capabilities", "fake", "--json")
    assert as_json.returncode == 0, as_json.stderr
    assert json.loads(as_json.stdout)["adapter"] == "fake"

    _install(cfg, _text(home, env={"FAKE_USAGE_BAD": "1"}), name="bad")
    failed = cli("adapter", "capabilities", "bad")
    assert failed.returncode == 1
    assert "PROBLEM: tokens.input" in failed.stdout


# ------------------------------------------------ Wave 3 adjudicated fixes


def test_52_c1_counter_verification_requires_proven_session_continuity(cfg, tmp_path):
    """Missing or changed resume session ID must fail closed and block semantics_verified."""
    script = tmp_path / "no_iso_cli.py"
    script.write_text(
        "import json, os, sys\n"
        "_ = sys.stdin.read()\n"
        "mode = os.environ.get('TEST_SID_MODE', 'omit')\n"
        "resuming = '--resume' in sys.argv\n"
        "if not resuming:\n"
        "    print(json.dumps({'result': 'OK', 'session_id': 'sid-1', 'turn_in': 5, 'sess_in': 5}))\n"
        "else:\n"
        "    payload = {'result': 'OK', 'turn_in': 5, 'sess_in': 10}\n"
        "    if mode == 'change':\n"
        "        payload['session_id'] = 'sid-2'\n"
        "    print(json.dumps(payload))\n",
        encoding="utf-8",
    )
    for mode, expected_msg in (
        ("omit", "resume did not report a session id"),
        ("change", "resume reported session sid-2, not sid-1"),
    ):
        text = (
            f"executable = '{sys.executable}'\n"
            f"new_session_args = ['{script}']\n"
            f"resume_args = ['{script}', '--resume', '{{session}}']\n"
            "timeout_seconds = 15\n"
            "[result]\nsource = 'stdout_json'\npath = '$.result'\n"
            "[session]\nsource = 'stdout_json'\npath = '$.session_id'\n"
            f"[env]\nset = {{ TEST_SID_MODE = '{mode}' }}\n"
            "[observe.tokens.turn]\nsource = 'stdout_json'\ninput = '$.turn_in'\n"
            "[observe.tokens.session]\nsource = 'stdout_json'\ninput = '$.sess_in'\n"
        )
        profile = _install(cfg, text, name=f"cont-{mode}")
        snap = capabilities.probe_capabilities(profile, cfg.data_dir / f"probe-{mode}")
        assert snap["session"]["resume_keeps_id"] is False
        assert any(expected_msg in p for p in snap["problems"])
        for counter in snap["tokens"].values():
            assert counter["semantics_verified"] is False


def test_52_c2_record_observation_reuses_hardened_reader_and_rejects_symlinks_and_binary(tmp_path):
    home = tmp_path / "iso-home"
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    if os.name == "posix":
        os.chmod(home, 0o700)
        os.chmod(sessions, 0o700)
    outside = tmp_path / "outside.jsonl"
    outside.write_text('{"type": "usage", "n": 42}\n', encoding="utf-8")
    rec = sessions / "rollout-s1.jsonl"
    rec.write_text('{"type": "usage", "n": 7}\n', encoding="utf-8")
    if os.name == "posix":
        os.chmod(rec, 0o600)

    profile = adapters.parse_profile("sym", (
        f"executable = '{sys.executable}'\nnew_session_args = []\ntimeout_seconds = 5\n"
        "[result]\nsource = 'stdout_json'\npath = '$.result'\n"
        "[session]\nsource = 'stdout_json'\npath = '$.session_id'\n"
        f"[env]\nset = {{ FAKE_HOME = '{home}' }}\n"
        f"[isolation]\nhome = '{home}'\nforbid = ['AGENTS.md']\n"
        "records = ['sessions/rollout-{session}.jsonl']\nrecord_forbid = ['user_global']\n"
        "[observe.tokens.turn]\nsource = 'record'\nmatch = { type = 'usage' }\ninput = '$.n'\n"
    ))
    # Replace record with symlink to outside file; _Sources must fail closed.
    rec.unlink()
    rec.symlink_to(outside)
    notes: list[str] = []
    sources = capabilities._Sources(profile, "", "s1", notes=notes)
    assert profile.observe is not None and profile.observe.turn_tokens is not None
    vals = capabilities._counter_values(sources, profile.observe.turn_tokens, notes, "turn 1")
    assert vals["input"] == {"status": "unavailable", "value": None}
    assert any("symlink" in n for n in notes)

    # Non-JSONL binary records passed into _Sources must be rejected with a note.
    notes2: list[str] = []
    sources_bin = capabilities._Sources(
        profile, "", "s1", validated_records=(("sessions/conv.db", b"\xff\xfe{\"type\":\"usage\",\"n\":2}\n"),),
        notes=notes2,
    )
    vals2 = capabilities._counter_values(sources_bin, profile.observe.turn_tokens, notes2, "turn 1")
    assert vals2["input"] == {"status": "unavailable", "value": None}
    assert any("requires UTF-8 JSONL" in n for n in notes2)


def test_52_c3_counter_reset_invalidates_verification():
    turns = [_tokens(5, None, None, None), _tokens(5, None, None, None)]
    sessions = [_tokens(5, 8, None, None), _tokens(10, 2, None, None)]
    verified, problems = capabilities.verify_counters(turns, sessions)
    assert verified is False
    assert any("per-session counters went down: output" in p for p in problems)


def test_52_c4_oversized_token_integers_are_rejected():
    huge = 10**100
    over = capabilities.MAX_TOKEN_COUNT + 1
    profile = adapters.parse_profile("huge", (
        f"executable = '{sys.executable}'\nnew_session_args = []\ntimeout_seconds = 5\n"
        "[result]\nsource = 'stdout_json'\npath = '$.result'\n"
        "[observe.tokens.turn]\nsource = 'stdout_json'\ninput = '$.in'\noutput = '$.out'\n"
    ))
    notes: list[str] = []
    sources = capabilities._Sources(
        profile, json.dumps({"in": huge, "out": capabilities.MAX_TOKEN_COUNT}), None
    )
    assert profile.observe is not None and profile.observe.turn_tokens is not None
    vals = capabilities._counter_values(sources, profile.observe.turn_tokens, notes, "t1")
    assert vals["input"] == {"status": "unavailable", "value": None}
    assert vals["output"]["status"] == "observed"
    assert vals["output"]["value"] == capabilities.MAX_TOKEN_COUNT
    assert any("exceeds maximum token count" in n for n in notes)

    # Direct verify_counters call must also reject out-of-range values.
    ok, probs = capabilities.verify_counters(
        [_tokens(over, None, None, None), _tokens(1, None, None, None)],
        [_tokens(over, None, None, None), _tokens(over + 1, None, None, None)],
    )
    assert not ok and probs


def test_52_c5_explicit_null_unicode_sep_and_turn_delta_slicing(tmp_path):
    profile = adapters.parse_profile("strict", (
        f"executable = '{sys.executable}'\nnew_session_args = []\ntimeout_seconds = 5\n"
        "[result]\nsource = 'stdout_json'\npath = '$.result'\n"
        "[observe.tokens.turn]\nsource = 'stdout_jsonl'\ninput = '$.y'\n"
    ))
    assert profile.observe is not None and profile.observe.turn_tokens is not None

    # Explicit null on the latest matching event must NOT fall back to an earlier value.
    s_null = capabilities._Sources(profile, '{"y": 3}\n{"y": null}\n', None)
    assert capabilities._counter_values(s_null, profile.observe.turn_tokens, [], "t")["input"] == {
        "status": "unavailable", "value": None,
    }

    # Literal U+2028 inside a JSON string must not split JSONL framing.
    s_u2028 = capabilities._Sources(profile, '{"y": 3}\n{"note": "a\u2028b", "y": 4}\n', None)
    assert capabilities._counter_values(s_u2028, profile.observe.turn_tokens, [], "t")["input"]["value"] == 4

    # Turn 2 delta slicing must ignore turn 1 lines when turn 2 appends no matching event.
    t1_bytes = b'{"type":"usage","usage":{"in":10}}\n'
    t2_bytes = t1_bytes + b'{"type":"other"}\n'
    profile_rec = adapters.parse_profile("rec", (
        f"executable = '{sys.executable}'\nnew_session_args = []\ntimeout_seconds = 5\n"
        "[result]\nsource = 'stdout_json'\npath = '$.result'\n"
        "[session]\nsource = 'stdout_json'\npath = '$.session_id'\n"
        f"[env]\nset = {{ H = '{tmp_path}' }}\n"
        f"[isolation]\nhome = '{tmp_path}'\nforbid = ['AGENTS.md']\n"
        "records = ['r-{session}.jsonl']\nrecord_forbid = ['x']\n"
        "[observe.tokens.turn]\nsource = 'record'\nmatch = { type = 'usage' }\ninput = '$.usage.in'\n"
    ))
    assert profile_rec.observe is not None and profile_rec.observe.turn_tokens is not None
    s_t2 = capabilities._Sources(
        profile_rec, "", "s1",
        validated_records=(("r-s1.jsonl", t2_bytes),),
        previous_records={"r-s1.jsonl": t1_bytes},
    )
    assert capabilities._counter_values(s_t2, profile_rec.observe.turn_tokens, [], "t2")["input"] == {
        "status": "unavailable", "value": None,
    }


def test_52_c7_c10_version_command_kills_descendants_and_strictly_parses(tmp_path):
    pidfile = tmp_path / "grandchild.pid"
    spawner = tmp_path / "slow_ver.py"
    spawner.write_text(
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pidfile)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    prof_slow = adapters.parse_profile("slow", (
        f"executable = '{sys.executable}'\nnew_session_args = []\ntimeout_seconds = 5\n"
        "[result]\nsource = 'stdout_json'\npath = '$.result'\n"
        f"[observe]\nversion_command = ['{sys.executable}', '{spawner}']\n"
    ))
    notes: list[str] = []
    val = capabilities.cli_version(prof_slow, notes=notes, timeout=0.6)
    assert val == {"status": "unavailable", "value": None}
    assert any("timed out" in n for n in notes)
    if pidfile.is_file() and os.name == "posix":
        gc_pid = int(pidfile.read_text(encoding="utf-8").strip())

        def _pid_alive(pid: int) -> bool:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return False
            stat_path = Path(f"/proc/{pid}/stat")
            if stat_path.is_file():
                try:
                    raw = stat_path.read_text(encoding="utf-8", errors="replace")
                    after_comm = raw.rsplit(")", 1)[-1].lstrip()
                    if after_comm and after_comm[0] in ("Z", "X"):
                        return False
                except OSError:
                    return False
            return True

        # Give OS a brief moment to reap the killed process group.
        import time as _time
        for _ in range(20):
            if not _pid_alive(gc_pid):
                break
            _time.sleep(0.05)
        else:
            pytest.fail(f"version_command grandchild {gc_pid} survived timeout")

    # Stderr warning must not pollute stdout version extraction.
    prof_stderr = adapters.parse_profile("stderr-warn", (
        f"executable = '{sys.executable}'\nnew_session_args = []\ntimeout_seconds = 5\n"
        "[result]\nsource = 'stdout_json'\npath = '$.result'\n"
        f"[observe]\nversion_command = ['{sys.executable}', '-c', "
        "'import sys; print(\"node 18.0 warning\", file=sys.stderr); print(\"tool 2.3.4\")']\n"
    ))
    assert capabilities.cli_version(prof_stderr)["value"] == "2.3.4"

    # Non-UTF-8 and NUL control bytes in version output must be rejected.
    for code in (
        "import sys; sys.stdout.buffer.write(b'\\xff1.2.3\\n')",
        "import sys; sys.stdout.buffer.write(b'1.2\\x003\\n')",
        f"print('x' * {capabilities.MAX_VERSION_OUTPUT_BYTES + 100})",
    ):
        prof_bad = adapters.parse_profile("bad-ver", (
            f"executable = '{sys.executable}'\nnew_session_args = []\ntimeout_seconds = 5\n"
            "[result]\nsource = 'stdout_json'\npath = '$.result'\n"
            f"[observe]\nversion_command = ['{sys.executable}', '-c', {code!r}]\n"
        ))
        n_bad: list[str] = []
        assert capabilities.cli_version(prof_bad, notes=n_bad) == {
            "status": "unavailable", "value": None,
        }
        assert n_bad

    # adapters.check validates observe.version_command executable.
    missing_ver = str(tmp_path / "does-not-exist-cli")
    prof_missing = adapters.parse_profile("miss-ver", (
        f"executable = '{sys.executable}'\nnew_session_args = []\ntimeout_seconds = 5\n"
        "[result]\nsource = 'stdout_json'\npath = '$.result'\n"
        f"[observe]\nversion_command = ['{missing_ver}', '--version']\n"
    ))
    assert any("version_command executable not found" in p for p in adapters.check(prof_missing))


def test_52_c8_first_turn_mismatch_preserved_when_second_turn_unavailable():
    problems: list[str] = []
    notes: list[str] = []
    obs = [
        {"status": "observed", "value": "model-b", "method": "cli_report"},
        {"status": "unavailable", "value": None},
    ]
    val, check = capabilities._compare("model-a", obs, "model", problems, notes)
    assert check == "mismatch"
    assert val == {"status": "unavailable", "value": None}
    assert any("requested model-a, observed model-b" in p for p in problems)
    assert any("incomplete observation" in n for n in notes)


def test_52_c9_c11_p4_cache_inclusion_redaction_and_equal_wildcard_ambiguity(cfg, home):
    observe = OBSERVE.replace(
        '[observe.tokens.turn]\nsource = "stdout_json"\n',
        '[observe.tokens.turn]\nsource = "stdout_json"\ninput_includes_cache_read = true\n',
    ).replace(
        '[observe.tokens.session]\nsource = "stdout_json"\n',
        '[observe.tokens.session]\nsource = "stdout_json"\ninput_includes_cache_read = true\n',
    )
    profile = _install(cfg, _text(home, observe=observe), name="cache-flag")
    snap_default = capabilities.probe_capabilities(profile, cfg.data_dir / "probe-redacted")
    assert snap_default["tokens"]["turn"]["input_includes_cache_read"] is True
    assert snap_default["tokens"]["session"]["input_includes_cache_read"] is True
    # Provenance redacted by default (52-C-11 / 52-P-8).
    assert snap_default["provenance"]["host"] is None
    assert snap_default["provenance"]["executable"] == Path(sys.executable).name
    assert snap_default["provenance"]["host_metadata_redacted"] is True

    snap_full = capabilities.probe_capabilities(
        profile, cfg.data_dir / "probe-full", include_host_metadata=True
    )
    assert snap_full["provenance"]["executable"] == sys.executable
    assert snap_full["provenance"]["host_metadata_redacted"] is False

    # Equal wildcard matches across two models must still be ambiguous for counters (52-P-4).
    prof_wc = adapters.parse_profile("wc", (
        f"executable = '{sys.executable}'\nnew_session_args = []\ntimeout_seconds = 5\n"
        "[result]\nsource = 'stdout_json'\npath = '$.result'\n"
        "[observe.tokens.session]\nsource = 'stdout_json'\ninput = '$.modelUsage.*.inputTokens'\n"
    ))
    stdout = json.dumps({"modelUsage": {"m1": {"inputTokens": 5}, "m2": {"inputTokens": 5}}})
    notes: list[str] = []
    sources = capabilities._Sources(prof_wc, stdout, None)
    assert prof_wc.observe is not None and prof_wc.observe.session_tokens is not None
    vals = capabilities._counter_values(sources, prof_wc.observe.session_tokens, notes, "t1")
    assert vals["input"] == {"status": "unavailable", "value": None}
    assert any("ambiguous (2 matches)" in n for n in notes)


def test_52_w3r2_renamed_record_mixed_oversized_descendant_pipe_and_session_coercion(
    cfg, home, tmp_path
):
    # 1. Renamed session record between turn 1 and turn 2 must NOT replay turn-1 counts (52-C-5).
    rename_cli = tmp_path / "rename_cli.py"
    rename_cli.write_text(
        "import json, os, sys\n"
        "_ = sys.stdin.read()\n"
        "rec_dir = os.environ['REC_DIR']\n"
        "os.makedirs(rec_dir, exist_ok=True)\n"
        "if '--resume' not in sys.argv:\n"
        "    with open(os.path.join(rec_dir, 'a-s1.jsonl'), 'w', encoding='utf-8') as fh:\n"
        "        fh.write(json.dumps({'type': 'usage', 'in': 2}) + '\\n')\n"
        "    print(json.dumps({'result': 'OK', 'session_id': 's1', 'sess_in': 2}))\n"
        "else:\n"
        "    os.replace(os.path.join(rec_dir, 'a-s1.jsonl'), os.path.join(rec_dir, 'b-s1.jsonl'))\n"
        "    print(json.dumps({'result': 'OK', 'session_id': 's1', 'sess_in': 4}))\n",
        encoding="utf-8",
    )
    rec_home = tmp_path / "rename-home"
    rec_home.mkdir()
    if os.name == "posix":
        os.chmod(rec_home, 0o700)
    prof_ren = _install(cfg, (
        f"executable = '{sys.executable}'\n"
        f"new_session_args = ['{rename_cli}']\n"
        f"resume_args = ['{rename_cli}', '--resume', '{{session}}']\n"
        "timeout_seconds = 15\n"
        "[result]\nsource = 'stdout_json'\npath = '$.result'\n"
        "[session]\nsource = 'stdout_json'\npath = '$.session_id'\n"
        f"[env]\nset = {{ REC_HOME = '{rec_home}', REC_DIR = '{rec_home / 'sessions'}' }}\n"
        f"[isolation]\nhome = '{rec_home}'\nforbid = ['AGENTS.md']\n"
        "records = ['sessions/*-{session}.jsonl']\nrecord_forbid = ['user_global']\n"
        "[observe.tokens.turn]\nsource = 'record'\nmatch = { type = 'usage' }\ninput = '$.in'\n"
        "[observe.tokens.session]\nsource = 'stdout_json'\ninput = '$.sess_in'\n"
    ), name="rename-rec")
    snap_ren = capabilities.probe_capabilities(prof_ren, cfg.data_dir / "probe-rename")
    assert snap_ren["tokens"]["turn"]["turns"][1]["input"] == {"status": "unavailable", "value": None}
    assert snap_ren["tokens"]["turn"]["semantics_verified"] is False
    assert any("path changed" in n for n in snap_ren["notes"])

    # 2. Mixed valid output + oversized input must invalidate verification (52-C-4 / 52-P-5).
    mixed_cli = tmp_path / "mixed_cli.py"
    mixed_cli.write_text(
        "import json, sys\n"
        "_ = sys.stdin.read()\n"
        "if '--resume' not in sys.argv:\n"
        "    print(json.dumps({'result': 'OK', 'session_id': 'm1', "
        "'t_in': 2**63, 's_in': 2**63, 't_out': 5, 's_out': 5}))\n"
        "else:\n"
        "    print(json.dumps({'result': 'OK', 'session_id': 'm1', "
        "'t_in': 10**100, 's_in': 10**100, 't_out': 5, 's_out': 10}))\n",
        encoding="utf-8",
    )
    prof_mix = _install(cfg, (
        f"executable = '{sys.executable}'\n"
        f"new_session_args = ['{mixed_cli}']\n"
        f"resume_args = ['{mixed_cli}', '--resume', '{{session}}']\n"
        "timeout_seconds = 15\n"
        "[result]\nsource = 'stdout_json'\npath = '$.result'\n"
        "[session]\nsource = 'stdout_json'\npath = '$.session_id'\n"
        "[observe.tokens.turn]\nsource = 'stdout_json'\ninput = '$.t_in'\noutput = '$.t_out'\n"
        "[observe.tokens.session]\nsource = 'stdout_json'\ninput = '$.s_in'\noutput = '$.s_out'\n"
    ), name="mixed-huge")
    snap_mix = capabilities.probe_capabilities(prof_mix, cfg.data_dir / "probe-mixed")
    for counter in snap_mix["tokens"].values():
        assert counter["semantics_verified"] is False
        assert counter["semantics"] == "unknown"
    assert any("exceeds maximum token count" in p for p in snap_mix["problems"])

    # 3. Parent exits while descendant holds stdout pipe open: single deadline + no stderr fallback (52-C-7/10).
    marker = tmp_path / "descendant-survived.marker"
    pipe_script = tmp_path / "pipe_holder.py"
    child_code = f'import pathlib, time; time.sleep(2.5); pathlib.Path({json.dumps(str(marker))}).write_text("alive")'
    pipe_script.write_text(
        "import subprocess, sys\n"
        "print('real 1.2', flush=True)\n"
        "print('warning 9.9', file=sys.stderr, flush=True)\n"
        f"subprocess.Popen([sys.executable, '-c', {child_code!r}], stderr=subprocess.DEVNULL)\n",
        encoding="utf-8",
    )
    prof_pipe = adapters.parse_profile("pipe-hold", (
        f"executable = '{sys.executable}'\nnew_session_args = []\ntimeout_seconds = 5\n"
        "[result]\nsource = 'stdout_json'\npath = '$.result'\n"
        f"[observe]\nversion_command = ['{sys.executable}', '{pipe_script}']\n"
    ))
    notes_pipe: list[str] = []
    import time as _time
    t0 = _time.monotonic()
    v_pipe = capabilities.cli_version(prof_pipe, notes=notes_pipe, timeout=0.4)
    elapsed = _time.monotonic() - t0
    assert v_pipe == {"status": "unavailable", "value": None}
    assert any("timed out" in n for n in notes_pipe)
    assert elapsed < 1.8
    if os.name == "posix":
        _time.sleep(0.3)
        assert not marker.exists()

    # 4. Non-string session ID coercion ('True' vs JSON true) must fail continuity (52-C-1).
    coerce_cli = tmp_path / "coerce_cli.py"
    coerce_cli.write_text(
        "import json, sys\n"
        "_ = sys.stdin.read()\n"
        "if '--resume' not in sys.argv:\n"
        "    print(json.dumps({'result': 'OK', 'session_id': 'True', 't_in': 5, 's_in': 5}))\n"
        "else:\n"
        "    print(json.dumps({'result': 'OK', 'session_id': True, 't_in': 5, 's_in': 10}))\n",
        encoding="utf-8",
    )
    prof_coerce = _install(cfg, (
        f"executable = '{sys.executable}'\n"
        f"new_session_args = ['{coerce_cli}']\n"
        f"resume_args = ['{coerce_cli}', '--resume', '{{session}}']\n"
        "timeout_seconds = 15\n"
        "[result]\nsource = 'stdout_json'\npath = '$.result'\n"
        "[session]\nsource = 'stdout_json'\npath = '$.session_id'\n"
        "[observe.tokens.turn]\nsource = 'stdout_json'\ninput = '$.t_in'\n"
        "[observe.tokens.session]\nsource = 'stdout_json'\ninput = '$.s_in'\n"
    ), name="coerce-sid")
    snap_coerce = capabilities.probe_capabilities(prof_coerce, cfg.data_dir / "probe-coerce")
    assert snap_coerce["session"]["resume_keeps_id"] is False
    for counter in snap_coerce["tokens"].values():
        assert counter["semantics_verified"] is False
    assert any("resume did not report a session id" in p for p in snap_coerce["problems"])
