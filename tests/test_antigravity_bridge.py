"""Regression tests for docs/adapters/antigravity-stdin.py and profile isolation assumptions (QG-08)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from quorumgit import adapters

REPO_ROOT = Path(__file__).parent.parent
BRIDGE = REPO_ROOT / "docs" / "adapters" / "antigravity-stdin.py"
ADAPTER_DOCS = REPO_ROOT / "docs" / "adapters"


def _make_fake_agy(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "fake_agy.py"
    script.write_text(
        "import json, sys\n" + body + "\n",
        encoding="utf-8",
    )
    if os.name == "posix":
        wrapper = tmp_path / "fake_agy"
        wrapper.write_text(f"#!{sys.executable}\nimport runpy; runpy.run_path({str(script)!r}, run_name='__main__')\n", encoding="utf-8")
        os.chmod(wrapper, 0o755)
        return wrapper
    wrapper = tmp_path / "fake_agy.cmd"
    wrapper.write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
    return wrapper


def _run_bridge(fake_agy: Path, extra_args: list[str], prompt: str = "hello") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(BRIDGE), str(fake_agy), *extra_args],
        input=prompt,
        text=True,
        capture_output=True,
        check=False,
    )


def test_bridge_valid_fresh_and_resume_framing(tmp_path):
    fake = _make_fake_agy(
        tmp_path,
        """
raw = sys.stdin.read()
msg = json.loads(raw)
assert msg["event"] == "user" and msg["message"]["content"] == "review this"
assert "--input-format" in sys.argv and "--output-format" in sys.argv
cid = "conv-123"
if "--conversation" in sys.argv:
    cid = sys.argv[sys.argv.index("--conversation") + 1]
print(json.dumps({"event": "progress", "text": "thinking"}))
print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "OK\\nSTATUS: CONTINUE", "conversation_id": cid}}))
""",
    )
    fresh = _run_bridge(fake, ["--sandbox"], prompt="review this")
    assert fresh.returncode == 0, fresh.stderr
    out = json.loads(fresh.stdout)
    assert out == {"response": "OK\nSTATUS: CONTINUE", "conversation_id": "conv-123"}

    resumed = _run_bridge(fake, ["--sandbox", "--conversation", "conv-999"], prompt="review this")
    assert resumed.returncode == 0, resumed.stderr
    assert json.loads(resumed.stdout)["conversation_id"] == "conv-999"


def test_bridge_rejects_empty_prompt_and_missing_args(tmp_path):
    fake = _make_fake_agy(tmp_path, "pass")
    res = _run_bridge(fake, [], prompt="   \n\t ")
    assert res.returncode == 2
    assert res.stdout == ""

    no_arg = subprocess.run(
        [sys.executable, str(BRIDGE)], input="hi", text=True, capture_output=True, check=False
    )
    assert no_arg.returncode == 2 and no_arg.stdout == ""


@pytest.mark.parametrize("stdout_code", [
    # Zero result events
    'print(json.dumps({"event": "progress"}))',
    # Multiple result events
    'e = {"event": "result", "result": {"status": "SUCCESS", "response": "a", "conversation_id": "c1"}}\nprint(json.dumps(e)); print(json.dumps(e))',
    # Unsuccessful status
    'print(json.dumps({"event": "result", "result": {"status": "ERROR", "response": "a", "conversation_id": "c1"}}))',
    # Non-dict result payload
    'print(json.dumps({"event": "result", "result": None}))',
    'print(json.dumps({"event": "result", "result": []}))',
    'print(json.dumps({"event": "result", "result": "ok"}))',
    # Invalid response types / blank
    'print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": None, "conversation_id": "c1"}}))',
    'print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": 123, "conversation_id": "c1"}}))',
    'print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "   ", "conversation_id": "c1"}}))',
    # Invalid conversation_id types / patterns
    'print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "ok", "conversation_id": 123}}))',
    'print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "ok", "conversation_id": None}}))',
    'print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "ok", "conversation_id": "../escape"}}))',
    'print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "ok", "conversation_id": "a..b"}}))',
    'print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "ok", "conversation_id": "c1\\n"}}))',
    # Malformed stream line
    'print("not-json-line")\nprint(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "ok", "conversation_id": "c1"}}))',
])
def test_bridge_rejects_malformed_or_incomplete_results(tmp_path, stdout_code):
    fake = _make_fake_agy(tmp_path, stdout_code)
    res = _run_bridge(fake, [])
    assert res.returncode != 0
    assert res.stdout == "", f"bridge must emit no stdout on failure, got: {res.stdout!r}"


def test_bridge_rejects_mismatched_and_invalid_resumed_conversation_id(tmp_path):
    fake = _make_fake_agy(
        tmp_path,
        'print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "ok", "conversation_id": "other-id"}}))',
    )
    mismatch = _run_bridge(fake, ["--conversation", "expected-id"])
    assert mismatch.returncode != 0
    assert mismatch.stdout == ""
    assert "mismatch" in mismatch.stderr

    bad_req = _run_bridge(fake, ["--conversation", "../bad"])
    assert bad_req.returncode == 2
    assert bad_req.stdout == ""


def test_bridge_session_lost_sentinel_only_for_not_found(tmp_path):
    fake_not_found = _make_fake_agy(
        tmp_path,
        'print(\'error: conversation "abc-1" not found\', file=sys.stderr); sys.exit(1)',
    )
    lost = _run_bridge(fake_not_found, ["--conversation", "abc-1"])
    assert lost.returncode == 1
    assert lost.stdout == ""
    assert "antigravity-bridge: session_lost:" in lost.stderr

    # Unrelated conversation error must NOT emit the session_lost sentinel.
    fake_other = _make_fake_agy(
        tmp_path,
        'print(\'error: conversation "abc-1" rate limited\', file=sys.stderr); sys.exit(1)',
    )
    other = _run_bridge(fake_other, ["--conversation", "abc-1"])
    assert other.returncode == 1
    assert other.stdout == ""
    assert "antigravity-bridge: session_lost:" not in other.stderr


def test_shipped_profiles_effective_env_and_arg_parity(tmp_path):
    for stem, expected_home_var, unset_vars in (
        ("codex", "CODEX_HOME", ("OPENAI_API_KEY",)),
        (
            "antigravity",
            "HOME",
            ("GEMINI_API_KEY", "GOOGLE_API_KEY", "ANTIGRAVITY_GEMINI_DIR", "ANTIGRAVITY_APP_DATA_DIR", "JETSKI_APP_DATA_DIR"),
        ),
    ):
        path = ADAPTER_DOCS / f"{stem}.toml"
        replacement = f"executable = '{sys.executable}'"
        text = re.sub(
            r"(?m)^executable = .*$",
            lambda _, r=replacement: r,
            path.read_text(encoding="utf-8"),
        )
        if os.name != "posix":
            text = text.replace("/home/USER", tmp_path.as_posix())
        prof = adapters.parse_profile(stem, text)
        assert prof.isolation is not None
        inherited = {
            expected_home_var: "/some/host/home",
            **{v: "leaked-value" for v in unset_vars},
        }
        eff = adapters.build_env(prof, inherited)
        assert Path(eff[expected_home_var]) == prof.isolation.home
        for v in unset_vars:
            assert v not in eff
        # Both new and resume argument lists must preserve isolation flags.
        assert prof.resume_args is not None
        if stem == "codex":
            assert "--disable" in prof.new_session_args and "plugins" in prof.new_session_args
            assert "--disable" in prof.resume_args and "plugins" in prof.resume_args
        else:
            assert "--disable-slash-commands" in prof.new_session_args
            assert "--disable-slash-commands" in prof.resume_args
            assert prof.session_lost_markers == ("antigravity-bridge: session_lost:",)
