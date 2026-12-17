"""OpenCode (`opencode run`) CLI adapter."""
from __future__ import annotations

from ..config import MathRunnerConfig
from ..opencode_stream import parse_envelope_output, worker_output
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
        return parse_envelope_output(
            stdout_tail,
            resume_session_id=req.resume_session_id,
            extract_session_id=extract_session_id_from_obj,
            try_decode=try_decode_json_dict,
            matches=lambda obj: looks_like_span_patch_result(obj) or looks_like_worker_result(obj),
        )
