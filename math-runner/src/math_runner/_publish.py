"""Durable local staging and exclusive publication for files and directories."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import ctypes
import errno
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory


@contextmanager
def open_directory(path, *, canonical=False):
    flags = os.O_RDONLY | os.O_DIRECTORY
    if not canonical:
        fd = os.open(path, flags)
        try:
            yield fd
        finally:
            os.close(fd)
        return

    # Walk from the filesystem root so no replaced ancestor can redirect a
    # transaction, even between the caller's path validation and this open.
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("Expected a canonical directory")
    fd = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def sync_directory(directory):
    with open_directory(directory) as fd:
        os.fsync(fd)


@contextmanager
def _new_file(path, mode=0o600, *, dir_fd=None, encoding=None):
    name = path if dir_fd is None else path.name
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW
    mode_flag = "wb" if encoding is None else "w"
    with os.fdopen(os.open(name, flags, 0o600, dir_fd=dir_fd), mode_flag, encoding=encoding) as fh:
        yield fh
        fh.flush()
        os.fchmod(fh.fileno(), mode)
        os.fsync(fh.fileno())


def write(path, data, mode=0o600, *, dir_fd=None):
    with _new_file(path, mode, dir_fd=dir_fd) as fh:
        fh.write(data)


class PostPublishSyncError(OSError):
    """Raised when directory fsync fails after an exclusive rename has already published dest."""


def rename_exclusive(src, dest, *, src_dir_fd=None, dst_dir_fd=None):
    """Move the inode atomically, failing if dest is occupied."""
    with ExitStack() as stack:
        if src_dir_fd is None:
            src_dir_fd = stack.enter_context(open_directory(src.parent))
        if dst_dir_fd is None:
            dst_dir_fd = (src_dir_fd if src.parent == dest.parent else
                          stack.enter_context(open_directory(dest.parent)))
        libc = ctypes.CDLL(None, use_errno=True)
        args = src_dir_fd, os.fsencode(src.name), dst_dir_fd, os.fsencode(dest.name)
        if sys.platform == "darwin":
            result = libc.renameatx_np(*args, 4)  # RENAME_EXCL
        elif sys.platform == "linux" and hasattr(libc, "renameat2"):
            result = libc.renameat2(*args, 1)  # RENAME_NOREPLACE
        else:
            raise OSError(errno.ENOTSUP, "Exclusive rename is unavailable")
        if result:
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code), str(dest))
        try:
            os.fsync(dst_dir_fd)
            if src_dir_fd != dst_dir_fd:
                os.fsync(src_dir_fd)
        except OSError as exc:
            raise PostPublishSyncError(exc.errno, exc.strerror or str(exc), str(dest)) from exc


@contextmanager
def publish_file(dest, *, encoding=None, before_publish=None):
    """Stream into a private file and expose it only when complete."""
    with TemporaryDirectory(dir=dest.parent, prefix=".publish-") as tmp:
        stage = Path(tmp) / "artifact"
        with _new_file(stage, encoding=encoding) as fh:
            yield fh
        if before_publish is not None:
            before_publish()
        rename_exclusive(stage, dest)


def json_bytes(value, *, indent=None):
    """Serialize immutable JSON artifacts with the established canonical encoding."""
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                       separators=(",", ":"), indent=indent) + "\n").encode()


def publish_bytes(dest, data, *, before_publish=None, create_parent=False):
    dest = Path(dest)
    if create_parent:
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with publish_file(dest, before_publish=before_publish) as stream:
        stream.write(data)


def publish_json(dest, value, *, indent=None, create_parent=True):
    publish_bytes(dest, json_bytes(value, indent=indent), create_parent=create_parent)


def publish_directory(stage, dest):
    """Publish a private staging tree whose files were written with write()."""
    def fail(exc):
        raise exc

    for directory, _, _ in os.walk(stage, topdown=False, onerror=fail):
        sync_directory(directory)
    rename_exclusive(stage, dest)


def publish_file_map(dest, files, *, prefix=".stage-", conflict_message="Destination already exists"):
    """Stage a flat mapping of filename -> bytes and publish it exclusively as one directory."""
    dest = Path(dest)
    if dest.exists() or dest.is_symlink():
        raise ValueError(conflict_message)
    dest.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with TemporaryDirectory(dir=dest.parent, prefix=prefix) as tmp:
        stage = Path(tmp)
        for name, data in files.items():
            if Path(name).name != name or name in ("", ".", ".."):
                raise ValueError("Invalid artifact name")
            write(stage / name, data)
        if dest.exists() or dest.is_symlink():
            raise ValueError(conflict_message)
        try:
            publish_directory(stage, dest)
        except FileExistsError as exc:
            raise ValueError(conflict_message) from exc
