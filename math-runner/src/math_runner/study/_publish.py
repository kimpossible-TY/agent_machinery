"""Shared atomic publication for immutable local study directories."""
from __future__ import annotations

from tempfile import TemporaryDirectory
from pathlib import Path

from .._publish import json_bytes, publish_directory, write
from .._storage import digest


def publish_new(src, dest, message):
    """Publish a staged directory only if the destination does not already exist."""
    try:
        publish_directory(src, dest)
    except FileExistsError as exc:
        raise ValueError(message) from exc


def publish_indexed(dest, reports, metadata, conflict):
    """Seal a report set with the hash of its index and publish it as one unit."""
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(dir=dest.parent, prefix=".indexed-") as tmp:
        stage = Path(tmp)
        hashes = {}
        for name, report in reports.items():
            raw = json_bytes(report)
            write(stage / name, raw)
            hashes[name] = digest(raw)
        index = {**metadata, "artifacts": hashes}
        fingerprint = digest(index)
        write(stage / "index.json", json_bytes({**index, "fingerprint": fingerprint}))
        publish_new(stage, dest, conflict)
    return fingerprint
