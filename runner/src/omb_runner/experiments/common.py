"""Canonical JSON digest for experiment tools."""

import hashlib
import json
from decimal import Decimal

from .registry import _exact_int


def normalize(value):
    """Prepare JSON numbers for schema checks without rounding fractional values."""
    if isinstance(value, dict):
        return {key: normalize(item) for key, item in value.items()}
    if isinstance(value, list):
        return [normalize(item) for item in value]
    if type(value) is float:
        value = Decimal(str(value))
    exact = _exact_int(value)
    return exact if exact is not None else value


def _decimal_json(value):
    if not value.is_finite():
        raise ValueError("invalid JSON number")
    exact = _exact_int(value)
    if exact is not None:
        return str(exact)

    # Strip fractional padding without using Decimal's precision-limited normalize().
    # Keep exponent form for tiny values so the encoding stays bounded by the input.
    significand, separator, exponent = str(value).partition("E")
    if "." in significand:
        significand = significand.rstrip("0").rstrip(".")
    return significand + separator.lower() + exponent


def _canonical_json(value):
    if isinstance(value, dict):
        fields = (f"{_canonical_json(key)}:{_canonical_json(value[key])}" for key in sorted(value))
        return "{" + ",".join(fields) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(map(_canonical_json, value)) + "]"
    if type(value) is float:
        value = Decimal(str(value))
    if type(value) is Decimal:
        return _decimal_json(value)
    return json.dumps(value, ensure_ascii=True, allow_nan=False)


def digest(value):
    """Hash sorted, compact ASCII JSON with exact finite numbers."""
    return hashlib.sha256(_canonical_json(value).encode("ascii")).hexdigest()
