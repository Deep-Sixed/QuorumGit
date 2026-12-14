"""Capability probes: what an agent's CLI reports about the model it ran,
the effort it used, its sessions and its token counters.

A profile's optional ``[observe]`` section says where a CLI reports each of
these, in its output or in the session record it keeps under its isolated
home. :func:`probe_capabilities` runs the profile twice (a new session, then
a resume of it) with a trivial prompt and returns a **capability snapshot**:
one JSON-ready document, for one CLI version, with its provenance.

Rules the snapshot keeps:

* Every value is ``observed`` (with where it came from) or ``unavailable``
  (with a null value). Nothing is guessed. A path that matches several
  different values is ambiguous and so unavailable.
* Requested and observed model and effort are reported separately. A
  difference is a problem, never silently accepted.
* Token counters are labelled per turn (delta) or per session (cumulative),
  as the profile declares. The declaration is **verified** only when a
  profile names both and, over the two probe turns, the per-session counter
  is exactly the running total of the per-turn one. A single source, or a
  mismatch, leaves the semantics unverified (mismatch: ``unknown``), and
  cumulative counters must then never be summed.

Probing invokes the agent twice, and so uses a little of its account's
allowance. It reads, never changes, the CLI's session record.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import re
import subprocess
import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from . import __version__, adapters
from .adapters import Counters, Observed, Profile

SNAPSHOT_VERSION = 1
VERSION_TIMEOUT_SECONDS = 30
# Matches what OmniLink's contracts accept as a CLI version.
_VERSION = re.compile(r"\d+\.\d+[0-9A-Za-z.+-]*")
_SEMANTICS = {"turn": ("delta", "turn"), "session": ("cumulative", "session")}

Value = dict[str, Any]


def _unavailable() -> Value:
    return {"status": "unavailable", "value": None}


def _observed(value: Any, method: str) -> Value:
    return {"status": "observed", "value": value, "method": method}


def _method(source: str) -> str:
    return "session_record" if source == "record" else "cli_report"


# ------------------------------------------------------------------ reading


def _events(text: str) -> list[dict]:
    events = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def _document(stdout: str) -> list[dict]:
    try:
        document = json.loads(stdout)
    except ValueError:
        lines = [line for line in stdout.splitlines() if line.strip()]
        try:
            document = json.loads(lines[-1]) if lines else None
        except ValueError:
            document = None
    return [document] if isinstance(document, dict) else []


def _walk(node: Any, parts: list[str]) -> Iterable[Any]:
    if not parts:
        yield node
        return
    if not isinstance(node, dict):
        return
    head, rest = parts[0], parts[1:]
    children = node.values() if head == "*" else ([node[head]] if head in node else [])
    for child in children:
        yield from _walk(child, rest)


def _values(event: Mapping[str, Any], path: str) -> list[Any]:
    return [v for v in _walk(event, path[2:].split(".")) if v is not None]


def _matches(event: Mapping[str, Any], match: Mapping[str, Any]) -> bool:
    for key, want in match.items():
        found = _values(event, "$." + key)
        if len(found) != 1 or found[0] != want or type(found[0]) is not type(want):
            return False
    return True


class _Sources:
    """The two places a CLI reports into, read once per turn."""

    def __init__(self, profile: Profile, stdout: str, session: str | None):
        self.profile = profile
        self.stdout = stdout
        self.session = session
        self._record: list[dict] | None = None

    def events(self, source: str) -> list[dict]:
        if source == "stdout_json":
            return _document(self.stdout)
        if source == "stdout_jsonl":
            return _events(self.stdout)
        if self._record is None:
            self._record = []
            iso = self.profile.isolation
            if iso is not None and self.session:
                for path in adapters.session_record_paths(iso, self.session):
                    text = path.read_bytes().decode("utf-8", errors="replace")
                    self._record.extend(_events(text))
        return self._record

    def lookup(self, source: str, match: Mapping[str, Any], path: str,
               notes: list[str], label: str) -> Any:
        """The value at ``path`` in the last matching event that has one."""
        for event in reversed(self.events(source)):
            if match and not _matches(event, match):
                continue
            found = _values(event, path)
            if not found:
                continue
            distinct = {json.dumps(v, sort_keys=True) for v in found}
            if len(distinct) > 1:
                notes.append(f"{label}: {path} is ambiguous ({len(distinct)} values)")
                return None
            return found[0]
        return None


def _text_value(sources: _Sources, where: Observed | None,
                notes: list[str], label: str) -> Value:
    if where is None:
        return _unavailable()
    value = sources.lookup(where.source, where.match, where.path, notes, label)
    if isinstance(value, str) and value.strip():
        return _observed(value, _method(where.source))
    if value is not None:
        notes.append(f"{label}: {where.path} is not a string")
    return _unavailable()


def _counter_values(sources: _Sources, where: Counters, notes: list[str],
                    label: str) -> dict[str, Value]:
    out: dict[str, Value] = {}
    for name in adapters.TOKEN_FIELDS:
        path = where.fields.get(name)
        value = (sources.lookup(where.source, where.match, path, notes, f"{label}.{name}")
                 if path else None)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            out[name] = _observed(value, _method(where.source))
        else:
            if value is not None:
                notes.append(f"{label}.{name}: {path} is not a token count")
            out[name] = _unavailable()
    return out


# ---------------------------------------------------------------- verifying


def _number(value: Value) -> int | None:
    return value["value"] if value["status"] == "observed" else None


def verify_counters(turns: list[dict[str, Value]],
                    sessions: list[dict[str, Value]]) -> tuple[bool, list[str]]:
    """Whether per-session counters are the running total of per-turn ones.

    Needs two turns of one session. Only a field observed in both sources on
    both turns, with tokens on both turns, is evidence; at least one is
    required. Any field that breaks the rule is a problem.
    """
    if len(turns) < 2 or len(sessions) < 2:
        return False, []
    problems = []
    evidence = 0
    for name in adapters.TOKEN_FIELDS:
        d1, d2 = _number(turns[0][name]), _number(turns[1][name])
        c1, c2 = _number(sessions[0][name]), _number(sessions[1][name])
        if None in (d1, d2, c1, c2):
            continue
        assert d1 is not None and d2 is not None and c1 is not None and c2 is not None
        if c1 != d1 or c2 != c1 + d2:
            problems.append(
                f"tokens.{name}: per-session {c1} then {c2} is not the running "
                f"total of per-turn {d1} then {d2}"
            )
        elif d1 > 0 and d2 > 0:
            evidence += 1
    return (not problems and evidence > 0), problems


def _resets(sessions: list[dict[str, Value]]) -> list[str]:
    found = []
    for name in adapters.TOKEN_FIELDS:
        values = [_number(s[name]) for s in sessions]
        known = [v for v in values if v is not None]
        if any(b < a for a, b in itertools.pairwise(known)):
            found.append(name)
    return found


def _compare(requested: str | None, observed: list[Value], label: str,
             problems: list[str]) -> tuple[Value, str]:
    seen = [v for v in observed if v["status"] == "observed"]
    if len({v["value"] for v in seen}) > 1:
        problems.append(f"{label} changed between turns: "
                        + ", ".join(str(v["value"]) for v in seen))
        return _unavailable(), "unverifiable"
    last = observed[-1] if observed else _unavailable()
    if requested is None:
        return last, "not_requested"
    if last["status"] != "observed":
        return last, "unverifiable"
    if last["value"] != requested:
        problems.append(f"{label}: requested {requested}, observed {last['value']}")
        return last, "mismatch"
    return last, "match"


# ------------------------------------------------------------------ probing


def cli_version(profile: Profile, base_env: Mapping[str, str] | None = None) -> Value:
    """The CLI's own report of its version, from ``observe.version_command``."""
    command = profile.observe.version_command if profile.observe else ()
    if not command:
        return _unavailable()
    try:
        proc = subprocess.run(
            list(command), env=adapters.build_env(profile, base_env),
            stdin=subprocess.DEVNULL, capture_output=True, check=False,
            timeout=VERSION_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return _unavailable()
    text = (proc.stdout + proc.stderr).decode("utf-8", errors="replace")
    found = _VERSION.search(text) if proc.returncode == 0 else None
    if not found or len(found.group(0)) > 64:
        return _unavailable()
    return _observed(found.group(0), "cli_report")


def _profile_sha256(profile: Profile) -> str | None:
    if profile.source_path is None or not profile.source_path.is_file():
        return None
    return hashlib.sha256(profile.source_path.read_bytes()).hexdigest()


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def probe_capabilities(profile: Profile, workdir: Path,
                       base_env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Run the profile for two turns and return its capability snapshot."""
    observe = profile.observe or adapters.Observe()
    workdir.mkdir(parents=True, exist_ok=True)
    probed_at = _now()
    version = cli_version(profile, base_env)

    notes: list[str] = []
    problems: list[str] = []
    models: list[Value] = []
    efforts: list[Value] = []
    tokens: dict[str, list[dict[str, Value]]] = {"turn": [], "session": []}

    def observe_turn(result: adapters.AdapterResult) -> None:
        # Read now: the session record grows with every turn, and the next
        # turn would otherwise be read in place of this one.
        n = len(models) + 1
        sources = _Sources(profile, result.stdout, result.native_session)
        models.append(_text_value(sources, observe.model, notes, f"turn {n} model"))
        efforts.append(_text_value(sources, observe.effort, notes, f"turn {n} effort"))
        for kind, where in (("turn", observe.turn_tokens),
                            ("session", observe.session_tokens)):
            if where is not None:
                tokens[kind].append(
                    _counter_values(sources, where, notes, f"turn {n} tokens.{kind}"))

    results = [adapters.run(profile, adapters.PROBE_PROMPT, workdir=workdir,
                            base_env=base_env)]
    observe_turn(results[0])
    first_session = results[0].native_session
    if profile.resume_args is not None and first_session:
        results.append(adapters.run(profile, adapters.PROBE_PROMPT, workdir=workdir,
                                    session=first_session, base_env=base_env))
        observe_turn(results[1])

    model, model_check = _compare(observe.requested_model, models, "model", problems)
    effort, effort_check = _compare(observe.requested_effort, efforts, "effort", problems)

    verified, counter_problems = verify_counters(tokens["turn"], tokens["session"])
    problems.extend(counter_problems)
    resets = _resets(tokens["session"])
    if resets:
        problems.append("per-session counters went down: " + ", ".join(resets))
    counters: dict[str, Any] = {}
    for kind, where in (("turn", observe.turn_tokens), ("session", observe.session_tokens)):
        if where is None:
            continue
        semantics, scope = _SEMANTICS[kind]
        counters[kind] = {
            "method": _method(where.source),
            "semantics": "unknown" if counter_problems else semantics,
            "semantics_verified": verified,
            "scope": scope,
            "reset_detected": kind == "session" and bool(resets),
            "turns": tokens[kind],
        }

    resumed = len(results) > 1
    same_id = resumed and results[1].native_session == first_session
    if resumed and not same_id:
        problems.append(
            f"resume reported session {results[1].native_session}, not {first_session}"
        )
    return {
        "snapshot_version": SNAPSHOT_VERSION,
        "adapter": profile.name,
        "probed_at": probed_at,
        "provenance": {
            "quorumgit_version": __version__,
            "profile_sha256": _profile_sha256(profile),
            "executable": profile.executable,
            "host": os.uname().nodename if hasattr(os, "uname") else None,
        },
        "cli_version": version,
        "model": {"requested": observe.requested_model, "observed": model,
                  "check": model_check},
        "effort": {"requested": observe.requested_effort, "observed": effort,
                   "check": effort_check},
        "session": {
            "reported": first_session is not None,
            "resumed": resumed,
            "resume_keeps_id": same_id if resumed else None,
            "record_checked": bool(profile.isolation and profile.isolation.records),
        },
        "tokens": counters,
        "answers": [r.text.strip()[:80] for r in results],
        "notes": notes,
        "problems": problems,
    }


__all__ = [
    "SNAPSHOT_VERSION",
    "cli_version",
    "probe_capabilities",
    "verify_counters",
]
