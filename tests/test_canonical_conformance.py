"""Canonical JSON conformance (RFC 8785 / JCS profile) and hash compatibility.

Every accept vector is compared against a **committed** canonical form and
digest, not against another live implementation: two implementations agreeing
proves only that they agree, and they can agree by being identically wrong.

tests/vectors/canonicalization.json is a byte-exact copy of the EVECOR Notary
v1 vectors (evecor.notary.vectors.v1, sha256 0f1f71b3bfae727d055ae7e800492a735a08f76ac4f49528f22e955d8a5237f7).
It is vendored so this repository's CI can run the suite on its own. If the
file is missing the module raises rather than skipping: a conformance test that
silently skips certifies nothing while appearing green.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import subprocess
import sys
from pathlib import Path

import pytest

from quorumgit import gate
from quorumgit.canonical import (
    HASH_PATTERN,
    CanonicalError,
    canonical_json,
    stable_hash,
)
from tests.conftest import ensure_agent

_VECTORS = Path(__file__).parent / "vectors" / "canonicalization.json"
_VECTORS_SHA256 = "0f1f71b3bfae727d055ae7e800492a735a08f76ac4f49528f22e955d8a5237f7"

if not _VECTORS.exists():
    raise RuntimeError(f"Canonicalization vectors not found at {_VECTORS}.")

_RAW = _VECTORS.read_bytes()
_DATA = json.loads(_RAW)
ACCEPT = _DATA["accept"]


def _legacy_hash(payload: dict) -> str:
    """The implementation this module replaced, kept verbatim for comparison."""
    return "sha256:" + hashlib.sha256(
        json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
    ).hexdigest()


def test_vectors_file_is_the_pinned_copy():
    """Edits to the vendored vectors must be deliberate, not incidental."""
    assert hashlib.sha256(_RAW).hexdigest() == _VECTORS_SHA256


@pytest.mark.parametrize("vector", ACCEPT, ids=[v["name"] for v in ACCEPT])
def test_accept_vector_matches_committed_form(vector):
    got = canonical_json(vector["input"]).decode("utf-8")
    assert got == vector["canonical"], vector["why"]
    assert stable_hash(vector["input"]) == vector["digest"]


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"x": 1.5}, id="float"),
        pytest.param({"x": 2**53}, id="integer_above_safe_range"),
        pytest.param({"x": -(2**53)}, id="integer_below_safe_range"),
        pytest.param({1: "a"}, id="non_string_key"),
        pytest.param({"x": float("nan")}, id="nan"),
        pytest.param({"x": float("inf")}, id="infinity"),
        pytest.param({"x": b"bytes"}, id="unsupported_type"),
        pytest.param({"x": [{"y": 0.1}]}, id="nested_float"),
        pytest.param({"x": 10**5000}, id="integer_beyond_str_digit_limit"),
        pytest.param({10**5000: "a"}, id="huge_int_key"),
        pytest.param({"\ud800": 1}, id="lone_surrogate_key"),
        pytest.param({"x": "a\udfffb"}, id="lone_surrogate_value"),
        pytest.param({"x": [{"y": "\ud83d"}]}, id="nested_lone_surrogate"),
    ],
)
def test_out_of_profile_payload_is_refused(payload):
    """Refused, not coerced. A divergent digest is undetectable where produced."""
    with pytest.raises(CanonicalError):
        canonical_json(payload)


def test_digest_format_matches_schema_constraint():
    """approvals.operation_hash is checked against this pattern."""
    assert HASH_PATTERN.match(stable_hash({"type": "t", "repository": "r"}))


def test_realistic_operations_hash_identically_to_previous_implementation():
    """operation_hash carries approval identity and idempotency, so in-profile
    operations recorded before this change must keep their exact hash."""
    for payload in (
        {"type": "force_push", "repository": "EVECOR", "branch": "main"},
        {"type": "merge", "repository": "QuorumGit", "pr": 12, "approvers": ["a", "b"]},
        {"repository": "z", "type": "a", "nested": {"b": 1, "A": 2}, "list": [3, 1, 2]},
        {
            "type": "lease_takeover",
            "repository": "repo-1",
            "task_id": 7,
            "from_claim_id": 3,
            "from_agent": "agent-one",
            "to_agent": "agent-two",
        },
        {"type": "protected_ref_update", "repository": "r", "ref": "refs/heads/main",
         "old": "0" * 40, "new": "f" * 40, "force": True, "note": None},
        {"type": "t", "repository": "r", "e": "café → ω", "s": "a\nb\t\"q\"\\"},
    ):
        assert stable_hash(payload) == _legacy_hash(payload)


def _random_in_profile(rng: random.Random, depth: int = 0):
    """A random in-profile value whose keys avoid the one collation-divergent
    case (a BMP character >= U+E000 against an astral character)."""
    alphabet = "abcXYZ_-./:0123456789 éω→\n\t\"\\\x00Ā中퟿"
    kind = rng.randrange(7 if depth < 3 else 4)
    if kind == 0:
        return None
    if kind == 1:
        return rng.random() < 0.5
    if kind == 2:
        return rng.randint(-(2**53 - 1), 2**53 - 1)
    if kind == 3:
        return "".join(rng.choice(alphabet) for _ in range(rng.randrange(8)))
    if kind == 4:
        return [_random_in_profile(rng, depth + 1) for _ in range(rng.randrange(4))]
    keys = {"".join(rng.choice(alphabet) for _ in range(rng.randrange(1, 6)))
            for _ in range(rng.randrange(5))}
    return {k: _random_in_profile(rng, depth + 1) for k in keys}


def test_random_in_profile_payloads_hash_identically_to_previous_implementation():
    rng = random.Random(20261130)
    for _ in range(2000):
        payload = {"type": "t", "repository": "r", "v": _random_in_profile(rng)}
        assert stable_hash(payload) == _legacy_hash(payload)


def test_only_divergent_collation_case_changes_the_hash():
    """Documents the single in-profile case whose hash changes."""
    payload = {"type": "t", "repository": "r", "": 1, "\U0001f680": 2}
    assert stable_hash(payload) != _legacy_hash(payload)


def test_operation_hash_reports_out_of_profile_as_gate_error():
    with pytest.raises(gate.GateError, match="cannot be hashed reproducibly"):
        gate.operation_hash({"type": "t", "repository": "r", "ratio": 0.5})


def test_lone_surrogate_from_cli_json_is_a_gate_error():
    """json.loads accepts \\ud800 escapes; the gate must refuse, not crash."""
    for text in (
        '{"type":"t","repository":"r","\\ud800":1}',
        '{"type":"t","repository":"r","a":"\\ud800"}',
    ):
        with pytest.raises(gate.GateError, match="lone surrogate"):
            gate.operation_hash(json.loads(text))


def test_error_paths_quote_keys_unambiguously():
    """A dotted key and real nesting must not report the same location."""
    with pytest.raises(CanonicalError) as dotted:
        canonical_json({"a.b": 1.5})
    with pytest.raises(CanonicalError) as nested:
        canonical_json({"a": {"b": 1.5}})
    assert str(dotted.value).startswith('$["a.b"]:')
    assert str(nested.value).startswith('$["a"]["b"]:')
    with pytest.raises(CanonicalError) as newline:
        canonical_json({"a\nb": 1.5})
    assert "\n" not in str(newline.value)


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param({"x": float("nan")}, id="nan"),
        pytest.param({"x": "\ud800"}, id="lone_surrogate_value"),
        pytest.param({"\udfff": 1}, id="lone_surrogate_key"),
        pytest.param({"x": 10**5000}, id="huge_integer"),
    ],
)
def test_out_of_profile_approval_request_is_refused_and_records_nothing(
    conn, approval_repo, bad
):
    ensure_agent(conn, "requester")
    before = conn.execute("SELECT COUNT(*) FROM approvals").fetchone()[0]
    with pytest.raises(gate.GateError):
        gate.request_approval(
            conn,
            {"type": "test_op", "repository": approval_repo, **bad},
            requested_by="requester",
        )
    conn.rollback()
    after = conn.execute("SELECT COUNT(*) FROM approvals").fetchone()[0]
    assert after == before


def test_cli_refuses_lone_surrogate_without_traceback(committed_conn, cfg):
    """The real entry point: `quorumgit approve hash/request` with a \\ud800
    escape exits 1 with a QuorumGit error, not a UnicodeEncodeError traceback,
    and records no approval."""
    ensure_agent(committed_conn, "cli-requester")
    committed_conn.commit()
    count = "SELECT COUNT(*) FROM approvals"
    before = committed_conn.execute(count).fetchone()[0]
    env = {**os.environ, "QUORUMGIT_DATA_DIR": str(cfg.data_dir)}
    env.pop("QUORUMGIT_AGENT", None)
    for operation in (
        '{"type":"test_op","repository":"r","\\ud800":1}',
        '{"type":"test_op","repository":"r","x":"\\ud800"}',
    ):
        for args in (
            ["approve", "hash", operation],
            ["approve", "request", operation, "--agent", "cli-requester"],
        ):
            result = subprocess.run(
                [sys.executable, "-m", "quorumgit", *args],
                capture_output=True, text=True, env=env, check=False,
            )
            assert result.returncode == 1, (args, result.stderr)
            assert "[quorumgit] ERROR:" in result.stderr
            assert "lone surrogate" in result.stderr
            assert "Traceback" not in result.stderr
    committed_conn.rollback()
    assert committed_conn.execute(count).fetchone()[0] == before
