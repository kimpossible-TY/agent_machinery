"""Local storage for personalization proposals, decisions and journals."""
from __future__ import annotations

import ctypes
import errno
import json
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory

from ..study.files import decode, read

VALIDATION = Path(__file__).resolve().parents[3] / "validation"
MAX_JSON = 4 << 20


def state_path(path):
    """Accept a direct child of a checkout validation state's real directory."""
    path = Path(path).absolute()
    state, experiment = path.parent, path.parent.parent
    if (state.name != "state" or experiment.parent.resolve() != VALIDATION
            or any(part.name in ("", ".", "..") or not re.fullmatch(r"[\w.-]+", part.name)
                   for part in (path, experiment))
            or any(part.is_symlink() for part in (path, state, experiment))):
        raise ValueError("Keep personalization inputs and outputs under "
                         "this checkout's validation/<experiment>/state/<name>")
    return path


def sibling(root, name):
    if not isinstance(name, str) or Path(name).name != name or name in ("", ".", ".."):
        raise ValueError("Invalid personalization artifact name")
    return state_path(root.parent / name)


def pin(root, path):
    path = state_path(path)
    if path.parent.resolve() != root.parent.resolve():
        raise ValueError("Keep the proposal, review and decision in the same state directory")
    return path.name


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                       separators=(",", ":")) + "\n").encode()


def load_json(path, limit=MAX_JSON):
    try:
        raw = read(path, limit)
    except ValueError as exc:
        raise ValueError("Personalization JSON must be a regular file within its size limit") from exc
    try:
        return decode(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid personalization JSON in {path.name}") from exc


def sync_directory(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write(path, data, mode=0o600):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600), "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fchmod(fh.fileno(), mode)
        os.fsync(fh.fileno())


def rename_exclusive(src, dest):
    """Move the inode atomically, failing if dest is occupied."""
    libc = ctypes.CDLL(None, use_errno=True)
    paths = os.fsencode(src), os.fsencode(dest)
    if sys.platform == "darwin":
        result = libc.renamex_np(*paths, 4)  # RENAME_EXCL
    elif sys.platform == "linux" and hasattr(libc, "renameat2"):
        result = libc.renameat2(-100, paths[0], -100, paths[1], 1)  # AT_FDCWD, RENAME_NOREPLACE
    else:
        raise OSError(errno.ENOTSUP, "Exclusive rename is unavailable")
    if result:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(dest))
    sync_directory(dest.parent)
    if src.parent != dest.parent:
        sync_directory(src.parent)


def publish(dest, files):
    dest = state_path(dest)
    if dest.exists():
        raise ValueError("Choose an unused personalization artifact directory")
    dest.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with TemporaryDirectory(dir=dest.parent, prefix=".personalize-") as tmp:
        stage = Path(tmp)
        for name, data in files.items():
            if Path(name).name != name or name in ("", ".", ".."):
                raise ValueError("Invalid personalization artifact name")
            write(stage / name, data)
        sync_directory(stage)
        rename_exclusive(stage, dest)


def publish_json(dest, value):
    dest = state_path(dest)
    with TemporaryDirectory(dir=dest.parent, prefix=".personalize-") as tmp:
        stage = Path(tmp) / "artifact"
        write(stage, json_bytes(value))
        rename_exclusive(stage, dest)
