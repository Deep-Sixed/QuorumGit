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
