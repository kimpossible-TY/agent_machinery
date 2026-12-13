"""Base types and JSON extraction helpers for local coding CLI adapters."""
from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Protocol

from ..config import MathRunnerConfig


@dataclass(frozen=True)
class CliRequest:
    run_id: str
    step_name: str
    repo_root: str
    executor: str
    model: str
    effort: str | None
    prompt: str
    resume_session_id: str | None = None
    output_schema_path: str | None = None
    timeout_sec: int = 900
    read_only: bool = False
    log_dir: str = ""
    attempt: int = 1


@dataclass(frozen=True)
class CliResult:
    status: str  # ok | quota_429 | auth_error | timed_out | nonzero_exit | invalid_output | needs_input | blocked
    exit_code: int | None
    session_id: str | None
    structured_output: dict | None
    stdout_log_path: str
    stderr_log_path: str
    error_detail: str | None
    retry_after_sec: int | None


@dataclass(frozen=True)
class AdapterCommand:
    argv: list[str]
    cwd: str
    stdin_text: str | None = None
    last_message_path: str | None = None


class BaseAdapter(Protocol):
    name: str

    def preflight(self, req: CliRequest) -> str | None:
        ...

    def build_command(self, req: CliRequest, config: MathRunnerConfig, last_message_path: str) -> AdapterCommand:
        ...

    def parse_output(
        self,
        req: CliRequest,
        stdout_tail: str,
        last_message_path: str | None,
    ) -> tuple[str | None, dict | None]:
        ...


def looks_like_span_patch_result(obj) -> bool:
    if not isinstance(obj, dict):
        return False
    status = obj.get("status")
    if status not in ("completed", "needs_input", "blocked"):
        return False
    return isinstance(obj.get("patches"), list)


def looks_like_worker_result(obj) -> bool:
    if not isinstance(obj, dict):
        return False
    status = obj.get("status")
    if status not in ("completed", "needs_input", "blocked"):
        return False
    return (
        looks_like_span_patch_result(obj)
        or "changed_files" in obj
        or "summary" in obj
        or "test_summary" in obj
        or "question" in obj
    )


def _normalize_patch_item(item):
    if not isinstance(item, dict):
        return item
    ls = item.get("line_start")
    le = item.get("line_end")
    rep = item.get("replacement_text")
    if (
        isinstance(ls, int)
        and not isinstance(ls, bool)
        and isinstance(le, int)
        and not isinstance(le, bool)
        and isinstance(rep, str)
    ):
        return {
            "line_start": int(ls),
            "line_end": int(le),
            "replacement_text": rep,
        }
    return dict(item)


def normalize_worker_result(obj: dict) -> dict:
    summary = obj.get("summary")
    if not isinstance(summary, str):
        alt = obj.get("test_summary")
        summary = alt if isinstance(alt, str) else ""
    changed = obj.get("changed_files")
    if not isinstance(changed, list):
        changed = []
    issues = obj.get("remaining_issues")
    if not isinstance(issues, list):
        issues = []
    q = obj.get("question")
    if q is not None and not isinstance(q, str):
        q = str(q)
    normalized = {
        "status": str(obj.get("status", "completed")),
        "changed_files": [str(x) for x in changed],
        "summary": summary,
        "remaining_issues": [str(x) for x in issues],
        "question": q,
    }
    if "patches" in obj:
        raw_patches = obj.get("patches")
        if isinstance(raw_patches, list):
            normalized["patches"] = [_normalize_patch_item(p) for p in raw_patches]
        else:
            normalized["patches"] = raw_patches
    if "wiki_updates" in obj:
        normalized["wiki_updates"] = obj["wiki_updates"]
    return normalized


def try_decode_json_dict(value) -> dict | None:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3 and lines[-1].strip().startswith("```"):
            text = "\n".join(lines[1:-1]).strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(text):
        if ch != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(text, idx)
            if isinstance(obj, dict):
                return obj
        except ValueError:
            continue
    return None


def extract_session_id_from_obj(obj) -> str | None:
    if not isinstance(obj, dict):
        return None
    for key in (
        "session_id",
        "sessionId",
        "sessionID",
        "thread_id",
        "threadId",
        "conversation_id",
        "conversationId",
    ):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for nested_key in ("thread", "session", "conversation", "metadata"):
        nested = obj.get(nested_key)
        if isinstance(nested, dict):
            sid = extract_session_id_from_obj(nested)
            if sid:
                return sid
    return None
