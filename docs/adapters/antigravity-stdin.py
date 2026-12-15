#!/usr/bin/env python3
"""Stdin bridge for the Antigravity CLI (example; install next to the profile).

QuorumGit sends the room prompt on standard input. In print mode Antigravity
takes the prompt only as an argument (`-p=-` is a literal "-"), or on standard
input as one stream-json message. This bridge wraps the prompt as that
message, runs the CLI given as its arguments, and prints the single result
event as one JSON object. It holds no agent policy: flags, sandboxing,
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

_SESSION_ID = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_-]|\.(?!\.)){0,127}$")
_CONVERSATION_NOT_FOUND = re.compile(r'error:\s+conversation\s+"[^"]+"\s+not\s+found')
_SESSION_LOST_SENTINEL = "antigravity-bridge: session_lost: conversation not found"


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
        print(f"antigravity-bridge: {req_err}", file=sys.stderr)
        return 2
    prompt = sys.stdin.read()
    if not prompt.strip():
        print("empty prompt", file=sys.stderr)
        return 2
    message = json.dumps({"event": "user", "message": {"content": prompt}}) + "\n"
    cmd = [*cli_args, "--input-format", "stream-json", "--output-format", "stream-json"]
    proc = subprocess.run(cmd, input=message, text=True, capture_output=True, check=False)
    if proc.returncode:
        stderr_tail = proc.stderr[-2000:]
        if requested_id is not None and _CONVERSATION_NOT_FOUND.search(proc.stderr):
            print(_SESSION_LOST_SENTINEL, file=sys.stderr)
            if stderr_tail:
                sys.stderr.write(stderr_tail)
        else:
            if stderr_tail:
                sys.stderr.write(stderr_tail)
        return proc.returncode

    results: list[dict] = []
    for line_no, raw_line in enumerate(proc.stdout.splitlines(), 1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            event = json.loads(stripped)
        except ValueError:
            print(f"antigravity-bridge: malformed JSON on stream line {line_no}", file=sys.stderr)
            return 1
        if not isinstance(event, dict):
            print(f"antigravity-bridge: non-object stream event on line {line_no}", file=sys.stderr)
            return 1
        if event.get("event") == "result":
            payload = event.get("result")
            if not isinstance(payload, dict):
                print("antigravity-bridge: result payload must be a JSON object", file=sys.stderr)
                return 1
            results.append(payload)

    if len(results) != 1 or results[0].get("status") != "SUCCESS":
        print("antigravity-bridge: no single successful result", file=sys.stderr)
        return 1
    result = results[0]
    response = result.get("response")
    conversation_id = result.get("conversation_id")
    if not isinstance(response, str) or not response.strip():
        print("antigravity-bridge: result response must be a nonblank string", file=sys.stderr)
        return 1
    if not isinstance(conversation_id, str) or not _SESSION_ID.fullmatch(conversation_id):
        print("antigravity-bridge: invalid conversation_id in result", file=sys.stderr)
        return 1
    if requested_id is not None and conversation_id != requested_id:
        print(
            f"antigravity-bridge: resumed conversation_id mismatch "
            f"(requested {requested_id!r}, got {conversation_id!r})",
            file=sys.stderr,
        )
        return 1
    print(json.dumps({"response": response, "conversation_id": conversation_id}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
