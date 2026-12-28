"""Single symlink-safe owner for `<state_dir>/locks` creation and admission lock policy."""
import fcntl
import os
from pathlib import Path
import stat

ADMISSION_LOCK_NAME = "admission.lock"
BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")


def ensure_locks_dir(state_dir) -> Path:
    """Create (if needed) and return the locks dir, refusing a symlink at any step."""
    locks = Path(state_dir) / "locks"
    if locks.is_symlink():
        raise OSError(f"refusing symlink locks directory: {locks}")
    locks.mkdir(parents=True, exist_ok=True, mode=0o700)
    if locks.is_symlink():
        raise OSError(f"refusing symlink locks directory: {locks}")
    return locks


def open_regular_lock(
    path,
    *,
    create: bool = True,
    require_uid: int | None = None,
) -> int:
    """Open a lock file without following symlinks or blocking on FIFOs.

    Every lock path must be a regular, singly-linked file. ``O_NONBLOCK`` plus
    the ``S_ISREG`` check prevents opening a FIFO for lock/marker reads from
    hanging forever. Shared by admission, idle-autostop, and remote guards.
    """
    lock_path = Path(path)
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    if create:
        flags |= os.O_CREAT
    fd = os.open(lock_path, flags, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError(f"refusing non-regular lock: {lock_path}")
        if require_uid is not None and info.st_uid != require_uid:
            raise PermissionError(f"lock owner mismatch: {lock_path}")
    except BaseException:
        os.close(fd)
        raise
    return fd


def open_admission_lock(
    state_dir,
    *,
    create: bool = True,
    require_uid: int | None = None,
) -> int:
    """Open the admission lock via the shared regular-file lock policy."""
    locks = ensure_locks_dir(state_dir)
    return open_regular_lock(
        locks / ADMISSION_LOCK_NAME, create=create, require_uid=require_uid,
    )


def read_admission_marker(fd: int) -> bytes:
    """Read the shutdown boot-id marker from an already-validated lock fd."""
    try:
        if hasattr(os, "pread"):
            return os.pread(fd, 64, 0)
        position = os.lseek(fd, 0, os.SEEK_CUR)
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            return os.read(fd, 64)
        finally:
            os.lseek(fd, position, os.SEEK_SET)
    except OSError:
        return b""


def admission_shutdown_pending(fd: int, *, boot_id_path=None) -> bool:
    """True when the lock's marker names the current boot (single verification rule)."""
    marker = read_admission_marker(fd)
    if not marker:
        return False
    boot = BOOT_ID_PATH if boot_id_path is None else Path(boot_id_path)
    try:
        if not boot.is_file():
            return False
        return boot.read_bytes() == marker
    except OSError:
        return False
