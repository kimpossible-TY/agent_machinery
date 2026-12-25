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


def is_error_envelope(obj) -> bool:
    """Return True when a parsed JSON object explicitly signals an adapter/CLI error."""
    return isinstance(obj, dict) and (obj.get("is_error") is True or obj.get("status") == "error")


def sanitize_utf8_value(value):
    """Recursively replace lone UTF-16 surrogates in strings so UTF-8 and SQLite writes never crash."""
    if isinstance(value, str):
        return value.encode("utf-8", errors="replace").decode("utf-8")
    if isinstance(value, list):
        return [sanitize_utf8_value(item) for item in value]
    if isinstance(value, dict):
        return {
            (k.encode("utf-8", errors="replace").decode("utf-8") if isinstance(k, str) else k): sanitize_utf8_value(v)
            for k, v in value.items()
        }
    return value


def extract_last_expected_result(value, result_kind: str = "worker") -> dict | None:
    """Return the last valid expected JSON dict in value, rejecting error envelopes."""
    if isinstance(value, dict):
        if is_error_envelope(value):
            return None
        return sanitize_utf8_value(value) if looks_like_expected_result(value, result_kind) else None
    if not isinstance(value, str) or not value:
        return None
    decoder = json.JSONDecoder()
    last_match: dict | None = None
    pos = 0
    length = len(value)
    while pos < length:
        brace = value.find("{", pos)
        if brace < 0:
            break
        try:
            obj, end = decoder.raw_decode(value, brace)
        except ValueError:
            pos = brace + 1
            continue
        if isinstance(obj, dict):
            if is_error_envelope(obj):
                last_match = None
            elif looks_like_expected_result(obj, result_kind):
                last_match = obj
        pos = end
    return sanitize_utf8_value(last_match) if last_match is not None else None


def extract_expected_from_envelope(
    obj: dict,
    keys: tuple[str, ...],
    result_kind: str = "worker",
) -> dict | None:
    """Extract the expected result dict directly from obj or its ordered payload keys."""
    if is_error_envelope(obj):
        return None
    if looks_like_expected_result(obj, result_kind):
        return sanitize_utf8_value(obj)
    for key in keys:
        candidate = extract_last_expected_result(obj.get(key), result_kind)
        if candidate is not None:
            return candidate
    return None


_TERMINAL_JSON_RESET_TYPES = frozenset(
    {
        "error",
        "tool_call",
        "tool_use",
        "tool_result",
        "tool",
        "thinking",
        "reasoning",
        "retry",
        "step_start",
        "turn.started",
        "turn.failed",
    }
)


def parse_terminal_json_output(
    stdout_tail: str,
    result_keys: tuple[str, ...],
    result_kind: str = "worker",
) -> tuple[str | None, dict | None]:
    """Parse single-JSON or JSONL CLI stdout keeping only a terminal valid result."""
    session_id = None
    structured = None
    try:
        whole = json.loads(stdout_tail.strip())
    except ValueError:
        whole = None
    if isinstance(whole, dict):
        session_id = extract_session_id_from_obj(whole)
        kind = whole.get("type") if isinstance(whole.get("type"), str) else None
        if is_error_envelope(whole) or kind in _TERMINAL_JSON_RESET_TYPES:
            return session_id, None
        return session_id, extract_expected_from_envelope(whole, result_keys, result_kind)

    for raw_line in stdout_tail.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if not line.startswith("{"):
            structured = None
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            structured = None
            continue
        if not isinstance(obj, dict):
            structured = None
            continue
        sid = extract_session_id_from_obj(obj)
        if sid:
            session_id = sid
        kind = obj.get("type") if isinstance(obj.get("type"), str) else None
        if is_error_envelope(obj) or kind in _TERMINAL_JSON_RESET_TYPES:
            structured = None
            continue
        structured = extract_expected_from_envelope(obj, result_keys, result_kind)
    return session_id, structured


def extract_session_id_from_obj(obj) -> str | None:
    if not isinstance(obj, dict):
        return None
    for key in ("session_id", "sessionId", "sessionID", "thread_id", "threadId", "conversation_id", "conversationId"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return sanitize_utf8_value(val.strip())
    for nested_key in ("thread", "session", "conversation", "metadata"):
        nested = obj.get(nested_key)
        if isinstance(nested, dict):
            sid = extract_session_id_from_obj(nested)
            if sid:
                return sid
    return None
