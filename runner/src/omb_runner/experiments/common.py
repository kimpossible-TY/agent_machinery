"""Shared canonical JSON digest and bounded report loading for experiment tools."""

import hashlib
import json
import math
from pathlib import Path

from .registry import _finite, _read_json


def digest(value):
    """Hash canonical JSON with sorted keys, compact separators, ASCII escapes and no NaN/Inf."""
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def _finite_float(value):
    """Validate a JSON float against the registry range bound and preserve it as a finite float."""
    number = float(_finite(value))
    if not math.isfinite(number):
        raise ValueError("invalid JSON number")
    return number


def read_report_json(path: Path):
    """Read an explicit, bounded regular JSON report file, preserving finite floats."""
    return _read_json(path, _finite_float)
