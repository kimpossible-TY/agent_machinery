"""Independent, fixed Git-to-Docker marker. No candidate bytes or commands are executed."""
from __future__ import annotations

from hashlib import sha256
import os
import subprocess
import tempfile
import uuid

from . import pr_ownership

RUNTIME = "python@sha256:44a0a52367a650db49c0a09d2ecf3abf3940061538a3ec6ae456ba251bd3b149"
SCRIPT = "runner/check.py"
_SOURCE = b'print("source-reached-204813")\nraise SystemExit(23)\n'
_FIXED = ("--rm", "--pull", "never", "--network", "none", "--cap-drop", "ALL",
          "--security-opt", "no-new-privileges", "--read-only")
# These expectations are independent of the operator parser and of the PR preview.
_VARIANTS = (
    ("absent", (), (), False),
    ("short", ("-i",), (), True),
    ("long", ("--interactive",), (), True),
    ("label", ("--label", "probe=-i"), (), False),
    ("argument", (), ("-i",), False),
)


def variants():
    for name, flags, args, reaches_python in _VARIANTS:
        yield name, ("docker", "run", *_FIXED, *flags, RUNTIME, "python3", "-I", "-B", "-", *args), reaches_python


def _git_source():
    # No hooks from the working repository, global configuration or Git templates.
    with tempfile.TemporaryDirectory(prefix="omb-stdin-") as tmp:
        env = dict(PATH=os.environ.get("PATH", os.defpath), HOME=tmp, GIT_CONFIG_NOSYSTEM="1",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1")

        def git(*args, data=b""):
            return subprocess.run(["git", "--no-replace-objects", *args], input=data, cwd=tmp, env=env,
                                  capture_output=True, check=True, timeout=15).stdout

        git("init", "-q", "--bare", "--template=")
        oid = git("hash-object", "-w", "--stdin", data=_SOURCE).strip()
        sub = git("mktree", data=b"100644 blob "+oid+b"\tcheck.py\n").strip()
        tree = git("mktree", data=b"040000 tree "+sub+b"\trunner\n").strip()
        source = git("cat-file", "blob", tree.decode("ascii")+":"+SCRIPT)
        if source != _SOURCE:
            raise ValueError("unexpected Git input to marker")
        return source


def _invoke(argv, source):
    tag = "omb-stdin-" + uuid.uuid4().hex
    cmd = [*argv[:2], "--name", tag, *argv[2:]]
    owner = pr_ownership.current(required=False)
    if owner is not None:
        cmd = owner.command(cmd, step="comparison_stdin")
    try:
        result = subprocess.run(cmd, input=source, capture_output=True, start_new_session=True, timeout=45)
    except subprocess.TimeoutExpired:
        subprocess.run(["docker", "rm", "-f", tag], capture_output=True, check=False, timeout=15)
        raise
    if owner is not None:
        owner.require_drained()
    if result.stderr:
        raise ValueError("unexpected diagnostic output from Docker")
    return result.returncode, result.stdout


def _row(name, argv, code, output):
    return dict(case=name, command_sha256=sha256(" ".join(argv).encode()).hexdigest(),
                source_sha256=sha256(_SOURCE).hexdigest(), exit_code=code, stdout=output.decode("ascii"))


def expected():
    return [_row(name, argv, 23 if ok else 0, b"source-reached-204813\n" if ok else b"")
            for name, argv, ok in variants()]


def measure():
    source = _git_source()
    observations = [_row(name, argv, *_invoke(argv, source)) for name, argv, _ in variants()]
    if observations != expected():
        raise ValueError("Docker input transport did not match the fixed marker")
    return observations
