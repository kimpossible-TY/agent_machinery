"""Cursor CLI fallback adapter slot."""
import json

from ..config import RunnerConfig
from .base import (
    AdapterCommand,
    CliRequest,
    extract_session_id_from_obj,
    looks_like_expected_result,
    try_decode_json_dict,
)


class CursorAdapter:
    name = "cursor"

    def preflight(self, req: CliRequest) -> str | None:
        if not req.model or not req.model.strip():
            return "cursor_missing_model"
        return None

    def build_command(self, req: CliRequest, config: RunnerConfig, last_message_path: str) -> AdapterCommand:
        argv = [config.cursor_bin, "--print", "--output-format", "json", "--model", req.model]
        if req.resume_session_id:
            argv.extend(["--resume", req.resume_session_id])
        return AdapterCommand(
            argv=argv,
            cwd=req.repo_root,
            stdin_text=req.prompt,
            last_message_path=None,
        )

    def parse_output(self, req: CliRequest, stdout_tail: str, last_message_path: str | None) -> tuple[str | None, dict | None]:
        session_id = None
        structured = None
        for raw_line in stdout_tail.splitlines():
            line = raw_line.strip()
            if not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            sid = extract_session_id_from_obj(obj)
            if sid:
                session_id = sid
            if looks_like_expected_result(obj, req.result_kind):
                structured = obj
            for key in ("structured_output", "result", "response", "text"):
                candidate = try_decode_json_dict(obj.get(key))
                if candidate and looks_like_expected_result(candidate, req.result_kind):
                    structured = candidate
        return session_id, structured
