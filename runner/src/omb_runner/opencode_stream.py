"""OpenCode JSONL framing, shared stream reducer, and provider diagnostics."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import json
from pathlib import Path
import re
import time

from .envelope import (
    SESSION_ID_KEYS,
    SESSION_NESTED_KEYS,
    decode_json_value,
    extract_json_objects,
    extract_last_expected_result,
    extract_session_id_from_obj,
    is_error_envelope,
    normalize_session_id,
    scan_envelope_channels,
    stringified_error_envelope,
)
from .utf8_safe import sanitize_utf8_value

__all__ = [
    "TAIL_BYTES", "MAX_PARSE_STDOUT_BYTES", "INCOMPLETE_LOG", "RESET_EVENT_TYPES", "ENVELOPE_KEYS",
    "decode_event_line", "as_object", "event_kind", "has_response_text",
    "response_message_id", "message_id_string",
    "part_id_of", "response_key", "find_structured_payload",
    "finishes_response", "is_diagnostic_event",
    "classify_single_envelope", "parse_single_envelope",
    "extract_single_json_object", "StreamStepResult", "OpenCodeStreamReducer",
    "parse_envelope_output", "worker_output",
    "plain_diagnostics", "read_tail", "diagnostic_tail", "is_child_line",
    "consume_oversized_line_is_child",
    "extract_session_id_from_obj", "is_error_envelope", "EarlyDiagnosticBuffer",
    "normalize_session_id", "stringified_error_envelope",
]

TAIL_BYTES = 65536
MAX_PARSE_STDOUT_BYTES = 16 * 1024 * 1024
INCOMPLETE_LOG = "OpenCode log incomplete or over limit"
ENVELOPE_KEYS = ("structured_output", "structuredOutput", "text", "content", "message", "result", "data")

# Event kinds that start a new step/turn or otherwise invalidate any prior
# response text. Shared by every OpenCode parser via OpenCodeStreamReducer.
RESET_EVENT_TYPES = frozenset(
    {"step_start", "tool_use", "tool_call", "tool_result", "tool",
     "retry", "error", "turn.failed", "turn.started", "assistant"}
)


def decode_event_line(raw: bytes) -> dict | None:
    """Return an event, skip plain CLI notices, or reject a malformed event."""
    if not raw.lstrip().startswith(b"{"):
        return None
    obj = json.loads(raw)
    if not isinstance(obj, dict):
        raise ValueError("OpenCode JSONL event must be a JSON object")
    return obj


def as_object(value) -> dict:
    return value if isinstance(value, dict) else {}


def event_kind(obj) -> str | None:
    if not isinstance(obj, dict):
        return None
    kind = obj.get("type")
    return kind if isinstance(kind, str) else None


def has_response_text(text) -> bool:
    return isinstance(text, str) and bool(text.strip())


class EarlyDiagnosticBuffer:
    """Bounded pre-parent diagnostic buffer with O(1) size tracking.

    Once the tracked size exceeds the limit only the most recent entry is
    retained, without rescanning the whole list on every append.
    """

    def __init__(self, limit: int):
        self.limit = limit
        self.items: list[tuple] = []
        self.size = 0

    def append(self, sid, text: str, kind):
        self.items.append((sid, text, kind))
        self.size += len(text)
        if self.size > self.limit:
            self.items = self.items[-1:]
            self.size = len(self.items[0][1]) if self.items else 0

    def clear(self):
        self.items = []
        self.size = 0

    def matching(self, parent, *, include_unattributed=True):
        """Entries attributable to parent (or unattributed); clears buffer."""
        result = [
            (text, kind) for sid, text, kind in self.items
            if sid == parent or (include_unattributed and sid is None)
        ]
        self.clear()
        return result

    def texts(self):
        return [text for _, text, _ in self.items]

    def __bool__(self):
        return bool(self.items)


def response_message_id(event, part):
    """Return a hashable tracking key distinguishing message identities.

    Categories never collapse into one another:
    - a non-empty string (including literal ``"_default"``) keys as
      ``("str", value)`` and matches only the identical string;
    - a messageID absent from both part and event keys as
      ``("absent",)``, so two missing ids stay compatible with each
      other (legacy streams) but never certify a literal
      ``"_default"`` message;
    - an explicitly present but invalid messageID fails closed: each
      call returns a fresh sentinel that equals nothing else (not a
      valid event id, not missing, not another malformed id), and a
      malformed part id never falls back to the event id. In
      particular two explicit JSON ``null`` ids must never complete a
      response. An empty-string part id is the one legacy exception:
      it keeps the part->event fallback to a valid event id (and keys
      as ``("empty",)`` only when no valid id exists anywhere).
    """
    fallback = None
    for source in (part, event):
        if not isinstance(source, dict) or "messageID" not in source:
            continue
        value = source.get("messageID")
        if isinstance(value, str) and value:
            return ("str", value)
        if isinstance(value, str):  # empty string: legacy fallback
            if fallback is None:
                fallback = ("empty",)
            continue
        return ("malformed", object())
    return fallback if fallback is not None else ("absent",)


def message_id_string(key) -> str | None:
    """The real string message id for a tracking key, else None.

    Only an actual string id (including literal ``"_default"``) is
    reported; missing/malformed ids are ``None`` so they can never
    collide with a transcript message whose id is ``"_default"``.
    """
    if isinstance(key, tuple) and len(key) == 2 and key[0] == "str" and isinstance(key[1], str) and key[1]:
        return key[1]
    return None


def part_id_of(part):
    if isinstance(part, dict):
        pid = part.get("id")
        if isinstance(pid, str):
            return pid
    return None


def response_key(event, part):
    """Full (message key, part id) tracking key for an event/part pair."""
    return (response_message_id(event, part), part_id_of(part))


def find_structured_payload(event, part, candidate_fn):
    """Find the first valid payload, provided no channel signals an error.

    Delegates to ``envelope.scan_envelope_channels`` so OpenCode and sibling
    adapters share a single fail-closed channel-scanning policy. Part text is
    assembled separately so its fragments are never mistaken for envelopes.
    """
    return scan_envelope_channels(
        event,
        ENVELOPE_KEYS,
        candidate_fn,
        part=part,
        skip_part_keys=frozenset({"text"}),
        check_self_first=False,
    )


def finishes_response(event, message_id):
    part = event.get("part")
    if part is None:
        finish = event
    elif isinstance(part, dict):
        finish = part
    else:
        return False
    # Per-key fallback (part first, then top-level event): a part carrying a
    # reason decides by it, while a part without one inherits event["reason"].
    if isinstance(part, dict) and "reason" in part:
        reason = part.get("reason")
    else:
        reason = event.get("reason")
    return reason == "stop" and response_message_id(event, finish) == message_id


def is_diagnostic_event(event, *, failed=False) -> bool:
    """Treat message-only notices and explicit error envelopes as diagnostics."""
    if not isinstance(event, dict):
        return False
    if is_error_envelope(event):
        return True
    kind = event_kind(event)
    # Only a genuinely typeless event (absent or explicit-null ``type``)
    # can be a message-only diagnostic. A malformed non-string type
    # (list/dict/int) or an empty-string type is a broken event kind,
    # never a provider diagnostic attributable to the parent session.
    typeless = event.get("type") is None
    return kind in ("error", "retry") or (
        typeless and (event.get("error") or (failed and event.get("message")))
    )


def classify_single_envelope(envelope, *, failed=False) -> str:
    """Typed single events cannot establish completion."""
    if not isinstance(envelope, dict):
        return "incomplete"
    if is_diagnostic_event(envelope, failed=failed):
        return "diagnostic"
    if envelope.get("type") is not None:
        return "incomplete"
    return "legacy"


def parse_single_envelope(text, *, failed=False) -> tuple[str, dict | None]:
    """Parse a whole-output single JSON envelope and classify it once."""
    envelope = decode_json_value(text)
    if not isinstance(envelope, dict):
        return "invalid", None
    return classify_single_envelope(envelope, failed=failed), envelope


def extract_single_json_object(text) -> dict | None:
    """Return the sole top-level JSON object in prose, or None.

    Prose (including brackets/braces that are not valid JSON) around the
    object is ignored. A decoded JSON array, or more than one decoded
    top-level object, is rejected by structure rather than by scanning the
    surrounding prose for bracket characters.
    """
    if not isinstance(text, str):
        return None
    objects = extract_json_objects(text)
    if objects is None or len(objects) != 1:
        return None
    return objects[0]


# ---------------------------------------------------------------------------
# Streaming top-level JSON object session scanner (fail-closed attribution)
# ---------------------------------------------------------------------------

_WS_SCAN_RE = re.compile(rb"[^ \t\r\n]")
_STR_SCAN_RE = re.compile(rb'["\\]')
_DELIM_SCAN_RE = re.compile(rb'["{}\[\]]')
_SCALAR_END_RE = re.compile(rb"[ \t\r\n,}]")
_JSON_NUM_RE = re.compile(rb"^-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?$")
_JSON_LITERALS = frozenset({b"true", b"false", b"null", b"NaN", b"Infinity", b"-Infinity"})
_TOP_SESSION_KEYS = frozenset(SESSION_ID_KEYS)
_NESTED_SESSION_KEYS = frozenset(SESSION_NESTED_KEYS)
_MAX_KEY_BYTES = 128
_MAX_SID_VALUE_BYTES = 4096
_MAX_NESTED_BYTES = 16384
_MAX_SCALAR_BYTES = 128
_MAX_SKIP_DEPTH = 1024


class _TopLevelSessionScanner:
    """Linear-time, O(1)-memory top-level JSON object session scanner.

    Reads an entire JSON object line (possibly chunked across megabytes)
    without buffering large payload fields, collecting all top-level
    ``SESSION_ID_KEYS`` and bounded ``SESSION_NESTED_KEYS`` objects with
    ``json.loads`` duplicate-key semantics. Only a complete, cleanly closed
    JSON object can prove foreign-session attribution; truncated, corrupt,
    or ambiguous records always fail closed (return False).
    """

    __slots__ = (
        "state", "fields", "uncertain_nested", "current_key",
        "buf", "buf_limit", "escaped", "in_str", "stack",
    )

    def __init__(self):
        self.state = "START"
        self.fields: dict[str, object] = {}
        self.uncertain_nested = False
        self.current_key: str | None = None
        self.buf: bytearray | None = None
        self.buf_limit = 0
        self.escaped = False
        self.in_str = False
        self.stack: list[int] = []

    def _fail(self):
        self.state = "INVALID"

    def _skip_ws(self, chunk: bytes, pos: int) -> int:
        match = _WS_SCAN_RE.search(chunk, pos)
        return match.start() if match else len(chunk)

    def _scan_string(self, chunk: bytes, pos: int, capture: bool) -> tuple[int, bool]:
        """Advance through a JSON string body after opening quote.

        Returns ``(new_pos, closed)``. Appends scanned bytes to ``self.buf``
        when ``capture`` is True and ``self.buf is not None``.
        """
        n = len(chunk)
        start = pos
        if self.escaped:
            if pos >= n:
                return pos, False
            pos += 1
            self.escaped = False
        while pos < n:
            match = _STR_SCAN_RE.search(chunk, pos)
            if match is None:
                if capture and self.buf is not None:
                    self._append_buf(chunk[start:n])
                return n, False
            idx = match.start()
            if chunk[idx] == 92:  # '\\'
                if idx + 1 >= n:
                    if capture and self.buf is not None:
                        self._append_buf(chunk[start:n])
                    self.escaped = True
                    return n, False
                pos = idx + 2
                continue
            # Unescaped closing '"'
            end = idx + 1
            if capture and self.buf is not None:
                self._append_buf(chunk[start:end])
            return end, True
        if capture and self.buf is not None:
            self._append_buf(chunk[start:n])
        return n, False

    def _append_buf(self, data: bytes):
        if self.buf is None:
            return
        if len(self.buf) + len(data) > self.buf_limit:
            self.buf = None
            return
        self.buf.extend(data)

    def feed(self, chunk: bytes) -> bool:
        """Feed bytes; returns False once the scanner enters INVALID state."""
        pos = 0
        n = len(chunk)
        while pos < n and self.state != "INVALID":
            st = self.state
            if st == "START":
                pos = self._skip_ws(chunk, pos)
                if pos >= n:
                    break
                if chunk[pos] == 123:  # '{'
                    pos += 1
                    self.state = "KEY_OR_END"
                else:
                    self._fail()
            elif st in ("KEY_OR_END", "KEY_AFTER_COMMA"):
                pos = self._skip_ws(chunk, pos)
                if pos >= n:
                    break
                byte = chunk[pos]
                if byte == 125 and st == "KEY_OR_END":  # '}'
                    pos += 1
                    self.state = "DONE"
                elif byte == 34:  # '"'
                    pos += 1
                    self.buf = bytearray(b'"')
                    self.buf_limit = _MAX_KEY_BYTES
                    self.escaped = False
                    self.state = "IN_KEY"
                else:
                    self._fail()
            elif st == "IN_KEY":
                pos, closed = self._scan_string(chunk, pos, capture=True)
                if closed:
                    if self.buf is not None:
                        try:
                            key = json.loads(self.buf.decode("utf-8"))
                        except (UnicodeDecodeError, ValueError):
                            self._fail()
                            break
                        self.current_key = key if isinstance(key, str) else None
                    else:
                        self.current_key = None
                    self.buf = None
                    self.state = "COLON"
            elif st == "COLON":
                pos = self._skip_ws(chunk, pos)
                if pos >= n:
                    break
                if chunk[pos] == 58:  # ':'
                    pos += 1
                    self.state = "VALUE"
                else:
                    self._fail()
            elif st == "VALUE":
                pos = self._skip_ws(chunk, pos)
                if pos >= n:
                    break
                byte = chunk[pos]
                key = self.current_key
                if key in _TOP_SESSION_KEYS:
                    if byte == 34:  # '"'
                        pos += 1
                        self.buf = bytearray(b'"')
                        self.buf_limit = _MAX_SID_VALUE_BYTES
                        self.escaped = False
                        self.state = "IN_CAPTURE_STR"
                        continue
                    # Non-string value overwrites any earlier duplicate key.
                    self.fields[key] = None
                elif key in _NESTED_SESSION_KEYS:
                    if byte == 123:  # '{'
                        pos += 1
                        self.buf = bytearray(b"{")
                        self.buf_limit = _MAX_NESTED_BYTES
                        self.stack = [125]  # '}'
                        self.in_str = False
                        self.escaped = False
                        self.state = "IN_CAPTURE_NESTED"
                        continue
                    self.fields[key] = None
                if byte == 34:  # '"'
                    pos += 1
                    self.escaped = False
                    self.state = "SKIP_STR"
                elif byte == 123:  # '{'
                    pos += 1
                    self.stack = [125]
                    self.in_str = False
                    self.escaped = False
                    self.state = "SKIP_CONTAINER"
                elif byte == 91:  # '['
                    pos += 1
                    self.stack = [93]  # ']'
                    self.in_str = False
                    self.escaped = False
                    self.state = "SKIP_CONTAINER"
                elif byte in (44, 125, 93, 58):  # ',', '}', ']', ':'
                    self._fail()
                else:
                    self.buf = bytearray()
                    self.buf_limit = _MAX_SCALAR_BYTES
                    self.state = "SKIP_SCALAR"
            elif st == "IN_CAPTURE_STR":
                pos, closed = self._scan_string(chunk, pos, capture=True)
                if self.buf is None:
                    # Oversized session-id string: fail closed.
                    self._fail()
                    break
                if closed:
                    try:
                        val = json.loads(self.buf.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError):
                        self._fail()
                        break
                    self.fields[self.current_key] = val
                    self.buf = None
                    self.state = "COMMA_OR_END"
            elif st == "SKIP_STR":
                pos, closed = self._scan_string(chunk, pos, capture=False)
                if closed:
                    self.state = "COMMA_OR_END"
            elif st in ("IN_CAPTURE_NESTED", "SKIP_CONTAINER"):
                capture = st == "IN_CAPTURE_NESTED"
                while pos < n and self.stack:
                    if self.in_str:
                        pos, closed = self._scan_string(chunk, pos, capture=capture)
                        if capture and self.buf is None:
                            self.uncertain_nested = True
                            capture = False
                            self.state = "SKIP_CONTAINER"
                        if closed:
                            self.in_str = False
                        continue
                    match = _DELIM_SCAN_RE.search(chunk, pos)
                    if match is None:
                        if capture and self.buf is not None:
                            self._append_buf(chunk[pos:n])
                            if self.buf is None:
                                self.uncertain_nested = True
                                capture = False
                                self.state = "SKIP_CONTAINER"
                        pos = n
                        break
                    idx = match.start()
                    end = idx + 1
                    if capture and self.buf is not None:
                        self._append_buf(chunk[pos:end])
                        if self.buf is None:
                            self.uncertain_nested = True
                            capture = False
                            self.state = "SKIP_CONTAINER"
                    pos = end
                    byte = chunk[idx]
                    if byte == 34:  # '"'
                        self.in_str = True
                        self.escaped = False
                    elif byte == 123:  # '{'
                        if len(self.stack) >= _MAX_SKIP_DEPTH:
                            self._fail()
                            break
                        self.stack.append(125)
                    elif byte == 91:  # '['
                        if len(self.stack) >= _MAX_SKIP_DEPTH:
                            self._fail()
                            break
                        self.stack.append(93)
                    elif self.stack[-1] == byte:
                        self.stack.pop()
                    else:
                        self._fail()
                        break
                if self.state == "INVALID":
                    break
                if not self.stack:
                    if capture and self.buf is not None:
                        try:
                            nested = json.loads(self.buf.decode("utf-8"))
                        except (UnicodeDecodeError, ValueError, RecursionError):
                            self._fail()
                            break
                        self.fields[self.current_key] = nested if isinstance(nested, dict) else None
                    self.buf = None
                    self.state = "COMMA_OR_END"
            elif st == "SKIP_SCALAR":
                match = _SCALAR_END_RE.search(chunk, pos)
                end = match.start() if match else n
                if self.buf is not None:
                    self._append_buf(chunk[pos:end])
                if self.buf is None:
                    self._fail()
                    break
                pos = end
                if match is not None:
                    token = bytes(self.buf)
                    self.buf = None
                    if token not in _JSON_LITERALS and not _JSON_NUM_RE.match(token):
                        self._fail()
                        break
                    self.state = "COMMA_OR_END"
            elif st == "COMMA_OR_END":
                pos = self._skip_ws(chunk, pos)
                if pos >= n:
                    break
                byte = chunk[pos]
                if byte == 44:  # ','
                    pos += 1
                    self.state = "KEY_AFTER_COMMA"
                elif byte == 125:  # '}'
                    pos += 1
                    self.state = "DONE"
                else:
                    self._fail()
            elif st == "DONE":
                pos = self._skip_ws(chunk, pos)
                if pos < n:
                    self._fail()
        return self.state != "INVALID"

    def is_foreign_session(self, parent) -> bool:
        parent_norm = normalize_session_id(parent)
        if not parent_norm or self.state != "DONE":
            return False
        top_only = {k: self.fields[k] for k in SESSION_ID_KEYS if k in self.fields}
        top_sid = extract_session_id_from_obj(top_only)
        if top_sid is not None:
            return top_sid != parent_norm
        if self.uncertain_nested:
            return False
        sid = extract_session_id_from_obj(self.fields)
        return sid is not None and sid != parent_norm


def is_child_line(raw: bytes, parent) -> bool:
    """Return True only when ``raw`` is a complete JSON object for another session.

    Respects ``extract_session_id_from_obj`` key precedence across the entire
    top-level object (and nested session containers) with duplicate-key
    last-wins semantics. Truncated, malformed, or parent-attributed records
    always return False (fail closed).
    """
    if not normalize_session_id(parent) or not raw:
        return False
    scanner = _TopLevelSessionScanner()
    scanner.feed(raw)
    return scanner.is_foreign_session(parent)


def consume_oversized_line_is_child(
    first_chunk: bytes,
    stream,
    remaining_bytes: int,
    parent,
    *,
    deadline: float | None = None,
    chunk_size: int = 65536,
    stop_on_invalid: bool = False,
) -> tuple[bool, int]:
    """Consume an oversized line from ``stream`` and verify foreign-session ownership.

    Returns ``(is_child, extra_consumed_bytes)``. Only returns ``is_child=True``
    when the entire line completes within ``remaining_bytes`` (and ``deadline``)
    as a cleanly closed JSON object whose winning session id (per
    ``extract_session_id_from_obj``) differs from ``parent``.
    """
    parent_norm = normalize_session_id(parent)
    scanner = _TopLevelSessionScanner() if parent_norm else None
    valid = scanner.feed(first_chunk) if scanner is not None else False
    consumed = 0
    saw_newline = first_chunk.endswith(b"\n")
    timed_out = False
    while not saw_newline and consumed < remaining_bytes:
        if deadline is not None and time.monotonic() >= deadline:
            timed_out = True
            break
        if stop_on_invalid and not valid:
            break
        part = stream.readline(min(chunk_size, remaining_bytes - consumed))
        if not part:
            break
        consumed += len(part)
        if part.endswith(b"\n"):
            saw_newline = True
        if valid and scanner is not None:
            valid = scanner.feed(part)
    is_child = (
        bool(scanner is not None and valid and not timed_out)
        and (saw_newline or consumed >= remaining_bytes)
        and scanner.is_foreign_session(parent_norm)
    )
    return is_child, consumed


# ---------------------------------------------------------------------------
# Single shared OpenCode JSONL stream reducer
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class StreamStepResult:
    """Transition outcome emitted by ``OpenCodeStreamReducer``."""
    ignored: bool = False
    kind: str | None = None
    response_reset: bool = False
    response_invalidated: bool = False
    key_switched: bool = False
    response_accepted: bool = False
    chunk_limit_exceeded: bool = False
    completed: bool = False
    completed_key: tuple | None = None
    completed_structured: dict | None = None
    completed_chunks: tuple[str, ...] = ()


class OpenCodeStreamReducer:
    """Single shared event-framing and response-tracking state machine.

    Used by all four OpenCode entry points:
    - ``parse_envelope_output`` (batch JSON/JSONL parsing)
    - ``worker_output`` (bounded streaming worker retainer)
    - ``read_review_progress`` (incremental/final verifier snapshot)
    - ``_overflow_progress`` (bounded tail-window overflow handoff)
    """

    def __init__(
        self,
        *,
        resume_session_id=None,
        failed: bool = False,
        candidate_fn,
        extract_session_id=extract_session_id_from_obj,
        allow_legacy_without_parent: bool = False,
        legacy_envelope: bool = False,
        diagnostic_limit: int = 65536,
        format_diagnostic=None,
        collect_chunks: bool = True,
        max_chunk_bytes: int | None = None,
        promote_unattributed_pre_parent: bool = True,
    ):
        self.parent = normalize_session_id(resume_session_id)
        self.session_id = self.parent
        self.failed = failed
        self.candidate_fn = candidate_fn
        self.extract_session_id = extract_session_id
        self.allow_legacy_without_parent = allow_legacy_without_parent
        self.legacy_envelope = legacy_envelope
        self.diagnostic_limit = diagnostic_limit
        self.format_diagnostic = format_diagnostic or (
            lambda ev, _raw: json.dumps(ev, ensure_ascii=False)
        )
        self.collect_chunks = collect_chunks
        self.max_chunk_bytes = max_chunk_bytes
        self.promote_unattributed_pre_parent = promote_unattributed_pre_parent

        self.saw_step_protocol = False
        self.stream_started = False
        self.foreign_session = False
        self.invalid_stream = False

        self.active_key: tuple | None = None
        self.active_structured: dict | None = None
        self.active_chunks: list[str] = []
        self.chunk_bytes = 0
        self.seen_keys: set[tuple] = set()

        self.finished = False
        self.completed_key: tuple | None = None
        self.completed_structured: dict | None = None
        self.completed_chunks: tuple[str, ...] = ()

        self.pre_parent_errors = EarlyDiagnosticBuffer(diagnostic_limit)
        self.provider_error: str | None = None
        self.failure_retry_only = True
        self.text_since_failure = False

    def reset_response(self):
        """Clear both active and completed response state."""
        self.active_key = None
        self.active_structured = None
        self.active_chunks.clear()
        self.chunk_bytes = 0
        self.seen_keys.clear()
        self.finished = False
        self.completed_key = None
        self.completed_structured = None
        self.completed_chunks = ()
        self.text_since_failure = False

    def clear_active_preserve_seen(self):
        """Drop active response on overflow while retaining superseded keys."""
        self.active_key = None
        self.active_structured = None
        self.active_chunks.clear()
        self.chunk_bytes = 0
        self.text_since_failure = False

    def _append_diagnostic(self, text: str):
        if self.provider_error:
            self.provider_error = (self.provider_error + "\n" + text)[-self.diagnostic_limit:]
        else:
            self.provider_error = text[-self.diagnostic_limit:]

    def feed_corrupt_line(self) -> StreamStepResult:
        """Mark framing invalid until a parent ``step_start`` and reset response."""
        self.invalid_stream = True
        self.reset_response()
        return StreamStepResult(response_reset=True, response_invalidated=True)

    def feed_non_json_line(self) -> StreamStepResult:
        """Handle a non-blank non-JSON line (banner before parent, reset after)."""
        if self.parent is not None or self.allow_legacy_without_parent:
            self.reset_response()
            return StreamStepResult(response_reset=True, response_invalidated=True)
        return StreamStepResult(ignored=True)

    def finalize_provider_error(self) -> str | None:
        if not self.parent and not self.provider_error and self.pre_parent_errors:
            self.provider_error = "\n".join(self.pre_parent_errors.texts())[-self.diagnostic_limit:]
        return self.provider_error

    def feed_event(
        self,
        event: dict,
        *,
        raw: bytes | None = None,
        record_diagnostic: bool = True,
        allow_clear_retry=None,
    ) -> StreamStepResult:
        raw_kind = event.get("type")
        kind = raw_kind if isinstance(raw_kind, str) else None
        malformed_type = raw_kind is not None and kind is None
        sid = self.extract_session_id(event)
        diagnostic = is_diagnostic_event(event, failed=self.failed)

        just_established = False
        if self.parent is None:
            if kind == "step_start" and sid:
                self.parent = sid
                self.session_id = sid
                just_established = True
            elif not self.allow_legacy_without_parent:
                if diagnostic:
                    self.pre_parent_errors.append(sid, self.format_diagnostic(event, raw), kind)
                elif sid or kind or malformed_type:
                    self.invalid_stream = True
                return StreamStepResult(ignored=True, kind=kind)
        else:
            if sid and sid != self.parent:
                self.foreign_session = True
                return StreamStepResult(ignored=True, kind=kind)
            if sid is None and not (
                self.legacy_envelope or diagnostic or is_error_envelope(event) or kind in RESET_EVENT_TYPES
            ):
                return StreamStepResult(ignored=True, kind=kind)

        # A step_finish without an established parent session can never certify
        # buffered text: enter step protocol, discard state, and never leak a
        # foreign session id.
        if kind == "step_finish" and self.parent is None:
            self.saw_step_protocol = True
            self.session_id = None
            self.reset_response()
            return StreamStepResult(kind=kind, response_reset=True, response_invalidated=True)

        if kind == "step_start":
            self.saw_step_protocol = True
            self.stream_started = True
            if self.parent is not None and sid == self.parent:
                self.invalid_stream = False
                self.session_id = sid
            elif self.parent is None:
                self.session_id = None
            self.reset_response()
            if just_established:
                matching = self.pre_parent_errors.matching(
                    self.parent,
                    include_unattributed=self.promote_unattributed_pre_parent,
                )
                if matching:
                    if not all(ekind == "retry" for _, ekind in matching):
                        self.failure_retry_only = False
                    self._append_diagnostic("\n".join(text for text, _ in matching))
            if diagnostic or is_error_envelope(event):
                # A step_start carrying an error envelope is a diagnostic
                # (legacy read_review_progress converted it to "error").
                self.failure_retry_only = False
                if record_diagnostic and self.parent is not None:
                    self._append_diagnostic(self.format_diagnostic(event, raw))
            return StreamStepResult(kind=kind, response_reset=True, response_invalidated=True)

        # Check diagnostic / error envelopes BEFORE malformed_type so
        # {"type": [], "is_error": true, "sessionID": "parent", ...} preserves
        # its provider diagnostic uniformly across all parsers and overflow.
        if diagnostic or is_error_envelope(event):
            if kind in RESET_EVENT_TYPES:
                self.saw_step_protocol = True
            if kind:
                self.stream_started = True
            if self.parent is not None and sid:
                self.session_id = sid
            self.reset_response()
            if kind != "retry":
                self.failure_retry_only = False
            if record_diagnostic and (self.parent is not None or not self.allow_legacy_without_parent):
                self._append_diagnostic(self.format_diagnostic(event, raw))
            return StreamStepResult(kind=kind, response_reset=True, response_invalidated=True)

        if malformed_type:
            self.reset_response()
            return StreamStepResult(kind=kind, response_reset=True, response_invalidated=True)

        if self.saw_step_protocol and self.parent is None:
            return StreamStepResult(ignored=True, kind=kind)

        if sid:
            self.session_id = sid
        if kind:
            self.stream_started = True

        if kind == "background_wait":
            return StreamStepResult(kind=kind)

        if kind in RESET_EVENT_TYPES:
            self.saw_step_protocol = True
            self.reset_response()
            return StreamStepResult(kind=kind, response_reset=True, response_invalidated=True)

        if self.invalid_stream:
            return StreamStepResult(kind=kind)

        if kind == "step_finish":
            self.saw_step_protocol = True
            if self.active_key is not None and finishes_response(event, self.active_key[0]):
                if (
                    self.provider_error
                    and self.failure_retry_only
                    and self.text_since_failure
                    and (allow_clear_retry is None or allow_clear_retry())
                ):
                    self.provider_error = None
                done_key = self.active_key
                done_structured = self.active_structured
                done_chunks = tuple(self.active_chunks)
                self.active_key = None
                self.active_structured = None
                self.active_chunks.clear()
                self.chunk_bytes = 0
                self.seen_keys.clear()
                self.text_since_failure = False
                self.finished = True
                self.completed_key = done_key
                self.completed_structured = done_structured
                self.completed_chunks = done_chunks
                return StreamStepResult(
                    kind=kind,
                    response_invalidated=True,
                    completed=True,
                    completed_key=done_key,
                    completed_structured=done_structured,
                    completed_chunks=done_chunks,
                )
            self.reset_response()
            return StreamStepResult(kind=kind, response_reset=True, response_invalidated=True)

        if kind in ("thinking", "reasoning"):
            self.saw_step_protocol = True
            if self.finished or self.active_key is None:
                # Post-stop or idle thinking/reasoning reopens the step and
                # invalidates any earlier finished response.
                self.reset_response()
                return StreamStepResult(kind=kind, response_reset=True, response_invalidated=True)
            # Interleaved thinking/reasoning mid-response preserves both
            # structured_output and plain text chunks until step_finish.
            return StreamStepResult(kind=kind)

        if kind not in (None, "text"):
            self.reset_response()
            return StreamStepResult(kind=kind, response_reset=True, response_invalidated=True)

        # kind in (None, "text"): evaluate structured channels before part.text.
        part = event.get("part")
        payload, envelope_error = find_structured_payload(event, part, self.candidate_fn)
        part_text = part.get("text") if isinstance(part, dict) else None
        if envelope_error or (payload is None and not isinstance(part_text, str)):
            self.reset_response()
            return StreamStepResult(kind=kind, response_reset=True, response_invalidated=True)

        # Any new response after a finished step resets the closed step first
        # so seen_keys is never poisoned by the previous step's key.
        was_finished = self.finished
        if was_finished:
            self.reset_response()

        key = response_key(event, part if isinstance(part, dict) else {})
        if key != self.active_key and key in self.seen_keys:
            # Trailing fragment/payload of a superseded key must not replace
            # or reactivate an earlier response.
            return StreamStepResult(kind=kind, response_invalidated=was_finished)

        if payload is not None:
            switched = was_finished or key != self.active_key
            if self.active_key is not None and key != self.active_key:
                self.seen_keys.add(self.active_key)
                self.active_chunks.clear()
                self.chunk_bytes = 0
            self.active_key = key
            self.seen_keys.add(key)
            self.active_structured = payload
            self.active_chunks.clear()
            self.chunk_bytes = 0
            self.text_since_failure = True
            return StreamStepResult(
                kind=kind,
                response_invalidated=True,
                key_switched=switched,
                response_accepted=True,
            )

        # Plain part.text fragment.
        if self.active_structured is not None and key == self.active_key:
            # Same part as an adopted structured payload: structured precedence.
            return StreamStepResult(kind=kind, response_invalidated=True)

        switched = was_finished or key != self.active_key
        if key != self.active_key:
            if self.active_key is not None:
                self.seen_keys.add(self.active_key)
            self.active_key = key
            self.seen_keys.add(key)
            self.active_structured = None
            self.active_chunks.clear()
            self.chunk_bytes = 0
            self.text_since_failure = False

        self.text_since_failure |= has_response_text(part_text)
        if self.collect_chunks:
            next_bytes = (self.chunk_bytes if self.active_chunks else 0) + len(part_text) + 1
            if self.max_chunk_bytes is not None and next_bytes > self.max_chunk_bytes:
                return StreamStepResult(
                    kind=kind,
                    response_invalidated=True,
                    chunk_limit_exceeded=True,
                )
            self.chunk_bytes = next_bytes
            self.active_chunks.append(part_text)
        return StreamStepResult(
            kind=kind,
            response_invalidated=True,
            key_switched=switched,
            response_accepted=True,
        )


def parse_envelope_output(stdout_tail, *, resume_session_id=None, extract_session_id=extract_session_id_from_obj,
                          try_decode, matches, require_step_completion=False):
    """Frame JSON/JSONL and track parent message parts via ``OpenCodeStreamReducer``."""
    def _candidate_fn(value):
        cand = try_decode(value)
        if cand is not None and matches(cand) and not is_error_envelope(cand):
            return cand
        return None

    whole = decode_json_value(stdout_tail.strip())
    legacy_envelope = isinstance(whole, dict) and whole.get("type") is None
    reducer = OpenCodeStreamReducer(
        resume_session_id=resume_session_id,
        candidate_fn=_candidate_fn,
        extract_session_id=extract_session_id,
        allow_legacy_without_parent=True,
        legacy_envelope=legacy_envelope,
        collect_chunks=True,
    )

    if isinstance(whole, dict):
        reducer.feed_event(whole)
    elif isinstance(whole, list):
        reducer.feed_corrupt_line()
    else:
        for raw_line in stdout_tail.split("\n"):
            line = raw_line.strip()
            if not line:
                continue
            if not line.startswith("{"):
                reducer.feed_non_json_line()
                continue
            obj = decode_json_value(line)
            if not isinstance(obj, dict):
                reducer.feed_corrupt_line()
                continue
            reducer.feed_event(obj)

    if reducer.invalid_stream:
        return sanitize_utf8_value(reducer.session_id), None
    if require_step_completion and reducer.saw_step_protocol and not reducer.finished:
        return sanitize_utf8_value(reducer.session_id), None

    structured = None
    if reducer.finished:
        if reducer.completed_structured is not None:
            structured = reducer.completed_structured
        elif reducer.completed_chunks:
            structured = _candidate_fn("".join(reducer.completed_chunks))
    else:
        if reducer.active_structured is not None:
            structured = reducer.active_structured
        elif reducer.active_key is not None:
            structured = _candidate_fn("".join(reducer.active_chunks))

    # Session ids compared raw above; sanitize only at this boundary.
    return sanitize_utf8_value(reducer.session_id), sanitize_utf8_value(structured)


def worker_output(path, resume_id=None, *, failed=False, candidate_matches=None, raw_session_id=False):
    """Keep the bounded parent stream and diagnostics for the terminal result."""
    def candidate(value):
        if candidate_matches is not None:
            return value if candidate_matches(value) else None
        return (extract_last_expected_result(value, "worker")
                or extract_last_expected_result(value, "verifier"))

    def session_result(sid):
        return sid if raw_session_id else sanitize_utf8_value(sid)

    deadline = time.monotonic() + 5
    diagnostic_limit = 1024 * 1024
    limit = MAX_PARSE_STDOUT_BYTES
    parent = normalize_session_id(resume_id)
    retained: deque[bytes] = deque()
    size = 0

    with path.open("rb") as stream:
        end = path.stat().st_size
        if end <= limit:
            data = stream.read(end)
            text = data.decode("utf-8", "replace")
            kind, envelope = parse_single_envelope(text, failed=failed)
            if isinstance(envelope, dict):
                sid = extract_session_id_from_obj(envelope)
                if not parent and envelope.get("type") is not None and (sid or envelope.get("part")):
                    if kind == "diagnostic":
                        return session_result(sid), "", text
                    if event_kind(envelope) == "step_start":
                        return session_result(sid), "", INCOMPLETE_LOG
                    return None, "", "OpenCode event without parent session"
                if parent and sid and parent != sid:
                    return session_result(parent), "", INCOMPLETE_LOG
                if kind == "diagnostic":
                    return session_result(parent or sid), "", text
                if kind == "incomplete":
                    return session_result(parent or sid), "", INCOMPLETE_LOG
                return session_result(parent or sid), text, None
            stream.seek(0)

        # Scan the initial file once via the shared reducer.
        reducer = OpenCodeStreamReducer(
            resume_session_id=parent,
            failed=failed,
            candidate_fn=candidate,
            diagnostic_limit=diagnostic_limit,
            format_diagnostic=lambda _ev, raw: raw.decode("utf-8", "replace") if raw is not None else "",
            collect_chunks=False,
        )
        expired = False

        while stream.tell() < end:
            if time.monotonic() >= deadline:
                # Keep terminal parent diagnostics, but never certify partial output.
                expired = True
                reducer.feed_corrupt_line()
                retained.clear()
                size = 0
                start = max(stream.tell(), end - diagnostic_limit)
                if start:
                    stream.seek(start - 1)
                    if stream.read(1) != b"\n":
                        stream.readline(min(limit, end - stream.tell()))
                deadline = float("inf")
            raw = stream.readline(min(limit, end - stream.tell()))
            if not raw:
                break
            if len(raw) == limit and stream.tell() < end and not raw.endswith(b"\n"):
                is_child, _ = consume_oversized_line_is_child(
                    raw, stream, end - stream.tell(), reducer.parent, deadline=deadline,
                )
                if is_child:
                    reducer.foreign_session = True
                else:
                    reducer.feed_corrupt_line()
                    retained.clear()
                    size = 0
                continue
            try:
                event = decode_event_line(raw)
            except (ValueError, UnicodeError, RecursionError):
                # Corrupt/malformed JSON lines never qualify as child events.
                reducer.feed_corrupt_line()
                retained.clear()
                size = 0
                continue
            if event is None:
                if raw.strip():
                    outcome = reducer.feed_non_json_line()
                    if outcome.response_reset:
                        retained.clear()
                        size = 0
                continue
            outcome = reducer.feed_event(
                event,
                raw=raw,
                allow_clear_retry=lambda: not expired and size <= limit,
            )
            if outcome.response_reset:
                retained.clear()
                size = 0
            elif outcome.response_accepted:
                if outcome.key_switched:
                    retained.clear()
                    size = 0
                size += len(raw)
                if size > limit:
                    # Never interpret a suffix of an oversized message in isolation.
                    retained.clear()
                else:
                    retained.append(raw)

    failure = reducer.finalize_provider_error()
    if (
        reducer.invalid_stream
        or expired
        or size > limit
        or ((reducer.stream_started or reducer.active_key is not None) and not reducer.finished)
        or (reducer.foreign_session and not retained and not reducer.finished)
    ):
        return session_result(reducer.parent), "", failure or INCOMPLETE_LOG
    return session_result(reducer.parent), b"".join(retained).decode("utf-8", "replace"), failure


_JSON_SCALAR_START = re.compile(
    r"(?:true|false|null|NaN|-?Infinity|-?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)(?=[ \t]*[,}\]]|[ \t]*$)"
)


def _is_plain_bracket_prefix(stripped: str) -> bool:
    """True for ``[429] prose`` / ``["provider"] prose`` style plain notices.

    A bracket segment that closes on the same line and is followed by
    non-JSON prose cannot be a structured JSON record, so the line is a
    plain diagnostic rather than the start of a JSON array. A closed
    segment followed only by a JSON delimiter (or nothing) stays JSON.
    """
    depth = 0
    in_string = escaped = False
    for idx, ch in enumerate(stripped):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
            if depth == 0:
                rest = stripped[idx + 1:].strip()
                return bool(rest) and rest[0] not in ",}]:"
    return False


def plain_diagnostics(text: str, parent_session_id=None, *, clipped=False) -> str:
    """Keep plain notices and complete error envelopes attributable to the parent."""
    parent = normalize_session_id(parent_session_id)
    kept = []
    record = []
    depth = 0
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        opener = stripped.startswith("{")
        if stripped.startswith("[") and not _is_plain_bracket_prefix(stripped):
            rest = stripped[1:].lstrip()
            opener = not rest or rest[0] in '{["]' or bool(_JSON_SCALAR_START.match(rest))
        continuation = (
            opener or stripped[0] in '"}]:,'
            or _JSON_SCALAR_START.match(stripped) is not None
        )
        if not continuation:
            # A plain notice cannot continue JSON. Recover it even if the
            # previous record never closed.
            record.clear()
            depth = 0
            clipped = False
            kept.append(line)
            continue
        if not clipped and not record and not opener:
            if stripped[0] not in '"}]:,':
                kept.append(line)
            continue
        record.append(line)
        # JSON strings cannot cross a physical newline. Balance only the
        # delimiters outside quoted strings on each line.
        in_string = escaped = False
        for ch in line:
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
            elif ch == '"':
                in_string = True
            elif ch in "{[":
                depth += 1
            elif ch in "}]":
                depth -= 1
        if depth > 0:
            continue
        if clipped and depth < 0:
            # The beginning of this record was outside the tail.
            # Drop any nested objects seen before its outer close.
            kept.clear()
        obj = decode_json_value("\n".join(record))
        if is_error_envelope(obj):
            sid = extract_session_id_from_obj(obj)
            if not parent or not sid or sid == parent:
                kept.extend(record)
        record.clear()
        depth = 0
    return "\n".join(kept)


def read_tail(path: Path, max_bytes: int = TAIL_BYTES) -> str:
    if not path.is_file():
        return ""
    size = path.stat().st_size
    with path.open("rb") as stream:
        if size > max_bytes:
            stream.seek(size - max_bytes)
        return stream.read(max_bytes).decode("utf-8", errors="replace")


def diagnostic_tail(path, tail_bytes: int = TAIL_BYTES, parent_session_id=None) -> str:
    if not path.is_file():
        return ""
    with path.open("rb") as stream:
        end = stream.seek(0, 2)
        start = max(0, end - tail_bytes)
        if start:
            stream.seek(start - 1)
            if stream.read(1) != b"\n":
                stream.readline(tail_bytes)
        else:
            stream.seek(0)
        data = stream.read(max(0, end - stream.tell()))
    return plain_diagnostics(
        data.decode("utf-8", "replace"), parent_session_id=parent_session_id, clipped=bool(start),
    )
