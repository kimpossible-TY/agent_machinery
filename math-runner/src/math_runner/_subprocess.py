"""Bounded local subprocess calls with incremental stdout/stderr caps."""
import os
import selectors
import subprocess
from time import monotonic

DEFAULT_STDOUT_LIMIT = 32 << 20
DEFAULT_STDERR_LIMIT = 1 << 20
_CHUNK_SIZE = 65536


def _kill_and_reap(proc):
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.SubprocessError:
        pass


def run(
    cmd,
    data,
    message,
    *,
    timeout=25,
    limit=DEFAULT_STDOUT_LIMIT,
    stderr=subprocess.PIPE,
    stderr_limit=DEFAULT_STDERR_LIMIT,
    require_nonempty=False,
):
    use_stdin = data is not None
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE if use_stdin else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=stderr,
        )
    except OSError as exc:
        raise ValueError(message) from exc

    deadline = monotonic() + timeout
    out_buf = bytearray()
    err_size = 0
    selector = selectors.DefaultSelector()
    in_view = memoryview(data) if use_stdin else memoryview(b"")
    in_offset = 0

    try:
        if proc.stdin is not None:
            if not len(in_view):
                proc.stdin.close()
                proc.stdin = None
            else:
                os.set_blocking(proc.stdin.fileno(), False)
                selector.register(proc.stdin, selectors.EVENT_WRITE, "stdin")

        assert proc.stdout is not None
        os.set_blocking(proc.stdout.fileno(), False)
        selector.register(proc.stdout, selectors.EVENT_READ, "stdout")

        if proc.stderr is not None:
            os.set_blocking(proc.stderr.fileno(), False)
            selector.register(proc.stderr, selectors.EVENT_READ, "stderr")

        while selector.get_map():
            remaining = deadline - monotonic()
            if remaining <= 0:
                _kill_and_reap(proc)
                raise ValueError(message)
            events = selector.select(timeout=remaining)
            if not events:
                _kill_and_reap(proc)
                raise ValueError(message)
            for key, _ in events:
                kind = key.data
                stream = key.fileobj
                if kind == "stdin":
                    try:
                        written = os.write(stream.fileno(), in_view[in_offset : in_offset + _CHUNK_SIZE])
                    except BlockingIOError:
                        continue
                    except (BrokenPipeError, OSError):
                        selector.unregister(stream)
                        stream.close()
                        proc.stdin = None
                        continue
                    in_offset += written
                    if in_offset >= len(in_view):
                        selector.unregister(stream)
                        stream.close()
                        proc.stdin = None
                else:
                    try:
                        chunk = os.read(stream.fileno(), _CHUNK_SIZE)
                    except BlockingIOError:
                        continue
                    except OSError:
                        chunk = b""
                    if not chunk:
                        selector.unregister(stream)
                        stream.close()
                        if kind == "stdout":
                            proc.stdout = None
                        else:
                            proc.stderr = None
                        continue
                    if kind == "stdout":
                        if limit is not None and len(out_buf) + len(chunk) > limit:
                            _kill_and_reap(proc)
                            raise ValueError(message)
                        out_buf.extend(chunk)
                    else:
                        err_size += len(chunk)
                        if stderr_limit is not None and err_size > stderr_limit:
                            _kill_and_reap(proc)
                            raise ValueError(message)

        remaining = deadline - monotonic()
        if remaining <= 0:
            _kill_and_reap(proc)
            raise ValueError(message)
        try:
            proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired as exc:
            _kill_and_reap(proc)
            raise ValueError(message) from exc
    finally:
        selector.close()
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        if proc.poll() is None:
            _kill_and_reap(proc)

    if proc.returncode or (require_nonempty and not out_buf):
        raise ValueError(message)
    return bytes(out_buf)
