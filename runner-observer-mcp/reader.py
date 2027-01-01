"""Read-only, scoped reader for the omb-runner SQLite store.

The schema (``runs``, ``step_attempts``, ``transition_events``) is owned by
``runner/src/omb_runner/store.py``.  This module never imports or opens that
store for writing: every connection is a SQLite ``mode=ro`` URI with
``PRAGMA query_only=ON``.

The public surface is deliberately small:

* :class:`ObserverConfig` -- trusted startup configuration (never caller input)
* :class:`Reader` -- ``list_runs``, ``get_run`` and ``list_events``
* :class:`ObserverError` -- stable error codes only
"""
from __future__ import annotations

import base64
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Callable, Iterator

from sqlite_readonly import open_reader

SCHEMA_VERSION = 1

DEFAULT_PAGE_SIZE = 25
MAX_PAGE_SIZE = 100
SNAPSHOT_TTL_SECONDS = 15 * 60
SNAPSHOT_REGISTRY_LIMIT = 32
CALL_BUDGET_SECONDS = 2.0
HEARTBEAT_FRESH_SECONDS = 300
EVIDENCE_TTL_SECONDS = 120
MAX_CURSOR_LENGTH = 8192
MAX_SECRET_SIZE = 4096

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
PAUSED_STATES = frozenset({"PAUSED_QUOTA", "PAUSED_APPROVAL"})
TERMINAL_STATES = frozenset({"DONE", "BLOCKED", "FAILED", "CANCELLED"})
RUN_STATES = ACTIVE_STATES | PAUSED_STATES | TERMINAL_STATES

ATTEMPT_STATUSES = frozenset({
    "ok",
    "blocked",
    "failed",
    "timed_out",
    "needs_input",
    "nonzero_exit",
    "invalid_output",
    "quota_429",
    "auth_error",
    "transient_error",
    "paused",
    "running",
})
VERDICTS = frozenset({"pass", "fail", "blocked", "failed", "unverified", "not_applicable"})

PAUSE_KINDS = {
    "push_uncertain": "input",
    "publication_uncertain": "input",
    "quota_exhausted": "quota",
    "resource_conflict": "resource",
    "verifier_resource_conflict": "resource",
    "worker_needs_input": "input",
    "needs_review": "input",
    "needs_decision": "input",
    "needs_clarification": "input",
    "awaiting_external_gui_verification": "external",
    "needs_input": "input",
    "awaiting_external_verification": "external",
}
AUTHORIZATION_PAUSE_REASONS = frozenset({
    "preflight_recheck_required",
    "prepush_checks_incomplete",
    "spot_budget_approval",
    "needs_approval",
    "dry_run_ready",
    "awaiting_authorization",
    "awaiting_live_gui_authorization",
    "spec_change_requires_approval",
    "control_plane_change_requires_approval",
})
PAUSE_ACTIONS = {
    "preflight_recheck_required": "confirm_preflight_recheck",
    "prepush_checks_incomplete": "retry_prepush_checks",
    "spot_budget_approval": "approve_spot_budget",
    "awaiting_live_gui_authorization": "authorize_live_gui",
    "spec_change_requires_approval": "approve_spec_change",
    "control_plane_change_requires_approval": "approve_control_plane_change",
}
APPROVAL_FIELDS = {
    "approve_spec_change": "pending_spec",
    "approve_control_plane_change": "pending_control_plane",
}

SAFE_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+-]{0,127}$")
MAX_RUN_ID_LENGTH = 151  # Deliver accepts 1 initial character and up to 150 more.
# Ordinary named runs may start with "_" and have internal ASCII spaces.
RUN_ID_RE = re.compile(rf"[A-Za-z0-9_][A-Za-z0-9._: -]{{0,{MAX_RUN_ID_LENGTH - 1}}}(?<! )")
STEP_RE = re.compile(r"^(?:init|model_select|exec|gate|deliver_(?:sync|push|prepush|publish)|trusted_review|verify:[A-Za-z0-9][A-Za-z0-9._-]{0,63}(?::[A-Za-z0-9][A-Za-z0-9._-]{0,63}){0,3})$")
REASON_RE = re.compile(r"^[a-z][a-z0-9_]{0,79}$")
SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
FINGERPRINT_RE = re.compile(r"^[0-9a-f]{64}$")
GENERATION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")

# Columns the observer depends on.  A database that does not have all of them
# is treated as an incompatible schema rather than guessed at.
REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "runs": (
        "run_id",
        "plan_id",
        "task_id",
        "selector_task_id",
        "bead_id",
        "repo_root",
        "canonical_repo_root",
        "base_sha",
        "current_sha",
        "resolved_catalog_sha",
        "state",
        "retry_count",
        "max_retries",
        "authorized",
        "pause_reason",
        "resume_after",
        "owner_pid",
        "heartbeat_at",
        "context_json",
        "created_at",
        "updated_at",
    ),
    "step_attempts": (
        "id",
        "run_id",
        "step_name",
        "attempt",
        "executor",
        "profile_id",
        "model",
        "quota_group",
        "cli_session_id",
        "exit_code",
        "status",
        "stdout_log_path",
        "stderr_log_path",
        "result_json",
        "evidence_sha256",
        "started_at",
        "finished_at",
    ),
    "transition_events": (
        "seq",
        "run_id",
        "at",
        "from_state",
        "to_state",
        "reason",
        "attempt_id",
    ),
}


class ObserverError(Exception):
    """Failure carrying only a stable, documented code."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class ObserverConfig:
    """Trusted local startup configuration.

    ``project_root`` is the canonical repository root.  ``project`` is the
    opaque project label exposed to MCP callers.  The principal is pinned to
    ``Supervisor`` by the contract and cannot be supplied by a caller.
    """

    db_path: Path
    project_root: str
    project: str
    source_generation: str
    cursor_secret: bytes
    principal: str = "Supervisor"

    def __post_init__(self) -> None:
        if not isinstance(self.db_path, Path):
            object.__setattr__(self, "db_path", Path(self.db_path))
        if not isinstance(self.cursor_secret, (bytes, bytearray)):
            raise ValueError("cursor_secret must be bytes")
        if not 32 <= len(self.cursor_secret) <= MAX_SECRET_SIZE:
            raise ValueError("cursor_secret must be at least 32 bytes")
        if not isinstance(self.project_root, str) or not self.project_root.strip():
            raise ValueError("project_root is required")
        if not PROJECT_RE.fullmatch(self.project or ""):
            raise ValueError("project must be a safe label")
        if not GENERATION_RE.fullmatch(self.source_generation or ""):
            raise ValueError("source_generation must be a safe label")
        if self.principal != "Supervisor":
            raise ValueError("principal is pinned to Supervisor")


class Deadline:
    """Per-call compute/busy budget."""

    def __init__(self, monotonic_fn: Callable[[], float], budget: float = CALL_BUDGET_SECONDS):
        self._monotonic = monotonic_fn
        self._budget = float(budget)
        self._start = monotonic_fn()
        self.source_key: str | None = None

    def bind_source(self, reader: Reader) -> None:
        key = reader._source_key()
        if self.source_key is not None and self.source_key != key:
            raise ObserverError("cursor_expired")
        self.source_key = key
        self.check()

    def remaining(self) -> float:
        return max(0.0, self._budget - (self._monotonic() - self._start))

    def expired(self) -> bool:
        return self.remaining() <= 0.0

    def check(self) -> None:
        if self.expired():
            raise ObserverError("deadline_exceeded")


@dataclass(frozen=True)
class _Snapshot:
    snapshot_id: str
    created_at: float
    generation: str
    project: str
    principal: str
    state: str | None
    items: tuple[dict, ...]


def _iso_z(ts: float) -> str:
    return datetime.fromtimestamp(int(ts), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm_path(value: str) -> str:
    return os.path.realpath(os.path.abspath(os.path.expanduser(str(value))))


def _safe_label(value: Any) -> str | None:
    if not isinstance(value, str) or not SAFE_LABEL_RE.fullmatch(value):
        return None
    return value


def _safe_model(value):
    if _safe_label(value):
        return value
    if not isinstance(value, str) or len(value) > 200:
        return None
    parts = value.split("/")
    providers = {"meta", "amazon-bedrock", "opengateway", "openai", "opencode", "anthropic", "google", "deepseek", "xai", "openrouter"}
    return value if len(parts) in (2, 3) and parts[0] in providers and all(_safe_label(p) for p in parts) else None


def _safe_run_id(value: Any) -> str | None:
    if not isinstance(value, str) or not RUN_ID_RE.fullmatch(value):
        return None
    return value


def _safe_sha(value: Any) -> str | None:
    if not isinstance(value, str) or not SHA_RE.fullmatch(value):
        return None
    return value


def _trusted_spec_request(context: dict, row: sqlite3.Row) -> dict:
    """Project the paused worker's request only for this delivery and plan."""
    result = context.get("trusted_result")
    preview = context.get("trusted_preview")
    worker = context.get("trusted_paused_run")
    if not (context.get("deliver_mode") is True and context.get("pending_approval_step") == "VERIFYING"
            and context.get("trusted_exit_code") == 11 and isinstance(worker, str) and worker
            and isinstance(result, dict) and result.get("run_id") == worker
            and result.get("state") == "PAUSED_APPROVAL"
            and result.get("pause_reason") == "spec_change_requires_approval"
            and row["current_sha"]
            and all(result.get(key) == row[key] for key in ("current_sha", "base_sha", "repo_root"))
            and isinstance(preview, dict)
            and all(isinstance(preview.get(key), dict) and result.get(key) == preview[key]
                    for key in ("merge_candidate", "verification_plan"))
            and preview["merge_candidate"].get("candidate_sha") == row["current_sha"]):
        return {}
    item = result
    for key in ("gate_summary", "checks", "protected_spec_paths"):
        item = item.get(key)
        if not isinstance(item, dict):
            return {}
    paths = item.get("paths")
    if (item.get("decision") != "requires_approval" or item.get("approved") is not False
            or not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p for p in paths)):
        return {}
    return {"sha": row["current_sha"], "fingerprint": item.get("fingerprint")}


def _safe_fingerprint(value: Any) -> str | None:
    if not isinstance(value, str) or not FINGERPRINT_RE.fullmatch(value):
        return None
    return value


def _safe_int(value: Any, *, minimum: int = 0, maximum: int | None = None) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < minimum or (maximum is not None and value > maximum):
        return None
    return value


def _safe_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if value in (0, 1) and not isinstance(value, float):
        return bool(value)
    return None


def _safe_reason(value: Any) -> str | None:
    if not isinstance(value, str) or value not in PAUSE_KINDS.keys() | AUTHORIZATION_PAUSE_REASONS:
        return None
    return value


def _reason_code(value: Any) -> str:
    return _safe_reason(value) or "other"


def _pid_alive(pid: Any) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, OverflowError):
        return False


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    pad = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode((value + pad).encode("ascii"))


def _json_loads(raw: Any) -> dict | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _validate_limit(limit: Any) -> int:
    if limit is None:
        return DEFAULT_PAGE_SIZE
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ObserverError("invalid_params")
    # Above the maximum is clamped consistently, never silently treated as
    # "all" and never rejected on one path but accepted on another.
    return min(limit, MAX_PAGE_SIZE)


def _validate_state(state: Any) -> str | None:
    if state is None:
        return None
    if not isinstance(state, str) or state not in RUN_STATES:
        raise ObserverError("invalid_params")
    return state


class Reader:
    """Scoped read-only view over the runner database."""

    def __init__(
        self,
        config: ObserverConfig,
        *,
        time_fn: Callable[[], float] = time.time,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ):
        self.config = config
        self._time = time_fn
        self._monotonic = monotonic_fn
        self._snapshots: OrderedDict[str, _Snapshot] = OrderedDict()

    # ------------------------------------------------------------------ setup
    def _deadline(self) -> Deadline:
        return Deadline(self._monotonic)

    def _now(self) -> float:
        return float(self._time())

    def _observed_at(self) -> str:
        return _iso_z(self._now())

    def _require_project(self, project: Any) -> str:
        if not isinstance(project, str) or project != self.config.project:
            # Do not reveal whether the pinned project exists or what it is.
            raise ObserverError("not_found")
        return project

    def _scope_sql(self) -> tuple[str, tuple[str, ...]]:
        trusted = str(self.config.project_root)
        trusted_norm = _norm_path(trusted)
        sql = (
            "((canonical_repo_root IS NOT NULL AND (canonical_repo_root = ? OR canonical_repo_root = ?)) "
            "OR (canonical_repo_root IS NULL AND repo_root = ?))"
        )
        return sql, (trusted, trusted_norm, trusted)

    # ----------------------------------------------------------------- cursor
    def _sign(self, payload: bytes) -> str:
        return _b64encode(hmac.new(self.config.cursor_secret, payload, hashlib.sha256).digest())

    def _source_key(self) -> str:
        try:
            info = self.config.db_path.stat()
        except OSError:
            raise ObserverError("source_unavailable") from None
        parts = [self.config.source_generation, self.config.principal, self.config.project,
                 self.config.project_root, info.st_dev, info.st_ino]
        return self._sign(json.dumps(parts).encode())

    def event_id(self, seq: int) -> str:
        return self._sign(f"event/{self._source_key()}/{seq}".encode())

    def _encode_cursor(self, payload: dict) -> str:
        payload = {"source_key": self._source_key(), **payload}
        body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        return _b64encode(body) + "." + self._sign(body)

    def _decode_cursor(self, token: Any, *, kind: str) -> dict:
        if not isinstance(token, str) or not token or len(token) > MAX_CURSOR_LENGTH:
            raise ObserverError("cursor_expired")
        if not re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]{43}", token):
            raise ObserverError("cursor_expired")
        body_b64, sig = token.split(".", 1)
        try:
            body = _b64decode(body_b64)
        except (ValueError, TypeError):
            raise ObserverError("cursor_expired")
        if _b64encode(body) != body_b64 or not hmac.compare_digest(self._sign(body), sig):
            raise ObserverError("cursor_expired")
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise ObserverError("cursor_expired")
        if not isinstance(payload, dict):
            raise ObserverError("cursor_expired")
        if (
            payload.get("v") != 1
            or payload.get("source_key") != self._source_key()
            or payload.get("k") != kind
            or payload.get("g") != self.config.source_generation
            or payload.get("p") != self.config.project
            or payload.get("pr") != self.config.principal
        ):
            raise ObserverError("cursor_expired")
        return payload

    # --------------------------------------------------------------- snapshots
    def _prune_snapshots(self, now: float) -> None:
        for snapshot_id, snapshot in list(self._snapshots.items()):
            if now - snapshot.created_at > SNAPSHOT_TTL_SECONDS:
                self._snapshots.pop(snapshot_id, None)

    def _create_snapshot(
        self,
        *,
        now: float,
        state: str | None,
        items: tuple[dict, ...],
    ) -> _Snapshot:
        self._prune_snapshots(now)
        snapshot_id = _b64encode(os.urandom(16))
        snapshot = _Snapshot(
            snapshot_id=snapshot_id,
            created_at=now,
            generation=self.config.source_generation,
            project=self.config.project,
            principal=self.config.principal,
            state=state,
            items=items,
        )
        self._snapshots[snapshot_id] = snapshot
        while len(self._snapshots) > SNAPSHOT_REGISTRY_LIMIT:
            self._snapshots.popitem(last=False)
        return snapshot

    def _load_snapshot(self, snapshot_id: Any, now: float) -> _Snapshot:
        self._prune_snapshots(now)
        snapshot = self._snapshots.get(snapshot_id) if isinstance(snapshot_id, str) else None
        if snapshot is None:
            raise ObserverError("cursor_expired")
        if (
            snapshot.generation != self.config.source_generation
            or snapshot.project != self.config.project
            or snapshot.principal != self.config.principal
            or now - snapshot.created_at > SNAPSHOT_TTL_SECONDS
        ):
            self._snapshots.pop(snapshot.snapshot_id, None)
            raise ObserverError("cursor_expired")
        return snapshot

    # ------------------------------------------------------------------ SQLite
    @contextmanager
    def _connect(self, deadline: Deadline) -> Iterator[sqlite3.Connection]:
        deadline.check()
        path = Path(self.config.db_path).expanduser().absolute()
        if not path.is_file():
            raise ObserverError("source_unavailable")
        timeout = max(0.001, min(deadline.remaining(), CALL_BUDGET_SECONDS))
        try:
            conn = open_reader(path, timeout=timeout)
        except (sqlite3.Error, OSError):
            raise ObserverError("source_unavailable")
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            remaining_ms = max(1, int(min(deadline.remaining(), CALL_BUDGET_SECONDS) * 1000))
            conn.execute(f"PRAGMA busy_timeout={remaining_ms}")
            conn.set_progress_handler(
                lambda: 1 if deadline.expired() else 0,
                1000,
            )
            conn.execute("BEGIN")
            self._check_schema(conn, deadline)
            yield conn
        finally:
            try:
                conn.set_progress_handler(None, 0)
            except sqlite3.Error:
                pass
            conn.close()

    def _check_schema(self, conn: sqlite3.Connection, deadline: Deadline) -> None:
        deadline.check()
        try:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
            tables = {row["name"] for row in rows}
            for table, columns in REQUIRED_COLUMNS.items():
                if table not in tables:
                    raise ObserverError("unsupported_schema")
                present = {
                    row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
                }
                if any(column not in present for column in columns):
                    raise ObserverError("unsupported_schema")
        except ObserverError:
            raise
        except sqlite3.OperationalError as exc:
            self._raise_sqlite(exc, deadline)
        except sqlite3.Error:
            raise ObserverError("source_unavailable")
        deadline.check()

    def _raise_sqlite(self, exc: sqlite3.Error, deadline: Deadline) -> None:
        if "interrupt" in str(exc).lower() or deadline.expired():
            raise ObserverError("deadline_exceeded")
        raise ObserverError("source_unavailable")

    def _fetchall(
        self,
        conn: sqlite3.Connection,
        sql: str,
        params: tuple[Any, ...],
        deadline: Deadline,
    ) -> list[sqlite3.Row]:
        deadline.check()
        try:
            rows = conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            self._raise_sqlite(exc, deadline)
        except sqlite3.Error:
            raise ObserverError("source_unavailable")
        deadline.check()
        return rows

    def _fetchone(
        self,
        conn: sqlite3.Connection,
        sql: str,
        params: tuple[Any, ...],
        deadline: Deadline,
    ) -> sqlite3.Row | None:
        rows = self._fetchall(conn, sql, params, deadline)
        return rows[0] if rows else None

    # ------------------------------------------------------------------- runs
    def _scoped_run_ids(
        self, conn: sqlite3.Connection, deadline: Deadline, state: str | None
    ) -> list[str]:
        scope_sql, scope_params = self._scope_sql()
        sql = f"SELECT run_id, updated_at FROM runs WHERE {scope_sql}"
        params: list[Any] = list(scope_params)
        if state is not None:
            sql += " AND state = ?"
            params.append(state)
        sql += " ORDER BY updated_at DESC, run_id ASC"
        rows = self._fetchall(conn, sql, tuple(params), deadline)
        ordered: list[str] = []
        for row in rows:
            run_id = _safe_run_id(row["run_id"])
            updated_at = _safe_int(row["updated_at"])
            if run_id is None or updated_at is None:
                # Fail closed: malformed rows are not part of a snapshot.
                continue
            ordered.append(run_id)
        return ordered

    def _attempt_rows(
        self, conn: sqlite3.Connection, run_id: str, deadline: Deadline
    ) -> list[sqlite3.Row]:
        return self._fetchall(
            conn,
            "SELECT * FROM step_attempts WHERE run_id = ? ORDER BY id ASC",
            (run_id,),
            deadline,
        )

    def _last_event_rows(
        self, conn: sqlite3.Connection, run_ids: list[str], deadline: Deadline
    ) -> dict[str, sqlite3.Row]:
        if not run_ids:
            return {}
        placeholders = ",".join("?" for _ in run_ids)
        max_rows = self._fetchall(
            conn,
            f"SELECT run_id, MAX(seq) AS max_seq FROM transition_events "
            f"WHERE run_id IN ({placeholders}) GROUP BY run_id",
            tuple(run_ids),
            deadline,
        )
        seqs = [
            _safe_int(row["max_seq"])
            for row in max_rows
            if _safe_int(row["max_seq"]) is not None
        ]
        if not seqs:
            return {}
        placeholders = ",".join("?" for _ in seqs)
        event_rows = self._fetchall(
            conn,
            f"SELECT * FROM transition_events WHERE seq IN ({placeholders})",
            tuple(seqs),
            deadline,
        )
        return {row["run_id"]: row for row in event_rows}

    def _fetch_runs_by_ids(
        self,
        conn: sqlite3.Connection,
        run_ids: list[str],
        deadline: Deadline,
    ) -> dict[str, sqlite3.Row]:
        if not run_ids:
            return {}
        scope_sql, scope_params = self._scope_sql()
        placeholders = ",".join("?" for _ in run_ids)
        rows = self._fetchall(
            conn,
            f"SELECT * FROM runs WHERE run_id IN ({placeholders}) AND {scope_sql}",
            tuple(run_ids) + tuple(scope_params),
            deadline,
        )
        return {row["run_id"]: row for row in rows}

    def list_runs(
        self,
        project: Any,
        state: Any = None,
        cursor: Any = None,
        limit: Any = None,
        *, deadline: Deadline | None = None,
    ) -> dict:
        deadline = deadline or self._deadline()
        observed_at = self._observed_at()
        self._require_project(project)
        deadline.bind_source(self)

        if cursor is not None:
            payload = self._decode_cursor(cursor, kind="runs")
            if payload.get("state") not in (None, *RUN_STATES):
                raise ObserverError("cursor_expired")
            if state is not None and _validate_state(state) != payload.get("state"):
                # A caller may omit the filter and inherit the cursor's, but
                # may not widen, narrow or replace it.
                raise ObserverError("cursor_expired")
            cursor_state = payload.get("state")
            cursor_limit = _validate_limit(payload.get("limit"))
            page_size = _validate_limit(limit) if limit is not None else cursor_limit
            offset = _safe_int(payload.get("offset"), minimum=0)
            if offset is None:
                raise ObserverError("cursor_expired")
            snapshot = self._load_snapshot(payload.get("s"), self._now())
            if snapshot.state != cursor_state:
                raise ObserverError("cursor_expired")
            page = snapshot.items[offset:offset + page_size]
            next_offset = offset + len(page)
            more = next_offset < len(snapshot.items)
            token = self._encode_cursor({**payload, "offset": next_offset, "limit": page_size}) if more else None
            # Revoke rows which no longer belong to the principal without
            # replacing any values in the frozen projection with newer facts.
            with self._connect(deadline) as conn:
                allowed = self._fetch_runs_by_ids(conn, [r["run_id"] for r in page], deadline)
            return self._page(_iso_z(snapshot.created_at), [r for r in page if r["run_id"] in allowed], page_size, more, token, deadline)

        state = _validate_state(state)
        page_size = _validate_limit(limit)
        items = []
        with self._connect(deadline) as conn:
            ids = self._scoped_run_ids(conn, deadline, state)
            for start in range(0, len(ids), 100):
                group = ids[start:start + 100]
                rows = self._fetch_runs_by_ids(conn, group, deadline)
                attempts = {rid: self._attempt_rows(conn, rid, deadline) for rid in group}
                items.extend(self._project_runs(group, rows, attempts, self._last_event_rows(conn, group, deadline), deadline, observed_at))
        more = len(items) > page_size
        token = None
        if more:
            snapshot = self._create_snapshot(now=self._now(), state=state, items=tuple(items))
            token = self._encode_cursor({"source_key": deadline.source_key, "v": 1, "k": "runs", "g": self.config.source_generation,
                "p": project, "pr": self.config.principal, "state": state,
                "s": snapshot.snapshot_id, "offset": page_size, "limit": page_size})
        return self._page(observed_at, items[:page_size], page_size, more, token, deadline)

    def get_run(self, project: Any, run_id: Any, *, deadline: Deadline | None = None) -> dict:
        deadline = deadline or self._deadline()
        observed_at = self._observed_at()
        self._require_project(project)
        deadline.bind_source(self)
        safe_id = _safe_run_id(run_id)
        if safe_id is None:
            raise ObserverError("invalid_params")
        scope_sql, scope_params = self._scope_sql()
        with self._connect(deadline) as conn:
            row = self._fetchone(
                conn,
                f"SELECT * FROM runs WHERE run_id = ? AND {scope_sql}",
                (safe_id, *scope_params),
                deadline,
            )
            if row is None:
                raise ObserverError("not_found")
            attempts = self._attempt_rows(conn, safe_id, deadline)
            last_events = self._last_event_rows(conn, [safe_id], deadline)
        item = self._project_run(
            row,
            attempts,
            last_events.get(safe_id),
            now=self._now(),
        )
        if item is None:
            # A scoped but malformed row fails closed and is indistinguishable
            # from a missing run to the caller.
            raise ObserverError("not_found")
        source = self._source()
        deadline.bind_source(self)
        return {
            "schema_version": SCHEMA_VERSION,
            "source": source,
            "observed_at": observed_at,
            "item": item,
        }

    def _project_runs(
        self,
        page_ids: list[str],
        rows: dict[str, sqlite3.Row],
        attempts: dict[str, list[sqlite3.Row]],
        last_events: dict[str, sqlite3.Row],
        deadline: Deadline,
        observed_at: str,
    ) -> list[dict]:
        now = self._now()
        items: list[dict] = []
        for run_id in page_ids:
            row = rows.get(run_id)
            if row is None:
                continue
            item = self._project_run(
                row,
                attempts.get(run_id, []),
                last_events.get(run_id),
                now=now,
            )
            if item is not None:
                items.append(item)
            deadline.check()
        return items

    def _page(
        self,
        observed_at: str,
        items: list[dict],
        limit: int,
        has_more: bool,
        next_cursor: str | None,
        deadline: Deadline,
    ) -> dict:
        source = self._source()
        deadline.bind_source(self)
        return {
            "schema_version": SCHEMA_VERSION,
            "source": source,
            "observed_at": observed_at,
            "items": items,
            "page": {
                "limit": limit,
                "has_more": has_more,
                "next_cursor": next_cursor,
            },
        }

    def _source(self) -> dict:
        return {
            "generation": self.config.source_generation,
            "project": self.config.project,
        }

    # --------------------------------------------------------------- projection
    def _project_run(
        self,
        row: sqlite3.Row,
        attempts: list[sqlite3.Row],
        last_event: sqlite3.Row | None,
        *,
        now: float,
    ) -> dict | None:
        run_id = _safe_run_id(row["run_id"])
        state = row["state"] if row["state"] in RUN_STATES else None
        plan_id = _safe_label(row["plan_id"])
        task_id = _safe_label(row["task_id"])
        base_sha = _safe_sha(row["base_sha"])
        current_sha = _safe_sha(row["current_sha"]) if row["current_sha"] is not None else None
        resolved_catalog_sha = (
            _safe_sha(row["resolved_catalog_sha"])
            if row["resolved_catalog_sha"] is not None
            else None
        )
        retry_count = _safe_int(row["retry_count"])
        max_retries = _safe_int(row["max_retries"])
        authorized = _safe_bool(row["authorized"])
        created_at = _safe_int(row["created_at"])
        updated_at = _safe_int(row["updated_at"])
        if (
            run_id is None
            or state is None
            or plan_id is None
            or task_id is None
            or base_sha is None
            or retry_count is None
            or max_retries is None
            or authorized is None
            or created_at is None
            or updated_at is None
        ):
            return None
        if row["current_sha"] is not None and current_sha is None:
            return None
        if row["resolved_catalog_sha"] is not None and resolved_catalog_sha is None:
            return None
        raw_selector_id = row["selector_task_id"]
        selector_task_id = _safe_label(raw_selector_id)
        if selector_task_id is None and isinstance(raw_selector_id, str):
            # build_selector_input joins the two validated IDs and its digest.
            prefix = f"{plan_id}:{task_id}:"
            if (len(raw_selector_id) == len(prefix) + 12 and raw_selector_id.startswith(prefix)
                    and re.fullmatch("[0-9a-f]{12}", raw_selector_id[-12:])):
                selector_task_id = raw_selector_id
        bead_id = _safe_label(row["bead_id"]) if row["bead_id"] is not None else None
        if row["bead_id"] is not None and bead_id is None:
            return None
        pause_reason = _safe_reason(row["pause_reason"]) if row["pause_reason"] is not None else None
        if row["pause_reason"] is not None and pause_reason is None:
            # Free text in pause_reason is malformed input; do not display it.
            pause_reason = None
        resume_after = (
            _safe_int(row["resume_after"]) if row["resume_after"] is not None else None
        )
        owner_pid = _safe_int(row["owner_pid"], minimum=1, maximum=2**31-1) if row["owner_pid"] is not None else None
        heartbeat_at = (
            _safe_int(row["heartbeat_at"]) if row["heartbeat_at"] is not None else None
        )
        if row["resume_after"] is not None and resume_after is None:
            return None
        if row["owner_pid"] is not None and owner_pid is None:
            return None
        if row["heartbeat_at"] is not None and heartbeat_at is None:
            return None

        context = _json_loads(row["context_json"]) or {}
        attempt = self._project_latest_attempt(attempts, context)
        selection = self._project_selection(attempts)
        verdict = self._project_verdict(attempts, context)
        last = self._project_event(last_event)
        pause = self._project_pause(
            row=row,
            state=state,
            reason=pause_reason,
            occurrence=last["seq"] if last and last["to_state"] == state else None,
            context=context,
            attempts=attempts,
        )
        liveness = self._liveness(
            state=state,
            owner_pid=owner_pid,
            heartbeat_at=heartbeat_at,
            attempt=attempt,
            now=now,
        )

        merge = context.get("merge_candidate")
        candidate = _safe_sha(merge.get("candidate_sha")) if isinstance(merge, dict) else current_sha
        if pause and (pause_reason == "push_uncertain" or (
                pause.get("action") in APPROVAL_FIELDS
                and context.get("pending_approval_step") in ("DELIVER_PUSH", "DELIVER_PREPUSH"))):
            # This approval concerns the unpushed repair, never the old merge.
            candidate = _safe_sha(context.get("deliver_pending_push_sha"))
            if pause_reason == "push_uncertain" and context.get("pending_approval_step") == "DELIVER_SYNC":
                sync = context.get("deliver_base_sync")
                if isinstance(sync, dict):
                    candidate = _safe_sha(sync.get("new_head")) or candidate
        item: dict[str, Any] = {
            "run_id": run_id,
            "plan_id": plan_id,
            "task_id": task_id,
            "state": state,
            "retry_count": retry_count,
            "max_retries": max_retries,
            "authorized": authorized,
            "base_sha": base_sha,
            "current_sha": current_sha,
            "candidate_sha": candidate,
            "resolved_catalog_sha": resolved_catalog_sha,
            "created_at": created_at,
            "updated_at": updated_at,
            "liveness": liveness,
            "heartbeat_at": heartbeat_at,
            "heartbeat_age_seconds": int(now) - heartbeat_at if heartbeat_at is not None else None,
            "resume_after": resume_after,
            "selection": selection,
            "execution": attempt,
            "attempts": [entry for row in attempts if (entry := self._project_latest_attempt([row], context)) is not None],
            "verdict": verdict,
            "pause": pause,
            "last_event": last,
        }
        interruption = context.get("delivery_interruption")
        if (context.get("deliver_mode") is True and isinstance(interruption, dict)
                and state in ("EXECUTING", "VERIFYING", "DELIVER_PREPUSH", "DELIVER_PUBLISH")
                and interruption.get("stage") == state and owner_pid is None
                and interruption.get("state") in ("stopped", "stopping")
                and interruption.get("completed") is False
                and _safe_bool(interruption.get("pending_remote")) is not None
                and _safe_int(interruption.get("at")) is not None
                and _safe_int(interruption.get("remaining_groups")) is not None
                and _safe_int(interruption.get("generation"), minimum=1) is not None
                and interruption["generation"] == _safe_int(context.get("delivery_generation"))):
            item["delivery_interruption"] = {k: interruption[k] for k in (
                "stage", "generation", "remaining_groups", "pending_remote", "state", "at", "completed")}
            item["liveness"] = "stale"
        if selector_task_id is not None:
            item["selector_task_id"] = selector_task_id
        if bead_id is not None:
            item["bead_id"] = bead_id
        if state == "DONE":
            item["recorded_sha"] = current_sha
            item["coverage"] = self._project_coverage(context, current_sha)
            gate = context.get("gate_summary")
            if isinstance(gate, dict) and isinstance(gate.get("passed"), bool):
                item["gate_passed"] = gate["passed"]
        return item

    def _project_latest_attempt(
        self, attempts: list[sqlite3.Row], context: dict
    ) -> dict | None:
        if not attempts:
            return None
        row = attempts[-1]
        step = row["step_name"]
        if not isinstance(step, str) or not STEP_RE.fullmatch(step):
            return None
        if step == "model_select":
            # Selection is shown separately; model_select never claims an
            # execution model or verdict.
            return None
        attempt_number = _safe_int(row["attempt"])
        status = row["status"]
        started_at = _safe_int(row["started_at"])
        finished_at = (
            _safe_int(row["finished_at"]) if row["finished_at"] is not None else None
        )
        if (
            attempt_number is None
            or status not in ATTEMPT_STATUSES
            or started_at is None
            or (row["finished_at"] is not None and finished_at is None)
        ):
            return None
        executor = _safe_label(row["executor"]) if row["executor"] is not None else None
        profile_id = _safe_label(row["profile_id"]) if row["profile_id"] is not None else None
        model = _safe_model(row["model"]) if row["model"] is not None else None
        quota_group = (
            _safe_label(row["quota_group"]) if row["quota_group"] is not None else None
        )
        if row["executor"] is not None and executor is None:
            return None
        if row["profile_id"] is not None and profile_id is None:
            return None
        if row["quota_group"] is not None and quota_group is None:
            return None
        exit_code = row["exit_code"]
        if exit_code is not None and (
            isinstance(exit_code, bool) or not isinstance(exit_code, int)
        ):
            return None
        stage = step
        return {
            "stage": stage,
            "step_name": step,
            "attempt": attempt_number,
            "executor": executor,
            "profile_id": profile_id,
            "model": model,
            "quota_group": quota_group,
            "status": status,
            "exit_code": exit_code,
            "started_at": started_at,
            "finished_at": finished_at,
            "open": finished_at is None,
        }

    def _project_selection(self, attempts: list[sqlite3.Row]) -> dict | None:
        for row in reversed(attempts):
            if row["step_name"] != "model_select":
                continue
            profile_id = (
                _safe_label(row["profile_id"]) if row["profile_id"] is not None else None
            )
            model = _safe_model(row["model"]) if row["model"] is not None else None
            quota_group = (
                _safe_label(row["quota_group"])
                if row["quota_group"] is not None
                else None
            )
            if row["profile_id"] is not None and profile_id is None:
                return None
            if row["quota_group"] is not None and quota_group is None:
                return None
            status = row["status"]
            if status not in ATTEMPT_STATUSES:
                return None
            return {
                "stage": "model_select",
                "state": "selected" if status == "ok" else "planned",
                "profile_id": profile_id,
                "model": model,
                "quota_group": quota_group,
            }
        return None

    def _project_verdict(
        self, attempts: list[sqlite3.Row], context: dict
    ) -> dict | None:
        if not attempts:
            return None
        row = attempts[-1]
        step = row["step_name"]
        if not isinstance(step, str):
            return None
        if step.startswith("verify:"):
            if row["finished_at"] is None:
                # An open attempt cannot borrow an older recorded verdict.
                return self._verdict_from_record(_json_loads(row["result_json"]))
            _, role, *substeps = step.split(":")
            results = context.get("verification_results")
            record = results.get(role) if isinstance(results, dict) else None
            if not isinstance(record, dict):
                # A finder or isolated worker is not the final authority for its role.
                if substeps:
                    return None
                record = _json_loads(row["result_json"])
            return self._verdict_from_record(record)
        if step == "gate":
            if row["finished_at"] is None:
                return self._verdict_from_record(_json_loads(row["result_json"]))
            gate = context.get("gate_summary")
            if isinstance(gate, dict) and isinstance(gate.get("passed"), bool):
                return {
                    "verdict": "pass" if gate["passed"] else "failed",
                    "checked_sha": None,
                }
            return None
        if step == "exec":
            return self._verdict_from_record(_json_loads(row["result_json"]))
        return None

    def _verdict_from_record(self, record: Any) -> dict | None:
        if not isinstance(record, dict):
            return None
        verdict = record.get("verdict")
        if not isinstance(verdict, str) or verdict not in VERDICTS:
            return None
        checked_sha = (
            _safe_sha(record.get("checked_sha"))
            if record.get("checked_sha") is not None
            else None
        )
        if record.get("checked_sha") is not None and checked_sha is None:
            return None
        result: dict[str, Any] = {"verdict": verdict, "checked_sha": checked_sha}
        unverified = record.get("unverified_items")
        if isinstance(unverified, list):
            result["unverified_count"] = len(unverified)
        return result

    def _project_event(self, row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        seq = _safe_int(row["seq"])
        run_id = _safe_run_id(row["run_id"])
        at = _safe_int(row["at"])
        from_state = row["from_state"]
        to_state = row["to_state"]
        if (
            seq is None
            or run_id is None
            or at is None
            or from_state not in RUN_STATES
            or to_state not in RUN_STATES
        ):
            return None
        attempt_id = (
            _safe_int(row["attempt_id"]) if row["attempt_id"] is not None else None
        )
        if row["attempt_id"] is not None and attempt_id is None:
            return None
        return {
            "seq": seq,
            "run_id": run_id,
            "at": at,
            "from_state": from_state,
            "to_state": to_state,
            "reason_code": _reason_code(row["reason"]),
            "attempt_id": attempt_id,
        }

    def _project_pause(
        self,
        *,
        row: sqlite3.Row,
        state: str,
        reason: str | None,
        occurrence: int | None,
        context: dict,
        attempts: list[sqlite3.Row],
    ) -> dict | None:
        if state not in PAUSED_STATES:
            return None
        kind = PAUSE_KINDS.get(reason or "", "authorization" if reason in AUTHORIZATION_PAUSE_REASONS else "unknown")
        actionable = state == "PAUSED_APPROVAL" and kind == "authorization" and occurrence is not None
        action = PAUSE_ACTIONS.get(reason, "approve_run") if actionable else None
        pause: dict[str, Any] = {
            "reason": reason,
            "kind": kind,
            "occurrence": occurrence,
            "actionable": actionable,
            "action": action,
            "requires_evidence": actionable,
        }
        if reason == "awaiting_live_gui_authorization":
            background = self._background_gui_attempt(attempts)
            pause["gui"] = {
                "background_status": background.get("status") if background else None,
                "background_verdict": background.get("verdict") if background else None,
                "deferred_case_count": self._deferred_case_count(context),
                "pending_real_screen_permission": True,
                "may_change_foreground_focus": True,
                "gui_pass": False,
            }
        if field := APPROVAL_FIELDS.get(PAUSE_ACTIONS.get(reason)):
            pending = context.get(field + "_approval")
            if field == "pending_spec" and "trusted_paused_run" in context:
                pending = _trusted_spec_request(context, row)
            pending = pending if isinstance(pending, dict) else {}
            pending_sha = _safe_sha(pending.get("sha")) if pending.get("sha") is not None else None
            fingerprint = (
                _safe_fingerprint(pending.get("fingerprint"))
                if pending.get("fingerprint") is not None
                else None
            )
            pause[field] = {
                "sha": pending_sha,
                "fingerprint": fingerprint,
                "requires_approval": True,
            }
        return pause

    def _background_gui_attempt(self, attempts: list[sqlite3.Row]) -> dict | None:
        for row in reversed(attempts):
            if row["step_name"] != "verify:gui-background":
                continue
            status = row["status"] if row["status"] in ATTEMPT_STATUSES else None
            record = _json_loads(row["result_json"])
            verdict = record.get("verdict") if isinstance(record, dict) else None
            if not isinstance(verdict, str) or verdict not in VERDICTS:
                verdict = None
            return {"status": status, "verdict": verdict}
        return None

    def _deferred_case_count(self, context: dict) -> int:
        deferred = context.get("gui_deferred_cases")
        if not isinstance(deferred, list):
            return 0
        return sum(1 for item in deferred if _safe_label(item) is not None)

    def _project_coverage(self, context: dict, recorded_sha: str | None) -> dict:
        roles: list[str] = []
        raw_roles = context.get("verification_roles")
        if isinstance(raw_roles, list):
            for item in raw_roles:
                label = _safe_label(item)
                if label is not None and label not in roles:
                    roles.append(label)
        specs = context.get("verification_specs")
        if isinstance(specs, list):
            for spec in specs:
                if isinstance(spec, dict):
                    label = _safe_label(spec.get("role"))
                    if label is not None and label not in roles:
                        roles.append(label)
        results = context.get("verification_results")
        results = results if isinstance(results, dict) else {}
        for key in results:
            label = _safe_label(key)
            if label is not None and label not in roles:
                roles.append(label)
        verdicts: dict[str, str] = {}
        missing: list[str] = []
        for role in roles:
            record = results.get(role)
            verdict = record.get("verdict") if isinstance(record, dict) else None
            checked_raw = record.get("checked_sha") if isinstance(record, dict) else None
            checked_sha = _safe_sha(checked_raw) if checked_raw is not None else None
            checked_valid = checked_raw is None or checked_sha is not None
            if (
                isinstance(verdict, str) and verdict in VERDICTS
                and checked_valid
                and not (
                    checked_sha is not None
                    and recorded_sha is not None
                    and checked_sha != recorded_sha
                )
            ):
                verdicts[role] = verdict
            else:
                missing.append(role)
        return {
            "role_count": len(roles),
            "recorded_count": len(verdicts),
            "verdicts": verdicts,
            "missing_verdicts": missing,
            # "complete" never means "all tests passed": it only means every
            # expected role has a recorded verdict.
            "complete": bool(roles) and not missing,
        }

    def _liveness(
        self,
        *,
        state: str,
        owner_pid: int | None,
        heartbeat_at: int | None,
        attempt: dict | None,
        now: float,
    ) -> str:
        if state in TERMINAL_STATES:
            return "historical"
        if state in PAUSED_STATES:
            return "paused"
        if state not in ACTIVE_STATES:
            return "unknown"
        if owner_pid is None:
            return "unknown"
        if not _pid_alive(owner_pid):
            return "stale"
        if heartbeat_at is None:
            return "unknown"
        age = int(now) - heartbeat_at
        if age < 0 or age >= HEARTBEAT_FRESH_SECONDS:
            return "unknown"
        if attempt is None or not attempt.get("open"):
            return "unknown"
        if not self._attempt_matches_state(state, attempt.get("step_name")):
            return "unknown"
        return "running"

    @staticmethod
    def _attempt_matches_state(state: str, step: Any) -> bool:
        if state == "DELIVER_SYNC":
            return step == "deliver_sync"
        if state == "DELIVER_PREPUSH":
            return step == "deliver_prepush"
        if state == "DELIVER_PUSH":
            return step == "deliver_push"
        if state == "DELIVER_PUBLISH":
            return step == "deliver_publish"
        if state == "EXECUTING" or state == "FIX_LOOP":
            return step == "exec"
        if state == "VERIFYING":
            return isinstance(step, str) and (step == "trusted_review" or step.startswith("verify:"))
        if state == "GATING":
            return step == "gate"
        if state == "MODEL_SELECTED":
            return step == "model_select"
        if state in ("INIT", "PLAN_VALIDATED"):
            return step == "init"
        return False

    # ----------------------------------------------------------------- events
    def transition_watermark(self) -> int:
        """Latest transition visible to this project, for local pairing only."""
        deadline = self._deadline()
        deadline.bind_source(self)
        scope, params = self._scope_sql()
        with self._connect(deadline) as conn:
            row = self._fetchone(conn, "SELECT COALESCE(MAX(e.seq), 0) AS seq "
                                 f"FROM transition_events e JOIN runs r USING(run_id) WHERE {scope}",
                                 params, deadline)
            return row["seq"]

    def list_events(
        self,
        project: Any,
        after: Any = None,
        limit: Any = None,
        *, deadline: Deadline | None = None,
    ) -> dict:
        deadline = deadline or self._deadline()
        observed_at = self._observed_at()
        self._require_project(project)
        deadline.bind_source(self)

        payload = None
        if isinstance(after, str):
            payload = self._decode_cursor(after, kind="events")
            after_seq = 0
            cursor_limit = _validate_limit(payload.get("limit"))
            page_size = _validate_limit(limit) if limit is not None else cursor_limit
        elif after is None:
            after_seq = 0
            page_size = _validate_limit(limit)
        elif isinstance(after, bool) or not isinstance(after, int) or after < 0:
            raise ObserverError("invalid_params")
        else:
            after_seq = after
            page_size = _validate_limit(limit)

        scope_sql, scope_params = self._scope_sql()
        with self._connect(deadline) as conn:
            tracker = self._fetchone(conn,
                "SELECT COUNT(*) AS n FROM sqlite_master WHERE "
                "(type='table' AND name='transition_retention') OR "
                "(type='trigger' AND name='mark_transition_deletion' AND tbl_name='transition_events')",
                (), deadline)
            if tracker["n"] != 2:
                raise ObserverError("unsupported_schema")
            markers = self._fetchall(conn,
                "SELECT canonical, project_root, marker FROM transition_retention WHERE "
                "(canonical=1 AND project_root IN (?,?)) OR (canonical=0 AND project_root=?) "
                "ORDER BY canonical, project_root", scope_params, deadline)
            retention = self._sign(json.dumps([tuple(row) for row in markers]).encode())
            if payload is not None and payload.get("retention") != retention:
                raise ObserverError("cursor_expired")
            anchor = payload.get("anchor") if payload else None
            if anchor:
                matches = self._fetchall(conn,
                    f"SELECT e.seq FROM transition_events e JOIN runs r USING(run_id) WHERE (e.at=? OR ? IS NULL) AND {scope_sql}",
                    (anchor["at"], anchor["at"], *scope_params), deadline)
                for match in matches:
                    if self.event_id(match["seq"]) == anchor["id"]:
                        after_seq = match["seq"]
                        break
                else:
                    raise ObserverError("cursor_expired")
            elif after_seq:
                marker = self._fetchone(conn, f"SELECT at FROM transition_events JOIN runs USING(run_id) WHERE seq=? AND {scope_sql}",
                                        (after_seq, *scope_params), deadline)
                if marker is None:
                    raise ObserverError("cursor_expired")
                anchor = {"at": _safe_int(marker["at"]), "id": self.event_id(after_seq)}
            tail_sql = f"FROM transition_events e JOIN runs r USING(run_id) WHERE e.seq > ? AND {scope_sql}"
            tail_params = (after_seq, *scope_params)
            if payload and payload.get("remaining"):
                # Appends may extend the tail. Every previously observed
                # scoped row must still precede the original high-water mark.
                saved_last = self._fetchone(conn, "SELECT e.seq " + tail_sql +
                    " ORDER BY e.seq LIMIT 1 OFFSET ?", (*tail_params, payload["remaining"] - 1), deadline)
                if not saved_last or self.event_id(saved_last["seq"]) != payload["last_id"]:
                    raise ObserverError("cursor_expired")
            stats = self._fetchone(conn, "SELECT COUNT(*) AS total, MAX(e.seq) AS last " + tail_sql, tail_params, deadline)
            rows = self._fetchall(
                conn,
                f"SELECT e.* FROM transition_events e JOIN runs r ON r.run_id = e.run_id "
                f"WHERE e.seq > ? AND {scope_sql} ORDER BY e.seq ASC LIMIT ?",
                (after_seq, *scope_params, page_size + 1),
                deadline,
            )
        has_more = len(rows) > page_size
        rows = rows[:page_size]
        items = [item for item in (self._project_event(row) for row in rows) if item]
        if rows:
            row = rows[-1]
            anchor = {"at": _safe_int(row["at"]), "id": self.event_id(row["seq"])}
        next_cursor = self._encode_cursor({
            "v": 1,
            "k": "events",
            "retention": retention,
            "source_key": deadline.source_key,
            "g": self.config.source_generation,
            "p": self.config.project,
            "pr": self.config.principal,
            "anchor": anchor,
            "remaining": stats["total"] - len(rows),
            "last_id": self.event_id(stats["last"]) if has_more else None,
            "limit": page_size,
        })
        return self._page(observed_at, items, page_size, has_more, next_cursor, deadline)
