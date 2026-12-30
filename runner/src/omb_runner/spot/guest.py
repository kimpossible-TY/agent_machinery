"""Guest program shipped over SSH with its lock and process helpers."""
import fcntl
import hashlib
import io
import json
import os
import selectors
import signal
import subprocess
import sys
import tempfile
import time
import zipfile
from contextlib import contextmanager, nullcontext
from pathlib import Path

# The standalone SSH program concatenates private_lock.py before this module.
if __package__:
    from ..private_lock import idle_shutdown_admission

MAX_LOG_BYTES = 16 * 1024 * 1024
MAX_RESULT_HEADER_BYTES = 1024
MAX_RESULT_BYTES = MAX_LOG_BYTES + MAX_RESULT_HEADER_BYTES + 1
BATCH_READY = b"ready\n"


@contextmanager
def _slot(standard, open_lock_file):
    # Coordinate with the existing b-zone Runner and its idle shutdown timer.
    if not standard:
        yield
        return
    locks = Path.home() / "Developer/agent_machinery/runner/state/locks"
    if locks.is_symlink() or not locks.parent.is_dir() or locks.parent.is_symlink():
        raise ValueError("missing standard Runner state")
    with idle_shutdown_admission(locks.parent), _run_slot(locks, open_lock_file):
        yield


@contextmanager
def _run_slot(locks, open_lock_file):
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
        sys.stdout.buffer.write(_check(header, wait_group, terminate_group))


@contextmanager
def _batch_signals():
    """Defer shutdown during child creation and process-group cleanup."""
    interrupted = None
    interruptible = True

    def check_signal():
        if interrupted is not None:
            raise SystemExit(128 + interrupted)

    def stop(signum, _frame):
        nonlocal interrupted
        if interrupted is None:
            interrupted = signum
            if interruptible:
                check_signal()

    @contextmanager
    def wait_interruptibly():
        nonlocal interruptible
        try:
            interruptible = True
            check_signal()
            yield
        finally:
            interruptible = False

    @contextmanager
    def checking():
        nonlocal interruptible
        try:
            interruptible = False
            yield wait_interruptibly
        finally:
            interruptible = True
        check_signal()

    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGHUP)}
    try:
        for sig in previous:
            signal.signal(sig, stop)
        yield checking
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def execute_batch(wait_group, terminate_group, open_lock_file, snapshot_size, duration):
    """Hold the standard Runner slot from readiness through clean SSH EOF."""
    def io_timeout(*_args):
        raise TimeoutError("standard batch connection timed out")

    deadline = time.monotonic() + duration

    @contextmanager
    def bounded_io():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("standard batch connection timed out")
        signal.setitimer(signal.ITIMER_REAL, remaining)
        try:
            yield
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)

    signal.signal(signal.SIGALRM, io_timeout)
    source, output = sys.stdin.buffer, sys.stdout.buffer
    with _batch_signals() as checking, _slot(True, open_lock_file):
        with bounded_io():
            output.write(BATCH_READY)
            output.flush()
        while True:
            with bounded_io():
                raw = source.readline(65536)
                if not raw:
                    return
                if not raw.endswith(b"\n"):
                    raise ValueError("incomplete standard batch request")
                header = json.loads(raw)
                data = source.read(snapshot_size)
            with checking() as wait_interruptibly:
                result = _check(header, wait_group, terminate_group, data=data,
                                wait_interruptibly=wait_interruptibly)
            del data
            with bounded_io():
                output.write(len(result).to_bytes(4, "big"))
                output.write(result)
                output.flush()
            del result


def _check(header, wait_group, terminate_group, *, data=None, wait_interruptibly=nullcontext):
    standard_batch = data is not None
    if data is None:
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
                if standard_batch:
                    # The host waits for our result before writing the next frame.
                    selector.register(sys.stdin.buffer, selectors.EVENT_READ)
                with wait_interruptibly():
                    stdout_open = True
                    while True:
                        if not stdout_open and proc.poll() is not None:
                            try:
                                os.killpg(proc.pid, 0)
                            except ProcessLookupError:
                                code = proc.returncode
                                break
                            except PermissionError:
                                pass
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise subprocess.TimeoutExpired(proc.args, timeout)
                        wait = remaining if stdout_open else min(remaining, 0.05)
                        events = selector.select(wait)
                        if not events:
                            if stdout_open:
                                raise subprocess.TimeoutExpired(proc.args, timeout)
                            continue
                        if any(key.fd != fd for key, _ in events):
                            raise EOFError("standard batch connection closed during check")
                        chunk = os.read(fd, min(65536, MAX_LOG_BYTES + 1 - len(buf)))
                        if not chunk:
                            if not standard_batch:
                                code = wait_group(proc, max(0.0, deadline - time.monotonic()))
                                break
                            selector.unregister(fd)
                            stdout_open = False
                            continue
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
    return json.dumps(result).encode() + b"\n" + output
