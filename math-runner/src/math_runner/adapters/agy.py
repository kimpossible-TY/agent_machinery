"""Antigravity (`agy`) CLI adapter."""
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


class AgyAdapter:
    name = "agy"

    def preflight(self, req: CliRequest) -> str | None:
        if not req.model or not req.model.strip():
            return "agy_missing_model"
        return None

    def build_command(self, req: CliRequest, config: MathRunnerConfig, last_message_path: str) -> AdapterCommand:
        mode = "plan" if req.read_only else "accept-edits"
        argv = [
            config.agy_bin,
            "--output-format",
            "json",
            "--model",
            req.model,
        ]
        if req.effort and req.effort not in ("default", "model-defined"):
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

    def parse_output(
        self,
        req: CliRequest,
        stdout_tail: str,
        last_message_path: str | None,
    ) -> tuple[str | None, dict | None]:
        session_id = None
        structured = None

        objects = []
        try:
            whole = json.loads(stdout_tail.strip())
        except ValueError:
            whole = None
        if isinstance(whole, dict):
            objects.append(whole)
        else:
            for raw_line in stdout_tail.splitlines():
                line = raw_line.strip()
                if line.startswith("{"):
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(obj, dict):
                        objects.append(obj)

        for obj in objects:
            sid = extract_session_id_from_obj(obj)
            if sid:
                session_id = sid
            if looks_like_span_patch_result(obj) or looks_like_worker_result(obj):
                structured = obj
                continue
            for key in ("structured_output", "structuredOutput", "result", "response", "output", "message", "data"):
                candidate = try_decode_json_dict(obj.get(key))
                if candidate and (looks_like_span_patch_result(candidate) or looks_like_worker_result(candidate)):
                    structured = candidate
        return session_id, structured
