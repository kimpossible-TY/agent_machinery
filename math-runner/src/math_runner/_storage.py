"""Bounded local inputs and validation storage paths."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from ._publish import open_directory

VALIDATION = Path(__file__).resolve().parents[2] / "validation"


def digest(data):
    if not isinstance(data, bytes):
        data = json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
    return hashlib.sha256(data).hexdigest()


def read_regular(path, limit, *, dir_fd=None, unshared=False):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=dir_fd)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or (unshared and info.st_nlink != 1):
            raise ValueError("Use an unshared regular manuscript" if unshared else "Use a regular file")
        data = stream.read(limit+1)
    if len(data) > limit:
        raise ValueError("Study file exceeds size limit")
    return data, info


def read(path, limit=8 << 20):
    return read_regular(path, limit)[0]


def decode(raw):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("Duplicate key in study JSON")
        return obj

    def reject(_):
        raise ValueError("Nonfinite study number")

    try:
        return json.loads(raw, object_pairs_hook=unique, parse_constant=reject)
    except RecursionError as exc:
        raise ValueError("Study JSON too deeply nested") from exc


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def local_file(root, relative, limit=1 << 20):
    path = Path(relative)
    if path.is_absolute() or not path.parts or ".." in path.parts:
        raise ValueError("Expected a project-relative path")
    with open_directory(Path(root).absolute() / path.parent, canonical=True) as directory:
        return read_regular(path.name, limit, dir_fd=directory)[0]


def state_path(path, validation=None):
    """Accept only a direct child of a real validation state directory."""
    validation = VALIDATION if validation is None else validation
    path = Path(path).absolute()
    state, experiment = path.parent, path.parent.parent
    if (state.name != "state" or experiment.parent.resolve() != validation
            or any(part.name in (".", "..") or not re.fullmatch(r"[\w.-]+", part.name)
                   for part in (path, experiment))
            or any(part.is_symlink() for part in (path, state, experiment))):
        raise ValueError("Keep inputs and outputs under this checkout's validation/<experiment>/state/<name>")
    return validation / experiment.name / "state" / path.name


def sibling(root, name, validation=None):
    if not isinstance(name, str) or Path(name).name != name or name in ("", ".", ".."):
        raise ValueError("Invalid artifact name")
    return state_path(root.parent / name, validation)


def pin(root, path, validation=None):
    path = state_path(path, validation)
    if path.parent != root.parent.resolve():
        raise ValueError("Keep related artifacts in the same state directory")
    return path.name
