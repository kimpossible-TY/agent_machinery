"""OpenCode JSONL framing, shared stream reducer, and provider diagnostics."""
from __future__ import annotations

from collections import deque
import io
import json
import os
from pathlib import Path
import re
import time

from .envelope import (
    SESSION_ID_KEYS,
    extract_json_objects,
    extract_last_expected_result,
    extract_session_id_from_obj,
    is_error_envelope,
    looks_like_verifier_result,
    normalize_session_id,
    scan_envelope_channels,
    stringified_error_envelope,
)
from .opencode_records import (
    _MAX_SKIP_DEPTH as _MAX_SKIP_DEPTH,
    _TopLevelSessionScanner,
    decode_event_line,
    is_child_line,
)
from .opencode_state import (
    EarlyDiagnosticBuffer,
    StreamStepResult,
    finishes_response,
    message_id_string,
    part_id_of,
    response_key,
    response_message_id,
)
from .utf8_safe import sanitize_utf8_value

__all__ = [
    "TAIL_BYTES", "MAX_PARSE_STDOUT_BYTES", "INCOMPLETE_LOG", "RESET_EVENT_TYPES", "ENVELOPE_KEYS",
    "decode_event_line", "as_object", "event_kind", "has_response_text",
    "response_message_id", "message_id_string",
    "part_id_of", "response_key", "find_structured_payload",
    "finishes_response", "is_diagnostic_event",
    "classify_single_envelope", "parse_single_envelope", "single_diagnostic_text",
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


def as_object(value) -> dict:
    return value if isinstance(value, dict) else {}


def event_kind(obj) -> str | None:
    if not isinstance(obj, dict):
        return None
    kind = obj.get("type")
    return kind if isinstance(kind, str) else None


def as_text(value) -> str:
    return value if isinstance(value, str) else ""


def has_response_text(text) -> bool:
    return isinstance(text, str) and bool(text.strip())


def _nonstring_text_error(value) -> str | None:
    """Return diagnostic text for an explicit error in non-string part.text.

    Only explicit error envelopes at the root, or inside array wrappers
    reached through arrays alone, fail closed. A non-error object is opaque:
    nested historical error metadata is ordinary content, never traversed.
    Traversal is iterative and linear; only scalar root fields of the
    explicit error envelope are emitted so historical metadata is not copied
    into diagnostics.
    """
    if isinstance(value, dict):
        if is_error_envelope(value):
            return json.dumps(_error_scalar_fields(value), ensure_ascii=False)
        return None
    if not isinstance(value, list):
        return None
    stack = [value]
    found = []
    while stack:
        current = stack.pop()
        for item in current:
            if isinstance(item, dict):
                if is_error_envelope(item):
                    found.append(_error_scalar_fields(item))
            elif isinstance(item, list):
                stack.append(item)
    if not found:
        return None
    return json.dumps(found, ensure_ascii=False)


def _error_scalar_fields(obj: dict) -> dict:
    """Retain explicit root fields without copying nested historical data."""
    return {
        key: val for key, val in obj.items()
        if not isinstance(val, (dict, list))
    }


def _part_diagnostic_text(event, part, nonstring_error, format_diagnostic, *, failed=False) -> str:
    """Prefer the explicit error envelope over opaque historical metadata."""
    if nonstring_error is None:
        return format_diagnostic()
    pieces = []
    for source in (event, part):
        if not isinstance(source, dict):
            continue
        if not (is_error_envelope(source)
                or (source is event and is_diagnostic_event(event, failed=failed))):
            continue
        safe = {
            key: val for key, val in source.items()
            if not isinstance(val, (dict, list))
        }
        if safe:
            pieces.append(json.dumps(safe, ensure_ascii=False))
    pieces.append(nonstring_error)
    return "\n".join(pieces)


def single_diagnostic_text(envelope, text, *, failed=False):
    """Use the same explicit part error for standalone and streamed output."""
    part = as_object(envelope.get("part"))
    return _part_diagnostic_text(
        envelope, part, _nonstring_text_error(part.get("text")), lambda: text, failed=failed,
    )


def _assembled_text_error(text: str, *, incomplete_is_error: bool = True) -> str | None:
    """Inspect top-level objects only, after assembling a message.

    An explicit top-level error rejects the message for the whole step.
    At a matching stop, malformed structure also vetoes completion.
    """
    objects = extract_json_objects(text)
    if objects is None:
        return text if incomplete_is_error else None
    for obj in reversed(objects):
        if is_error_envelope(obj):
            return json.dumps(obj, ensure_ascii=False)
    return None


def find_structured_payload(event, part, candidate_fn):
    """Find the first valid payload, provided no channel signals an error.

    Delegates to ``envelope.scan_envelope_channels`` so OpenCode and sibling
    adapters share a single fail-closed channel-scanning policy. The reducer
    inspects part.text separately, including as an assembled response.
    """
    return scan_envelope_channels(
        event,
        ENVELOPE_KEYS,
        candidate_fn,
        part=part,
        skip_part_keys=frozenset({"text"}),
        check_self_first=False,
    )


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
    part = as_object(envelope.get("part"))
    part_text = part.get("text")
    if (is_diagnostic_event(envelope, failed=failed) or is_error_envelope(part)
            or _nonstring_text_error(part_text) is not None
            or _assembled_text_error(as_text(part_text)) is not None):
        return "diagnostic"
    if envelope.get("type") is not None:
        return "incomplete"
    return "legacy"


def parse_single_envelope(text, *, failed=False) -> tuple[str, dict | None]:
    """Parse a whole-output single JSON envelope and classify it once."""
    try:
        raw = text.encode("utf-8") if isinstance(text, str) else text
        envelope = decode_event_line(raw)
    except (ValueError, UnicodeError, RecursionError):
        return "invalid", None
    if envelope is None:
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
        legacy_envelope: bool = False,
        diagnostic_limit: int = 65536,
        format_diagnostic=None,
        max_response_bytes: int | None = None,
    ):
        self.parent = normalize_session_id(resume_session_id)
        self.session_id = self.parent
        self.failed = failed
        self.candidate_fn = candidate_fn
        self.extract_session_id = extract_session_id
        self.legacy_envelope = legacy_envelope
        self.diagnostic_limit = diagnostic_limit
        self.format_diagnostic = format_diagnostic or (
            lambda ev, _raw: json.dumps(ev, ensure_ascii=False)
        )
        self.max_response_bytes = MAX_PARSE_STDOUT_BYTES if max_response_bytes is None else max_response_bytes

        self.stream_started = False
        self.foreign_session = False
        self.invalid_stream = False
        self.parent_discovery_closed = False
        self.array_depth = 0

        self.active_key: tuple | None = None
        self.active_structured: dict | None = None
        self.active_chunks: list[str] = []
        self.response_bytes = 0
        self.response_oversized = False
        self.seen_keys: set[tuple] = set()
        self.seen_key_bytes = 0

        self.finished = False
        self.completed_structured: dict | None = None
        self.completed_text = ""

        self.pre_parent_errors = EarlyDiagnosticBuffer(diagnostic_limit)
        self.provider_error: str | None = None
        self.failure_retry_only = True
        self.text_since_failure = False

    def _clear_active(self):
        self.active_key = None
        self.active_structured = None
        self.active_chunks.clear()
        self.response_bytes = 0
        self.response_oversized = False
        self.text_since_failure = False

    def reset_response(self, *, preserve_seen: bool = False):
        """Clear the response, optionally retaining keys across unread gaps."""
        self._clear_active()
        if not preserve_seen:
            self.seen_keys.clear()
            self.seen_key_bytes = 0
        self.finished = False
        self.completed_structured = None
        self.completed_text = ""

    @staticmethod
    def _record_size(event, raw) -> int:
        return len(raw) if raw is not None else len(json.dumps(event).encode("utf-8"))

    @staticmethod
    def _key_cost(key: tuple) -> int:
        # Charge each entry even when its key contains no string message id.
        message_id = message_id_string(key)
        return 64 + (len(message_id.encode("utf-8", "surrogatepass")) if message_id else 0)

    def _remember_key(self, key: tuple) -> bool:
        # Bound the per-step history without evicting superseded keys: eviction
        # would let a late fragment masquerade as a new response.
        cost = self._key_cost(key)
        if self.seen_key_bytes + cost > self.max_response_bytes:
            return False
        self.seen_keys.add(key)
        self.seen_key_bytes += cost
        return True

    def _forget_completed_key(self, key: tuple):
        # A successfully completed message may be reused in the same step;
        # rejected/superseded keys remain blocked until a parent step_start.
        if key in self.seen_keys:
            self.seen_keys.remove(key)
            self.seen_key_bytes = max(0, self.seen_key_bytes - self._key_cost(key))

    def _reject_response_key(self, key: tuple):
        self.reset_response(preserve_seen=True)
        if key not in self.seen_keys and not self._remember_key(key):
            self.feed_corrupt_line()

    def _append_diagnostic(self, text: str):
        if self.provider_error:
            self.provider_error = (self.provider_error + "\n" + text)[-self.diagnostic_limit:]
        else:
            self.provider_error = text[-self.diagnostic_limit:]

    def _promote_early_diagnostics(self, *, keep_others=False):
        matching = self.pre_parent_errors.matching(self.parent, keep_others=keep_others)
        if matching:
            self.failure_retry_only &= all(kind == "retry" for _, kind in matching)
            self._append_diagnostic("\n".join(text for text, _ in matching))

    def feed_gap(self):
        """An unread range cannot establish ownership or complete a partial message."""
        self.parent_discovery_closed = True
        self.array_depth = 0
        self.pre_parent_errors.discard_sessions()
        self.invalid_stream = True
        self._clear_active()

    def feed_corrupt_line(self) -> StreamStepResult:
        """Mark framing invalid until a parent `step_start` and reset response."""
        self.invalid_stream = True
        self.reset_response(preserve_seen=True)
        return StreamStepResult(response_reset=True, response_invalidated=True)

    def feed_non_json_line(self) -> StreamStepResult:
        """Handle a non-blank non-JSON line (banner before parent, reset after)."""
        if self.parent is not None or self.stream_started:
            self._record_active_error()
            self.reset_response(preserve_seen=True)
            return StreamStepResult(response_reset=True, response_invalidated=True)
        return StreamStepResult(ignored=True)

    def feed_record(self, raw: bytes) -> tuple[dict | None, StreamStepResult]:
        """Apply the same record validation and LF framing at every ingress."""
        if self.array_depth or raw.lstrip().startswith(b"["):
            text = raw.decode("utf-8", "replace")
            if self.array_depth or _is_json_array_opener(text.strip()):
                # Interior lines of an array wrapper are not JSONL records.
                depth, _ = _scan_delimiter_depth(text, self.array_depth)
                self.array_depth = max(0, depth)
                return None, self.feed_corrupt_line()
        try:
            event = decode_event_line(raw)
        except (ValueError, UnicodeError, RecursionError):
            return None, self.feed_corrupt_line()
        if event is not None:
            return event, self.feed_event(event, raw=raw)
        return None, self.feed_non_json_line() if raw.strip() else StreamStepResult(ignored=True)

    def finalize_provider_error(self) -> str | None:
        self._record_active_error()
        if not self.parent and not self.provider_error and self.pre_parent_errors:
            texts = self.pre_parent_errors.texts(startup_only=not (self.stream_started or self.invalid_stream))
            return "\n".join(texts)[-self.diagnostic_limit:] or None
        return self.provider_error

    def _record_active_error(self):
        """A discarded message can signal an explicit error, but cannot finish."""
        if self.active_chunks:
            error = _assembled_text_error("".join(self.active_chunks), incomplete_is_error=False)
            if error is not None:
                self.failure_retry_only = False
                self._append_diagnostic(error)

    def feed_event(
        self,
        event: dict,
        *,
        raw: bytes | None = None,
    ) -> StreamStepResult:
        raw_kind = event.get("type")
        kind = raw_kind if isinstance(raw_kind, str) else None
        malformed_type = raw_kind is not None and kind is None
        sid = self.extract_session_id(event)
        if self.parent is not None and sid and sid != self.parent:
            self.foreign_session = True
            return StreamStepResult(ignored=True, kind=kind)

        part = as_object(event.get("part"))
        part_text = part.get("text")
        nonstring_error = _nonstring_text_error(part_text)
        part_error = is_error_envelope(part) or nonstring_error is not None
        unscoped_finish = kind == "step_finish" and sid is None and self.parent is not None
        if unscoped_finish or kind not in (None, "text", "step_finish"):
            # These records cannot supply matching response fragments.
            part_error |= _assembled_text_error(
                as_text(part_text), incomplete_is_error=unscoped_finish,
            ) is not None
        diagnostic = is_diagnostic_event(event, failed=self.failed) or part_error
        if not diagnostic and kind in ("step_finish", "tool_use"):
            _, diagnostic = find_structured_payload(event, part, lambda _: None)
        diagnostic_text = _part_diagnostic_text(
            event, part, nonstring_error,
            lambda: self.format_diagnostic(event, raw), failed=self.failed,
        ) if diagnostic else None

        if self.parent is None and not self.legacy_envelope:
            if not self.parent_discovery_closed and kind == "step_start" and sid and not diagnostic:
                self.parent = sid
                self._promote_early_diagnostics()
            elif sid is not None:
                if not self.parent_discovery_closed:
                    if diagnostic:
                        self.pre_parent_errors.append(sid, diagnostic_text, kind)
                    else:
                        # A scoped protocol event cannot belong to a sessionless
                        # response. Wait for an explicit parent boundary.
                        return self.feed_corrupt_line()
                return StreamStepResult(ignored=True, kind=kind)
            elif not self.stream_started:
                if diagnostic:
                    self.pre_parent_errors.append(None, diagnostic_text, kind)
                    return StreamStepResult(ignored=True, kind=kind)
                if kind is not None or isinstance(part.get("text"), str):
                    self._promote_early_diagnostics(keep_others=True)
        elif sid is None and not (self.legacy_envelope or diagnostic or kind in RESET_EVENT_TYPES):
            return StreamStepResult(ignored=True, kind=kind)

        if kind == "step_start":
            self.stream_started = True
            if not diagnostic:
                self._record_active_error()
                if self.parent is None:
                    # A start event asserts a scope. With no established
                    # parent and no ID it cannot open a certifiable step.
                    return self.feed_corrupt_line()
                explicit_parent_step = sid == self.parent
                if explicit_parent_step:
                    self.invalid_stream = False
                    self.session_id = sid
                self.reset_response(preserve_seen=not explicit_parent_step)
                return StreamStepResult(kind=kind, response_reset=True, response_invalidated=True)

        # Attribute provider diagnostics even when their event type is malformed.
        if diagnostic:
            if kind:
                self.stream_started = True
            if self.parent is not None and sid:
                self.session_id = sid
            # A later payload for the same response cannot supersede an error
            # in its text channel. A real step boundary permits key reuse.
            self._record_active_error()
            response_error = kind in ("text", "step_finish") or (raw_kind is None and part_error)
            if response_error:
                self._reject_response_key(response_key(event, part))
            else:
                self.reset_response(preserve_seen=True)
            if kind != "retry":
                self.failure_retry_only = False
            self._append_diagnostic(diagnostic_text)
            return StreamStepResult(kind=kind, response_reset=True, response_invalidated=True, diagnostic=True)

        if malformed_type:
            self._record_active_error()
            self.reset_response(preserve_seen=True)
            return StreamStepResult(kind=kind, response_reset=True, response_invalidated=True)

        if sid:
            self.session_id = sid
        if kind:
            self.stream_started = True

        if kind == "background_wait":
            return StreamStepResult(kind=kind)

        if kind in RESET_EVENT_TYPES:
            self._record_active_error()
            self.reset_response(preserve_seen=True)
            return StreamStepResult(kind=kind, response_reset=True, response_invalidated=True)

        if kind == "step_finish":
            terminal_text = as_text(part.get("text"))
            matching = self.active_key is not None and finishes_response(event, self.active_key)
            if self.invalid_stream or self.response_oversized or not matching:
                self._record_active_error()
                error = _assembled_text_error(terminal_text)
                if error is not None:
                    self.failure_retry_only = False
                    self._append_diagnostic(error)
                    self._reject_response_key(response_key(event, part))
                else:
                    self.reset_response(preserve_seen=True)
                return StreamStepResult(kind=kind, response_reset=True, response_invalidated=True,
                                        diagnostic=error is not None)

            if terminal_text and self.response_bytes + self._record_size(event, raw) > self.max_response_bytes:
                self.reset_response(preserve_seen=True)
                return StreamStepResult(kind=kind, response_reset=True, response_invalidated=True)
            if terminal_text:
                self.active_chunks.append(terminal_text)
            text = "".join(self.active_chunks)
            diagnostic_text = _assembled_text_error(text)
            if diagnostic_text is not None:
                self.failure_retry_only = False
                self._append_diagnostic(diagnostic_text)
                self._reject_response_key(self.active_key)
                return StreamStepResult(kind=kind, response_reset=True, response_invalidated=True, diagnostic=True)
            if (self.provider_error and self.failure_retry_only
                    and (self.text_since_failure or has_response_text(terminal_text))):
                self.provider_error = None
            done_key = self.active_key
            done_structured = self.active_structured
            self.reset_response(preserve_seen=True)
            self._forget_completed_key(done_key)
            self.finished = True
            self.completed_structured = done_structured
            self.completed_text = text
            return StreamStepResult(
                kind=kind,
                response_invalidated=True,
                completed=True,
                completed_key=done_key,
                completed_structured=done_structured,
                completed_text=text,
            )

        if self.invalid_stream:
            # A parent event that would supersede sealed evidence still does
            # so, even when a gap prevents accepting a new response.
            if self.finished:
                self.reset_response(preserve_seen=True)
                return StreamStepResult(kind=kind, response_reset=True, response_invalidated=True)
            return StreamStepResult(kind=kind)

        if kind in ("thinking", "reasoning"):
            if self.finished or self.active_key is None:
                # Post-stop or idle thinking/reasoning reopens the step and
                # invalidates any earlier finished response.
                self.reset_response(preserve_seen=True)
                return StreamStepResult(kind=kind, response_reset=True, response_invalidated=True)
            # Interleaved thinking/reasoning mid-response preserves both
            # structured_output and plain text chunks until step_finish.
            return StreamStepResult(kind=kind)

        if kind not in (None, "text"):
            self._record_active_error()
            self.reset_response(preserve_seen=True)
            return StreamStepResult(kind=kind, response_reset=True, response_invalidated=True)

        # Track all part text for the same message, even when a structured
        # payload takes precedence, so an error split across parts can veto it.
        payload, envelope_error = find_structured_payload(event, part, self.candidate_fn)
        key = response_key(event, part)
        if envelope_error:
            self._record_active_error()
            self._reject_response_key(key)
            return StreamStepResult(kind=kind, response_reset=True, response_invalidated=True)
        if payload is None and not isinstance(part_text, str):
            self._record_active_error()
            self.reset_response(preserve_seen=True)
            return StreamStepResult(kind=kind, response_reset=True, response_invalidated=True)

        was_finished = self.finished
        if was_finished:
            self.reset_response(preserve_seen=True)

        switched = key != self.active_key
        if switched:
            if key in self.seen_keys:
                return StreamStepResult(kind=kind, response_reset=was_finished, response_invalidated=was_finished)
            if not self._remember_key(key):
                self.feed_corrupt_line()
                return StreamStepResult(kind=kind, response_reset=True, response_invalidated=True)
            self._record_active_error()
            self._clear_active()
            self.active_key = key

        self.response_bytes += self._record_size(event, raw)
        if self.response_bytes > self.max_response_bytes:
            # Keep the identity so a suffix cannot complete this response.
            self.response_oversized = True
            self.active_chunks.clear()
            self.active_structured = None
            return StreamStepResult(kind=kind, response_reset=True, response_invalidated=True)

        if isinstance(part_text, str):
            self.active_chunks.append(part_text)
        if payload is not None:
            self.active_structured = payload
        self.stream_started = True
        self.text_since_failure |= payload is not None or has_response_text(part_text)
        return StreamStepResult(
            kind=kind,
            response_invalidated=True,
            key_switched=switched,
            response_accepted=True,
        )


def _is_sessionless_text_record(event: dict | None, outcome: StreamStepResult) -> bool:
    if event is None or outcome.kind != "text" or outcome.response_reset:
        return False
    part = as_object(event.get("part"))
    return (
        isinstance(part.get("text"), str)
        and response_key(event, part)[0] in ("str", "absent")
        and not any(
            extract_session_id_from_obj(source)
            or any(key in source for key in SESSION_ID_KEYS)
            or looks_like_verifier_result(source)
            for source in (event, part)
        )
        and not any(key in event or (key != "text" and key in part) for key in ENVELOPE_KEYS)
    )


def parse_envelope_output(
    stdout_tail, *, resume_session_id=None, try_decode, matches, validate_legacy_failure=None,
):
    """Parse completed output and optionally expose a direct verifier diagnostic."""
    def candidate(value):
        cand = try_decode(value)
        if cand is not None and matches(cand) and not is_error_envelope(cand):
            return cand
        return None

    encoded = stdout_tail.encode("utf-8", "surrogatepass")
    within_limit = len(encoded) <= MAX_PARSE_STDOUT_BYTES
    kind, whole = parse_single_envelope(encoded) if within_limit else ("invalid", None)
    legacy = kind == "legacy"
    reducer = OpenCodeStreamReducer(
        resume_session_id=resume_session_id, candidate_fn=candidate, legacy_envelope=legacy,
    )
    text_only = validate_legacy_failure is not None and resume_session_id is None and within_limit
    if whole is not None:
        outcome = reducer.feed_event(whole, raw=encoded)
        text_only = text_only and _is_sessionless_text_record(whole, outcome)
    else:
        for raw in io.BytesIO(encoded):
            if len(raw) <= MAX_PARSE_STDOUT_BYTES:
                event, outcome = reducer.feed_record(raw)
                if text_only and raw.strip():
                    text_only = _is_sessionless_text_record(event, outcome)
            elif not is_child_line(raw, reducer.parent):
                reducer.feed_corrupt_line()
    structured = reducer.completed_structured or candidate(reducer.completed_text)
    if legacy and not reducer.invalid_stream and not reducer.response_oversized:
        structured = reducer.active_structured or candidate("".join(reducer.active_chunks))
    elif text_only and not reducer.finished and not reducer.invalid_stream and not reducer.response_oversized:
        # Reuse the current message and its supersession rules. Inspect the
        # assembled text once at EOF, without sealing the response.
        text = "".join(reducer.active_chunks)
        if _assembled_text_error(text) is None:
            failure = candidate(text)
            if (failure is not None and failure.get("verdict") == "fail"
                    and validate_legacy_failure(failure) is None):
                structured = failure
    return sanitize_utf8_value(reducer.session_id), sanitize_utf8_value(structured)


def seek_tail_records(stream, end: int, processed_until: int, window: int, reducer) -> bool:
    """Seek to complete LF records, recording any loss of continuity."""
    start = max(processed_until, end - window)
    stream.seek(start)
    if 0 < start < end:
        stream.seek(start - 1)
        if stream.read(1) != b"\n":
            # An arbitrary cutoff must not turn an interior suffix into a record.
            while stream.tell() < end:
                chunk = stream.readline(min(65536, end - stream.tell()))
                if not chunk or chunk.endswith(b"\n"):
                    break
    gap = stream.tell() > processed_until
    if gap:
        reducer.feed_gap()
    return gap


def worker_output(path, resume_id=None, *, failed=False, candidate_matches=None, raw_session_id=False):
    """Keep the bounded parent stream and diagnostics for the terminal result.

    Completed reducer responses are returned with their certified protocol
    framing so the shared parser applies one completion condition everywhere.
    """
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

    with path.open("rb") as stream:
        end = os.fstat(stream.fileno()).st_size
        if end <= limit:
            data = stream.read(end)
            text = data.decode("utf-8", "replace")
            kind, envelope = parse_single_envelope(data, failed=failed)
            if isinstance(envelope, dict):
                sid = extract_session_id_from_obj(envelope)
                if parent and sid and parent != sid:
                    return session_result(parent), "", INCOMPLETE_LOG
                if kind == "diagnostic":
                    # A standalone startup failure can describe the process,
                    # but its scope alone cannot authorize a resume session.
                    diagnostic_text = single_diagnostic_text(envelope, text, failed=failed)
                    return session_result(parent), "", diagnostic_text
                if kind == "incomplete":
                    if event_kind(envelope) == "step_start":
                        return session_result(parent or sid), "", INCOMPLETE_LOG
                    if not parent and (sid or envelope.get("part")):
                        return None, "", "OpenCode event without parent session"
                    return session_result(parent), "", INCOMPLETE_LOG
                return session_result(parent or sid), text, None
            stream.seek(0)

        # Scan the initial file once via the shared reducer.
        reducer = OpenCodeStreamReducer(
            resume_session_id=parent,
            failed=failed,
            candidate_fn=candidate,
            diagnostic_limit=diagnostic_limit,
            format_diagnostic=lambda _ev, raw: raw.decode("utf-8", "replace") if raw is not None else "",
        )
        expired = False
        completed_raw: bytes | None = None

        while stream.tell() < end:
            if not expired and time.monotonic() >= deadline:
                expired = True
                gap = seek_tail_records(stream, end, stream.tell(), diagnostic_limit, reducer)
                if gap and not reducer.finished:
                    retained.clear()
                deadline = float("inf")
            raw = stream.readline(min(limit + 1, end - stream.tell()))
            if not raw:
                break
            if len(raw) > limit:
                is_child, _ = consume_oversized_line_is_child(
                    raw, stream, end - stream.tell(), reducer.parent, deadline=deadline,
                )
                if is_child:
                    reducer.foreign_session = True
                else:
                    reducer.feed_corrupt_line()
                    retained.clear()
                continue
            _, outcome = reducer.feed_record(raw)
            if outcome.completed:
                completed_raw = raw
            if outcome.response_reset or outcome.key_switched:
                retained.clear()
            if outcome.response_accepted:
                retained.append(raw)

    failure = reducer.finalize_provider_error()
    if (
        (reducer.invalid_stream and not reducer.finished)
        or ((reducer.stream_started or reducer.active_key is not None) and not reducer.finished)
        or (reducer.foreign_session and not retained and not reducer.finished)
    ):
        return session_result(reducer.parent), "", failure or INCOMPLETE_LOG

    parts: list[bytes] = []
    if reducer.finished and completed_raw is not None:
        if reducer.parent is not None:
            start = json.dumps({"type": "step_start", "sessionID": reducer.parent},
                               ensure_ascii=False, separators=(",", ":"))
            parts.append((start + "\n").encode("utf-8", "backslashreplace"))
        parts.extend(retained)
        parts.append(completed_raw)
    else:
        parts.extend(retained)
    return session_result(reducer.parent), b"".join(parts).decode("utf-8", "replace"), failure


_JSON_SCALAR_START = re.compile(
    r"(?:true|false|null|NaN|-?Infinity|-?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)(?=[ \t]*[,}\]]|[ \t]*$)"
)


def _scan_delimiter_depth(text: str, depth: int = 0, *, stop_at_zero: bool = False):
    """Advance delimiter ``depth`` outside quoted strings.

    Returns ``(depth, zero_index)`` where ``zero_index`` is the position at
    which depth first returned to zero when ``stop_at_zero`` is set, else
    ``None``. Shared by plain-bracket detection and JSON record framing.
    """
    in_string = escaped = False
    for idx, ch in enumerate(text):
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
            if stop_at_zero and depth == 0:
                return depth, idx
    return depth, None


def _is_plain_bracket_prefix(stripped: str) -> bool:
    """True for ``[429] prose`` / ``["provider"] prose`` style plain notices.

    A bracket segment that closes on the same line and is followed by
    non-JSON prose cannot be a structured JSON record, so the line is a
    plain diagnostic rather than the start of a JSON array. A closed
    segment followed only by a JSON delimiter (or nothing) stays JSON.
    ``:`` is not a JSON continuation after ``]``/``}`` (only a string key
    precedes ``:``), so ``[429]: ...`` is plain prose.
    """
    _, zero_idx = _scan_delimiter_depth(stripped, stop_at_zero=True)
    if zero_idx is None:
        return False
    rest = stripped[zero_idx + 1:].strip()
    return bool(rest) and rest[0] not in ",}]"


def _is_json_array_opener(text: str) -> bool:
    if not text.startswith("[") or _is_plain_bracket_prefix(text):
        return False
    rest = text[1:].lstrip()
    return not rest or rest[0] in '{["]' or bool(_JSON_SCALAR_START.match(rest))


def plain_diagnostics(
    text: str, parent_session_id=None, *, clipped=False, from_reduced_log=False,
) -> str:
    """Keep plain notices and complete error envelopes attributable to the parent."""
    parent = normalize_session_id(parent_session_id)
    kept = []
    record = []
    depth = 0
    began_clipped = clipped
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        opener = stripped.startswith("{") or _is_json_array_opener(stripped)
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
            try:
                line.encode("utf-8")
            except UnicodeError:
                continue
            kept.append(line)
            continue
        if not clipped and not record and not opener:
            if stripped[0] not in '"}]:,':
                kept.append(line)
            continue
        record.append(line)
        # JSON strings cannot cross a physical newline. Balance only the
        # delimiters outside quoted strings on each line.
        depth, _ = _scan_delimiter_depth(line, depth)
        if depth > 0:
            continue
        if clipped and depth < 0:
            # The beginning of this record was outside the tail.
            # Drop any nested objects seen before its outer close.
            kept.clear()
        # The reducer already owns all JSONL decisions, including recovery
        # after retry. Retain only the compatibility case of an intact
        # pretty-printed explicit error, with proven session attribution.
        if not from_reduced_log or (len(record) > 1 and not began_clipped):
            try:
                obj = decode_event_line("\n".join(record).encode("utf-8"))
            except (ValueError, UnicodeError, RecursionError):
                obj = None
            if is_error_envelope(obj):
                sid = extract_session_id_from_obj(obj)
                if not sid or sid == parent or (not parent and not from_reduced_log and not began_clipped):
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


def diagnostic_tail(
    path, tail_bytes: int = TAIL_BYTES, parent_session_id=None, *, from_reduced_log=False,
) -> str:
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
        data.decode("utf-8", "surrogateescape"), parent_session_id=parent_session_id,
        clipped=bool(start), from_reduced_log=from_reduced_log,
    )
