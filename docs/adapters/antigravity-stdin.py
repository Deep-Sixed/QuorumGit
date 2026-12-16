#!/usr/bin/env python3
"""Stdin bridge for the Antigravity CLI (example; install next to the profile).

QuorumGit sends the room prompt on standard input. In print mode Antigravity
takes the prompt only as an argument (`-p=-` is a literal "-"), or on standard
input as one stream-json message. This bridge wraps the prompt as that
message, runs the CLI given as its arguments, and prints the single result
event as one JSON object: the reply, the conversation id, the result's usage
(running totals for the conversation) and turn_usage, the sum of the usage
of this invocation's steps. It holds no agent policy: flags, sandboxing,
environment and isolation all come from the adapter profile.

Usage (from the profile): antigravity-stdin.py /abs/path/agy [agy flags...]
Exits non-zero, printing nothing on stdout, unless exactly one successful
result with a nonblank string reply and a valid string conversation id (equal
to the requested ``--conversation`` id on resume) was produced.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from typing import Any

_SESSION_ID = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_-]|\.(?!\.)){0,127}$")
_SENTINEL_PREFIX = "antigravity-bridge: session_lost:"
_SESSION_LOST_SENTINEL = f"{_SENTINEL_PREFIX} conversation not found"
_MAX_JSON_DEPTH = 128
# Authoritative OmniLink M1-A contract maximum (signed 64-bit integer).
_MAX_TOKEN_COUNT = (1 << 63) - 1


def _valid_token_count(value: Any) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 0 <= value <= _MAX_TOKEN_COUNT
    )


def _split_lines(text: str) -> list[str]:
    """Split strictly on LF/CRLF protocol boundaries (never U+2028/U+2029/U+0085)."""
    return [line.removesuffix("\r") for line in text.split("\n")]


def _reject_constant(token: str) -> Any:
    raise ValueError(f"nonstandard JSON constant: {token}")


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key: {key!r}")
        obj[key] = value
    return obj


def _loads_strict(text: str) -> Any:
    """Parse strict RFC 8259 JSON: reject duplicate keys, NaN/Infinity, and excessive depth."""
    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except RecursionError as exc:
        raise ValueError("JSON nesting depth exceeded") from exc
    stack: list[tuple[Any, int]] = [(parsed, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > _MAX_JSON_DEPTH:
            raise ValueError(f"JSON nesting depth exceeds {_MAX_JSON_DEPTH}")
        if isinstance(node, dict):
            for v in node.values():
                if isinstance(v, (dict, list)):
                    stack.append((v, depth + 1))
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (dict, list)):
                    stack.append((item, depth + 1))
    return parsed


def _is_requested_conversation_not_found(stderr: str, requested_id: str) -> bool:
    """Match a complete missing-conversation diagnostic for the exact requested ID."""
    pattern = re.compile(
        rf'(?m)^\s*(?:[A-Za-z0-9_.-]+:\s+)?error:\s+conversation\s+"{re.escape(requested_id)}"\s+not\s+found\s*\.?\s*$'
    )
    return pattern.search(stderr) is not None


def _sanitize_forwarded_stderr(text: str) -> str:
    """Prevent untrusted stderr or error details from impersonating the session_lost sentinel."""
    return re.sub(
        re.escape(_SENTINEL_PREFIX),
        "antigravity-cli-stderr: session_lost_redacted:",
        text,
        flags=re.IGNORECASE,
    )


def _emit_error(message: str) -> None:
    """Write a bridge error to stderr, guaranteeing the reserved sentinel cannot be forged."""
    print(_sanitize_forwarded_stderr(message), file=sys.stderr)


def _requested_conversation(argv: list[str]) -> tuple[str | None, str | None]:
    """Extract the requested --conversation id, if any. Returns (id, error)."""
    found: list[str] = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--conversation":
            if i + 1 >= len(argv):
                return None, "missing value for --conversation"
            found.append(argv[i + 1])
            i += 2
            continue
        if arg.startswith("--conversation="):
            found.append(arg.split("=", 1)[1])
        i += 1
    if not found:
        return None, None
    if len(found) > 1:
        return None, "multiple --conversation flags supplied"
    cid = found[0]
    if not _SESSION_ID.fullmatch(cid):
        return None, f"invalid requested conversation id: {cid!r}"
    return cid, None


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: antigravity-stdin.py /abs/path/agy [flags...]", file=sys.stderr)
        return 2
    cli_args = sys.argv[1:]
    requested_id, req_err = _requested_conversation(cli_args[1:])
    if req_err is not None:
        _emit_error(f"antigravity-bridge: {req_err}")
        return 2
    prompt = sys.stdin.read()
    if not prompt.strip():
        _emit_error("empty prompt")
        return 2
    message = json.dumps({"event": "user", "message": {"content": prompt}}) + "\n"
    cmd = [*cli_args, "--input-format", "stream-json", "--output-format", "stream-json"]
    # Capture raw bytes so Python universal newlines never turn bare CR into a JSONL split.
    proc = subprocess.run(
        cmd,
        input=message.encode("utf-8"),
        capture_output=True,
        check=False,
    )
    stderr_text = proc.stderr.decode("utf-8", errors="replace")
    if proc.returncode:
        stderr_tail = _sanitize_forwarded_stderr(stderr_text[-2000:])
        if requested_id is not None and _is_requested_conversation_not_found(
            stderr_text, requested_id
        ):
            print(_SESSION_LOST_SENTINEL, file=sys.stderr)
            if stderr_tail:
                sys.stderr.write(stderr_tail)
        else:
            if stderr_tail:
                sys.stderr.write(stderr_tail)
        return proc.returncode
    try:
        stdout_text = proc.stdout.decode("utf-8")
    except UnicodeDecodeError as exc:
        _emit_error(f"antigravity-bridge: non-UTF-8 stdout from CLI: {exc}")
        return 1

    results: list[dict] = []
    turn_usage: dict[str, int] = {}
    invalid_turn_keys: set[str] = set()
    turn_usage_corrupt = False
    for line_no, raw_line in enumerate(_split_lines(stdout_text), 1):
        stripped = raw_line.strip(" \t")
        if not stripped:
            continue
        try:
            event = _loads_strict(stripped)
        except ValueError as exc:
            _emit_error(f"antigravity-bridge: malformed JSON on stream line {line_no}: {exc}")
            return 1
        if not isinstance(event, dict):
            _emit_error(f"antigravity-bridge: non-object stream event on line {line_no}")
            return 1
        if event.get("event") == "result":
            payload = event.get("result")
            if not isinstance(payload, dict):
                _emit_error("antigravity-bridge: result payload must be a JSON object")
                return 1
            results.append(payload)
        step = event.get("step_update") if event.get("event") == "step_update" else None
        if isinstance(step, dict) and step.get("state") == "DONE":
            raw_usage = step.get("usage")
            if raw_usage is None:
                continue
            if not isinstance(raw_usage, dict):
                turn_usage_corrupt = True
                continue
            for key, value in raw_usage.items():
                if not isinstance(key, str):
                    turn_usage_corrupt = True
                    continue
                if not _valid_token_count(value):
                    invalid_turn_keys.add(key)
                    continue
                new_total = turn_usage.get(key, 0) + value
                if new_total > _MAX_TOKEN_COUNT:
                    invalid_turn_keys.add(key)
                else:
                    turn_usage[key] = new_total

    if len(results) != 1 or results[0].get("status") != "SUCCESS":
        _emit_error("antigravity-bridge: no single successful result")
        return 1
    result = results[0]
    response = result.get("response")
    conversation_id = result.get("conversation_id")
    if not isinstance(response, str) or not response.strip():
        _emit_error("antigravity-bridge: result response must be a nonblank string")
        return 1
    if not isinstance(conversation_id, str) or not _SESSION_ID.fullmatch(conversation_id):
        _emit_error("antigravity-bridge: invalid conversation_id in result")
        return 1
    if requested_id is not None and conversation_id != requested_id:
        _emit_error(
            f"antigravity-bridge: resumed conversation_id mismatch "
            f"(requested {requested_id!r}, got {conversation_id!r})"
        )
        return 1
    reply: dict[str, object] = {"response": response, "conversation_id": conversation_id}
    raw_result_usage = result.get("usage")
    if isinstance(raw_result_usage, dict):
        clean_result_usage = {
            k: v
            for k, v in raw_result_usage.items()
            if isinstance(k, str) and _valid_token_count(v)
        }
        if clean_result_usage:
            reply["usage"] = clean_result_usage
    if not turn_usage_corrupt:
        clean_turn_usage = {
            k: v for k, v in turn_usage.items() if k not in invalid_turn_keys
        }
        if clean_turn_usage:
            reply["turn_usage"] = clean_turn_usage
    print(json.dumps(reply))
    return 0


if __name__ == "__main__":
    sys.exit(main())
