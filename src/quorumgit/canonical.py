"""Canonical JSON serialization and stable hashing.

Approval operations are hashed through this single implementation (via
``gate.operation_hash``) so their hashes are reproducible across processes
and time.

Conforms to RFC 8785 (JSON Canonicalization Scheme) under a restricted
profile: strings (without lone surrogates), booleans, null, integers within
+/-(2**53-1), arrays, and objects with string keys. The implementation is self-contained rather than
imported from a shared package: QuorumGit is independently distributable, and
a dependency for ~40 lines costs more than it saves. Conformance is proved
against committed vectors (tests/vectors/canonicalization.json), not against
another live implementation.

Compatibility with hashes produced by the previous implementation
(``json.dumps(sort_keys=True)``):

* Every in-profile payload whose object keys do not mix a BMP character at or
  above U+E000 with an astral character (above U+FFFF) at the same position
  canonicalizes byte-identically, so its ``operation_hash`` is unchanged.
  Object members are now ordered by UTF-16 code unit, as JCS requires, and the
  two collations differ only in that case.
* Out-of-profile payloads now raise :class:`CanonicalError` instead of being
  serialized. The previous implementation accepted floats (whose ``repr``
  differs from ECMAScript ``Number::toString``), integers beyond
  +/-(2**53-1), non-string keys, and ``NaN``, the last emitting a literal
  ``NaN`` token, which is not valid JSON, and hashing it anyway. An approval
  recorded with such an operation can no longer be matched or consumed; it
  fails closed.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

HASH_PATTERN = re.compile(r"^sha256:[a-f0-9]{64}$")

MAX_SAFE_INT = 2**53 - 1
MIN_SAFE_INT = -(2**53 - 1)


class CanonicalError(ValueError):
    """Payload cannot be canonicalized reproducibly under the RFC 8785 profile."""


def _utf16_order(key: str) -> bytes:
    """JCS member ordering: by UTF-16 code unit, not code point."""
    return key.encode("utf-16-be")


def _check_text(text: str, path: str, what: str) -> None:
    """JSON text is Unicode scalar values; a lone surrogate has no UTF-8 form."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise CanonicalError(
            f"{path}: {what} contains a lone surrogate "
            f"(U+{ord(text[exc.start]):04X}), which is not valid Unicode text"
        ) from None


def _prepare(value: Any, path: str = "$") -> Any:
    """Validate against the profile and impose JCS member order."""
    if isinstance(value, str):
        _check_text(value, path, "string")
        return value

    if value is None or isinstance(value, bool):
        return value  # bool first: it is an int subclass

    if isinstance(value, int):
        if not (MIN_SAFE_INT <= value <= MAX_SAFE_INT):
            raise CanonicalError(
                # The value itself is not echoed: str() of a very large int
                # raises ValueError (sys.set_int_max_str_digits), which would
                # escape callers that handle only CanonicalError.
                f"{path}: integer outside +/-(2**53-1) "
                f"({value.bit_length()} bits); JCS number formatting is not "
                f"guaranteed to agree beyond that range"
            )
        return value

    if isinstance(value, float):
        raise CanonicalError(
            f"{path}: floats are outside the profile — Python repr() and "
            f"ECMAScript Number::toString disagree on some doubles. Express "
            f"ratios as two integers."
        )

    if isinstance(value, (list, tuple)):
        # Array order is semantic and is preserved.
        return [_prepare(v, f"{path}[{i}]") for i, v in enumerate(value)]

    if isinstance(value, dict):
        for key in value:  # check before sorting; sorted() maps the key fn first
            if not isinstance(key, str):
                raise CanonicalError(
                    f"{path}: object keys must be strings, got "
                    f"{type(key).__name__}"
                )
            _check_text(key, path, "object key")  # _utf16_order would raise
        # Keys are quoted as JSON in the path, so "a.b", "a[0]", or a key with
        # a newline or control character cannot be mistaken for nesting.
        return {
            k: _prepare(value[k], f"{path}[{json.dumps(k)}]")
            for k in sorted(value, key=_utf16_order)
        }

    raise CanonicalError(f"{path}: unsupported type {type(value).__name__}")


def canonical_json(payload: dict[str, Any]) -> bytes:
    return json.dumps(
        _prepare(payload),
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=False,  # ordering already applied, in UTF-16 order
    ).encode("utf-8")


def stable_hash(payload: dict[str, Any]) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(payload)).hexdigest()
