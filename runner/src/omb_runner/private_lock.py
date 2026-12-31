"""Private advisory locks shared by the controller and the standalone guest."""
import errno
import fcntl
import os
import stat
from contextlib import contextmanager
from pathlib import Path

SHUTDOWN_PENDING = Path("/run/omb-runner-poweroff.pending")


@contextmanager
def idle_shutdown_admission(state_dir):
    """Share the VM state-directory flock against the idle timer's exclusive decision."""
    fd = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        if SHUTDOWN_PENDING.is_file():
            raise OSError("standard Runner VM is powering off")
        yield
    finally:
        os.close(fd)


def open_lock_file(path) -> int:
    """Open a private regular lock file without following links."""
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise OSError(errno.ELOOP, f"refusing symlink lock file: {path.name}") from exc
        raise
    try:
        opened = os.fstat(fd)
        current = path.lstat()
        if (any(not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 for info in (opened, current))
                or (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)):
            raise OSError(f"private regular lock file required: {path.name}")
    except BaseException:
        os.close(fd)
        raise
    return fd


@contextmanager
def file_lock(path):
    """Try an exclusive lock and hold it until the context exits."""
    fd = open_lock_file(path)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)
