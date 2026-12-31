"""Capability probes: what an agent's CLI reports about the model it ran,
the effort it used, its sessions and its token counters.

A profile's optional ``[observe]`` section says where a CLI reports each of
these, in its output or in the session record it keeps under its isolated
home. :func:`probe_capabilities` runs the profile twice (a new session, then
a resume of it) with a trivial prompt and returns a **capability snapshot**:
one JSON-ready document, for one CLI version, with its provenance.

Rules the snapshot keeps:

* Every value is ``observed`` (with where it came from) or ``unavailable``
  (with a null value). Nothing is guessed. Wildcard counter paths matching
  multiple entries are ambiguous and unavailable even when values agree.
* Requested and observed model and effort are checked on every turn. Any
  mismatch or cross-turn change is recorded as a problem, never silently
  dropped when a later turn is unavailable.
* Token counters are labelled per turn (delta) or per session (cumulative),
  as the profile declares. The declaration is **verified** only when both
  turns prove session continuity (two explicitly reported, identical session
  IDs), no counter reset occurs, all values stay within the OmniLink M1-A
  signed 64-bit integer bound, and over the two probe turns the per-session
  counter is exactly the running total of the per-turn one. Any missing
  evidence, ambiguity, reset, or mismatch fails closed.
* Host-identifying provenance (machine hostname and full executable path) is
  redacted by default unless ``include_host_metadata=True`` is requested.

Probing invokes the agent twice, and so uses a little of its account's
allowance. It reads, never changes, the CLI's session record, reusing
:mod:`quorumgit.adapters`'s symlink-safe, bounded record validation.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import __version__, adapters
from .adapters import Counters, Observed, Profile

SNAPSHOT_VERSION = 1
VERSION_TIMEOUT_SECONDS = 30
MAX_VERSION_OUTPUT_BYTES = 16_384
# Authoritative OmniLink M1-A contract maximum (signed 64-bit integer).
MAX_TOKEN_COUNT = (1 << 63) - 1
# Matches what OmniLink's contracts accept as a CLI version.
_VERSION = re.compile(r"\d+\.\d+[0-9A-Za-z.+-]*")
_DISALLOWED_VERSION_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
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
    """Parse JSON-lines objects strictly on LF/CRLF boundaries."""
    events = []
    for raw_line in adapters._split_jsonl_lines(text):
        line = raw_line.strip(" \t\r")
        if not line.startswith("{"):
            continue
        try:
            event = adapters._loads_strict(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def _document(stdout: str) -> list[dict]:
    """Parse a single JSON object (or final JSON line) strictly."""
    try:
        document = adapters._loads_strict(stdout)
    except json.JSONDecodeError:
        lines = [line.strip(" \t\r") for line in adapters._split_jsonl_lines(stdout)
                 if line.strip(" \t\r")]
        if not lines:
            return []
        try:
            document = adapters._loads_strict(lines[-1])
        except ValueError:
            return []
    except ValueError:
        return []
    return [document] if isinstance(document, dict) else []


def _walk_present(node: Any, parts: list[str]) -> tuple[bool, list[Any]]:
    """Walk ``parts`` returning ``(key_present, matched_values_including_None)``."""
    if not parts:
        return True, [node]
    if not isinstance(node, dict):
        return False, []
    head, rest = parts[0], parts[1:]
    if head == "*":
        found_any = False
        values: list[Any] = []
        for child in node.values():
            sub_present, sub_values = _walk_present(child, rest)
            if sub_present:
                found_any = True
                values.extend(sub_values)
        return found_any, values
    if head not in node:
        return False, []
    return _walk_present(node[head], rest)


def _values(event: Mapping[str, Any], path: str) -> list[Any]:
    _, raw = _walk_present(event, path[2:].split("."))
    return [v for v in raw if v is not None]


def _matches(event: Mapping[str, Any], match: Mapping[str, Any]) -> bool:
    for key, want in match.items():
        found = _values(event, "$." + key)
        if len(found) != 1 or found[0] != want or type(found[0]) is not type(want):
            return False
    return True


class _Sources:
    """The two places a CLI reports into, read once per turn.

    For ``source = "record"``, consumes the turn's already-validated, bounded
    record bytes when supplied by :func:`adapters.run`, or falls back to
    :func:`adapters.read_validated_session_records` (reusing PR #50's
    symlink-safe, bounded, strict UTF-8 JSONL validation). When
    ``previous_records`` is given, only bytes appended since the previous turn
    are inspected so earlier-turn events cannot leak into the current turn.
    """

    def __init__(
        self,
        profile: Profile,
        stdout: str,
        session: str | None,
        *,
        validated_records: tuple[tuple[str, bytes], ...] | None = None,
        previous_records: Mapping[str, bytes] | None = None,
        notes: list[str] | None = None,
    ):
        self.profile = profile
        self.stdout = stdout
        self.session = session
        self._validated_records = validated_records
        self._previous_records = previous_records
        self._notes = notes
        self._record: list[dict] | None = None

    def _note(self, message: str) -> None:
        if self._notes is not None:
            self._notes.append(message)

    def events(self, source: str) -> list[dict]:
        if source == "stdout_json":
            return _document(self.stdout)
        if source == "stdout_jsonl":
            return _events(self.stdout)
        if self._record is None:
            self._record = []
            records = self._validated_records
            if records is None:
                iso = self.profile.isolation
                if iso is not None and self.session:
                    try:
                        records = adapters.read_validated_session_records(
                            iso, self.session
                        )
                    except adapters.InstructionLeak as exc:
                        self._note(f"session record unavailable: {exc}")
                        records = ()
                else:
                    records = ()
            for rel, data in records:
                if not rel.lower().endswith(".jsonl"):
                    self._note(
                        f"record source requires UTF-8 JSONL; skipping {Path(rel).name}"
                    )
                    continue
                if self._previous_records is not None:
                    if rel not in self._previous_records:
                        self._note(
                            f"session record path changed to {Path(rel).name}; "
                            "skipping unisolated record events"
                        )
                        continue
                    prev = self._previous_records[rel]
                    if data.startswith(prev):
                        data = data[len(prev):]
                    else:
                        self._note(
                            f"session record {Path(rel).name} was rewritten rather than "
                            "appended; skipping unisolated record events"
                        )
                        continue
                try:
                    text = data.decode("utf-8")
                except UnicodeDecodeError:
                    self._note(
                        f"session record {Path(rel).name} is not valid UTF-8; skipping"
                    )
                    continue
                self._record.extend(_events(text))
        return self._record

    def lookup(
        self,
        source: str,
        match: Mapping[str, Any],
        path: str,
        notes: list[str],
        label: str,
        *,
        reject_multiple: bool = False,
    ) -> Any:
        """The value at ``path`` in the last matching event that sets it.

        If the latest matching event explicitly sets ``path`` to ``null``,
        returns ``None`` rather than falling back to an older event.
        """
        parts = path[2:].split(".")
        for event in reversed(self.events(source)):
            if match and not _matches(event, match):
                continue
            present, raw = _walk_present(event, parts)
            if not present:
                continue
            found = [v for v in raw if v is not None]
            if not found:
                return None
            if reject_multiple and len(raw) > 1:
                notes.append(f"{label}: {path} is ambiguous ({len(raw)} matches)")
                return None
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


def _valid_token_int(value: Any) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 0 <= value <= MAX_TOKEN_COUNT
    )


def _counter_values(
    sources: _Sources,
    where: Counters,
    notes: list[str],
    label: str,
    invalid: list[str] | None = None,
) -> dict[str, Value]:
    out: dict[str, Value] = {}
    for name in adapters.TOKEN_FIELDS:
        path = where.fields.get(name)
        notes_before = len(notes)
        value = (
            sources.lookup(
                where.source,
                where.match,
                path,
                notes,
                f"{label}.{name}",
                reject_multiple=True,
            )
            if path else None
        )
        if _valid_token_int(value):
            out[name] = _observed(value, _method(where.source))
        else:
            if value is not None:
                if isinstance(value, int) and not isinstance(value, bool) and value > MAX_TOKEN_COUNT:
                    msg = (
                        f"{label}.{name}: {path} exceeds maximum token count "
                        f"({MAX_TOKEN_COUNT})"
                    )
                else:
                    msg = f"{label}.{name}: {path} is not a token count"
                notes.append(msg)
                if invalid is not None:
                    invalid.append(msg)
            elif len(notes) > notes_before and invalid is not None:
                invalid.extend(notes[notes_before:])
            out[name] = _unavailable()
    return out


# ---------------------------------------------------------------- verifying


def _number(value: Value) -> int | None:
    return value["value"] if value["status"] == "observed" else None


def _resets(sessions: list[dict[str, Value]]) -> list[str]:
    found = []
    for name in adapters.TOKEN_FIELDS:
        values = [_number(s[name]) for s in sessions]
        known = [v for v in values if v is not None]
        if any(b < a for a, b in itertools.pairwise(known)):
            found.append(name)
    return found


def verify_counters(turns: list[dict[str, Value]],
                    sessions: list[dict[str, Value]]) -> tuple[bool, list[str]]:
    """Whether per-session counters are the running total of per-turn ones.

    Needs two turns of one session. Only a field observed in both sources on
    both turns, within ``0..MAX_TOKEN_COUNT``, with positive tokens on both
    turns, is evidence; at least one is required. Any field that breaks the
    rule, overflows ``MAX_TOKEN_COUNT``, or resets across turns is a problem
    and invalidates verification.
    """
    if len(turns) < 2 or len(sessions) < 2:
        return False, []
    problems: list[str] = []
    evidence = 0
    for name in adapters.TOKEN_FIELDS:
        d1, d2 = _number(turns[0][name]), _number(turns[1][name])
        c1, c2 = _number(sessions[0][name]), _number(sessions[1][name])
        observed = [v for v in (d1, d2, c1, c2) if v is not None]
        if any(not _valid_token_int(v) for v in observed):
            problems.append(f"tokens.{name}: counter value out of allowed range")
            continue
        if None in (d1, d2, c1, c2):
            continue
        assert d1 is not None and d2 is not None and c1 is not None and c2 is not None
        if c1 + d2 > MAX_TOKEN_COUNT:
            problems.append(f"tokens.{name}: running total exceeds maximum token count")
        elif c1 != d1 or c2 != c1 + d2:
            problems.append(
                f"tokens.{name}: per-session {c1} then {c2} is not the running "
                f"total of per-turn {d1} then {d2}"
            )
        elif d1 > 0 and d2 > 0:
            evidence += 1
    resets = _resets(sessions)
    if resets:
        problems.append("per-session counters went down: " + ", ".join(resets))
    return (not problems and evidence > 0), problems


def _compare(
    requested: str | None,
    observed: list[Value],
    label: str,
    problems: list[str],
    notes: list[str] | None = None,
) -> tuple[Value, str]:
    seen = [(idx + 1, v) for idx, v in enumerate(observed) if v["status"] == "observed"]
    distinct = {v["value"] for _, v in seen}
    mismatches = (
        [(turn_no, v["value"]) for turn_no, v in seen if v["value"] != requested]
        if requested is not None
        else []
    )
    if len(distinct) > 1:
        problems.append(
            f"{label} changed between turns: "
            + ", ".join(str(v["value"]) for _, v in seen)
        )
        for turn_no, val in mismatches:
            problems.append(
                f"{label} (turn {turn_no}): requested {requested}, observed {val}"
            )
        return _unavailable(), ("mismatch" if mismatches else "unverifiable")
    if mismatches:
        if len(seen) == len(observed):
            problems.append(
                f"{label}: requested {requested}, observed {mismatches[0][1]}"
            )
            return seen[-1][1], "mismatch"
        problems.append(
            f"{label} (turn {mismatches[0][0]}): requested {requested}, "
            f"observed {mismatches[0][1]}"
        )
        if notes is not None:
            notes.append(
                f"{label}: incomplete observation across turns "
                f"({len(seen)}/{len(observed)} observed)"
            )
        return _unavailable(), "mismatch"
    if requested is None:
        if seen and len(seen) < len(observed) and notes is not None:
            notes.append(
                f"{label}: incomplete observation across turns "
                f"({len(seen)}/{len(observed)} observed)"
            )
        last = observed[-1] if observed else _unavailable()
        return last, "not_requested"
    if not seen or len(seen) < len(observed):
        if seen and notes is not None:
            notes.append(
                f"{label}: incomplete observation across turns "
                f"({len(seen)}/{len(observed)} observed)"
            )
        return _unavailable(), "unverifiable"
    return seen[-1][1], "match"


# ------------------------------------------------------------------ probing


def _read_bounded_stream(
    stream: Any,
    limit: int,
    out: list[bytes],
    overflow: list[bool],
) -> None:
    """Read at most ``limit + 1`` bytes from ``stream``, then close it to prevent blocking."""
    chunks: list[bytes] = []
    total = 0
    try:
        while True:
            chunk = stream.read(4096)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                overflow[0] = True
                break
            chunks.append(chunk)
    except OSError:
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass
    out.append(b"".join(chunks))


def cli_version(
    profile: Profile,
    base_env: Mapping[str, str] | None = None,
    *,
    cwd: Path | None = None,
    notes: list[str] | None = None,
    timeout: float = VERSION_TIMEOUT_SECONDS,
) -> Value:
    """The CLI's own report of its version, from ``observe.version_command``.

    Runs directly (without a shell) in a controlled working directory with
    ``build_env(profile, base_env)`` and its own process group, which is
    terminated on timeout or interruption via :func:`adapters.kill_group`.
    Output is bounded, strictly UTF-8, and checked on the first non-empty
    line of stdout (falling back to stderr only if stdout is empty).
    """
    command = profile.observe.version_command if profile.observe else ()
    if not command:
        return _unavailable()

    def _note(msg: str) -> None:
        if notes is not None:
            notes.append(msg)

    temp_cwd: str | None = None
    run_cwd = cwd
    if run_cwd is None:
        temp_cwd = tempfile.mkdtemp(prefix="quorumgit-ver-")
        run_cwd = Path(temp_cwd)
    try:
        try:
            proc: subprocess.Popen[bytes] = subprocess.Popen(
                list(command),
                cwd=run_cwd,
                env=adapters.build_env(profile, base_env),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=adapters._POSIX,
                creationflags=adapters._CREATIONFLAGS,
            )
        except OSError as exc:
            _note(f"cli_version: cannot start version_command ({type(exc).__name__})")
            return _unavailable()

        stdout_chunks: list[bytes] = []
        stderr_chunks: list[bytes] = []
        stdout_over = [False]
        stderr_over = [False]
        t_out = threading.Thread(
            target=_read_bounded_stream,
            args=(proc.stdout, MAX_VERSION_OUTPUT_BYTES, stdout_chunks, stdout_over),
            daemon=True,
        )
        t_err = threading.Thread(
            target=_read_bounded_stream,
            args=(proc.stderr, MAX_VERSION_OUTPUT_BYTES, stderr_chunks, stderr_over),
            daemon=True,
        )
        t_out.start()
        t_err.start()
        deadline = time.monotonic() + timeout
        try:
            # Where the platform allows, the process is left uncollected while
            # its output and its process group are checked: only an unreaped
            # process pins the group number kill_group signals.
            exited = adapters.wait_unreaped(proc, max(0.0, deadline - time.monotonic()))
            if not exited:
                adapters.kill_group(proc)
                t_out.join(timeout=2)
                t_err.join(timeout=2)
                _note(f"cli_version: version_command timed out after {timeout}s")
                return _unavailable()
            t_out.join(timeout=max(0.0, deadline - time.monotonic()))
            t_err.join(timeout=max(0.0, deadline - time.monotonic()))
        except BaseException:
            adapters.kill_group(proc)
            t_out.join(timeout=2)
            t_err.join(timeout=2)
            raise
        if t_out.is_alive() or t_err.is_alive():
            contained = adapters.kill_group(proc)
            proc.wait()
            t_out.join(timeout=0.2)
            t_err.join(timeout=0.2)
            _note(
                f"cli_version: version_command timed out after {timeout}s "
                "(stream held open by descendant"
                + ("" if contained else "; the descendant was not stopped") + ")"
            )
            return _unavailable()
        if sys.platform != "win32" and proc.returncode is None:
            # Still uncollected, so the group number is still this process's.
            try:
                os.killpg(proc.pid, 0)
            except (ProcessLookupError, PermissionError):
                pass
            else:
                adapters.kill_group(proc)
        returncode = proc.wait()
    finally:
        if temp_cwd is not None:
            import shutil
            shutil.rmtree(temp_cwd, ignore_errors=True)

    if stdout_over[0] or stderr_over[0]:
        _note(
            f"cli_version: version_command output exceeded {MAX_VERSION_OUTPUT_BYTES} bytes"
        )
        return _unavailable()
    if returncode != 0:
        _note(f"cli_version: version_command exited {returncode}")
        return _unavailable()

    raw_out = stdout_chunks[0] if stdout_chunks else b""
    raw_err = stderr_chunks[0] if stderr_chunks else b""
    try:
        text_out = raw_out.decode("utf-8")
        text_err = raw_err.decode("utf-8")
    except UnicodeDecodeError:
        _note("cli_version: version_command produced non-UTF-8 output")
        return _unavailable()
    if (_DISALLOWED_VERSION_CTRL.search(text_out)
            or _DISALLOWED_VERSION_CTRL.search(text_err)):
        _note("cli_version: version_command output contained control characters")
        return _unavailable()

    out_lines = [line.strip() for line in adapters._split_jsonl_lines(text_out) if line.strip()]
    err_lines = [line.strip() for line in adapters._split_jsonl_lines(text_err) if line.strip()]
    candidate = out_lines[0] if out_lines else (err_lines[0] if err_lines else "")
    if not candidate:
        return _unavailable()
    found = _VERSION.search(candidate)
    if not found or len(found.group(0)) > 64:
        return _unavailable()
    return _observed(found.group(0), "cli_report")


def _profile_sha256(profile: Profile) -> str | None:
    if profile.source_path is None or not profile.source_path.is_file():
        return None
    return hashlib.sha256(profile.source_path.read_bytes()).hexdigest()


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def probe_capabilities(
    profile: Profile,
    workdir: Path,
    base_env: Mapping[str, str] | None = None,
    *,
    include_host_metadata: bool = False,
) -> dict[str, Any]:
    """Run the profile for two turns and return its capability snapshot."""
    observe = profile.observe or adapters.Observe()
    workdir.mkdir(parents=True, exist_ok=True)
    probed_at = _now()

    notes: list[str] = []
    problems: list[str] = []
    version = cli_version(profile, base_env, cwd=workdir, notes=notes)

    models: list[Value] = []
    efforts: list[Value] = []
    tokens: dict[str, list[dict[str, Value]]] = {"turn": [], "session": []}
    invalid_counters: list[str] = []
    seen_records: dict[str, bytes] = {}

    def observe_turn(result: adapters.AdapterResult) -> None:
        # Read now: the session record grows with every turn, and only the
        # newly appended bytes belong to the current turn.
        n = len(models) + 1
        validated = result.validated_records if result.validated_records else None
        prev_snapshot = dict(seen_records) if n > 1 else None
        sources = _Sources(
            profile,
            result.stdout,
            result.reported_session,
            validated_records=validated,
            previous_records=prev_snapshot,
            notes=notes,
        )
        models.append(_text_value(sources, observe.model, notes, f"turn {n} model"))
        efforts.append(_text_value(sources, observe.effort, notes, f"turn {n} effort"))
        for kind, where in (("turn", observe.turn_tokens),
                            ("session", observe.session_tokens)):
            if where is not None:
                tokens[kind].append(
                    _counter_values(
                        sources,
                        where,
                        notes,
                        f"turn {n} tokens.{kind}",
                        invalid=invalid_counters,
                    )
                )
        if result.validated_records:
            for rel, data in result.validated_records:
                seen_records[rel] = data

    results = [adapters.run(profile, adapters.PROBE_PROMPT, workdir=workdir,
                            base_env=base_env)]
    observe_turn(results[0])
    first_reported = results[0].reported_session
    if profile.resume_args is not None and first_reported:
        results.append(adapters.run(profile, adapters.PROBE_PROMPT, workdir=workdir,
                                    session=first_reported, base_env=base_env))
        observe_turn(results[1])

    model, model_check = _compare(
        observe.requested_model, models, "model", problems, notes
    )
    effort, effort_check = _compare(
        observe.requested_effort, efforts, "effort", problems, notes
    )

    resumed = len(results) > 1
    second_reported = results[1].reported_session if resumed else None
    same_id = resumed and bool(first_reported) and second_reported == first_reported
    if resumed and second_reported is None:
        problems.append(
            f"resume did not report a session id (expected {first_reported})"
        )
    elif resumed and not same_id:
        problems.append(
            f"resume reported session {second_reported}, not {first_reported}"
        )

    verified, counter_problems = verify_counters(tokens["turn"], tokens["session"])
    problems.extend(counter_problems)
    resets = _resets(tokens["session"])
    if resets and not any("per-session counters went down" in p for p in counter_problems):
        problems.append("per-session counters went down: " + ", ".join(resets))
    if invalid_counters:
        problems.extend(invalid_counters)
    if not same_id or resets or invalid_counters:
        verified = False
    semantics_broken = bool(counter_problems) or bool(resets) or bool(invalid_counters)
    counters: dict[str, Any] = {}
    for kind, where in (("turn", observe.turn_tokens), ("session", observe.session_tokens)):
        if where is None:
            continue
        semantics, scope = _SEMANTICS[kind]
        counters[kind] = {
            "method": _method(where.source),
            "semantics": "unknown" if semantics_broken else semantics,
            "semantics_verified": verified,
            "scope": scope,
            "input_includes_cache_read": where.input_includes_cache_read,
            "reset_detected": kind == "session" and bool(resets),
            "turns": tokens[kind],
        }

    return {
        "snapshot_version": SNAPSHOT_VERSION,
        "adapter": profile.name,
        "probed_at": probed_at,
        "provenance": {
            "quorumgit_version": __version__,
            "profile_sha256": _profile_sha256(profile),
            "executable": (
                profile.executable
                if include_host_metadata
                else Path(profile.executable).name
            ),
            "host": (platform.node() or None) if include_host_metadata else None,
            "host_metadata_redacted": not include_host_metadata,
        },
        "cli_version": version,
        "model": {"requested": observe.requested_model, "observed": model,
                  "check": model_check},
        "effort": {"requested": observe.requested_effort, "observed": effort,
                   "check": effort_check},
        "session": {
            "reported": first_reported is not None,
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
    "MAX_TOKEN_COUNT",
    "MAX_VERSION_OUTPUT_BYTES",
    "SNAPSHOT_VERSION",
    "cli_version",
    "probe_capabilities",
    "verify_counters",
]
