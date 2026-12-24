"""Shared atomic publication for immutable local study directories."""
from __future__ import annotations

from .._publish import rename_exclusive as _rename_exclusive


def publish_new(src, dest, message):
    """Publish a staged directory only if the destination does not already exist."""
    try:
        _rename_exclusive(src, dest)
    except FileExistsError as exc:
        raise ValueError(message) from exc
