"""Local storage for personalization proposals, decisions and journals."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
from tempfile import TemporaryDirectory

from .._publish import publish_file, rename_exclusive, sync_directory, write
from ..study.files import decode, read

VALIDATION = Path(__file__).resolve().parents[3] / "validation"
MAX_JSON = 4 << 20


def read_regular(path, limit, *, dir_fd=None, unshared=False):
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
    with os.fdopen(os.open(path, flags, dir_fd=dir_fd), "rb") as stream:
        st = os.fstat(stream.fileno())
        if not stat.S_ISREG(st.st_mode) or (unshared and st.st_nlink != 1):
            raise ValueError("Use an unshared regular manuscript" if unshared else "Use a regular file")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Personalization file exceeds size limit")
    return data, st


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
    with publish_file(dest) as stream:
        stream.write(json_bytes(value))
