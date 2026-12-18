"""A stand-in agent CLI for adapter tests. Never calls a real provider.

Usage: python fake_agent.py --mode MODE [--resume SESSION] [--out FILE]
                            [--workdir DIR] [--pidfile FILE]

Reads the prompt from stdin and answers according to MODE:

  json        one JSON object: {"result": ..., "session_id": ..., "is_error": false}
  jsonl       JSON-lines events, including unknown event types and a non-JSON line
  outfile     JSON-lines with the session id; the reply goes to --out
  error       one JSON object with is_error true
  noreply     exits 0 but prints nothing useful
  crash       prints to stderr and exits 3
  jsonfail    an is_error JSON object on stdout, nothing on stderr, exit 1
  lost        with --resume: "no session found" on stderr, exit 1
  hang        sleeps far beyond any test timeout
  spawn       starts a grandchild that sleeps, writes its pid to --pidfile, then hangs
  env         replies with which FAKE_* environment variables are present
  usage       replies OK with token counters, the way CLIs report usage: per
              turn in "usage" and per session (running totals) under
              "by_model.<model>". The turn number is the number of lines in
              the session record ($FAKE_RECORD_DIR is required). The model is
              $FAKE_MODEL (default model-a), or $FAKE_MODEL_LATER after turn 1;
              $FAKE_USAGE_BAD makes the per-session totals wrong. It also
              appends the per-turn counts to the record as a "usage" line

With $FAKE_RECORD_DIR set, every mode first appends $FAKE_RECORD_TEXT (default
"clean record") to $FAKE_RECORD_DIR/rollout-<session>.jsonl, the way a CLI
records its session under its home directory.
  talk        a room participant: saves each prompt to $FAKE_PROMPT_DIR as
              <FAKE_NAME>-<n>.txt and answers its n-th call with the n-th entry
              of $FAKE_STATUSES (comma-separated, last entry repeats):
              CONTINUE / CONSENSUS / BLOCKED, or HANG, CRASH, LOST (fail a
              resume as if the session were gone), NOSTATUS, SLOW (wait
              $FAKE_SLOW_SECONDS, default 3, then reply CONTINUE)

The reply always ends with a status line so callers can exercise the full
room protocol.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time


def reply_text(prompt: str, args) -> str:
    resumed = f"resumed {args.resume}" if args.resume else "new session"
    return (
        f"Received {len(prompt)} chars ({resumed}) in {os.path.basename(args.workdir or os.getcwd())}."
        "\nSTATUS: CONTINUE"
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", required=True)
    parser.add_argument("--resume")
    parser.add_argument("--out")
    parser.add_argument("--workdir")
    parser.add_argument("--pidfile")
    args = parser.parse_args()
    prompt = sys.stdin.read()
    session = args.resume or "session-new-1"
    if args.mode == "usage" and not args.resume:
        session = f"session-{os.getpid()}-{time.time_ns()}"  # new each time, like a CLI
    reported_session: object = session
    if os.environ.get("FAKE_NO_SESSION") == "1":
        reported_session = None
    elif "FAKE_REPORT_SESSION_JSON" in os.environ:
        reported_session = json.loads(os.environ["FAKE_REPORT_SESSION_JSON"])
    elif "FAKE_REPORT_SESSION" in os.environ:
        reported_session = os.environ["FAKE_REPORT_SESSION"]
    record_dir = os.environ.get("FAKE_RECORD_DIR")
    if record_dir and os.environ.get("FAKE_SKIP_RECORD") != "1":
        # Like a CLI writing its own session record under its home directory.
        record_session = os.environ.get("FAKE_RECORD_SESSION", session)
        os.makedirs(record_dir, exist_ok=True)
        with open(os.path.join(record_dir, f"rollout-{record_session}.jsonl"), "a",
                  encoding="utf-8") as fh:
            default_rec = json.dumps({"type": "turn", "agents_md": {}})
            fh.write(os.environ.get("FAKE_RECORD_TEXT", default_rec) + "\n")

    if args.mode == "json":
        payload: dict[str, object] = {
            "type": "result",
            "result": reply_text(prompt, args),
            "is_error": False,
        }
        if reported_session is not None or os.environ.get("FAKE_NULL_SESSION") == "1":
            payload["session_id"] = reported_session
        print(json.dumps(payload))
    elif args.mode == "jsonl":
        if reported_session is not None:
            print(json.dumps({"type": "thread.started", "thread_id": reported_session}))
        extra_sid = os.environ.get("FAKE_CONFLICT_SESSION")
        if extra_sid:
            print(json.dumps({"type": "thread.started", "thread_id": extra_sid}))
        print("a progress line that is not JSON")
        print(json.dumps({"type": "brand.new.event", "payload": {"x": 1}}))
        print(json.dumps({"type": "item.completed", "text": "draft that must be ignored"}))
        print(json.dumps({"type": "turn.completed", "text": reply_text(prompt, args)}))
    elif args.mode == "outfile":
        if reported_session is not None:
            print(json.dumps({"type": "thread.started", "thread_id": reported_session}))
        extra_sid = os.environ.get("FAKE_CONFLICT_SESSION")
        if extra_sid:
            print(json.dumps({"type": "thread.started", "thread_id": extra_sid}))
        assert args.out and os.path.isabs(args.out)
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(reply_text(prompt, args))
    elif args.mode == "error":
        print(json.dumps({"result": "quota exhausted", "session_id": session,
                          "is_error": True}))
    elif args.mode == "jsonfail":
        raw = os.environ.get("FAKE_JSONFAIL_STDOUT")
        if raw is not None:
            print(raw)
        else:
            print(json.dumps({"type": "result", "is_error": True, "session_id": session,
                              "result": "usage limit reached"}))
        return 1
    elif args.mode == "noreply":
        print(json.dumps({"session_id": session}))
    elif args.mode == "crash":
        print(os.environ.get("FAKE_CRASH_STDERR", "fatal: simulated crash"), file=sys.stderr)
        return 3
    elif args.mode == "lost":
        if args.resume:
            print(f"error: no session found with id {args.resume}", file=sys.stderr)
            return 1
        print(json.dumps({"result": reply_text(prompt, args), "session_id": session}))
    elif args.mode == "hang":
        time.sleep(600)
    elif args.mode == "spawn":
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        assert args.pidfile
        with open(args.pidfile, "w", encoding="utf-8") as fh:
            fh.write(str(child.pid))
        time.sleep(600)
    elif args.mode == "talk":
        name = os.environ["FAKE_NAME"]
        folder = os.environ["FAKE_PROMPT_DIR"]
        calls = len([f for f in os.listdir(folder) if f.startswith(f"{name}-")])
        with open(os.path.join(folder, f"{name}-{calls + 1}.txt"), "w",
                  encoding="utf-8") as fh:
            fh.write(prompt)
        statuses = os.environ.get("FAKE_STATUSES", "CONTINUE").split(",")
        status = statuses[min(calls, len(statuses) - 1)]
        if status == "HANG":
            time.sleep(600)
        if status == "SLOW":
            time.sleep(float(os.environ.get("FAKE_SLOW_SECONDS", "3")))
            status = "CONTINUE"
        if status == "CRASH":
            print("fatal: simulated crash", file=sys.stderr)
            return 3
        if status == "LOST" and args.resume:
            print(f"error: no session found with id {args.resume}", file=sys.stderr)
            return 1
        line = "" if status == "NOSTATUS" else f"\nSTATUS: {status}"
        if status == "LOST":
            line = "\nSTATUS: CONTINUE"
        print(json.dumps({"result": f"{name} speaking, call {calls + 1}.{line}",
                          "session_id": args.resume or f"{name}-session-{calls + 1}"}))
    elif args.mode == "env":
        present = sorted(k for k in os.environ if k.startswith("FAKE_"))
        print(json.dumps({"result": "env: " + ",".join(present) + "\nSTATUS: CONTINUE",
                          "session_id": session}))
    elif args.mode == "usage":
        assert record_dir
        record = os.path.join(record_dir, f"rollout-{session}.jsonl")
        with open(record, encoding="utf-8") as fh:
            turn = sum(1 for line in fh if not line.startswith('{"type": "usage"'))
        model = os.environ.get("FAKE_MODEL", "model-a")
        if turn > 1:
            model = os.environ.get("FAKE_MODEL_LATER", model)

        def counted(n: int) -> dict:
            return {"in": 100 + n, "out": 2, "cache_read": 50 * n}

        totals = {k: sum(counted(n)[k] for n in range(1, turn + 1)) for k in counted(1)}
        if os.environ.get("FAKE_USAGE_BAD"):
            totals = counted(turn)
        with open(record, "a", encoding="utf-8") as fh:  # the per-turn counts again
            fh.write(json.dumps({"type": "usage", "usage": counted(turn)}) + "\n")
        print(json.dumps({"result": "OK", "session_id": session, "is_error": False,
                          "usage": counted(turn),
                          "by_model": {model: {**totals, "name": model}}}))
    else:
        print(f"unknown mode {args.mode}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
