"""Local storage for personalization proposals, decisions and journals."""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

from .. import _storage as local
from .._publish import json_bytes, publish_bytes, publish_directory, rename_exclusive, sync_directory, write
from .._storage import decode, read_regular

VALIDATION = local.VALIDATION
MAX_JSON = 4 << 20


def state_path(path):
    return local.state_path(path, VALIDATION)


def sibling(root, name):
    return local.sibling(root, name, VALIDATION)


def pin(root, path):
    return local.pin(root, path, VALIDATION)


def load_json(path, limit=MAX_JSON):
    try:
        raw = local.local_file(path.parent, path.name, limit)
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
        publish_directory(stage, dest)


def publish_json(dest, value):
    dest = state_path(dest)
    publish_bytes(dest, json_bytes(value))
