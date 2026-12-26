"""Shared atomic publication for immutable local study directories."""
from __future__ import annotations

from tempfile import TemporaryDirectory
from pathlib import Path

from .._publish import json_bytes, publish_directory, write
from .._storage import decode, digest, local_file, require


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


def restore_indexed(
    folder,
    *,
    expected_format,
    expected_files,
    expected_fingerprint,
    expected_protocol=None,
    expected_corpus=None,
    protocol_check=None,
    mismatch_message="Frozen study run mismatch",
    artifact_message="Frozen evidence changed at ",
    only=None,
):
    """Load and verify an immutable indexed study directory and its SHA-256 artifacts."""
    index = decode(local_file(folder, "index.json"))
    ok = (
        index.get("format") == expected_format
        and set(index.get("artifacts") or ()) == set(expected_files)
        and expected_fingerprint == index.get("fingerprint")
        == digest({k: v for k, v in index.items() if k != "fingerprint"})
    )
    if expected_corpus is not None:
        ok = ok and index.get("corpus") == expected_corpus
    if expected_protocol is not None:
        ok = ok and index.get("protocol") == expected_protocol
    if protocol_check is not None:
        ok = ok and bool(protocol_check(index))
    require(ok, mismatch_message)
    content = {}
    for name, sha in index["artifacts"].items():
        raw = local_file(folder, name, 128 << 20)
        require(digest(raw) == sha, artifact_message + name)
        if only is None or name in only:
            content[name] = decode(raw)
    return index, content
