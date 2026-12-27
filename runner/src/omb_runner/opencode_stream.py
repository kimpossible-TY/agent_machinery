"""OpenCode JSONL framing and provider diagnostics for the standalone runners."""
from __future__ import annotations

import json
from pathlib import Path

from .envelope import SESSION_ID_KEYS, extract_json_objects, extract_session_id_from_obj, is_error_envelope, normalize_session_id, stringified_error_envelope
from .utf8_safe import sanitize_utf8_value

__all__ = [
    "TAIL_BYTES", "INCOMPLETE_LOG", "RESET_EVENT_TYPES", "ENVELOPE_KEYS",
    "decode_event_line", "as_object", "event_kind", "has_response_text",
    "response_message_id", "message_id_string", "is_malformed_message_key",
    "part_id_of", "response_key", "find_structured_payload", "structured_presence",
    "envelope_error_present", "envelope_candidate_present",
    "finishes_response", "is_diagnostic_event",
    "classify_single_envelope", "parse_single_envelope",
    "extract_single_json_object", "parse_envelope_output", "worker_output",
    "plain_diagnostics", "read_tail", "diagnostic_tail", "is_child_line",
    "extract_session_id_from_obj", "is_error_envelope", "EarlyDiagnosticBuffer",
    "normalize_session_id", "stringified_error_envelope",
]

TAIL_BYTES = 65536
INCOMPLETE_LOG = "OpenCode log incomplete or over limit"


def decode_event_line(raw: bytes) -> dict | None:
    """Return an event, skip plain CLI notices, or reject a malformed event."""
    if not raw.lstrip().startswith(b"{"):
        return None
    return json.loads(raw)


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
    retained, exactly as the former ``sum(len(...))`` recomputation did,
    but without rescanning the whole list on every append.
    """

    def __init__(self, limit):
        self.limit = limit
        self.items: list[tuple] = []
        self.size = 0

    def append(self, sid, text, kind):
        self.items.append((sid, text, kind))
        self.size += len(text)
        if self.size > self.limit:
            self.items = self.items[-1:]
            self.size = len(self.items[0][1]) if self.items else 0

    def clear(self):
        self.items = []
        self.size = 0

    def matching(self, parent):
        """Entries attributable to parent (or unattributed); clears buffer."""
        result = [(text, kind) for sid, text, kind in self.items if sid in (None, parent)]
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


def is_malformed_message_key(key) -> bool:
    return isinstance(key, tuple) and len(key) == 2 and key[0] == "malformed"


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
    """Shared structured-envelope policy for every OpenCode parser.

    Keys are evaluated in ``ENVELOPE_KEYS`` priority order across the
    event and its part (``part.text`` is the chunk channel and is
    skipped here). Returns ``(candidate, error)``: an error envelope
    (dict, stringified, or truncated JSON-structured string) in a
    higher-priority key fails closed instead of falling through to
    lower-priority text; otherwise the first value accepted by
    ``candidate_fn`` (schema-validated by the caller) wins. Non-result
    metadata values under generic keys are ignored, never adopted
    verbatim and never blocking the chunk path.
    """
    part_obj = part if isinstance(part, dict) else {}
    for key in ENVELOPE_KEYS:
        for source_is_part, source in ((False, event), (True, part_obj)):
            if source_is_part and key == "text":
                continue
            if not isinstance(source, dict) or key not in source:
                continue
            val = source.get(key)
            if is_error_envelope(val) or stringified_error_envelope(val):
                return None, True
            candidate = candidate_fn(val)
            if candidate is not None:
                return candidate, False
    return None, False


def structured_presence(event, part):
    """Lightweight structured-channel check for stream retainers.

    Returns ``"error"``, ``"contentful"`` or ``None`` considering only
    the explicit ``structured_output``/``structuredOutput`` channels
    on the event or part (in that priority order). ``None``/empty/
    primitive values are not response content; dict/string payloads
    bearing a (non-error) object count as contentful. Schema
    validation itself stays with the envelope parser that consumes
    the retained stream.
    """
    part_obj = part if isinstance(part, dict) else {}
    for key in ("structured_output", "structuredOutput"):
        for source in (event, part_obj):
            if not isinstance(source, dict) or key not in source:
                continue
            val = source.get(key)
            if is_error_envelope(val) or stringified_error_envelope(val):
                return "error"
            if isinstance(val, dict):
                if val:
                    return "contentful"
                continue
            if isinstance(val, str) and val.strip():
                objects = extract_json_objects(val)
                if objects is None:
                    return "error" if stringified_error_envelope(val) else None
                if any(is_error_envelope(o) for o in objects):
                    return "error"
                if objects:
                    return "contentful"
            # null/""/[]/primitives: present but not response content.
    return None


def envelope_error_present(event, part) -> bool:
    """True when any non-text envelope channel carries an error.

    Scans every ``ENVELOPE_KEYS`` channel on the event and its part
    (``part.text`` is the chunk channel and is skipped, exactly as in
    ``find_structured_payload``) for a dict or stringified/truncated
    error envelope. Stream retainers (worker, overflow scan) must use
    this before accepting accompanying body text as a response, so a
    ``result``/metadata-channel error arriving with text cannot let
    that text erase a preceding provider failure.
    """
    part_obj = part if isinstance(part, dict) else {}
    for key in ENVELOPE_KEYS:
        for is_part, source in ((False, event), (True, part_obj)):
            if is_part and key == "text":
                continue
            if not isinstance(source, dict) or key not in source:
                continue
            val = source.get(key)
            if is_error_envelope(val) or stringified_error_envelope(val):
                return True
    return False


def envelope_candidate_present(event, part, validator=None) -> bool:
    """True when a non-text envelope channel carries a payload object.

    With ``validator`` (schema-checked by the caller), only payloads
    the validator accepts count. Without one, any non-empty dict or
    string decoding to at least one object counts -- retention-level
    presence only; completion/retry clearing stays with the schema
    validator in ``parse_envelope_output``.
    """
    part_obj = part if isinstance(part, dict) else {}
    for key in ENVELOPE_KEYS:
        for is_part, source in ((False, event), (True, part_obj)):
            if is_part and key == "text":
                continue
            if not isinstance(source, dict) or key not in source:
                continue
            val = source.get(key)
            if validator is not None:
                if validator(val):
                    return True
                continue
            if isinstance(val, dict):
                if val:
                    return True
            elif isinstance(val, str) and val.strip():
                objects = extract_json_objects(val)
                if objects:
                    return True
    return False


def finishes_response(event, message_id):
    part = event.get("part")
    if part is None:
        finish = event
    elif isinstance(part, dict):
        finish = part
    else:
        return False
    # Per-key fallback (part first, then top-level event), matching the
    # pre-extraction ``_step_field`` rule: a part carrying a reason
    # decides by it, while a part without one inherits the event's
    # top-level ``reason: "stop"``.
    if isinstance(part, dict) and "reason" in part:
        reason = part.get("reason")
    else:
        reason = event.get("reason")
    return reason == "stop" and response_message_id(event, finish) == message_id


# Event kinds that start a new step/turn or otherwise invalidate any prior
# response text. Shared by every OpenCode parser so the terminal-reset rule
# cannot diverge between the worker, verifier-progress, and envelope paths.
RESET_EVENT_TYPES = frozenset(
    {"step_start", "tool_use", "tool_call", "tool_result", "tool",
     "retry", "error", "turn.failed", "turn.started", "assistant"}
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
    if is_diagnostic_event(envelope, failed=failed):
        return "diagnostic"
    if envelope.get("type") is not None:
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
    objects = extract_json_objects(text)
    if objects is None or len(objects) != 1:
        return None
    return objects[0]


ENVELOPE_KEYS = ("structured_output", "structuredOutput", "text", "content", "message", "result", "data")


def parse_envelope_output(stdout_tail, *, resume_session_id=None, extract_session_id=extract_session_id_from_obj,
                          try_decode, matches, require_step_completion=False):
    """Frame JSON/JSONL and track parent message parts.

    Shared framing for worker and verifier envelope parsing: foreign-session
    events are ignored, sessionless diagnostics/resets still apply, blank
    lines are framing, and non-blank non-JSON or truncated lines reset any
    prior response. Structured envelope keys are evaluated in priority order
    before plain text so structured_output blocked/fail cannot be shadowed.
    """
    resume_sid = normalize_session_id(resume_session_id)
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
    parent = resume_sid
    if not parent:
        for obj in items:
            if isinstance(obj, dict) and event_kind(obj) == "step_start":
                sid = extract_session_id(obj)
                if sid:
                    parent = sid
                    break
    session_id = parent
    stream_parent = None
    saw_step_protocol = False
    finished = False
    current_key = None
    text_chunks: list[str] = []
    seen_keys: set[tuple] = set()
    structured = None
    structured_mid = None
    structured_pid = None

    def _reset_response():
        nonlocal structured, current_key, finished, structured_mid, structured_pid
        structured = None
        structured_mid = None
        structured_pid = None
        current_key = None
        text_chunks.clear()
        seen_keys.clear()
        finished = False

    def _apply_structured(candidate, obj, part):
        """Adopt a structured candidate bound to its own message key.

        Superseded text/structured keys stay in ``seen_keys`` so a
        trailing fragment of an earlier part cannot overwrite it.
        Returns False when the candidate belongs to a superseded key.
        """
        nonlocal structured, structured_mid, structured_pid, current_key, finished
        skey = response_key(obj, part if isinstance(part, dict) else {})
        if skey in seen_keys and skey != current_key and skey != (structured_mid, structured_pid):
            return False
        if current_key is not None and current_key != skey:
            seen_keys.add(current_key)
        if structured is not None and (structured_mid, structured_pid) != skey:
            seen_keys.add((structured_mid, structured_pid))
        structured = candidate
        structured_mid, structured_pid = skey
        current_key = None
        text_chunks.clear()
        finished = False
        return True

    for obj in items:
        if obj is None:
            _reset_response()
            continue
        raw_kind = obj.get("type")
        kind = raw_kind if isinstance(raw_kind, str) else None
        malformed_type = raw_kind is not None and not isinstance(raw_kind, str)
        sid = extract_session_id(obj)
        diagnostic = is_diagnostic_event(obj)
        if parent and sid and sid != parent:
            continue
        if parent and sid is None and stream_parent and not (
                diagnostic or is_error_envelope(obj) or kind in RESET_EVENT_TYPES):
            continue
        # A step_finish without an established parent session can never
        # certify buffered text: enter step protocol, discard the buffer,
        # and never leak the foreign session id into the result.
        if kind == "step_finish" and parent is None:
            saw_step_protocol = True
            _reset_response()
            continue
        # Once step protocol has begun with no parent, later events are
        # skipped without overwriting session_id with a foreign id.
        # Legacy typeless/text events remain assignable until then.
        if malformed_type:
            _reset_response()
            continue
        if kind == "step_start":
            saw_step_protocol = True
            if sid and parent is not None and parent == sid:
                session_id = sid
                stream_parent = sid
            _reset_response()
            continue
        if is_error_envelope(obj) or diagnostic or kind in RESET_EVENT_TYPES:
            if parent is not None and sid:
                session_id = sid
            if kind in RESET_EVENT_TYPES:
                saw_step_protocol = True
            _reset_response()
            continue
        if saw_step_protocol and parent is None:
            continue
        if sid:
            session_id = sid
        if kind == "background_wait":
            continue
        if kind == "step_finish":
            saw_step_protocol = True
            if finished and structured is not None and current_key is None:
                # A second, textless step_finish certifies nothing new:
                # parity with the worker/verifier retainers, which
                # discard the previously finished response instead of
                # re-completing it.
                _reset_response()
                continue
            part0 = obj.get("part")
            finish = part0 if isinstance(part0, dict) else (obj if part0 is None else {})
            has_response = structured is not None or current_key is not None
            # Structured payloads are bound to the message that carried
            # them: a finish certifies only its own message, never a
            # payload from another (or a missing-vs-literal) message.
            active_mid = structured_mid if structured is not None else (
                current_key[0] if current_key is not None else None)
            # Per-key reason fallback (part first, then top-level),
            # shared with finishes_response.
            if isinstance(part0, dict) and "reason" in part0:
                reason = part0.get("reason")
            elif part0 is None or isinstance(part0, dict):
                reason = obj.get("reason")
            else:
                reason = None
            if reason == "stop" and has_response:
                if active_mid is None or response_message_id(obj, finish) != active_mid:
                    _reset_response()
                    continue
                if structured is None and current_key is not None:
                    candidate = try_decode("".join(text_chunks))
                    if candidate is not None and matches(candidate) and not is_error_envelope(candidate):
                        structured = candidate
                        structured_mid = current_key[0]
                        structured_pid = current_key[1]
                current_key = None
                text_chunks.clear()
                seen_keys.clear()
                finished = True
            else:
                _reset_response()
            continue
        if kind in ("thinking", "reasoning"):
            if finished or (not saw_step_protocol and structured is not None):
                _reset_response()
            continue
        if kind not in (None, "text"):
            _reset_response()
            continue

        # Envelope payload keys (event or part, structured_output first)
        # take precedence over plain part text; error envelopes in any
        # checked channel fail closed. See find_structured_payload.
        part = obj.get("part")
        def _candidate_fn(value):
            cand = try_decode(value)
            if cand is not None and matches(cand) and not is_error_envelope(cand):
                return cand
            return None
        envelope_candidate, envelope_error = find_structured_payload(obj, part, _candidate_fn)
        if envelope_error:
            _reset_response()
            continue
        if envelope_candidate is not None:
            _apply_structured(envelope_candidate, obj, part)
            continue
        if matches(obj) and not is_error_envelope(obj):
            _apply_structured(obj, obj, part)
            continue

        payload_found = False
        if isinstance(part, dict):
            ptext = part.get("text")
            if isinstance(ptext, str):
                payload_found = True
                if finished:
                    _reset_response()
                key = response_key(obj, part)
                if structured is not None and key == (structured_mid, structured_pid):
                    # Same part as the structured payload: structured
                    # precedence within the part; ignore its text.
                    pass
                elif current_key is None and structured is not None and key in seen_keys:
                    # Trailing fragment of a superseded part after a
                    # structured payload: must not overwrite it.
                    pass
                elif current_key is None:
                    if structured is not None:
                        seen_keys.add((structured_mid, structured_pid))
                    structured = None
                    structured_mid = None
                    structured_pid = None
                    current_key = key
                    seen_keys.add(key)
                    text_chunks.clear()
                    text_chunks.append(ptext)
                elif key == current_key:
                    text_chunks.append(ptext)
                elif key in seen_keys:
                    # A trailing fragment for a superseded part must not
                    # resurrect its earlier payload or replace the current one.
                    pass
                else:
                    structured = None
                    structured_mid = None
                    structured_pid = None
                    current_key = key
                    seen_keys.add(key)
                    text_chunks.clear()
                    text_chunks.append(ptext)
            elif ptext is not None:
                candidate = _candidate_fn(ptext)
                if candidate is not None:
                    _apply_structured(candidate, obj, part)
                    payload_found = True
        if payload_found:
            continue
        _reset_response()
    if require_step_completion and saw_step_protocol and not finished:
        return sanitize_utf8_value(session_id), None
    if structured is None and current_key is not None:
        candidate = try_decode("".join(text_chunks))
        if candidate is not None and matches(candidate) and not is_error_envelope(candidate):
            structured = candidate
    # Session ids compared raw above; sanitize only at this boundary.
    return sanitize_utf8_value(session_id), sanitize_utf8_value(structured)


def is_child_line(raw, parent):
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
                # Compare raw ids (lossy sanitization would collapse
                # distinct lone-surrogate ids into one another), and
                # share the full key set with extract_session_id_from_obj.
                return value.strip() != parent.strip()
            while text[pos].isspace():
                pos += 1
            if text[pos] != ",":
                return False
            pos += 1
    except (ValueError, IndexError, RecursionError):
        pass
    return False


def worker_output(path, resume_id=None, *, failed=False, candidate_matches=None):
    """Keep only the parent stream. Bound both record and retained output sizes.

    ``candidate_matches(value)``, when given, schema-validates
    structured payloads (production passes the worker-result check):
    only a validated payload -- or actual response text -- may clear a
    preceding retry failure. Without it, the legacy structured-channel
    presence rule applies for direct callers.
    """
    from collections import deque
    import time

    deadline = time.monotonic() + 5
    # Per-record and diagnostic bounds stay at 1 MiB, but the retained
    # cumulative response bound is 16 MiB, matching the stdout parse
    # contract (MAX_PARSE_STDOUT_BYTES): a completed response spread
    # over several sub-1MiB records must not be discarded.
    limit = 1024 * 1024
    total_limit = 16 * 1024 * 1024
    parent, failure = normalize_session_id(resume_id), None
    retained = deque()
    size = 0
    with path.open("rb") as stream:
        end = path.stat().st_size
        if end <= total_limit:
            data = stream.read(end)
            text = data.decode("utf-8", "replace")
            kind, envelope = parse_single_envelope(text, failed=failed)
            if isinstance(envelope, dict):
                sid = extract_session_id_from_obj(envelope)
                if not parent and envelope.get("type") is not None and (sid or envelope.get("part")):
                    if kind == "diagnostic":
                        return sanitize_utf8_value(sid), "", text
                    # A start establishes identity only.
                    if event_kind(envelope) == "step_start":
                        return sanitize_utf8_value(sid), "", INCOMPLETE_LOG
                    return None, "", "OpenCode event without parent session"
                if parent and sid and parent != sid:
                    return sanitize_utf8_value(parent), "", INCOMPLETE_LOG
                if kind == "diagnostic":
                    return sanitize_utf8_value(parent or sid), "", text
                # A typed event alone cannot prove completion.
                if kind == "incomplete":
                    return sanitize_utf8_value(parent or sid), "", INCOMPLETE_LOG
                return sanitize_utf8_value(parent or sid), text, None
            stream.seek(0)
        # Scan the initial file once. Never follow a growing log or retain child data.
        incomplete = expired = False
        stream_started = foreign_session = False
        current_mid = None
        current_pid = None
        finished = False
        seen_keys: set[tuple] = set()
        pre_parent_errors = EarlyDiagnosticBuffer(limit)
        failure_retry_only = True
        text_since_failure = False
        while stream.tell() < end:
            if time.monotonic() >= deadline:
                # Keep terminal parent diagnostics, but never certify partial output.
                # Skipping a gap must also drop any active response so a
                # later finish cannot erase a preceding retry diagnostic.
                incomplete = expired = True
                retained.clear()
                size = 0
                finished = False
                text_since_failure = False
                current_mid = current_pid = None
                seen_keys.clear()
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
                is_child = is_child_line(raw, parent)
                foreign_session |= is_child
                incomplete |= not is_child
                if not is_child:
                    retained.clear()
                    size = 0
                    finished = False
                    text_since_failure = False
                    current_mid = current_pid = None
                    seen_keys.clear()
                while raw and not raw.endswith(b"\n") and stream.tell() < end and time.monotonic() < deadline:
                    raw = stream.readline(min(limit, end - stream.tell()))
                continue
            try:
                event = decode_event_line(raw)
            except (ValueError, UnicodeError, RecursionError):
                is_child = is_child_line(raw, parent)
                foreign_session |= is_child
                incomplete |= not is_child
                if not is_child:
                    retained.clear()
                    size = 0
                    finished = False
                    text_since_failure = False
                    current_mid = current_pid = None
                    seen_keys.clear()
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
                    seen_keys.clear()
                continue
            sid = extract_session_id_from_obj(event)
            kind = event_kind(event)
            just_established = False
            if not parent and kind == "step_start" and sid:
                parent = sid
                just_established = True
            diagnostic = is_diagnostic_event(event, failed=failed)
            if not parent and not just_established:
                if diagnostic:
                    # Keep startup errors ordered until parent selection.
                    pre_parent_errors.append(sid, raw.decode("utf-8", "replace"), kind)
                elif sid or kind:
                    incomplete = True
                continue
            if parent and sid != parent and (sid or not (diagnostic or kind in RESET_EVENT_TYPES)):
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
                    seen_keys.clear()
                elif parent and sid is None:
                    # Sessionless step_start resets the response (but must
                    # not clear `incomplete`, which only a parent step may).
                    current_mid = None
                    current_pid = None
                    retained.clear()
                    size = 0
                    seen_keys.clear()
                # A new step resets the response, not the provider outcome.
                # Retry diagnostics only expire after completed parent text.
                text_since_failure = False
                if just_established:
                    matching = pre_parent_errors.matching(parent)
                    if matching:
                        failure_retry_only = all(k == "retry" for _, k in matching)
                        failure = "\n".join(t for t, _ in matching)[-limit:]
            if diagnostic:
                retained.clear()
                size = 0
                seen_keys.clear()
                current_mid = current_pid = None
                if kind != "retry":
                    failure_retry_only = False
                text_since_failure = False
                failure = ((failure or "") + raw.decode("utf-8", "replace"))[-limit:]
                continue
            if not parent or kind == "step_start":
                continue
            part = event.get("part")
            if kind == "step_finish":
                # Only a stop finish matching retained text certifies it;
                # a textless stop (no current message) certifies nothing.
                finished = current_mid is not None and finishes_response(event, current_mid)
                if finished:
                    if failure and failure_retry_only and text_since_failure:
                        # Only completed text can clear a retry.
                        failure = None
                        text_since_failure = False
                    # The step is closed: later text with the same
                    # messageID starts a new response, not an append.
                    current_mid = current_pid = None
                    seen_keys.clear()
                else:
                    # Non-stop/mismatched finish reopens the step and
                    # discards text retained before it.
                    retained.clear()
                    size = 0
                    text_since_failure = False
                    current_mid = current_pid = None
                    seen_keys.clear()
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
                    seen_keys.clear()
                continue
            if kind == "background_wait":
                # Parity with the verifier/envelope parsers: a bare wait
                # notice neither resets nor certifies retained text.
                continue
            if kind != "text" and event.get("type") is not None:
                # Any other typed event (including malformed non-string
                # and empty-string types) resets. Genuinely typeless
                # events fall through to the text/structured path,
                # exactly as in parse_envelope_output.
                retained.clear()
                text_since_failure = finished = False
                current_mid = current_pid = None
                seen_keys.clear()
                size = 0
                continue
            part_text = part.get("text") if isinstance(part, dict) else None
            # Structured channels are evaluated regardless of part.text
            # (shared structured_presence policy): an error envelope
            # in *any* envelope channel (structured_output, result,
            # data, ...) fails closed even when accompanying body text
            # is present, a contentful payload is the response for
            # its message, and null/empty values are not content --
            # they fall through to the text path below.
            presence = structured_presence(event, part)
            if presence == "error" or envelope_error_present(event, part):
                retained.clear()
                size = 0
                finished = False
                text_since_failure = False
                current_mid = current_pid = None
                seen_keys.clear()
                continue
            validated = candidate_matches is not None and envelope_candidate_present(
                event, part, candidate_matches)
            generic = envelope_candidate_present(event, part)
            if presence == "contentful" or validated or generic:
                finished = False
                mid, pid = response_key(event, part if isinstance(part, dict) else {})
                key = (mid, pid)
                if current_mid is not None and key != (current_mid, current_pid) and key in seen_keys:
                    continue
                if mid != current_mid or pid != current_pid:
                    retained.clear()
                    text_since_failure = False
                    current_mid = mid
                    current_pid = pid
                    seen_keys.add(key)
                    size = 0
                # Clearing a retry requires actual response content:
                # a schema-validated payload, response text, or (in
                # validator-less direct-call mode) the legacy
                # structured channel. A generic metadata object alone
                # never clears a preceding failure.
                if validated or has_response_text(part_text) or (
                        candidate_matches is None and presence == "contentful"):
                    text_since_failure = True
            elif not isinstance(part_text, str):
                retained.clear()
                size = 0
                finished = False
                text_since_failure = False
                current_mid = current_pid = None
                seen_keys.clear()
                continue
            else:
                finished = False
                mid = response_message_id(event, part)
                pid = part.get("id") if isinstance(part.get("id"), str) else None
                key = (mid, pid)
                if current_mid is not None and key != (current_mid, current_pid) and key in seen_keys:
                    # Trailing fragment of a superseded part: ignore it
                    # instead of discarding the current response.
                    continue
                if mid != current_mid or pid != current_pid:
                    retained.clear()
                    text_since_failure = False
                    current_mid = mid
                    current_pid = pid
                    seen_keys.add(key)
                    size = 0
                text_since_failure |= has_response_text(part_text)
            size += len(raw)
            if size > total_limit:
                # Never interpret a suffix of an oversized message in isolation.
                retained.clear()
                continue
            retained.append(raw)
    if not parent and pre_parent_errors:
        # Preserve startup failures without a parent.
        failure = "\n".join(pre_parent_errors.texts())[-limit:]
    if (incomplete or size > total_limit or ((stream_started or current_mid is not None) and not finished)
            or (foreign_session and not retained and not finished)):
        return sanitize_utf8_value(parent), "", failure or INCOMPLETE_LOG
    return sanitize_utf8_value(parent), b"".join(retained).decode("utf-8", "replace"), failure


def plain_diagnostics(text: str, parent_session_id=None) -> str:
    # Keep provider prefixes such as HTTP 429 followed by a JSON response
    # while excluding complete event records and their quoted child output.
    # Explicit error envelopes are the exception: their payload may carry
    # the quota/auth detail needed for classification, so keep those lines.
    # When the parent session is established, an error envelope carrying a
    # different session id is a child subagent's diagnostic and must not
    # trigger parent quota/auth classification; sessionless envelopes are
    # kept (they cannot be attributed to a child).
    parent = normalize_session_id(parent_session_id)
    kept = []
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.lstrip()
        if not stripped.startswith(("{", "[{")):
            kept.append(line)
            index += 1
            continue
        # Collect the whole JSON record (which may span many lines when
        # pretty-printed) with one string-aware balance pass, so a
        # child session's multi-line error envelope is classified as a
        # unit instead of leaking its inner lines as plain diagnostics.
        record = [line]
        depth = 0
        in_string = False
        escaped = False
        complete = False
        scan = index
        while scan < len(lines) and not complete:
            for ch in lines[scan]:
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
                        complete = True
                        break
                    if depth < 0:
                        complete = True
                        break
            if not complete:
                scan += 1
                if scan < len(lines):
                    record.append(lines[scan])
        index = scan + 1
        try:
            obj = json.loads("\n".join(record))
        except (ValueError, RecursionError):
            continue
        if is_error_envelope(obj):
            sid = extract_session_id_from_obj(obj) if isinstance(obj, dict) else None
            if parent and sid and sid != parent:
                continue
            kept.extend(record)
        continue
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
