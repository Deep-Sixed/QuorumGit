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
    version_command = ["/abs/cli", "--version"]  # trusted operator binary; runs with build_env()
    requested_model = "model-name"               # optional: what the args ask for
    requested_effort = "medium"                  # optional
    [observe.model]                              # also [observe.effort]
    source = "record"                            # stdout_json | stdout_jsonl | record
    path = "$.payload.model"                     # "*" matches any one key
    match = { type = "context", "payload.kind" = "x" }   # event streams only
    [observe.tokens.turn]                        # counts for this turn only
    source = "stdout_json"                       # also [observe.tokens.session]:
    input_includes_cache_read = false            # optional: whether input includes cache_read
    input = "$.usage.input"                      # running totals for the session
    output = "$.usage.output"                    # cache_read, cache_write too

Argument placeholders: ``{workdir}``, ``{session}`` (``resume_args`` only),
and ``{out_file}`` (required somewhere in the arguments when
``result.source = "out_file"``). Any other ``{...}`` is an error. Arguments
are passed as a list, never through a shell; the prompt goes to stdin.

Version probe boundary: ``observe.version_command`` is an operator-controlled
executable invoked directly (without a shell) in a controlled working directory
with ``build_env(profile, base_env)`` (so ``[env].unset`` and ``[env].set`` are
applied while unrelated ambient environment variables remain inherited, just as
for adapter turns). It runs outside turn-specific session-record checks and its
process group is terminated on timeout or interruption.

Instruction isolation: a room carries its own instructions, so an agent must
not also load instruction files from the host (a global ``AGENTS.md``, rules
in its configuration home). Most CLIs read those from a home directory, which
a profile moves with ``env.set``. ``[isolation]`` names that directory and
QuorumGit then checks it on every turn, failing closed:

* before the program starts, the home and the room's working directory must
  hold no file or directory named in ``forbid`` (outside ``ignore``), no
  directory symlinks, no unreadable subtrees, and no inherited forbidden
  files in ancestor directories of the working directory (on execute-only
  ancestors that cannot be listed, such as ``0711`` ``/home``, ancestor
  checks fall back to exact configured spellings via ``lstat``);
* after it finishes, the CLI must report a valid session id matching the
  requested session on resume, and exactly one fresh, regular-file logical
  session record (primary plus optional matching ``-wal`` sidecar) under the
  home must exist within the bounded read limit and contain none of
  ``record_forbid``. For ``.jsonl`` records QuorumGit also validates JSONL
  structure and checks decoded strings and populated ``agents_md`` fields;
  binary SQLite ``.db``/``-wal`` files are scanned as raw UTF-8 bytes
  (best-effort; full SQLite semantic reconstruction is out of scope).

These checks find known instruction sources by name and marker under the
trusted-operator-CLI model; they are requalified per CLI version. They do
not confine tools.

``[observe]`` never affects a turn: it is read only by capability probes
(``quorumgit adapter capabilities``, :mod:`quorumgit.capabilities`).
"""

from __future__ import annotations

import errno
import fnmatch
import glob
import hashlib
import json
import os
import re
import select
import selectors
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
_SESSION_ID = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_-]|\.(?!\.)){0,127}$")

RESULT_SOURCES = ("stdout_json", "stdout_jsonl", "out_file")
SESSION_SOURCES = ("stdout_json", "stdout_jsonl", "none")
MAX_TIMEOUT_SECONDS = 24 * 60 * 60
KILL_GRACE_SECONDS = 5.0
# After the final signal: how long a process group is given to be seen empty.
GROUP_EXIT_SECONDS = 5.0
MAX_RECORD_BYTES = 64 * 1024 * 1024  # 64 MiB bounded record inspection cap
_READ_CHUNK_BYTES = 64 * 1024
_MAX_JSON_DEPTH = 128
_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


class _StrictJSONError(ValueError):
    """Strict RFC 8259 JSON violation (duplicate keys, nonstandard constant, excess depth)."""


def _split_jsonl_lines(text: str) -> list[str]:
    """Split strictly on LF/CRLF protocol boundaries (never U+2028/U+2029/U+0085)."""
    return [line.removesuffix("\r") for line in text.split("\n")]


def _reject_json_constant(token: str) -> Any:
    raise _StrictJSONError(f"nonstandard JSON constant: {token}")


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise _StrictJSONError(f"duplicate JSON key: {key!r}")
        obj[key] = value
    return obj


def _loads_strict(text: str) -> Any:
    """Parse strict JSON: reject duplicate keys, NaN/Infinity, and excessive nesting."""
    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
    except RecursionError as exc:
        raise _StrictJSONError("JSON nesting depth exceeded") from exc
    stack: list[tuple[Any, int]] = [(parsed, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > _MAX_JSON_DEPTH:
            raise _StrictJSONError(f"JSON nesting depth exceeds {_MAX_JSON_DEPTH}")
        if isinstance(node, dict):
            for v in node.values():
                if isinstance(v, (dict, list)):
                    stack.append((v, depth + 1))
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (dict, list)):
                    stack.append((item, depth + 1))
    return parsed


class AdapterError(RuntimeError):
    pass


class ProfileError(AdapterError):
    """A profile is missing, malformed, or not safely operator-controlled."""


class InvocationFailed(AdapterError):
    """The program exited non-zero, reported an error, or produced no reply."""


class InstructionLeak(InvocationFailed):
    """Host instruction files were present, or the agent's session loaded them."""


class AdapterTimeout(AdapterError):
    """The program exceeded its timeout and was stopped (see ``kill_group``)."""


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
    input_includes_cache_read: bool | None = None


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
    reported_session: str | None = field(default=None, repr=False, compare=False)
    validated_records: tuple[tuple[str, bytes], ...] = field(
        default=(), repr=False, compare=False
    )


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


def _valid_session_id(value: Any) -> bool:
    return isinstance(value, str) and _SESSION_ID.fullmatch(value) is not None


def _current_uid() -> int | None:
    if os.name != "posix":
        return None
    fn = getattr(os, "geteuid", None) or getattr(os, "getuid", None)
    return fn() if fn is not None else None


def _relative(value: str, key: str) -> str:
    parts = Path(value).parts
    if (
        not value
        or "\x00" in value
        or os.path.isabs(value)
        or ".." in parts
        or "\\" in value
        or parts == (".",)
        or value.startswith(("~", "$"))
    ):
        raise ProfileError(f"{key} entries must be relative paths without '..'.")
    return value


def _is_literal_abs_path(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and "\x00" not in value
        and "~" not in value
        and "$" not in value
        and ".." not in Path(value).parts
        and os.path.isabs(value)
    )


def _isolation(name: str, table: Any, env_set: Mapping[str, str],
               session: Extraction) -> Isolation:
    if not isinstance(table, dict):
        raise ProfileError(f"Profile {name}: [isolation] must be a table.")
    unknown = set(table) - {"home", "forbid", "ignore", "records", "record_forbid"}
    if unknown:
        raise ProfileError(f"Profile {name}: [isolation] has unknown keys {sorted(unknown)}")
    home = table.get("home")
    if not _is_literal_abs_path(home):
        raise ProfileError(
            f"Profile {name}: isolation.home must be a literal absolute path "
            "without '~', '$', or '..'."
        )
    assert isinstance(home, str)
    norm_home = os.path.normpath(home)
    norm_env_values = {
        os.path.normpath(v) for v in env_set.values() if _is_literal_abs_path(v)
    }
    if norm_home not in norm_env_values:
        raise ProfileError(
            f"Profile {name}: isolation.home must be the directory the CLI is "
            "pointed at, so it must also be a literal absolute path value in env.set."
        )
    forbid = _string_list(table.get("forbid"), "isolation.forbid")
    if not forbid or any(
        not f or "/" in f or "\\" in f or "\x00" in f or f in (".", "..")
        for f in forbid
    ):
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
    if any("\n" in m or "\r" in m for m in record_forbid):
        raise ProfileError(
            f"Profile {name}: isolation.record_forbid markers must not contain newlines."
        )
    if bool(records) != bool(record_forbid):
        raise ProfileError(
            f"Profile {name}: isolation.records and isolation.record_forbid go together."
        )
    if records and session.source == "none":
        raise ProfileError(f"Profile {name}: isolation.records needs a [session] source.")
    return Isolation(home=Path(norm_home), forbid=forbid, ignore=ignore,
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
    allowed = {"source", "match", "input_includes_cache_read", *TOKEN_FIELDS}
    if not isinstance(table, dict) or set(table) - allowed:
        raise ProfileError(
            f"Profile {name}: {key} takes source, match, input_includes_cache_read and "
            f"{', '.join(TOKEN_FIELDS)}."
        )
    source, match = _observe_source(name, table, key, isolation)
    includes_cache = table.get("input_includes_cache_read")
    if includes_cache is not None and not isinstance(includes_cache, bool):
        raise ProfileError(
            f"Profile {name}: {key}.input_includes_cache_read must be a boolean."
        )
    fields = {f: _observe_path(table[f], f"{key}.{f}") for f in TOKEN_FIELDS if f in table}
    if not fields:
        raise ProfileError(f"Profile {name}: {key} names no counter.")
    return Counters(
        source=source,
        fields=fields,
        match=match,
        input_includes_cache_read=includes_cache,
    )


def _observe(name: str, table: Any, isolation: Isolation | None) -> Observe:
    if not isinstance(table, dict):
        raise ProfileError(f"Profile {name}: [observe] must be a table.")
    unknown = set(table) - {"version_command", "requested_model", "requested_effort",
                            "model", "effort", "tokens"}
    if unknown:
        raise ProfileError(f"Profile {name}: [observe] has unknown keys {sorted(unknown)}")
    version = _string_list(table.get("version_command", []), "observe.version_command")
    if version and not _is_literal_abs_path(version[0]):
        raise ProfileError(
            f"Profile {name}: observe.version_command must start with a literal absolute path."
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


def _is_reparse_or_symlink(path: Path, st: os.stat_result) -> bool:
    """True for POSIX/Windows symlinks, Windows directory junctions, or reparse points."""
    if stat.S_ISLNK(st.st_mode):
        return True
    if getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT:
        return True
    if getattr(st, "st_reparse_tag", 0):
        return True
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is not None:
        try:
            if isjunction(path):
                return True
        except OSError:
            return True
    return False


def _child_reject_group_write(home_st: os.stat_result) -> bool:
    """Permit UPG umask (0002) group-write on children only when home is non-traversable."""
    if os.name != "posix":
        return True
    return bool(home_st.st_mode & (stat.S_IXGRP | stat.S_IXOTH))


def _posix_owner_mode_problems(
    st: os.stat_result,
    target: Path,
    label: str,
    *,
    reject_group_write: bool = True,
) -> list[str]:
    if os.name != "posix":
        return []
    problems: list[str] = []
    bad_bits = stat.S_IWOTH | (stat.S_IWGRP if reject_group_write else 0)
    if st.st_mode & bad_bits:
        problems.append(f"{label} is writable by other users: {target}")
    uid = _current_uid()
    if uid is not None and st.st_uid != uid:
        problems.append(f"{label} is not owned by the user running quorumgit: {target}")
    return problems


def _inspect_home_dir(home: Path) -> os.stat_result:
    """Validate isolation home root with lstat, ownership, mode, and non-symlink checks."""
    try:
        home_st = os.lstat(home)
    except OSError as exc:
        raise InstructionLeak(f"isolation: cannot inspect home {home}: {exc}") from exc
    if _is_reparse_or_symlink(home, home_st) or not stat.S_ISDIR(home_st.st_mode):
        raise InstructionLeak(f"isolation: invalid home directory {home}")
    owner_probs = _posix_owner_mode_problems(home_st, home, "isolation home")
    if owner_probs:
        raise InstructionLeak("isolation: " + "; ".join(owner_probs))
    return home_st


def _scan_tree(
    root: Path,
    forbid: tuple[str, ...],
    ignore: tuple[str, ...],
    *,
    context: str,
) -> list[str]:
    """Fail-closed scan under root for forbidden names, directory symlinks, and unreadable dirs."""
    problems: list[str] = []
    skip_paths = sorted({Path(os.path.normpath(i)) for i in ignore})
    skip_norm = {os.path.normcase(str(p)) for p in skip_paths}
    forbid_folded = {name.casefold() for name in forbid}

    # Check ignored subtree roots and their ancestors for symlink/junction redirection.
    for ign in skip_paths:
        cur = root
        for part in ign.parts:
            cur = cur / part
            try:
                st = os.lstat(cur)
            except FileNotFoundError:
                break
            except OSError as exc:
                problems.append(f"unreadable path in {context}: {cur.relative_to(root)} ({exc})")
                break
            if _is_reparse_or_symlink(cur, st):
                problems.append(f"directory symlink in {context}: {cur.relative_to(root)}")
                break

    def _on_walk_error(exc: OSError) -> None:
        bad = getattr(exc, "filename", None)
        if bad:
            try:
                rel_bad = Path(bad).relative_to(root)
            except ValueError:
                rel_bad = Path(bad)
            problems.append(f"unreadable directory in {context}: {rel_bad}")
        else:
            problems.append(f"unreadable directory in {context}: {exc}")

    for current_str, dirs, files in os.walk(root, followlinks=False, onerror=_on_walk_error):
        current = Path(current_str)
        rel = current.relative_to(root)
        next_dirs: list[str] = []
        for d in sorted(dirs):
            full = current / d
            entry_rel = rel / d
            entry_norm = os.path.normcase(str(entry_rel))
            try:
                st = os.lstat(full)
            except OSError:
                problems.append(f"unreadable entry in {context}: {entry_rel}")
                continue
            is_link = _is_reparse_or_symlink(full, st)
            if d.casefold() in forbid_folded and entry_norm not in skip_norm:
                problems.append(f"instruction file in {context}: {entry_rel}")
            if is_link:
                problems.append(f"directory symlink in {context}: {entry_rel}")
                continue
            if entry_norm not in skip_norm:
                next_dirs.append(d)
        dirs[:] = next_dirs

        for f in sorted(files):
            full = current / f
            entry_rel = rel / f
            try:
                st = os.lstat(full)
            except OSError:
                problems.append(f"unreadable entry in {context}: {entry_rel}")
                continue
            if f.casefold() in forbid_folded:
                problems.append(f"instruction file in {context}: {entry_rel}")
            elif _is_reparse_or_symlink(full, st):
                # Allow documented regular-file login symlinks (e.g. auth.json),
                # but fail closed unless the target is proven to be a regular file.
                try:
                    target_st = os.stat(full)
                except OSError as exc:
                    problems.append(
                        f"unverifiable symlink in {context}: {entry_rel} ({exc})"
                    )
                else:
                    if stat.S_ISDIR(target_st.st_mode):
                        problems.append(f"directory symlink in {context}: {entry_rel}")
                    elif not stat.S_ISREG(target_st.st_mode):
                        problems.append(f"non-regular symlink in {context}: {entry_rel}")

    return sorted(set(problems))


def _scan_workdir_ancestors(workdir: Path, forbid: tuple[str, ...]) -> list[str]:
    """Non-recursively check ancestor directories of workdir for inherited instruction files.

    Uses ``os.scandir`` for case-insensitive matching when readable. On execute-only
    ancestors (e.g. ``chmod 0711 /home`` on hardened Linux hosts) where listing is
    denied, falls back to exact-spelling ``os.lstat`` for each configured ``forbid``
    entry (failing closed if ``lstat`` itself raises ``PermissionError``). This
    preserves compatibility with hardened host layouts at the cost of reduced
    case-variant detection on non-listable ancestors.
    """
    problems: list[str] = []
    forbid_folded = {name.casefold() for name in forbid}
    seen: set[Path] = set()
    ancestors: list[Path] = []
    for base in (Path(os.path.abspath(workdir)), workdir.resolve()):
        for parent in base.parents:
            if parent not in seen:
                seen.add(parent)
                ancestors.append(parent)
    for anc in ancestors:
        try:
            with os.scandir(anc) as it:
                for entry in it:
                    if entry.name.casefold() in forbid_folded:
                        problems.append(
                            f"inherited instruction file in ancestor directory: {anc / entry.name}"
                        )
            continue
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            # An execute-only ancestor (e.g. chmod 0711 /home) cannot be listed
            # with scandir, so fall back to direct lstat of each forbidden name
            # and still fail closed if lstat itself raises PermissionError.
            pass
        for name in forbid:
            cand = anc / name
            try:
                os.lstat(cand)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                problems.append(f"unreadable ancestor directory for working directory: {anc}")
                break
            problems.append(f"inherited instruction file in ancestor directory: {cand}")
    return sorted(set(problems))


def isolation_problems(iso: Isolation, workdir: Path | None = None) -> list[str]:
    """What would make a turn under this isolation fail before it starts."""
    try:
        home_st = os.lstat(iso.home)
    except FileNotFoundError:
        return [f"isolation home does not exist: {iso.home}"]
    except OSError as exc:
        return [f"cannot inspect isolation home: {iso.home} ({exc})"]
    if _is_reparse_or_symlink(iso.home, home_st):
        return [f"isolation home must not be a symlink: {iso.home}"]
    if not stat.S_ISDIR(home_st.st_mode):
        return [f"isolation home is not a directory: {iso.home}"]

    problems = _posix_owner_mode_problems(home_st, iso.home, "isolation home")
    problems.extend(_scan_tree(iso.home, iso.forbid, iso.ignore, context="isolation home"))

    if workdir is not None:
        try:
            wd_st = os.lstat(workdir)
        except FileNotFoundError:
            wd_st = None
        except OSError as exc:
            problems.append(f"cannot inspect working directory: {workdir} ({exc})")
            wd_st = None
        if wd_st is not None:
            if _is_reparse_or_symlink(workdir, wd_st):
                problems.append(f"working directory must not be a symlink: {workdir}")
            elif stat.S_ISDIR(wd_st.st_mode):
                problems.extend(
                    _scan_tree(workdir, iso.forbid, (), context="working directory")
                )
        problems.extend(_scan_workdir_ancestors(workdir, iso.forbid))
    return problems


def session_record_paths(iso: Isolation, session: str) -> list[Path]:
    """Validated regular-file paths for this session's logical record under ``iso.home``."""
    if not iso.records or not _valid_session_id(session):
        return []
    (primary_rel, primary_path), wal_entry = _resolve_record_set(iso, session)
    _ = primary_rel
    paths = [primary_path]
    if wal_entry is not None:
        paths.append(wal_entry[1])
    return paths


def read_validated_session_records(
    iso: Isolation,
    session: str,
    *,
    max_bytes: int = MAX_RECORD_BYTES,
) -> tuple[tuple[str, bytes], ...]:
    """Resolve, validate, and bounded-read this session's logical record set.

    Reuses the full PR #50 symlink-safe resolver, bounded O_NOFOLLOW reader,
    stability checks, and strict UTF-8 JSONL inspection.
    """
    return _verify_turn_record(
        iso,
        session,
        before_snapshot=None,
        is_resume=False,
        max_bytes=max_bytes,
    )


@dataclass(frozen=True)
class _FileSnap:
    dev: int
    ino: int
    size: int
    mtime_ns: int
    ctime_ns: int
    sha256: bytes


def _validate_record_path(home: Path, rel_str: str) -> Path:
    """Validate home and every path component down to a regular record file."""
    home_st = _inspect_home_dir(home)
    child_reject_group_write = _child_reject_group_write(home_st)

    rel = Path(rel_str)
    if rel.is_absolute() or ".." in rel.parts or not rel.parts:
        raise InstructionLeak(f"isolation: record path escapes home: {rel_str}")

    cur = home
    for part in rel.parts[:-1]:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except OSError as exc:
            raise InstructionLeak(f"isolation: cannot inspect record directory {cur.name}: {exc}") from exc
        if _is_reparse_or_symlink(cur, st):
            raise InstructionLeak(f"isolation: record path traverses symlinked directory: {rel_str}")
        if not stat.S_ISDIR(st.st_mode):
            raise InstructionLeak(f"isolation: record parent is not a directory: {rel_str}")
        dir_probs = _posix_owner_mode_problems(
            st, cur, "session record directory", reject_group_write=child_reject_group_write
        )
        if dir_probs:
            raise InstructionLeak("isolation: " + "; ".join(dir_probs))

    leaf = cur / rel.parts[-1]
    try:
        leaf_st = os.lstat(leaf)
    except OSError as exc:
        raise InstructionLeak(f"isolation: cannot inspect session record {leaf.name}: {exc}") from exc
    if _is_reparse_or_symlink(leaf, leaf_st):
        raise InstructionLeak(f"isolation: session record must not be a symlink: {leaf.name}")
    if not stat.S_ISREG(leaf_st.st_mode):
        raise InstructionLeak(f"isolation: session record is not a regular file: {leaf.name}")
    leaf_probs = _posix_owner_mode_problems(
        leaf_st, leaf, "session record", reject_group_write=child_reject_group_write
    )
    if leaf_probs:
        raise InstructionLeak("isolation: " + "; ".join(leaf_probs))
    return leaf


def _read_record_bounded(
    path: Path,
    markers: tuple[str, ...],
    *,
    session: str,
    max_bytes: int = MAX_RECORD_BYTES,
    reject_group_write: bool = True,
) -> tuple[bytes, _FileSnap]:
    """Open regular record defensively, read bounded chunks with overlap, verify stability."""
    st_path_before: os.stat_result | None = None
    if os.name != "posix":
        try:
            st_path_before = os.lstat(path)
        except OSError as exc:
            raise InstructionLeak(
                f"isolation: cannot stat session record {path.name}: {exc}"
            ) from exc
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise InstructionLeak(f"isolation: cannot open session record {path.name}: {exc}") from exc

    encoded_markers = [m.encode("utf-8") for m in markers]
    overlap = max((len(m) for m in encoded_markers), default=0)
    tail = b""
    chunks: list[bytes] = []
    total = 0
    hasher = hashlib.sha256()
    exc_in_flight = False

    try:
        try:
            st_before = os.fstat(fd)
        except OSError as exc:
            raise InstructionLeak(
                f"isolation: cannot stat open session record {path.name}: {exc}"
            ) from exc
        if not stat.S_ISREG(st_before.st_mode):
            raise InstructionLeak(f"isolation: session record is not a regular file: {path.name}")
        fd_probs = _posix_owner_mode_problems(
            st_before, path, "session record", reject_group_write=reject_group_write
        )
        if fd_probs:
            raise InstructionLeak("isolation: " + "; ".join(fd_probs))
        if st_before.st_size > max_bytes:
            raise InstructionLeak(
                f"isolation: session record {path.name} exceeds {max_bytes} byte limit"
            )

        while True:
            try:
                chunk = os.read(fd, _READ_CHUNK_BYTES)
            except OSError as exc:
                raise InstructionLeak(
                    f"isolation: error reading session record {path.name}: {exc}"
                ) from exc
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise InstructionLeak(
                    f"isolation: session record {path.name} exceeds {max_bytes} byte limit"
                )
            if encoded_markers:
                window = tail + chunk
                hits = [m for m, mb in zip(markers, encoded_markers, strict=True) if mb in window]
                if hits:
                    raise InstructionLeak(
                        f"isolation: session {session} loaded host instructions "
                        f"(markers {hits} in {path.name}); reply discarded"
                    )
                if overlap > 1:
                    tail = window[-(overlap - 1):]
            hasher.update(chunk)
            chunks.append(chunk)

        try:
            st_after = os.fstat(fd)
        except OSError as exc:
            raise InstructionLeak(
                f"isolation: cannot re-stat session record {path.name}: {exc}"
            ) from exc
        try:
            st_path = os.lstat(path)
        except OSError as exc:
            raise InstructionLeak(
                f"isolation: session record vanished during verification: {path.name}"
            ) from exc
        # On Windows (Python 3.12+), os.lstat().st_ctime_ns reports NTFS ChangeTime
        # while os.fstat().st_ctime_ns reports CreationTime, so compare fstat-to-fstat
        # and lstat-to-lstat on non-POSIX while comparing fstat-to-lstat on POSIX.
        ctime_mismatch = (
            st_before.st_ctime_ns != st_after.st_ctime_ns
            or (
                st_before.st_ctime_ns != st_path.st_ctime_ns
                if os.name == "posix"
                else (
                    st_path_before is not None
                    and st_path_before.st_ctime_ns != st_path.st_ctime_ns
                )
            )
        )
        if (
            not stat.S_ISREG(st_after.st_mode)
            or _is_reparse_or_symlink(path, st_path)
            or not stat.S_ISREG(st_path.st_mode)
            or (st_before.st_dev, st_before.st_ino) != (st_after.st_dev, st_after.st_ino)
            or (st_before.st_dev, st_before.st_ino) != (st_path.st_dev, st_path.st_ino)
            or st_before.st_size != total
            or st_after.st_size != total
            or st_path.st_size != total
            or st_before.st_mtime_ns != st_after.st_mtime_ns
            or st_before.st_mtime_ns != st_path.st_mtime_ns
            or ctime_mismatch
        ):
            raise InstructionLeak(
                f"isolation: session record changed during verification: {path.name}"
            )
    except BaseException:
        exc_in_flight = True
        raise
    finally:
        try:
            os.close(fd)
        except OSError as exc:
            if not exc_in_flight:
                raise InstructionLeak(
                    f"isolation: error closing session record {path.name}: {exc}"
                ) from exc

    data = b"".join(chunks)
    snap = _FileSnap(
        dev=st_after.st_dev,
        ino=st_after.st_ino,
        size=st_after.st_size,
        mtime_ns=st_after.st_mtime_ns,
        ctime_ns=st_after.st_ctime_ns,
        sha256=hasher.digest(),
    )
    return data, snap


def _parse_structural_kv_markers(markers: tuple[str, ...]) -> tuple[tuple[str, str, str], ...]:
    """Extract JSON key:value string markers (e.g. '\"type\":\"instructions\"') for structural checks."""
    parsed: list[tuple[str, str, str]] = []
    for marker in markers:
        if ":" not in marker or '"' not in marker:
            continue
        try:
            obj = json.loads("{" + marker + "}")
        except ValueError:
            continue
        if isinstance(obj, dict) and len(obj) == 1:
            ((k, v),) = obj.items()
            if isinstance(k, str) and isinstance(v, str):
                parsed.append((k.casefold(), v.casefold(), marker))
    return tuple(parsed)


def _inspect_jsonl_record(
    path: Path, data: bytes, markers: tuple[str, ...], session: str
) -> None:
    """Bounded strict structural & decoded-string check for JSONL session records."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InstructionLeak(
            f"isolation: session record {path.name} is not valid UTF-8 JSONL"
        ) from exc

    structural_kv = _parse_structural_kv_markers(markers)

    def _scan_object(root_obj: dict[str, Any], line_no: int) -> None:
        stack: list[Any] = [root_obj]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                for k, v in node.items():
                    k_cf = k.casefold()
                    if k == "agents_md" and v not in ({}, None, "", []):
                        raise InstructionLeak(
                            f"isolation: session {session} loaded host instructions "
                            f"(non-empty agents_md in {path.name}:{line_no}); reply discarded"
                        )
                    if k_cf == "type" and isinstance(v, str) and v.casefold() == "instructions":
                        raise InstructionLeak(
                            f"isolation: session {session} loaded host instructions "
                            f"(instruction attachment in {path.name}:{line_no}); reply discarded"
                        )
                    if isinstance(v, str):
                        v_cf = v.casefold()
                        for mk_cf, mv_cf, raw_marker in structural_kv:
                            if k_cf == mk_cf and v_cf == mv_cf:
                                raise InstructionLeak(
                                    f"isolation: session {session} loaded host instructions "
                                    f"(structural marker {raw_marker!r} in {path.name}:{line_no}); "
                                    "reply discarded"
                                )
                    key_hits = [m for m in markers if m in k]
                    if key_hits:
                        raise InstructionLeak(
                            f"isolation: session {session} loaded host instructions "
                            f"(decoded markers {key_hits} in {path.name}:{line_no}); reply discarded"
                        )
                    stack.append(v)
            elif isinstance(node, list):
                stack.extend(node)
            elif isinstance(node, str):
                hits = [m for m in markers if m in node]
                if hits:
                    raise InstructionLeak(
                        f"isolation: session {session} loaded host instructions "
                        f"(decoded markers {hits} in {path.name}:{line_no}); reply discarded"
                    )

    parsed_lines = 0
    for line_no, raw_line in enumerate(_split_jsonl_lines(text), 1):
        stripped = raw_line.strip(" \t\r")
        if not stripped:
            continue
        try:
            obj = _loads_strict(stripped)
        except ValueError as exc:
            raise InstructionLeak(
                f"isolation: malformed JSONL in session record {path.name}:{line_no}: {exc}"
            ) from exc
        if not isinstance(obj, dict):
            raise InstructionLeak(
                f"isolation: non-object JSONL entry in session record {path.name}:{line_no}"
            )
        parsed_lines += 1
        _scan_object(obj, line_no)
    if parsed_lines == 0:
        raise InstructionLeak(f"isolation: empty JSONL session record: {path.name}")


def _match_record_pattern(home: Path, resolved_pattern: str) -> list[str]:
    """Match a relative POSIX glob pattern under home, failing closed on filesystem errors."""
    parts = [p for p in resolved_pattern.split("/") if p and p != "."]
    if not parts:
        return []

    results: list[str] = []

    def _walk(cur_dir: Path, rel_parts: tuple[str, ...], idx: int) -> None:
        seg = parts[idx]
        is_last = idx == len(parts) - 1

        if seg == "**":
            if is_last:
                if rel_parts:
                    results.append("/".join(rel_parts))
            else:
                _walk(cur_dir, rel_parts, idx + 1)
            try:
                with os.scandir(cur_dir) as it:
                    entries = sorted(it, key=lambda e: e.name)
            except (FileNotFoundError, NotADirectoryError):
                return
            except OSError as exc:
                loc = "/".join(rel_parts) or "."
                raise InstructionLeak(
                    f"isolation: cannot scan record directory {loc}: {exc}"
                ) from exc
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                child_path = cur_dir / entry.name
                child_rel = (*rel_parts, entry.name)
                try:
                    st = os.lstat(child_path)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    raise InstructionLeak(
                        f"isolation: cannot inspect record path {'/'.join(child_rel)}: {exc}"
                    ) from exc
                if _is_reparse_or_symlink(child_path, st):
                    raise InstructionLeak(
                        f"isolation: record path traverses symlinked directory: {'/'.join(child_rel)}"
                    )
                if stat.S_ISDIR(st.st_mode):
                    _walk(child_path, child_rel, idx)
            return

        if not glob.has_magic(seg):
            child_path = cur_dir / seg
            child_rel = (*rel_parts, seg)
            try:
                st = os.lstat(child_path)
            except (FileNotFoundError, NotADirectoryError):
                return
            except OSError as exc:
                raise InstructionLeak(
                    f"isolation: cannot inspect record path {'/'.join(child_rel)}: {exc}"
                ) from exc
            if is_last:
                results.append("/".join(child_rel))
                return
            if _is_reparse_or_symlink(child_path, st):
                raise InstructionLeak(
                    f"isolation: record path traverses symlinked directory: {'/'.join(child_rel)}"
                )
            if stat.S_ISDIR(st.st_mode):
                _walk(child_path, child_rel, idx + 1)
            return

        try:
            with os.scandir(cur_dir) as it:
                entries = sorted(it, key=lambda e: e.name)
        except (FileNotFoundError, NotADirectoryError):
            return
        except OSError as exc:
            loc = "/".join(rel_parts) or "."
            raise InstructionLeak(
                f"isolation: cannot scan record directory {loc}: {exc}"
            ) from exc
        for entry in entries:
            if entry.name.startswith(".") and not seg.startswith("."):
                continue
            if not fnmatch.fnmatch(entry.name, seg):
                continue
            child_path = cur_dir / entry.name
            child_rel = (*rel_parts, entry.name)
            try:
                st = os.lstat(child_path)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise InstructionLeak(
                    f"isolation: cannot inspect record path {'/'.join(child_rel)}: {exc}"
                ) from exc
            if is_last:
                results.append("/".join(child_rel))
            else:
                if _is_reparse_or_symlink(child_path, st):
                    raise InstructionLeak(
                        f"isolation: record path traverses symlinked directory: {'/'.join(child_rel)}"
                    )
                if stat.S_ISDIR(st.st_mode):
                    _walk(child_path, child_rel, idx + 1)

    _walk(home, (), 0)
    return results


def _resolve_record_set(iso: Isolation, session: str) -> tuple[tuple[str, Path], tuple[str, Path] | None]:
    """Find exactly one primary logical record plus zero or one matching -wal sidecar."""
    _inspect_home_dir(iso.home)
    matched: set[str] = set()
    for pattern in iso.records:
        resolved = pattern.replace("{session}", session)
        for rel in _match_record_pattern(iso.home, resolved):
            matched.add(os.path.normpath(rel))
    if not matched:
        raise InstructionLeak(f"isolation: no session record found for {session}")

    wals = sorted(r for r in matched if r.endswith("-wal"))
    primaries = sorted(r for r in matched if not r.endswith("-wal"))

    if not primaries:
        raise InstructionLeak(
            f"isolation: orphaned WAL file without primary record for {session}: {wals}"
        )
    if len(primaries) > 1:
        raise InstructionLeak(
            f"isolation: ambiguous session records for {session}: {primaries}"
        )
    primary_rel = primaries[0]
    expected_wal = f"{primary_rel}-wal"
    wal_entry: tuple[str, Path] | None = None
    if wals:
        if len(wals) != 1 or wals[0] != expected_wal:
            raise InstructionLeak(
                f"isolation: orphaned or unrelated WAL for {session}: {wals}"
            )
        wal_entry = (wals[0], _validate_record_path(iso.home, wals[0]))

    primary_path = _validate_record_path(iso.home, primary_rel)
    return (primary_rel, primary_path), wal_entry


def _snapshot_records(iso: Isolation, requested_session: str | None) -> dict[str, _FileSnap]:
    """Fail-closed pre-invocation metadata and bounded digest for existing candidate records."""
    if not iso.records:
        return {}
    home_st = _inspect_home_dir(iso.home)
    child_reject_group_write = _child_reject_group_write(home_st)
    token = requested_session if requested_session is not None else "*"
    snaps: dict[str, _FileSnap] = {}
    for pattern in iso.records:
        resolved = pattern.replace("{session}", token)
        for rel in _match_record_pattern(iso.home, resolved):
            norm_rel = os.path.normpath(rel)
            if norm_rel in snaps:
                continue
            full = _validate_record_path(iso.home, norm_rel)
            _, snap = _read_record_bounded(
                full,
                (),
                session=requested_session or "*",
                max_bytes=MAX_RECORD_BYTES,
                reject_group_write=child_reject_group_write,
            )
            snaps[norm_rel] = snap
    return snaps


def _verify_turn_record(
    iso: Isolation,
    session: str | None,
    *,
    before_snapshot: Mapping[str, _FileSnap] | None = None,
    is_resume: bool = False,
    max_bytes: int = MAX_RECORD_BYTES,
) -> tuple[tuple[str, bytes], ...]:
    if not iso.records:
        return ()
    if not _valid_session_id(session):
        raise InstructionLeak("isolation: no usable session id to check the record")
    assert session is not None
    home_st = _inspect_home_dir(iso.home)
    child_reject_group_write = _child_reject_group_write(home_st)
    (primary_rel, primary_path), wal_entry = _resolve_record_set(iso, session)

    entries: list[tuple[str, Path]] = [(primary_rel, primary_path)]
    if wal_entry is not None:
        entries.append(wal_entry)

    after_snaps: dict[str, _FileSnap] = {}
    validated_data: list[tuple[str, bytes]] = []
    for rel, path in entries:
        data, snap = _read_record_bounded(
            path,
            iso.record_forbid,
            session=session,
            max_bytes=max_bytes,
            reject_group_write=child_reject_group_write,
        )
        if path.suffix.lower() == ".jsonl":
            _inspect_jsonl_record(path, data, iso.record_forbid, session)
        after_snaps[rel] = snap
        validated_data.append((rel, data))

    if before_snapshot is not None:
        if not is_resume:
            before_inodes = {(s.dev, s.ino) for s in before_snapshot.values()}
            for rel, snap in after_snaps.items():
                if rel in before_snapshot:
                    raise InstructionLeak(
                        f"isolation: fresh session {session} claimed pre-existing record "
                        f"{Path(rel).name}"
                    )
                if (snap.dev, snap.ino) in before_inodes:
                    raise InstructionLeak(
                        f"isolation: fresh session {session} reused pre-existing record inode "
                        f"{Path(rel).name}"
                    )
        else:
            updated = False
            for rel, after in after_snaps.items():
                before = before_snapshot.get(rel)
                if before is None:
                    # A newly created sidecar (e.g. -wal) must contain real data (> 0 bytes).
                    if after.size > 0:
                        updated = True
                        break
                elif after.size > 0 and (
                    after.size != before.size or after.sha256 != before.sha256
                ):
                    updated = True
                    break
            if not updated:
                raise InstructionLeak(
                    f"isolation: session {session} record was not updated during resumed turn"
                )
    return tuple(validated_data)


def verify_session_record(iso: Isolation, session: str | None) -> None:
    """The CLI's own record of this session must show no injected instructions."""
    _verify_turn_record(iso, session, before_snapshot=None, is_resume=False)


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
        lines = [line for line in _split_jsonl_lines(stdout) if line.strip(" \t\r")]
        if not lines:
            return None
        try:
            return json.loads(lines[-1])
        except ValueError:
            return None


def _json_document_strict(stdout: str) -> Any:
    try:
        return _loads_strict(stdout)
    except json.JSONDecodeError:
        lines = [line for line in _split_jsonl_lines(stdout) if line.strip(" \t\r")]
        if not lines:
            return None
        try:
            return _loads_strict(lines[-1].strip(" \t\r"))
        except json.JSONDecodeError:
            return None
        except ValueError as exc:
            raise InstructionLeak(
                f"isolation: ambiguous or invalid JSON output: {exc}"
            ) from exc
    except ValueError as exc:
        raise InstructionLeak(
            f"isolation: ambiguous or invalid JSON output: {exc}"
        ) from exc


def _jsonl_events(stdout: str) -> list[dict]:
    events = []
    for line in _split_jsonl_lines(stdout):
        line = line.strip(" \t\r")
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue  # tolerate interleaved non-JSON lines
        if isinstance(event, dict):
            events.append(event)
    return events


def _jsonl_events_strict(stdout: str) -> list[dict]:
    events = []
    for line in _split_jsonl_lines(stdout):
        line = line.strip(" \t\r")
        if not line.startswith("{"):
            continue
        try:
            event = _loads_strict(line)
        except json.JSONDecodeError:
            continue  # tolerate genuinely non-JSON interleaved lines
        except ValueError as exc:
            raise InstructionLeak(
                f"isolation: ambiguous or invalid JSONL event: {exc}"
            ) from exc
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


def _extract_session_strict(extraction: Extraction, stdout: str) -> str | None:
    """Strictly extract a string session id; reject missing/null, non-strings, and conflicts."""
    assert extraction.path is not None
    if extraction.source == "stdout_json":
        value = _resolve(_json_document_strict(stdout), extraction.path)
        if value is None:
            return None
        if not isinstance(value, str):
            raise InstructionLeak(
                f"isolation: session id must be a string, got {type(value).__name__}"
            )
        return value
    events = _matching(_jsonl_events_strict(stdout), extraction.match)
    found: list[str] = []
    for event in events:
        value = _resolve(event, extraction.path)
        if value is None:
            raise InstructionLeak(
                f"isolation: matching session event is missing {extraction.path}"
            )
        if not isinstance(value, str):
            raise InstructionLeak(
                f"isolation: session id must be a string, got {type(value).__name__}"
            )
        if not _valid_session_id(value):
            raise InstructionLeak(
                f"isolation: invalid session id reported by CLI: {value!r}"
            )
        found.append(value)
    if not found:
        return None
    unique = sorted(set(found))
    if len(unique) > 1:
        raise InstructionLeak(
            f"isolation: conflicting session ids reported by CLI: {unique}"
        )
    return found[0]


def parse_output(
    profile: Profile, stdout: str, *, out_file_text: str | None
) -> tuple[str, str | None]:
    """The reply text and session id, from the fields the profile declares only."""
    if _reported_error(profile, stdout):
        detail = _extract(profile.result, stdout, last=True)
        classified = _classify_error_text(str(detail)) if detail is not None else None
        summary = classified or "unclassified_error: CLI reported an error (details omitted)"
        raise InvocationFailed(f"{profile.name} reported an error: {summary}")
    if profile.result.source == "out_file":
        text = out_file_text
    else:
        value = _extract(profile.result, stdout, last=True)
        text = value if isinstance(value, str) else None
    if text is None or not text.strip():
        raise InvocationFailed(f"{profile.name} produced no reply.")
    session = None
    if profile.session.source != "none":
        strict = profile.isolation is not None and bool(profile.isolation.records)
        if strict:
            session = _extract_session_strict(profile.session, stdout)
        else:
            value = _extract(profile.session, stdout, last=False)
            session = str(value) if value is not None else None
    return text, session


_POSIX = os.name == "posix"
# Windows: the agent is started in a process group of its own.
_CREATIONFLAGS = 0 if _POSIX else getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)


@dataclass
class Invocation:
    """What ``run`` did with the process it started, filled in as it goes.

    A caller that must account for the process afterwards (the dispatcher)
    passes one in and reads it whether ``run`` returned or raised.

    ``stage``     not_started | starting | started. ``starting`` means a start
                  was attempted and ``run`` cannot say whether a process
                  exists.
    ``pid``       the process, once it exists.
    ``reaped``    ``run`` collected its exit status.
    ``terminated``  ``run`` had to stop it (timeout or interruption).
    ``contained``   the return value of ``kill_group``: the agent's whole
                  process group was signalled while its number was known to
                  be the agent's, and nothing was then seen running in it.
                  ``run`` asks for this on every path, including an agent
                  that exited by itself.
    ``unchecked``   the agent exited by itself on a platform (Windows) where
                  nothing can be said about what it left running.
    """

    stage: str = "not_started"
    pid: int | None = None
    reaped: bool = False
    terminated: bool = False
    contained: bool = False
    unchecked: bool = False


def process_start_time(pid: int) -> str | None:
    """The kernel's start time of a process (Linux), as opaque evidence.

    Recorded next to a pid so that a person reading an alert can tell whether
    the number still names the same process. Nothing is ever signalled on the
    strength of it. None where the platform does not expose it.
    """
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as fh:
            fields = fh.read().rsplit(")", 1)[-1].split()
        return fields[19] if len(fields) > 19 and fields[19].isdigit() else None
    except (OSError, ValueError):
        return None


# What can be said of a child process without collecting it.
_RUNNING = "running"   # this process's child, still running
_EXITED = "exited"     # this process's child, exited and not yet collected
_LOST = "lost"         # not waitable: collected by Popen, by the kernel, or by
                       # other code in this process. Its number names nothing
                       # this process owns and may already name something else.
_UNKNOWN = "unknown"   # this platform offers no way to ask


def _libc_waitid() -> Callable[[int, int], tuple[int, int, int]] | None:
    """``waitid`` from the C library, for macOS before Python 3.13 (no
    ``os.waitid``). Returns (result, errno, si_pid) or None if unavailable."""
    if sys.platform != "darwin":
        return None
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        function = libc.waitid
    except (ImportError, OSError, AttributeError):
        return None
    function.argtypes = [ctypes.c_int, ctypes.c_uint, ctypes.c_void_p, ctypes.c_int]
    function.restype = ctypes.c_int

    def call(pid: int, flags: int) -> tuple[int, int, int]:
        info = ctypes.create_string_buffer(256)  # siginfo_t, zero-filled
        ctypes.set_errno(0)
        result = function(1, pid, info, flags)   # P_PID
        # Darwin's siginfo_t: si_signo, si_errno, si_code, then si_pid.
        return result, ctypes.get_errno(), int.from_bytes(
            info.raw[12:16], sys.byteorder, signed=True)

    return call


_LIBC_WAITID = None if hasattr(os, "waitid") else _libc_waitid()
_DARWIN_WNOWAIT = 0x20


def _peek(proc: subprocess.Popen) -> str:
    """Ask the kernel about a child without collecting it or signalling it."""
    if proc.returncode is not None:
        # Collected through Popen. The kernel is not asked: by now the number
        # may name another of this process's children.
        return _LOST
    if sys.platform == "win32":
        return _UNKNOWN
    waitid = getattr(os, "waitid", None)
    wexited, wnohang = getattr(os, "WEXITED", 0), getattr(os, "WNOHANG", 0)
    if waitid is not None:
        flags = wexited | wnohang | getattr(os, "WNOWAIT", 0)
        try:
            return _RUNNING if waitid(getattr(os, "P_PID", 0), proc.pid, flags) is None \
                else _EXITED
        except ChildProcessError:
            return _LOST
        except OSError:
            return _UNKNOWN
    if _LIBC_WAITID is None:
        return _UNKNOWN
    result, error, si_pid = _LIBC_WAITID(proc.pid, wexited | wnohang | _DARWIN_WNOWAIT)
    if result == 0:
        return _EXITED if si_pid == proc.pid else _RUNNING
    return _LOST if error == errno.ECHILD else _UNKNOWN


def _keeps_exited_children() -> bool:
    """Does an exited child stay uncollected until this process collects it?

    Only with SIGCHLD at its default. If it is ignored the kernel collects a
    child the moment it exits; if it is handled, the handler may. Either way
    the child's number can be released, and reused, between any check made
    here and the signal that follows it.
    """
    sigchld = getattr(signal, "SIGCHLD", None)
    return sigchld is not None and signal.getsignal(sigchld) is signal.SIG_DFL


def containment_problem() -> str | None:
    """Why an agent started now could not be stopped safely, or None.

    A caller that must be able to stop what it starts (the dispatcher) asks
    this first and starts nothing while there is an answer.
    """
    if sys.platform == "win32":
        return None  # the process itself is stopped through its handle
    if not _keeps_exited_children():
        return ("SIGCHLD is not at its default in this process, so an exited "
                "agent's process number can be released before the agent is "
                "collected and nothing could be signalled safely")
    if getattr(os, "waitid", None) is None and _LIBC_WAITID is None:
        return ("this platform offers no way to check an agent process without "
                "collecting it, so nothing could be signalled safely")
    return None


def _proc_hides_processes(mounts: str) -> bool:
    """From the text of /proc/mounts: might /proc not show every process?

    A /proc mounted with ``hidepid`` hides other users' processes from an
    unprivileged reader, which are exactly the ones a group signal cannot
    reach. Anything other than a plain process listing at /proc counts too.
    """
    found = False
    for line in mounts.splitlines():
        fields = line.split()
        if len(fields) < 4 or fields[1] != "/proc":
            continue
        if fields[2] != "proc":
            return True
        found = True
        for option in fields[3].split(","):
            if option.startswith("hidepid=") and option[len("hidepid="):] not in ("0", "off"):
                return True
    return not found


def _proc_state(path: str) -> list[str] | None:
    """The fields after the name in a /proc stat file: state, parent, group, ...
    None if the process or thread has gone since it was listed."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read().rsplit(")", 1)[1].split()
    except (FileNotFoundError, ProcessLookupError):
        return None


def _linux_group(pgid: int) -> dict[int, bool] | None:
    """Every process in group ``pgid`` that /proc shows, and whether it runs."""
    try:
        with open("/proc/mounts", encoding="utf-8", errors="replace") as fh:
            if _proc_hides_processes(fh.read()):
                return None
        if os.readlink("/proc/self") != str(os.getpid()):
            return None  # this /proc describes some other set of processes
        members: dict[int, bool] = {}
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            fields = _proc_state(f"/proc/{name}/stat")
            if fields is None or int(fields[2]) != pgid:
                continue
            running = fields[0] not in ("Z", "X")
            if not running:
                # A process whose first thread has exited is shown as a
                # zombie while its other threads run on.
                try:
                    threads = os.listdir(f"/proc/{name}/task")
                except (FileNotFoundError, ProcessLookupError):
                    threads = []
                for thread in threads:
                    state = _proc_state(f"/proc/{name}/task/{thread}/stat")
                    if state is not None and state[0] not in ("Z", "X"):
                        running = True
                        break
            members[int(name)] = running
        return members
    except (OSError, ValueError, IndexError):
        return None


_PS = "/bin/ps"


def _ps_group(pgid: int) -> dict[int, bool] | None:
    """The same from ``ps``, which on macOS lists every user's processes."""
    try:
        listed = subprocess.run(
            [_PS, "-A", "-o", "pid=", "-o", "pgid=", "-o", "stat="],
            stdin=subprocess.DEVNULL, capture_output=True, check=False,
            timeout=GROUP_EXIT_SECONDS, env={"LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if listed.returncode != 0:
        return None
    members: dict[int, bool] = {}
    for line in listed.stdout.decode("ascii", errors="replace").splitlines():
        fields = line.split()
        if not fields:
            continue
        if len(fields) < 2 or not (fields[0].isdigit() and fields[1].isdigit()):
            return None  # not the listing that was asked for
        if int(fields[1]) != pgid:
            continue
        if len(fields) < 3:
            return None
        members[int(fields[0])] = not fields[2].startswith("Z")
    return members


def _live_group_members(pgid: int) -> list[int] | None:
    """The processes still running in process group ``pgid``, whoever owns
    them; or None if that cannot be established.

    Only meaningful while the caller holds the group's leader uncollected:
    the leader must itself appear in the listing, exited or not, or the
    answer is None. Sends no signal. A group signal says nothing about this:
    it succeeds when it reaches any one member, and reports no error for
    members it may not signal (another user's, such as an agent's ``sudo``
    helper).
    """
    if sys.platform.startswith("linux"):
        members = _linux_group(pgid)
    elif sys.platform == "darwin":
        members = _ps_group(pgid)
    else:
        members = None  # no listing has been qualified for this platform
    if members is None or pgid not in members:
        return None
    return sorted(pid for pid, running in members.items() if running)


def _group_emptied(pgid: int, deadline: float) -> bool:
    """Wait until nothing is seen running in the group. False if something
    still is at the deadline, or as soon as that cannot be established."""
    pause = 0.01
    while True:
        running = _live_group_members(pgid)
        if running is None:
            return False
        if not running:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(pause)
        pause = min(pause * 2, 0.1)


def _held(proc: subprocess.Popen) -> bool:
    """Is the process, right now, this process's own uncollected child, and
    bound to stay that way until this process collects it?"""
    return _keeps_exited_children() and _peek(proc) in (_RUNNING, _EXITED)


def kill_group(proc: subprocess.Popen) -> bool:
    """Stop the process group of a child this caller started, then reap it.

    The only thing that makes a process number safe to signal is that the
    process is this caller's own uncollected child: until it is collected,
    the kernel cannot give its number (which is also its process-group
    number) to anything else. ``Popen.returncode`` being unset does not show
    that: with SIGCHLD ignored the kernel collects a child by itself, and
    other code in this process can collect it too. So the kernel is asked,
    without collecting, immediately before each signal, and nothing is sent
    unless it answers that the child is still this process's own and SIGCHLD
    is at its default (so the child stays uncollected once it exits).

    A signal that was sent is not a group that was stopped: a group signal
    succeeds if it reaches any one member and skips, without an error, the
    members this process may not signal. So after the last signal the group
    is listed, while the uncollected child still pins its number, until
    nothing is seen running in it.

    Returns True only when nothing was left running in the group and the
    child was still held after all of that, which shows it was held for
    every signal and for the listing. Returns False, having sent nothing
    further, as soon as any of it cannot be established; and always on
    Windows, which offers no way to bind a kill to a process's descendants,
    so only the process itself is terminated, through the handle this caller
    holds. A caller must treat False as "something may still be running",
    never as an error to retry. This never waits without a bound for a
    process it has not been able to stop.
    """
    # sys.platform (not os.name) so type checkers narrow per platform.
    if sys.platform == "win32":
        if proc.returncode is not None:
            return False
        # Popen.kill() is TerminateProcess on the handle Popen holds: bound
        # to the process itself, whatever has happened to its number. Its
        # descendants are found only by parent-process number, which is not
        # bound to anything, so they are left alone and reported.
        try:
            proc.kill()
        except OSError:
            pass
        proc.wait()
        return False
    if not _held(proc):
        proc.poll()  # never blocks; collects it if that is still possible
        return False
    # macOS returns EPERM, instead of ESRCH, for a group whose remaining
    # members have all exited but are not yet reaped. The group is one this
    # process created (start_new_session) and still pins, so EPERM cannot
    # mean "someone else's". Either way there is nothing left that can run.
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass
    deadline = time.monotonic() + KILL_GRACE_SECONDS
    while time.monotonic() < deadline and _peek(proc) == _RUNNING:
        time.sleep(0.05)
    if not _held(proc):
        proc.poll()
        return False
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    # Neither the signals' success nor the errors ignored above say what is
    # left: only the listing does.
    deadline = time.monotonic() + GROUP_EXIT_SECONDS
    emptied = _group_emptied(proc.pid, deadline)
    exited = wait_unreaped(proc, max(0.0, deadline - time.monotonic()))
    if not _held(proc):
        proc.poll()
        return False
    if not exited:
        return False  # still running after SIGKILL: not waited for
    proc.wait()
    return emptied


def wait_unreaped(proc: subprocess.Popen, timeout: float) -> bool:
    """Wait up to ``timeout`` seconds for the process to stop running.

    True if it is no longer running. On POSIX the process is not collected,
    so a caller can still stop its group safely afterwards with
    ``kill_group``; True is also the answer for a process that is no longer
    this caller's to wait for, which ``kill_group`` will then refuse to
    signal. On Windows, and where there is no way to ask without collecting,
    this is ``proc.wait``.
    """
    deadline = time.monotonic() + timeout
    pause = 0.001
    while sys.platform != "win32":
        state = _peek(proc)
        if state == _UNKNOWN:
            break
        if state != _RUNNING:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(pause)
        pause = min(pause * 2, 0.02)
    try:
        proc.wait(timeout=max(0.0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        return False
    return True


# As subprocess does: poll where there is one, and never more than the pipe
# is guaranteed to take without blocking.
_Selector = getattr(selectors, "PollSelector", selectors.SelectSelector)
_PIPE_BUF = getattr(select, "PIPE_BUF", 512)


def _close(*streams: Any) -> None:
    for stream in streams:
        try:
            stream.close()
        except (OSError, ValueError):
            pass


def _exchange(proc: subprocess.Popen[bytes], data: bytes,
              timeout: float) -> tuple[bytes, bytes]:
    """Send ``data`` to the process, read its output until both streams end,
    and wait for it to exit: ``Popen.communicate``, except that on POSIX the
    exited process is left uncollected.

    ``communicate`` collects the process, after which nothing can be said, or
    safely done, about what it left running in its process group. Raises
    ``subprocess.TimeoutExpired`` like ``communicate``.
    """
    if sys.platform == "win32":
        return proc.communicate(data, timeout=timeout)
    deadline = time.monotonic() + timeout
    late = subprocess.TimeoutExpired(proc.args, timeout)
    stdin, stdout, stderr = proc.stdin, proc.stdout, proc.stderr
    assert stdin is not None and stdout is not None and stderr is not None
    received: dict[Any, list[bytes]] = {stdout: [], stderr: []}
    pending = memoryview(data)
    try:
        with _Selector() as selector:
            if pending:
                selector.register(stdin, selectors.EVENT_WRITE)
            else:
                _close(stdin)
            selector.register(stdout, selectors.EVENT_READ)
            selector.register(stderr, selectors.EVENT_READ)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise late
                for key, _ in selector.select(remaining):
                    if key.fileobj is stdin:
                        try:
                            pending = pending[os.write(key.fd, pending[:_PIPE_BUF]):]
                        except BrokenPipeError:
                            pending = pending[:0]  # it stopped reading
                        if not pending:
                            selector.unregister(stdin)
                            _close(stdin)
                        continue
                    chunk = os.read(key.fd, 32768)
                    if chunk:
                        received[key.fileobj].append(chunk)
                    else:
                        selector.unregister(key.fileobj)
        if not wait_unreaped(proc, deadline - time.monotonic()):
            raise late
    finally:
        _close(stdin, stdout, stderr)
    return b"".join(received[stdout]), b"".join(received[stderr])


def run(
    profile: Profile,
    prompt: str,
    *,
    workdir: Path,
    session: str | None = None,
    before_start: Callable[[], None] | None = None,
    on_start: Callable[[int], None] | None = None,
    base_env: Mapping[str, str] | None = None,
    invocation: Invocation | None = None,
) -> AdapterResult:
    """Invoke the profile's program once and return its authoritative reply.

    ``before_start`` runs immediately before the process is created; raising
    from it prevents the start. ``on_start`` receives the child's process id
    (also its process-group id) as soon as it exists, so a caller can record
    it before waiting. If this call is interrupted for any reason, including
    an error raised by ``on_start``, the process is stopped with
    ``kill_group`` before the interruption propagates.

    The profile's timeout is measured from the moment the process exists, so
    time spent in ``on_start`` cannot extend it. ``invocation``, when given,
    is filled in with what became of the process.
    """
    track = invocation if invocation is not None else Invocation()
    workdir = Path(os.path.abspath(workdir))
    record_isolated = profile.isolation is not None and bool(profile.isolation.records)
    if record_isolated and session is not None and not _valid_session_id(session):
        raise InstructionLeak(f"{profile.name}: invalid requested session id")
    before_snapshot: dict[str, _FileSnap] | None = None
    if profile.isolation is not None:
        problems = isolation_problems(profile.isolation, workdir)
        if problems:
            more = f"; and {len(problems) - 5} more" if len(problems) > 5 else ""
            raise InstructionLeak(f"{profile.name}: " + "; ".join(problems[:5]) + more)
        if record_isolated:
            before_snapshot = _snapshot_records(profile.isolation, session)
    scratch = Path(tempfile.mkdtemp(prefix="quorumgit-adapter-"))
    out_file = scratch / "reply.txt" if profile.result.source == "out_file" else None
    argv = build_argv(profile, workdir=workdir, session=session, out_file=out_file)
    try:
        if before_start is not None:
            before_start()
        track.stage = "starting"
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
            track.stage = "not_started"
            raise InvocationFailed(f"{profile.name}: cannot start {argv[0]}: {exc}") from exc
        started = time.monotonic()
        track.pid = proc.pid
        track.stage = "started"
        try:
            if on_start is not None:
                on_start(proc.pid)
            # Measured from the start of the process: nothing done between
            # starting it and waiting for it can extend its deadline.
            remaining = profile.timeout_seconds - (time.monotonic() - started)
            out, err = _exchange(proc, prompt.encode("utf-8"), max(0.0, remaining))
        except subprocess.TimeoutExpired:
            track.terminated = True
            track.contained = kill_group(proc)
            track.reaped = proc.returncode is not None
            if track.contained:
                outcome = f"process group {proc.pid} killed."
            elif sys.platform == "win32":
                outcome = (f"process {proc.pid} stopped; its descendants, if any, "
                           "were not and may still be running.")
            elif track.reaped:
                outcome = (f"process {proc.pid} is no longer running, but its "
                           "process group could not be stopped safely; its "
                           "descendants, if any, may still be running.")
            else:
                outcome = (f"process {proc.pid} could not be stopped safely; it "
                           "and its descendants may still be running.")
            raise AdapterTimeout(
                f"{profile.name} exceeded {profile.timeout_seconds}s; {outcome}"
            ) from None
        except BaseException:
            # Interrupted (Ctrl-C, a stop signal, an error in on_start): the
            # agent runs in its own process group, so it would otherwise keep
            # running orphaned. Stop it before letting the interruption through.
            track.terminated = True
            track.contained = kill_group(proc)
            track.reaped = proc.returncode is not None
            raise
        status_lost = False
        if sys.platform == "win32":
            track.unchecked = True
        else:
            # Collected by something other than this call: Popen will report
            # an exit status of 0 for it, whatever it really was.
            status_lost = proc.returncode is None and _peek(proc) == _LOST
            # The agent has exited and is still uncollected, so its group
            # number is still its own: stop whatever it left running there
            # before anything else is started.
            track.contained = kill_group(proc)
        if proc.returncode is None:
            proc.wait()  # it has exited; this only collects it
        track.reaped = True
        if status_lost:
            raise InvocationFailed(
                f"{profile.name}: the exit status of process {proc.pid} could not "
                "be collected, so its output is not trusted and what it started "
                "could not be checked.")
        stdout = out.decode("utf-8", errors="replace")
        stderr = err.decode("utf-8", errors="replace")
        if proc.returncode != 0:
            if session is not None and any(m in stderr or m in stdout
                                           for m in profile.session_lost_markers):
                raise SessionLost(f"{profile.name}: session {session} no longer exists.")
            raise InvocationFailed(
                f"{profile.name} exited {proc.returncode}: "
                f"{_failure_detail(stderr, stdout, profile=profile)}"
            )
        out_text = None
        if out_file is not None and out_file.is_file():
            out_text = out_file.read_text(encoding="utf-8", errors="replace")
        text, new_session = parse_output(profile, stdout, out_file_text=out_text)
        validated_records: tuple[tuple[str, bytes], ...] = ()
        if record_isolated:
            assert profile.isolation is not None
            if not _valid_session_id(new_session):
                raise InstructionLeak(
                    f"{profile.name}: isolation requires CLI to report a valid session id"
                )
            assert new_session is not None
            if session is not None and new_session != session:
                raise InstructionLeak(
                    f"{profile.name}: resumed session {session!r} returned different "
                    f"session id {new_session!r}"
                )
            validated_records = _verify_turn_record(
                profile.isolation,
                new_session,
                before_snapshot=before_snapshot,
                is_resume=(session is not None),
            )
            effective_session: str | None = new_session
            reported_session: str | None = new_session
        else:
            effective_session = new_session or session
            raw_reported = (
                _extract(profile.session, stdout, last=False)
                if profile.session.source != "none"
                else None
            )
            reported_session = (
                raw_reported if isinstance(raw_reported, str) and raw_reported else None
            )
        return AdapterResult(
            text=text,
            native_session=effective_session,
            returncode=proc.returncode,
            seconds=round(time.monotonic() - started, 3),
            stdout=stdout,
            reported_session=reported_session,
            validated_records=validated_records,
        )
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


_MAX_ERROR_JSON_SCAN_CHARS = 1_048_576
_MAX_ERROR_TEXT_SCAN_CHARS = 16_384

_FAILURE_CLASSES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "usage_limit",
        "quota exhausted or usage limit reached",
        re.compile(
            r"\b(?:usage\s+limit|weekly\s+limit|daily\s+limit|monthly\s+limit|"
            r"plan\s+limit|spending\s+limit|quota\s+(?:exhausted|exceeded|limit)|"
            r"out\s+of\s+(?:quota|credits)|credit\s+balance|hit\s+your\s+limit|"
            r"limit\s+reached)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "rate_limited",
        "rate limit exceeded",
        re.compile(
            r"\b(?:rate\s*[- ]?limit(?:ed|s)?|too\s+many\s+requests|"
            r"(?:http|status)\s*:?\s*429)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "auth_failed",
        "authentication or login failed",
        re.compile(
            r"\b(?:not\s+logged\s+in|login\s+required|sign\s+in\s+required|"
            r"please\s+sign\s+in|unauthorized|authentication\s+failed|"
            r"invalid\s+(?:api[\s_-]?key|token|credentials?)|token\s+expired|"
            r"oauth\s+(?:error|failed|expired)|(?:http|status)\s*:?\s*401)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "permission_denied",
        "permission or access denied",
        re.compile(
            r"\b(?:permission\s+denied|access\s+denied|forbidden|"
            r"not\s+authorized|(?:http|status)\s*:?\s*403)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "model_unavailable",
        "model or upstream service unavailable",
        re.compile(
            r"\b(?:overloaded|service\s+unavailable|temporarily\s+unavailable|"
            r"model\s+not\s+found|bad\s+gateway|(?:http|status)\s*:?\s*(?:502|503|529))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "network_error",
        "network or upstream connection failed",
        re.compile(
            r"\b(?:connection\s+(?:refused|reset|closed|timed\s+out)|"
            r"network\s+error|dns\s+(?:error|failed)|enotfound|econnrefused|"
            r"econnreset|etimedout|timed\s+out|timeout)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "invalid_request",
        "invalid CLI request or arguments",
        re.compile(
            r"\b(?:invalid\s+request|unknown\s+(?:option|flag)|"
            r"unrecognized\s+arguments?|context\s+(?:length|window)|"
            r"prompt\s+is\s+too\s+long|(?:http|status)\s*:?\s*400)\b",
            re.IGNORECASE,
        ),
    ),
)

def _classify_error_text(text: str) -> str | None:
    """Map diagnostic text to a fixed, allowlisted classification summary.

    Never echoes arbitrary CLI text into the returned string so prompts,
    replies, credentials, or account identifiers cannot leak into persistent
    alerts, audit records, or logs.
    """
    if not text:
        return None
    sample = (
        text
        if len(text) <= _MAX_ERROR_TEXT_SCAN_CHARS
        else text[: _MAX_ERROR_TEXT_SCAN_CHARS // 2]
        + "\n"
        + text[-(_MAX_ERROR_TEXT_SCAN_CHARS // 2) :]
    )
    for code, summary, pattern in _FAILURE_CLASSES:
        if pattern.search(sample):
            return f"{code}: {summary}"
    return None


def _extract_structured_error_texts(
    stdout: str, profile: Profile | None = None
) -> tuple[bool, list[str]]:
    """Extract candidate strings strictly from recognized error fields in JSON/JSONL stdout."""
    trimmed = stdout.strip()
    if not trimmed:
        return False, []
    if len(trimmed) > _MAX_ERROR_JSON_SCAN_CHARS:
        return trimmed.startswith("{"), []
    if profile is not None and profile.result.source == "stdout_jsonl":
        docs = _jsonl_events(trimmed)
    else:
        single = _json_document(trimmed)
        if isinstance(single, dict):
            docs = [single]
        else:
            docs = _jsonl_events(trimmed)
    if not docs:
        return False, []

    candidates: list[str] = []
    for obj in docs:
        err_val = obj.get("error")
        has_err_field = err_val not in (None, False, "", {}, [])
        is_error_obj = (
            bool(obj.get("is_error"))
            or obj.get("type") == "error"
            or has_err_field
            or (
                profile is not None
                and bool(profile.error_path)
                and bool(_resolve(obj, profile.error_path))
            )
        )
        if isinstance(err_val, str):
            candidates.append(err_val)
        elif isinstance(err_val, dict):
            for field in ("message", "type", "code", "reason"):
                val = err_val.get(field)
                if isinstance(val, str):
                    candidates.append(val)
        if is_error_obj:
            for field in ("result", "message", "subtype"):
                val = obj.get(field)
                if isinstance(val, str):
                    candidates.append(val)
            if profile is not None and profile.result.path:
                val = _resolve(obj, profile.result.path)
                if isinstance(val, str):
                    candidates.append(val)
    return True, candidates


def _failure_detail(stderr: str, stdout: str, *, profile: Profile | None = None) -> str:
    """Sanitized failure summary for a non-zero exit using allowlisted classifications only.

    Some CLIs in JSON output mode report errors (such as an exhausted usage
    limit or refused login) on stdout with an empty stderr. Raw stderr and raw
    stdout are never copied into the exception: only allowlisted classifications
    with fixed summaries are returned so prompts, replies, session IDs, and
    credentials cannot leak into delivery rows, audit records, alerts, or logs.
    """
    if stderr.strip():
        classified = _classify_error_text(stderr)
        if classified is not None:
            return classified
        return "unclassified_error: CLI exited with error (stderr omitted)"
    if stdout.strip():
        is_json, candidates = _extract_structured_error_texts(stdout, profile)
        if is_json:
            for candidate in candidates:
                classified = _classify_error_text(candidate)
                if classified is not None:
                    return classified
            if candidates:
                return "unclassified_error: CLI reported an error (stdout omitted)"
            return "unclassified_error: CLI exited with error (stdout omitted)"
        classified = _classify_error_text(stdout)
        if classified is not None:
            return classified
        return "unclassified_error: CLI exited with error (stdout omitted)"
    return "no_output: CLI exited without diagnostic output"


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
    if profile.observe and profile.observe.version_command:
        vexe = Path(profile.observe.version_command[0])
        if not vexe.is_file():
            problems.append(f"observe.version_command executable not found: {vexe}")
        elif os.name == "posix" and not os.access(vexe, os.X_OK):
            problems.append(f"observe.version_command executable is not executable: {vexe}")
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
    "Invocation",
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
    "list_profiles",
    "load_profile",
    "parse_output",
    "parse_profile",
    "probe",
    "process_start_time",
    "profiles_dir",
    "read_validated_session_records",
    "run",
    "session_record_paths",
    "verify_session_record",
    "wait_unreaped",
]
