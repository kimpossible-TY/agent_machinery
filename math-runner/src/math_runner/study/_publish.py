"""Shared atomic publication for immutable local study directories."""
from __future__ import annotations

import ctypes
import errno
import os
import sys


def _rename_exclusive(src, dest):
    libc = ctypes.CDLL(None, use_errno=True)
    paths = os.fsencode(src), os.fsencode(dest)
    if sys.platform == "darwin":
        result = libc.renamex_np(*paths, 4)  # RENAME_EXCL
    elif sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        result = libc.renameat2(-100, paths[0], -100, paths[1], 1)  # RENAME_NOREPLACE
    else:
        raise OSError(errno.ENOTSUP, "Exclusive directory publication is unavailable")
    if result:
        code = ctypes.get_errno()
        if code == errno.EEXIST:
            raise FileExistsError(code, os.strerror(code), str(dest))
        raise OSError(code, os.strerror(code), str(dest))


def publish_new(src, dest, message):
    """Publish a staged directory only if the destination does not already exist."""
    try:
        _rename_exclusive(src, dest)
    except FileExistsError as exc:
        raise ValueError(message) from exc
