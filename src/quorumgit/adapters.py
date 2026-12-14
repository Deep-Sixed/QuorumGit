"""Generic CLI adapter: invoke an agent's command-line program from a profile.

QuorumGit contains no agent-specific logic. Everything that differs between
agent CLIs — the executable, its arguments for a new or resumed session, the
environment, and where the reply and the session id appear in its output — is
declared in an **adapter profile**, a TOML file in an operator-controlled
directory (``$QUORUMGIT_DATA_DIR/adapters/<name>.toml``). When a CLI changes
its flags or output format, the fix is a profile edit, not a release.

Profiles are trusted operator configuration. A room seat names a profile and
nothing more, so an agent cannot change its own command, sandbox flags,
environment, or credentials. On POSIX systems a profile (or its directory)
that other users can write to is refused.

This module owns process launch, the timeout, and cleanup; a profile cannot
change those. The child runs in its own process group (POSIX) or process
group (Windows), and a timeout kills the whole group and waits for it, so no
descendant of a timed-out invocation is left running.

Profile format::

    executable = "/absolute/path/to/cli"
    new_session_args = ["--flag", "{workdir}"]
    resume_args = ["--resume", "{session}"]      # optional: no resume without it
    timeout_seconds = 600                        # mandatory

    [env]
    unset = ["SOME_API_KEY"]                     # removed from the inherited environment
    set = { SOME_HOME = "/operator/managed/dir" }

    [result]                                     # where the authoritative reply is
    source = "stdout_json"                       # stdout_json | stdout_jsonl | out_file
    path = "$.result"                            # JSON path (not for out_file)
    match = { type = "final" }                   # stdout_jsonl: last event with these fields
    error_path = "$.is_error"                    # optional: truthy means the run failed

    [session]                                    # where the resumable session id is
    source = "stdout_json"                       # stdout_json | stdout_jsonl | none
    path = "$.session_id"
    match = { type = "started" }                 # stdout_jsonl: first event with these fields

    [session_lost]
    stderr_contains = ["no session found"]       # optional: resume target is gone

    [isolation]                                  # optional: instruction isolation
    home = "/operator/managed/dir"               # the CLI's own home; must be an env.set value
    forbid = ["INSTRUCTIONS.md"]                 # file names the CLI loads instructions from
    ignore = ["skills/.system"]                  # optional: subtrees of home not scanned
    records = ["sessions/*/*-{session}.jsonl"]   # optional: the session record, under home
    record_forbid = ["<user_instructions>"]      # what must never appear in that record

    [observe]                                    # optional: see capabilities.py
    version_command = ["/abs/cli", "--version"]
    requested_model = "model-name"               # optional: what the args ask for
    requested_effort = "medium"                  # optional
    [observe.model]                              # also [observe.effort]
    source = "record"                            # stdout_json | stdout_jsonl | record
    path = "$.payload.model"                     # "*" matches any one key
    match = { type = "context", "payload.kind" = "x" }   # event streams only
    [observe.tokens.turn]                        # counts for this turn only
    source = "stdout_json"                       # also [observe.tokens.session]:
    input = "$.usage.input"                      # running totals for the session
    output = "$.usage.output"                    # cache_read, cache_write too

Argument placeholders: ``{workdir}``, ``{session}`` (``resume_args`` only),
and ``{out_file}`` (required somewhere in the arguments when
``result.source = "out_file"``). Any other ``{...}`` is an error. Arguments
are passed as a list, never through a shell; the prompt goes to stdin.

Instruction isolation: a room carries its own instructions, so an agent must
not also load instruction files from the host (a global ``AGENTS.md``, rules
in its configuration home). Most CLIs read those from a home directory, which
a profile moves with ``env.set``. ``[isolation]`` names that directory and
QuorumGit then checks it on every turn, failing closed:

* before the program starts, the home and the room's working directory must
  hold no file or directory named in ``forbid`` (outside ``ignore``), the
  names that CLI reads instructions from;
* after it finishes, the session record the CLI wrote under the home
  (``records``, with ``{session}``) must exist and contain none of
  ``record_forbid``, the markers that CLI uses when it injects host
  instructions. Otherwise the reply is discarded and the turn fails.

These checks find known instruction sources by name and marker; they are
requalified per CLI version. They do not confine tools.

``[observe]`` never affects a turn: it is read only by capability probes
(``quorumgit adapter capabilities``, :mod:`quorumgit.capabilities`).
"""

from __future__ import annotations

import glob
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import Config

PROFILE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_PLACEHOLDER = re.compile(r"\{([^{}]*)\}")
_JSON_PATH = re.compile(r"^\$(\.[A-Za-z_][A-Za-z0-9_]*)+$")
_KNOWN_PLACEHOLDERS = {"workdir", "session", "out_file"}
_SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

RESULT_SOURCES = ("stdout_json", "stdout_jsonl", "out_file")
SESSION_SOURCES = ("stdout_json", "stdout_jsonl", "none")
MAX_TIMEOUT_SECONDS = 24 * 60 * 60
KILL_GRACE_SECONDS = 5.0


class AdapterError(RuntimeError):
    pass


class ProfileError(AdapterError):
    """A profile is missing, malformed, or not safely operator-controlled."""


class InvocationFailed(AdapterError):
    """The program exited non-zero, reported an error, or produced no reply."""


class InstructionLeak(InvocationFailed):
    """Host instruction files were present, or the agent's session loaded them."""


class AdapterTimeout(AdapterError):
    """The program exceeded its timeout; its whole process group was killed."""


class SessionLost(AdapterError):
    """A resume was requested but the agent's native session no longer exists."""


@dataclass(frozen=True)
class Extraction:
    source: str
    path: str | None = None
    match: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Isolation:
    home: Path
    forbid: tuple[str, ...]
    ignore: tuple[str, ...] = ()
    records: tuple[str, ...] = ()
    record_forbid: tuple[str, ...] = ()


@dataclass(frozen=True)
class Observed:
    """Where one reported value is: in the output, or in the session record."""
    source: str
    path: str
    match: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Counters:
    """Where one set of token counters is, and what the profile says they count."""
    source: str
    fields: Mapping[str, str]
    match: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Observe:
    version_command: tuple[str, ...] = ()
    requested_model: str | None = None
    requested_effort: str | None = None
    model: Observed | None = None
    effort: Observed | None = None
    turn_tokens: Counters | None = None
    session_tokens: Counters | None = None


@dataclass(frozen=True)
class Profile:
    name: str
    executable: str
    new_session_args: tuple[str, ...]
    resume_args: tuple[str, ...] | None
    timeout_seconds: int
    env_unset: tuple[str, ...]
    env_set: Mapping[str, str]
    result: Extraction
    error_path: str | None
    session: Extraction
    session_lost_markers: tuple[str, ...]
    source_path: Path | None = None
    isolation: Isolation | None = None
    observe: Observe | None = None


@dataclass(frozen=True)
class AdapterResult:
    text: str
    native_session: str | None
    returncode: int
    seconds: float
    stdout: str = field(default="", repr=False, compare=False)


# ------------------------------------------------------------------ loading


def profiles_dir(cfg: Config) -> Path:
    return cfg.data_dir / "adapters"


def _check_operator_controlled(path: Path) -> None:
    """Refuse a profile that someone other than its owner could have edited."""
    if os.name != "posix":
        return
    for target in (path, path.parent):
        info = target.stat()
        if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise ProfileError(
                f"{target} is writable by other users; adapter profiles are "
                "trusted configuration (chmod go-w)."
            )
        getuid = getattr(os, "getuid", None)
        if getuid is not None and info.st_uid != getuid():
            raise ProfileError(
                f"{target} is not owned by the user running quorumgit."
            )


def load_profile(cfg: Config, name: str) -> Profile:
    if not PROFILE_NAME.match(name):
        raise ProfileError(
            f"Invalid profile name {name!r}: letters, digits, '.', '_', '-'."
        )
    path = profiles_dir(cfg) / f"{name}.toml"
    if not path.is_file():
        raise ProfileError(f"Adapter profile not found: {path}")
    _check_operator_controlled(path)
    return parse_profile(name, path.read_text(encoding="utf-8"), source_path=path)


def list_profiles(cfg: Config) -> list[str]:
    directory = profiles_dir(cfg)
    if not directory.is_dir():
        return []
    return sorted(p.stem for p in directory.glob("*.toml") if PROFILE_NAME.match(p.stem))


def _string_list(value: Any, key: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ProfileError(f"{key} must be a list of strings.")
    return tuple(value)


def _placeholders(args: tuple[str, ...]) -> set[str]:
    return {m for arg in args for m in _PLACEHOLDER.findall(arg)}


def _json_path(value: Any, key: str) -> str:
    if not isinstance(value, str) or not _JSON_PATH.match(value):
        raise ProfileError(f"{key} must be a JSON path like \"$.field.sub\".")
    return value


def _extraction(table: Any, key: str, sources: tuple[str, ...]) -> Extraction:
    if not isinstance(table, dict):
        raise ProfileError(f"[{key}] table is required.")
    unknown = set(table) - {"source", "path", "match", "error_path"}
    if unknown:
        raise ProfileError(f"[{key}] has unknown keys: {sorted(unknown)}")
    source = table.get("source")
    if source not in sources:
        raise ProfileError(f"{key}.source must be one of {', '.join(sources)}.")
    if source in ("out_file", "none"):
        if "path" in table or "match" in table:
            raise ProfileError(f"{key}.source = {source!r} takes no path or match.")
        return Extraction(source=source)
    path = _json_path(table.get("path"), f"{key}.path")
    match = table.get("match", {})
    if not isinstance(match, dict):
        raise ProfileError(f"{key}.match must be a table.")
    if match and source != "stdout_jsonl":
        raise ProfileError(f"{key}.match applies only to stdout_jsonl.")
    return Extraction(source=source, path=path, match=dict(match))


def parse_profile(name: str, text: str, *, source_path: Path | None = None) -> Profile:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ProfileError(f"Profile {name}: invalid TOML: {exc}") from exc
    allowed = {"executable", "new_session_args", "resume_args", "timeout_seconds",
               "prompt", "env", "result", "session", "session_lost", "isolation",
               "observe"}
    unknown = set(data) - allowed
    if unknown:
        raise ProfileError(f"Profile {name}: unknown keys {sorted(unknown)}")

    executable = data.get("executable")
    if not isinstance(executable, str) or not os.path.isabs(executable):
        raise ProfileError(
            f"Profile {name}: executable must be an absolute path (no PATH lookup)."
        )
    if data.get("prompt", "stdin") != "stdin":
        raise ProfileError(f"Profile {name}: prompt must be \"stdin\".")

    new_args = _string_list(data.get("new_session_args"), "new_session_args")
    resume_args = (
        _string_list(data["resume_args"], "resume_args")
        if "resume_args" in data else None
    )

    timeout = data.get("timeout_seconds")
    if (not isinstance(timeout, int) or isinstance(timeout, bool)
            or not 1 <= timeout <= MAX_TIMEOUT_SECONDS):
        raise ProfileError(
            f"Profile {name}: timeout_seconds is mandatory, 1..{MAX_TIMEOUT_SECONDS}."
        )

    env = data.get("env", {})
    if not isinstance(env, dict) or set(env) - {"unset", "set"}:
        raise ProfileError(f"Profile {name}: [env] takes only 'unset' and 'set'.")
    env_unset = _string_list(env.get("unset", []), "env.unset")
    env_set = env.get("set", {})
    if not isinstance(env_set, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in env_set.items()
    ):
        raise ProfileError(f"Profile {name}: env.set must map names to strings.")

    result_table = data.get("result")
    result = _extraction(result_table, "result", RESULT_SOURCES)
    error_path = None
    if isinstance(result_table, dict) and "error_path" in result_table:
        if result.source == "out_file":
            raise ProfileError(f"Profile {name}: result.error_path needs JSON output.")
        error_path = _json_path(result_table["error_path"], "result.error_path")
    session_table = data.get("session", {"source": "none"})
    if isinstance(session_table, dict) and "error_path" in session_table:
        raise ProfileError(f"Profile {name}: [session] takes no error_path.")
    session = _extraction(session_table, "session", SESSION_SOURCES)

    lost = data.get("session_lost", {})
    if not isinstance(lost, dict) or set(lost) - {"stderr_contains"}:
        raise ProfileError(f"Profile {name}: [session_lost] takes only stderr_contains.")
    markers = _string_list(lost.get("stderr_contains", []), "session_lost.stderr_contains")

    for label, args, allowed_names in (
        ("new_session_args", new_args, {"workdir", "out_file"}),
        ("resume_args", resume_args or (), _KNOWN_PLACEHOLDERS),
    ):
        used = _placeholders(args)
        bad = used - allowed_names
        if bad:
            raise ProfileError(
                f"Profile {name}: {label} uses unknown placeholders {sorted(bad)}."
            )
    if resume_args is not None and "session" not in _placeholders(resume_args):
        raise ProfileError(f"Profile {name}: resume_args must include {{session}}.")
    if resume_args is not None and session.source == "none":
        raise ProfileError(f"Profile {name}: resume_args needs a [session] source.")
    if result.source == "out_file":
        for label, args in (("new_session_args", new_args),
                            ("resume_args", resume_args)):
            if args is not None and "out_file" not in _placeholders(args):
                raise ProfileError(
                    f"Profile {name}: result.source = \"out_file\" needs "
                    f"{{out_file}} in {label}."
                )

    isolation = (
        _isolation(name, data["isolation"], env_set, session)
        if "isolation" in data else None
    )
    observe = (
        _observe(name, data["observe"], isolation)
        if "observe" in data else None
    )

    return Profile(
        name=name,
        executable=executable,
        new_session_args=new_args,
        resume_args=resume_args,
        timeout_seconds=timeout,
        env_unset=env_unset,
        env_set=dict(env_set),
        result=result,
        error_path=error_path,
        session=session,
        session_lost_markers=markers,
        source_path=source_path,
        isolation=isolation,
        observe=observe,
    )


def _relative(value: str, key: str) -> str:
    parts = Path(value).parts
    if not value or os.path.isabs(value) or ".." in parts or "\\" in value:
        raise ProfileError(f"{key} entries must be relative paths without '..'.")
    return value


def _isolation(name: str, table: Any, env_set: Mapping[str, str],
               session: Extraction) -> Isolation:
    if not isinstance(table, dict):
        raise ProfileError(f"Profile {name}: [isolation] must be a table.")
    unknown = set(table) - {"home", "forbid", "ignore", "records", "record_forbid"}
    if unknown:
        raise ProfileError(f"Profile {name}: [isolation] has unknown keys {sorted(unknown)}")
    home = table.get("home")
    if not isinstance(home, str) or not os.path.isabs(home):
        raise ProfileError(f"Profile {name}: isolation.home must be an absolute path.")
    if home not in env_set.values():
        raise ProfileError(
            f"Profile {name}: isolation.home must be the directory the CLI is "
            "pointed at, so it must also be a value in env.set."
        )
    forbid = _string_list(table.get("forbid"), "isolation.forbid")
    if not forbid or any(not f or "/" in f or "\\" in f for f in forbid):
        raise ProfileError(
            f"Profile {name}: isolation.forbid must list the plain file names the "
            "CLI reads instructions from."
        )
    ignore = tuple(_relative(v, "isolation.ignore")
                   for v in _string_list(table.get("ignore", []), "isolation.ignore"))
    records = tuple(_relative(v, "isolation.records")
                    for v in _string_list(table.get("records", []), "isolation.records"))
    for pattern in records:
        used = set(_PLACEHOLDER.findall(pattern))
        if used != {"session"}:
            raise ProfileError(
                f"Profile {name}: isolation.records entries need {{session}} and "
                "no other placeholder."
            )
    record_forbid = _string_list(table.get("record_forbid", []), "isolation.record_forbid")
    if any(not m for m in record_forbid):
        raise ProfileError(f"Profile {name}: isolation.record_forbid has an empty marker.")
    if bool(records) != bool(record_forbid):
        raise ProfileError(
            f"Profile {name}: isolation.records and isolation.record_forbid go together."
        )
    if records and session.source == "none":
        raise ProfileError(f"Profile {name}: isolation.records needs a [session] source.")
    return Isolation(home=Path(home), forbid=forbid, ignore=ignore,
                     records=records, record_forbid=record_forbid)


OBSERVE_SOURCES = ("stdout_json", "stdout_jsonl", "record")
TOKEN_FIELDS = ("input", "output", "cache_read", "cache_write")
# Like a result path, plus "*" for one level of keys a CLI names after
# something variable (a model, say). Every match must agree.
_OBSERVE_PATH = re.compile(r"^\$(\.([A-Za-z_][A-Za-z0-9_-]*|\*))+$")
_MATCH_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")


def _observe_path(value: Any, key: str) -> str:
    if not isinstance(value, str) or not _OBSERVE_PATH.match(value):
        raise ProfileError(f"{key} must be a path like $.a.b or $.a.*.b")
    return value


def _observe_source(name: str, table: Mapping[str, Any], key: str,
                    isolation: Isolation | None) -> tuple[str, dict[str, Any]]:
    source = table.get("source")
    if source not in OBSERVE_SOURCES:
        raise ProfileError(f"Profile {name}: {key}.source must be one of {OBSERVE_SOURCES}.")
    if source == "record" and (isolation is None or not isolation.records):
        raise ProfileError(
            f"Profile {name}: {key}.source = \"record\" needs isolation.records."
        )
    match = table.get("match", {})
    if not isinstance(match, dict) or not all(
        isinstance(k, str) and _MATCH_KEY.match(k)
        and isinstance(v, (str, int, bool)) for k, v in match.items()
    ):
        raise ProfileError(
            f"Profile {name}: {key}.match must map field paths (a.b) to plain values."
        )
    if match and source == "stdout_json":
        raise ProfileError(f"Profile {name}: {key}.match is for event streams only.")
    return source, dict(match)


def _observed(name: str, table: Any, key: str, isolation: Isolation | None) -> Observed:
    if not isinstance(table, dict) or set(table) - {"source", "path", "match"}:
        raise ProfileError(f"Profile {name}: {key} takes source, path and match.")
    source, match = _observe_source(name, table, key, isolation)
    return Observed(source=source, path=_observe_path(table.get("path"), f"{key}.path"),
                    match=match)


def _counters(name: str, table: Any, key: str, isolation: Isolation | None) -> Counters:
    if not isinstance(table, dict) or set(table) - {"source", "match", *TOKEN_FIELDS}:
        raise ProfileError(
            f"Profile {name}: {key} takes source, match and {', '.join(TOKEN_FIELDS)}."
        )
    source, match = _observe_source(name, table, key, isolation)
    fields = {f: _observe_path(table[f], f"{key}.{f}") for f in TOKEN_FIELDS if f in table}
    if not fields:
        raise ProfileError(f"Profile {name}: {key} names no counter.")
    return Counters(source=source, fields=fields, match=match)


def _observe(name: str, table: Any, isolation: Isolation | None) -> Observe:
    if not isinstance(table, dict):
        raise ProfileError(f"Profile {name}: [observe] must be a table.")
    unknown = set(table) - {"version_command", "requested_model", "requested_effort",
                            "model", "effort", "tokens"}
    if unknown:
        raise ProfileError(f"Profile {name}: [observe] has unknown keys {sorted(unknown)}")
    version = _string_list(table.get("version_command", []), "observe.version_command")
    if version and not os.path.isabs(version[0]):
        raise ProfileError(
            f"Profile {name}: observe.version_command must start with an absolute path."
        )
    requested = {}
    for key in ("requested_model", "requested_effort"):
        value = table.get(key)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ProfileError(f"Profile {name}: observe.{key} must be a non-empty string.")
        requested[key] = value
    tokens = table.get("tokens", {})
    if not isinstance(tokens, dict) or set(tokens) - {"turn", "session"}:
        raise ProfileError(f"Profile {name}: [observe.tokens] takes only turn and session.")
    return Observe(
        version_command=version,
        requested_model=requested["requested_model"],
        requested_effort=requested["requested_effort"],
        model=(_observed(name, table["model"], "observe.model", isolation)
               if "model" in table else None),
        effort=(_observed(name, table["effort"], "observe.effort", isolation)
                if "effort" in table else None),
        turn_tokens=(_counters(name, tokens["turn"], "observe.tokens.turn", isolation)
                     if "turn" in tokens else None),
        session_tokens=(_counters(name, tokens["session"], "observe.tokens.session",
                                  isolation)
                        if "session" in tokens else None),
    )


# ---------------------------------------------------------------- isolation


def _forbidden_entries(root: Path, forbid: tuple[str, ...],
                       ignore: tuple[str, ...]) -> list[str]:
    """Relative paths under root named in forbid, never following links."""
    found = []
    skip = {Path(i) for i in ignore}
    for current, dirs, files in os.walk(root, followlinks=False):
        rel = Path(current).relative_to(root)
        dirs[:] = sorted(d for d in dirs if rel / d not in skip)
        for entry in (*dirs, *files):
            if entry in forbid:
                found.append(str(rel / entry))
    return sorted(found)


def isolation_problems(iso: Isolation, workdir: Path | None = None) -> list[str]:
    """What would make a turn under this isolation fail before it starts."""
    if not iso.home.is_dir():
        return [f"isolation home does not exist: {iso.home}"]
    problems = []
    if os.name == "posix" and iso.home.stat().st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        problems.append(f"isolation home is writable by other users: {iso.home}")
    for rel in _forbidden_entries(iso.home, iso.forbid, iso.ignore):
        problems.append(f"instruction file in isolation home: {rel}")
    if workdir is not None and workdir.is_dir():
        for rel in _forbidden_entries(workdir, iso.forbid, ()):
            problems.append(f"instruction file in working directory: {rel}")
    return problems


def session_record_paths(iso: Isolation, session: str) -> list[Path]:
    """The files the CLI keeps this session's record in, under its home."""
    if not _SESSION_ID.match(session):
        return []
    paths: set[Path] = set()
    for pattern in iso.records:
        resolved = pattern.replace("{session}", glob.escape(session))
        paths.update(Path(p) for p in glob.glob(str(iso.home / resolved)))
    return sorted(paths)


def verify_session_record(iso: Isolation, session: str | None) -> None:
    """The CLI's own record of this session must show no injected instructions."""
    if not iso.records:
        return
    if session is None or not _SESSION_ID.match(session):
        raise InstructionLeak("isolation: no usable session id to check the record")
    paths = session_record_paths(iso, session)
    if not paths:
        raise InstructionLeak(f"isolation: no session record found for {session}")
    for path in paths:
        data = path.read_bytes()
        hits = [m for m in iso.record_forbid if m.encode("utf-8") in data]
        if hits:
            raise InstructionLeak(
                f"isolation: session {session} loaded host instructions "
                f"(markers {hits} in {path.name}); reply discarded"
            )


# --------------------------------------------------------------- invocation


def _substitute(args: tuple[str, ...], values: Mapping[str, str]) -> list[str]:
    def one(arg: str) -> str:
        return _PLACEHOLDER.sub(lambda m: values[m.group(1)], arg)

    return [one(arg) for arg in args]


def build_argv(
    profile: Profile, *, workdir: Path, session: str | None, out_file: Path | None
) -> list[str]:
    if session is not None and profile.resume_args is None:
        raise ProfileError(f"Profile {profile.name} cannot resume a session.")
    args = profile.resume_args if session is not None else profile.new_session_args
    assert args is not None
    values = {"workdir": str(workdir)}
    if session is not None:
        values["session"] = session
    if out_file is not None:
        values["out_file"] = str(out_file)
    return [profile.executable, *_substitute(args, values)]


def build_env(profile: Profile, base: Mapping[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if base is None else base)
    for name in profile.env_unset:
        env.pop(name, None)
    env.update(profile.env_set)
    return env


def _resolve(document: Any, path: str) -> Any:
    node = document
    for part in path[2:].split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def _json_document(stdout: str) -> Any:
    try:
        return json.loads(stdout)
    except ValueError:
        lines = [line for line in stdout.splitlines() if line.strip()]
        if not lines:
            return None
        try:
            return json.loads(lines[-1])
        except ValueError:
            return None


def _jsonl_events(stdout: str) -> list[dict]:
    events = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue  # tolerate interleaved non-JSON lines
        if isinstance(event, dict):
            events.append(event)
    return events


def _matching(events: list[dict], match: Mapping[str, Any]) -> list[dict]:
    return [e for e in events if all(e.get(k) == v for k, v in match.items())]


def _extract(extraction: Extraction, stdout: str, *, last: bool) -> Any:
    assert extraction.path is not None
    if extraction.source == "stdout_json":
        return _resolve(_json_document(stdout), extraction.path)
    events = _matching(_jsonl_events(stdout), extraction.match)
    ordered = reversed(events) if last else iter(events)
    for event in ordered:
        value = _resolve(event, extraction.path)
        if value is not None:
            return value
    return None


def _reported_error(profile: Profile, stdout: str) -> bool:
    """Whether the program flagged its own result as an error (``error_path``).

    For JSON-lines output the flag is read from the event the reply is taken
    from (the last matching event with a result), so an error reported there
    is never accepted as the reply.
    """
    if not profile.error_path:
        return False
    if profile.result.source == "stdout_json":
        return bool(_resolve(_json_document(stdout), profile.error_path))
    if profile.result.source != "stdout_jsonl":
        return False
    assert profile.result.path is not None
    events = _matching(_jsonl_events(stdout), profile.result.match)
    with_result = [e for e in events if _resolve(e, profile.result.path) is not None]
    chosen = with_result or events
    return bool(chosen and _resolve(chosen[-1], profile.error_path))


def parse_output(
    profile: Profile, stdout: str, *, out_file_text: str | None
) -> tuple[str, str | None]:
    """The reply text and session id, from the fields the profile declares only."""
    if _reported_error(profile, stdout):
        detail = _extract(profile.result, stdout, last=True)
        raise InvocationFailed(
            f"{profile.name} reported an error: {str(detail)[:500]}"
        )
    if profile.result.source == "out_file":
        text = out_file_text
    else:
        value = _extract(profile.result, stdout, last=True)
        text = value if isinstance(value, str) else None
    if text is None or not text.strip():
        raise InvocationFailed(f"{profile.name} produced no reply.")
    session = None
    if profile.session.source != "none":
        value = _extract(profile.session, stdout, last=False)
        session = str(value) if value is not None else None
    return text, session


_POSIX = os.name == "posix"
# Windows: a new process group so taskkill /T can reach every descendant.
_CREATIONFLAGS = 0 if _POSIX else getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)


def kill_group(proc: subprocess.Popen) -> None:
    """Terminate the process and every descendant, then reap it."""
    # sys.platform (not os.name) so type checkers narrow per platform.
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            capture_output=True, check=False,
        )
    else:
        # The group is one this process created (start_new_session), so EPERM
        # cannot mean "someone else's": macOS returns it, instead of ESRCH, for
        # a group whose remaining members have all exited but are not yet
        # reaped. Either way there is nothing left that can run.
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            proc.wait(timeout=KILL_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    proc.wait()


def kill_process_group(pgid: int) -> bool:
    """Kill a process group recorded earlier (no Popen object). True if found."""
    if sys.platform == "win32":
        done = subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pgid)],
            capture_output=True, check=False,
        )
        return done.returncode == 0
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return False  # gone, or not ours to signal
    deadline = time.monotonic() + KILL_GRACE_SECONDS
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            # macOS reports EPERM for a group whose only members are zombies
            # (exited, not yet reaped): nothing left that can run.
            return True
        time.sleep(0.1)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    return True


def boot_time() -> int | None:
    """When this machine last booted (Linux), to avoid killing a reused PID."""
    try:
        with open("/proc/stat", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("btime "):
                    return int(line.split()[1])
    except OSError:
        pass
    return None


def run(
    profile: Profile,
    prompt: str,
    *,
    workdir: Path,
    session: str | None = None,
    on_start: Callable[[int], None] | None = None,
    base_env: Mapping[str, str] | None = None,
) -> AdapterResult:
    """Invoke the profile's program once and return its authoritative reply.

    ``on_start`` receives the child's process-group id as soon as it exists,
    so a caller can record it before waiting (and kill it after a crash). If
    this call is interrupted for any reason, the whole process group is
    killed before the interruption propagates.
    """
    workdir = Path(os.path.abspath(workdir))
    if profile.isolation is not None:
        problems = isolation_problems(profile.isolation, workdir)
        if problems:
            more = f"; and {len(problems) - 5} more" if len(problems) > 5 else ""
            raise InstructionLeak(f"{profile.name}: " + "; ".join(problems[:5]) + more)
    scratch = Path(tempfile.mkdtemp(prefix="quorumgit-adapter-"))
    out_file = scratch / "reply.txt" if profile.result.source == "out_file" else None
    argv = build_argv(profile, workdir=workdir, session=session, out_file=out_file)
    started = time.monotonic()
    try:
        try:
            proc: subprocess.Popen[bytes] = subprocess.Popen(
                argv,
                cwd=workdir,
                env=build_env(profile, base_env),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=_POSIX,
                creationflags=_CREATIONFLAGS,
            )
        except OSError as exc:
            raise InvocationFailed(f"{profile.name}: cannot start {argv[0]}: {exc}") from exc
        try:
            if on_start is not None:
                on_start(proc.pid)
            out, err = proc.communicate(prompt.encode("utf-8"),
                                        timeout=profile.timeout_seconds)
        except subprocess.TimeoutExpired:
            kill_group(proc)
            raise AdapterTimeout(
                f"{profile.name} exceeded {profile.timeout_seconds}s; "
                f"process group {proc.pid} killed."
            ) from None
        except BaseException:
            # Interrupted (Ctrl-C, a stop signal, an error in on_start): the
            # agent runs in its own process group, so it would otherwise keep
            # running orphaned. Stop it before letting the interruption through.
            kill_group(proc)
            raise
        stdout = out.decode("utf-8", errors="replace")
        stderr = err.decode("utf-8", errors="replace")
        if proc.returncode != 0:
            if session is not None and any(m in stderr or m in stdout
                                           for m in profile.session_lost_markers):
                raise SessionLost(f"{profile.name}: session {session} no longer exists.")
            raise InvocationFailed(
                f"{profile.name} exited {proc.returncode}: {_failure_detail(stderr, stdout)}"
            )
        out_text = None
        if out_file is not None and out_file.is_file():
            out_text = out_file.read_text(encoding="utf-8", errors="replace")
        text, new_session = parse_output(profile, stdout, out_file_text=out_text)
        if profile.isolation is not None:
            verify_session_record(profile.isolation, new_session or session)
        return AdapterResult(
            text=text,
            native_session=new_session or session,
            returncode=proc.returncode,
            seconds=round(time.monotonic() - started, 3),
            stdout=stdout,
        )
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _failure_detail(stderr: str, stdout: str) -> str:
    """The end of what a failed program said: stderr, else stdout.

    Some CLIs in JSON output mode report errors (an exhausted usage limit, a
    refused login) on stdout and leave stderr empty; dropping stdout then
    leaves an alert with no cause at all.
    """
    if stderr.strip():
        return stderr.strip()[-500:]
    if stdout.strip():
        return "(stdout) " + stdout.strip()[-500:]
    return "(no output)"


PROBE_PROMPT = "Reply with exactly the word OK and nothing else."


def probe(profile: Profile, workdir: Path,
          base_env: Mapping[str, str] | None = None) -> AdapterResult:
    """Run one trivial prompt to prove the program starts and is logged in.

    This does invoke the agent (and so uses a little of its account's
    allowance); it is the unattended-login health check.
    """
    workdir.mkdir(parents=True, exist_ok=True)
    return run(profile, PROBE_PROMPT, workdir=workdir, base_env=base_env)


def check(profile: Profile) -> list[str]:
    """Static problems with an installed profile (never runs the program)."""
    problems = []
    exe = Path(profile.executable)
    if not exe.is_file():
        problems.append(f"executable not found: {exe}")
    elif os.name == "posix" and not os.access(exe, os.X_OK):
        problems.append(f"executable is not executable: {exe}")
    for key in profile.env_set:
        if key.upper().endswith(("KEY", "TOKEN", "SECRET", "PASSWORD")):
            problems.append(
                f"env.set {key} looks like a credential; profiles must not hold "
                "secrets — supply them to the dispatcher's environment instead"
            )
    if profile.isolation is not None:
        problems.extend(isolation_problems(profile.isolation))
    return problems


__all__ = [
    "AdapterError",
    "AdapterResult",
    "AdapterTimeout",
    "Counters",
    "InstructionLeak",
    "InvocationFailed",
    "Isolation",
    "Observe",
    "Observed",
    "Profile",
    "ProfileError",
    "SessionLost",
    "build_argv",
    "build_env",
    "check",
    "isolation_problems",
    "kill_group",
    "kill_process_group",
    "list_profiles",
    "load_profile",
    "parse_output",
    "parse_profile",
    "probe",
    "profiles_dir",
    "run",
    "session_record_paths",
    "verify_session_record",
]
