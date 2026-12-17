"""Process-isolated CLI runner with timeout group kill and 429/auth classification."""
from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import re
import signal
import subprocess
import time

from .adapters import CliRequest, CliResult, get_adapter
from .adapters.base import normalize_worker_result
from .adapters.opencode import worker_output
from .config import MathRunnerConfig

TAIL_BYTES = 65536

QUOTA_429_RE = re.compile(
    r"(?:\b429\b|rate[_ -]?limit|too many requests|quota(?: exceeded| exhausted)?|usage[_ ]limit|limit[_ ]reset)",
    re.IGNORECASE,
)
AUTH_ERR_RE = re.compile(
    r"(?:\bunauthorized\b|not logged in|invalid[_ ]api[_ ]key|expired[_ ]?(?:token|credentials)|authentication failed|auth(?:entication)? required|provider\.auth|session(?: has)? expired|please reauthenticate|credential chain failed)",
    re.IGNORECASE,
)
RETRY_DURATION_RE = re.compile(
    r"(?:retry[- ]after|try again in|resets? in)\s*[:=]?\s*(\d+)\s*(s|sec|seconds|m|min|minutes|h|hr|hours)?",
    re.IGNORECASE,
)
RESET_EPOCH_RE = re.compile(r"(?:reset(?:s)?[_ ]at|retry[_ ]at)\s*[:=]\s*(\d{10,13})", re.IGNORECASE)
RESET_DATE_RE = re.compile(
    r"try again (?:at|on)\s+([A-Za-z]{3,9}\s+\d{1,2}(?:st|nd|rd|th)?,\s+\d{4}\s+\d{1,2}:\d{2}\s*(?:AM|PM))",
    re.IGNORECASE,
)


def parse_retry_after_sec(text: str, *, now: int | None = None) -> int | None:
    current = int(time.time()) if now is None else now
    epoch_match = RESET_EPOCH_RE.search(text)
    if epoch_match:
        raw = int(epoch_match.group(1))
        if raw > 10_000_000_000:
            raw //= 1000
        if raw > current:
            return raw - current
    date_match = RESET_DATE_RE.search(text)
    if date_match:
        cleaned = re.sub(r"(\d{1,2})(st|nd|rd|th)\b", r"\1", date_match.group(1), flags=re.IGNORECASE)
        cleaned = re.sub(r"\s+", " ", cleaned.strip())
        for fmt in ("%b %d, %Y %I:%M %p", "%B %d, %Y %I:%M %p", "%b %d, %Y %I:%M%p", "%B %d, %Y %I:%M%p"):
            try:
                dt = datetime.strptime(cleaned, fmt)
                ts = int(dt.timestamp())
                if ts > current:
                    return ts - current
            except ValueError:
                continue
    dur_match = RETRY_DURATION_RE.search(text)
    if dur_match:
        qty = int(dur_match.group(1))
        unit = (dur_match.group(2) or "s").lower()
        if unit.startswith("h"):
            return qty * 3600
        if unit.startswith("m"):
            return qty * 60
        return qty
    return None


def _diagnostic_tail(path):
    data = _read_tail(path, TAIL_BYTES + 1)
    if path.stat().st_size > TAIL_BYTES:
        data = data.partition("\n")[2]
    return plain_diagnostics(data)


def _wait_group(proc, timeout):
    """Wait for the leader and all its writers within the same deadline."""
    end = time.monotonic() + timeout
    code = proc.wait(timeout=timeout)
    while True:
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            return code
        except PermissionError:
            pass
        left = end - time.monotonic()
        if left <= 0:
            raise subprocess.TimeoutExpired(proc.args, timeout)
        time.sleep(min(left, 0.05))


def plain_diagnostics(text: str) -> str:
    # Keep provider prefixes such as HTTP 429 followed by a JSON response
    # while excluding complete event records and their quoted child output.
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith(("{", "[{")))


def _read_tail(path: Path, max_bytes: int = TAIL_BYTES) -> str:
    if not path.is_file():
        return ""
    size = path.stat().st_size
    with path.open("rb") as stream:
        if size > max_bytes:
            stream.seek(size - max_bytes)
        return stream.read(max_bytes).decode("utf-8", errors="replace")


def _terminate_process_group(proc: subprocess.Popen) -> None:
    # Both CLI and session export use start_new_session=True. A leader
    # exiting on TERM does not imply that its descendants have stopped.
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            proc.poll()
            break
        except PermissionError:
            if proc.poll() is None:
                proc.kill()
            break
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            proc.poll()
            try:
                os.killpg(proc.pid, 0)
            except ProcessLookupError:
                return
            except PermissionError:
                pass
            time.sleep(0.05)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def run_cli(req: CliRequest, config: MathRunnerConfig, *, now_fn=time.time) -> CliResult:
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
    stdout_path = log_dir / f"{prefix}.stdout.log"
    stderr_path = log_dir / f"{prefix}.stderr.log"
    last_msg_path = log_dir / f"{prefix}.last-message.json"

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

    for p in (stdout_path, stderr_path):
        fd = os.open(p, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        os.close(fd)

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
            if cmd.stdin_text is not None and proc.stdin is not None:
                try:
                    proc.stdin.write(cmd.stdin_text.encode("utf-8"))
                    proc.stdin.close()
                except BrokenPipeError:
                    pass
            exit_code = _wait_group(proc, req.timeout_sec)
        except subprocess.TimeoutExpired:
            timed_out = True
            _terminate_process_group(proc)
            exit_code = proc.returncode

    stdout_tail = _read_tail(stdout_path)
    stderr_tail = _read_tail(stderr_path)
    combined_tail = f"{stderr_tail}\n{stdout_tail}"
    parent = failure = None
    if req.executor == "opencode":
        parent, stdout_tail, failure = (
            (req.resume_session_id, "", None) if timed_out else
            worker_output(stdout_path, req.resume_session_id, failed=exit_code != 0)
        )
    session_id, raw_structured = adapter.parse_output(req_with_schema, stdout_tail, cmd.last_message_path)
    session_id = parent or session_id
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
    if req.executor == "opencode" and exit_code != 0:
        plain = _diagnostic_tail(stdout_path)
        combined_tail = "\n".join(part for part in (failure, plain, stderr_tail) if part)
    if req.executor == "opencode" and exit_code == 0 and structured is None:
        diagnostic = _diagnostic_tail(stdout_path) + "\n" + stderr_tail
        if QUOTA_429_RE.search(diagnostic) or AUTH_ERR_RE.search(diagnostic):
            failure = (failure or "") + "\n" + diagnostic
    if exit_code == 0 and structured is not None:
        failure = None
    if failure and exit_code == 0:
        combined_tail = failure + "\n" + stderr_tail
        structured = None
    if exit_code != 0 or failure:
        if QUOTA_429_RE.search(combined_tail):
            return CliResult(
                status="quota_429",
                exit_code=exit_code,
                session_id=session_id,
                structured_output=structured,
                stdout_log_path=str(stdout_path),
                stderr_log_path=str(stderr_path),
                error_detail="quota_or_rate_limit_detected",
                retry_after_sec=parse_retry_after_sec(combined_tail, now=now_ts),
            )
        if AUTH_ERR_RE.search(combined_tail):
            return CliResult(
                status="auth_error",
                exit_code=exit_code,
                session_id=session_id,
                structured_output=structured,
                stdout_log_path=str(stdout_path),
                stderr_log_path=str(stderr_path),
                error_detail="authentication_error_detected",
                retry_after_sec=None,
            )
        return CliResult(
            status="nonzero_exit",
            exit_code=exit_code,
            session_id=session_id,
            structured_output=structured,
            stdout_log_path=str(stdout_path),
            stderr_log_path=str(stderr_path),
            error_detail=f"cli_exited_{exit_code}",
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
