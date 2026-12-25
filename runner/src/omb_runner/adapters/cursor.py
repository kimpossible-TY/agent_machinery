"""Cursor CLI fallback adapter slot."""
from ..config import RunnerConfig
from .base import (
    AdapterCommand,
    CliRequest,
    parse_terminal_json_output,
)

_CURSOR_RESULT_KEYS = ("structured_output", "result", "response", "text", "message")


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
        return parse_terminal_json_output(stdout_tail, _CURSOR_RESULT_KEYS, req.result_kind)
