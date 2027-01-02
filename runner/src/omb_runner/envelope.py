"""Provider-agnostic JSON envelope primitives shared by every adapter.

This module is the single owner for error-envelope detection,
session-id extraction, ordered envelope channel scanning, expected
result extraction, and ``\\n``-delimited JSONL framing so adapter
modules never import provider-specific stream helpers (and vice versa).
"""
from __future__ import annotations

import json
import re

from .utf8_safe import sanitize_utf8_value

SESSION_ID_KEYS = ("session_id", "sessionId", "sessionID", "thread_id", "threadId", "conversation_id", "conversationId")
SESSION_NESTED_KEYS = ("thread", "session", "conversation", "metadata")
WORKER_RESULT_KEYS = frozenset({"status", "changed_files", "commit_sha", "test_summary", "remaining_issues", "question"})
VERIFIER_RESULT_KEYS = frozenset({"role", "verdict", "findings", "checked_sha", "evidence", "unverified_items", "next_action"})


def decode_json_value(text: str):
    """Safely decode JSON text, returning None on syntax or recursion errors."""
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None


def decode_json_object(text: str) -> dict | None:
    """Safely decode a JSON object, returning None on errors or non-dict values."""
    value = decode_json_value(text)
    return value if isinstance(value, dict) else None


def iter_jsonl_objects(text: str):
    """Yield decoded JSON dicts from ``\\n``-framed JSONL, or None on framing errors.

    Uses ``split("\\n")`` rather than ``splitlines()`` so unescaped U+2028/U+2029
    separators inside valid JSON strings never split a record. Blank lines are
    skipped as framing; non-blank non-JSON/malformed/deeply-nested lines yield
    ``None`` so callers fail closed or reset prior state consistently.
    """
    for raw_line in text.split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        if not line.startswith("{"):
            yield None
            continue
        yield decode_json_object(line)


def looks_like_worker_result(obj) -> bool:
    return isinstance(obj, dict) and WORKER_RESULT_KEYS.issubset(obj.keys())


def looks_like_verifier_result(obj) -> bool:
    return isinstance(obj, dict) and VERIFIER_RESULT_KEYS.issubset(obj.keys())


def looks_like_expected_result(obj, result_kind: str = "worker") -> bool:
    if result_kind == "verifier":
        return looks_like_verifier_result(obj)
    return looks_like_worker_result(obj)


def extract_last_expected_result(value, result_kind: str = "worker") -> dict | None:
    """Return the last valid expected JSON dict in value, rejecting error envelopes."""
    if isinstance(value, dict):
        if is_error_envelope(value):
            return None
        return sanitize_utf8_value(value) if looks_like_expected_result(value, result_kind) else None
    if not isinstance(value, str) or not value:
        return None
    objects = extract_json_objects(value)
    if objects is None:
        return None
    last_match: dict | None = None
    for obj in objects:
        if is_error_envelope(obj):
            last_match = None
        elif looks_like_expected_result(obj, result_kind):
            last_match = obj
    return sanitize_utf8_value(last_match) if last_match is not None else None


def scan_envelope_channels(
    obj,
    keys: tuple[str, ...],
    candidate_fn,
    *,
    part=None,
    skip_part_keys: frozenset[str] = frozenset(),
    check_self_first: bool = False,
) -> tuple[dict | None, bool]:
    """Scan ordered ``(obj, part)`` payload channels with fail-closed error policy.

    Every channel in ``keys`` across ``(obj, part)`` is inspected for error
    envelopes (including stringified or truncated error payloads) even after a
    higher-priority channel produces a valid candidate, so conflicting error
    channels always fail closed across all adapters and stream parsers.
    """
    if not isinstance(obj, dict) or is_error_envelope(obj):
        return None, True
    if isinstance(part, dict) and is_error_envelope(part):
        return None, True
    sources = (obj, part) if isinstance(part, dict) else (obj,)
    candidate = candidate_fn(obj) if check_self_first else None
    for key in keys:
        for source in sources:
            if (source is part and key in skip_part_keys) or key not in source:
                continue
            value = source[key]
            if is_error_envelope(value) or stringified_error_envelope(value):
                return None, True
            if candidate is None:
                candidate = candidate_fn(value)
    if candidate is None and not check_self_first:
        candidate = candidate_fn(obj)
    return candidate, False


def extract_expected_from_envelope(
    obj: dict,
    keys: tuple[str, ...],
    result_kind: str = "worker",
) -> dict | None:
    """Extract the expected result dict from obj or its ordered payload keys."""
    part = obj.get("part") if isinstance(obj, dict) else None
    candidate, has_error = scan_envelope_channels(
        obj,
        keys,
        lambda val: extract_last_expected_result(val, result_kind),
        part=part,
        check_self_first=True,
    )
    if has_error:
        return None
    return sanitize_utf8_value(candidate) if candidate is not None else None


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


def initial_session_id(path) -> str | None:
    """Recover the opening session record if it fell outside the result tail."""
    with path.open("rb") as stream:
        header = stream.read(65536).rpartition(b"\n")[0]
    for event in iter_jsonl_objects(header.decode("utf-8", "replace")):
        sid = extract_session_id_from_obj(event)
        if sid:
            return sanitize_utf8_value(sid)
    return None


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
_NUMBERED_PROSE_LABEL = re.compile(r"-?[0-9]+[.:](?=[ \t])")


def _structured_end(text: str, start: int, *, array: bool) -> int | None:
    """Locate the end of a JSON candidate; object-bearing arrays fail closed."""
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


def _bracket_prose_span(text: str, start: int) -> tuple[int | None, bool]:
    """Scan a non-JSON bracket span from ``start``.

    Returns ``(end, has_structured_object)``. ``end`` is the index after the
    matching ``]`` (or None when truncated); ``has_structured_object`` is True
    when the span contains an object candidate that starts like JSON
    (``{"`` or ``{}``). Prose braces such as ``{path}`` and numbered labels
    are not object candidates, so ordinary descriptions remain skippable while
    malformed array wrappers fail closed instead of promoting nested reports.
    """
    bracket_depth = 0
    quoted = False
    escaped = -1
    has_object = False
    n = len(text)
    idx = start
    while idx < n:
        char = text[idx]
        if quoted:
            if idx == escaped:
                idx += 1
                continue
            if char == "\\":
                escaped = idx + 1
            elif char == '"':
                quoted = False
            idx += 1
            continue
        if char == '"':
            quoted = True
        elif char == "[":
            bracket_depth += 1
        elif char == "]":
            bracket_depth -= 1
            if bracket_depth == 0:
                return idx + 1, has_object
        elif char == "{":
            look = idx + 1
            while look < n and text[look].isspace():
                look += 1
            if look < n and text[look] in '"}':
                has_object = True
        idx += 1
    return None, has_object


def _is_unquoted_key_colon_wrapper(text: str, idx: int) -> bool:
    """Return True for the prefix of an unquoted key-colon brace wrapper.

    The explicit grammar after a non-JSON ``{`` (with optional whitespace
    already skipped to ``idx``) is: one or more key characters, optional
    whitespace, then ``:``. A key character is any non-whitespace character
    other than a JSON delimiter (``{}[]",:``). Wrappers such as ``{draft:``
    and ``{ draft :`` are malformed structured wrappers and fail closed;
    every other non-JSON ``{`` is ordinary prose punctuation.
    """
    n = len(text)
    start = idx
    while idx < n:
        char = text[idx]
        if char.isspace() or char in '{}[]",:':
            break
        idx += 1
    if idx == start:
        return False
    while idx < n and text[idx].isspace():
        idx += 1
    return idx < n and text[idx] == ':'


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
            # Numbered labels like [1. {path}] and other non-JSON bracket
            # spans share one context rule: ordinary prose braces are skipped
            # as a whole, while any object-bearing span fails closed so it
            # cannot promote nested or following reports to top-level results.
            numbered_prose = _NUMBERED_PROSE_LABEL.match(text, idx) is not None
            if numbered_prose or (
                first not in '"{[-]0123456789' and not _ARRAY_LITERAL.match(text, idx)
            ):
                end, has_object = _bracket_prose_span(text, start)
                if has_object:
                    return None
                if end is None:
                    return objects
                pos = end
                continue
        elif first in "{[":
            return None
        elif first not in '"}':
            # A bare key followed by a colon marks a malformed unquoted
            # wrapper (open or closed) and fails closed so nested reports are
            # never promoted. Otherwise the opening brace is standalone prose
            # punctuation; skip only that character and keep scanning linearly.
            if _is_unquoted_key_colon_wrapper(text, idx):
                return None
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
