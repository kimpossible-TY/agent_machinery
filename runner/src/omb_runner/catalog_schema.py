"""Atomic state writes and SQLite sidecar paths for Runner snapshots."""
import json
import os
from pathlib import Path
import tempfile


class InvalidInput(ValueError):
    pass


def json_text(value, *, indent=None) -> str:
    """JSON text that safely round-trips surrogateescape code points.

    Valid text keeps the historical ensure_ascii=False form. Values
    carrying surrogateescape code points (non-UTF-8 paths) fall back to
    ASCII \\uXXXX escaping, which json.loads restores exactly and which
    is legal UTF-8 for strict readers and SQLite TEXT columns.
    """
    text = json.dumps(value, indent=indent, ensure_ascii=False)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        text = json.dumps(value, indent=indent, ensure_ascii=True)
    return text


def write_json_atomic(path: Path, payload: dict) -> None:
    write_bytes_atomic(path, (json_text(payload, indent=2) + "\n").encode("utf-8"))


def write_bytes_atomic(path: Path, encoded: bytes) -> None:
    if path.is_symlink():
        raise InvalidInput("refusing_symlink_target")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        with os.fdopen(tmp_fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


SQLITE_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


def sqlite_family(path):
    """A path plus its SQLite WAL/SHM/journal sidecars (no lock sibling)."""
    path = Path(path)
    return [path, *(Path(str(path) + suffix) for suffix in SQLITE_SIDECAR_SUFFIXES)]
