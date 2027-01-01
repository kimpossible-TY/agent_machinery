"""SQLite WAL state store, strict transition invariants, and resource leases for math-runner."""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sqlite3
import time
from threading import Event, Thread

from . import harness_capture
from .catalog_schema import json_text
from .sqlite_readonly import open_reader

ALL_STATES = frozenset({
    "INIT",
    "SCOPE_VALIDATED",
    "MODEL_SELECTED",
    "AUTHORING",
    "GATING",
    "ARCHITECT_REWRITE",
    "SCOPED_FIX_LOOP",
    "PAUSED_QUOTA",
    "PAUSED_APPROVAL",
    "DONE",
    "BLOCKED",
    "FAILED",
    "CANCELLED",
})
TERMINAL_STATES = frozenset({"DONE", "BLOCKED", "FAILED", "CANCELLED"})
PAUSED_STATES = frozenset({"PAUSED_QUOTA", "PAUSED_APPROVAL"})
TERMINAL_OR_PAUSED = TERMINAL_STATES | PAUSED_STATES

# Hard invariant: AUTHORING -> DONE, ARCHITECT_REWRITE -> DONE, and SCOPED_FIX_LOOP -> DONE
# are strictly forbidden. Every run MUST pass a fresh GATING checkpoint after the latest edit.
FORBIDDEN_SKIP_TRANSITIONS: frozenset[tuple[str, str]] = frozenset({
    ("AUTHORING", "DONE"),
    ("ARCHITECT_REWRITE", "DONE"),
    ("SCOPED_FIX_LOOP", "DONE"),
})

ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "INIT": {"SCOPE_VALIDATED", "BLOCKED", "FAILED"},
    "SCOPE_VALIDATED": {"MODEL_SELECTED", "PAUSED_QUOTA", "PAUSED_APPROVAL", "BLOCKED", "FAILED"},
    "MODEL_SELECTED": {
        "AUTHORING", "GATING", "ARCHITECT_REWRITE", "SCOPED_FIX_LOOP",
        "PAUSED_QUOTA", "PAUSED_APPROVAL", "BLOCKED", "FAILED",
    },
    "AUTHORING": {
        "AUTHORING",
        "GATING",
        "PAUSED_QUOTA",
        "PAUSED_APPROVAL",
        "BLOCKED",
        "FAILED",
    },
    "GATING": {
        "GATING",
        "DONE",
        "ARCHITECT_REWRITE",
        "SCOPED_FIX_LOOP",
        "PAUSED_QUOTA",
        "BLOCKED",
        "FAILED",
    },
    "ARCHITECT_REWRITE": {
        "ARCHITECT_REWRITE",
        "GATING",
        "PAUSED_QUOTA",
        "PAUSED_APPROVAL",
        "BLOCKED",
        "FAILED",
        "CANCELLED",
    },
    "SCOPED_FIX_LOOP": {
        "SCOPED_FIX_LOOP",
        "GATING",
        "PAUSED_QUOTA",
        "PAUSED_APPROVAL",
        "BLOCKED",
        "FAILED",
    },
    "PAUSED_QUOTA": {
        "SCOPE_VALIDATED",
        "AUTHORING",
        "GATING",
        "ARCHITECT_REWRITE",
        "SCOPED_FIX_LOOP",
        "PAUSED_APPROVAL",
        "CANCELLED",
    },
    "PAUSED_APPROVAL": {
        "PAUSED_APPROVAL",
        "SCOPE_VALIDATED",
        "MODEL_SELECTED",
        "AUTHORING",
        "GATING",
        "ARCHITECT_REWRITE",
        "SCOPED_FIX_LOOP",
        "CANCELLED",
    },
}
VALID_TRANSITIONS = ALLOWED_TRANSITIONS

_RUNS_SQL = """
CREATE TABLE IF NOT EXISTS runs (
  run_id                 TEXT PRIMARY KEY,
  target_file            TEXT NOT NULL,
  repo_root              TEXT NOT NULL,
  scope_mode             TEXT NOT NULL,
  base_sha256            TEXT NOT NULL,
  current_sha256         TEXT NOT NULL,
  verified_gate_sha256   TEXT,
  selector_task_id       TEXT,
  resolved_catalog_sha   TEXT,
  state                  TEXT NOT NULL,
  retry_count            INTEGER NOT NULL DEFAULT 0,
  max_retries            INTEGER NOT NULL DEFAULT 2,
  authorized             INTEGER NOT NULL DEFAULT 0,
  pause_reason           TEXT,
  resume_after           INTEGER,
  context_json           TEXT NOT NULL,
  created_at             INTEGER NOT NULL,
  updated_at             INTEGER NOT NULL
);
"""

SCHEMA_SQL = _RUNS_SQL + """
CREATE TABLE IF NOT EXISTS step_attempts (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id           TEXT NOT NULL REFERENCES runs(run_id),
  step_name        TEXT NOT NULL,
  attempt          INTEGER NOT NULL,
  executor         TEXT,
  profile_id       TEXT,
  model            TEXT,
  quota_group      TEXT,
  cli_session_id   TEXT,
  exit_code        INTEGER,
  status           TEXT NOT NULL,
  stdout_log_path  TEXT,
  stderr_log_path  TEXT,
  result_json      TEXT,
  evidence_sha256  TEXT,
  started_at       INTEGER NOT NULL,
  finished_at      INTEGER
);

CREATE TABLE IF NOT EXISTS transition_events (
  seq              INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id           TEXT NOT NULL REFERENCES runs(run_id),
  at               INTEGER NOT NULL,
  from_state       TEXT NOT NULL,
  to_state         TEXT NOT NULL,
  reason           TEXT NOT NULL,
  attempt_id       INTEGER REFERENCES step_attempts(id)
);

CREATE TABLE IF NOT EXISTS resource_leases (
  resource_key     TEXT PRIMARY KEY,
  run_id           TEXT NOT NULL REFERENCES runs(run_id),
  owner_step       TEXT NOT NULL,
  acquired_at      INTEGER NOT NULL,
  expires_at       INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_mruns_state_resume ON runs(state, resume_after);
CREATE INDEX IF NOT EXISTS idx_mattempts_run_step ON step_attempts(run_id, step_name, attempt);
"""


class StoreError(RuntimeError):
    pass


class InvalidTransitionError(StoreError):
    pass


class StaleRunError(InvalidTransitionError):
    """A paused run changed after the caller selected it."""


class LeaseConflictError(StoreError):
    def __init__(self, conflicts):
        super().__init__("target is already in use")
        self.conflicts = conflicts


class RunNotFoundError(StoreError):
    pass


@dataclass(frozen=True)
class AttemptRecord:
    step_name: str
    attempt: int
    status: str
    started_at: int
    finished_at: int
    executor: str | None = None
    profile_id: str | None = None
    model: str | None = None
    quota_group: str | None = None
    cli_session_id: str | None = None
    exit_code: int | None = None
    stdout_log_path: str | None = None
    stderr_log_path: str | None = None
    result_json: dict | None = None
    evidence_sha256: str | None = None
    request_metadata: tuple[dict, ...] = ()


def _has_schema(conn: sqlite3.Connection) -> bool:
    """Reject other databases before journal changes and before taking ownership."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1").fetchone():
        return False
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(runs)")}
    if not {"run_id", "state", "context_json", "target_file", "current_sha256"} <= columns:
        raise StoreError("not a Math Runner database")
    return True


def _enable_wal(conn: sqlite3.Connection) -> None:
    # Two first writers can both hold read locks. SQLite may return BUSY
    # immediately for a journal upgrade even with a busy timeout installed.
    deadline = time.monotonic() + 5
    while True:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY or time.monotonic() >= deadline:
                raise
            time.sleep(0.02)
            _has_schema(conn)


def connect(db_path: Path, *, read_only: bool = False) -> sqlite3.Connection:
    if db_path.is_symlink():
        raise StoreError("refusing symlink database path")
    if read_only:
        if not db_path.is_file():
            raise StoreError("database does not exist or is not a regular file")
        conn = open_reader(db_path)
    else:
        db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not db_path.exists():
            try:
                fd = os.open(db_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                if db_path.is_symlink() or not db_path.is_file():
                    raise StoreError("database path must be a regular file")
            else:
                os.close(fd)
        conn = sqlite3.connect(db_path, timeout=35, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        if read_only:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
        initialized = _has_schema(conn)
        if read_only:
            return conn
        _enable_wal(conn)
        conn.execute("PRAGMA foreign_keys=ON")
        if not initialized:
            # Both runners have a runs table. The first writer determines its
            # type, even when two different runners initially saw an empty DB.
            with transaction(conn):
                if not _has_schema(conn):
                    conn.execute(_RUNS_SQL)
        conn.executescript(SCHEMA_SQL + harness_capture.SCHEMA)
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _row_to_run(row: sqlite3.Row) -> dict:
    data = dict(row)
    data["context"] = json.loads(data.pop("context_json"))
    data["authorized"] = bool(data["authorized"])
    return data


def create_run(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    target_file: str,
    repo_root: str,
    scope_mode: str,
    base_sha256: str,
    context: dict,
    authorized: bool = False,
    max_retries: int = 2,
    now: int | None = None,
) -> dict:
    ts = int(time.time()) if now is None else now
    encoded = json_text(context)
    with transaction(conn):
        conn.execute(
            """
            INSERT INTO runs (
              run_id, target_file, repo_root, scope_mode,
              base_sha256, current_sha256, verified_gate_sha256,
              selector_task_id, resolved_catalog_sha,
              state, retry_count, max_retries, authorized, pause_reason,
              resume_after, context_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, NULL, 'INIT', 0, ?, ?, NULL, NULL, ?, ?, ?)
            """,
            (
                run_id,
                target_file,
                repo_root,
                scope_mode,
                base_sha256,
                base_sha256,
                max_retries,
                int(bool(authorized)),
                encoded,
                ts,
                ts,
            ),
        )
        harness_capture.created(conn, run_id, context, ts, repo_root, base_sha256,
                                authorized=authorized, max_retries=max_retries, scope=scope_mode,
                                target=str(target_file))
    return load_run(conn, run_id)


def load_run(conn: sqlite3.Connection, run_id: str) -> dict:
    row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    if row is None:
        raise RunNotFoundError(f"unknown run_id: {run_id}")
    return _row_to_run(row)


def load_latest_run(conn: sqlite3.Connection) -> dict:
    row = conn.execute("SELECT * FROM runs ORDER BY updated_at DESC, rowid DESC LIMIT 1").fetchone()
    if row is None:
        raise RunNotFoundError("no runs recorded in database")
    return _row_to_run(row)


def list_runs(
    conn: sqlite3.Connection,
    *,
    state: str | None = None,
    active_only: bool = False,
) -> list[dict]:
    if state is not None:
        rows = conn.execute(
            "SELECT * FROM runs WHERE state = ? ORDER BY updated_at DESC, rowid DESC",
            (state,),
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM runs ORDER BY updated_at DESC, rowid DESC").fetchall()
    out = [_row_to_run(r) for r in rows]
    if active_only:
        out = [r for r in out if r["state"] not in TERMINAL_STATES]
    return out


def list_due_quota_runs(conn: sqlite3.Connection, *, now: int) -> list[dict]:
    rows = conn.execute(
        """
        SELECT * FROM runs
        WHERE state = 'PAUSED_QUOTA' AND (resume_after IS NULL OR resume_after <= ?)
        ORDER BY updated_at ASC
        """,
        (now,),
    ).fetchall()
    return [_row_to_run(r) for r in rows]


def list_step_attempts(conn: sqlite3.Connection, run_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM step_attempts WHERE run_id = ? ORDER BY id ASC",
        (run_id,),
    ).fetchall()
    out = []
    for r in rows:
        item = dict(r)
        item["result"] = json.loads(item.pop("result_json")) if item.get("result_json") else None
        out.append(item)
    return out


def next_attempt_number(conn: sqlite3.Connection, run_id: str, step_name: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(attempt), 0) AS m FROM step_attempts WHERE run_id = ? AND step_name = ?",
        (run_id, step_name),
    ).fetchone()
    return int(row["m"]) + 1


def list_transition_events(conn: sqlite3.Connection, run_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM transition_events WHERE run_id = ? ORDER BY seq ASC",
        (run_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def _serialize_result_json(result: dict | None) -> str | None:
    if result is None:
        return None
    raw = json_text(result)
    if len(raw.encode("utf-8", "surrogateescape")) > 65536:
        raw = json_text({"truncated": True, "keys": sorted(result.keys())})
    return raw


_UNSET = object()


def commit_step(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    next_state: str,
    reason: str,
    context: dict,
    attempt_record: AttemptRecord | None = None,
    attempt_records: list[AttemptRecord] | None = None,
    selector_task_id=_UNSET,
    base_sha256=_UNSET,
    current_sha256=_UNSET,
    verified_gate_sha256=_UNSET,
    resolved_catalog_sha=_UNSET,
    retry_count=_UNSET,
    pause_reason=_UNSET,
    resume_after=_UNSET,
    authorized=_UNSET,
    now: int | None = None,
    now_fn=None,
    required_lease: tuple[str, str] | None = None,
    commit_guard=None,
    expected_run: dict | None = None,
    resume_lease: tuple[str, int] | None = None,
) -> dict:
    encoded_ctx = json_text(context)
    with transaction(conn):
        def _current_ts() -> int:
            if now_fn is not None:
                return int(now_fn())
            return int(time.time()) if now is None else now

        def _check_required_lease() -> None:
            if required_lease is None:
                return
            key, owner_step = required_lease
            lease_now = _current_ts()
            if conn.execute(
                """SELECT 1 FROM resource_leases
                   WHERE resource_key = ? AND run_id = ? AND owner_step = ? AND expires_at > ?""",
                (key, run_id, owner_step, lease_now),
            ).fetchone() is None:
                raise LeaseLost("Target lease lost")

        ts = _current_ts()
        _check_required_lease()
        row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            raise RunNotFoundError(f"unknown run_id: {run_id}")
        if expected_run is not None and _row_to_run(row) != expected_run:
            raise StaleRunError("run changed while paused; check status again")
        from_state = row["state"]
        # A long check can finish after another run acquired the manuscript.
        # Verify its original claim under the same write lock as the result.
        if (required_lease is None and from_state in ("GATING", "AUTHORING", "ARCHITECT_REWRITE", "SCOPED_FIX_LOOP")
                and next_state not in ("BLOCKED", "FAILED") and context.get("execution_lease_step")):
            key, = build_target_lease_keys(row["target_file"], canonical=True)
            required_lease = key, context["execution_lease_step"]
            _check_required_lease()
        if next_state not in ALL_STATES:
            raise InvalidTransitionError(f"unknown target state {next_state!r}")
        if (from_state, next_state) in FORBIDDEN_SKIP_TRANSITIONS:
            raise InvalidTransitionError(
                f"forbidden skip transition {from_state} -> {next_state}: must pass fresh GATING"
            )
        allowed = VALID_TRANSITIONS.get(from_state, set())
        if next_state not in allowed:
            raise InvalidTransitionError(f"transition {from_state} -> {next_state} is not allowed")

        if resume_lease is not None:
            owner, ttl = resume_lease
            keys = build_target_lease_keys(row["target_file"])
            ok, conflicts = _claim_leases(conn, run_id, owner, keys, ts, ttl)
            if not ok:
                raise LeaseConflictError(conflicts)

        new_current_sha = row["current_sha256"] if current_sha256 is _UNSET else current_sha256
        new_verified_sha = (
            row["verified_gate_sha256"] if verified_gate_sha256 is _UNSET else verified_gate_sha256
        )
        if commit_guard is not None:
            commit_guard()
            _check_required_lease()
            ts = _current_ts()

        # Enforce hard invariant at DB commit level: DONE requires GATING source state
        # AND a fresh passing gate matching current_sha256.
        if next_state == "DONE":
            if from_state != "GATING":
                raise InvalidTransitionError(
                    f"DONE may only be reached from GATING (attempted from {from_state})"
                )
            if not new_verified_sha or new_verified_sha != new_current_sha:
                raise InvalidTransitionError(
                    "DONE requires verified_gate_sha256 equal to current_sha256"
                )

        records: list[AttemptRecord] = []
        if attempt_record is not None:
            records.append(attempt_record)
        if attempt_records:
            records.extend(attempt_records)

        attempt_ids = []
        for rec in records:
            cur = conn.execute(
                """
                INSERT INTO step_attempts (
                  run_id, step_name, attempt, executor, profile_id, model, quota_group,
                  cli_session_id, exit_code, status, stdout_log_path, stderr_log_path,
                  result_json, evidence_sha256, started_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    rec.step_name,
                    rec.attempt,
                    rec.executor,
                    rec.profile_id,
                    rec.model,
                    rec.quota_group,
                    rec.cli_session_id,
                    rec.exit_code,
                    rec.status,
                    rec.stdout_log_path,
                    rec.stderr_log_path,
                    _serialize_result_json(rec.result_json),
                    rec.evidence_sha256,
                    rec.started_at,
                    rec.finished_at,
                ),
            )
            attempt_ids.append(cur.lastrowid)

        event = conn.execute(
            """
            INSERT INTO transition_events (run_id, at, from_state, to_state, reason, attempt_id)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (run_id, ts, from_state, next_state, reason, attempt_ids[-1] if attempt_ids else None),
        )

        new_selector_task_id = row["selector_task_id"] if selector_task_id is _UNSET else selector_task_id
        new_base_sha = row["base_sha256"] if base_sha256 is _UNSET else base_sha256
        new_resolved_sha = (context.get("resolved_catalog_sha", row["resolved_catalog_sha"])
                            if resolved_catalog_sha is _UNSET else resolved_catalog_sha)
        new_retry_count = row["retry_count"] if retry_count is _UNSET else retry_count
        # Only paused states own a pause reason and cooldown. Terminal states
        # must not carry a stale Pause line in status output.
        if next_state not in PAUSED_STATES:
            new_pause_reason = None
            new_resume_after = None
        else:
            new_pause_reason = row["pause_reason"] if pause_reason is _UNSET else pause_reason
            new_resume_after = row["resume_after"] if resume_after is _UNSET else resume_after
        new_authorized = row["authorized"] if authorized is _UNSET else int(bool(authorized))

        conn.execute(
            """
            UPDATE runs SET
              selector_task_id = ?,
              base_sha256 = ?,
              current_sha256 = ?,
              verified_gate_sha256 = ?,
              resolved_catalog_sha = ?,
              state = ?,
              retry_count = ?,
              authorized = ?,
              pause_reason = ?,
              resume_after = ?,
              context_json = ?,
              updated_at = ?
            WHERE run_id = ?
            """,
            (
                new_selector_task_id,
                new_base_sha,
                new_current_sha,
                new_verified_sha,
                new_resolved_sha,
                next_state,
                new_retry_count,
                new_authorized,
                new_pause_reason,
                new_resume_after,
                encoded_ctx,
                ts,
                run_id,
            ),
        )

        harness_capture.transition(
            conn, run_id, context, ts, event.lastrowid, from_state, next_state, reason, records, attempt_ids,
            candidate=new_current_sha, retries=new_retry_count, catalog=new_resolved_sha,
            selector_task=new_selector_task_id, authorized=new_authorized, verified=new_verified_sha,
        )
        if next_state in TERMINAL_OR_PAUSED:
            conn.execute("DELETE FROM resource_leases WHERE run_id = ?", (run_id,))

    return load_run(conn, run_id)


def build_target_lease_keys(target_file: str, *, canonical: bool = False) -> list[str]:
    path = target_file if canonical else str(Path(target_file).resolve())
    return [f"write:{path}"]


def acquire_leases(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    owner_step: str,
    resource_keys: list[str],
    now: int | None = None,
    ttl_sec: int = 1800,
) -> tuple[bool, list[dict]]:
    if not resource_keys:
        return True, []
    ts = int(time.time()) if now is None else now
    with transaction(conn):
        return _claim_leases(conn, run_id, owner_step, resource_keys, ts, ttl_sec)


def _claim_leases(conn, run_id, owner_step, resource_keys, ts, ttl_sec):
    """The caller holds the write transaction, including the paused-run check."""
    expires_at = ts + ttl_sec
    ordered_keys = sorted(set(resource_keys))
    placeholders = ",".join("?" for _ in ordered_keys)
    conn.execute("DELETE FROM resource_leases WHERE expires_at <= ?", (ts,))
    conflicts = conn.execute(
        f"""
        SELECT resource_key, run_id, owner_step, expires_at
        FROM resource_leases
        WHERE resource_key IN ({placeholders}) AND run_id != ?
        """,
        (*ordered_keys, run_id),
    ).fetchall()
    # Workers snapshot and can roll back the entire repository. Even
    # different target files must not be edited under an overlapping
    # snapshot. Check under the same write lock as a fresh or resumed claim.
    if not conflicts and any(key.startswith("write:") for key in ordered_keys):
        roots = conn.execute(
            """SELECT l.resource_key, l.run_id, l.owner_step, l.expires_at,
                      other.repo_root AS theirs, current.repo_root AS ours
               FROM resource_leases l JOIN runs other ON other.run_id = l.run_id
               JOIN runs current ON current.run_id = ?
               WHERE l.run_id != ? AND l.resource_key LIKE 'write:%'""",
            (run_id, run_id),
        )
        for row in roots:
            ours, theirs = Path(row["ours"]), Path(row["theirs"])
            if ours.is_relative_to(theirs) or theirs.is_relative_to(ours):
                conflicts.append({k: row[k] for k in ("resource_key", "run_id", "owner_step", "expires_at")})
    if conflicts:
        return False, [dict(c) for c in conflicts]
    for key in ordered_keys:
        conn.execute(
            """
            INSERT OR REPLACE INTO resource_leases (resource_key, run_id, owner_step, acquired_at, expires_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (key, run_id, owner_step, ts, expires_at),
        )
    return True, []


def renew_lease(conn: sqlite3.Connection, *, resource_key: str, run_id: str, owner_step: str,
                now: int, ttl_sec: int) -> bool:
    """Extend a lease only while its current owner still holds it."""
    updated = conn.execute(
        """UPDATE resource_leases SET expires_at = MAX(expires_at, ?)
           WHERE resource_key = ? AND run_id = ? AND owner_step = ? AND expires_at > ?""",
        (now + ttl_sec, resource_key, run_id, owner_step, now),
    )
    return updated.rowcount == 1


class LeaseLost(InvalidTransitionError):
    pass


class TargetLease:
    """Keep an exclusive manuscript lease during work outside the database."""

    def __init__(self, conn, config, run, now_fn, *, owner_step):
        self.owner_step = owner_step
        self.conn = conn
        self.config = config
        self.run_id = run["run_id"]
        self.now = now_fn
        # The bound path is already canonical. Resolve it only during
        # binding so a later editor save cannot move us to a different key.
        self.key, = build_target_lease_keys(run["target_file"], canonical=True)
        self.lost = Event()

    def acquire(self):
        ok, _ = acquire_leases(self.conn, run_id=self.run_id, owner_step=self.owner_step,
                               resource_keys=[self.key], now=int(self.now()),
                               ttl_sec=self.config.default_lease_ttl_sec)
        if not ok:
            raise LeaseLost("Target lease lost")

    def renew(self, conn):
        if self.lost.is_set() or not renew_lease(
                conn, resource_key=self.key, run_id=self.run_id, owner_step=self.owner_step,
                now=int(self.now()), ttl_sec=self.config.default_lease_ttl_sec):
            self.lost.set()
            raise LeaseLost("Target lease lost")

    @contextmanager
    def fenced(self):
        # Serialize filesystem mutations with acquisition by other runs.
        with transaction(self.conn):
            self.renew(self.conn)
            yield

    @contextmanager
    def heartbeat(self):
        stop = Event()

        def maintain():
            interval = self.config.default_lease_ttl_sec / 4
            while not stop.wait(interval):
                try:
                    with closing(connect(self.config.db_path)) as conn:
                        with transaction(conn):
                            self.renew(conn)
                except LeaseLost:
                    return
                except (OSError, sqlite3.Error):
                    # Retry transient DB access failures. Both publication
                    # and rollback still verify ownership under the DB lock.
                    continue

        worker = Thread(target=maintain, name="math-target-lease")
        worker.start()
        try:
            yield
        finally:
            stop.set()
            worker.join()


def gc_expired_leases(conn: sqlite3.Connection, *, now: int | None = None) -> int:
    ts = int(time.time()) if now is None else now
    with transaction(conn):
        cur = conn.execute("DELETE FROM resource_leases WHERE expires_at <= ?", (ts,))
        return cur.rowcount
