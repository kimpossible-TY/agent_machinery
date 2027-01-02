"""SQLite WAL state store, transition enforcement, and resource leases for omb-runner."""
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
import json
import os
from pathlib import Path, PurePosixPath
import sqlite3
import time

from . import evolution, harness_capture, review_capture, work_items
from .catalog_schema import json_text
from .sqlite_readonly import open_reader
from .repo_profile import resolve_canonical_repo_root
from .utf8_safe import sanitize_utf8_text, sanitize_utf8_value


def _safe_str(value: str | None) -> str | None:
    return sanitize_utf8_text(value) if isinstance(value, str) else value


def _safe_json(value) -> str:
    return json.dumps(sanitize_utf8_value(value), ensure_ascii=False)


def _safe_context(context: dict) -> dict:
    """Preserve byte-exact review identities and GUI evidence covered by the gate digest."""
    safe = sanitize_utf8_value(context)
    if "merge_gui" in context:
        safe["merge_gui"] = context["merge_gui"]
    checks = (context.get("gate_summary") or {}).get("checks") or {}
    if "merge_gui" in checks:
        safe["gate_summary"]["checks"]["merge_gui"] = checks["merge_gui"]
    steps = context.get("verifier_substeps")
    if isinstance(steps, dict):
        for role, step in steps.items():
            identity = step.get("review_identity") if isinstance(step, dict) else None
            if not isinstance(identity, list) or role not in safe["verifier_substeps"]:
                continue
            for index, value in enumerate(identity):
                if isinstance(value, str):
                    try:
                        value.encode("utf-8", "surrogateescape")
                    except UnicodeEncodeError:
                        continue
                    safe["verifier_substeps"][role]["review_identity"][index] = value
    return safe


TERMINAL_STATES = frozenset({"DONE", "BLOCKED", "FAILED", "CANCELLED"})
PAUSED_STATES = frozenset({"PAUSED_QUOTA", "PAUSED_APPROVAL"})
TERMINAL_OR_PAUSED = TERMINAL_STATES | PAUSED_STATES
ACTIVE_STATES = frozenset({
    "INIT",
    "PLAN_VALIDATED",
    "MODEL_SELECTED",
    "DELIVER_SYNC",
    "DELIVER_PUSH",
    "DELIVER_PREPUSH",
    "EXECUTING",
    "VERIFYING",
    "GATING",
    "DELIVER_PUBLISH",
    "FIX_LOOP",
})

ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "INIT":            {"PAUSED_QUOTA", "PLAN_VALIDATED", "BLOCKED", "FAILED", "CANCELLED"},
    "PLAN_VALIDATED":  {"MODEL_SELECTED", "PAUSED_QUOTA", "PAUSED_APPROVAL", "BLOCKED", "FAILED", "CANCELLED"},
    "MODEL_SELECTED":  {"DELIVER_SYNC", "EXECUTING", "VERIFYING", "PAUSED_APPROVAL", "BLOCKED", "FAILED", "CANCELLED"},
    "DELIVER_SYNC":    {"DELIVER_PREPUSH", "VERIFYING", "FIX_LOOP", "PAUSED_QUOTA", "PAUSED_APPROVAL", "BLOCKED", "FAILED", "CANCELLED"},
    "EXECUTING":       {"DELIVER_PREPUSH", "EXECUTING", "DELIVER_PUSH", "VERIFYING", "GATING", "PAUSED_QUOTA", "PAUSED_APPROVAL", "BLOCKED", "FAILED", "CANCELLED"},
    "DELIVER_PREPUSH": {"DELIVER_PREPUSH", "DELIVER_SYNC", "FIX_LOOP", "PAUSED_APPROVAL", "BLOCKED", "FAILED", "CANCELLED"},
    "DELIVER_PUSH":    {"DELIVER_PREPUSH", "DELIVER_SYNC", "GATING", "PAUSED_APPROVAL", "BLOCKED", "FAILED", "CANCELLED"},
    "VERIFYING":       {"VERIFYING", "GATING", "DELIVER_SYNC", "PAUSED_QUOTA", "PAUSED_APPROVAL", "BLOCKED", "FAILED", "CANCELLED"},
    "GATING":          {"VERIFYING", "DONE", "DELIVER_PUBLISH", "FIX_LOOP", "PAUSED_APPROVAL", "BLOCKED", "FAILED", "CANCELLED"},
    "DELIVER_PUBLISH": {"DELIVER_PUBLISH", "DONE", "DELIVER_SYNC", "PAUSED_APPROVAL", "BLOCKED", "FAILED", "CANCELLED"},
    "FIX_LOOP":        {"EXECUTING", "BLOCKED", "FAILED", "CANCELLED"},
    "PAUSED_QUOTA":    {"INIT", "BLOCKED", "PLAN_VALIDATED", "DELIVER_SYNC", "EXECUTING", "VERIFYING", "PAUSED_APPROVAL", "CANCELLED"},
    "PAUSED_APPROVAL": {"DELIVER_PREPUSH", "BLOCKED", "PLAN_VALIDATED", "MODEL_SELECTED", "DELIVER_SYNC", "DELIVER_PUSH", "EXECUTING", "VERIFYING", "GATING", "DELIVER_PUBLISH", "CANCELLED"},
}

_RUNS_SQL = """
CREATE TABLE IF NOT EXISTS runs (
  run_id                TEXT PRIMARY KEY,
  plan_id               TEXT NOT NULL,
  task_id               TEXT NOT NULL,
  selector_task_id      TEXT,
  bead_id               TEXT,
  repo_root             TEXT NOT NULL,
  canonical_repo_root   TEXT,
  base_sha              TEXT NOT NULL,
  current_sha           TEXT,
  resolved_catalog_sha  TEXT,
  state                 TEXT NOT NULL,
  retry_count           INTEGER NOT NULL DEFAULT 0,
  max_retries           INTEGER NOT NULL DEFAULT 2,
  authorized            INTEGER NOT NULL DEFAULT 0,
  pause_reason          TEXT,
  resume_after          INTEGER,
  owner_pid             INTEGER,
  heartbeat_at          INTEGER,
  context_json          TEXT NOT NULL,
  created_at            INTEGER NOT NULL,
  updated_at            INTEGER NOT NULL
);
"""

SCHEMA_SQL = _RUNS_SQL + """
CREATE TABLE IF NOT EXISTS work_items (
  work_item_id         TEXT NOT NULL PRIMARY KEY CHECK(length(trim(work_item_id)) > 0),
  project_id           TEXT NOT NULL,
  title                TEXT NOT NULL,
  acceptance_json      TEXT NOT NULL,
  created_at           INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS work_item_runs (
  work_item_id         TEXT NOT NULL REFERENCES work_items(work_item_id),
  run_id               TEXT NOT NULL REFERENCES runs(run_id),
  PRIMARY KEY (work_item_id, run_id)
);
CREATE INDEX IF NOT EXISTS idx_work_item_runs_run ON work_item_runs(run_id);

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

CREATE TABLE IF NOT EXISTS spec_successor_grants (
  event_seq INTEGER PRIMARY KEY REFERENCES transition_events(seq) ON DELETE CASCADE,
  payload TEXT NOT NULL,
  revoked_at INTEGER,
  revocation_reason TEXT
);

-- A deletion rotates only the owning project's retention marker. Legacy
-- repo_root keys stay distinct from canonical paths, matching reader scope.
CREATE TABLE IF NOT EXISTS transition_retention (
  canonical INTEGER NOT NULL,
  project_root TEXT NOT NULL,
  marker TEXT NOT NULL,
  PRIMARY KEY (canonical, project_root)
);
CREATE TRIGGER IF NOT EXISTS mark_transition_deletion
AFTER DELETE ON transition_events
BEGIN
  INSERT INTO transition_retention(canonical, project_root, marker)
    SELECT canonical_repo_root IS NOT NULL, COALESCE(canonical_repo_root, repo_root), hex(randomblob(16))
    FROM runs WHERE run_id = OLD.run_id
    ON CONFLICT(canonical, project_root) DO UPDATE SET marker = excluded.marker;
END;

CREATE TABLE IF NOT EXISTS resource_leases (
  resource_key     TEXT PRIMARY KEY,
  run_id           TEXT NOT NULL REFERENCES runs(run_id),
  owner_step       TEXT NOT NULL,
  acquired_at      INTEGER NOT NULL,
  expires_at       INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_runs_state_resume ON runs(state, resume_after);
CREATE INDEX IF NOT EXISTS idx_attempts_run_step ON step_attempts(run_id, step_name, attempt);
"""


class StoreError(RuntimeError):
    pass


class InvalidTransitionError(StoreError):
    pass


class RunNotFoundError(StoreError):
    pass


class StateConflictError(StoreError):
    def __init__(self, actual_state: str):
        super().__init__(f"run_state_changed:{actual_state}")
        self.actual_state = actual_state


class LeaseConflictError(StoreError):
    def __init__(self, conflicts: list[dict]):
        super().__init__("resource_lease_conflict")
        self.conflicts = conflicts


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
    review: review_capture.Binding | None = None


def _sanitize_attempt_record(rec: AttemptRecord) -> AttemptRecord:
    return AttemptRecord(
        step_name=sanitize_utf8_text(rec.step_name),
        attempt=rec.attempt,
        status=sanitize_utf8_text(rec.status),
        started_at=rec.started_at,
        finished_at=rec.finished_at,
        executor=_safe_str(rec.executor),
        profile_id=_safe_str(rec.profile_id),
        model=_safe_str(rec.model),
        quota_group=_safe_str(rec.quota_group),
        cli_session_id=_safe_str(rec.cli_session_id),
        exit_code=rec.exit_code,
        stdout_log_path=_safe_str(rec.stdout_log_path),
        stderr_log_path=_safe_str(rec.stderr_log_path),
        result_json=sanitize_utf8_value(rec.result_json) if rec.result_json is not None else None,
        evidence_sha256=_safe_str(rec.evidence_sha256),
        request_metadata=tuple(sanitize_utf8_value(row) for row in rec.request_metadata),
        review=rec.review,
    )


_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("canonical_repo_root", "TEXT"),
    ("owner_pid", "INTEGER"),
    ("heartbeat_at", "INTEGER"),
)


def _migrate_schema(conn: sqlite3.Connection) -> None:
    existing_cols = {
        row["name"] for row in conn.execute("PRAGMA table_info(runs)").fetchall()
    }
    missing_cols = [
        (col_name, col_type)
        for col_name, col_type in _MIGRATION_COLUMNS
        if col_name not in existing_cols
    ]
    existing_indexes = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'runs'"
        ).fetchall()
    }
    needs_index = (
        "idx_runs_canon_state_sha" not in existing_indexes
        or "idx_runs_repo_root" not in existing_indexes
    )
    has_null_canon = bool(
        missing_cols
        or conn.execute(
            "SELECT 1 FROM runs WHERE canonical_repo_root IS NULL LIMIT 1"
        ).fetchone()
    )
    if not missing_cols and not needs_index and not has_null_canon:
        return

    with transaction(conn):
        if missing_cols:
            # Another opener may have completed the migration while we waited.
            current = {row["name"] for row in conn.execute("PRAGMA table_info(runs)")}
            for col_name, col_type in missing_cols:
                if col_name not in current:
                    conn.execute(f"ALTER TABLE runs ADD COLUMN {col_name} {col_type}")
        conn.execute(
            """
            UPDATE runs
               SET canonical_repo_root = json_extract(context_json, '$.canonical_repo_root')
             WHERE canonical_repo_root IS NULL
               AND json_valid(context_json)
               AND typeof(json_extract(context_json, '$.canonical_repo_root')) = 'text'
               AND length(trim(json_extract(context_json, '$.canonical_repo_root'))) > 0
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_runs_canon_state_sha ON runs(canonical_repo_root, state, current_sha)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_runs_repo_root ON runs(repo_root)"
        )


def connect_snapshot(db_path: Path) -> sqlite3.Connection:
    """Open an exported, atomically replaced snapshot without a journal or sidecars."""
    if db_path.is_symlink():
        raise StoreError("refusing symlink database path")
    conn = sqlite3.connect(f"{db_path.absolute().as_uri()}?mode=ro&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _has_schema(conn: sqlite3.Connection) -> bool:
    """Reject other databases before journal changes and before taking ownership."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1").fetchone():
        return False
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(runs)")}
    if not {"run_id", "state", "context_json", "task_id", "current_sha"} <= columns:
        raise StoreError("not an OMB Runner database")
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
        conn.executescript(SCHEMA_SQL + harness_capture.SCHEMA + work_items.SCHEMA + evolution.SCHEMA)
        _migrate_schema(conn)
        review_capture.install(conn)
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def _row_to_run(row: sqlite3.Row) -> dict:
    data = dict(row)
    data["context"] = json.loads(data.pop("context_json"))
    data["authorized"] = bool(data["authorized"])
    return data


def _resolve_run_canonical_repo_root(repo_root: str, context: dict | None) -> str:
    ctx_canon = (context or {}).get("canonical_repo_root")
    if isinstance(ctx_canon, str) and ctx_canon.strip():
        return ctx_canon.strip()
    return str(resolve_canonical_repo_root(Path(repo_root)))


def register_work_item(
    conn: sqlite3.Connection, *, work_item_id: str, project_id: str,
    title: str, acceptance: list[str], now: int | None = None,
) -> None:
    """Register a PM-supplied identity; retrying identical input is harmless."""
    if not all(isinstance(value, str) and value.strip() for value in (work_item_id, project_id, title)):
        raise StoreError("work_item_id, project_id and title must be non-empty")
    if not isinstance(acceptance, list) or not acceptance or not all(
        isinstance(item, str) and item.strip() for item in acceptance
    ):
        raise StoreError("work item requires non-empty acceptance criteria")
    safe_item = sanitize_utf8_text(work_item_id)
    safe_project = sanitize_utf8_text(project_id)
    safe_title = sanitize_utf8_text(title)
    metadata = (safe_project, safe_title, _safe_json(acceptance))
    with nullcontext() if conn.in_transaction else transaction(conn):
        existing = conn.execute(
            "SELECT project_id, title, acceptance_json FROM work_items WHERE work_item_id = ?",
            (safe_item,),
        ).fetchone()
        if existing is not None:
            if tuple(existing) != metadata:
                raise StoreError(f"conflicting registration for work_item_id: {safe_item}")
            return
        conn.execute(
            "INSERT INTO work_items (work_item_id, project_id, title, acceptance_json, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (safe_item, *metadata, int(time.time()) if now is None else now),
        )


def link_work_item(conn: sqlite3.Connection, work_item_id: str, run_id: str, *, now=None) -> None:
    """Attach an explicitly identified run, including shared verification runs."""
    safe_item = sanitize_utf8_text(work_item_id)
    safe_run_id = sanitize_utf8_text(run_id)
    if not conn.in_transaction:
        with transaction(conn):
            link_work_item(conn, safe_item, safe_run_id, now=now)
        return
    inserted = conn.execute(
        "INSERT INTO work_item_runs (work_item_id, run_id) VALUES (?, ?) "
        "ON CONFLICT(work_item_id, run_id) DO NOTHING",
        (safe_item, safe_run_id),
    )
    work_items.bind(conn, safe_item, safe_run_id)
    if inserted.rowcount:
        harness_capture.append(conn, "work_item.linked", int(time.time()) if now is None else now,
                               {"work_item_id": harness_capture.label(safe_item)}, run_id=safe_run_id)


def _prepush_handoff(parent, child_id, child_context):
    """Only a drained, immutable proposal can be superseded by its pinned successor."""
    ctx = parent["context"]
    stopped = ctx.get("delivery_interruption")
    link = child_context.get("prepush_supplement") or child_context.get("completed_prepush_supplement")
    if not isinstance(stopped, dict) or not isinstance(link, dict) or not isinstance(link.get("pins"), dict):
        return False
    pins = link["pins"]
    generation = ctx.get("delivery_generation")
    return (
        parent["state"] == "DELIVER_PREPUSH" and not parent["owner_pid"] and not parent["heartbeat_at"]
        and parent["authorized"] and parent["retry_count"] == parent["max_retries"] > 0
        and stopped.get("stage") == parent["state"] and stopped.get("state") == "stopped"
        and stopped.get("pending_remote") is False and stopped.get("completed") is False
        and stopped.get("remaining_groups") == 0 and type(generation) is int
        and generation == stopped.get("generation") == pins.get("generation")
        and pins.get("run") == parent["run_id"] and pins.get("base") == parent["base_sha"]
        and pins.get("proposal") == parent["current_sha"] == ctx.get("deliver_pending_push_sha")
        and pins.get("pr") == ctx.get("deliver_pr") and pins.get("repo_id") == ctx.get("delivery_repo_id")
        and link.get("child") == child_id and child_id != parent["run_id"]
        and all(ctx.get(k) == child_context.get(k)
                for k in ("deliver_repository", "deliver_pr", "delivery_repo_id"))
        and type(child_context.get("delivery_generation")) is int
        and child_context["delivery_generation"] > generation
    )


def _guard_delivery(conn, run_id, context, prepush_from):
    # Resume and approval remain possible after a lease expires. Only the
    # authenticated prepush handoff may create its named successor under CAS.
    pending = conn.execute("""
        SELECT * FROM runs WHERE state NOT IN ('DONE','BLOCKED','FAILED','CANCELLED')
          AND json_extract(context_json,'$.deliver_mode') = 1
          AND json_extract(context_json,'$.deliver_repository') = ?
          AND json_extract(context_json,'$.deliver_pr') = ?
    """, (context["deliver_repository"], context["deliver_pr"]))
    for row in pending:
        old = _row_to_run(row)
        if old == prepush_from and _prepush_handoff(old, run_id, context):
            prepush_from = None
            continue
        if old["state"] == "DELIVER_PREPUSH":
            # Keep stopped ancestors byte-for-byte. A second continuation (or
            # a later independent run) sees the already registered successor.
            children = conn.execute("""
                SELECT run_id, context_json FROM runs WHERE authorized = 1 AND (
                    json_extract(context_json,'$.prepush_supplement.pins.run') = ? OR
                    json_extract(context_json,'$.completed_prepush_supplement.pins.run') = ?)
            """, (old["run_id"], old["run_id"]))
            if any(_prepush_handoff(old, c["run_id"], json.loads(c["context_json"])) for c in children):
                continue
        raise StoreError(f"delivery_already_pending:{old['run_id']}")
    if prepush_from is not None:
        raise StoreError("prepush source changed")


def create_run(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    plan_id: str,
    task_id: str,
    repo_root: str,
    base_sha: str,
    context: dict,
    work_item_id: str | None = None,
    prepush_from: dict | None = None,
    authorized: bool = False,
    max_retries: int = 2,
    now: int | None = None,
) -> dict:
    ts = int(time.time()) if now is None else now
    if not run_id or run_id in (".", "..") or Path(run_id).name != run_id or "\0" in run_id:
        raise StoreError("invalid_run_id")
    safe_run_id = sanitize_utf8_text(run_id)
    safe_plan_id = sanitize_utf8_text(plan_id)
    safe_task_id = sanitize_utf8_text(task_id)
    safe_repo_root = sanitize_utf8_text(repo_root)
    safe_base_sha = sanitize_utf8_text(base_sha)
    safe_work_item_id = _safe_str(work_item_id)
    safe_context = _safe_context(context)
    canonical_repo_root = sanitize_utf8_text(_resolve_run_canonical_repo_root(repo_root, safe_context))
    with transaction(conn):
        if safe_context.get("deliver_mode"):
            _guard_delivery(conn, safe_run_id, safe_context, prepush_from)
        if safe_work_item_id is not None:
            display = work_items.bind_display(conn, safe_work_item_id, work_items.planner_display(safe_context))
            safe_context = _safe_context({**safe_context, **display})
        encoded = json_text(safe_context)
        conn.execute(
            """
            INSERT INTO runs (
              run_id, plan_id, task_id, selector_task_id, bead_id,
              repo_root, canonical_repo_root, base_sha, current_sha, resolved_catalog_sha,
              state, retry_count, max_retries, authorized, pause_reason,
              resume_after, owner_pid, heartbeat_at, context_json, created_at, updated_at
            ) VALUES (?, ?, ?, NULL, NULL, ?, ?, ?, ?, NULL, 'INIT', 0, ?, ?, NULL, NULL, NULL, NULL, ?, ?, ?)
            """,
            (
                safe_run_id,
                safe_plan_id,
                safe_task_id,
                safe_repo_root,
                canonical_repo_root,
                safe_base_sha,
                safe_base_sha,
                max_retries,
                int(authorized),
                encoded,
                ts,
                ts,
            ),
        )
        harness_capture.created(conn, safe_run_id, safe_context, ts, canonical_repo_root, safe_base_sha,
                                authorized=authorized, max_retries=max_retries, task=safe_task_id, plan=safe_plan_id)
        if proposal := safe_context.get("evolution_proposal_id"):
            claimed = conn.execute("""
                UPDATE evolution_proposals SET status='approved',delivery_run_id=?,updated_at=?
                WHERE proposal_id=? AND status IN ('ready','approved')
                  AND (delivery_run_id IS NULL OR delivery_run_id IN (
                      SELECT run_id FROM runs WHERE state IN ('FAILED','CANCELLED','BLOCKED')))
            """, (safe_run_id, ts, proposal))
            if not claimed.rowcount:
                raise StoreError("proposal_not_available")
        if safe_work_item_id is not None:
            link_work_item(conn, safe_work_item_id, safe_run_id, now=ts)
    return load_run(conn, safe_run_id)


def record_worker_selection(conn: sqlite3.Connection, run_id: str, index: int) -> None:
    """Publish the rechecked worker before entering the blocking CLI call."""
    with transaction(conn):
        changed = conn.execute(
            "UPDATE runs SET context_json=json_set(context_json, '$.active_candidate_idx', ?) "
            "WHERE run_id=? AND state='EXECUTING'", (index, run_id),
        )
        if changed.rowcount != 1:
            raise InvalidTransitionError("worker no longer executing")


def record_deliver_base_sync(conn: sqlite3.Connection, run_id: str, context: dict) -> None:
    """Persist a trusted push intent or confirmation before waiting for the merge ref."""
    with transaction(conn):
        changed = conn.execute(
            "UPDATE runs SET context_json=? WHERE run_id=? AND state='DELIVER_SYNC'",
            (json_text(context), run_id),
        )
        if changed.rowcount != 1:
            raise InvalidTransitionError("delivery no longer synchronizing")


def load_run(conn: sqlite3.Connection, run_id: str) -> dict:
    safe_run_id = sanitize_utf8_text(run_id)
    row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (safe_run_id,)).fetchone()
    if row is None:
        raise RunNotFoundError(f"unknown run_id: {safe_run_id}")
    return _row_to_run(row)


def list_runs(conn: sqlite3.Connection, *, state: str | None = None) -> list[dict]:
    if state is not None:
        rows = conn.execute(
            "SELECT * FROM runs WHERE state = ? ORDER BY updated_at DESC",
            (sanitize_utf8_text(state),),
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM runs ORDER BY updated_at DESC").fetchall()
    return [_row_to_run(r) for r in rows]


def list_runs_for_canonical_repo(
    conn: sqlite3.Connection,
    canonical_repo_root: str,
    repo_root: str,
) -> list[dict]:
    safe_canon_input = sanitize_utf8_text(canonical_repo_root)
    safe_repo_input = sanitize_utf8_text(repo_root)
    canon_norm = sanitize_utf8_text(str(Path(canonical_repo_root).resolve()))
    repo_norm = sanitize_utf8_text(str(Path(repo_root).resolve()))
    canon_matches = sorted({v for v in (safe_canon_input, canon_norm) if v})
    repo_matches = sorted({v for v in (safe_canon_input, safe_repo_input, canon_norm, repo_norm) if v})
    direct_matches = set(repo_matches)

    seen_ids: set[str] = set()
    matched: list[dict] = []

    # Pre-migration read-only snapshots store canonical paths in context_json.
    # They use the same fallback as unindexed runs without a canonical path.
    has_canonical = any(row[1] == "canonical_repo_root" for row in conn.execute("PRAGMA table_info(runs)"))
    if has_canonical and canon_matches:
        c_ph = ",".join("?" for _ in canon_matches)
        for row in conn.execute(
            f"SELECT * FROM runs WHERE canonical_repo_root IN ({c_ph}) ORDER BY updated_at DESC",
            tuple(canon_matches),
        ).fetchall():
            run = _row_to_run(row)
            seen_ids.add(run["run_id"])
            matched.append(run)

    if repo_matches:
        r_ph = ",".join("?" for _ in repo_matches)
        for row in conn.execute(
            f"SELECT * FROM runs WHERE repo_root IN ({r_ph}) ORDER BY updated_at DESC",
            tuple(repo_matches),
        ).fetchall():
            if row["run_id"] not in seen_ids:
                run = _row_to_run(row)
                seen_ids.add(run["run_id"])
                matched.append(run)

    resolved_cache: dict[str, str] = {}
    fallback = "SELECT * FROM runs"
    if has_canonical:
        fallback += " WHERE canonical_repo_root IS NULL"
    for row in conn.execute(fallback + " ORDER BY updated_at DESC").fetchall():
        if row["run_id"] in seen_ids:
            continue
        run = _row_to_run(row)
        run_repo = run.get("repo_root") or ""
        if run_repo in direct_matches:
            seen_ids.add(run["run_id"])
            matched.append(run)
            continue
        ctx_canon = (run.get("context") or {}).get("canonical_repo_root")
        if isinstance(ctx_canon, str) and ctx_canon.strip():
            if ctx_canon in (canonical_repo_root, canon_norm) or str(Path(ctx_canon).resolve()) == canon_norm:
                seen_ids.add(run["run_id"])
                matched.append(run)
            continue
        if run_repo:
            if run_repo not in resolved_cache:
                resolved_cache[run_repo] = str(resolve_canonical_repo_root(Path(run_repo)))
            if resolved_cache[run_repo] == canon_norm:
                seen_ids.add(run["run_id"])
                matched.append(run)

    matched.sort(key=lambda r: (-int(r.get("updated_at") or 0), r["run_id"]))
    return matched


def list_due_quota_runs(conn: sqlite3.Connection, *, now: int) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM runs WHERE state = 'PAUSED_QUOTA' AND json_valid(context_json) "
        "AND (resume_after IS NULL OR resume_after <= ?) ORDER BY updated_at ASC",
        (now,),
    ).fetchall()
    return [_row_to_run(r) for r in rows]


def list_step_attempts(conn: sqlite3.Connection, run_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM step_attempts WHERE run_id = ? ORDER BY id ASC",
        (sanitize_utf8_text(run_id),),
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
        (sanitize_utf8_text(run_id), sanitize_utf8_text(step_name)),
    ).fetchone()
    return int(row["m"]) + 1


def list_transition_events(conn: sqlite3.Connection, run_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM transition_events WHERE run_id = ? ORDER BY seq ASC",
        (sanitize_utf8_text(run_id),),
    ).fetchall()
    return [dict(r) for r in rows]


def _serialize_result_json(result: dict | None) -> str | None:
    if result is None:
        return None
    safe_result = sanitize_utf8_value(result)
    raw = json.dumps(safe_result, ensure_ascii=False)
    if len(raw.encode("utf-8")) > 65536:
        raw = json.dumps({"truncated": True, "keys": sorted(safe_result.keys())}, ensure_ascii=False)
    return raw


_UNSET = object()


def commit_step(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    next_state: str,
    reason: str,
    context: dict,
    spec_grant: dict | None = None,
    recheck_from: dict | None = None,
    attempt_record: AttemptRecord | None = None,
    attempt_records: list[AttemptRecord] | None = None,
    selector_task_id=_UNSET,
    bead_id=_UNSET,
    repo_root=_UNSET,
    base_sha=_UNSET,
    current_sha=_UNSET,
    expected_run: dict | None = None,
    raise_on_mismatch: bool = False,
    lease_keys: list[str] | None = None,
    lease_ttl_sec: int = 1800,
    lease_conflict: tuple[str, str, str, str | None] | None = None,
    resolved_catalog_sha=_UNSET,
    retry_count=_UNSET,
    pause_reason=_UNSET,
    resume_after=_UNSET,
    authorized=_UNSET,
    now: int | None = None,
) -> dict:
    ts = int(time.time()) if now is None else now
    safe_run_id = sanitize_utf8_text(run_id)
    safe_next_state = sanitize_utf8_text(next_state)
    safe_reason = sanitize_utf8_text(reason)
    safe_context = _safe_context(context)
    encoded_ctx = json_text(safe_context)
    with transaction(conn):
        row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (safe_run_id,)).fetchone()
        if row is None:
            raise RunNotFoundError(f"unknown run_id: {safe_run_id}")
        # Compare under the same BEGIN IMMEDIATE as the transition and release.
        # Another drive may have claimed the run while this caller was queued.
        if expected_run is not None and _row_to_run(row) != expected_run:
            if raise_on_mismatch:
                raise StateConflictError(row["state"])
            return _row_to_run(row)
        from_state = row["state"]
        allowed = ALLOWED_TRANSITIONS.get(from_state, set())
        if recheck_from is not None:
            # No general FIX_LOOP -> approval edge. Only the guarded adoption can park it.
            if not (from_state == "FIX_LOOP" and safe_next_state == "PAUSED_APPROVAL"
                    and safe_reason == pause_reason == "preflight_recheck_required"
                    and safe_context.get("pending_approval_step") == "DELIVER_SYNC"
                    and safe_context.get("pending_preflight_recheck")
                    and retry_count is _UNSET and authorized is _UNSET
                    and _row_to_run(row) == recheck_from):
                raise InvalidTransitionError("repair checkpoint changed before recheck")
        elif safe_next_state not in allowed:
            raise InvalidTransitionError(f"transition {from_state} -> {safe_next_state} is not allowed")
        if lease_keys and safe_next_state not in TERMINAL_OR_PAUSED:
            ok, conflicts = _acquire_leases_in_tx(
                conn,
                run_id=safe_run_id,
                owner_step=safe_next_state,
                resource_keys=lease_keys,
                now=ts,
                ttl_sec=lease_ttl_sec,
            )
            if not ok:
                if lease_conflict is None:
                    raise LeaseConflictError(conflicts)
                # Leave the same transaction owning the paused snapshot. No
                # window between a failed reservation and the approval pause.
                state, reason, pause_reason, pending = lease_conflict
                if state not in allowed or state not in TERMINAL_OR_PAUSED:
                    raise InvalidTransitionError(f"invalid conflict transition {from_state} -> {state}")
                safe_next_state, safe_reason = state, sanitize_utf8_text(reason)
                safe_context = _safe_context(dict(context, pending_approval_step=pending, lease_conflicts=conflicts))
                encoded_ctx = json_text(safe_context)

        records: list[AttemptRecord] = []
        if attempt_record is not None:
            records.append(_sanitize_attempt_record(attempt_record))
        if attempt_records:
            records.extend(_sanitize_attempt_record(r) for r in attempt_records)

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
                    safe_run_id,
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
            (safe_run_id, ts, from_state, safe_next_state, safe_reason, attempt_ids[-1] if attempt_ids else None),
        )

        if spec_grant is not None:
            conn.execute(
                "INSERT INTO spec_successor_grants(event_seq,payload) VALUES (?,?)",
                (event.lastrowid, _safe_json(spec_grant)),
            )
        new_selector_task_id = _safe_str(row["selector_task_id"] if selector_task_id is _UNSET else selector_task_id)
        new_bead_id = _safe_str(row["bead_id"] if bead_id is _UNSET else bead_id)
        new_repo_root = _safe_str(row["repo_root"] if repo_root is _UNSET else str(Path(repo_root).resolve()))
        new_base_sha = _safe_str(row["base_sha"] if base_sha is _UNSET else base_sha)
        new_current_sha = _safe_str(row["current_sha"] if current_sha is _UNSET else current_sha)
        new_resolved_sha = _safe_str(row["resolved_catalog_sha"] if resolved_catalog_sha is _UNSET else resolved_catalog_sha)
        new_retry_count = row["retry_count"] if retry_count is _UNSET else retry_count
        new_pause_reason = _safe_str(
            (None if safe_next_state not in PAUSED_STATES else row["pause_reason"])
            if pause_reason is _UNSET
            else pause_reason
        )
        new_resume_after = (None if safe_next_state not in PAUSED_STATES else row["resume_after"]) if resume_after is _UNSET else resume_after
        new_authorized = row["authorized"] if authorized is _UNSET else int(bool(authorized))
        clear_owner = safe_next_state in TERMINAL_OR_PAUSED
        new_owner_pid = None if clear_owner else row["owner_pid"]
        new_heartbeat_at = None if clear_owner else row["heartbeat_at"]

        conn.execute(
            """
            UPDATE runs SET
              selector_task_id = ?,
              bead_id = ?,
              repo_root = ?,
              base_sha = ?,
              current_sha = ?,
              resolved_catalog_sha = ?,
              state = ?,
              retry_count = ?,
              authorized = ?,
              pause_reason = ?,
              resume_after = ?,
              owner_pid = ?,
              heartbeat_at = ?,
              context_json = ?,
              updated_at = ?
            WHERE run_id = ?
            """,
            (
                new_selector_task_id,
                new_bead_id,
                new_repo_root,
                new_base_sha,
                new_current_sha,
                new_resolved_sha,
                safe_next_state,
                new_retry_count,
                new_authorized,
                new_pause_reason,
                new_resume_after,
                new_owner_pid,
                new_heartbeat_at,
                encoded_ctx,
                ts,
                safe_run_id,
            ),
        )

        harness_capture.transition(
            conn, safe_run_id, safe_context, ts, event.lastrowid, from_state, safe_next_state, safe_reason, records, attempt_ids,
            candidate=new_current_sha, retries=new_retry_count, catalog=new_resolved_sha,
            selector_task=new_selector_task_id, authorized=new_authorized,
        )
        if from_state == "VERIFYING" and safe_context.get("verification_results"):
            results = work_items.eligible_results(safe_context, new_current_sha)
            if results:
                prior_context = json.loads(row["context_json"])
                previous = (
                    prior_context.get("verification_results", {})
                    if isinstance(prior_context, dict) else {}
                )
                if not isinstance(previous, dict):
                    previous = {}
                work_items.record_results(conn, safe_run_id, new_current_sha, records, results, previous, ts,
                                          transition=event.lastrowid)
        if safe_next_state in TERMINAL_OR_PAUSED:
            conn.execute("DELETE FROM resource_leases WHERE run_id = ?", (safe_run_id,))
        if safe_next_state == "DONE" and safe_context.get("evolution_proposal_id"):
            conn.execute("UPDATE evolution_proposals SET status='delivered', updated_at=? "
                         "WHERE delivery_run_id=? AND proposal_id=?", (ts, safe_run_id, safe_context["evolution_proposal_id"]))

    review_capture.record_step(conn, safe_run_id, safe_context, records, attempt_ids, event.lastrowid, ts,
                               safe_next_state in TERMINAL_STATES)
    return load_run(conn, safe_run_id)


def claim_waiting_run(conn, snapshot, *, pid, now, lease_horizon=0, reclaim_dead_owner=False):
    """Claim the unchanged active run before admission, refusing live owners."""
    with transaction(conn):
        current = load_run(conn, snapshot["run_id"])
        owner = current["owner_pid"]
        if (current != snapshot or current["state"] not in ACTIVE_STATES
                or (owner is not None and (not reclaim_dead_owner or is_pid_alive(owner)))):
            return False
        conn.execute("UPDATE runs SET owner_pid=?, heartbeat_at=? WHERE run_id=?",
                     (pid, now, snapshot["run_id"]))
        # resume/approve can own task resources before admission. Keep the
        # normal post-admission lease window, without reviving expired grants.
        if lease_horizon:
            conn.execute("""UPDATE resource_leases SET expires_at=max(expires_at,?)
                            WHERE run_id=? AND expires_at>?""",
                         (now + lease_horizon, snapshot["run_id"], now))
        return True


def release_waiting_run(conn, run_id, pid):
    with transaction(conn):
        conn.execute("UPDATE runs SET owner_pid=NULL, heartbeat_at=NULL WHERE run_id=? AND owner_pid=?",
                     (run_id, pid))


def claim_run_owner(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    pid: int,
    now: int | None = None,
) -> None:
    ts = int(time.time()) if now is None else int(now)
    with transaction(conn):
        current = conn.execute("SELECT owner_pid FROM runs WHERE run_id=?", (sanitize_utf8_text(run_id),)).fetchone()
        if current and is_pid_alive(current["owner_pid"]):
            raise StoreError("run_already_active")
        conn.execute(
            "UPDATE runs SET owner_pid = ?, heartbeat_at = ? WHERE run_id = ?",
            (int(pid), ts, sanitize_utf8_text(run_id)),
        )


def touch_run_heartbeat(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    pid: int,
    now: int | None = None,
) -> bool:
    ts = int(time.time()) if now is None else int(now)
    with transaction(conn):
        cur = conn.execute(
            "UPDATE runs SET heartbeat_at = ? WHERE run_id = ? AND owner_pid = ?",
            (ts, sanitize_utf8_text(run_id), int(pid)),
        )
        return cur.rowcount == 1


def clear_run_owner(conn: sqlite3.Connection, run_id: str) -> None:
    with transaction(conn):
        conn.execute(
            "UPDATE runs SET owner_pid = NULL, heartbeat_at = NULL WHERE run_id = ? AND owner_pid = ?",
            (sanitize_utf8_text(run_id), os.getpid()),
        )


def is_pid_alive(pid: int | None) -> bool:
    if pid is None or isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def is_run_stalled(run: dict, *, now: int, stale_after_sec: int = 300) -> bool:
    if run.get("state") not in ACTIVE_STATES:
        return False
    owner_pid = run.get("owner_pid")
    heartbeat_at = run.get("heartbeat_at")
    updated_at = run.get("updated_at")

    if owner_pid is not None:
        if not is_pid_alive(owner_pid):
            return True
    else:
        if updated_at is not None and (int(now) - int(updated_at)) >= stale_after_sec:
            return True

    if (
        heartbeat_at is not None
        and (int(now) - int(heartbeat_at)) >= stale_after_sec
        and not is_pid_alive(owner_pid)
    ):
        return True
    return False


def build_resource_keys(repo_root: str, write_paths: list[str], resources: list[str]) -> list[str]:
    root = str(Path(repo_root).resolve())
    keys = {f"write:{root}/{rel}" for rel in write_paths}
    keys.update(f"res:{res}" for res in resources)
    return sorted(keys)


def _acquire_leases_in_tx(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    owner_step: str,
    resource_keys: list[str],
    now: int,
    ttl_sec: int,
) -> tuple[bool, list[dict]]:
    if not resource_keys:
        return True, []
    expires_at = now + ttl_sec
    safe_run_id = sanitize_utf8_text(run_id)
    safe_owner_step = sanitize_utf8_text(owner_step)
    requested = {sanitize_utf8_text(k) for k in resource_keys}
    conn.execute("DELETE FROM resource_leases WHERE expires_at <= ?", (now,))
    # Write scopes include descendants even when the directory doesn't exist yet.
    # Compare complete path components, keeping non-file resources exact.
    def write_path(key: str) -> PurePosixPath:
        return PurePosixPath(os.path.normpath(key.removeprefix("write:")))

    writes = {write_path(key) for key in requested if key.startswith("write:")}
    parents = {parent for path in writes for parent in path.parents}
    conflicts = []
    for row in conn.execute(
        "SELECT resource_key, run_id, owner_step, expires_at FROM resource_leases "
        "WHERE run_id != ? ORDER BY resource_key", (safe_run_id,),
    ):
        key = row["resource_key"]
        if key in requested:
            conflicts.append(dict(row))
        elif writes and key.startswith("write:"):
            held = write_path(key)
            if held in writes or held in parents or not writes.isdisjoint(held.parents):
                conflicts.append(dict(row))
    if conflicts:
        return False, conflicts
    for key in sorted(requested):
        conn.execute(
            """
            INSERT OR REPLACE INTO resource_leases (resource_key, run_id, owner_step, acquired_at, expires_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (key, safe_run_id, safe_owner_step, now, expires_at),
        )
    return True, []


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
        return _acquire_leases_in_tx(
            conn,
            run_id=run_id,
            owner_step=owner_step,
            resource_keys=resource_keys,
            now=ts,
            ttl_sec=ttl_sec,
        )


def resume_with_leases(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    expected_run: dict,
    next_state: str,
    reason: str,
    context: dict,
    resource_keys: list[str],
    ttl_sec: int,
    conflict_state: str = "PAUSED_APPROVAL",
    conflict_reason: str = "resource_lease_conflict_on_quota_resume",
    conflict_pause_reason: str = "resource_conflict",
    conflict_pending_step: str | None = None,
    now: int | None = None,
) -> tuple[dict, bool, list[dict]]:
    """Atomically check expected_run, acquire all leases, and transition.

    Returns (run_after, resumed_by_caller, conflicts). Any exception rolls back
    both lease writes and the state transition.
    """
    try:
        row = commit_step(
            conn, run_id, expected_run=expected_run, raise_on_mismatch=True,
            next_state=next_state, reason=reason, context=context,
            lease_keys=resource_keys, lease_ttl_sec=ttl_sec,
            lease_conflict=(conflict_state, conflict_reason, conflict_pause_reason, conflict_pending_step),
            pause_reason=None, resume_after=None, now=now,
        )
    except StateConflictError:
        return load_run(conn, run_id), False, []
    if row["state"] == conflict_state:
        return row, False, row["context"].get("lease_conflicts", [])
    return row, row["state"] == next_state, []


def renew_run_leases(conn, run_id, keys, *, now, ttl_sec, pid: int, state="EXECUTING"):
    """Extend the current owner's unexpired grants."""
    with transaction(conn):
        run = conn.execute("SELECT state,authorized,owner_pid FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if (not run or run["state"] != state or not run["authorized"]
                or run["owner_pid"] is None or run["owner_pid"] != pid):
            return False
        held = {row[0] for row in conn.execute(
            "SELECT resource_key FROM resource_leases WHERE run_id=? AND expires_at>?", (run_id, now)
        )}
        if not held.issuperset(keys):
            return False
        conn.executemany("""UPDATE resource_leases SET expires_at=max(expires_at,?)
                            WHERE run_id=? AND resource_key=?""",
                         [(now + ttl_sec, run_id, key) for key in keys])
        return True


def release_run_leases(conn: sqlite3.Connection, run_id: str) -> int:
    with transaction(conn):
        cur = conn.execute("DELETE FROM resource_leases WHERE run_id = ?", (sanitize_utf8_text(run_id),))
        return cur.rowcount


def release_resource_keys(conn: sqlite3.Connection, run_id: str, resource_keys: list[str]) -> int:
    if not resource_keys:
        return 0
    ordered = sorted({sanitize_utf8_text(k) for k in resource_keys})
    placeholders = ",".join("?" for _ in ordered)
    with transaction(conn):
        cur = conn.execute(
            f"DELETE FROM resource_leases WHERE run_id = ? AND resource_key IN ({placeholders})",
            (sanitize_utf8_text(run_id), *ordered),
        )
        return cur.rowcount


def gc_expired_leases(conn: sqlite3.Connection, *, now: int | None = None) -> int:
    ts = int(time.time()) if now is None else now
    with transaction(conn):
        cur = conn.execute("DELETE FROM resource_leases WHERE expires_at <= ?", (ts,))
        return cur.rowcount
