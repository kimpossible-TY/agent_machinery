#!/usr/bin/env python3
"""Safe idle auto-poweroff for dedicated omb-runner Linux GCE VM.

Powers off the VM ONLY when ALL of the following hold:
1. System uptime >= idle_minutes.
2. The timer holds the exclusive admission flock and no legacy slot is held.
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
import subprocess
import time

# Keep in sync with the standalone SSH guest's private_lock.py helper.
SHUTDOWN_PENDING = Path("/run/omb-runner-poweroff.pending")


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
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
        finally:
            os.close(fd)
    return False


def _db_has_active_or_due_work(db_path: Path, now: int, idle_sec: int) -> bool:
    if not db_path.is_file() or db_path.is_symlink():
        return False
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


def _shutdown_if_idle(state_dir, now, idle_sec, dry_run):
    try:
        fd = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return 0
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        if (SHUTDOWN_PENDING.is_file()
                or _any_run_slot_locked(state_dir / "locks")
                or _db_has_active_or_due_work(state_dir / "runner.sqlite3", now, idle_sec)
                or _recent_pty_activity(float(now), idle_sec)):
            return 0
        if dry_run:
            print(f"[omb-idle-autostop] DRY-RUN would poweroff at {now}")
            return 0

        # poweroff queues shutdown and may return while SSH still accepts work.
        # Keep admission closed until the boot-local marker is cleared by reboot.
        SHUTDOWN_PENDING.touch(mode=0o644, exist_ok=False)
        try:
            print(f"[omb-idle-autostop] Idle >= {idle_sec // 60}m with no active runs; powering off.", flush=True)
            subprocess.run(["/sbin/poweroff"], check=True)
        except OSError:
            SHUTDOWN_PENDING.unlink()
            raise
        except subprocess.CalledProcessError as exc:
            if exc.returncode > 0:
                SHUTDOWN_PENDING.unlink()
            raise
        return 0
    finally:
        os.close(fd)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--user", required=True, help="Linux account running omb-runner")
    parser.add_argument("--idle-minutes", type=int, default=45)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    idle_sec = max(args.idle_minutes, 10) * 60
    now = int(time.time())
    if _uptime_sec() < idle_sec:
        return 0
    state_dir = Path(pwd.getpwnam(args.user).pw_dir) / "Developer/agent_machinery/runner/state"
    return _shutdown_if_idle(state_dir, now, idle_sec, args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
