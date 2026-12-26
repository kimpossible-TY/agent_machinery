"""OpenCode JSONL framing and provider diagnostics for the standalone runners."""
from __future__ import annotations

import json
from pathlib import Path

from .envelope import SESSION_ID_KEYS, extract_session_id_from_obj, is_error_envelope
from .utf8_safe import sanitize_utf8_value

__all__ = [
    "TAIL_BYTES", "INCOMPLETE_LOG", "extract_session_id_from_obj", "is_error_envelope",
]

TAIL_BYTES = 65536
INCOMPLETE_LOG = "OpenCode log incomplete or over limit"


def decode_event_line(raw: bytes) -> dict | None:
    """Return an event, skip plain CLI notices, or reject a malformed event."""
    if not raw.lstrip().startswith(b"{"):
        return None
    return json.loads(raw)


def _object(value) -> dict:
    return value if isinstance(value, dict) else {}


def has_response_text(text) -> bool:
    return isinstance(text, str) and bool(text.strip())


def response_message_id(event, part):
    return part.get("messageID") or event.get("messageID") or "_default"


def finishes_response(event, message_id):
    part = event.get("part")
    finish = part if isinstance(part, dict) else event
    return finish.get("reason") == "stop" and response_message_id(event, finish) == message_id


# Event kinds that start a new step/turn or otherwise invalidate any prior
# response text. Shared by every OpenCode parser so the terminal-reset rule
# cannot diverge between the worker, verifier-progress, and envelope paths.
RESET_EVENT_TYPES = frozenset(
    {"step_start", "tool_use", "tool_call", "tool_result", "tool",
     "retry", "error", "turn.failed", "turn.started", "assistant"}
)


def _is_diagnostic_event(event, *, failed=False) -> bool:
    """Treat message-only notices and explicit error envelopes as diagnostics."""
    if not isinstance(event, dict):
        return False
    if is_error_envelope(event):
        return True
    kind = event.get("type")
    return kind in ("error", "retry") or (
        not kind and (event.get("error") or (failed and event.get("message")))
    )


def classify_single_envelope(envelope, *, failed=False) -> str:
    """Typed single events cannot establish completion."""
    if not isinstance(envelope, dict):
        return "incomplete"
    if _is_diagnostic_event(envelope, failed=failed):
        return "diagnostic"
    if envelope.get("type"):
        return "incomplete"
    return "legacy"


def parse_single_envelope(text, *, failed=False) -> tuple[str, dict | None]:
    """Parse a whole-output single JSON envelope and classify it once.

    Shared by the worker path and the verifier fallback in cli_runner so a
    lone event stream, a diagnostic envelope, and a legacy typeless object
    are judged identically everywhere.
    """
    try:
        envelope = json.loads(text)
    except (ValueError, RecursionError):
        return "invalid", None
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
    decoder = json.JSONDecoder()
    found: dict | None = None
    pos = 0
    while pos < len(text):
        starts = [i for i in (text.find("{", pos), text.find("[", pos)) if i >= 0]
        if not starts:
            break
        start = min(starts)
        try:
            value, end = decoder.raw_decode(text, start)
        except (ValueError, RecursionError):
            # Fail closed on malformed/truncated JSON-structured input
            # (same guard as _last_response): a brace/bracket immediately
            # followed by a quote or another structured opener -- or by
            # nothing -- is a truncated object/array, not prose. Recovering
            # a nested/stale object from it would unwrap error envelopes
            # or resurrect a superseded verdict. Plain prose braces such
            # as "{foo}" or "[note]" are still skipped.
            rest = text[start + 1:].lstrip()
            if not rest or rest[0] in ('"', "{", "["):
                return None
            pos = start + 1
            continue
        if isinstance(value, list):
            return None
        if isinstance(value, dict):
            if found is not None:
                return None
            found = value
        pos = end
    return found


ENVELOPE_KEYS = ("structured_output", "structuredOutput", "text", "content", "message", "result", "data")


def parse_envelope_output(stdout_tail, *, resume_session_id=None, extract_session_id, try_decode, matches):
    """Frame JSON/JSONL and track parent message parts.

    Shared framing for worker and verifier envelope parsing: foreign-session
    events are ignored, sessionless diagnostics/resets still apply, blank
    lines are framing, and non-blank non-JSON or truncated lines reset any
    prior response. Completion itself is enforced by worker_output on
    the original stream before text is retained for this parser.
    """
    def _sanitize_sid(value):
        if isinstance(value, str) and value.strip():
            return sanitize_utf8_value(value.strip())
        return None
    resume_sid = _sanitize_sid(resume_session_id)
    session_id = resume_sid
    structured = None
    try:
        whole = json.loads(stdout_tail.strip())
    except (ValueError, RecursionError):
        whole = None
    # Items preserve framing failures as None markers so trailing garbage
    # or truncated lines reset prior state instead of being dropped.
    items: list = []
    if isinstance(whole, dict):
        items = [whole]
    elif isinstance(whole, list):
        items = [None]
    else:
        for raw_line in stdout_tail.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if not line.startswith("{"):
                items.append(None)
                continue
            try:
                obj = json.loads(line)
            except (ValueError, RecursionError):
                items.append(None)
                continue
            items.append(obj if isinstance(obj, dict) else None)
    parent = resume_sid or next(
        (extract_session_id(obj) for obj in items
         if isinstance(obj, dict) and obj.get("type") == "step_start" and extract_session_id(obj)), None)
    legacy_whole = (isinstance(whole, dict) and not extract_session_id(whole)
                    and not whole.get("type") and "part" not in whole)
    if parent and not legacy_whole:
        session_id = parent
    text_by_msg: dict[tuple, list[str]] = {}
    last_text_key = None
    finished = False

    def _reset():
        nonlocal structured, last_text_key, finished
        text_by_msg.clear()
        last_text_key = None
        structured = None
        finished = False

    for obj in items:
        if obj is None:
            _reset()
            continue
        sid = extract_session_id(obj)
        if parent and sid and sid != parent:
            continue
        if sid:
            session_id = sid
            if not parent and obj.get("type") == "step_start":
                parent = sid
        kind = obj.get("type")
        # Fail closed on an explicit error envelope before any unwrapping
        # of payload keys (result/structured_output/...). Sessionless
        # diagnostics reach here (sid is None) and still reset.
        if is_error_envelope(obj) or kind in RESET_EVENT_TYPES:
            _reset()
            continue
        if kind == "background_wait":
            continue
        if kind == "step_finish":
            part0 = obj.get("part")
            finish = part0 if isinstance(part0, dict) else obj
            has_response = last_text_key is not None or structured is not None
            if finish.get("reason") == "stop" and has_response:
                # A matching stop certifies the current response. The
                # message id must match the retained text when both are
                # present; a textless/stale finish certifies nothing.
                if last_text_key is not None:
                    fmid = str(finish.get("messageID") or obj.get("messageID") or "_default")
                    if fmid != last_text_key[0]:
                        _reset()
                        continue
                finished = True
            else:
                _reset()
            continue
        if kind in ("thinking", "reasoning"):
            # In-step reasoning may interleave with text fragments, but a
            # reasoning event after a stop finish invalidates that finish.
            if finished:
                _reset()
            continue
        if kind not in (None, "text"):
            _reset()
            continue
        if matches(obj) and not is_error_envelope(obj):
            structured = obj
            finished = False
            continue
        part = obj.get("part")
        payload_found = False
        if isinstance(part, dict):
            ptext = part.get("text")
            if isinstance(ptext, str):
                payload_found = True
                was_finished = finished
                finished = False
                mid = str(part.get("messageID") or obj.get("messageID") or "_default")
                # Only fragments of the same part join; validate the
                # last part instead of merging distinct parts. Text after
                # a stop finish starts a new response, never appends.
                pid = part.get("id") if isinstance(part.get("id"), str) else None
                key = (mid, pid)
                if was_finished or key not in text_by_msg:
                    text_by_msg.clear()
                structured = None
                last_text_key = key
                text_by_msg.setdefault(key, []).append(ptext)
            candidate = try_decode(ptext) if not isinstance(ptext, str) else None
            if candidate and not is_error_envelope(candidate) and matches(candidate):
                structured = candidate
                payload_found = True
        for key in ENVELOPE_KEYS:
            candidate = try_decode(obj.get(key))
            if candidate and not is_error_envelope(candidate) and matches(candidate):
                structured = candidate
                payload_found = True
        if kind in (None, "text") and not payload_found:
            # A malformed text event, or a trailing non-matching typeless
            # object, invalidates any prior response instead of leaving
            # it current.
            _reset()
    if structured is None and last_text_key in text_by_msg:
        candidate = _last_response("".join(text_by_msg[last_text_key]))
        if candidate and matches(candidate):
            structured = candidate
    return session_id, structured

def _last_response(text):
    """Read successive complete objects in order, including split text events."""
    decoder = json.JSONDecoder()
    pos = 0
    last = None
    while (start := text.find("{", pos)) >= 0:
        try:
            last, pos = decoder.raw_decode(text, start)
        except (ValueError, RecursionError):
            # Skip prose braces, but do not recover nested examples from
            # a malformed or truncated JSON object.
            pos = start + 1
            if not text[pos:pos + 64].strip() or text[pos:pos + 64].lstrip().startswith('"'):
                return None
    return last


def _child_prefix(raw, parent):
    """Only trust a complete top-level session field before an oversized part."""
    if not parent:
        return False
    text = raw[:65536].decode("utf-8", "replace").lstrip()
    if not text.startswith("{"):
        return False
    decoder = json.JSONDecoder()
    pos = 1
    try:
        for _ in range(32):
            while text[pos].isspace():
                pos += 1
            key, pos = decoder.raw_decode(text, pos)
            while text[pos].isspace():
                pos += 1
            if text[pos] != ":":
                return False
            pos += 1
            while text[pos].isspace():
                pos += 1
            value, pos = decoder.raw_decode(text, pos)
            if key in SESSION_ID_KEYS:
                if not isinstance(value, str) or not value.strip():
                    return False
                # Compare after the same sanitization applied to the
                # parent id (lone surrogates fold to "?"), and share the
                # full key set with extract_session_id_from_obj.
                return sanitize_utf8_value(value.strip()) != sanitize_utf8_value(parent)
            while text[pos].isspace():
                pos += 1
            if text[pos] != ",":
                return False
            pos += 1
    except (ValueError, IndexError, RecursionError):
        pass
    return False


def worker_output(path, resume_id=None, *, failed=False):
    """Keep only the parent stream. Bound both record and retained output sizes."""
    from collections import deque
    import time

    deadline = time.monotonic() + 5
    limit = 1024 * 1024
    parent, failure = (sanitize_utf8_value(resume_id) if resume_id else None), None
    retained = deque()
    size = 0
    with path.open("rb") as stream:
        end = path.stat().st_size
        if end <= limit:
            data = stream.read(end)
            try:
                envelope = json.loads(data)
            except (ValueError, UnicodeError, RecursionError):
                envelope = None
            if isinstance(envelope, dict):
                sid = extract_session_id_from_obj(envelope)
                if not parent and envelope.get("type") and (sid or envelope.get("part")):
                    kind = classify_single_envelope(envelope, failed=failed)
                    if kind == "diagnostic":
                        return sid, "", data.decode("utf-8", "replace")
                    # A start establishes identity only.
                    if envelope.get("type") == "step_start":
                        return sid, "", INCOMPLETE_LOG
                    return None, "", "OpenCode event without parent session"
                if parent and sid and parent != sid:
                    return parent, "", INCOMPLETE_LOG
                text = data.decode("utf-8", "replace")
                kind = classify_single_envelope(envelope, failed=failed)
                if kind == "diagnostic":
                    return parent or sid, "", text
                # A typed event alone cannot prove completion.
                if kind == "incomplete":
                    return parent or sid, "", INCOMPLETE_LOG
                return parent or sid, text, None
            stream.seek(0)
        # Scan the initial file once. Never follow a growing log or retain child data.
        incomplete = expired = False
        stream_started = foreign_session = False
        current_mid = None
        current_pid = None
        finished = False
        pre_parent_errors: list[tuple] = []
        failure_retry_only = True
        text_since_failure = False
        while stream.tell() < end:
            if time.monotonic() >= deadline:
                # Keep terminal parent diagnostics, but never certify partial output.
                incomplete = expired = True
                start = max(stream.tell(), end - limit)
                if start:
                    stream.seek(start - 1)
                    if stream.read(1) != b"\n":
                        stream.readline(min(limit, end - stream.tell()))
                deadline = float("inf")
            raw = stream.readline(min(limit, end - stream.tell()))
            if not raw:
                break
            if len(raw) == limit and stream.tell() < end and not raw.endswith(b"\n"):
                is_child = _child_prefix(raw, parent)
                foreign_session |= is_child
                incomplete |= not is_child
                while raw and not raw.endswith(b"\n") and stream.tell() < end and time.monotonic() < deadline:
                    raw = stream.readline(min(limit, end - stream.tell()))
                continue
            try:
                event = decode_event_line(raw)
            except (ValueError, UnicodeError, RecursionError):
                is_child = _child_prefix(raw, parent)
                foreign_session |= is_child
                incomplete |= not is_child
                continue
            if event is None:
                if raw.strip() and parent:
                    # Trailing/non-JSON garbage after the parent stream
                    # started invalidates any retained/finished response
                    # (banner lines before a parent is established are
                    # still framing and ignored above via parent check).
                    retained.clear()
                    size = 0
                    finished = False
                    text_since_failure = False
                    current_mid = current_pid = None
                continue
            sid = extract_session_id_from_obj(event)
            kind = event.get("type")
            just_established = False
            if not parent and kind == "step_start" and sid:
                parent = sid
                just_established = True
            diagnostic = _is_diagnostic_event(event, failed=failed)
            if not parent and not just_established:
                if diagnostic:
                    # Keep startup errors ordered until parent selection.
                    pre_parent_errors.append((sid, raw.decode("utf-8", "replace"), kind))
                    if sum(len(t) for _, t, _ in pre_parent_errors) > limit:
                        pre_parent_errors = pre_parent_errors[-1:]
                elif sid or kind:
                    incomplete = True
                continue
            if parent and sid != parent and (sid or not diagnostic):
                foreign_session |= bool(sid)
                continue
            if kind:
                stream_started = True
            if kind in ("step_start", "tool_use", "text") or diagnostic:
                finished = False
            if kind == "step_start":
                if parent and sid == parent:
                    incomplete = expired
                    current_mid = None
                    current_pid = None
                    retained.clear()
                    size = 0
                # A new step resets the response, not the provider outcome.
                # Retry diagnostics only expire after completed parent text.
                text_since_failure = False
                if just_established:
                    matching = [(t, k) for esid, t, k in pre_parent_errors if esid in (None, parent)]
                    pre_parent_errors = []
                    if matching:
                        failure_retry_only = all(k == "retry" for _, k in matching)
                        failure = "\n".join(t for t, _ in matching)[-limit:]
            if diagnostic:
                retained.clear()
                size = 0
                if kind != "retry":
                    failure_retry_only = False
                text_since_failure = False
                failure = ((failure or "") + raw.decode("utf-8", "replace"))[-limit:]
                continue
            if not parent or kind == "step_start":
                continue
            part = event.get("part")
            if kind == "step_finish":
                finish = part if isinstance(part, dict) else event
                # Only a stop finish matching retained text certifies it;
                # a textless stop (no current message) certifies nothing.
                finished = bool(current_mid) and finishes_response(event, current_mid)
                if finished:
                    if failure and failure_retry_only and text_since_failure:
                        # Only completed text can clear a retry.
                        failure = None
                        text_since_failure = False
                    # The step is closed: later text with the same
                    # messageID starts a new response, not an append.
                    current_mid = current_pid = None
                else:
                    # Non-stop/mismatched finish reopens the step and
                    # discards text retained before it.
                    retained.clear()
                    size = 0
                    text_since_failure = False
                    current_mid = current_pid = None
                continue
            # Only parent text is a response. Reasoning can interleave
            # with it, but examples in non-response events must never
            # stand in for a result or clear a provider retry.
            if kind in ("thinking", "reasoning"):
                if finished:
                    # A post-stop reasoning/thinking event reopens the
                    # step: the earlier finish no longer certifies the
                    # retained output.
                    retained.clear()
                    size = 0
                    finished = False
                    text_since_failure = False
                    current_mid = current_pid = None
                continue
            if kind != "text":
                retained.clear()
                text_since_failure = finished = False
                current_mid = current_pid = None
                size = 0
                continue
            if not (isinstance(part, dict) and isinstance(part.get("text"), str)):
                # Malformed text invalidates any prior retained response.
                retained.clear()
                size = 0
                finished = False
                text_since_failure = False
                current_mid = current_pid = None
                continue
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                finished = False
                mid = response_message_id(event, part)
                pid = part.get("id") if isinstance(part.get("id"), str) else None
                if mid != current_mid or pid != current_pid:
                    retained.clear()
                    text_since_failure = False
                    current_mid = mid
                    current_pid = pid
                    size = 0
                text_since_failure |= has_response_text(part["text"])
            size += len(raw)
            if size > limit:
                # Never interpret a suffix of an oversized message in isolation.
                retained.clear()
                continue
            retained.append(raw)
    if not parent and pre_parent_errors:
        # Preserve startup failures without a parent.
        failure = "\n".join(t for _, t, _ in pre_parent_errors)[-limit:]
    if (incomplete or size > limit or ((stream_started or current_mid is not None) and not finished)
            or (foreign_session and not retained and not finished)):
        return parent, "", failure or INCOMPLETE_LOG
    return parent, b"".join(retained).decode("utf-8", "replace"), failure


def plain_diagnostics(text: str, parent_session_id=None) -> str:
    # Keep provider prefixes such as HTTP 429 followed by a JSON response
    # while excluding complete event records and their quoted child output.
    # Explicit error envelopes are the exception: their payload may carry
    # the quota/auth detail needed for classification, so keep those lines.
    # When the parent session is established, an error envelope carrying a
    # different session id is a child subagent's diagnostic and must not
    # trigger parent quota/auth classification; sessionless envelopes are
    # kept (they cannot be attributed to a child).
    parent = sanitize_utf8_value(parent_session_id.strip()) if isinstance(parent_session_id, str) and parent_session_id.strip() else None
    kept = []
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith(("{", "[{")):
            try:
                obj = json.loads(stripped)
            except (ValueError, RecursionError):
                continue
            if is_error_envelope(obj):
                sid = extract_session_id_from_obj(obj) if isinstance(obj, dict) else None
                if parent and sid and sid != parent:
                    continue
                kept.append(line)
            continue
        kept.append(line)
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
    data = read_tail(path, tail_bytes + 1)
    if path.stat().st_size > tail_bytes:
        data = data.partition("\n")[2]
    return plain_diagnostics(data, parent_session_id=parent_session_id)
