"""Lifetime of process groups launched for a particular PR generation.

The small leader is the *live* owner of its own POSIX group.  Only this
leader signals the group. Stored identifiers are for negative liveness
probes, never authority to signal another process. An unknown result always
blocks handoff. The child waits on a private pipe until registration commits.
This file is also an isolated (-I) launcher. Keep imports stdlib-only.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import sqlite3
import subprocess
import sys
import time
import uuid

_FILE = str(Path(__file__).resolve())
INTERVAL = 0.2
GRACE = 3.0
_SCHEMA = """CREATE TABLE IF NOT EXISTS execution_groups (
    scope TEXT NOT NULL, generation INTEGER NOT NULL, unit TEXT PRIMARY KEY,
    step TEXT NOT NULL, pgid INTEGER NOT NULL, parent INTEGER NOT NULL,
    started REAL NOT NULL, phase TEXT NOT NULL)"""


def initialize(db):
    db.execute(_SCHEMA)
    db.execute("""CREATE TABLE IF NOT EXISTS execution_remote (
        scope TEXT PRIMARY KEY, generation INTEGER NOT NULL, unit TEXT UNIQUE NOT NULL,
        host TEXT NOT NULL, job TEXT NOT NULL, started REAL NOT NULL)""")


def _event(db, row, name, info):
    db.execute("INSERT INTO history(scope,generation,at,event,run_id,detail) VALUES(?,?,?,?,?,?)",
               (row["scope"], row["generation"], time.time(), name, row["run_id"],
                json.dumps(info, ensure_ascii=True, separators=(",", ":"))))


def absent(group):
    """ESRCH is positive evidence. EPERM and recycled group IDs are not."""
    if type(group) is not int or group <= 1:
        return False
    try:
        os.killpg(group, 0)
    except OSError as exc:
        return exc.errno == errno.ESRCH
    return False


def collect(db, row):
    """Retire confirmed exits atomically with the event, including after a crash."""
    if row is None:
        return []
    live = []
    for rec in db.execute("SELECT * FROM execution_groups WHERE scope=? ORDER BY started",
                          (row["scope"],)).fetchall():
        entry = dict(rec)
        if absent(rec["pgid"]):
            db.execute("DELETE FROM execution_groups WHERE unit=?", (rec["unit"],))
            _event(db, row, "group_exited", entry)
        else:
            live.append(entry)
    remote = db.execute("SELECT * FROM execution_remote WHERE scope=?", (row["scope"],)).fetchone()
    if remote:
        live.append(dict(remote, step="review:remote", phase="unconfirmed"))
    if not live and row["state"] == "stopping":
        db.execute("UPDATE owners SET state='stopped' WHERE scope=?", (row["scope"],))
        _event(db, row, "stopped", dict(remaining_groups=0))
    return live


def _encode(binding):
    return json.dumps(binding, ensure_ascii=True, separators=(",", ":"))


def _prefix(kind):
    return [sys.executable, "-I", "-B", _FILE, kind]


def _argv_key(argv):
    return hashlib.sha256(_encode([os.fsdecode(arg) for arg in argv]).encode()).hexdigest()


def command(argv, *, path, scope, generation, step, review=False, ticket=None, snapshots=()):
    """Wrap argv without altering stdin, cwd, the checkout or the result stream."""
    binding = dict(path=str(path), scope=scope, generation=generation,
                   driver=os.getpid(), step=step, parent=os.getpid())
    if review and snapshots:
        binding["snapshots"] = [_argv_key(cmd) for cmd in snapshots]
    if ticket:
        binding["ticket"] = ticket
    return _guarded(argv, binding, review)


def _guarded(argv, binding, review):
    if not isinstance(argv, (tuple, list)) or not argv:
        raise ValueError("a process group requires explicit arguments")
    return [*_prefix("leader"), _encode(binding), "review" if review else "exec", *argv]


def _connect(binding):
    path = Path(binding["path"])
    if not path.is_absolute() or path.is_symlink():
        raise ValueError("invalid ownership path")
    db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=2, isolation_level=None)
    db.row_factory = sqlite3.Row
    return db


def _active(db, binding):
    row = db.execute("SELECT * FROM owners WHERE scope=?", (binding["scope"],)).fetchone()
    if (not row or row["generation"] != binding["generation"] or row["state"] != "active"
            or row["pid"] != binding["driver"] or row["pending"]
            or not row["issued"] <= time.time() < row["expires"]
            or os.getppid() != binding["parent"]):
        return None
    try:
        os.kill(binding["driver"], 0)
    except OSError:
        return None
    return row


def _register(db, binding, unit):
    pgid = os.getpgrp()
    if pgid <= 1 or pgid != os.getpid() or os.getsid(0) != pgid:
        raise RuntimeError("expected a dedicated session leader")
    db.execute("BEGIN IMMEDIATE")
    try:
        row = _active(db, binding)
        if not row:
            return False
        info = dict(unit=unit, step=binding["step"], pgid=pgid, parent=os.getppid())
        db.execute("INSERT INTO execution_groups VALUES (?,?,?,?,?,?,?,?)",
                   (row["scope"], row["generation"], unit, info["step"], pgid,
                    info["parent"], time.time(), "registered"))
        _event(db, row, "group_registered", info)
        db.commit()
        return True
    finally:
        if db.in_transaction:
            db.rollback()


def _complete_tests(ticket, item):
    """Gate model launches on the pinned worker's one committed preflight."""
    path = Path(ticket["database"])
    if not path.is_file() or path.is_symlink() or path.parent.name != ticket["review"]:
        return False
    worker = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
    try:
        attempts = worker.execute("""SELECT status,exit_code,result_json FROM step_attempts
                                   WHERE step_name='verify:preflight'""").fetchall()
    finally:
        worker.close()
    if len(attempts) != 1 or attempts[0][:2] != ("ok", 0):
        return False
    record = json.loads(attempts[0][2])
    suites = item["evidence"]["suites"]
    if (record["base_sha"] != item["target"]["base"] or record["candidate_sha"] != item["target"]["candidate"]
            or record["dirty"] is not False or record["failures"] or len(record["results"]) != len(suites)):
        return False
    for index, (result, suite) in enumerate(zip(record["results"], suites)):
        if (result["timed_out"] is not False or result["exit_code"] != 0
                or hashlib.sha256(result["command"].encode()).hexdigest() != suite["command_sha256"]):
            return False
        expected = item["expected_tests"] if index == item["evidence"]["index"] else suite.get("tests")
        if expected is not None:
            stats = (result.get("test_log") or {}).get("result") or {}
            if (stats.get("format") != "unittest" or stats.get("test_status") != "passed"
                    or stats.get("tests") != expected or stats.get("counts")):
                return False
    return True


def _allow_recheck(db, binding, unit, argv):
    """Commit each authorized command before releasing its waiting process.

    The same paused worker may resume its model calls. Its test command list
    cannot restart, even under a new owner generation or after a lost reply.
    """
    if binding["step"] == "review:snapshot":
        # Only the pinned worktree and index reads may precede the one-use
        # suite. Their groups are still registered, started and drained.
        return _argv_key(argv) in binding.get("snapshots", ())
    ticket = binding.get("ticket")
    if not ticket or binding["step"] == "review":
        return True
    db.execute("BEGIN IMMEDIATE")
    try:
        row = _active(db, binding)
        if not row:
            return False
        rec = db.execute("SELECT * FROM preflight_rechecks WHERE scope=? AND subject=?",
                         (row["scope"], ticket["subject"])).fetchone()
        if (not rec or rec["phase"] not in ("armed", "started") or rec["run_key"] != row["run_key"]
                or rec["review_id"] != ticket["review"]
                or hashlib.sha256(rec["intent"].encode()).hexdigest() != ticket["intent_sha256"]):
            return False
        item = json.loads(rec["intent"])
        suites = item["evidence"]["suites"]
        events = db.execute("""SELECT detail FROM history WHERE scope=? AND run_id=?
                            AND event='preflight_recheck_command' ORDER BY seq""",
                            (row["scope"], row["run_id"])).fetchall()
        prior = [json.loads(r["detail"]) for r in events]
        index = len(prior)
        if (item.get("kind") != "command_timeout" or (rec["phase"] == "armed") != (index == 0)
                or any(p["review"] != ticket["review"] or p["index"] != i for i, p in enumerate(prior))):
            return False
        command = (len(argv) == 3 and argv[0] in ("/bin/zsh", "/bin/bash", "/bin/sh")
                   and argv[1] in ("-lc", "-c"))
        if index == len(suites):
            # A model can run only after a complete matching preflight. Retain
            # the cause even when the worker reports a missing model verdict.
            if not command and _complete_tests(ticket, item):
                return True
            db.execute("UPDATE preflight_rechecks SET phase='rejected' WHERE scope=? AND subject=?",
                       (row["scope"], rec["subject"]))
            _event(db, row, "preflight_recheck_rejected", dict(subject=rec["subject"], review=rec["review_id"],
                   reason="repeat_command" if command else "incomplete_preflight"))
            db.commit()
            return False
        if (not command or binding["step"] != "review:command" or index >= len(suites)
                or hashlib.sha256(argv[2].encode()).hexdigest() != suites[index]["command_sha256"]):
            return False
        event = dict(subject=rec["subject"], review=rec["review_id"])
        if index == 0:
            db.execute("UPDATE preflight_rechecks SET phase='started' WHERE scope=? AND subject=?",
                       (row["scope"], rec["subject"]))
            _event(db, row, "preflight_recheck_started", event)
        _event(db, row, "preflight_recheck_command", dict(event, unit=unit, index=index))
        db.commit()
        return True
    finally:
        if db.in_transaction:
            db.rollback()


def _admit(db, binding, unit, pipe):
    # stop and release of the waiting child have a single ordering. The
    # registration already exists durably even on a crash after this byte.
    db.execute("BEGIN IMMEDIATE")
    try:
        row = _active(db, binding)
        if not row:
            return False
        changed = db.execute("""UPDATE execution_groups SET phase='running'
            WHERE unit=? AND pgid=? AND phase='registered'""", (unit, os.getpid()))
        if changed.rowcount != 1:
            return False
        _event(db, row, "group_started", {"unit": unit})
        if os.write(pipe, b"1") != 1:
            return False
        db.commit()
        return True
    finally:
        if db.in_transaction:
            db.rollback()


def _others():
    # Only after the command exits. Reap group members which outlive their
    # leader before leaving, while our PID still pins the process group.
    with subprocess.Popen(["/bin/ps", "-A", "-o", "pid=,pgid="],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          stdin=subprocess.DEVNULL, env={"LC_ALL": "C"}) as ps:
        data = ps.communicate(timeout=2)[0]
        if ps.returncode:
            raise RuntimeError("cannot inspect remaining process group")
        members = {int(pid) for pid, pg in (line.split() for line in data.splitlines())
                   if int(pg) == os.getpid()}
        if os.getpid() not in members:
            raise RuntimeError("could not verify process group")
        return members - {os.getpid(), ps.pid}


def _cancel(proc):
    # Never address a saved PID. This group was created for this command and
    # cannot be reallocated while the leader is sending these signals.
    if os.getpgrp() != os.getpid() or os.getsid(0) != os.getpid():
        raise RuntimeError("lost process group identity")
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    os.killpg(os.getpid(), signal.SIGTERM)
    end = time.monotonic() + GRACE
    while time.monotonic() < end:
        try:
            if proc.poll() is not None and not _others():
                return
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            pass
        time.sleep(0.05)
    # Includes ourselves. The registry requires a separate ESRCH observation.
    os.killpg(os.getpid(), signal.SIGKILL)


def _lead(binding, mode, argv):
    stop = False

    def request_stop(*_):
        nonlocal stop
        stop = True

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, request_stop)
    db = _connect(binding)
    unit = uuid.uuid4().hex
    proc = None
    exhausted = False
    try:
        if not _register(db, binding, unit):
            return 125
        r, w = os.pipe()
        try:
            cmd = [*_prefix("wait"), str(r), mode, _encode(binding) if mode == "review" else "", *argv]
            proc = subprocess.Popen(cmd, pass_fds=(r,))
            if stop or not _allow_recheck(db, binding, unit, argv) or not _admit(db, binding, unit, w):
                return 125
        finally:
            os.close(r)
            os.close(w)
        # Only the actual command should keep the input pipe open.
        try:
            os.close(0)
        except OSError:
            pass
        while not stop and _active(db, binding):
            try:
                code = proc.wait(timeout=INTERVAL)
            except subprocess.TimeoutExpired:
                continue
            if not _others():
                exhausted = True
                if code < 0:
                    return 128 - code
                return code
            time.sleep(INTERVAL)
        return 125
    finally:
        db.close()
        if proc is not None and not exhausted:
            _cancel(proc)


def _review(binding, argv):
    """Compatibility boundary for an isolated, unmodified trusted Runner.

    Only private-session launches are wrapped. The pinned checkout keeps
    its CLI, argv, selection, policy, timeouts, logs and verdict. No import
    from the host Runner package is added to its module path.
    """
    original = subprocess.Popen
    parent = os.getpid()
    boundary = dict(binding, parent=os.getppid())

    def check_active():
        # A child may see revocation before its caller sees the same stop.
        # Never hand a cancelled session's result to the review engine.
        db = _connect(boundary)
        try:
            if not _active(db, boundary):
                raise SystemExit(125)
        finally:
            db.close()

    class SessionProcess(original):
        def __init__(self, args, *positional, **kwargs):
            self.guarded = bool(kwargs.get("start_new_session"))
            if self.guarded:
                check_active()
                if positional or any(kwargs.get(k) for k in ("executable", "shell", "preexec_fn")):
                    raise ValueError("cannot supervise an implicit process group")
                label = "review:command"
                if _argv_key(args) in binding.get("snapshots", ()):
                    # Only the exact Git reads can precede an armed suite.
                    # The isolated review recorder still requires test completion.
                    label = "review:snapshot" if args[0] == "git" else "review:capture"
                out = str(getattr(kwargs.get("stdout"), "name", ""))
                for step in ("finder1", "finder2", "synth"):
                    if "_" + step + "-" in Path(out).name:
                        label = "review:" + step
                        break
                args = _guarded(args, dict(binding, parent=parent, step=label), False)
            super().__init__(args, *positional, **kwargs)

        def wait(self, timeout=None):
            code = super().wait(timeout)
            if self.guarded:
                check_active()
            return code

    subprocess.Popen = SessionProcess
    try:
        sys.argv = argv
        runpy.run_path(argv[0], run_name="__main__")
    finally:
        subprocess.Popen = original


def _main(args):
    if args[0] == "leader":
        return _lead(json.loads(args[1]), args[2], args[3:])
    if args[0] != "wait":
        raise ValueError("unknown process group action")
    fd = int(args[1])
    with os.fdopen(fd, "rb", buffering=0) as gate:
        if gate.read(1) != b"1":
            return 125
    if args[2] == "review":
        return _review(json.loads(args[3]), args[4:])
    if args[2] != "exec":
        raise ValueError("unknown child action")
    os.execvp(args[4], args[4:])


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
