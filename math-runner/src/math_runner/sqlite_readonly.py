"""Read live SQLite stores and protected archives in the two runners and Observer.

Kept identical in each standalone package. Never open a live WAL as immutable.
"""
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import tempfile


class _ArchiveReader(sqlite3.Connection):
    _directory = None

    def close(self):
        try:
            super().close()
        finally:
            if self._directory is not None:
                self._directory.cleanup()
                self._directory = None


def _identity(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise OSError(f"expected a regular SQLite file: {path}")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def open_reader(path: Path, *, timeout=5.0) -> sqlite3.Connection:
    path = path.absolute()
    options = dict(uri=True, timeout=timeout, isolation_level=None)
    if path.stat().st_mode & 0o222:
        return sqlite3.connect(path.as_uri() + "?mode=ro", **options)

    # SQLite can create or chmod -wal and -shm even in mode=ro. They inherit
    # the archive's read-only mode and prevent a later writer from resuming.
    # Keep committed WAL frames. SQLite rebuilds the transient index privately.
    sources = [path, Path(str(path) + "-wal"), Path(str(path) + "-journal")]
    before = [_identity(source) for source in sources]
    directory = tempfile.TemporaryDirectory(prefix="runner-read-")
    try:
        for source, identity in zip(sources, before):
            if identity is None:
                continue
            fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as src, (Path(directory.name) / source.name).open("xb") as dst:
                shutil.copyfileobj(src, dst, length=1024 * 1024)
        if before != [_identity(source) for source in sources]:
            raise OSError("SQLite archive changed while being read")
        private = Path(directory.name) / path.name
        conn = sqlite3.connect(private.as_uri() + "?mode=ro", factory=_ArchiveReader, **options)
        conn._directory = directory
        return conn
    except BaseException:
        directory.cleanup()
        raise
