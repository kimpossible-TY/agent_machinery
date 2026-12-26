"""Provider-agnostic JSON envelope primitives shared by every adapter.

This module is the single owner for error-envelope detection and
session-id extraction so adapter modules never import provider-specific
stream helpers (and vice versa).
"""
from __future__ import annotations

import json

from .utf8_safe import sanitize_utf8_value

SESSION_ID_KEYS = ("session_id", "sessionId", "sessionID", "thread_id", "threadId", "conversation_id", "conversationId")
SESSION_NESTED_KEYS = ("thread", "session", "conversation", "metadata")


def is_error_envelope(obj) -> bool:
    """Return True when a parsed JSON object explicitly signals an error.

    Single shared fail-closed contract for every adapter parser: an outer
    ``is_error: true`` / ``status: "error"`` envelope must never be unwrapped
    for its payload keys.
    """
    return isinstance(obj, dict) and (obj.get("is_error") is True or obj.get("status") == "error")


def extract_session_id_from_obj(obj) -> str | None:
    """Sanitized session-id extraction (single owner for all adapters)."""
    if not isinstance(obj, dict):
        return None
    for key in SESSION_ID_KEYS:
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return sanitize_utf8_value(val.strip())
    for nested_key in SESSION_NESTED_KEYS:
        nested = obj.get(nested_key)
        if isinstance(nested, dict):
            sid = extract_session_id_from_obj(nested)
            if sid:
                return sid
    return None


def extract_json_objects(text) -> list[dict] | None:
    """Decode top-level JSON objects from prose in order, failing closed.

    Truncated/malformed JSON-structured input, top-level JSON arrays, and
    decoder recursion limits return ``None`` so callers never recover nested
    payloads from an error envelope or resurrect a superseded result. Plain
    prose braces such as ``{foo}`` or ``[note]`` are skipped.
    """
    if not isinstance(text, str):
        return None
    decoder = json.JSONDecoder()
    objects: list[dict] = []
    pos = 0
    length = len(text)
    while pos < length:
        brace = text.find("{", pos)
        bracket = text.find("[", pos)
        starts = [index for index in (brace, bracket) if index >= 0]
        if not starts:
            break
        start = min(starts)
        try:
            value, end = decoder.raw_decode(text, start)
        except (ValueError, RecursionError):
            # A brace/bracket immediately followed by a quote or another
            # structured opener -- or by nothing -- is truncated JSON, not
            # prose. Skipping it would unwrap nested/stale objects.
            rest = text[start + 1:].lstrip()
            if not rest or rest[0] in ('"', "{", "["):
                return None
            pos = start + 1
            continue
        if isinstance(value, list):
            return None
        if isinstance(value, dict):
            objects.append(value)
        pos = end
    return objects
