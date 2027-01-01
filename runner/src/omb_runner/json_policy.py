"""Shared surrogate-safe JSON text and depth-bounded JSON loader policy.

This module is deliberately stdlib-only so the standalone live validation
runner can load it directly by file path without importing model_selector
before its target pinning boundary.  catalog_schema re-exports these helpers
as the single policy owner for the package.
"""
import codecs
import hashlib
import json


class InvalidInput(ValueError):
    pass


def json_text(value, *, indent=None, sort_keys=False, separators=None,
              allow_nan=True) -> str:
    """JSON text that safely round-trips any surrogate code points.

    Valid text keeps the historical ensure_ascii=False form. Values
    carrying surrogates (surrogateescape paths or lone surrogates)
    fall back to ASCII \\uXXXX escaping, which json.loads restores
    exactly and which is legal UTF-8 for strict readers and SQLite
    TEXT columns. The fallback is injective: surrogateescape text is
    never collapsed to the valid UTF-8 bytes it would decode to.
    """
    kwargs = {"indent": indent, "sort_keys": sort_keys,
              "separators": separators, "allow_nan": allow_nan}
    text = json.dumps(value, ensure_ascii=False, **kwargs)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        text = json.dumps(value, ensure_ascii=True, **kwargs)
    return text


def canonical_json_bytes(value, **kwargs) -> bytes:
    """UTF-8 bytes of :func:`json_text`; safe for any surrogate input."""
    return json_text(value, **kwargs).encode("utf-8")


def json_digest(value, **kwargs) -> str:
    """SHA-256 of the canonical JSON bytes (single surrogate-safe owner)."""
    return hashlib.sha256(canonical_json_bytes(value, **kwargs)).hexdigest()


MAX_JSON_DEPTH = 100


def _normalize_json_text(data):
    """Decode bytes once with the same encoding detection as json.loads.

    A UTF-8 BOM is rejected (matching the str loader, which refuses it)
    rather than silently stripped. The decoded str is used for both the
    depth scan and parsing so the scanner and decoder always agree on
    character boundaries across UTF-8/16/32 inputs.
    """
    if isinstance(data, str):
        return data
    if isinstance(data, (bytes, bytearray)):
        raw = bytes(data)
        if raw.startswith(codecs.BOM_UTF8):
            raise InvalidInput("invalid_json_encoding")
        return raw.decode(json.detect_encoding(raw), "surrogatepass")
    raise TypeError("json depth scan requires str or bytes")


def check_json_depth(data, max_depth=MAX_JSON_DEPTH) -> None:
    """Iteratively bound {} / [] nesting depth in raw JSON text.

    Python 3.14+/3.15's C decoder can decode 12,000-deep containers
    without RecursionError, so catching RecursionError from json.loads
    is not a depth bound. This scan respects JSON strings/escapes and
    runs before json.loads on every version.
    """
    if type(max_depth) is not int or max_depth < 1:
        raise InvalidInput("invalid_json_depth_limit")
    text = _normalize_json_text(data)
    depth = 0
    in_string = False
    escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            depth += 1
            if depth > max_depth:
                raise InvalidInput("json_too_deeply_nested")
        elif ch in "}]":
            if depth:
                depth -= 1


def json_loads_bounded(data, *, object_pairs_hook=None, parse_constant=None,
                       max_depth=MAX_JSON_DEPTH):
    """Single-owner depth-bounded JSON loader for model_selector."""
    text = _normalize_json_text(data)
    check_json_depth(text, max_depth=max_depth)
    kwargs = {}
    if object_pairs_hook is not None:
        kwargs["object_pairs_hook"] = object_pairs_hook
    if parse_constant is not None:
        kwargs["parse_constant"] = parse_constant
    return json.loads(text, **kwargs)
