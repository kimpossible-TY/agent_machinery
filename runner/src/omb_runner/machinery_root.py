"""Paths shared by dispatch, systemd installation, and the VM idle fence."""
from pathlib import Path
import re


def normalize_remote_directory(value: str, *, min_parts: int = 3) -> Path | None:
    """Normalize lexically without consulting the host filesystem."""
    if not re.fullmatch(r"/[A-Za-z0-9_./-]+", value):
        return None
    root = Path("/" + value.lstrip("/"))
    if ".." in root.parts or len(root.parts) < min_parts:
        return None
    return root
