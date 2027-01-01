#!/usr/bin/env python3
"""Lightweight macOS resident-daemon memory watchdog for 8 GB hosts.

Recycles known leaking resident processes (`flow-engine`, `macmon`, idle
`opencode serve --service`) before they exhaust RAM and trigger macOS
WindowServer watchdog crashes. Never touches active `opencode run --standalone`
workers (which are governed by `omb_runner.cli_runner`'s RSS circuit breaker).
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
import signal
import subprocess
import sys
import time

DEFAULT_FLOW_ENGINE_MAX_MB = 1536
DEFAULT_MACMON_MAX_MB = 512
DEFAULT_OPENCODE_SERVICE_MAX_MB = 1536


@dataclass(frozen=True)
class ProcEntry:
    pid: int
    ppid: int
    rss_mb: float
    comm: str
    args: str


def parse_ps_output(raw: str) -> list[ProcEntry]:
    entries: list[ProcEntry] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split(None, 3)
        if len(parts) < 4:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
            rss_kb = int(parts[2])
        except ValueError:
            continue
        args = parts[3]
        comm = os.path.basename(args.split()[0]) if args.split() else ""
        entries.append(ProcEntry(pid=pid, ppid=ppid, rss_mb=rss_kb / 1024.0, comm=comm, args=args))
    return entries


def list_processes() -> list[ProcEntry]:
    completed = subprocess.run(
        ["/bin/ps", "-axo", "pid=,ppid=,rss=,args="],
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    )
    return parse_ps_output(completed.stdout)


def _opencode_service(args: str) -> bool:
    # A standalone worker's prompt follows "--" and may quote a full command.
    argv = args.split()
    if len(argv) < 3 or argv[1] != "serve":
        return False
    end = argv.index("--") if "--" in argv else len(argv)
    return "--service" in argv[2:end]


def classify_action(
    proc: ProcEntry,
    *,
    flow_engine_max_mb: int = DEFAULT_FLOW_ENGINE_MAX_MB,
    macmon_max_mb: int = DEFAULT_MACMON_MAX_MB,
    opencode_service_max_mb: int = DEFAULT_OPENCODE_SERVICE_MAX_MB,
) -> tuple[str, str] | None:
    """Return (action_kind, reason) if `proc` exceeds its leak threshold, else None."""
    if proc.comm == "flow-engine" and proc.rss_mb > flow_engine_max_mb:
        return ("recycle_flow_engine", f"flow-engine RSS {proc.rss_mb:.0f}MB > {flow_engine_max_mb}MB")
    if proc.comm == "macmon" and proc.rss_mb > macmon_max_mb:
        return ("kill_macmon", f"macmon RSS {proc.rss_mb:.0f}MB > {macmon_max_mb}MB")
    if (
        proc.comm == "opencode"
        and _opencode_service(proc.args)
        and proc.rss_mb > opencode_service_max_mb
    ):
        return (
            "recycle_opencode_service",
            f"opencode serve --service RSS {proc.rss_mb:.0f}MB > {opencode_service_max_mb}MB",
        )
    return None


def _terminate_pid(pid: int, grace_sec: float = 3.0) -> str:
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return "already_exited"
    except PermissionError:
        return "permission_denied"
    deadline = time.monotonic() + grace_sec
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return "terminated_sigterm"
        time.sleep(0.2)
    try:
        os.kill(pid, signal.SIGKILL)
        return "killed_sigkill"
    except ProcessLookupError:
        return "terminated_sigterm"
    except PermissionError:
        return "permission_denied"


def execute_action(
    proc: ProcEntry,
    action_kind: str,
    dry_run: bool = False,
    flow_engine_label: str | None = None,
) -> str:
    if dry_run:
        return f"dry_run:{action_kind}"
    uid = os.getuid()
    if action_kind == "recycle_flow_engine":
        label = (flow_engine_label or os.environ.get("OMB_WATCHDOG_FLOW_ENGINE_LABEL", "")).strip()
        if label:
            res = subprocess.run(
                ["/bin/launchctl", "kickstart", "-k", f"gui/{uid}/{label}"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if res.returncode == 0:
                return f"launchctl_kickstart:{label}"
        return _terminate_pid(proc.pid)
    if action_kind == "recycle_opencode_service":
        return _terminate_pid(proc.pid)
    if action_kind == "kill_macmon":
        return _terminate_pid(proc.pid)
    return "ignored"


def run_once(
    *,
    flow_engine_max_mb: int = DEFAULT_FLOW_ENGINE_MAX_MB,
    macmon_max_mb: int = DEFAULT_MACMON_MAX_MB,
    opencode_service_max_mb: int = DEFAULT_OPENCODE_SERVICE_MAX_MB,
    dry_run: bool = False,
    processes: list[ProcEntry] | None = None,
) -> list[dict]:
    entries = list_processes() if processes is None else processes
    events: list[dict] = []
    now_iso = datetime.now(timezone.utc).isoformat()
    for proc in entries:
        decision = classify_action(
            proc,
            flow_engine_max_mb=flow_engine_max_mb,
            macmon_max_mb=macmon_max_mb,
            opencode_service_max_mb=opencode_service_max_mb,
        )
        if decision is None:
            continue
        action_kind, reason = decision
        outcome = execute_action(proc, action_kind, dry_run=dry_run)
        events.append({
            "at": now_iso,
            "pid": proc.pid,
            "comm": proc.comm,
            "rss_mb": round(proc.rss_mb, 1),
            "action": action_kind,
            "reason": reason,
            "outcome": outcome,
        })
    return events


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Resident daemon memory watchdog")
    parser.add_argument("--flow-engine-max-mb", type=int, default=int(os.environ.get("OMB_WATCHDOG_FLOW_ENGINE_MAX_MB", DEFAULT_FLOW_ENGINE_MAX_MB)))
    parser.add_argument("--macmon-max-mb", type=int, default=int(os.environ.get("OMB_WATCHDOG_MACMON_MAX_MB", DEFAULT_MACMON_MAX_MB)))
    parser.add_argument("--opencode-service-max-mb", type=int, default=int(os.environ.get("OMB_WATCHDOG_OPENCODE_SERVICE_MAX_MB", DEFAULT_OPENCODE_SERVICE_MAX_MB)))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    events = run_once(
        flow_engine_max_mb=args.flow_engine_max_mb,
        macmon_max_mb=args.macmon_max_mb,
        opencode_service_max_mb=args.opencode_service_max_mb,
        dry_run=args.dry_run,
    )
    if events or args.verbose:
        print(json.dumps({"events": events}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
