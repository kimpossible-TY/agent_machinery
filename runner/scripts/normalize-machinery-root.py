#!/usr/bin/env python3
"""Validate/normalize the VM machinery root using the Runner's single contract."""
from __future__ import annotations

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from omb_runner.machinery_root import normalize_remote_directory


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        return 2
    root = normalize_remote_directory(args[0])
    if root is None:
        return 2
    print(root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
