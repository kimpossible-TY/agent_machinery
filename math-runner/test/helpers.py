"""Shared test workspace helpers keeping all transient files strictly inside `math-runner/test/`."""
from __future__ import annotations

import errno
import os
from pathlib import Path
import sys
import uuid

TEST_ROOT = Path(__file__).resolve().parent
FIXTURES_DIR = TEST_ROOT / "fixtures"
SCRATCH_ROOT = TEST_ROOT / ".tmp"


def write_executable(path: Path, content: str) -> Path:
    """Run Python fixtures with the interpreter that launched this suite."""
    path.parent.mkdir(parents=True, exist_ok=True)
    header, _, body = content.partition("\n")
    if header == "#!/usr/bin/env python3":
        content = f"#!{sys.executable} -B\n{body}"
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | 0o111)
    return path


def make_case_dir(prefix: str = "case") -> Path:
    SCRATCH_ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    d = SCRATCH_ROOT / f"{prefix}-{uuid.uuid4().hex[:8]}"
    d.mkdir(parents=True, exist_ok=False, mode=0o700)
    return d


def cleanup_tree_with_unlink(target: Path) -> None:
    """Recursively delete a directory inside `TEST_ROOT` using only `Path.unlink()` and `Path.rmdir()`."""
    resolved_root = TEST_ROOT.resolve()
    resolved_target = target.resolve() if not target.is_symlink() else (target.parent.resolve() / target.name)
    if resolved_target == resolved_root or resolved_root not in resolved_target.parents:
        raise RuntimeError(f"Refusing to clean path outside test directory: {target}")
    if not target.exists() and not target.is_symlink():
        return
    if target.is_symlink() or target.is_file():
        target.unlink()
        return
    for dirpath, dirnames, filenames in os.walk(target, topdown=False, followlinks=False):
        cur = Path(dirpath)
        for fname in filenames:
            fp = cur / fname
            if fp.exists() or fp.is_symlink():
                fp.unlink()
        for dname in dirnames:
            dp = cur / dname
            if dp.is_symlink():
                dp.unlink()
            elif dp.is_dir():
                dp.rmdir()
    if target.is_dir():
        target.rmdir()
    # Another process can create its case or remove the root at any time.
    try:
        SCRATCH_ROOT.rmdir()
    except OSError as exc:
        if exc.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
            raise
