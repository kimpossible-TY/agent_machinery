"""Bounded local subprocess calls."""
import subprocess

DEFAULT_STDOUT_LIMIT = 32 << 20


def run(
    cmd,
    data,
    message,
    *,
    timeout=25,
    limit=DEFAULT_STDOUT_LIMIT,
    stderr=subprocess.PIPE,
    require_nonempty=False,
):
    try:
        p = subprocess.run(cmd, input=data, stdout=subprocess.PIPE, stderr=stderr, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(message) from exc
    if p.returncode or (limit is not None and len(p.stdout) > limit) or (require_nonempty and not p.stdout):
        raise ValueError(message)
    return p.stdout
