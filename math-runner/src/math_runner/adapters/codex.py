"""Codex CLI adapter (`codex exec` / `codex exec resume`)."""
from __future__ import annotations

from pathlib import Path

from ..config import MathRunnerConfig
from ..envelope import is_error_envelope, iter_jsonl_objects
from .base import (
    AdapterCommand,
    CliRequest,
    extract_session_id_from_obj,
    looks_like_worker_result,
    try_decode_json_dict,
)


def _event_outputs(event):
    yield event
    item = event.get("item")
    if isinstance(item, dict):
        if is_error_envelope(item):
            yield item
        yield try_decode_json_dict(item.get("text")) or try_decode_json_dict(item.get("message"))
        blocks = item.get("content")
        if isinstance(blocks, list):
            for block in blocks:
                if isinstance(block, dict):
                    yield block if is_error_envelope(block) else try_decode_json_dict(block.get("text"))
    for key in ("structured_output", "last_message", "result", "message", "text"):
        yield try_decode_json_dict(event.get(key))


class CodexAdapter:
    name = "codex"

    def preflight(self, req: CliRequest) -> str | None:
        if not req.model or not req.model.strip():
            return "codex_missing_model"
        return None

    def build_command(self, req: CliRequest, config: MathRunnerConfig, last_message_path: str) -> AdapterCommand:
        if req.resume_session_id:
            argv = [
                config.codex_bin,
                "exec",
                "resume",
                "--skip-git-repo-check",
                req.resume_session_id,
                "-m",
                req.model,
            ]
        else:
            argv = [
                config.codex_bin,
                "exec",
                "--skip-git-repo-check",
                "-C",
                req.repo_root,
                "-m",
                req.model,
            ]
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

    def parse_output(
        self,
        req: CliRequest,
        stdout_tail: str,
        last_message_path: str | None,
    ) -> tuple[str | None, dict | None]:
        session_id = None
        fallback_struct = None
        for event in iter_jsonl_objects(stdout_tail):
            if event is None:
                continue
            sid = extract_session_id_from_obj(event)
            if sid:
                session_id = sid
            for candidate in _event_outputs(event):
                if is_error_envelope(candidate):
                    fallback_struct = candidate
                    break
                if looks_like_worker_result(candidate):
                    fallback_struct = candidate

        if is_error_envelope(fallback_struct):
            return session_id, fallback_struct
        structured = None
        if last_message_path and Path(last_message_path).is_file():
            raw = Path(last_message_path).read_text(encoding="utf-8", errors="replace")
            candidate = try_decode_json_dict(raw)
            if is_error_envelope(candidate) or looks_like_worker_result(candidate):
                structured = candidate
        if structured is None:
            structured = fallback_struct
        return session_id, structured
