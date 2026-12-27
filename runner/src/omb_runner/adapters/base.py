"""Base types and shared JSON extraction helpers for CLI execution adapters."""
from dataclasses import dataclass
import json
from typing import Protocol

from ..config import RunnerConfig
from ..envelope import extract_json_objects, extract_session_id_from_obj, is_error_envelope, stringified_error_envelope
from ..utf8_safe import sanitize_utf8_value

__all__ = [
    "AdapterCommand", "BaseAdapter", "CliRequest", "CliResult",
    "extract_expected_from_envelope", "extract_last_expected_result",
    "extract_session_id_from_obj", "is_error_envelope",
    "looks_like_expected_result", "parse_terminal_json_output",
]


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
    env_overrides: tuple[tuple[str, str | None], ...] = ()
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
    env_overrides: tuple[tuple[str, str | None], ...] = ()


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


def extract_last_expected_result(value, result_kind: str = "worker") -> dict | None:
    """Return the last valid expected JSON dict in value, rejecting error envelopes."""
    if isinstance(value, dict):
        if is_error_envelope(value):
            return None
        return sanitize_utf8_value(value) if looks_like_expected_result(value, result_kind) else None
    if not isinstance(value, str) or not value:
        return None
    objects = extract_json_objects(value)
    if objects is None:
        return None
    last_match: dict | None = None
    for obj in objects:
        if is_error_envelope(obj):
            last_match = None
        elif looks_like_expected_result(obj, result_kind):
            last_match = obj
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
    # Key-priority order across the envelope and its nested part, so a
    # part.structured_output outranks a top-level text/result and an
    # error envelope in any higher-priority channel fails closed
    # (including truncated stringified payloads) instead of falling
    # through to a lower-priority stale result.
    part = obj.get("part") if isinstance(obj, dict) else None
    sources = [obj] + ([part] if isinstance(part, dict) else [])
    for key in keys:
        for source in sources:
            if key not in source:
                continue
            val = source.get(key)
            if is_error_envelope(val) or stringified_error_envelope(val):
                return None
            candidate = extract_last_expected_result(val, result_kind)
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
    except (ValueError, RecursionError):
        whole = None
    if isinstance(whole, dict):
        session_id = extract_session_id_from_obj(whole)
        kind = whole.get("type") if isinstance(whole.get("type"), str) else None
        if whole.get("type") is not None and kind is None:
            return sanitize_utf8_value(session_id), None
        if is_error_envelope(whole) or kind in _TERMINAL_JSON_RESET_TYPES:
            return sanitize_utf8_value(session_id), None
        return sanitize_utf8_value(session_id), extract_expected_from_envelope(whole, result_keys, result_kind)

    for raw_line in stdout_tail.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if not line.startswith("{"):
            structured = None
            continue
        try:
            obj = json.loads(line)
        except (ValueError, RecursionError):
            structured = None
            continue
        if not isinstance(obj, dict):
            structured = None
            continue
        sid = extract_session_id_from_obj(obj)
        if sid:
            session_id = sid
        kind = obj.get("type") if isinstance(obj.get("type"), str) else None
        if obj.get("type") is not None and kind is None:
            structured = None
            continue
        if is_error_envelope(obj) or kind in _TERMINAL_JSON_RESET_TYPES:
            structured = None
            continue
        structured = extract_expected_from_envelope(obj, result_keys, result_kind)
    return sanitize_utf8_value(session_id), structured
