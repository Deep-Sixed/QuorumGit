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
  hold no file or directory named in ``forbid`` (outside ``ignore``), no
  directory symlinks, no unreadable subtrees, and no inherited forbidden
  files in ancestor directories of the working directory;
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
"""

from __future__ import annotations

import glob
import hashlib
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
_SESSION_ID = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_-]|\.(?!\.)){0,127}$")

RESULT_SOURCES = ("stdout_json", "stdout_jsonl", "out_file")
SESSION_SOURCES = ("stdout_json", "stdout_jsonl", "none")
MAX_TIMEOUT_SECONDS = 24 * 60 * 60
KILL_GRACE_SECONDS = 5.0
MAX_RECORD_BYTES = 64 * 1024 * 1024  # 64 MiB bounded record inspection cap
_READ_CHUNK_BYTES = 64 * 1024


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


@dataclass(frozen=True)
class AdapterResult:
    text: str
    native_session: str | None
    returncode: int
    seconds: float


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
               "prompt", "env", "result", "session", "session_lost", "isolation"}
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


def _isolation(name: str, table: Any, env_set: Mapping[str, str],
               session: Extraction) -> Isolation:
    if not isinstance(table, dict):
        raise ProfileError(f"Profile {name}: [isolation] must be a table.")
    unknown = set(table) - {"home", "forbid", "ignore", "records", "record_forbid"}
    if unknown:
        raise ProfileError(f"Profile {name}: [isolation] has unknown keys {sorted(unknown)}")
    home = table.get("home")
    if (
        not isinstance(home, str)
        or not home
        or "\x00" in home
        or "~" in home
        or "$" in home
        or ".." in Path(home).parts
        or not os.path.isabs(home)
    ):
        raise ProfileError(
            f"Profile {name}: isolation.home must be a literal absolute path "
            "without '~', '$', or '..'."
        )
    norm_home = os.path.normpath(home)
    norm_env_values = {os.path.normpath(v) for v in env_set.values()}
    if norm_home not in norm_env_values:
        raise ProfileError(
            f"Profile {name}: isolation.home must be the directory the CLI is "
            "pointed at, so it must also be a value in env.set."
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


# ---------------------------------------------------------------- isolation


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


def _scan_tree(
    root: Path,
    forbid: tuple[str, ...],
    ignore: tuple[str, ...],
    *,
    context: str,
) -> list[str]:
    """Fail-closed scan under root for forbidden names, directory symlinks, and unreadable dirs."""
    problems: list[str] = []
    skip = {Path(os.path.normpath(i)) for i in ignore}
    forbid_set = set(forbid)

    # Check ignored subtree roots and their ancestors for symlink redirection.
    for ign in sorted(skip):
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
            if stat.S_ISLNK(st.st_mode):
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
            try:
                st = os.lstat(full)
            except OSError:
                problems.append(f"unreadable entry in {context}: {entry_rel}")
                continue
            is_link = stat.S_ISLNK(st.st_mode)
            if d in forbid_set and entry_rel not in skip:
                problems.append(f"instruction file in {context}: {entry_rel}")
            if is_link:
                problems.append(f"directory symlink in {context}: {entry_rel}")
                continue
            if entry_rel not in skip:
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
            if f in forbid_set:
                problems.append(f"instruction file in {context}: {entry_rel}")
            elif stat.S_ISLNK(st.st_mode):
                # Allow documented regular-file login symlinks (e.g. auth.json),
                # but never allow a symlink pointing to a directory.
                try:
                    target_st = os.stat(full)
                except OSError:
                    target_st = None
                if target_st is not None and stat.S_ISDIR(target_st.st_mode):
                    problems.append(f"directory symlink in {context}: {entry_rel}")

    return sorted(set(problems))


def _scan_workdir_ancestors(workdir: Path, forbid: tuple[str, ...]) -> list[str]:
    """Non-recursively check ancestor directories of workdir for inherited instruction files."""
    problems: list[str] = []
    seen: set[Path] = set()
    ancestors: list[Path] = []
    for base in (Path(os.path.abspath(workdir)), workdir.resolve()):
        for parent in base.parents:
            if parent not in seen:
                seen.add(parent)
                ancestors.append(parent)
    for anc in ancestors:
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
    if stat.S_ISLNK(home_st.st_mode):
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
            if stat.S_ISLNK(wd_st.st_mode):
                problems.append(f"working directory must not be a symlink: {workdir}")
            elif stat.S_ISDIR(wd_st.st_mode):
                problems.extend(
                    _scan_tree(workdir, iso.forbid, (), context="working directory")
                )
        problems.extend(_scan_workdir_ancestors(workdir, iso.forbid))
    return problems


@dataclass(frozen=True)
class _FileSnap:
    dev: int
    ino: int
    size: int
    mtime_ns: int
    ctime_ns: int
    sha256: bytes | None = None


def _validate_record_path(home: Path, rel_str: str) -> Path:
    """Validate home and every path component down to a regular record file."""
    try:
        home_st = os.lstat(home)
    except OSError as exc:
        raise InstructionLeak(f"isolation: cannot inspect home {home}: {exc}") from exc
    if stat.S_ISLNK(home_st.st_mode) or not stat.S_ISDIR(home_st.st_mode):
        raise InstructionLeak(f"isolation: invalid home directory {home}")
    owner_probs = _posix_owner_mode_problems(home_st, home, "isolation home")
    if owner_probs:
        raise InstructionLeak("isolation: " + "; ".join(owner_probs))
    # Inside a chmod-700 home no group member can traverse, so allow default
    # Linux UPG umask (0002) group-write bits on CLI-created children; if the
    # home itself is group-traversable, reject group-writable children too.
    child_reject_group_write = bool(home_st.st_mode & stat.S_IXGRP)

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
        if stat.S_ISLNK(st.st_mode):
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
    if stat.S_ISLNK(leaf_st.st_mode):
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
    """Open regular record defensively, read bounded chunks with overlap, verify identity."""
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

    try:
        st_before = os.fstat(fd)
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

        st_after = os.fstat(fd)
        try:
            st_path = os.lstat(path)
        except OSError as exc:
            raise InstructionLeak(
                f"isolation: session record vanished during verification: {path.name}"
            ) from exc
        if (
            (st_before.st_dev, st_before.st_ino) != (st_after.st_dev, st_after.st_ino)
            or (st_before.st_dev, st_before.st_ino) != (st_path.st_dev, st_path.st_ino)
            or st_after.st_size != total
        ):
            raise InstructionLeak(
                f"isolation: session record changed during verification: {path.name}"
            )
    finally:
        os.close(fd)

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


def _inspect_jsonl_record(
    path: Path, data: bytes, markers: tuple[str, ...], session: str
) -> None:
    """Bounded structural & decoded-string check for JSONL session records."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InstructionLeak(
            f"isolation: session record {path.name} is not valid UTF-8 JSONL"
        ) from exc

    def _scan_node(node: Any, line_no: int) -> None:
        if isinstance(node, dict):
            if "agents_md" in node:
                val = node["agents_md"]
                if val not in ({}, None, "", []):
                    raise InstructionLeak(
                        f"isolation: session {session} loaded host instructions "
                        f"(non-empty agents_md in {path.name}:{line_no}); reply discarded"
                    )
            for v in node.values():
                _scan_node(v, line_no)
        elif isinstance(node, list):
            for item in node:
                _scan_node(item, line_no)
        elif isinstance(node, str):
            hits = [m for m in markers if m in node]
            if hits:
                raise InstructionLeak(
                    f"isolation: session {session} loaded host instructions "
                    f"(decoded markers {hits} in {path.name}:{line_no}); reply discarded"
                )

    parsed_lines = 0
    for line_no, raw_line in enumerate(text.splitlines(), 1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except ValueError as exc:
            raise InstructionLeak(
                f"isolation: malformed JSONL in session record {path.name}:{line_no}"
            ) from exc
        if not isinstance(obj, dict):
            raise InstructionLeak(
                f"isolation: non-object JSONL entry in session record {path.name}:{line_no}"
            )
        parsed_lines += 1
        _scan_node(obj, line_no)
    if parsed_lines == 0:
        raise InstructionLeak(f"isolation: empty JSONL session record: {path.name}")


def _resolve_record_set(iso: Isolation, session: str) -> tuple[tuple[str, Path], tuple[str, Path] | None]:
    """Find exactly one primary logical record plus zero or one matching -wal sidecar."""
    matched: set[str] = set()
    for pattern in iso.records:
        resolved = pattern.replace("{session}", glob.escape(session))
        for rel in glob.glob(resolved, root_dir=iso.home):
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
    """Capture pre-invocation metadata and bounded digest for existing candidate records."""
    if not iso.records or not iso.home.is_dir():
        return {}
    token = glob.escape(requested_session) if requested_session is not None else "*"
    snaps: dict[str, _FileSnap] = {}
    for pattern in iso.records:
        resolved = pattern.replace("{session}", token)
        for rel in glob.glob(resolved, root_dir=iso.home):
            norm_rel = os.path.normpath(rel)
            if norm_rel in snaps:
                continue
            full = iso.home / norm_rel
            try:
                st = os.lstat(full)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            digest: bytes | None = None
            if st.st_size <= MAX_RECORD_BYTES:
                try:
                    flags = (
                        os.O_RDONLY
                        | getattr(os, "O_NOFOLLOW", 0)
                        | getattr(os, "O_NONBLOCK", 0)
                        | getattr(os, "O_BINARY", 0)
                    )
                    fd = os.open(full, flags)
                    try:
                        fst = os.fstat(fd)
                        if stat.S_ISREG(fst.st_mode) and fst.st_size <= MAX_RECORD_BYTES:
                            h = hashlib.sha256()
                            seen = 0
                            while True:
                                chunk = os.read(fd, _READ_CHUNK_BYTES)
                                if not chunk:
                                    break
                                seen += len(chunk)
                                if seen > MAX_RECORD_BYTES:
                                    h = None
                                    break
                                h.update(chunk)
                            if h is not None:
                                digest = h.digest()
                    finally:
                        os.close(fd)
                except OSError:
                    digest = None
            snaps[norm_rel] = _FileSnap(
                dev=st.st_dev,
                ino=st.st_ino,
                size=st.st_size,
                mtime_ns=st.st_mtime_ns,
                ctime_ns=st.st_ctime_ns,
                sha256=digest,
            )
    return snaps


def _verify_turn_record(
    iso: Isolation,
    session: str | None,
    *,
    before_snapshot: Mapping[str, _FileSnap] | None = None,
    is_resume: bool = False,
    max_bytes: int = MAX_RECORD_BYTES,
) -> None:
    if not iso.records:
        return
    if not _valid_session_id(session):
        raise InstructionLeak("isolation: no usable session id to check the record")
    assert session is not None
    (primary_rel, primary_path), wal_entry = _resolve_record_set(iso, session)

    entries: list[tuple[str, Path]] = [(primary_rel, primary_path)]
    if wal_entry is not None:
        entries.append(wal_entry)

    home_st = os.lstat(iso.home)
    child_reject_group_write = bool(home_st.st_mode & stat.S_IXGRP) if os.name == "posix" else True

    after_snaps: dict[str, _FileSnap] = {}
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

    if before_snapshot is not None:
        if not is_resume:
            if primary_rel in before_snapshot:
                raise InstructionLeak(
                    f"isolation: fresh session {session} claimed pre-existing record "
                    f"{primary_path.name}"
                )
        else:
            updated = any(
                (rel not in before_snapshot) or (after_snaps[rel] != before_snapshot[rel])
                for rel in after_snaps
            )
            if not updated:
                raise InstructionLeak(
                    f"isolation: session {session} record was not updated during resumed turn"
                )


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


def _extract_session_strict(extraction: Extraction, stdout: str) -> str | None:
    """Strictly extract a string session id; reject non-strings and conflicting JSONL ids."""
    assert extraction.path is not None
    if extraction.source == "stdout_json":
        value = _resolve(_json_document(stdout), extraction.path)
        if value is None:
            return None
        if not isinstance(value, str):
            raise InstructionLeak(
                f"isolation: session id must be a string, got {type(value).__name__}"
            )
        return value
    events = _matching(_jsonl_events(stdout), extraction.match)
    found: list[str] = []
    for event in events:
        value = _resolve(event, extraction.path)
        if value is None:
            continue
        if not isinstance(value, str):
            raise InstructionLeak(
                f"isolation: session id must be a string, got {type(value).__name__}"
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
        strict = profile.isolation is not None and bool(profile.isolation.records)
        if strict:
            session = _extract_session_strict(profile.session, stdout)
        else:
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
                f"{profile.name} exited {proc.returncode}: {stderr.strip()[-500:]}"
            )
        out_text = None
        if out_file is not None and out_file.is_file():
            out_text = out_file.read_text(encoding="utf-8", errors="replace")
        text, new_session = parse_output(profile, stdout, out_file_text=out_text)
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
            _verify_turn_record(
                profile.isolation,
                new_session,
                before_snapshot=before_snapshot,
                is_resume=(session is not None),
            )
            effective_session: str | None = new_session
        else:
            effective_session = new_session or session
        return AdapterResult(
            text=text,
            native_session=effective_session,
            returncode=proc.returncode,
            seconds=round(time.monotonic() - started, 3),
        )
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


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
    "InstructionLeak",
    "InvocationFailed",
    "Isolation",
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
    "verify_session_record",
]
