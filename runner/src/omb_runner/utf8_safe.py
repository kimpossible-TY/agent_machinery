"""Low-level UTF-8 surrogate sanitization and byte-bounded text helpers."""
from __future__ import annotations


def sanitize_utf8_text(text: str) -> str:
    """Replace lone UTF-16 surrogates so UTF-8 encoding and SQLite writes never raise UnicodeEncodeError."""
    return text.encode("utf-8", errors="replace").decode("utf-8")


def sanitize_utf8_value(value):
    """Recursively replace lone UTF-16 surrogates in strings, dicts, lists, and tuples."""
    if isinstance(value, str):
        return sanitize_utf8_text(value)
    if isinstance(value, list):
        return [sanitize_utf8_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(sanitize_utf8_value(item) for item in value)
    if isinstance(value, dict):
        return {
            (sanitize_utf8_text(k) if isinstance(k, str) else k): sanitize_utf8_value(v)
            for k, v in value.items()
        }
    return value


def utf8_bytes(text: str) -> bytes:
    """Encode text to UTF-8 safely, replacing lone UTF-16 surrogates."""
    return text.encode("utf-8", errors="replace")


def truncate_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    """Truncate text to at most max_bytes UTF-8 bytes without splitting multi-byte sequences."""
    encoded = utf8_bytes(text)
    if len(encoded) <= max_bytes:
        return encoded.decode("utf-8"), False
    return encoded[:max_bytes].decode("utf-8", errors="ignore"), True
