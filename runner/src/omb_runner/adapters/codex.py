"""Codex CLI adapter (`codex exec` and `codex exec resume`)."""
import os
from pathlib import Path

from ..config import RunnerConfig
from ..envelope import iter_jsonl_objects, scan_envelope_channels
from ..utf8_safe import sanitize_utf8_value
from .base import (
    AdapterCommand,
    CliRequest,
    extract_expected_from_envelope,
    extract_last_expected_result,
    extract_session_id_from_obj,
    is_error_envelope,
)

_CODEX_PROTOCOL_TYPES = frozenset(
    {"turn.started", "turn.completed", "turn.failed", "item.started", "item.updated", "item.completed"}
)
_CODEX_ENVELOPE_KEYS = ("last_message", "result", "message", "text")


class CodexAdapter:
    name = "codex"

    def preflight(self, req: CliRequest) -> str | None:
        if not req.model or not req.model.strip():
            return "codex_missing_model"
        return None

    def build_command(self, req: CliRequest, config: RunnerConfig, last_message_path: str) -> AdapterCommand:
        if req.resume_session_id:
            argv = [config.codex_bin, "exec", "resume", req.resume_session_id, "-m", req.model]
        else:
            argv = [config.codex_bin, "exec", "-C", req.repo_root, "-m", req.model]

        if req.effort and req.effort != "default":
            argv.extend(["-c", f'model_reasoning_effort="{req.effort}"'])
        no_sandbox = os.environ.get("OMB_CODEX_NO_SANDBOX", "").strip().lower() in ("1", "true", "yes")
        if req.read_only and not no_sandbox:
            argv.extend(["-c", 'sandbox_mode="read-only"'])
        argv.append("--json")
        if req.output_schema_path:
            argv.extend(["--output-schema", req.output_schema_path])
        argv.extend(["-o", last_message_path, "-"])
        return AdapterCommand(
            argv=argv,
            cwd=req.repo_root,
            stdin_text=req.prompt,
            last_message_path=last_message_path,
        )

    def parse_output(self, req: CliRequest, stdout_tail: str, last_message_path: str | None) -> tuple[str | None, dict | None]:
        has_last_message = False
        last_message_struct = None
        if last_message_path and Path(last_message_path).is_file():
            raw = Path(last_message_path).read_text(encoding="utf-8", errors="replace")
            if raw.strip():
                has_last_message = True
                last_message_struct = extract_last_expected_result(raw, req.result_kind)

        session_id = None
        fallback_struct: dict | None = None
        saw_turn_protocol = False
        turn_open = False
        # Shared "\n" JSONL framing + safe decode (envelope owner):
        # split("\n") never splits unescaped U+2028/U+2029 inside JSON
        # strings, CRLF is stripped per line, and malformed /
        # deeply-nested (RecursionError) lines yield None so they
        # reset -- never resurrect -- any prior candidate.
        for event in iter_jsonl_objects(stdout_tail):
            if event is None:
                fallback_struct = None
                continue
            sid = extract_session_id_from_obj(event)
            if sid:
                session_id = sid
            if has_last_message:
                continue
            if is_error_envelope(event):
                fallback_struct = None
                turn_open = False
                continue

            ev_type = event.get("type") if isinstance(event.get("type"), str) else None
            if ev_type is not None:
                if ev_type in _CODEX_PROTOCOL_TYPES:
                    saw_turn_protocol = True
                if ev_type == "thread.started":
                    fallback_struct = None
                    turn_open = False
                elif ev_type == "turn.started":
                    fallback_struct = None
                    turn_open = True
                elif ev_type == "turn.completed":
                    turn_open = False
                elif ev_type in ("turn.failed", "error"):
                    fallback_struct = None
                    turn_open = False
                elif ev_type in ("item.started", "item.updated"):
                    fallback_struct = None
                    turn_open = True
                elif ev_type == "item.completed":
                    turn_open = True
                    item = event.get("item")
                    if isinstance(item, dict) and item.get("type") == "agent_message":
                        # Common fail-closed channel policy: an error on the
                        # item itself or in either text/message channel
                        # (error object, stringified or truncated error)
                        # rejects the whole item instead of falling back to
                        # the other channel. The ``v is item`` guard keeps
                        # the scanner's self-fallback from treating the
                        # item dict itself as a payload channel.
                        candidate, has_error = scan_envelope_channels(
                            item,
                            ("text", "message"),
                            lambda v: None if v is item else extract_last_expected_result(v, req.result_kind),
                        )
                        fallback_struct = None if has_error else candidate
                    else:
                        fallback_struct = None
                else:
                    fallback_struct = None
            else:
                if event.get("type") is not None or saw_turn_protocol:
                    # Malformed non-string type fails closed like the
                    # other adapters; legacy typeless envelopes only
                    # count before any turn protocol was seen.
                    fallback_struct = None
                else:
                    fallback_struct = extract_expected_from_envelope(
                        event,
                        _CODEX_ENVELOPE_KEYS,
                        req.result_kind,
                    )

        if has_last_message:
            return sanitize_utf8_value(session_id), last_message_struct
        if saw_turn_protocol and turn_open:
            return sanitize_utf8_value(session_id), None
        return sanitize_utf8_value(session_id), fallback_struct
