"""Antigravity (`agy`) CLI adapter."""
from ..config import RunnerConfig
from .base import (
    AdapterCommand,
    CliRequest,
    parse_terminal_json_output,
)

_AGY_RESULT_KEYS = ("structured_output", "result", "response", "output", "message")


class AgyAdapter:
    name = "agy"

    def preflight(self, req: CliRequest) -> str | None:
        if not req.model or not req.model.strip():
            return "agy_missing_model"
        return None

    def build_command(self, req: CliRequest, config: RunnerConfig, last_message_path: str) -> AdapterCommand:
        mode = "plan" if req.read_only else "accept-edits"
        argv = [
            config.agy_bin,
            "--output-format",
            "json",
            "--model",
            req.model,
        ]
        if req.effort and req.effort != "default":
            argv.extend(["--effort", req.effort])
        argv.extend(["--mode", mode])
        if not req.read_only:
            argv.append("--disable-slash-commands")
        if req.output_schema_path:
            argv.extend(["--json-schema", req.output_schema_path])
        argv.extend(["--print-timeout", f"{req.timeout_sec}s"])
        if req.resume_session_id:
            argv.extend(["--conversation", req.resume_session_id])
        argv.append(f"--print={req.prompt}")
        return AdapterCommand(
            argv=argv,
            cwd=req.repo_root,
            stdin_text=None,
            last_message_path=None,
        )

    def parse_output(self, req: CliRequest, stdout_tail: str, last_message_path: str | None) -> tuple[str | None, dict | None]:
        return parse_terminal_json_output(stdout_tail, _AGY_RESULT_KEYS, req.result_kind)
