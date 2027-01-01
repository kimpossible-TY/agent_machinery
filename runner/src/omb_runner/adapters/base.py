"""Base types and shared JSON extraction helpers for CLI execution adapters."""
from dataclasses import dataclass
from typing import Callable, Protocol

from ..config import RunnerConfig
from ..envelope import (
    VERIFIER_RESULT_KEYS,
    WORKER_RESULT_KEYS,
    decode_json_object,
    extract_expected_from_envelope,
    extract_last_expected_result,
    extract_session_id_from_obj,
    is_error_envelope,
    iter_jsonl_objects,
    looks_like_expected_result,
    looks_like_verifier_result,
    looks_like_worker_result,
)
from ..utf8_safe import sanitize_utf8_value

__all__ = [
    "AdapterCommand", "BaseAdapter", "CliRequest", "CliResult",
    "WORKER_RESULT_KEYS", "VERIFIER_RESULT_KEYS",
    "extract_expected_from_envelope", "extract_last_expected_result",
    "extract_session_id_from_obj", "is_error_envelope",
    "looks_like_expected_result", "looks_like_verifier_result",
    "looks_like_worker_result", "parse_terminal_json_output",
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
    workload: str | None = None
    renew_leases: Callable[[int], bool] | None = None
    on_spawn: Callable[[], None] | None = None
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
    request_metadata: tuple[dict, ...] = ()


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
    """Parse single-JSON or ``\\n``-framed JSONL CLI stdout keeping only a terminal valid result."""
    session_id = None
    structured = None
    whole = decode_json_object(stdout_tail.strip())
    if whole is not None:
        session_id = extract_session_id_from_obj(whole)
        kind = whole.get("type") if isinstance(whole.get("type"), str) else None
        if whole.get("type") is not None and kind is None:
            return sanitize_utf8_value(session_id), None
        if is_error_envelope(whole) or kind in _TERMINAL_JSON_RESET_TYPES:
            return sanitize_utf8_value(session_id), None
        return sanitize_utf8_value(session_id), extract_expected_from_envelope(whole, result_keys, result_kind)

    for obj in iter_jsonl_objects(stdout_tail):
        if obj is None:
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
