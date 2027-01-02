"""Process-isolated CLI runner with timeout group kill, 429/auth classification, and output validation."""
from collections.abc import Callable
from contextlib import closing, contextmanager
import ctypes
from dataclasses import replace
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import sys
import time
import tempfile
from typing import BinaryIO

from . import capacity, harness_capture
from .adapters import CliRequest, CliResult, get_adapter
from .adapters.base import extract_last_expected_result
from .adapters.opencode import OpenCodeReviewProgress, completed_review_jobs, read_review_progress, read_verifier_output
from .opencode_stream import (
    MAX_PARSE_STDOUT_BYTES,
    TAIL_BYTES,
    diagnostic_tail as _diagnostic_tail,
    read_tail as _read_tail,
    worker_output,
)
from .utf8_safe import sanitize_utf8_value
from .config import RunnerConfig
from .state_locks import ensure_locks_dir
from .envelope import VERIFIER_RESULT_KEYS, WORKER_RESULT_KEYS, initial_session_id
from .process_groups import terminate_process_group as _terminate_process_group
from .process_groups import wait_group as _wait_group
from .provider_diagnostics import codex_diagnostics, parse_retry_after_sec, provider_failure

NICE_BIN = "/usr/bin/nice"
RSS_POLL_INTERVAL_SEC = 2.0
RSS_BREACH_STREAK = 2
MEMORY_PRESSURE_CRITICAL_LEVEL = 4
EGM_BACKGROUND_GRACE_SEC = 120
EGM_DEADLINE_FAIL = "egm_deadline_fail"
EGM_DEADLINE_UNVERIFIED = "egm_deadline_unverified"
EGM_REPORT_READY = "egm_report_ready"
EGM_FINDING_REF = re.compile(r"`([^\n`]+?):([1-9]\d*)(?:[-,]\d+)*`")

def validate_worker_result(obj) -> str | None:
    if not isinstance(obj, dict):
        return "worker_output_not_object"
    if obj.keys() != WORKER_RESULT_KEYS:
        return "worker_output_keys_mismatch"
    if obj["status"] not in ("completed", "needs_input", "blocked"):
        return "worker_output_invalid_status"
    if not isinstance(obj["changed_files"], list) or any(not isinstance(x, str) for x in obj["changed_files"]):
        return "worker_output_invalid_changed_files"
    if obj["commit_sha"] is not None and not isinstance(obj["commit_sha"], str):
        return "worker_output_invalid_commit_sha"
    if not isinstance(obj["test_summary"], str):
        return "worker_output_invalid_test_summary"
    if not isinstance(obj["remaining_issues"], list) or any(not isinstance(x, str) for x in obj["remaining_issues"]):
        return "worker_output_invalid_remaining_issues"
    if obj["question"] is not None and not isinstance(obj["question"], str):
        return "worker_output_invalid_question"
    return None


def validate_verifier_result(obj) -> str | None:
    if not isinstance(obj, dict):
        return "verifier_output_not_object"
    if obj.keys() != VERIFIER_RESULT_KEYS:
        return "verifier_output_keys_mismatch"
    if not isinstance(obj["role"], str) or not obj["role"].strip():
        return "verifier_output_invalid_role"
    if obj["verdict"] not in ("pass", "fail", "blocked", "unverified"):
        return "verifier_output_invalid_verdict"
    if not isinstance(obj["findings"], list) or any(not isinstance(x, str) for x in obj["findings"]):
        return "verifier_output_invalid_findings"
    if obj["checked_sha"] is not None and not isinstance(obj["checked_sha"], str):
        return "verifier_output_invalid_checked_sha"
    if not isinstance(obj["evidence"], list) or any(not isinstance(x, str) for x in obj["evidence"]):
        return "verifier_output_invalid_evidence"
    if not isinstance(obj["unverified_items"], list) or any(not isinstance(x, str) for x in obj["unverified_items"]):
        return "verifier_output_invalid_unverified_items"
    if obj["next_action"] is not None and not isinstance(obj["next_action"], str):
        return "verifier_output_invalid_next_action"
    return None


def _build_spawn_argv(argv: list[str], nice_level: int) -> list[str]:
    if nice_level > 0 and os.path.isfile(NICE_BIN) and os.access(NICE_BIN, os.X_OK):
        return [NICE_BIN, "-n", str(nice_level), *argv]
    return list(argv)


def _linux_memory_pressure_level(
    critical_avail_mb: int = 3072,
    meminfo_path: Path = Path("/proc/meminfo"),
) -> int | None:
    """Return Linux memory pressure level (1=normal, 2=warn, 4=critical) from /proc/meminfo."""
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(meminfo_path, flags)
    except OSError:
        return None
    try:
        # procfs reports st_size == 0; only the mode is authoritative here.
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(16384).decode("utf-8", errors="replace")
    except OSError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)
    for line in raw.splitlines():
        if line.startswith("MemAvailable:"):
            parts = line.split()
            if len(parts) < 2:
                return None
            try:
                avail_kb = int(parts[1])
            except ValueError:
                return None
            if avail_kb < 0:
                return None
            avail_mb = avail_kb / 1024.0
            if avail_mb < critical_avail_mb:
                return MEMORY_PRESSURE_CRITICAL_LEVEL
            if avail_mb < critical_avail_mb * 1.5:
                return 2
            return 1
    return None


def _host_memory_pressure_level(linux_critical_mem_available_mb: int = 3072) -> int | None:
    """Return host memory pressure level (1=normal, 2=warn, 4=critical) or None."""
    if sys.platform == "darwin":
        try:
            libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
            val = ctypes.c_int(0)
            size = ctypes.c_size_t(ctypes.sizeof(val))
            rc = libc.sysctlbyname(
                b"kern.memorystatus_vm_pressure_level",
                ctypes.byref(val),
                ctypes.byref(size),
                None,
                0,
            )
            if rc != 0:
                return None
            return int(val.value)
        except (OSError, AttributeError, ValueError):
            return None
    if sys.platform.startswith("linux"):
        return _linux_memory_pressure_level(linux_critical_mem_available_mb)
    return None


def _process_group_rss_mb(pid: int) -> float | None:
    """Return aggregate resident memory (MB) across the process group of `pid`."""
    # start_new_session makes the original PID the PGID even after leader exit.
    pgid = pid
    try:
        completed = subprocess.run(
            ["/bin/ps", "-o", "rss=", "-g", str(pgid)],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if completed.returncode != 0:
            return None
        total_kb = 0
        found = False
        for line in completed.stdout.splitlines():
            token = line.strip()
            if token.isdigit():
                total_kb += int(token)
                found = True
        return (total_kb / 1024.0) if found else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _feed_prompt(proc, text, deadline, max_rss_mb):
    """Write to a bounded pipe without waiting past the CLI deadline."""
    data = memoryview(text.encode("utf-8", errors="replace"))
    next_sample = time.monotonic() + RSS_POLL_INTERVAL_SEC
    streak = 0
    with proc.stdin as stream, selectors.DefaultSelector() as poll:
        os.set_blocking(stream.fileno(), False)
        poll.register(stream, selectors.EVENT_WRITE)
        while data:
            now = time.monotonic()
            if now >= deadline:
                return "timeout", None
            if max_rss_mb and now >= next_sample:
                rss = _process_group_rss_mb(proc.pid)
                capacity.sample(rss)
                streak = streak + 1 if rss is not None and rss > max_rss_mb else 0
                if streak >= RSS_BREACH_STREAK:
                    return "rss_exceeded", rss
                next_sample = now + RSS_POLL_INTERVAL_SEC
                continue
            if not poll.select(min(deadline - now, RSS_POLL_INTERVAL_SEC)):
                continue
            try:
                written = os.write(stream.fileno(), data[:65536])
            except BlockingIOError:
                continue
            except BrokenPipeError:
                break
            data = data[written:]
    return None, None


def _wait_with_memory_guard(
    proc: subprocess.Popen,
    timeout_sec: float,
    max_rss_mb: int,
    poll_sec: float = RSS_POLL_INTERVAL_SEC,
    *,
    report_ready: Callable[[], bool] | None = None,
) -> tuple[int | None, str | None, float | None]:
    """Wait for `proc` while enforcing wall-clock timeout and sustained RSS cap.

    Returns (exit_code, kill_reason, observed_rss_mb) where kill_reason is
    None, 'timeout', 'rss_exceeded', or EGM_REPORT_READY.
    """
    if max_rss_mb <= 0 and report_ready is None:
        try:
            return _wait_group(proc, timeout_sec), None, None
        except subprocess.TimeoutExpired:
            return None, "timeout", None

    deadline = time.monotonic() + max(float(timeout_sec), 0.0)
    breach_streak = 0
    step = max(float(poll_sec), 0.05)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, "timeout", None
        try:
            return _wait_group(proc, min(step, remaining)), None, None
        except subprocess.TimeoutExpired:
            if time.monotonic() >= deadline:
                return None, "timeout", None
            if report_ready is not None and report_ready():
                return None, EGM_REPORT_READY, None
            rss_mb = _process_group_rss_mb(proc.pid) if max_rss_mb > 0 else None
            capacity.sample(rss_mb)
            if rss_mb is not None and rss_mb > max_rss_mb:
                breach_streak += 1
                if breach_streak >= RSS_BREACH_STREAK:
                    return None, "rss_exceeded", rss_mb
            else:
                breach_streak = 0


def _has_blocking_finding(report: dict, repo_root: str) -> bool:
    repo = Path(repo_root).resolve()
    for finding in report["findings"]:
        if not finding.startswith(("[Blocker]", "[Major]")):
            continue
        for name, _ in EGM_FINDING_REF.findall(finding):
            try:
                path = (repo / name).resolve()
                if path.is_relative_to(repo) and path.is_file():
                    return True
            except (OSError, RuntimeError, ValueError):
                continue
    return False


def _log_review_deadline(stream: BinaryIO, event: str, **details) -> None:
    line = json.dumps({"event": event, "timestamp": time.time(), **details})
    stream.write(f"[omb-runner] {line}\n".encode())
    stream.flush()


EGM_EXPORT_LIMIT = 8 * 1024 * 1024


def _prepare_export_ticket(slot) -> bool:
    """Release a finished CLI group before reusing its still-active ticket."""
    key = getattr(slot, "key", None)
    root = getattr(slot, "root", None)
    if key is None or root is None:
        return True
    try:
        with closing(capacity.connect(root)) as db, capacity.transaction(db):
            row = db.execute(
                "SELECT pid,owner,active FROM tickets WHERE id=?", (key,),
            ).fetchone()
            pid = os.getpid()
            if (
                not row or not row["active"] or row["pid"] != pid
                or row["owner"] != capacity.owner(pid)
            ):
                return False
            group = db.execute(
                "SELECT pgid,boot FROM cli_groups WHERE ticket=?", (key,),
            ).fetchone()
            if group is None:
                return True
            if capacity.group_alive(db, key):
                return False
            db.execute("DELETE FROM cli_groups WHERE ticket=?", (key,))
            return True
    except Exception:
        return False


def _export_completed_jobs(progress, config, cmd, env, slot=None):
    # OpenCode run omits synthetic completion events. Keep the standalone
    # session export private and bound both the process and the JSON input.
    sid = progress.raw_session_id
    if not sid or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_-]*", sid):
        return set()
    try:
        if not _prepare_export_ticket(slot):
            return set()
        export_argv = _build_spawn_argv(
            [config.opencode_bin, "session", "export", "--standalone", sid],
            config.subprocess_nice,
        )
        spawn_argv = slot.command(export_argv) if slot is not None else export_argv
        with tempfile.TemporaryFile() as output:
            with subprocess.Popen(
                spawn_argv,
                cwd=cmd.cwd, env=env, stdin=subprocess.DEVNULL, stdout=output,
                stderr=subprocess.DEVNULL, start_new_session=True,
            ) as proc:
                try:
                    code, reason, _ = _wait_with_memory_guard(
                        proc, 15, config.max_subprocess_rss_mb, poll_sec=0.1,
                        report_ready=lambda: os.fstat(output.fileno()).st_size > EGM_EXPORT_LIMIT,
                    )
                    if reason:
                        _terminate_process_group(proc)
                        return set()
                    if code or os.fstat(output.fileno()).st_size > EGM_EXPORT_LIMIT:
                        return set()
                except BaseException:
                    _terminate_process_group(proc)
                    raise
            output.seek(0)
            data = output.read(EGM_EXPORT_LIMIT + 1)
            if len(data) <= EGM_EXPORT_LIMIT:
                return completed_review_jobs(progress, json.loads(data))
    except (ValueError, OSError, RecursionError, subprocess.SubprocessError):
        pass
    return set()


def _checked_egm_report(req: CliRequest, progress: OpenCodeReviewProgress) -> dict | None:
    report = progress.report
    if validate_verifier_result(report) or report["checked_sha"] != req.egm_checked_sha:
        return None
    return report


def _can_keep_egm_failure(req: CliRequest, progress: OpenCodeReviewProgress, report: dict | None) -> bool:
    # A wait event cannot prove any required child result was incorporated.
    return bool(
        not req.egm_required_jobs
        and progress.waiting_on_launched_titles()
        and progress.report_is_current and report is not None
        and report["verdict"] == "fail" and any(item.strip() for item in report["evidence"])
        and _has_blocking_finding(report, req.repo_root)
    )


def _with_pending_egm_jobs(report: dict, progress: OpenCodeReviewProgress) -> dict:
    return {
        **report,
        "unverified_items": [
            *report["unverified_items"],
            *(f"Optional subagent pending at report: {title}" for title in sorted(set(progress.waiting_jobs.values()))),
        ],
    }


def _egm_background_failure(req: CliRequest, stdout_path: Path, err_f: BinaryIO) -> dict | None:
    # Avoid replaying a potentially large JSONL stream on ordinary exploration turns.
    try:
        tail = _read_tail(stdout_path, max_bytes=8192)
        last_line = tail.rstrip("\n").rsplit("\n", 1)[-1]
        if '"background_wait"' not in last_line:
            return None
        progress = read_review_progress(stdout_path, resume_session_id=req.resume_session_id)
    except OSError:
        return None
    report = _checked_egm_report(req, progress)
    if not _can_keep_egm_failure(req, progress, report):
        return None
    report = _with_pending_egm_jobs(report, progress)
    _log_review_deadline(
        err_f, EGM_REPORT_READY, session_id=progress.session_id, jobs=progress.waiting_jobs,
        report_timestamp_ms=progress.report_timestamp, report=report,
    )
    return report


def _review_deadline(
    req: CliRequest, config: RunnerConfig, proc: subprocess.Popen,
    stdout_path: Path, err_f: BinaryIO, deadline: float,
) -> tuple[int | None, str | None, float | None, dict | None, str | None]:
    progress = read_review_progress(stdout_path, resume_session_id=req.resume_session_id)
    waiting = progress.waiting_jobs
    required = set(req.egm_required_jobs)
    pending_required = required.intersection(progress.waiting_on_launched_titles())
    grace_deadline = deadline + EGM_BACKGROUND_GRACE_SEC
    if pending_required and req.egm_observe_after_sec is None and time.monotonic() < grace_deadline:
        _log_review_deadline(
            err_f, "egm_grace_granted", reason="required_subagents_pending",
            jobs=waiting, required=sorted(pending_required),
            deadline=time.time() + grace_deadline - time.monotonic(),
        )
        exit_code, kill_reason, rss_mb = _wait_with_memory_guard(
            proc, max(0.0, grace_deadline - time.monotonic()), config.max_subprocess_rss_mb,
        )
        if kill_reason != "timeout":
            return exit_code, kill_reason, rss_mb, None, None
        progress = read_review_progress(stdout_path, resume_session_id=req.resume_session_id)
        waiting = progress.waiting_jobs

    report = _checked_egm_report(req, progress)
    confirmed_fail = _can_keep_egm_failure(req, progress, report)
    result = EGM_DEADLINE_FAIL if confirmed_fail else EGM_DEADLINE_UNVERIFIED
    if confirmed_fail:
        report = _with_pending_egm_jobs(report, progress)
    # Record the validated result before signaling the standalone CLI and its jobs.
    _log_review_deadline(
        err_f, result, session_id=progress.session_id, jobs=waiting,
        report_timestamp_ms=progress.report_timestamp, report=report,
    )
    return None, "timeout", None, report, result


@contextmanager
def _quota_group_queue_lock(config: RunnerConfig, quota_group: str | None, ticket=None):
    """Serialize concurrent CLI invocations for rate-limited quota groups via an OS flock queue."""
    if not quota_group or quota_group not in config.serialized_quota_groups:
        yield
        return
    locks_dir = ensure_locks_dir(config.state_dir)
    safe_qg = re.sub(r"[^A-Za-z0-9_.-]+", "_", quota_group)
    lock_path = locks_dir / f"qg-{safe_qg}.lock"
    if lock_path.is_symlink():
        raise OSError(f"refusing symlink quota-group lock: {lock_path}")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    lock_fd = os.open(lock_path, flags, 0o600)
    try:
        if ticket is None or ticket.deadline is None:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
        else:
            while True:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if not ticket.wait(0.25):
                        yield
                        return
        try:
            yield
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)


def _lease_lost():
    return CliResult("invalid_output", None, None, None, "", "", "resource_lease_lost", None)


def run_cli(req: CliRequest, config: RunnerConfig) -> CliResult:
    kind = getattr(req, "workload", None) or req.result_kind
    if req.result_kind == "verifier" and config.verifier_lease_guard:
        req = replace(req, renew_leases=config.verifier_lease_guard)
    renew = getattr(req, "renew_leases", None)
    if renew and not renew(capacity.WAIT_SECONDS + req.timeout_sec + 60):
        return _lease_lost()
    with capacity.admit(config, req.run_id, kind, req.quota_group) as slot:
        if slot.expired:
            return CliResult("transient_error", None, None, None, "", "", "vm_capacity_timeout", 60)
        if slot.cooldown:
            return CliResult("quota_429", None, None, None, "", "", "shared_quota_cooldown", slot.cooldown)
        meta = harness_capture.request_metadata(req)
        result = _run_admitted_cli(req, config, slot, meta)
        meta.update(status=result.status, exit_code=result.exit_code)
        slot.result = replace(result, request_metadata=(meta,))
        return slot.result


def _run_admitted_cli(req: CliRequest, config: RunnerConfig, slot: capacity.Ticket, meta: dict) -> CliResult:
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
    if req.result_kind == "verifier":
        # Keep ordinary UTF-8 digests unchanged while preserving distinct
        # encodings for lone surrogates that lossy UTF-8 replacement collapses.
        digest = hashlib.sha256(req.step_name.encode("utf-8", errors="surrogatepass")).hexdigest()
        safe_step = f"{safe_step[:110]}-{digest}"
    prefix = f"{safe_step}-attempt-{req.attempt}"
    stdout_path, stderr_path, last_msg_path = harness_capture.reserve_log_paths(log_dir, prefix)

    default_schema = config.verifier_schema_path if req.result_kind == "verifier" else config.worker_schema_path
    schema_path = req.output_schema_path or str(default_schema)
    req_with_schema = replace(req, output_schema_path=schema_path, log_dir=str(log_dir))
    cmd = adapter.build_command(req_with_schema, config, str(last_msg_path))

    timed_out = False
    review_deadline_detail = None
    review_deadline_report = None
    rss_exceeded_mb: float | None = None
    exit_code: int | None = None
    env = {**os.environ}
    if cmd.env_overrides:
        for k, v in cmd.env_overrides:
            if v is None:
                env.pop(str(k), None)
            else:
                env[str(k)] = str(v)
    if req.env_overrides:
        for k, v in req.env_overrides:
            if v is None:
                env.pop(str(k), None)
            else:
                env[str(k)] = str(v)
    for key in ("OMB_REVIEW_CAPTURE", "OMB_FINDER_SHADOW"):
        env.pop(key, None)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["NO_COLOR"] = "1"
    # Child tests must never enqueue themselves behind the supervising runner.
    env.pop("OMB_VM_CAPACITY", None)
    spawn_argv = slot.command(_build_spawn_argv(cmd.argv, config.subprocess_nice))

    if config.block_on_critical_memory_pressure:
        pressure = _host_memory_pressure_level(config.linux_critical_mem_available_mb)
        if pressure is not None and pressure >= MEMORY_PRESSURE_CRITICAL_LEVEL:
            with stderr_path.open("ab") as err_f:
                err_f.write(
                    f"[omb-runner] deferring spawn: host memory pressure critical (level={pressure})\n".encode(
                        "utf-8", errors="replace"
                    )
                )
            return CliResult(
                status="transient_error",
                exit_code=None,
                session_id=None,
                structured_output=None,
                stdout_log_path=str(stdout_path),
                stderr_log_path=str(stderr_path),
                error_detail="host_memory_pressure_critical",
                retry_after_sec=60,
            )

    with _quota_group_queue_lock(config, req.quota_group, slot):
        if slot.expired:
            return CliResult("transient_error", None, None, None, "", "", "vm_capacity_timeout", 60)
        # Both pool admission and a serialized provider may have queued us.
        if req.renew_leases and not req.renew_leases(req.timeout_sec + 60):
            return _lease_lost()
        from .pr_ownership import before_spawn
        owner = before_spawn(config.state_dir, req.run_id)
        if owner:
            spawn_argv = owner.command(spawn_argv, step=req.step_name)
        with stdout_path.open("wb") as out_f, stderr_path.open("wb") as err_f:
            try:
                proc = subprocess.Popen(
                    spawn_argv,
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
                if req.on_spawn:
                    req.on_spawn()
                started = time.monotonic()
                deadline = started + req.timeout_sec
                kill_reason = None
                if cmd.stdin_text is not None and proc.stdin is not None:
                    kill_reason, rss_exceeded_mb = _feed_prompt(
                        proc, cmd.stdin_text, deadline, config.max_subprocess_rss_mb,
                    )
                watch_egm = (
                    req.egm_checked_sha and req.result_kind == "verifier"
                    and req.executor == "opencode" and req.read_only and not req.resume_session_id
                )

                last_snapshot = None

                def capture_egm_failure() -> bool:
                    nonlocal review_deadline_report, last_snapshot
                    try:
                        info = stdout_path.stat()
                    except OSError:
                        return False
                    stamp = (info.st_ino, info.st_size, info.st_mtime_ns)
                    if stamp == last_snapshot:
                        return False
                    last_snapshot = stamp
                    review_deadline_report = _egm_background_failure(req, stdout_path, err_f)
                    return review_deadline_report is not None

                midpoint_logged = False

                def observe_review() -> bool:
                    nonlocal midpoint_logged
                    elapsed = time.monotonic() - started
                    if not midpoint_logged and elapsed >= req.egm_observe_after_sec:
                        midpoint_logged = True
                        verdict = None
                        if watch_egm:
                            progress = read_review_progress(stdout_path, resume_session_id=req.resume_session_id)
                            report = _checked_egm_report(req, progress)
                            if report and progress.report_is_current:
                                verdict = report["verdict"]
                        _log_review_deadline(err_f, "egm_midpoint", elapsed_sec=round(elapsed, 1), verdict=verdict)
                    return False

                poll_review = None
                if req.egm_observe_after_sec is not None:
                    poll_review = observe_review
                elif watch_egm and not req.egm_required_jobs:
                    poll_review = capture_egm_failure
                if kill_reason is None:
                    exit_code, kill_reason, rss_exceeded_mb = _wait_with_memory_guard(
                        proc,
                        max(0, deadline - time.monotonic()),
                        config.max_subprocess_rss_mb,
                        report_ready=poll_review,
                    )
                if kill_reason == EGM_REPORT_READY:
                    review_deadline_detail = EGM_REPORT_READY
                elif kill_reason == "timeout" and watch_egm:
                    try:
                        exit_code, kill_reason, rss_exceeded_mb, review_deadline_report, review_deadline_detail = (
                            _review_deadline(req, config, proc, stdout_path, err_f, deadline)
                        )
                    except OSError:
                        review_deadline_detail = EGM_DEADLINE_UNVERIFIED
                if kill_reason is not None:
                    timed_out = True
                    if kill_reason == "rss_exceeded" and rss_exceeded_mb is not None:
                        err_f.write(
                            f"\n[omb-runner] terminating process group: RSS {rss_exceeded_mb:.0f}MB exceeded limit {config.max_subprocess_rss_mb}MB\n".encode(
                                "utf-8", errors="replace"
                            )
                        )
                    _terminate_process_group(proc)
                    exit_code = proc.returncode
                    if review_deadline_detail:
                        _log_review_deadline(err_f, "egm_standalone_termination", exit_code=exit_code)
            except BaseException:
                _terminate_process_group(proc)
                raise

    harness_capture.observe_usage(meta, req.executor, stdout_path, interrupted=timed_out or exit_code != 0)
    if owner:
        owner.require_drained()
    stdout_tail = _read_tail(stdout_path)
    stderr_tail = _read_tail(stderr_path)
    combined_tail = (codex_diagnostics(stdout_tail, stderr_tail) if req.executor == "codex"
                     else f"{stderr_tail}\n{stdout_tail}")
    progress = None
    # Every OpenCode verifier is bound to the bounded parent-session
    # snapshot; the legacy 16 MiB tail parse must never re-derive
    # session/report from child events on timeout/deadline paths.
    if req.executor == "opencode" and req.result_kind == "verifier":
        # Bind the output, child evidence, and single-envelope fallback inside
        # the OpenCode adapter owner.
        progress, session_id, structured = read_verifier_output(
            adapter,
            req_with_schema,
            stdout_path,
            exit_code=exit_code,
            timed_out=timed_out,
            review_deadline_detail=review_deadline_detail,
            last_message_path=cmd.last_message_path,
        )
    elif req.executor == "opencode" and req.result_kind == "worker":
        parent, output, failure = worker_output(
            stdout_path, req.resume_session_id, failed=exit_code != 0, raw_session_id=True,
            candidate_matches=lambda val: extract_last_expected_result(val, "worker") is not None)
        if timed_out:
            # A timed-out first worker attempt must still preserve the parent
            # session established by step_start in the log for resume state.
            parent = parent or req.resume_session_id
            output, failure = "", None
        session_id, structured = adapter.parse_output(req_with_schema, output, cmd.last_message_path)
        session_id = sanitize_utf8_value(parent or session_id)
        plain = _diagnostic_tail(stdout_path, parent_session_id=parent, from_reduced_log=True)
        # An incomplete-log marker must not mask plain-text provider
        # diagnostics (e.g. a bare HTTP 429 line) on stdout.
        combined_tail = "\n".join(part for part in (failure, plain, stderr_tail) if part)
        if failure and (exit_code != 0 or validate_worker_result(structured) is not None):
            structured = None
    else:
        stdout_for_parse = _read_tail(stdout_path, max_bytes=MAX_PARSE_STDOUT_BYTES)
        session_id, structured = adapter.parse_output(req_with_schema, stdout_for_parse, cmd.last_message_path)
        if req.executor in ("codex", "agy") and not session_id and stdout_path.stat().st_size > MAX_PARSE_STDOUT_BYTES:
            session_id = initial_session_id(stdout_path)

    if review_deadline_detail:
        return CliResult(
            status="timed_out" if review_deadline_detail == EGM_DEADLINE_UNVERIFIED else "ok",
            exit_code=exit_code,
            session_id=session_id,
            structured_output=review_deadline_report,
            stdout_log_path=str(stdout_path),
            stderr_log_path=str(stderr_path),
            error_detail=review_deadline_detail,
            retry_after_sec=None,
        )

    if timed_out:
        detail = (
            f"cli_rss_limit_exceeded:{int(rss_exceeded_mb)}MB>{config.max_subprocess_rss_mb}MB"
            if rss_exceeded_mb is not None
            else "cli_timeout_expired"
        )
        return CliResult(
            status="timed_out",
            exit_code=exit_code,
            session_id=session_id,
            structured_output=structured,
            stdout_log_path=str(stdout_path),
            stderr_log_path=str(stderr_path),
            error_detail=detail,
            retry_after_sec=None,
        )

    schema_err = (
        validate_verifier_result(structured)
        if req.result_kind == "verifier"
        else validate_worker_result(structured)
    )

    missing_egm_report = (
        progress is not None and req.egm_required_jobs and exit_code == 0 and schema_err is not None
    )
    stdout_diagnostics = ""
    if progress is not None:
        # Exclude stdout report text. A retained diagnostic belongs to the
        # parent or is process-level and can classify a provider failure.
        stdout_diagnostics = progress.provider_error or ""
        combined_tail = stdout_diagnostics
        if exit_code != 0 or structured is None or not req.egm_required_jobs:
            stdout_diagnostics += "\n" + _diagnostic_tail(
                stdout_path, parent_session_id=progress.raw_session_id, from_reduced_log=True,
            )
            combined_tail = stdout_diagnostics + "\n" + stderr_tail

    # Ignore unrelated background MCP stderr noise when CLI exited 0 with valid structured output.
    diagnosis = None if exit_code == 0 and schema_err is None else provider_failure(combined_tail)
    if missing_egm_report and diagnosis and diagnosis[0] == "auth_error":
        # Stderr alone on a successful exit cannot mark the profile as
        # unauthenticated when the required report is missing.
        diagnosis = provider_failure(stdout_diagnostics)
    if diagnosis:
        status, detail, retry_after = diagnosis
        return CliResult(
            status=status,
            exit_code=exit_code,
            session_id=session_id,
            structured_output=structured,
            stdout_log_path=str(stdout_path),
            stderr_log_path=str(stderr_path),
            error_detail=detail,
            retry_after_sec=retry_after,
        )

    if missing_egm_report:
        # Successful process exit with incomplete EGM evidence is not a
        # provider failure, even if the reviewed content quotes an API error.
        return CliResult(
            status="invalid_output", exit_code=exit_code, session_id=session_id,
            structured_output=None, stdout_log_path=str(stdout_path), stderr_log_path=str(stderr_path),
            error_detail="egm_required_jobs_unverified", retry_after_sec=None,
        )

    if exit_code != 0:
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

    if schema_err is not None:
        return CliResult(
            status="invalid_output",
            exit_code=exit_code,
            session_id=session_id,
            structured_output=structured,
            stdout_log_path=str(stdout_path),
            stderr_log_path=str(stderr_path),
            error_detail=schema_err,
            retry_after_sec=None,
        )

    if req.result_kind == "verifier":
        if req.egm_required_jobs:
            required = set(req.egm_required_jobs)
            if (
                structured["checked_sha"] != req.egm_checked_sha
                or progress is None
                or not progress.raw_report_message_id
                or not required.issubset(progress.launched_titles())
                or not required.issubset(_export_completed_jobs(progress, config, cmd, env, slot))
            ):
                return CliResult(
                    status="invalid_output", exit_code=exit_code, session_id=session_id,
                    structured_output=structured, stdout_log_path=str(stdout_path),
                    stderr_log_path=str(stderr_path), error_detail="egm_required_jobs_unverified",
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

    assert structured is not None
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
