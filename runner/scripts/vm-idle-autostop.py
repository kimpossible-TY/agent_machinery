#!/usr/bin/env python3
"""Safe idle auto-poweroff for dedicated omb-runner Linux GCE VM.

Powers off the VM ONLY when the exclusive admission-lock fence is acquired
(no shared admission lock held by an in-flight transfer, run setup, or
verifier) and ALL of the following hold:
1. System uptime >= idle_minutes.
2. No omb-runner run-slot flock is currently held.
3. No non-terminal active run (INIT..FIX_LOOP) was updated within idle_minutes.
4. No PAUSED_QUOTA run has resume_after within the next 60 minutes, and no
   recently completed (DONE/BLOCKED/FAILED/CANCELLED) or PAUSED_APPROVAL run
   is still within the post-run/approval grace window.
5. No interactive PTY (/dev/pts/*) was modified within idle_minutes.
6. No in-flight transfer activity fence (transfer.activity mtime from real
   repo/staged/machinery/ssh transfers) was refreshed within idle_minutes.
   Read-only mirror polls hold the shared admission lock during export but do
   not refresh transfer.activity, so polling never resets the idle timer.

A freshly provisioned VM with no admission lock or DB yet is idle; an existing
DB that cannot be inspected fails safe instead of powering off.

Privilege model: the systemd unit runs as root only so it can call
/sbin/poweroff. Effective privileges are dropped to --user (via seteuid,
keeping saved-uid 0) BEFORE any access to the user-owned state dir, locks,
or runner.sqlite3, and regained only for the poweroff call. Opening the
WAL-mode DB as root would create root-owned -shm/-wal sidecars that
permanently break non-root runner access, so root never touches them.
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
import time

TERMINAL_STATES = frozenset({"DONE", "BLOCKED", "FAILED", "CANCELLED"})
_VM_MACHINERY_ROOT_FILE = Path("/etc/omb-runner/machinery-root")


def _validated_abs_path(path: Path, *, min_parts: int = 2) -> Path | None:
    # Single machinery-root contract (shared with state_machine.py,
    # remote_vm.require_target, and setup-agent-vm.sh): absolute, no
    # ".." segment, no whitespace/control characters, never "/".
    text = str(path)
    if not text or text != text.strip():
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in text):
        return None
    if not path.is_absolute() or ".." in path.parts or len(path.parts) < min_parts:
        return None
    if str(path) == "/":
        return None
    return path


def _resolve_state_dir(explicit_state_dir: Path | None, pw) -> Path | None:
    """Resolve state dir using the shared VM machinery-root contract.

    The persisted root is read atomically (single open/fstat, bounded
    4096-byte read that fails closed on overflow) exactly like
    state_machine._vm_state_dir -- no racy pre-open lstat, no unbounded
    read. Callers must drop privileges before calling this.
    """
    if explicit_state_dir is not None:
        return _validated_abs_path(explicit_state_dir)
    env_root = os.environ.get("OMB_REMOTE_MACHINERY_ROOT")
    if env_root:
        root = _validated_abs_path(Path(env_root), min_parts=3)
        return (root / "runner/state") if root is not None else None
    persisted = _VM_MACHINERY_ROOT_FILE
    try:
        fd = os.open(persisted, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        fd = -1
    except OSError:
        return None
    if fd >= 0:
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            with os.fdopen(fd, "rb") as stream:
                fd = -1
                raw = stream.read(4097)
                if len(raw) > 4096:
                    return None
        except (OSError, UnicodeError):
            return None
        finally:
            if fd >= 0:
                os.close(fd)
        try:
            recorded = raw.decode("utf-8").strip()
        except UnicodeError:
            return None
        if recorded:
            root = _validated_abs_path(Path(recorded), min_parts=3)
            return (root / "runner/state") if root is not None else None
    if pw.pw_dir:
        home = _validated_abs_path(Path(pw.pw_dir))
        return (home / "Developer/agent_machinery/runner/state") if home is not None else None
    return None


def _uptime_sec() -> float:
    try:
        return float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0])
    except (OSError, ValueError, IndexError):
        return 0.0


def _drop_privileges(pw) -> bool:
    """Drop euid to the service user (root kept as saved-uid). Returns True if dropped."""
    if os.geteuid() != 0:
        return False
    try:
        os.initgroups(pw.pw_name, pw.pw_gid)
    except (PermissionError, OSError, KeyError):
        os.setgroups([pw.pw_gid])
    os.setgid(pw.pw_gid)
    os.seteuid(pw.pw_uid)
    return True


def _restore_root() -> None:
    if os.getuid() == 0:
        os.seteuid(0)


def _is_owned_regular(path: Path, uid: int) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_uid == uid
        and info.st_nlink == 1
        and not path.is_symlink()
    )


def _any_run_slot_locked(locks_dir: Path, uid: int | None = None) -> bool:
    # Fail safe (treat as locked / do not power off) on any anomaly.
    if locks_dir.is_symlink() or not locks_dir.is_dir():
        return locks_dir.exists() or locks_dir.is_symlink()
    for p in sorted(locks_dir.glob("run-slot-*.lock")):
        if uid is not None and not _is_owned_regular(p, uid):
            return True
        if p.is_symlink() or not p.is_file():
            return True
        try:
            fd = os.open(p, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return True
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
            except BlockingIOError:
                return True
        finally:
            os.close(fd)
    return False


def _transfer_activity_recent(locks_dir: Path, now: float, idle_sec: int, uid: int | None = None) -> bool:
    """True while a non-interactive VM transfer is in flight.

    remote_vm._remote_admission_command touches
    <state_dir>/locks/transfer.activity under the shared admission
    lock before each sync/upload/export step; a fresh mtime means a
    transfer is running (or between steps) and must not be powered
    off. Symlink/non-regular/wrong-owner anomalies fail safe.
    """
    activity = locks_dir / "transfer.activity"
    if activity.is_symlink():
        return True
    if not activity.exists():
        return False
    if uid is not None and not _is_owned_regular(activity, uid):
        return True
    try:
        return (now - activity.stat().st_mtime) < idle_sec
    except OSError:
        return True


def _db_has_active_or_due_work(db_path: Path, now: int, idle_sec: int, uid: int | None = None) -> bool:
    # A genuinely absent DB (fresh VM, no run ever started) is idle, not
    # an anomaly: neither admission.lock nor runner.sqlite3 exists until
    # the first run, and treating absence as work bills the VM forever.
    # Symlinks and non-regular existing paths still fail safe.
    if db_path.is_symlink():
        return True
    if not db_path.exists():
        return False
    if not db_path.is_file():
        return True
    if uid is not None and not _is_owned_regular(db_path, uid):
        return True
    try:
        # absolute() (not resolve()): no symlink-resolution TOCTOU walk.
        conn = sqlite3.connect(f"{db_path.absolute().as_uri()}?mode=ro", uri=True, timeout=2.0)
        try:
            rows = conn.execute(
                "SELECT state, updated_at, resume_after FROM runs",
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        # Fail safe: never shut down if DB cannot be inspected.
        return True

    for state, updated_at, resume_after in rows:
        recent = updated_at is not None and (now - int(updated_at)) < idle_sec
        if state == "PAUSED_QUOTA":
            if resume_after is None or int(resume_after) <= now + 3600:
                return True
            if recent:
                return True
        elif state == "PAUSED_APPROVAL":
            # A run paused awaiting approval still owns the VM for the
            # idle window after its last update.
            if recent:
                return True
        elif state in TERMINAL_STATES:
            # Post-run grace: a just-finished run may still be followed
            # by a final mirror pull / follow-up dispatch, so terminal
            # rows block poweroff for idle_sec after their last update.
            if recent:
                return True
        else:
            if recent:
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

    try:
        pw = pwd.getpwnam(args.user)
    except KeyError:
        return 2
    idle_sec = max(args.idle_minutes, 10) * 60
    now = int(time.time())

    # Drop privileges BEFORE any state-dir access (including resolving
    # the persisted machinery root) as the service user.
    dropped = _drop_privileges(pw)
    try:
        state_dir = _resolve_state_dir(args.state_dir, pw)
        if state_dir is None:
            return 2
        if _uptime_sec() < idle_sec:
            return 0
        locks = state_dir / "locks"
        if locks.is_symlink() or state_dir.is_symlink():
            return 0
        try:
            fd = os.open(locks / "admission.lock", os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            # Fresh VM: no run has created the lock yet (and no DB).
            # Create it so the shutdown marker has a fence to write,
            # then fall through to the idle checks below.
            try:
                locks.mkdir(parents=True, exist_ok=True, mode=0o700)
                if locks.is_symlink():
                    return 0
                try:
                    os.chmod(locks, 0o700)
                except OSError:
                    pass
                fd = os.open(locks / "admission.lock",
                             os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            except OSError:
                return 0
        except OSError:
            return 0
        with os.fdopen(fd, "r+b") as admission:
            if not _is_owned_regular(locks / "admission.lock", pw.pw_uid):
                return 0
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return 0
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 0
            if (_any_run_slot_locked(locks, pw.pw_uid)
                    or _transfer_activity_recent(locks, float(now), idle_sec, pw.pw_uid)
                    or _db_has_active_or_due_work(state_dir / "runner.sqlite3", now, idle_sec, pw.pw_uid)
                    or _recent_pty_activity(float(now), idle_sec)):
                return 0
            if args.dry_run:
                print(f"[omb-idle-autostop] DRY-RUN would poweroff at {now}")
                return 0
            # poweroff queues shutdown; fence new runs until the next boot.
            admission.write(Path("/proc/sys/kernel/random/boot_id").read_bytes())
            admission.truncate()
            admission.flush()
            os.fsync(fd)
            try:
                if dropped:
                    _restore_root()
                try:
                    subprocess.run(["/sbin/poweroff"], check=True)
                finally:
                    if dropped:
                        _drop_privileges(pw)
            except (OSError, subprocess.SubprocessError):
                admission.truncate(0)
                admission.flush()
                raise
    finally:
        if dropped and os.geteuid() == 0 and os.getuid() == 0:
            # Never exit still-rooted after a dropped/restore cycle error.
            try:
                _drop_privileges(pw)
            except OSError:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
