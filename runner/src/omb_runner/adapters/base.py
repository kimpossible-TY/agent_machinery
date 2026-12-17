"""Base types and shared JSON extraction helpers for CLI execution adapters."""
from dataclasses import dataclass
import json
from typing import Protocol

from ..config import RunnerConfig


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
    result_kind: str = "worker"  # "worker" | "verifier"
    quota_group: str | None = None
    env_overrides: tuple[tuple[str, str], ...] = ()
    egm_checked_sha: str | None = None
    egm_observe_after_sec: int | None = None
    egm_required_jobs: tuple[str, ...] = ()
    require_final_report: bool = False


@dataclass(frozen=True)
class CliResult:
    status: str  # ok | quota_429 | auth_error | transient_error | timed_out | nonzero_exit | invalid_output | needs_input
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
    env_overrides: tuple[tuple[str, str], ...] = ()


class BaseAdapter(Protocol):
    name: str

    def preflight(self, req: CliRequest) -> str | None:
        ...

    def build_command(self, req: CliRequest, config: RunnerConfig, last_message_path: str) -> AdapterCommand:
        ...

    def parse_output(self, req: CliRequest, stdout_tail: str, last_message_path: str | None) -> tuple[str | None, dict | None]:
        ...


WORKER_RESULT_KEYS = frozenset({"status", "changed_files", "commit_sha", "test_summary", "remaining_issues", "question"})
VERIFIER_RESULT_KEYS = frozenset({"role", "verdict", "findings", "checked_sha", "evidence", "unverified_items", "next_action"})


def looks_like_worker_result(obj) -> bool:
    return isinstance(obj, dict) and WORKER_RESULT_KEYS.issubset(obj.keys())


def looks_like_verifier_result(obj) -> bool:
    return isinstance(obj, dict) and VERIFIER_RESULT_KEYS.issubset(obj.keys())


def looks_like_expected_result(obj, result_kind: str = "worker") -> bool:
    if result_kind == "verifier":
        return looks_like_verifier_result(obj)
    return looks_like_worker_result(obj)


def try_decode_json_dict(value, *, single_object=False) -> dict | None:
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
    if single_object:
        # Allow surrounding prose without accepting a nested example from
        # malformed JSON, multiple reports or repeated decoder scans.
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end < start or "[" in text[:start] or "]" in text[end + 1:]:
            return None
        try:
            return json.loads(text[start:end + 1])
        except ValueError:
            return None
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
    for key in ("session_id", "sessionId", "sessionID", "thread_id", "threadId", "conversation_id", "conversationId"):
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
