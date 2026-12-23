#!/usr/bin/env python3
"""Safe idle auto-poweroff for dedicated omb-runner Linux GCE VM.

Powers off the VM ONLY when ALL of the following hold:
1. System uptime >= idle_minutes.
2. No omb-runner run-slot flock is currently held.
3. No non-terminal active run (INIT..FIX_LOOP) was updated within idle_minutes.
4. No PAUSED_QUOTA run has resume_after within the next 60 minutes.
5. No interactive PTY (/dev/pts/*) was modified within idle_minutes.
"""
from __future__ import annotations

import argparse
import fcntl
import os
from pathlib import Path
import pwd
import sqlite3
import stat
import subprocess
import sys
import time

TERMINAL_STATES = frozenset({"DONE", "BLOCKED", "FAILED", "CANCELLED"})


def _uptime_sec() -> float:
    try:
        return float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0])
    except (OSError, ValueError, IndexError):
        return 0.0


def _any_run_slot_locked(locks_dir: Path) -> bool:
    if not locks_dir.is_dir():
        return False
    for p in locks_dir.glob("run-slot-*.lock"):
        if p.is_symlink() or not p.is_file():
            continue
        fd = os.open(p, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
            except BlockingIOError:
                return True
        finally:
            os.close(fd)
    return False


def _db_has_active_or_due_work(db_path: Path, now: int, idle_sec: int) -> bool:
    if not db_path.is_file() or db_path.is_symlink():
        return True
    try:
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
        try:
            rows = conn.execute(
                "SELECT state, updated_at, resume_after FROM runs WHERE state NOT IN ('DONE','BLOCKED','FAILED','CANCELLED')"
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        # Fail safe: never shut down if DB cannot be inspected.
        return True

    for state, updated_at, resume_after in rows:
        if state == "PAUSED_QUOTA":
            if resume_after is None or int(resume_after) <= now + 3600:
                return True
        elif state != "PAUSED_APPROVAL":
            if updated_at is not None and (now - int(updated_at)) < idle_sec:
                return True
    return False


def _recent_pty_activity(now: float, idle_sec: int) -> bool:
    pts = Path("/dev/pts")
    if not pts.is_dir():
        return False
    for entry in pts.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if (now - entry.stat().st_mtime) < idle_sec:
                return True
        except OSError:
            continue
    return False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--user", required=True)
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--idle-minutes", type=int, default=45)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    idle_sec = max(args.idle_minutes, 10) * 60
    now = int(time.time())
    state_dir = args.state_dir or Path(f"/home/{args.user}/Developer/agent_machinery/runner/state")

    if _uptime_sec() < idle_sec:
        return 0
    locks = state_dir / "locks"
    try:
        fd = os.open(locks / "admission.lock", os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return 0
    with os.fdopen(fd, "r+b") as admission:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != pwd.getpwnam(args.user).pw_uid or info.st_nlink != 1:
            return 0
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        if (_any_run_slot_locked(locks) or _db_has_active_or_due_work(state_dir / "runner.sqlite3", now, idle_sec)
                or _recent_pty_activity(float(now), idle_sec)):
            return 0
        if args.dry_run:
            print(f"[omb-idle-autostop] DRY-RUN would poweroff at {now}")
            return 0
        # poweroff queues shutdown; fence new runs until the next boot.
        admission.write(Path("/proc/sys/kernel/random/boot_id").read_bytes())
        admission.truncate()
        admission.flush()
        try:
            subprocess.run(["/sbin/poweroff"], check=True)
        except (OSError, subprocess.SubprocessError):
            admission.truncate(0)
            raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
