"""Shared OpenCode stream/diagnostic parsing policy for standalone runners.

Edit model-selector/src/model_selector/opencode_stream.py and copy it unchanged
to the standalone packages. A repository test checks these vendored copies.
"""
from __future__ import annotations

import json
from pathlib import Path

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


def extract_session_id_from_obj(obj) -> str | None:
    if not isinstance(obj, dict):
        return None
    for key in ("session_id", "sessionId", "sessionID", "thread_id", "threadId", "conversation_id", "conversationId"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for nested_key in ("thread", "session", "conversation", "metadata"):
        nested = obj.get(nested_key)
        if isinstance(nested, dict):
            sid = extract_session_id_from_obj(nested)
            if sid:
                return sid
    return None


def _is_diagnostic_event(event, *, failed=False) -> bool:
    """Single diagnostic predicate shared by worker and review paths.

    A typeless ``message``-only event counts only on a failed run, so a
    healthy stream's incidental message fields are not provider errors.
    """
    kind = event.get("type")
    return kind in ("error", "retry") or (
        not kind and (event.get("error") or (failed and event.get("message")))
    )


def classify_single_envelope(envelope, *, failed=False) -> str:
    """Classify a lone JSON envelope with the JSONL stream rules.

    Returns ``diagnostic`` (provider error), ``incomplete`` (a lone
    stream-typed event, which by itself has no step_finish-completed
    message) or ``legacy`` (a typeless single-object response, the
    pre-streaming format). A typeless envelope whose ``error`` field is
    null is *not* a diagnostic: the shared predicate treats only a
    truthy error as failure, exactly as in the JSONL path.
    """
    if _is_diagnostic_event(envelope, failed=failed):
        return "diagnostic"
    if envelope.get("type"):
        return "incomplete"
    return "legacy"


ENVELOPE_KEYS = ("structured_output", "structuredOutput", "text", "content", "message", "result", "data")


def parse_envelope_output(stdout_tail, *, resume_session_id=None, extract_session_id, try_decode, matches):
    """Single owner for OpenCode JSON/JSONL envelope framing and part tracking.

    Adapters supply only their result predicate (``matches``) and their
    session-id/JSON-decode helpers; the framing, parent-session filtering,
    step_start/tool_use/retry/error resets, (messageID, partId) replacement
    tracking and ``_last_response`` fallback live here exactly once.
    """
    session_id = resume_session_id
    structured = None
    try:
        whole = json.loads(stdout_tail.strip())
    except (ValueError, RecursionError):
        whole = None
    objs = [whole] if isinstance(whole, dict) else []
    if not objs:
        for raw_line in stdout_tail.splitlines():
            line = raw_line.strip()
            if line.startswith("{"):
                try:
                    obj = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(obj, dict):
                    objs.append(obj)
    parent = resume_session_id or next(
        (extract_session_id(obj) for obj in objs if obj.get("type") == "step_start"), None)
    if parent and not (isinstance(whole, dict) and not extract_session_id(whole)
                       and not whole.get("type") and "part" not in whole):
        objs = [obj for obj in objs if extract_session_id(obj) == parent]
        session_id = parent
    text_by_msg: dict[tuple, list[str]] = {}
    last_text_key = None
    for obj in objs:
        if obj.get("type") in ("step_start", "tool_use", "retry", "error"):
            text_by_msg.clear()
            last_text_key = None
            structured = None
            continue
        sid = extract_session_id(obj)
        if sid:
            session_id = sid
        if matches(obj):
            structured = obj
            continue
        part = obj.get("part")
        if isinstance(part, dict):
            ptext = part.get("text")
            if isinstance(ptext, str):
                mid = str(part.get("messageID") or obj.get("messageID") or "_default")
                # Only fragments of the same part join; validate the
                # last part instead of merging distinct parts.
                pid = part.get("id") if isinstance(part.get("id"), str) else None
                key = (mid, pid)
                if key not in text_by_msg:
                    text_by_msg.clear()
                structured = None
                last_text_key = key
                text_by_msg.setdefault(key, []).append(ptext)
            candidate = try_decode(ptext) if not isinstance(ptext, str) else None
            if candidate and matches(candidate):
                structured = candidate
        for key in ENVELOPE_KEYS:
            candidate = try_decode(obj.get(key))
            if candidate and matches(candidate):
                structured = candidate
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
            if key in ("sessionID", "sessionId", "session_id"):
                return isinstance(value, str) and bool(value.strip()) and value.strip() != parent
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
    parent, failure = resume_id, None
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
                    # A lone step_start establishes the parent but proves
                    # nothing completed; other lone typed events cannot
                    # establish a parent at all.
                    if envelope.get("type") == "step_start":
                        return sid, "", INCOMPLETE_LOG
                    return None, "", "OpenCode event without parent session"
                if parent and sid and parent != sid:
                    return parent, "", INCOMPLETE_LOG
                text = data.decode("utf-8", "replace")
                kind = classify_single_envelope(envelope, failed=failed)
                if kind == "diagnostic":
                    return parent or sid, "", text
                # A lone stream-typed envelope must meet the same
                # completion condition as the JSONL path below: any
                # stream event without its step_finish is incomplete,
                # never a finished response (even on exit 0 / resumed
                # sessions). Typeless envelopes keep the legacy path.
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
                    # Buffer every startup failure in arrival order until
                    # the parent identity is known -- including
                    # session-less diagnostics, which previously wrote
                    # straight to `failure` and shadowed (dropped) any
                    # session-carrying provider error buffered beside
                    # them. At step_start only parent/unattributed
                    # entries survive; with no step_start at all, this
                    # ordered buffer is the preserved provider error.
                    pre_parent_errors.append((sid, raw.decode("utf-8", "replace"), kind))
                    if sum(len(t) for _, t, _ in pre_parent_errors) > limit:
                        pre_parent_errors = pre_parent_errors[-1:]
                elif sid:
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
                prior_failure = failure
                prior_retry_only = failure_retry_only
                failure = None
                failure_retry_only = True
                text_since_failure = False
                if just_established:
                    matching = [(t, k) for esid, t, k in pre_parent_errors if esid in (None, parent)]
                    pre_parent_errors = []
                    parts = ([prior_failure] if prior_failure else []) + [t for t, _ in matching]
                    failure_retry_only = (prior_retry_only if prior_failure else True) and all(
                        k == "retry" for _, k in matching)
                    if parts:
                        failure = "\n".join(parts)[-limit:]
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
                # step_finish(stop) completes the step: it must match the
                # tracked message when one is known, and a finish with no
                # tracked message (tool-only/empty step) still completes.
                finished = (finish.get("reason") == "stop"
                            and (current_mid is None
                                 or (finish.get("messageID") or event.get("messageID") or "_default") == current_mid))
                if finished and failure and failure_retry_only and text_since_failure:
                    # The provider recovered: this step emitted text after
                    # the retry and completed cleanly, so the retry is not
                    # a failure of the finished output. Terminal errors
                    # (failure_retry_only False) and unrecovered retries
                    # (no text since the diagnostic) are preserved.
                    failure = None
                    text_since_failure = False
                continue
            if kind == "tool_use":
                retained.clear()
                text_since_failure = False
                tool_part = part if isinstance(part, dict) else event
                current_mid = tool_part.get("messageID") or event.get("messageID") or None
                current_pid = None
                size = 0
                continue
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                finished = False
                mid = part.get("messageID") or event.get("messageID") or "_default"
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
        # No step_start ever arrived: a startup failure is the only stream
        # content, so preserve it instead of a generic incomplete marker.
        # Child events after a parent step_start are handled above and
        # remain excluded.
        failure = "\n".join(t for _, t, _ in pre_parent_errors)[-limit:]
    if (incomplete or size > limit or ((stream_started or current_mid is not None) and not finished)
            or (foreign_session and not retained and not finished)):
        return parent, "", failure or INCOMPLETE_LOG
    return parent, b"".join(retained).decode("utf-8", "replace"), failure


def plain_diagnostics(text: str) -> str:
    # Keep provider prefixes such as HTTP 429 followed by a JSON response
    # while excluding complete event records and their quoted child output.
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith(("{", "[{")))


def read_tail(path: Path, max_bytes: int = TAIL_BYTES) -> str:
    if not path.is_file():
        return ""
    size = path.stat().st_size
    with path.open("rb") as stream:
        if size > max_bytes:
            stream.seek(size - max_bytes)
        return stream.read(max_bytes).decode("utf-8", errors="replace")


def diagnostic_tail(path, tail_bytes: int = TAIL_BYTES) -> str:
    if not path.is_file():
        return ""
    data = read_tail(path, tail_bytes + 1)
    if path.stat().st_size > tail_bytes:
        data = data.partition("\n")[2]
    return plain_diagnostics(data)
