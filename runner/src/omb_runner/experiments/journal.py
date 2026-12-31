"""Owner-private, append-only local observations. No runner state or network imports."""

import json
import os
import pwd
import sqlite3
import stat
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path

from .assessment import iso
from .lifecycle import reconcile, record

APPLICATION_ID = 0x4F4D4501
SCHEMA = """CREATE TABLE changes (
    position INTEGER PRIMARY KEY, project TEXT NOT NULL, experiment TEXT NOT NULL,
    revision INTEGER NOT NULL, sequence INTEGER NOT NULL, operator_uid INTEGER NOT NULL,
    action TEXT NOT NULL, rationale TEXT, snapshot TEXT NOT NULL,
    UNIQUE(project,experiment,revision,sequence)
)"""


def local_directory():
    # Never accept a repository, environment override or report as a journal location.
    return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve(strict=True) / ".omb-experiments"


def _owner(path, directory):
    s = path.lstat()
    if (
        s.st_uid != os.getuid()
        or s.st_mode & 0o077
        or (not stat.S_ISDIR(s.st_mode) if directory else not stat.S_ISREG(s.st_mode) or s.st_nlink != 1)
    ):
        raise ValueError("state must be private, owned and free of links")


@contextmanager
def private_db(directory, name, application_id, schema, *, write):
    if not write and not os.path.lexists(directory):
        yield None
        return
    if directory.parent.resolve(strict=True) != directory.parent:
        raise ValueError("linked state parent")
    parent = directory.parent.stat()
    if parent.st_uid != os.getuid() or parent.st_mode & 0o022:
        raise ValueError("untrusted state parent")
    if write:
        directory.mkdir(mode=0o700, exist_ok=True)
    _owner(directory, True)
    db = directory / name
    if write:
        try:
            fd = os.open(db, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            pass  # Validate the existing file even when two processes initialize together.
        else:
            os.close(fd)
    if not os.path.lexists(db):
        yield None
        return
    _owner(db, False)
    for suffix in ("-journal", "-wal", "-shm"):
        side = directory / (name + suffix)
        if os.path.lexists(side):
            try:
                _owner(side, False)
            except FileNotFoundError:
                pass  # Concurrent commit removed its rollback journal.
            if suffix != "-journal":
                raise ValueError("unexpected database sidecar")
    url = db.as_uri() + ("?mode=rw" if write else "?mode=ro")
    with closing(sqlite3.connect(url, uri=True, isolation_level=None, timeout=5)) as conn:
        conn.execute("PRAGMA trusted_schema=OFF")
        if not write:
            conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        try:
            app_id = conn.execute("PRAGMA application_id").fetchone()[0]
            if write and app_id == 0 and not conn.execute("SELECT 1 FROM sqlite_schema").fetchone():
                conn.execute(f"PRAGMA application_id={application_id}")
                for statement in schema:
                    conn.execute(statement)
            elif app_id != application_id:
                raise ValueError("unexpected state format")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


def _key(entry):
    return entry["project"], entry["id"], entry["revision"]


def _latest(conn, entry):
    if conn is None:
        return None
    row = conn.execute(
        "SELECT snapshot FROM changes WHERE project=? AND experiment=? AND revision=? "
        "ORDER BY sequence DESC LIMIT 1",
        _key(entry),
    ).fetchone()
    return json.loads(row[0]) if row else None


def _append(conn, entry, state, action, rationale=None):
    conn.execute(
        "INSERT INTO changes(project,experiment,revision,sequence,operator_uid,action,rationale,snapshot) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (
            *_key(entry),
            state["sequence"],
            os.getuid(),
            action,
            rationale,
            json.dumps(state, allow_nan=False, sort_keys=True, separators=(",", ":")),
        ),
    )


def _now():
    return iso(datetime.now(UTC))


class Journal:
    def __init__(self):
        self.directory = local_directory()

    def connection(self, write=False):
        return private_db(self.directory, "journal.sqlite3", APPLICATION_ID, (SCHEMA,), write=write)

    def summaries(self, entries):
        with self.connection() as conn:
            for row in entries:
                state = _latest(conn, row)
                row["local"] = None
                if state:
                    row["local"] = {
                        k: state[k]
                        for k in (
                            "sequence",
                            "triage_due",
                            "local_owner",
                            "priority",
                            "review_at",
                            "decision_due_at",
                            "link_pr",
                            "updated_at",
                        )
                    }
                    row["local"]["choice"] = state["choice"]["action"] if state["choice"] else None

    def inspect(self, entry, *, history=False):
        with self.connection() as conn:
            state = _latest(conn, entry)
            result = {"local": state}
            if history:
                rows = (
                    []
                    if conn is None
                    else conn.execute(
                        "SELECT sequence,action,rationale,snapshot FROM changes "
                        "WHERE project=? AND experiment=? AND revision=? ORDER BY sequence",
                        _key(entry),
                    )
                )
                result["history"] = [
                    {
                        "sequence": i,
                        "action": action,
                        "rationale": rationale,
                        "snapshot": json.loads(snapshot),
                    }
                    for i, action, rationale, snapshot in rows
                ]
            return result

    def reconcile(self, entries, policy, **options):
        if not entries or (
            len(entries) != 1 and any(v is not None and v is not False for v in options.values())
        ):
            raise ValueError("import or start requires one specific experiment")
        with self.connection(write=True) as conn:
            now = _now()
            states, changed = [], 0
            for entry in entries:
                old = _latest(conn, entry)
                state = reconcile(old, entry, policy, now, **options)
                if state != old:
                    action = "start" if options.get("start_calendar") is not None else "reconcile"
                    _append(conn, entry, state, action)
                    changed += 1
                states.append(state)
            return states, changed

    def record(self, entry, policy, **fields):
        with self.connection(write=True) as conn:
            old = _latest(conn, entry)
            state = record(old, entry, policy, _now(), **fields)
            _append(conn, entry, state, fields["action"], fields["rationale"])
            return state
