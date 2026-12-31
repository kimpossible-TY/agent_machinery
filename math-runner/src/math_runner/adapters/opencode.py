"""OpenCode (`opencode run`) CLI adapter."""
from __future__ import annotations

from ..config import MathRunnerConfig
from ..envelope import extract_json_objects, is_error_envelope
from ..opencode_stream import parse_envelope_output, worker_output as _worker_output
from .base import (
    AdapterCommand,
    CliRequest,
    looks_like_span_patch_result,
    looks_like_worker_result,
)


def _matches(obj) -> bool:
    return looks_like_span_patch_result(obj) or looks_like_worker_result(obj)


def _last_response(value):
    if isinstance(value, dict):
        return value
    # Only top-level objects in a completed response can be results.
    # Do not let earlier drafts mask a final question or a provider failure.
    objects = extract_json_objects(value)
    if not objects or any(is_error_envelope(obj) for obj in objects):
        return None
    return next((obj for obj in reversed(objects) if _matches(obj)), None)


def worker_output(path, resume_id=None, *, failed=False):
    return _worker_output(path, resume_id, failed=failed, candidate_matches=_matches)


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
            try_decode=_last_response,
            matches=_matches,
        )
