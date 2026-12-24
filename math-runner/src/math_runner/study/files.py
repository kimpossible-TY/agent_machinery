"""Bounded inputs for study reports and excerpts."""
import hashlib
import json
import os
import stat


def digest(data):
    if not isinstance(data, bytes):
        data = json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
    return hashlib.sha256(data).hexdigest()


def read(path, limit=8 << 20):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Use a regular file")
        data = stream.read(limit+1)
    if len(data) > limit:
        raise ValueError("Study file exceeds size limit")
    return data


def decode(raw):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("Duplicate key in study JSON")
        return obj

    def reject(_):
        raise ValueError("Nonfinite study number")

    try:
        return json.loads(raw, object_pairs_hook=unique, parse_constant=reject)
    except RecursionError as exc:
        raise ValueError("Study JSON too deeply nested") from exc
