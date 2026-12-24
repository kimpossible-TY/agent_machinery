"""Bounded local subprocess calls."""
import subprocess


def run(cmd, data, message):
    try:
        p = subprocess.run(cmd, input=data, capture_output=True, timeout=25, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(message) from exc
    if p.returncode:
        raise ValueError(message)
    return p.stdout
