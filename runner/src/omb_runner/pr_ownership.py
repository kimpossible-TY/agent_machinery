"""A single, host-local owner for each GitHub PR, independent of the run DB.

The driver lock spans the run. Transactions only cover local state. A durable
pending effect bridges a crash or lost response across a GitHub request.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import threading
import time
import uuid

from . import execution_groups

TTL = 180
_CURRENT = ContextVar("delivery_owner", default=None)


class OwnershipError(RuntimeError):
    """The operation cannot safely proceed, including when its outcome is unknown."""


def root() -> Path:
    return Path.home() / ".local/state/omb-runner/pr-ownership"


def _encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


def session_name(explicit=None):
    return explicit or os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_SESSION_ID")


def _session_hash(session):
    return hashlib.sha256(session.encode()).hexdigest() if session else None


def _positive(number):
    if type(number) is not int or number <= 0:
        raise OwnershipError("expected positive GitHub repository ID and PR number")
    return number


def _directory():
    path = root()
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink() or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
        raise OwnershipError("PR ownership directory must be private to the current user")
    return path


@contextmanager
def _driver(key):
    # Neither --state-dir nor a different run ID may select a different lock.
    fd = os.open(_directory() / f"{key}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise OwnershipError(f"active PR driver for {key}") from exc
        yield
    finally:
        os.close(fd)


@contextmanager
def _transaction():
    path = _directory() / "owners.sqlite3"
    if path.is_symlink():
        raise OwnershipError("refusing symlink ownership database")
    db = sqlite3.connect(path, isolation_level=None, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS owners(
            scope TEXT PRIMARY KEY, generation INTEGER NOT NULL, grant_id TEXT UNIQUE NOT NULL,
            run_key TEXT NOT NULL, run_id TEXT NOT NULL, session TEXT, pid INTEGER NOT NULL,
            state TEXT NOT NULL, issued REAL NOT NULL, expires REAL NOT NULL,
            request TEXT, acknowledged TEXT, pending TEXT)""")
        db.execute("""CREATE TABLE IF NOT EXISTS history(
            seq INTEGER PRIMARY KEY, scope TEXT, generation INTEGER, at REAL, event TEXT,
            run_id TEXT, detail TEXT)""")
        db.execute("""CREATE TABLE IF NOT EXISTS reviews(
            scope TEXT, digest TEXT, packet TEXT NOT NULL, PRIMARY KEY(scope,digest))""")
        db.execute("""CREATE TABLE IF NOT EXISTS pushes(
            scope TEXT, run_key TEXT, digest TEXT, op TEXT NOT NULL,
            PRIMARY KEY(scope,run_key,digest))""")
        db.execute("""CREATE TABLE IF NOT EXISTS publications(
            scope TEXT PRIMARY KEY, digest TEXT NOT NULL, first_op TEXT NOT NULL,
            candidate_status INTEGER NOT NULL, head_status INTEGER, reconciled INTEGER DEFAULT 0)""")
        db.execute("""CREATE TABLE IF NOT EXISTS preflight_rechecks(
            scope TEXT NOT NULL, subject TEXT NOT NULL, run_key TEXT NOT NULL,
            intent TEXT NOT NULL, phase TEXT NOT NULL, review_id TEXT,
            PRIMARY KEY(scope,subject))""")
        db.execute("""CREATE TABLE IF NOT EXISTS preflight_passes(
            scope TEXT, subject TEXT, receipt TEXT NOT NULL, PRIMARY KEY(scope,subject))""")
        db.execute("""CREATE TABLE IF NOT EXISTS reviewed_repairs(
            scope TEXT NOT NULL, subject TEXT NOT NULL, source_key TEXT NOT NULL, child_key TEXT NOT NULL,
            phase TEXT NOT NULL, record TEXT NOT NULL, consent TEXT NOT NULL, proof TEXT,
            PRIMARY KEY(scope,subject), UNIQUE(scope,child_key))""")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS one_open_reviewed_repair
                       ON reviewed_repairs(scope) WHERE phase != 'pushed'""")
        db.execute("""CREATE TABLE IF NOT EXISTS prepush_holds(
            scope TEXT NOT NULL, proposal TEXT NOT NULL, source_key TEXT NOT NULL, record TEXT NOT NULL,
            phase TEXT NOT NULL, child_key TEXT, consent TEXT, proof TEXT, PRIMARY KEY(scope,proposal))""")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS one_open_prepush_hold
                       ON prepush_holds(scope) WHERE phase != 'pushed'""")
        # The active slot retains its original unique index. Archive a spent grant and
        # rotate that slot in the same transaction; the archived grant never authorizes work.
        db.execute("""CREATE TABLE IF NOT EXISTS prepush_predecessors(
            scope TEXT NOT NULL, source_key TEXT NOT NULL, child_key TEXT NOT NULL,
            proposal TEXT NOT NULL, successor TEXT NOT NULL, snapshot TEXT NOT NULL,
            PRIMARY KEY(scope,proposal), UNIQUE(scope,child_key), UNIQUE(scope,successor))""")
        execution_groups.initialize(db)
        yield db
        db.commit()
    finally:
        db.close()


def _read(db, scope):
    return db.execute("SELECT * FROM owners WHERE scope=?", (scope,)).fetchone()


def _log(db, row, event, detail=None):
    db.execute("INSERT INTO history(scope,generation,at,event,run_id,detail) VALUES(?,?,?,?,?,?)",
               (row["scope"], row["generation"], time.time(), event, row["run_id"], _encode(detail)))


def _pair(db, scope):
    row = db.execute("SELECT * FROM publications WHERE scope=?", (scope,)).fetchone()
    if row is None:
        return None
    return {**dict(row), "first_op": json.loads(row["first_op"])}


def _hold(db, key):
    return db.execute("SELECT * FROM prepush_holds WHERE scope=? AND phase!='pushed'", (key,)).fetchone()


def _guard_transfer(db, scope, run_key, *, attached, controller=None):
    from . import reviewed_repair
    reviewed_repair.guard_transfer(db, scope, run_key, attached, controller)
    hold = _hold(db, scope)
    if hold and not (attached and hold["phase"] in ("ready", "admitted") and hold["child_key"] == run_key):
        raise OwnershipError("this PR has an unresolved prepush finding")
    if db.execute("""SELECT 1 FROM prepush_holds WHERE scope=? AND source_key=? UNION ALL
                     SELECT 1 FROM prepush_predecessors WHERE scope=? AND (source_key=? OR child_key=?)""",
                  (scope, run_key, scope, run_key, run_key)).fetchone():
        raise OwnershipError("superseded prepush run")


def _guard_action(db, row, action, detail):
    from . import reviewed_repair
    reviewed_repair.guard_action(db, row, action, detail)
    for ticket in db.execute("SELECT * FROM preflight_rechecks WHERE scope=? AND run_key=?",
                             (row["scope"], row["run_key"])):
        from . import incomplete_review
        item = json.loads(ticket["intent"])
        if incomplete_review.applies(item):
            incomplete_review.guard_action(db, row, ticket, item, action, detail)
    hold = _hold(db, row["scope"])
    if not hold:
        if "supplement_sha256" in detail:
            raise OwnershipError("missing prepush hold")
        return
    _guard_transfer(db, row["scope"], row["run_key"], attached=bool(row["session"]))
    grant = json.loads(hold["consent"])
    if (action not in ("repair", "push") or detail.get("supplement_sha256") != grant["evidence_sha256"]
            or detail.get("proposal") != hold["proposal"]):
        raise OwnershipError("operation is not bound to the prepush finding")
    if action == "repair":
        if hold["phase"] != "ready" or detail.get("retry") != 1 or detail.get("run_id") != row["run_id"]:
            raise OwnershipError("unexpected supplementary repair")
        db.execute("UPDATE prepush_holds SET phase='admitted' WHERE scope=? AND proposal=?",
                   (row["scope"], hold["proposal"]))
    elif (hold["phase"] != "admitted" or not hold["proof"]
          or json.loads(hold["proof"]) != dict(after=detail["after"], generation=row["generation"],
                                              receipt=detail.get("prepush_sha256"))):
        raise OwnershipError("missing exact supplemental push proof")


def _confirm(db, row, op, receipt):
    info = op["detail"]
    if op["action"] == "push" and "prepush_sha256" in info:
        if not receipt.get("head") or receipt["head"] != info["after"]:
            raise OwnershipError("the confirmed head does not match the proposed push")
        from . import reviewed_repair
        reviewed_repair.confirm_push(db, row, info)
        if _hold(db, row["scope"]) or "supplement_sha256" in info:
            _guard_action(db, row, "push", info)
            db.execute("UPDATE prepush_holds SET phase='pushed' WHERE scope=? AND proposal=?",
                       (row["scope"], info["proposal"]))
        db.execute("INSERT INTO pushes VALUES(?,?,?,?)",
                   (row["scope"], row["run_key"], info["prepush_sha256"], _encode(op)))
    if op["action"] != "status" or "review_sha256" not in info:
        return
    status_id = receipt["status_id"]
    key = row["scope"]
    if info["sha"] == info["candidate"]:
        db.execute("INSERT OR REPLACE INTO publications VALUES(?,?,?,?,NULL,0)",
                   (key, info["review_sha256"], _encode(op), status_id))
    else:
        changed = db.execute("""UPDATE publications SET head_status=?
                                WHERE scope=? AND digest=? AND head_status IS NULL""",
                             (status_id, key, info["review_sha256"]))
        if changed.rowcount != 1:
            raise OwnershipError("missing or changed candidate publication")


def _view(row):
    if not row:
        return {"state": "unclaimed"}
    view = {k: row[k] for k in ("scope", "generation", "run_id", "state", "pid", "expires")}
    view["attached"] = row["session"] is not None
    view["expired"] = not row["issued"] <= time.time() < row["expires"]
    view["pending"] = json.loads(row["pending"]) if row["pending"] else None
    view["request"] = json.loads(row["request"]) if row["request"] else None
    return view


def _snapshot(db, key):
    row = _read(db, key)
    if row is None:
        return _view(row)
    groups = execution_groups.collect(db, row)
    view = _view(_read(db, key))
    view.update(remaining_groups=len(groups), groups=groups,
                cleanup_pending=bool(groups) and (view["state"] != "active" or view["expired"]))
    return view


def _live(row):
    if not row or row["state"] != "active" or not row["issued"] <= time.time() < row["expires"]:
        raise OwnershipError("PR owner stopped, expired or missing")
    if row["pending"]:
        raise OwnershipError("unconfirmed GitHub operation, reconcile before continuing")


@dataclass(frozen=True)
class Scope:
    repo_id: int
    pr: int

    @property
    def key(self):
        return f"{_positive(self.repo_id)}-{_positive(self.pr)}"

    def inspect(self, *, history=False):
        with _transaction() as db:
            view = _snapshot(db, self.key)
            pair = _pair(db, self.key)
            if pair:
                view["publication"] = pair
            hold = _hold(db, self.key)
            if hold:
                view["prepush_hold"] = dict(proposal=hold["proposal"], phase=hold["phase"])
            from . import reviewed_repair
            repair = reviewed_repair._active(db, self.key)
            if repair:
                link = json.loads(repair["consent"])
                view["reviewed_repair"] = dict(phase=repair["phase"], successor=link["child"],
                                               source=link["pins"]["run"], evidence_sha256=link["evidence_sha256"])
            if history:
                view["history"] = [
                    {**dict(entry), "detail": json.loads(entry["detail"])}
                    for entry in db.execute(
                        "SELECT seq,generation,at,event,run_id,detail FROM history WHERE scope=? ORDER BY seq",
                        (self.key,),
                    )
                ]
            return view

    def control(self, command, *, generation, session=None, request_id=None):
        with _transaction() as db:
            row = _read(db, self.key)
            if not row or row["generation"] != generation:
                raise OwnershipError("stale PR ownership generation")
            if command == "stop":
                if row["state"] not in ("active", "paused", "stopping", "stopped"):
                    raise OwnershipError("cannot stop a completed PR owner")
                groups = execution_groups.collect(db, row)
                db.execute("UPDATE owners SET state=?, request=NULL, acknowledged=NULL WHERE scope=?",
                           ("stopping" if groups else "stopped", self.key))
            elif command in ("pulse", "ack"):
                _live(row)
                if not row["session"] or row["session"] != _session_hash(session):
                    raise OwnershipError("different or missing controlling session")
                if command == "ack":
                    if not request_id or not row["request"] or json.loads(row["request"])["id"] != request_id:
                        raise OwnershipError("stale or missing action request")
                    db.execute("UPDATE owners SET acknowledged=? WHERE scope=?", (request_id, self.key))
                db.execute("UPDATE owners SET expires=? WHERE scope=?", (time.time() + TTL, self.key))
            else:
                raise OwnershipError("unknown ownership command")
            if command != "pulse":
                _log(db, row, command, request_id)
            return _snapshot(db, self.key)

    @contextmanager
    def claim(self, run_id, *, run_key, session=None, detached=False, takeover=None, resume=None,
              partial_review=None):
        if not run_id or not run_key or not detached and not session:
            raise OwnershipError("supply a controlling session or explicitly select --detached")
        if os.environ.get("OMB_VM_CAPACITY") == "1" or os.environ.get("OMB_RUNNER_REMOTE_WORKER") == "1":
            raise OwnershipError("only the local publisher may own a PR")
        session_id = None if detached else _session_hash(session)
        with _driver(self.key):
            grant = uuid.uuid4().hex
            with _transaction() as db:
                _guard_transfer(db, self.key, run_key, attached=not detached, controller=session_id)
                if execution_groups.collect(db, _read(db, self.key)):
                    raise OwnershipError("unconfirmed execution group exit, cannot take over")
                old = _read(db, self.key)
                if db.execute("SELECT 1 FROM preflight_rechecks WHERE scope=? AND phase='preparing'",
                              (self.key,)).fetchone():
                    raise OwnershipError("complete the interrupted recheck handoff first")
                if old and old["pending"]:
                    raise OwnershipError("unconfirmed GitHub operation, reconcile before takeover")
                pair = _pair(db, self.key)
                if pair and pair["head_status"] is None and not pair["reconciled"]:
                    raise OwnershipError("reconcile the partial status pair before takeover")
                if partial_review is not None:
                    # A process can exit after the head status is confirmed but
                    # before the run records DONE. publish_status rechecks both
                    # IDs against GitHub before reusing the saved receipts.
                    complete = (pair and all(type(pair[k]) is int and pair[k] > 0
                                             for k in ("candidate_status", "head_status"))
                                and pair["candidate_status"] != pair["head_status"])
                    if not (takeover is not None and old and old["run_id"] == run_id
                            and old["run_key"] == run_key and (not detached or old["session"] is None)
                            and pair and (complete or (pair["head_status"] is None and pair["reconciled"]))
                            and pair["digest"] == partial_review):
                        raise OwnershipError("no matching reconciled publication for this run")
                if takeover is not None:
                    if not old or old["generation"] != takeover or old["state"] != "stopped":
                        raise OwnershipError("takeover requires the explicitly stopped generation")
                elif resume is not None:
                    if not (old and old["state"] == "paused" and old["generation"] == resume
                            and old["run_key"] == run_key and old["run_id"] == run_id
                            and old["session"] == session_id):
                        raise OwnershipError("cannot resume a different, retired or stopped owner")
                elif old and old["state"] != "released":
                    raise OwnershipError("previous PR owner must be stopped and explicitly handed over")
                generation = old["generation"] + 1 if old else 1
                now = time.time()
                db.execute("""INSERT OR REPLACE INTO owners VALUES(
                    ?,?,?,?,?,?,?,'active',?,?,NULL,NULL,NULL)""",
                    (self.key, generation, grant, run_key, run_id, session_id, os.getpid(), now, now + TTL))
                _log(db, _read(db, self.key), "claim", {"detached": detached, "takeover": takeover})
            owner = Owner(self, grant, generation, detached)
            token = _CURRENT.set(owner)
            done = threading.Event()
            ticker = None
            try:
                if detached:
                    ticker = threading.Thread(target=owner._renew_detached, args=(done,), daemon=True)
                    ticker.start()
                yield owner
            except BaseException:
                owner._close("stopped")
                raise
            else:
                owner._close("paused" if owner.paused else "released")
            finally:
                done.set()
                if ticker:
                    ticker.join()
                _CURRENT.reset(token)

    def park_unapproved(self, *, generation, session, run_id, run_key, request, intent, validate, park):
        """Record the exact transfer before touching the run DB. Replay only that transfer."""
        if not session or not generation:
            raise OwnershipError("an attached controller and the stopped generation are required")
        subject = intent["subject"]
        encoded = _encode(intent)

        def check(db, *, final=False):
            _guard_transfer(db, self.key, run_key, attached=True)
            row = _read(db, self.key)
            pair = _pair(db, self.key)
            if not (row and row["state"] == "stopped" and row["generation"] == generation
                    and row["run_id"] == run_id and row["run_key"] == run_key and row["session"]
                    and row["pending"] is row["request"] is row["acknowledged"] is None
                    and not execution_groups.collect(db, row)
                    and (not pair or pair["head_status"] is not None or pair["reconciled"])):
                raise OwnershipError("not the drained, stopped owner of this repair request")
            events = db.execute(
                "SELECT event,detail,run_id FROM history WHERE scope=? AND generation=? ORDER BY seq",
                (self.key, generation)).fetchall()
            if (len(events) < 3 or events[0]["event"] != "claim"
                    or any(e["run_id"] != run_id for e in events)
                    or [(e["event"], e["detail"]) for e in events[-2:]] != [
                        ("request", _encode(request)), ("stop", _encode(None))]
                    or any((e["event"] == "ack" and json.loads(e["detail"]) == request["id"])
                           or (e["event"] in ("request", "admitted", "sending", "confirmed")
                               and json.loads(e["detail"]).get("id") == request["id"]) for e in events[:-2])):
                raise OwnershipError("no unacknowledged repair immediately before explicit stop")
            validate(db, row, final=final)
            return row

        with _driver(self.key):
            with _transaction() as db:
                check(db)
                previous = db.execute(
                    "SELECT * FROM preflight_rechecks WHERE scope=? AND (subject=? OR phase='preparing')",
                    (self.key, subject)).fetchall()
                if previous:
                    if not (len(previous) == 1 and previous[0]["phase"] == "preparing"
                            and previous[0]["subject"] == subject and previous[0]["run_key"] == run_key
                            and previous[0]["intent"] == encoded):
                        raise OwnershipError("different or already used preflight recheck")
                else:
                    db.execute("INSERT INTO preflight_rechecks VALUES(?,?,?,?,'preparing',NULL)",
                               (self.key, subject, run_key, encoded))
            # A crash on either side leaves a durable intent. Ordinary claims cannot overtake it.
            park()
            with _transaction() as db:
                old = check(db, final=True)
                if db.execute("""UPDATE preflight_rechecks SET phase='parked' WHERE scope=?
                               AND subject=? AND run_key=? AND intent=? AND phase='preparing'""",
                              (self.key, subject, run_key, encoded)).rowcount != 1:
                    raise OwnershipError("recheck handoff changed")
                now = time.time()
                db.execute("""UPDATE owners SET generation=?,grant_id=?,session=?,pid=?,state='paused',
                           issued=?,expires=? WHERE scope=? AND generation=?""",
                           (old["generation"] + 1, uuid.uuid4().hex, _session_hash(session), os.getpid(),
                            now, now + TTL, self.key, generation))
                _log(db, _read(db, self.key), "preflight_recheck_parked",
                     dict(takeover=generation, request=request["id"], subject=subject))

    def finish_remote(self, identity, receipt):
        """Closing SSH is not proof that the VM has reaped all of its children."""
        if (set(identity) != {"scope", "generation", "unit", "host", "job"}
                or type(identity["generation"]) is not int
                or receipt != {"identity": identity, "drained": True} or receipt["drained"] is not True
                or type(receipt["identity"]["generation"]) is not int):
            raise OwnershipError("remote worker exit not confirmed")
        with _transaction() as db:
            row = _read(db, self.key)
            remote = db.execute("SELECT * FROM execution_remote WHERE scope=?", (self.key,)).fetchone()
            if (not row or not remote or row["generation"] != remote["generation"]
                    or {k: remote[k] for k in identity} != identity):
                raise OwnershipError("different remote worker")
            db.execute("DELETE FROM execution_remote WHERE scope=?", (self.key,))
            _log(db, row, "remote_exited", identity)
            return _snapshot(db, self.key)

    def reconcile(self, generation, operation_id, observe):
        """Only positive, action-specific remote evidence may clear a pending record."""
        with _driver(self.key):
            with _transaction() as db:
                row = _read(db, self.key)
                if not row or row["generation"] != generation or not row["pending"]:
                    raise OwnershipError("no matching pending operation")
                op = json.loads(row["pending"])
                if not operation_id or op["id"] != operation_id:
                    raise OwnershipError("operation ID changed")
            receipt = observe(op)
            if not receipt:
                raise OwnershipError("GitHub outcome is still unknown")
            with _transaction() as db:
                current_row = _read(db, self.key)
                if (current_row["grant_id"], current_row["pending"]) != (row["grant_id"], row["pending"]):
                    raise OwnershipError("operation changed during reconciliation")
                _confirm(db, row, op, receipt)
                db.execute("UPDATE owners SET state='stopped', pending=NULL WHERE scope=?", (self.key,))
                _log(db, row, "reconciled", {"id": operation_id, "receipt": receipt})
                return _view(_read(db, self.key))

    def reconcile_pair(self, generation, operation_id, observe):
        """Confirm the first POST when the owner exited before initiating the second."""
        with _driver(self.key):
            with _transaction() as db:
                row = _read(db, self.key)
                pair = _pair(db, self.key)
                if (not row or row["generation"] != generation or row["pending"] or not pair
                        or pair["head_status"] is not None or pair["first_op"]["id"] != operation_id):
                    raise OwnershipError("no matching partial publication")
            evidence = observe(pair["first_op"])
            if not evidence or evidence.get("status_id") != pair["candidate_status"]:
                raise OwnershipError("candidate status not confirmed")
            with _transaction() as db:
                if _pair(db, self.key) != pair:
                    raise OwnershipError("publication changed during reconciliation")
                db.execute("UPDATE publications SET reconciled=1 WHERE scope=?", (self.key,))
                db.execute("UPDATE owners SET state='stopped' WHERE scope=?", (self.key,))
                _log(db, row, "partial_confirmed", evidence)
                return _view(_read(db, self.key))


@dataclass
class Owner:
    scope: Scope
    grant: str
    generation: int
    detached: bool
    paused: bool = False
    review: object = None
    review_id: str | None = None
    preflight_ticket: dict | None = None
    snapshot_commands: tuple = ()

    def _row(self, db):
        row = _read(db, self.scope.key)
        if not row or row["grant_id"] != self.grant or row["pid"] != os.getpid():
            raise OwnershipError("PR ownership changed")
        return row

    def check(self):
        with _transaction() as db:
            _live(self._row(db))

    def command(self, argv, *, step, review=False):
        self.check()
        return execution_groups.command(
            argv, path=root() / "owners.sqlite3", scope=self.scope.key,
            generation=self.generation, step=step, review=review, snapshots=self.snapshot_commands,
            **({"ticket": self.preflight_ticket} if review and step == "review" and self.preflight_ticket else {}),
        )

    def register_remote(self, identity):
        with _transaction() as db:
            row = self._row(db)
            _live(row)
            if (identity["scope"] != self.scope.key or type(identity["generation"]) is not int
                    or identity["generation"] != self.generation
                    or execution_groups.collect(db, row)):
                raise OwnershipError("cannot start overlapping remote review")
            db.execute("INSERT INTO execution_remote VALUES(?,?,?,?,?,?)",
                       (self.scope.key, self.generation, identity["unit"], identity["host"],
                        identity["job"], time.time()))
            _log(db, row, "remote_registered", identity)

    def start_remote(self, identity, pipe):
        # Serialize the single GO byte with stop. The VM cannot run the job
        # before the remote registration has committed. Wait for no reply here.
        with _transaction() as db:
            row = self._row(db)
            _live(row)
            saved = db.execute("SELECT * FROM execution_remote WHERE scope=?", (self.scope.key,)).fetchone()
            if (not saved or type(identity.get("generation")) is not int
                    or identity != {k: saved[k] for k in ("scope", "generation", "unit", "host", "job")}):
                raise OwnershipError("different remote worker")
            _log(db, row, "remote_started", {"unit": identity["unit"]})
            if pipe.write(b"+") != 1:
                raise OwnershipError("remote start unconfirmed")
            pipe.flush()

    def run_review(self, argv, *, cwd, env, stderr, timeout=None):
        """Invoke the pinned Runner under the same registration as local repair."""
        step = "preview" if "--preview-policy" in argv else "review"
        command = self.command(argv, step=step, review=True)
        deadline = None if timeout is None else time.monotonic() + timeout
        proc = subprocess.Popen(command, cwd=cwd, env=env, start_new_session=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=stderr, text=True)
        try:
            while True:
                try:
                    output, err = proc.communicate(timeout=0.5)
                    break
                except subprocess.TimeoutExpired:
                    self.check()
                    if deadline is not None and time.monotonic() >= deadline:
                        raise
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=execution_groups.GRACE + 4)
                except subprocess.TimeoutExpired:
                    # Keep the registration. Handoff must not depend on a
                    # grace period being long enough to reap a group.
                    pass
            for pipe in (proc.stdout, proc.stderr):
                if pipe:
                    pipe.close()
        self.require_drained()
        return subprocess.CompletedProcess(argv, proc.returncode, output, err)

    def require_drained(self):
        with _transaction() as db:
            row = self._row(db)
            _live(row)
            if execution_groups.collect(db, row):
                raise OwnershipError("execution group exit not confirmed")

    def remember(self, receipt, metadata):
        with _transaction() as db:
            row = self._row(db)
            _live(row)
            db.execute("INSERT OR IGNORE INTO reviews VALUES(?,?,?)",
                       (self.scope.key, metadata["review_sha256"], receipt.packet))
            _log(db, row, "validated", metadata)

    def saved_review(self, digest):
        from .merge_contract import Receipt
        with _transaction() as db:
            _live(self._row(db))
            found = db.execute("SELECT packet FROM reviews WHERE scope=? AND digest=?",
                               (self.scope.key, digest)).fetchone()
            if not found:
                raise OwnershipError("no validated review for this PR")
            return Receipt(found["packet"])

    def guarded(self, fn):
        """Serialize local ledger work with generation validation."""
        with _transaction() as db:
            row = self._row(db)
            _live(row)
            return fn(db, row)

    def confirmed_push(self, digest):
        def lookup(db, row):
            result = db.execute("SELECT op FROM pushes WHERE scope=? AND run_key=? AND digest=?",
                                (row["scope"], row["run_key"], digest)).fetchone()
            return json.loads(result["op"]) if result else None
        return self.guarded(lookup)

    def record(self, event, detail):
        with _transaction() as db:
            row = self._row(db)
            _live(row)
            _log(db, row, event, detail)

    def _renew_detached(self, done):
        while not done.wait(TTL / 3):
            try:
                with _transaction() as db:
                    row = self._row(db)
                    if row["state"] != "active" or not row["issued"] <= time.time() < row["expires"]:
                        return
                    db.execute("UPDATE owners SET expires=? WHERE scope=?", (time.time() + TTL, self.scope.key))
            except (OwnershipError, OSError, sqlite3.Error):
                return  # Loss of the registry can only shorten an existing grant.

    def _close(self, state):
        with _transaction() as db:
            row = self._row(db)
            groups = execution_groups.collect(db, row)
            if row["state"] == "active":
                if row["pending"] or not row["issued"] <= time.time() < row["expires"]:
                    state = "stopped"
                if groups:
                    state = "stopping"
                db.execute("UPDATE owners SET state=?, request=NULL, acknowledged=NULL WHERE scope=?",
                           (state, self.scope.key))
                _log(db, row, state)

        # Never infer VM exit from a local timeout. Only an explicit VM
        # receipt can retire a remote registration, including on reconnect.
        deadline = time.monotonic() + execution_groups.GRACE + 4
        while any("pgid" in unit for unit in groups) and time.monotonic() < deadline:
            time.sleep(0.1)
            groups = self.scope.inspect()["groups"]

    def interrupt(self):
        """Revoke before snapshotting an incomplete stage, under the driver lock."""
        self._close("stopped")
        view = self.scope.inspect()
        return dict(generation=self.generation, state=view["state"],
                    remaining_groups=view["remaining_groups"],
                    pending_remote=view["pending"] is not None)

    def _consent(self, op):
        # A process that survives an interrupted chat has no authority to answer itself.
        if self.detached:
            self.check()
            return
        with _transaction() as db:
            row = self._row(db)
            _live(row)
            if row["request"]:
                raise OwnershipError("another request is awaiting the controller")
            db.execute("UPDATE owners SET request=?, acknowledged=NULL WHERE scope=?",
                       (_encode(op), self.scope.key))
            _log(db, row, "request", op)
        while True:
            with _transaction() as db:
                row = self._row(db)
                _live(row)
                if row["acknowledged"] == op["id"]:
                    return
            time.sleep(0.5)

    def _begin(self, action, detail, validate, *, remote, reserve=None):
        op = {"id": uuid.uuid4().hex, "action": action, "detail": detail}
        self.require_drained()
        self._consent(op)
        # No network or child process runs with the SQLite write transaction held.
        validate()
        with _transaction() as db:
            row = self._row(db)
            _live(row)
            if execution_groups.collect(db, row):
                raise OwnershipError("live process group at admission")
            if not self.detached and (row["acknowledged"] != op["id"] or row["request"] != _encode(op)):
                raise OwnershipError("controller consent no longer matches the operation")
            from . import reviewed_repair
            constrained = _hold(db, row["scope"]) or reviewed_repair._active(db, row["scope"])
            if constrained and ((action == "repair" and (remote or reserve is None))
                                or (action == "push" and (not remote or reserve is not None))):
                raise OwnershipError("supplemental action requires its normal admission path")
            _guard_action(db, row, action, detail)
            if reserve is not None:
                reserve(db, row)
                if "reviewed_failure_sha256" in detail:
                    reviewed_repair._grant(db, row, reviewed_repair._active(db, row["scope"]))
            db.execute("UPDATE owners SET request=NULL, acknowledged=NULL, pending=? WHERE scope=?",
                       (_encode(op) if remote else None, self.scope.key))
            _log(db, row, "sending" if remote else "admitted", op)
        return op

    def admit(self, action, detail, validate=lambda: None, *, reserve=None):
        self._begin(action, detail, validate, remote=False, reserve=reserve)

    def send(self, action, detail, validate, transmit):
        """Serialize an effect. Exceptions after sending leave a durable, non-retryable intent."""
        op = self._begin(action, detail, validate, remote=True)
        result = transmit(op["id"])
        with _transaction() as db:
            row = self._row(db)
            if row["pending"] != _encode(op):
                raise OwnershipError("unmatched pending GitHub operation")
            receipt = {}
            if isinstance(result, dict):
                if action == "status":
                    receipt["status_id"] = result.get("id")
                elif action == "merge":
                    receipt["merge"] = result.get("sha")
                elif action == "push":
                    receipt["head"] = result.get("head")
            _confirm(db, row, op, receipt)
            db.execute("UPDATE owners SET pending=NULL WHERE scope=?", (self.scope.key,))
            _log(db, row, "confirmed", {"id": op["id"], "action": action, "receipt": receipt})
        return result


def current(*, required=True):
    owner = _CURRENT.get()
    if owner is None and required:
        raise OwnershipError("no active PR delivery owner")
    return owner


def add_options(parser):
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--owner-session", help="controlling session (defaults to the current Codex thread)")
    group.add_argument("--detached", action="store_true", help="allow this run to continue independently")
    parser.add_argument("--takeover", type=int, help="explicitly replace this stopped ownership generation")


def add_control(sub):
    parser = sub.add_parser("ownership", allow_abbrev=False)
    parser.add_argument(
        "action",
        choices=("status", "pulse", "ack", "stop", "reconcile", "reconcile-pair", "reconcile-remote"),
    )
    parser.add_argument("--repo-id", type=int, required=True, help="numeric GitHub repository ID")
    parser.add_argument("--pr", type=int, required=True)
    parser.add_argument("--generation", type=int)
    parser.add_argument("--owner-session")
    parser.add_argument("--operation-id")
    parser.add_argument("--vm-host", default=None)
    parser.add_argument("--vm-ssh-config", default=None)
    parser.add_argument("--history", action="store_true")


def control(args):
    scope = Scope(args.repo_id, args.pr)
    if args.action == "status":
        return scope.inspect(history=args.history)
    if args.generation is None:
        raise OwnershipError("expected --generation")
    if args.action == "reconcile-remote":
        from . import vm_delivery
        return vm_delivery.reconcile_remote_operation(
            scope,
            generation=args.generation,
            unit=args.operation_id,
            vm_host=getattr(args, "vm_host", None),
            vm_ssh_config=getattr(args, "vm_ssh_config", None),
        )
    if args.action in ("reconcile", "reconcile-pair"):
        from .pr_publication import observe_effect
        handler = scope.reconcile if args.action == "reconcile" else scope.reconcile_pair
        return handler(args.generation, args.operation_id, lambda op: observe_effect(scope, op))
    return scope.control(args.action, generation=args.generation, session=session_name(args.owner_session),
                         request_id=args.operation_id)


# Verifiers may be invoked by a thread pool without the caller's contextvars.
_SPAWNS = {}
_SPAWNS_LOCK = threading.Lock()


@contextmanager
def watch_spawns(state_dir, run_id, owner):
    key = (Path(state_dir).resolve(), run_id)
    with _SPAWNS_LOCK:
        if key in _SPAWNS:
            raise OwnershipError("duplicate delivery in this process")
        _SPAWNS[key] = owner
    try:
        yield
    finally:
        with _SPAWNS_LOCK:
            del _SPAWNS[key]


def before_spawn(state_dir, run_id):
    with _SPAWNS_LOCK:
        owner = _SPAWNS.get((Path(state_dir).resolve(), run_id))
    if owner:
        owner.check()
    return owner
