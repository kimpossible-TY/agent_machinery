"""Process-isolated CLI runner with timeout group kill and 429/auth classification."""
from __future__ import annotations

from dataclasses import replace
import os
from pathlib import Path
import re
import subprocess
import time

from . import harness_capture
from .adapters import CliRequest, CliResult, get_adapter
from .adapters.base import normalize_worker_result
from .adapters.opencode import worker_output
from .envelope import initial_session_id, is_error_envelope
from .opencode_stream import INCOMPLETE_LOG, MAX_PARSE_STDOUT_BYTES
from .opencode_stream import diagnostic_tail as _diagnostic_tail, read_tail as _read_tail
from .config import MathRunnerConfig
from .process_groups import terminate_process_group as _terminate_process_group
from .process_groups import wait_group as _wait_group
from .provider_diagnostics import codex_diagnostics, parse_retry_after_sec, provider_failure



def _provider_failure_result(
    diagnosis: tuple[str, str, int | None] | None,
    *,
    exit_code: int,
    session_id: str | None,
    structured: dict | None,
    stdout_path: Path,
    stderr_path: Path,
) -> CliResult | None:
    """Convert the shared provider diagnosis into Math Runner's CLI result contract."""
    if diagnosis is None:
        return None
    status, error_detail, retry_after_sec = diagnosis
    if status == "transient_error" and exit_code != 0:
        # Preserve the existing nonzero-exit contract. An exit-zero OpenCode
        # error envelope still needs its explicit transport diagnosis.
        status = "nonzero_exit"
        error_detail = f"cli_exited_{exit_code}"
        retry_after_sec = None
    return CliResult(
        status=status,
        exit_code=exit_code,
        session_id=session_id,
        structured_output=structured,
        stdout_log_path=str(stdout_path),
        stderr_log_path=str(stderr_path),
        error_detail=error_detail,
        retry_after_sec=retry_after_sec,
    )


def run_cli(req: CliRequest, config: MathRunnerConfig, *, now_fn=time.time) -> CliResult:
    meta = harness_capture.request_metadata(req)
    result = _run_cli(req, config, meta, now_fn)
    meta.update(status=result.status, exit_code=result.exit_code)
    return replace(result, request_metadata=(meta,))


def _run_cli(req: CliRequest, config: MathRunnerConfig, meta: dict, now_fn) -> CliResult:
    adapter = get_adapter(req.executor)
    preflight_err = adapter.preflight(req)
    if preflight_err:
        return CliResult(
            status="invalid_output",
            exit_code=None,
            session_id=None,
            structured_output=None,
            stdout_log_path="",
            stderr_log_path="",
            error_detail=preflight_err,
            retry_after_sec=None,
        )

    log_dir = Path(req.log_dir) if req.log_dir else (config.state_dir / "runs" / req.run_id / "logs")
    log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    safe_step = re.sub(r"[^A-Za-z0-9_.-]+", "_", req.step_name)
    prefix = f"{safe_step}-attempt-{req.attempt}"
    stdout_path, stderr_path, last_msg_path = harness_capture.reserve_log_paths(log_dir, prefix)

    schema_path = req.output_schema_path or str(config.worker_schema_path)
    req_with_schema = CliRequest(
        run_id=req.run_id,
        step_name=req.step_name,
        repo_root=req.repo_root,
        executor=req.executor,
        model=req.model,
        effort=req.effort,
        prompt=req.prompt,
        resume_session_id=req.resume_session_id,
        output_schema_path=schema_path,
        timeout_sec=req.timeout_sec,
        read_only=req.read_only,
        log_dir=str(log_dir),
        attempt=req.attempt,
    )
    cmd = adapter.build_command(req_with_schema, config, str(last_msg_path))

    timed_out = False
    exit_code: int | None = None
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "NO_COLOR": "1"}

    with stdout_path.open("wb") as out_f, stderr_path.open("wb") as err_f:
        try:
            proc = subprocess.Popen(
                cmd.argv,
                cwd=cmd.cwd,
                stdin=subprocess.PIPE if cmd.stdin_text is not None else subprocess.DEVNULL,
                stdout=out_f,
                stderr=err_f,
                env=env,
                start_new_session=True,
            )
        except OSError as exc:
            err_f.write((str(exc) + "\n").encode("utf-8", errors="replace"))
            return CliResult(
                status="nonzero_exit",
                exit_code=127,
                session_id=None,
                structured_output=None,
                stdout_log_path=str(stdout_path),
                stderr_log_path=str(stderr_path),
                error_detail=f"spawn_failed:{exc.errno}",
                retry_after_sec=None,
            )

        try:
            deadline = time.monotonic() + req.timeout_sec
            if cmd.stdin_text is not None and proc.stdin is not None:
                # communicate enforces the timeout even when the reader stops
                # draining stdin. Descendants share the remaining deadline.
                with proc.stdin:
                    data = cmd.stdin_text.encode("utf-8", "surrogateescape")
                    proc.communicate(input=data, timeout=max(0, deadline - time.monotonic()))
            exit_code = _wait_group(proc, max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            timed_out = True
            _terminate_process_group(proc)
            exit_code = proc.returncode
        except BaseException:
            _terminate_process_group(proc)
            raise

    stdout_tail = _read_tail(stdout_path)
    harness_capture.observe_usage(meta, req.executor, stdout_path, interrupted=timed_out or exit_code != 0)
    stderr_tail = _read_tail(stderr_path)
    combined_tail = (codex_diagnostics(stdout_tail, stderr_tail) if req.executor == "codex"
                     else f"{stderr_tail}\n{stdout_tail}")
    parent = failure = None
    if req.executor == "opencode":
        parent, stdout_tail, failure = (
            (req.resume_session_id, "", None) if timed_out else
            worker_output(stdout_path, req.resume_session_id, failed=exit_code != 0)
        )
    output = (stdout_tail if req.executor == "opencode"
              else _read_tail(stdout_path, max_bytes=MAX_PARSE_STDOUT_BYTES))
    session_id, raw_structured = adapter.parse_output(req_with_schema, output, cmd.last_message_path)
    if req.executor in ("codex", "agy") and not session_id and stdout_path.stat().st_size > MAX_PARSE_STDOUT_BYTES:
        session_id = initial_session_id(stdout_path)
    session_id = parent or session_id
    if is_error_envelope(raw_structured):
        # Never turn a provider's error into an approval request, a patch, or
        # implicit success. Ignore historical or nested worker payloads.
        failure = " ".join(str(raw_structured[k]) for k in ("code", "message", "detail", "error")
                           if isinstance(raw_structured.get(k), (int, str))) or "invalid_provider_response"
        raw_structured = None
    structured = normalize_worker_result(raw_structured) if raw_structured is not None else None

    if timed_out:
        return CliResult(
            status="timed_out",
            exit_code=exit_code,
            session_id=session_id,
            structured_output=structured,
            stdout_log_path=str(stdout_path),
            stderr_log_path=str(stderr_path),
            error_detail="cli_timeout_expired",
            retry_after_sec=None,
        )

    now_ts = int(now_fn())
    if req.executor == "opencode" and (exit_code != 0 or structured is None):
        plain = _diagnostic_tail(stdout_path, parent_session_id=parent, from_reduced_log=True)
        diagnostic = plain + "\n" + stderr_tail
        if exit_code != 0:
            combined_tail = "\n".join(part for part in (failure, plain, stderr_tail) if part)
        elif provider_failure(diagnostic, now=now_ts):
            failure = (failure or "") + "\n" + diagnostic
    if exit_code == 0 and structured is not None:
        failure = None
    if failure and exit_code == 0:
        combined_tail = failure + "\n" + stderr_tail
        structured = None
    if exit_code != 0 or failure:
        result = _provider_failure_result(
            provider_failure(combined_tail, now=now_ts),
            exit_code=exit_code,
            session_id=session_id,
            structured=structured,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
        )
        if result is not None:
            return result
        return CliResult(
            status="nonzero_exit" if exit_code else "invalid_output",
            exit_code=exit_code,
            session_id=session_id,
            structured_output=structured,
            stdout_log_path=str(stdout_path),
            stderr_log_path=str(stderr_path),
            error_detail=INCOMPLETE_LOG if failure == INCOMPLETE_LOG else (
                f"cli_exited_{exit_code}" if exit_code else "invalid_provider_response"),
            retry_after_sec=None,
        )

    if structured is None:
        # In math-runner, file writes are verified by SHA-256 repo write-boundary and mandatory fresh GATING.
        structured = {
            "status": "completed",
            "changed_files": [],
            "summary": "cli_exited_0",
            "remaining_issues": [],
            "question": None,
        }

    wstatus = structured["status"]
    if wstatus == "needs_input":
        return CliResult(
            status="needs_input",
            exit_code=exit_code,
            session_id=session_id,
            structured_output=structured,
            stdout_log_path=str(stdout_path),
            stderr_log_path=str(stderr_path),
            error_detail="worker_requested_input",
            retry_after_sec=None,
        )
    if wstatus == "blocked":
        return CliResult(
            status="blocked",
            exit_code=exit_code,
            session_id=session_id,
            structured_output=structured,
            stdout_log_path=str(stdout_path),
            stderr_log_path=str(stderr_path),
            error_detail="worker_reported_blocked",
            retry_after_sec=None,
        )

    return CliResult(
        status="ok",
        exit_code=exit_code,
        session_id=session_id,
        structured_output=structured,
        stdout_log_path=str(stdout_path),
        stderr_log_path=str(stderr_path),
        error_detail=None,
        retry_after_sec=None,
    )
