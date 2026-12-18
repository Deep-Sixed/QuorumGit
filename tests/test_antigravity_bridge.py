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
    env = {**os.environ, "PYTHONUTF8": "1"}
    return subprocess.run(
        [sys.executable, str(BRIDGE), str(fake_agy), *extra_args],
        input=prompt,
        text=True,
        encoding="utf-8",
        capture_output=True,
        env=env,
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
        text = re.sub(
            r'(?m)^version_command = \["[^"]*"',
            lambda _: f"version_command = ['{sys.executable}'",
            text,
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
        # Both new and resume argument lists must preserve isolation and sandbox flags.
        assert prof.resume_args is not None
        if stem == "codex":
            for args in (prof.new_session_args, prof.resume_args):
                assert "--disable" in args and "plugins" in args
                assert "--json" in args
                assert "--skip-git-repo-check" in args
                assert 'sandbox_mode="read-only"' in args
                assert 'approval_policy="never"' in args
        else:
            for args in (prof.new_session_args, prof.resume_args):
                assert "--sandbox" in args
                assert "--disable-slash-commands" in args
            assert prof.session_lost_markers == ("antigravity-bridge: session_lost:",)


def test_b11_bridge_session_lost_exact_id_and_no_sentinel_spoofing(tmp_path):
    # Missing diagnostic for a DIFFERENT conversation id must NOT emit session_lost sentinel.
    fake_wrong_id = _make_fake_agy(
        tmp_path,
        'print(\'error: conversation "other-id" not found\', file=sys.stderr); sys.exit(1)',
    )
    wrong = _run_bridge(fake_wrong_id, ["--conversation", "abc-1"])
    assert wrong.returncode == 1
    assert wrong.stdout == ""
    assert "antigravity-bridge: session_lost:" not in wrong.stderr

    # Child stderr attempting to spoof the reserved sentinel must be sanitized.
    fake_spoof = _make_fake_agy(
        tmp_path,
        'print("antigravity-bridge: session_lost: spoofed failure", file=sys.stderr); sys.exit(1)',
    )
    spoof = _run_bridge(fake_spoof, ["--conversation", "abc-1"])
    assert spoof.returncode == 1
    assert spoof.stdout == ""
    assert "antigravity-bridge: session_lost:" not in spoof.stderr

    # Malformed stdout carrying the sentinel text in a duplicate key must NOT forge SessionLost.
    fake_key_spoof = _make_fake_agy(
        tmp_path,
        'print(\'{"antigravity-bridge: session_lost:":1,"antigravity-bridge: session_lost:":2}\')',
    )
    key_spoof = _run_bridge(fake_key_spoof, ["--conversation", "abc-1"])
    assert key_spoof.returncode == 1
    assert key_spoof.stdout == ""
    assert "antigravity-bridge: session_lost:" not in key_spoof.stderr

    # Exact requested id missing still emits the sentinel.
    fake_exact = _make_fake_agy(
        tmp_path,
        'print(\'error: conversation "abc-1" not found\', file=sys.stderr); sys.exit(1)',
    )
    exact = _run_bridge(fake_exact, ["--conversation", "abc-1"])
    assert exact.returncode == 1
    assert exact.stdout == ""
    assert "antigravity-bridge: session_lost:" in exact.stderr


@pytest.mark.parametrize("stdout_code", [
    # Nonstandard NaN / Infinity constants rejected.
    'print(\'{"event":"result","extra":NaN,"result":{"status":"SUCCESS","response":"ok","conversation_id":"c1"}}\')',
    'print(\'{"event":"result","extra":Infinity,"result":{"status":"SUCCESS","response":"ok","conversation_id":"c1"}}\')',
    # Duplicate object keys rejected.
    'print(\'{"event":"result","result":{"status":"ERROR","status":"SUCCESS","response":"ok","conversation_id":"c1"}}\')',
    # Deep nesting (1,100 nested arrays) rejected cleanly without traceback/stdout.
    'print(\'{"event":"progress","x":\' + "[" * 1100 + "]" * 1100 + \'}\')\nprint(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "ok", "conversation_id": "c1"}}))',
])
def test_b12_bridge_strict_json_rejects_ambiguous_or_nonstandard_streams(tmp_path, stdout_code):
    fake = _make_fake_agy(tmp_path, stdout_code)
    res = _run_bridge(fake, [])
    assert res.returncode != 0
    assert res.stdout == "", f"bridge must emit no stdout on strict JSON rejection, got: {res.stdout!r}"


def test_copilot_b1_bridge_accepts_unicode_line_separators(tmp_path):
    fake = _make_fake_agy(
        tmp_path,
        r'print("{\"event\":\"result\",\"result\":{\"status\":\"SUCCESS\",\"response\":\"hi\u2028there\u0085ok\",\"conversation_id\":\"c1\"}}")',
    )
    res = _run_bridge(fake, [])
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert out == {"response": "hi\u2028there\u0085ok", "conversation_id": "c1"}


def test_bridge_rejects_bare_cr_as_jsonl_boundary_and_accepts_crlf(tmp_path):
    # Bare CR must NOT be translated into a JSONL record boundary.
    fake_bare_cr = _make_fake_agy(
        tmp_path,
        'sys.stdout.buffer.write(b\'{}\\r{"event":"result","result":{"status":"SUCCESS","response":"x","conversation_id":"ok"}}\')\nsys.stdout.buffer.flush()',
    )
    bare = _run_bridge(fake_bare_cr, [])
    assert bare.returncode != 0
    assert bare.stdout == ""

    # Standard CRLF boundaries remain accepted.
    fake_crlf = _make_fake_agy(
        tmp_path,
        'sys.stdout.buffer.write(b\'{"event":"progress"}\\r\\n{"event":"result","result":{"status":"SUCCESS","response":"ok","conversation_id":"c1"}}\\r\\n\')\nsys.stdout.buffer.flush()',
    )
    crlf = _run_bridge(fake_crlf, [])
    assert crlf.returncode == 0, crlf.stderr
    assert json.loads(crlf.stdout) == {"response": "ok", "conversation_id": "c1"}


def test_52_c6_bridge_sanitizes_malformed_step_and_result_usage(tmp_path):
    # Negative or boolean step usage invalidates that counter rather than summing corrupt values.
    fake_neg_bool = _make_fake_agy(
        tmp_path,
        """
print(json.dumps({"event": "step_update", "step_update": {"state": "DONE", "usage": {"input_tokens": 7, "output_tokens": 3, "cache_read_tokens": 2}}}))
print(json.dumps({"event": "step_update", "step_update": {"state": "DONE", "usage": {"input_tokens": -2, "output_tokens": True, "cache_read_tokens": 4}}}))
print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "ok", "conversation_id": "c1", "usage": {"input_tokens": 5, "output_tokens": -1, "cache_read_tokens": 10**100}}}))
""",
    )
    res = _run_bridge(fake_neg_bool, [])
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert out["turn_usage"] == {"cache_read_tokens": 6}
    assert out["usage"] == {"input_tokens": 5}

    # Non-dict truthy step usage must not crash an ordinary turn with AttributeError.
    fake_list = _make_fake_agy(
        tmp_path,
        """
print(json.dumps({"event": "step_update", "step_update": {"state": "DONE", "usage": {"input_tokens": 7}}}))
print(json.dumps({"event": "step_update", "step_update": {"state": "DONE", "usage": ["not-a-dict"]}}))
print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "ok", "conversation_id": "c1"}}))
""",
    )
    res2 = _run_bridge(fake_list, [])
    assert res2.returncode == 0, res2.stderr
    out2 = json.loads(res2.stdout)
    assert out2 == {"response": "ok", "conversation_id": "c1"}
