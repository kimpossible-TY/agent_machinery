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
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import pwd
import sqlite3
import stat
import subprocess
import sys
import time

# The installed root service only imports the root-owned copy.
if Path(__file__) == Path("/usr/local/sbin/omb-idle-autostop"):
    sys.path.insert(0, "/usr/local/lib/omb-runner")
    from machinery_root import (
        InvalidMachineryRootError,
        VM_MACHINERY_ROOT_FILE,
        normalize_remote_directory,
        resolve_vm_state_dir,
    )
    from state_locks import (
        ADMISSION_LOCK_NAME,
        BOOT_ID_PATH,
        open_admission_lock,
    )
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from omb_runner.machinery_root import (
        InvalidMachineryRootError,
        VM_MACHINERY_ROOT_FILE,
        normalize_remote_directory,
        resolve_vm_state_dir,
    )
    from omb_runner.state_locks import (
        ADMISSION_LOCK_NAME,
        BOOT_ID_PATH,
        open_admission_lock,
    )

TERMINAL_STATES = frozenset({"DONE", "BLOCKED", "FAILED", "CANCELLED"})
_VM_MACHINERY_ROOT_FILE = VM_MACHINERY_ROOT_FILE


def _validated_abs_path(path: Path, *, min_parts: int = 2) -> Path | None:
    return normalize_remote_directory(str(path), min_parts=min_parts)


def _resolve_state_dir(explicit_state_dir: Path | None, pw) -> Path | None:
    """Resolve state dir using the shared VM machinery-root contract.

    Delegates env, atomic persisted-file read, and default-root selection to
    ``machinery_root.resolve_vm_state_dir``. Callers must drop privileges
    before calling this.
    """
    if explicit_state_dir is not None:
        return _validated_abs_path(explicit_state_dir)
    try:
        return resolve_vm_state_dir(
            home_dir=pw.pw_dir or None,
            persisted_file=_VM_MACHINERY_ROOT_FILE,
        )
    except InvalidMachineryRootError:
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


def _state_db_paths(state_dir: Path) -> list[Path]:
    """DBs whose active/due rows block poweroff (default runner + persistent publisher)."""
    paths = [state_dir / "runner.sqlite3"]
    publisher_dir = state_dir / "github-merge-gate"
    if publisher_dir.is_symlink() or (publisher_dir.exists() and not publisher_dir.is_dir()):
        paths.append(publisher_dir)
    elif publisher_dir.is_dir():
        paths.append(publisher_dir / "runner.sqlite3")
    return paths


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


# The standard VM's standalone Spot guest cannot import the Runner package.
# It uses this boot-local marker and a shared lock on the state directory.
SHUTDOWN_PENDING = Path("/run/omb-runner-poweroff.pending")


@contextmanager
def _exclude_guest(state_dir):
    fd = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield not (SHUTDOWN_PENDING.exists() or SHUTDOWN_PENDING.is_symlink())
    finally:
        os.close(fd)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--user", required=True)
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--idle-minutes", type=int, default=45)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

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
            # Fresh VM: create the lock so the shutdown marker has a fence
            # to write; existing non-regular/FIFO lock paths fail closed.
            fd = open_admission_lock(state_dir, create=True, require_uid=pw.pw_uid)
            try:
                os.chmod(locks, 0o700)
            except OSError:
                pass
        except OSError:
            return 0
        with os.fdopen(fd, "r+b") as admission, _exclude_guest(state_dir) as idle:
            if not idle or not _is_owned_regular(locks / ADMISSION_LOCK_NAME, pw.pw_uid):
                return 0
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 0
            if (_any_run_slot_locked(locks, pw.pw_uid)
                    or _transfer_activity_recent(locks, float(now), idle_sec, pw.pw_uid)
                    or any(_db_has_active_or_due_work(db, now, idle_sec, pw.pw_uid)
                           for db in _state_db_paths(state_dir))
                    or _recent_pty_activity(float(now), idle_sec)):
                return 0
            if args.dry_run:
                print(f"[omb-idle-autostop] DRY-RUN would poweroff at {now}")
                return 0
            # poweroff queues shutdown; fence new runs until the next boot.
            admission.write(BOOT_ID_PATH.read_bytes())
            admission.truncate()
            admission.flush()
            os.fsync(fd)
            try:
                if dropped:
                    _restore_root()
                try:
                    SHUTDOWN_PENDING.touch(mode=0o644, exist_ok=False)
                    try:
                        subprocess.run(["/sbin/poweroff"], check=True)
                    except OSError:
                        SHUTDOWN_PENDING.unlink()
                        raise
                    except subprocess.CalledProcessError as exc:
                        if exc.returncode > 0:
                            SHUTDOWN_PENDING.unlink()
                        raise
                finally:
                    if dropped:
                        _drop_privileges(pw)
            except (OSError, subprocess.SubprocessError):
                if not SHUTDOWN_PENDING.exists():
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
