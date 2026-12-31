"""Local storage for personalization proposals, decisions and journals."""
from __future__ import annotations

from .. import _storage as local
from .._publish import (
    json_bytes,
    publish_bytes,
    publish_directory,
    publish_file_map,
    publish_json as _publish_json,
    rename_exclusive,
    sync_directory,
    write,
)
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
    publish_file_map(
        state_path(dest),
        files,
        prefix=".personalize-",
        conflict_message="Choose an unused personalization artifact directory",
    )


def publish_json(dest, value):
    _publish_json(state_path(dest), value)
