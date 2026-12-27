"""Provider-agnostic JSON envelope primitives shared by every adapter.

This module is the single owner for error-envelope detection and
session-id extraction so adapter modules never import provider-specific
stream helpers (and vice versa).
"""
from __future__ import annotations

import json
import re

SESSION_ID_KEYS = ("session_id", "sessionId", "sessionID", "thread_id", "threadId", "conversation_id", "conversationId")
SESSION_NESTED_KEYS = ("thread", "session", "conversation", "metadata")


def is_error_envelope(obj) -> bool:
    """Return True when a parsed JSON object explicitly signals an error.

    Single shared fail-closed contract for every adapter parser: an outer
    ``is_error: true`` / ``status: "error"`` envelope must never be unwrapped
    for its payload keys.
    """
    return isinstance(obj, dict) and (obj.get("is_error") is True or obj.get("status") == "error")


def normalize_session_id(value) -> str | None:
    """Single session-id normalizer shared by every stream parser.

    Returns the *raw* stripped id: session attribution compares ids
    before any lossy sanitization, so distinct ids containing different
    lone surrogates never collapse into one another. Callers sanitize
    only at return/output boundaries.
    """
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def stringified_error_envelope(value) -> bool:
    """True when a JSON string's terminal decoded object is an error envelope.

    The scanner already distinguishes prose from malformed structured
    data, including when a malformed object follows a prose bracket.
    """
    if not isinstance(value, str):
        return False
    objects = extract_json_objects(value)
    return objects is None or (bool(objects) and is_error_envelope(objects[-1]))


def extract_session_id_from_obj(obj) -> str | None:
    """Raw session-id extraction (single owner for all adapters).

    Attribution must compare raw ids (see ``normalize_session_id``);
    sanitization happens only at return boundaries.
    """
    if not isinstance(obj, dict):
        return None
    for key in SESSION_ID_KEYS:
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for nested_key in SESSION_NESTED_KEYS:
        nested = obj.get(nested_key)
        if isinstance(nested, dict):
            sid = extract_session_id_from_obj(nested)
            if sid:
                return sid
    return None


_JSON_OPEN = re.compile(r"[{\[]")
_JSON_DELIMITER = re.compile(r'["\\{}\[\]]')
_ARRAY_LITERAL = re.compile(r"(?:true|false|null|NaN|Infinity)(?=[ \t\r\n,\]]|$)")


def _structured_end(text: str, start: int, *, array: bool) -> int | None:
    """Return the end of the candidate or reject an incomplete/object-bearing array."""
    depth = 1
    quoted = False
    escaped = -1
    for match in _JSON_DELIMITER.finditer(text, start + 1):
        char = match[0]
        if quoted:
            if match.start() == escaped:
                continue
            if char == "\\":
                escaped = match.start() + 1
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char == "{" and array:
            return None
        elif char in "{[":
            depth += 1
        elif char == "]" or (char == "}" and not array):
            depth -= 1
            if depth == 0:
                return match.end()
    return None


def extract_json_objects(text) -> list[dict] | None:
    """Read top-level objects in prose, rejecting broken JSON and object-bearing arrays."""
    if not isinstance(text, str):
        return None
    decoder = json.JSONDecoder()
    objects = []
    pos = 0
    while opener := _JSON_OPEN.search(text, pos):
        start = opener.start()
        pos = idx = opener.end()
        while idx < len(text) and text[idx].isspace():
            idx += 1
        if idx == len(text):
            return None
        first = text[idx]
        array = opener[0] == "["
        if array:
            if first not in '"{[-]0123456789' and not _ARRAY_LITERAL.match(text, idx):
                continue
        elif first in "{[":
            return None
        elif first not in '"}':
            continue
        end = _structured_end(text, start, array=array)
        if end is None:
            return None
        pos = end
        if array:
            continue
        try:
            # Only decode this span. A decoder error on the full text can
            # rescan the prefix for line/column information.
            value, _ = decoder.raw_decode(text[start:end])
        except (ValueError, RecursionError):
            return None
        objects.append(value)
    return objects
