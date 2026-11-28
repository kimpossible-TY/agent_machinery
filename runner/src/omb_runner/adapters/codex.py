"""Codex CLI adapter (`codex exec` and `codex exec resume`)."""
import json
from pathlib import Path

from ..config import RunnerConfig
from .base import (
    AdapterCommand,
    CliRequest,
    extract_session_id_from_obj,
    looks_like_expected_result,
    try_decode_json_dict,
)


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
        if req.read_only:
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
        session_id = None
        fallback_struct = None
        for raw_line in stdout_tail.splitlines():
            line = raw_line.strip()
            if not line.startswith("{"):
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            sid = extract_session_id_from_obj(event)
            if sid:
                session_id = sid
            if looks_like_expected_result(event, req.result_kind):
                fallback_struct = event
            item = event.get("item")
            if isinstance(item, dict):
                candidate = try_decode_json_dict(item.get("text")) or try_decode_json_dict(item.get("message"))
                if candidate and looks_like_expected_result(candidate, req.result_kind):
                    fallback_struct = candidate
            for key in ("last_message", "result", "message", "text"):
                candidate = try_decode_json_dict(event.get(key))
                if candidate and looks_like_expected_result(candidate, req.result_kind):
                    fallback_struct = candidate

        structured = None
        if last_message_path and Path(last_message_path).is_file():
            raw = Path(last_message_path).read_text(encoding="utf-8", errors="replace")
            candidate = try_decode_json_dict(raw)
            if candidate is not None:
                structured = candidate
        if structured is None:
            structured = fallback_struct
        return session_id, structured
