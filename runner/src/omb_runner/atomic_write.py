"""Atomic, private (0600, fsynced) JSON/bytes writes for Runner state files."""
import json
import os
from pathlib import Path
import tempfile

from .utf8_safe import sanitize_utf8_value


def json_text(value, *, indent=None) -> str:
    """JSON text under the single utf8_safe surrogate policy (replacement)."""
    return json.dumps(sanitize_utf8_value(value), indent=indent, ensure_ascii=False)


def write_json_atomic(path: Path, payload: dict) -> None:
    write_bytes_atomic(path, (json_text(payload, indent=2) + "\n").encode("utf-8"))


def write_bytes_atomic(path: Path, encoded: bytes) -> None:
    if path.is_symlink():
        raise ValueError("refusing_symlink_target")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        try:
            handle = os.fdopen(tmp_fd, "wb")
        except BaseException:
            try:
                os.close(tmp_fd)
            except OSError:
                pass
            raise
        tmp_fd = -1
        with handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        if tmp_fd >= 0:
            try:
                os.close(tmp_fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
