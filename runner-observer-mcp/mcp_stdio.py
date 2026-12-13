"""Strict newline-delimited MCP request decoding. Shared with the standalone RevMux build."""
import json


def reject_constant(_):
    raise ValueError("Non-JSON number")


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate object key")
        result[key] = value
    return result


def decode_json(raw):
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object,
                       parse_constant=reject_constant)
    def check(item):
        if isinstance(item, str):
            item.encode("utf-8")  # Reject unpaired escaped surrogates.
        elif isinstance(item, float) and abs(item) == float("inf"):
            raise ValueError("Non-finite JSON number")
        elif isinstance(item, dict):
            for key, child in item.items():
                check(key)
                check(child)
        elif isinstance(item, list):
            for child in item:
                check(child)
    check(value)
    return value


def request_frames(reader, max_bytes):
    """Yield (request, None) or (None, JSON-RPC error code) per input frame."""
    while True:
        raw = reader.readline(max_bytes + 1)
        if not raw:
            return
        if len(raw) > max_bytes:
            while raw and not raw.endswith(b"\n"):
                raw = reader.readline(max_bytes + 1)
            yield None, -32600
            continue
        try:
            if not raw.endswith(b"\n"):
                raise ValueError("Missing delimiter")
            request = decode_json(raw)
        except (ValueError, UnicodeError, RecursionError):
            yield None, -32700
        else:
            yield request, None
