"""OpenCode (`opencode run`) CLI adapter."""
from __future__ import annotations

import io

from ..config import MathRunnerConfig
from ..envelope import extract_json_objects, is_error_envelope
from ..json_policy import json_loads_bounded
from ..opencode_stream import INCOMPLETE_LOG, MAX_PARSE_STDOUT_BYTES, parse_envelope_output, worker_output as _worker_output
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


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("ambiguous legacy record")
    return obj


def _legacy_patch(text, resume_id):
    """Recover one complete span patch from the old typeless JSONL protocol."""
    if "\n" not in text or len(text.encode("utf-8", "surrogatepass")) > MAX_PARSE_STDOUT_BYTES:
        return None
    identity = None
    chunks = []
    try:
        for line in io.StringIO(text):
            event = json_loads_bounded(line, object_pairs_hook=_unique)
            if not isinstance(event, dict) or event.keys() != {"sessionID", "messageID", "part"}:
                return None
            current = (event["sessionID"], event["messageID"])
            if not all(isinstance(v, str) and v.strip() for v in current):
                return None
            if (resume_id and current[0] != resume_id) or (identity and current != identity):
                return None
            identity = current
            part = event["part"]
            if not isinstance(part, dict) or part.keys() != {"text"} or not isinstance(part["text"], str):
                return None
            chunks.append(part["text"])
        if len(chunks) < 2:
            return None
        result = json_loads_bounded("".join(chunks), object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        return None
    if looks_like_span_patch_result(result) and not is_error_envelope(result):
        return identity[0], result
    return None


def worker_output(path, resume_id=None, *, failed=False):
    parent, output, error = _worker_output(
        path, resume_id, failed=failed, candidate_matches=lambda value: _matches(_last_response(value))
    )
    if not failed and error == INCOMPLETE_LOG and not output:
        # Re-read only a bounded legacy log. No typed event, child message,
        # diagnostic or truncated record can enter this compatibility path.
        try:
            with path.open("rb") as stream:
                raw = stream.read(MAX_PARSE_STDOUT_BYTES + 1)
            if len(raw) <= MAX_PARSE_STDOUT_BYTES:
                text = raw.decode("utf-8")
                legacy = _legacy_patch(text, resume_id)
                if legacy:
                    return legacy[0], text, None
        except (OSError, UnicodeError):
            pass
    return parent, output, error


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
        parsed = parse_envelope_output(
            stdout_tail,
            resume_session_id=req.resume_session_id,
            try_decode=_last_response,
            matches=_matches,
        )
        if parsed[1] is None:
            return _legacy_patch(stdout_tail, req.resume_session_id) or parsed
        return parsed
