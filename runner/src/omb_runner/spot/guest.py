"""One-shot guest program shipped over SSH with its lock and process helpers."""
import fcntl
import hashlib
import io
import json
import os
import selectors
import subprocess
import sys
import tempfile
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path

MAX_LOG_BYTES = 16 * 1024 * 1024


@contextmanager
def _slot(standard, open_lock_file):
    # Coordinate with the existing b-zone Runner and its idle shutdown timer.
    if not standard:
        yield
        return
    locks = Path.home() / "Developer/agent_machinery/runner/state/locks"
    if locks.is_symlink() or not locks.parent.is_dir() or locks.parent.is_symlink():
        raise ValueError("missing standard Runner state")
    locks.mkdir(mode=0o700, exist_ok=True)
    try:
        fd = open_lock_file(locks / "run-slot-0.lock")
    except OSError as exc:
        raise ValueError("unsafe standard Runner lock") from exc
    try:
        deadline = time.monotonic() + 45
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.25)
        yield
    finally:
        os.close(fd)


def execute(wait_group, terminate_group, open_lock_file):
    header = json.loads(sys.stdin.buffer.readline(65536))
    with _slot(header["standard"], open_lock_file):
        _check(header, wait_group, terminate_group)


def _check(header, wait_group, terminate_group):
    data = sys.stdin.buffer.read()
    if hashlib.sha256(data).hexdigest() != header["snapshot"]:
        raise ValueError("incomplete checkout")
    with tempfile.TemporaryDirectory(prefix="omb-check-") as scratch:
        root = Path(scratch).resolve() / "repo"
        home = root.parent / "home"
        home.mkdir(mode=0o700)
        root.mkdir(mode=0o700)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for entry in archive.infolist():
                path = root / entry.filename
                if not path.resolve().is_relative_to(root):
                    raise ValueError("invalid path")
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as dst:
                    dst.write(archive.read(entry))
                path.chmod((entry.external_attr >> 16) & 0o755)

        buf = bytearray()
        with selectors.DefaultSelector() as selector, subprocess.Popen(
            ["/bin/bash", "--noprofile", "--norc", "-c", header["command"]],
            cwd=root, start_new_session=True, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            env={"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
                 "HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1",
                 "NO_COLOR": "1", **header["env"]},
        ) as proc:
            timed_out = False
            timeout = header["timeout"]
            deadline = time.monotonic() + timeout
            try:
                fd = proc.stdout.fileno()
                selector.register(fd, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise subprocess.TimeoutExpired(proc.args, timeout)
                    chunk = os.read(fd, min(65536, MAX_LOG_BYTES + 1 - len(buf)))
                    if not chunk:
                        code = wait_group(proc, max(0.0, deadline - time.monotonic()))
                        break
                    buf.extend(chunk)
                    if len(buf) > MAX_LOG_BYTES:
                        raise ValueError("oversized check log")
            except subprocess.TimeoutExpired:
                terminate_group(proc)
                code, timed_out = -1, True
            except BaseException:
                terminate_group(proc)
                raise
        output = bytes(buf)
    result = {"id": header["id"], "snapshot": header["snapshot"], "code": code,
              "timeout": timed_out, "log_sha256": hashlib.sha256(output).hexdigest()}
    sys.stdout.buffer.write(json.dumps(result).encode() + b"\n" + output)
