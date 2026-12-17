"""OpenCode (`opencode run`) CLI adapter."""
from __future__ import annotations

import json

from ..config import MathRunnerConfig
from ..opencode_stream import _last_response, worker_output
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
