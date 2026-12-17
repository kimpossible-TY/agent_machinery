"""OpenCode (`opencode run`) CLI adapter."""
from __future__ import annotations

import json

from ..config import MathRunnerConfig
from .base import (
    AdapterCommand,
    CliRequest,
    extract_session_id_from_obj,
    looks_like_span_patch_result,
    looks_like_worker_result,
    try_decode_json_dict,
)


class OpencodeAdapter:
    name = "opencode"

    def preflight(self, req: CliRequest) -> str | None:
        if not req.model or "/" not in req.model or any(ch.isspace() for ch in req.model):
            return "opencode_model_missing_provider_prefix"
        return None

    def build_command(self, req: CliRequest, config: MathRunnerConfig, last_message_path: str) -> AdapterCommand:
        argv = [
            config.opencode_bin,
            "run",
            "--format",
            "json",
            "--model",
            req.model,
            "--archived",
        ]
        if not req.read_only:
            argv.append("--auto")
        if req.resume_session_id:
            argv.extend(["--session", req.resume_session_id])
        argv.extend(["--", req.prompt])
        return AdapterCommand(
            argv=argv,
            cwd=req.repo_root,
            stdin_text=None,
            last_message_path=None,
        )

    def parse_output(
        self,
        req: CliRequest,
        stdout_tail: str,
        last_message_path: str | None,
    ) -> tuple[str | None, dict | None]:
        session_id = req.resume_session_id
        structured = None

        try:
            whole = json.loads(stdout_tail.strip())
        except ValueError:
            whole = None
        objs = [whole] if isinstance(whole, dict) else []
        if not objs:
            for raw_line in stdout_tail.splitlines():
                line = raw_line.strip()
                if line.startswith("{"):
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(obj, dict):
                        objs.append(obj)

        parent = req.resume_session_id or next(
            (extract_session_id_from_obj(obj) for obj in objs if obj.get("type") == "step_start"), None)
        if parent and not (isinstance(whole, dict) and not extract_session_id_from_obj(whole)
                           and not whole.get("type") and "part" not in whole):
            objs = [obj for obj in objs if extract_session_id_from_obj(obj) == parent]
            session_id = parent
        text_by_msg: dict[tuple, list[str]] = {}
        last_text_key = None
        for obj in objs:
            if obj.get("type") in ("step_start", "tool_use", "retry", "error"):
                text_by_msg.clear()
                last_text_key = None
                structured = None
                continue
            sid = extract_session_id_from_obj(obj)
            if sid:
                session_id = sid
            if looks_like_span_patch_result(obj) or looks_like_worker_result(obj):
                structured = obj
                continue
            part = obj.get("part")
            if isinstance(part, dict):
                ptext = part.get("text")
                if isinstance(ptext, str):
                    mid = str(part.get("messageID") or obj.get("messageID") or "_default")
                    pid = part.get("id") if isinstance(part.get("id"), str) else None
                    key = (mid, pid)
                    if key not in text_by_msg:
                        text_by_msg.clear()
                    structured = None
                    last_text_key = key
                    text_by_msg.setdefault(key, []).append(ptext)
                candidate = try_decode_json_dict(ptext) if not isinstance(ptext, str) else None
                if candidate and (looks_like_span_patch_result(candidate) or looks_like_worker_result(candidate)):
                    structured = candidate
            for key in ("structured_output", "structuredOutput", "text", "content", "message", "result", "data"):
                candidate = try_decode_json_dict(obj.get(key))
                if candidate and (looks_like_span_patch_result(candidate) or looks_like_worker_result(candidate)):
                    structured = candidate

        if structured is None and last_text_key in text_by_msg:
            for chunks in (text_by_msg[last_text_key],):
                candidate = _last_response("".join(chunks))
                if candidate and (looks_like_span_patch_result(candidate) or looks_like_worker_result(candidate)):
                    structured = candidate
        return session_id, structured


def _is_diagnostic_event(event, *, failed=False) -> bool:
    """Single diagnostic predicate shared by all OpenCode stream readers.

    A typeless ``message``-only event counts only on a failed run, so a
    healthy stream's incidental message fields are not provider errors.
    """
    kind = event.get("type")
    return kind in ("error", "retry") or (
        not kind and (event.get("error") or (failed and event.get("message")))
    )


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
                    if envelope.get("type") in ("error", "retry") or envelope.get("error"):
                        return sid, "", data.decode("utf-8", "replace")
                    # A lone step_start establishes the parent but proves
                    # nothing completed; other lone typed events cannot
                    # establish a parent at all.
                    if envelope.get("type") == "step_start":
                        return sid, "", "OpenCode log incomplete or over limit"
                    return None, "", "OpenCode event without parent session"
                if parent and sid and parent != sid:
                    return parent, "", None
                text = data.decode("utf-8", "replace")
                if _is_diagnostic_event(envelope, failed=failed):
                    return parent or sid, "", text
                # A lone stream-typed envelope must meet the same
                # completion condition as the JSONL path below: any
                # stream event without its step_finish is incomplete,
                # never a finished response (even on exit 0 / resumed
                # sessions). Typeless envelopes keep the legacy path.
                if envelope.get("type") in ("text", "step_start", "tool_use", "step_finish"):
                    return parent or sid, "", "OpenCode log incomplete or over limit"
                return parent or sid, text, None
            stream.seek(0)
        # Scan the initial file once. Never follow a growing log or retain child data.
        incomplete = expired = False
        stream_started = False
        current_mid = None
        current_pid = None
        finished = False
        pre_parent_errors: list[tuple] = []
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
                incomplete = incomplete or not _child_prefix(raw, parent)
                while raw and not raw.endswith(b"\n") and stream.tell() < end and time.monotonic() < deadline:
                    raw = stream.readline(min(limit, end - stream.tell()))
                continue
            if not raw.strip():
                continue
            try:
                event = json.loads(raw)
            except (ValueError, UnicodeError, RecursionError):
                if raw.lstrip().startswith(b"{") and not _child_prefix(raw, parent):
                    incomplete = True
                continue
            if not isinstance(event, dict):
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
                    pre_parent_errors.append((sid, raw.decode("utf-8", "replace")))
                    if sum(len(t) for _, t in pre_parent_errors) > limit:
                        pre_parent_errors = pre_parent_errors[-1:]
                elif sid:
                    incomplete = True
                continue
            if parent and sid != parent and (sid or not diagnostic):
                continue
            if kind in ("step_start", "tool_use", "text", "step_finish"):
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
                failure = None
                if just_established:
                    matching = [t for esid, t in pre_parent_errors if esid in (None, parent)]
                    pre_parent_errors = []
                    parts = ([prior_failure] if prior_failure else []) + matching
                    if parts:
                        failure = "\n".join(parts)[-limit:]
            if diagnostic:
                retained.clear()
                size = 0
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
                continue
            if kind == "tool_use":
                retained.clear()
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
                    current_mid = mid
                    current_pid = pid
                    size = 0
            size += len(raw)
            if size > limit:
                # Never interpret a suffix of an oversized message in isolation.
                retained.clear()
                continue
            retained.append(raw)
    if not parent and pre_parent_errors:
        failure = "\n".join(t for _, t in pre_parent_errors)[-limit:]
    if incomplete or size > limit or (stream_started and not finished) or (current_mid is not None and not finished):
        return parent, "", failure or "OpenCode log incomplete or over limit"
    return parent, b"".join(retained).decode("utf-8", "replace"), failure
