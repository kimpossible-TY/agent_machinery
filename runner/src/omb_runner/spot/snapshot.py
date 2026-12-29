"""Stage only Git-tracked regular files, matching the exact candidate bytes and mode."""
from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path
import re
import stat
import subprocess
import zipfile

from ..repo_profile import clean_git_env
from .policy import Unavailable

MAX_BYTES = 128 * 1024 * 1024


def package(repo: str, revision: str) -> bytes:
    def git(*args):
        return subprocess.check_output(
            ["git", "--no-replace-objects", "-C", repo, *args],
            env=clean_git_env(), timeout=30, stderr=subprocess.PIPE,
        )

    if (not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision)
            or git("rev-parse", "HEAD").strip().decode() != revision
            or git("status", "--porcelain=v1", "--untracked-files=all")):
        raise Unavailable("Spot checks require a clean, committed candidate")

    entries = git("ls-tree", "-rz", revision).split(b"\0")[:-1]
    if not entries or len(entries) > 100_000:
        raise Unavailable("unsupported checkout size")
    root = Path(repo).resolve()
    stream = io.BytesIO()
    total = 0
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as z:
        for entry in entries:
            meta, name = entry.split(b"\t", 1)
            mode, kind, oid = meta.split()
            if kind != b"blob" or mode not in (b"100644", b"100755"):
                raise Unavailable("links and submodules are not supported on Spot")
            rel = name.decode("utf-8")
            path = root / rel
            if path.resolve() != path or not path.is_relative_to(root) or ".git" in Path(rel).parts:
                raise Unavailable("unsupported checkout path")
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as f:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or bool(info.st_mode & 0o100) != (mode == b"100755"):
                    raise Unavailable("tracked file mode mismatch")
                total += info.st_size
                if total > MAX_BYTES:
                    raise Unavailable("Spot checkout exceeds 128 MiB")
                data = f.read(info.st_size + 1)
            obj = hashlib.new("sha1" if len(oid) == 40 else "sha256", usedforsecurity=False)
            obj.update(f"blob {len(data)}\0".encode())
            obj.update(data)
            if obj.hexdigest().encode() != oid:
                raise Unavailable("tracked bytes do not match the candidate")
            item = zipfile.ZipInfo(rel)
            item.external_attr = int(mode, 8) << 16
            z.writestr(item, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=1)
    return stream.getvalue()
