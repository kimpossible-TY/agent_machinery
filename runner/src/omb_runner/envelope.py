"""Provider-agnostic JSON envelope primitives shared by every adapter.

This module is the single owner for error-envelope detection and
session-id extraction so adapter modules never import provider-specific
stream helpers (and vice versa).
"""
from __future__ import annotations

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
