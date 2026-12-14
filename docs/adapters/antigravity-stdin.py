#!/usr/bin/python3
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
result with a reply and a conversation id was produced.
"""

import json
import subprocess
import sys


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: antigravity-stdin.py /abs/path/agy [flags...]", file=sys.stderr)
        return 2
    prompt = sys.stdin.read()
    if not prompt.strip():
        print("empty prompt", file=sys.stderr)
        return 2
    message = json.dumps({"event": "user", "message": {"content": prompt}}) + "\n"
    cmd = [*sys.argv[1:], "--input-format", "stream-json", "--output-format", "stream-json"]
    proc = subprocess.run(cmd, input=message, text=True, capture_output=True, check=False)
    if proc.returncode:
        sys.stderr.write(proc.stderr[-2000:])
        return proc.returncode
    results = []
    turn_usage: dict = {}
    for line in proc.stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("event") == "result":
            results.append(event.get("result") or {})
        step = event.get("step_update") if event.get("event") == "step_update" else None
        if isinstance(step, dict) and step.get("state") == "DONE":
            for key, value in (step.get("usage") or {}).items():
                if isinstance(value, int) and not isinstance(value, bool):
                    turn_usage[key] = turn_usage.get(key, 0) + value
    if len(results) != 1 or results[0].get("status") != "SUCCESS":
        print("no single successful result", file=sys.stderr)
        return 1
    result = results[0]
    if not result.get("conversation_id") or not str(result.get("response", "")).strip():
        print("incomplete result", file=sys.stderr)
        return 1
    reply = {"response": result["response"], "conversation_id": result["conversation_id"]}
    if isinstance(result.get("usage"), dict):
        reply["usage"] = result["usage"]
    if turn_usage:
        reply["turn_usage"] = turn_usage
    print(json.dumps(reply))
    return 0


if __name__ == "__main__":
    sys.exit(main())
