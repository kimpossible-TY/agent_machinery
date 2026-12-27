"""Provider-agnostic JSON envelope primitives shared by every adapter.

This module is the single owner for error-envelope detection and
session-id extraction so adapter modules never import provider-specific
stream helpers (and vice versa).
"""
from __future__ import annotations

import json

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

    A truncated/malformed JSON-structured string (``extract_json_objects``
    fails closed with ``None`` and the string opens with ``{``/``[``) is
    also an error payload: callers must not fall through to a
    lower-priority key carrying a stale/valid result.
    """
    if not isinstance(value, str):
        return False
    objects = extract_json_objects(value)
    if objects is None:
        # Truncated/malformed JSON-structured payload anywhere in the
        # string -- behind a code fence, a prose prefix, or other
        # framing -- is an error payload, not a reason to fall through
        # to a lower-priority stale result. ``extract_json_objects``
        # only returns None for structured-looking openers, so mirror
        # its value-start test at the first opener instead of requiring
        # the opener to be the first character.
        brace = value.find("{")
        bracket = value.find("[")
        starts = [index for index in (brace, bracket) if index >= 0]
        if not starts:
            return False
        start = min(starts)
        idx = start + 1
        while idx < len(value) and value[idx].isspace():
            idx += 1
        if idx >= len(value):
            return True
        first = value[idx]
        return (
            first in ('"', "{", "[", "}", "]", "-", "t", "f", "n", "N", "I")
            or first.isdigit()
        )
    return bool(objects) and is_error_envelope(objects[-1])


def _contains_dict(value) -> bool:
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            return True
        if isinstance(item, list):
            stack.extend(item)
    return False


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


def extract_json_objects(text) -> list[dict] | None:
    """Decode top-level JSON objects from prose in order, failing closed.

    Truncated/malformed JSON-structured input, object-bearing top-level
    JSON arrays, and decoder recursion limits return ``None`` so callers
    never recover nested payloads from an error envelope or resurrect a
    superseded result. Plain prose braces/brackets such as ``{foo}``,
    ``[note]``, ``arr[0]`` or ``[]`` are skipped.
    """
    if not isinstance(text, str):
        return None
    decoder = json.JSONDecoder()
    objects: list[dict] = []
    pos = 0
    length = len(text)
    # Cached delimiter offsets: each find cursor only moves forward, so
    # scanning stays linear instead of rescanning for both delimiters (and
    # copying the remaining suffix) on every iteration.
    next_brace = text.find("{", 0)
    next_bracket = text.find("[", 0)
    brace_exhausted = next_brace < 0
    bracket_exhausted = next_bracket < 0
    while pos < length:
        if next_brace < pos and not brace_exhausted:
            next_brace = text.find("{", pos)
            brace_exhausted = next_brace < 0
        if next_bracket < pos and not bracket_exhausted:
            next_bracket = text.find("[", pos)
            bracket_exhausted = next_bracket < 0
        starts = [index for index in (next_brace, next_bracket) if index >= 0]
        if not starts:
            break
        start = min(starts)
        # In-place scan for the next non-whitespace character (no
        # slicing/copying of the remaining suffix). Only invoke the
        # decoder when the opener can actually begin a JSON value: prose
        # braces such as "{a}" would otherwise make raw_decode rescan the
        # suffix on every brace, restoring quadratic behaviour.
        idx = start + 1
        while idx < length and text[idx].isspace():
            idx += 1
        if idx >= length:
            return None
        first = text[idx]
        if text[start] == "{":
            if first in ("{", "["):
                return None
            if first not in ('"', "}"):
                pos = start + 1
                continue
        else:
            json_start = (
                first in ('"', "{", "[", "-", "]", "t", "f", "n", "N", "I",
                          "0", "1", "2", "3", "4", "5", "6", "7", "8", "9")
                or text.startswith("true", idx)
                or text.startswith("false", idx)
                or text.startswith("null", idx)
            )
            if not json_start:
                pos = start + 1
                continue
        try:
            value, end = decoder.raw_decode(text, start)
        except (ValueError, RecursionError):
            if text[start] == "[":
                # A JSON-looking bracket that failed to decode is a
                # truncated/malformed array, not prose -- unless it is a
                # complete primitive-only bracket expression (matching
                # ``]`` with no nested object), which prose such as
                # "[0, note]" may contain. Find the *matching* close
                # (nesting- and string-aware) in one forward pass: the
                # first ``]`` may close an inner array (``[[], ...]``)
                # or sit inside a string (``"a]b"``). An unterminated
                # array (EOF before the matching close) or one bearing
                # an object fails closed immediately, so nested scans
                # never rescan the suffix (linear time).
                depth = 1
                in_string = False
                escaped = False
                close = -1
                scan = start + 1
                while scan < length:
                    ch = text[scan]
                    if in_string:
                        if escaped:
                            escaped = False
                        elif ch == "\\":
                            escaped = True
                        elif ch == '"':
                            in_string = False
                    elif ch == '"':
                        in_string = True
                    elif ch == "{":
                        # An object anywhere inside a failed array makes
                        # it object-bearing: fail closed immediately
                        # instead of scanning to the matching close.
                        return None
                    elif ch == "[":
                        depth += 1
                    elif ch == "]":
                        depth -= 1
                        if depth == 0:
                            close = scan
                            break
                    scan += 1
                if close < 0:
                    return None
                pos = close + 1
                continue
            # A brace immediately followed by a quote or another structured
            # opener -- or by nothing -- is truncated JSON, not prose.
            # Skipping it would unwrap nested/stale objects.
            if first in ('"', "{", "["):
                return None
            pos = start + 1
            continue
        if isinstance(value, list):
            # Object-bearing arrays fail closed; primitive-only bracket
            # expressions are ordinary prose (footnotes, indexing) and are
            # skipped without invalidating surrounding structured results.
            if _contains_dict(value):
                return None
            pos = end
            continue
        if isinstance(value, dict):
            objects.append(value)
        pos = end
    return objects
