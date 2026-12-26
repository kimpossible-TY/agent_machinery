"""Shared process-group wait/termination policy for standalone packages.

Vendored unchanged to the standalone Math Runner package; a repository test
checks the copies match. Processes spawned with start_new_session=True lead
their own group, and a leader exiting does not imply descendants stopped.
"""
import os
import signal
import subprocess
import time


def wait_for_process_group(proc, deadline) -> bool:
    """Poll the leader, then probe the group, until the group is gone.

    Returns True when no group member remains before ``deadline``
    (monotonic seconds). Leader state is refreshed before every group probe
    so a reaped leader whose exit was only observed via poll() cannot keep
    a zombie group alive in this check.
    """
    while True:
        proc.poll()
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            proc.poll()
            return True
        except PermissionError:
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(remaining, 0.05))


def wait_group(proc, timeout):
    """Wait for the leader and all its writers within one deadline."""
    end = time.monotonic() + timeout
    code = proc.wait(timeout=timeout)
    if wait_for_process_group(proc, end):
        return code
    raise subprocess.TimeoutExpired(proc.args, timeout)


def terminate_process_group(proc, grace_sec=5) -> None:
    """TERM then KILL the whole group, waiting for group exit between steps."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            proc.poll()
            break
        except PermissionError:
            if proc.poll() is None:
                proc.kill()
            break
        if wait_for_process_group(proc, time.monotonic() + grace_sec):
            return
    try:
        proc.wait(timeout=grace_sec)
    except subprocess.TimeoutExpired:
        pass
