"""Durable per-run / per-PR repair-budget reservations in the caller's SQLite DB.

Storage layer only: no model calls, no state-machine transitions, no approval
or publication decisions.  The caller (a trusted, in-process policy layer)
supplies every authorization assertion explicitly; this module never invents
one.  See ``runner/REVIEW_BUDGET.md`` for the contract.

Semantics mirror the pure ``Budget`` model in ``review_decision.py``
(awaiting integration on its branch): a new reservation decrements the run
remaining and the PR remaining by one each, a retransmission of the same
reservation decrements nothing, and a PR limit changes only through an
explicit, authorized, version-bound amendment.  This module is standalone
and imports nothing from ``review_decision`` (absent on this branch).
"""

from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum

__all__ = [
    "AmendmentResult",
    "AmendmentStatus",
    "BudgetExhaustedError",
    "BudgetNotInitializedError",
    "ConflictError",
    "CorruptStateError",
    "InvalidReservationError",
    "ReservationResult",
    "ReservationStatus",
    "ReviewBudgetError",
    "ScopeConflictError",
    "StaleVersionError",
    "UnauthorizedError",
    "UnboundRunError",
    "BudgetSnapshot",
    "SqliteScope",
    "amend_pr_limit",
    "ensure_schema",
    "get_budget",
    "initialize_pr_budget",
    "initialize_run_budget",
    "list_reservations",
]

SQLITE_INT_MAX = 2**63 - 1

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS review_budget_prs (
  repo_id           TEXT NOT NULL,
  pr_number         INTEGER NOT NULL CHECK (pr_number >= 1),
  pr_limit_initial  INTEGER NOT NULL CHECK (pr_limit_initial >= 0),
  pr_remaining      INTEGER NOT NULL CHECK (pr_remaining >= 0),
  state_version     INTEGER NOT NULL CHECK (state_version >= 1),
  created_at        INTEGER NOT NULL,
  updated_at        INTEGER NOT NULL,
  PRIMARY KEY (repo_id, pr_number)
);
CREATE TABLE IF NOT EXISTS review_budget_runs (
  repo_id            TEXT NOT NULL,
  pr_number          INTEGER NOT NULL,
  run_id             TEXT NOT NULL,
  run_limit_initial  INTEGER NOT NULL CHECK (run_limit_initial >= 0),
  run_remaining      INTEGER NOT NULL CHECK (run_remaining >= 0),
  policy_id          TEXT,
  bound_pr_version   INTEGER NOT NULL CHECK (bound_pr_version >= 1),
  state_version      INTEGER NOT NULL CHECK (state_version >= 1),
  created_at         INTEGER NOT NULL,
  updated_at         INTEGER NOT NULL,
  PRIMARY KEY (repo_id, pr_number, run_id),
  FOREIGN KEY (repo_id, pr_number)
    REFERENCES review_budget_prs (repo_id, pr_number)
);
CREATE TABLE IF NOT EXISTS review_budget_reservations (
  seq                INTEGER PRIMARY KEY AUTOINCREMENT,
  repo_id            TEXT NOT NULL,
  pr_number          INTEGER NOT NULL,
  run_id             TEXT NOT NULL,
  request_id         TEXT NOT NULL,
  pr_request_id      TEXT NOT NULL,
  base_sha           TEXT NOT NULL,
  head_sha           TEXT NOT NULL,
  policy_id          TEXT NOT NULL,
  run_remaining_after INTEGER NOT NULL CHECK (run_remaining_after >= 0),
  pr_remaining_after  INTEGER NOT NULL CHECK (pr_remaining_after >= 0),
  run_version_after   INTEGER NOT NULL CHECK (run_version_after >= 1),
  pr_version_after    INTEGER NOT NULL CHECK (pr_version_after >= 1),
  created_at         INTEGER NOT NULL,
  UNIQUE (repo_id, pr_number, pr_request_id),
  UNIQUE (repo_id, pr_number, request_id),
  FOREIGN KEY (repo_id, pr_number, run_id)
    REFERENCES review_budget_runs (repo_id, pr_number, run_id)
);
CREATE TABLE IF NOT EXISTS review_budget_amendments (
  seq                 INTEGER PRIMARY KEY AUTOINCREMENT,
  repo_id             TEXT NOT NULL,
  pr_number           INTEGER NOT NULL,
  change_id           TEXT NOT NULL,
  pr_remaining_before INTEGER NOT NULL CHECK (pr_remaining_before >= 0),
  pr_remaining_after  INTEGER NOT NULL CHECK (pr_remaining_after >= 0),
  pr_version_before   INTEGER NOT NULL CHECK (pr_version_before >= 1),
  pr_version_after    INTEGER NOT NULL CHECK (pr_version_after >= 1),
  created_at          INTEGER NOT NULL,
  UNIQUE (repo_id, pr_number, change_id),
  FOREIGN KEY (repo_id, pr_number)
    REFERENCES review_budget_prs (repo_id, pr_number)
);
CREATE TABLE IF NOT EXISTS review_budget_deliveries (
  seq                INTEGER PRIMARY KEY AUTOINCREMENT,
  repo_id            TEXT NOT NULL,
  pr_number          INTEGER NOT NULL,
  request_id         TEXT NOT NULL,
  pr_request_id      TEXT NOT NULL,
  created_at         INTEGER NOT NULL,
  UNIQUE (repo_id, pr_number, request_id),
  FOREIGN KEY (repo_id, pr_number, pr_request_id)
    REFERENCES review_budget_reservations (repo_id, pr_number, pr_request_id)
);
CREATE INDEX IF NOT EXISTS idx_review_budget_res_pr
  ON review_budget_reservations (repo_id, pr_number, seq);
"""

_CORE_TABLES = (
    "review_budget_prs",
    "review_budget_runs",
    "review_budget_reservations",
    "review_budget_amendments",
)
_TABLES = _CORE_TABLES + ("review_budget_deliveries",)


class ReviewBudgetError(RuntimeError):
    """Base for all budget-store failures. Never implies permission."""


class InvalidReservationError(ReviewBudgetError, ValueError):
    """Malformed identity, integer, timestamp or argument type."""


class ScopeConflictError(ReviewBudgetError):
    """The fixed scope / bound run values do not match the stored ones."""


class ConflictError(ReviewBudgetError):
    """An identifier was reused with different bound inputs."""


class BudgetNotInitializedError(ReviewBudgetError):
    """The PR scope has no explicitly initialized budget."""


class UnboundRunError(ReviewBudgetError):
    """The run is not bound to this PR scope."""


class UnauthorizedError(ReviewBudgetError):
    """``authorized`` was not exactly ``True``; nothing was charged."""


class StaleVersionError(ReviewBudgetError):
    """Expected state version does not match the stored version."""


class BudgetExhaustedError(ReviewBudgetError):
    """Run or PR remaining is zero for a genuinely new reservation."""


class CorruptStateError(ReviewBudgetError):
    """Stored rows violate the invariants; never treated as permission."""


def _identity(value, name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise InvalidReservationError(f"invalid {name}")
    return value


def _int_value(value, name: str, *, minimum: int) -> int:
    # ``type(...) is int`` rejects bool, float and str look-alikes.
    if type(value) is not int or value < minimum or value > SQLITE_INT_MAX:
        raise InvalidReservationError(f"invalid {name}")
    return value


def _now(now: int | None) -> int:
    if now is None:
        return int(time.time())
    return _int_value(now, "now", minimum=0)


def _require_authorized(authorized) -> None:
    if authorized is not True:
        raise UnauthorizedError("explicit authorized=True is required")


@dataclass(frozen=True)
class SqliteScope:
    """Fixed trust scope: a repository identity plus a positive PR number."""

    repo_id: str
    pr_number: int

    def __post_init__(self) -> None:
        _identity(self.repo_id, "repo_id")
        _int_value(self.pr_number, "pr_number", minimum=1)


def _scope_parts(scope, repo_id, pr_number) -> tuple[str, int]:
    if scope is not None:
        if repo_id is not None or pr_number is not None:
            raise InvalidReservationError("pass either scope or repo_id/pr_number, not both")
        if not isinstance(scope, SqliteScope):
            raise InvalidReservationError("invalid scope")
        return scope.repo_id, scope.pr_number
    if repo_id is None or pr_number is None:
        raise InvalidReservationError("repo_id and pr_number are required")
    return _identity(repo_id, "repo_id"), _int_value(pr_number, "pr_number", minimum=1)


@dataclass(frozen=True)
class BudgetSnapshot:
    repo_id: str
    pr_number: int
    pr_remaining: int
    pr_version: int
    pr_limit_initial: int
    run_id: str | None = None
    run_remaining: int | None = None
    run_version: int | None = None
    run_limit_initial: int | None = None
    reservations: tuple[str, ...] = ()
    amendments: tuple[tuple[str, int], ...] = ()

    @property
    def exhausted(self) -> bool:
        return self.pr_remaining == 0 or (
            self.run_remaining is not None and self.run_remaining == 0
        )


class ReservationStatus(StrEnum):
    RESERVED = "reserved"
    DUPLICATE = "duplicate"


class AmendmentStatus(StrEnum):
    APPLIED = "applied"
    DUPLICATE = "duplicate"


@dataclass(frozen=True)
class ReservationResult:
    status: ReservationStatus
    snapshot: BudgetSnapshot
    request_id: str
    pr_request_id: str

    @property
    def duplicate(self) -> bool:
        return self.status is ReservationStatus.DUPLICATE


@dataclass(frozen=True)
class AmendmentResult:
    status: AmendmentStatus
    snapshot: BudgetSnapshot
    change_id: str

    @property
    def duplicate(self) -> bool:
        return self.status is AmendmentStatus.DUPLICATE


_SAVEPOINT = "review_budget_sp"


@contextmanager
def _atomic(conn: sqlite3.Connection):
    """Run inside the caller's transaction, or in our own BEGIN IMMEDIATE.

    Inside a caller transaction (e.g. the one ``store.commit_step`` opens)
    we only use a SAVEPOINT: we never COMMIT/ROLLBACK the caller's work,
    and on error we roll back to the savepoint so no partial write remains
    even if the caller catches the error and continues.  Outside any
    transaction we BEGIN IMMEDIATE (serializing concurrent writers) and
    COMMIT; a failed COMMIT (for example a deferred foreign-key error) is
    included in the rollback path so neither partial writes nor an open
    transaction survive the error.
    """
    if conn.in_transaction:
        conn.execute(f"SAVEPOINT {_SAVEPOINT}")
        try:
            yield
        except BaseException:
            conn.execute(f"ROLLBACK TO SAVEPOINT {_SAVEPOINT}")
            conn.execute(f"RELEASE SAVEPOINT {_SAVEPOINT}")
            raise
        else:
            conn.execute(f"RELEASE SAVEPOINT {_SAVEPOINT}")
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


@contextmanager
def _read_snapshot(conn: sqlite3.Connection):
    """Read all rows from one consistent snapshot without taking a write lock.

    Inside a caller transaction the caller's snapshot/transaction is used
    untouched.  Otherwise a deferred read transaction is opened only for the
    duration of the read and always closed, including on errors.
    """
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN")
    try:
        yield
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")


def _create_schema(conn: sqlite3.Connection) -> None:
    # executescript() implicitly commits any open transaction, which would
    # destroy the caller's (or our BEGIN IMMEDIATE) transaction; run the
    # statements individually instead.  No literal semicolons occur inside.
    for statement in _SCHEMA_SQL.split(";\n"):
        statement = statement.strip()
        if statement:
            conn.execute(statement)


def _present_tables(conn: sqlite3.Connection) -> set:
    placeholders = ",".join("?" for _ in _TABLES)
    rows = conn.execute(
        f"SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ({placeholders})",
        _TABLES,
    ).fetchall()
    return {row[0] for row in rows}


def _ensure_schema(conn: sqlite3.Connection) -> None:
    # A partially present core schema is corruption, not a fresh database:
    # recreating a missing audit table empty would silently erase history
    # and could double-charge.  Only the all-absent core case is initialized.
    # An existing four-table database is upgraded by adding the delivery
    # alias table, so old databases stay readable and writable on reopen.
    present = _present_tables(conn)
    core = set(_CORE_TABLES)
    present_core = present & core
    if present_core and present_core != core:
        raise CorruptStateError("review budget schema is partially missing")
    if not present_core and present:
        raise CorruptStateError("review budget schema is partially missing")
    _create_schema(conn)


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the budget tables if absent; participates in caller transactions."""
    try:
        with _atomic(conn):
            _ensure_schema(conn)
    except sqlite3.Error as exc:
        raise ReviewBudgetError(f"budget schema unavailable: {exc}") from exc


def _tables_present(conn: sqlite3.Connection) -> bool:
    # The delivery alias table is an additive migration; readers stay
    # backwards compatible with databases that only have the core tables.
    return _present_tables(conn) >= set(_CORE_TABLES)


def _db_int(value, name: str, *, minimum: int) -> int:
    if type(value) is not int or value < minimum or value > SQLITE_INT_MAX:
        raise CorruptStateError(f"corrupt stored {name}")
    return value


def _db_identity(value, name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise CorruptStateError(f"corrupt stored {name}")
    return value


def _load_pr(conn, repo_id: str, pr_number: int):
    row = conn.execute(
        "SELECT repo_id, pr_number, pr_limit_initial, pr_remaining, state_version, created_at, updated_at "
        "FROM review_budget_prs WHERE repo_id = ? AND pr_number = ?",
        (repo_id, pr_number),
    ).fetchone()
    if row is None:
        raise BudgetNotInitializedError("PR repair budget is not initialized")
    pr_limit_initial = _db_int(row[2], "pr_limit_initial", minimum=0)
    pr_remaining = _db_int(row[3], "pr_remaining", minimum=0)
    pr_version = _db_int(row[4], "state_version", minimum=1)
    _db_int(row[5], "created_at", minimum=0)
    _db_int(row[6], "updated_at", minimum=0)
    return {
        "pr_limit_initial": pr_limit_initial,
        "pr_remaining": pr_remaining,
        "state_version": pr_version,
    }


def _load_run(conn, repo_id: str, pr_number: int, run_id: str):
    row = conn.execute(
        "SELECT repo_id, pr_number, run_id, run_limit_initial, run_remaining, policy_id, "
        "bound_pr_version, state_version, created_at, updated_at "
        "FROM review_budget_runs WHERE repo_id = ? AND pr_number = ? AND run_id = ?",
        (repo_id, pr_number, run_id),
    ).fetchone()
    if row is None:
        raise UnboundRunError("run is not bound to this PR repair budget")
    run_limit_initial = _db_int(row[3], "run_limit_initial", minimum=0)
    run_remaining = _db_int(row[4], "run_remaining", minimum=0)
    if run_remaining > run_limit_initial:
        raise CorruptStateError("run_remaining exceeds its bound initial value")
    if row[5] is not None:
        _db_identity(row[5], "stored policy_id")
    bound_pr_version = _db_int(row[6], "bound_pr_version", minimum=1)
    run_version = _db_int(row[7], "state_version", minimum=1)
    _db_int(row[8], "created_at", minimum=0)
    _db_int(row[9], "updated_at", minimum=0)
    return {
        "run_limit_initial": run_limit_initial,
        "run_remaining": run_remaining,
        "policy_id": row[5],
        "bound_pr_version": bound_pr_version,
        "state_version": run_version,
    }


_RESERVATION_KEYS = (
    "seq", "repo_id", "pr_number", "run_id", "request_id", "pr_request_id",
    "base_sha", "head_sha", "policy_id", "run_remaining_after",
    "pr_remaining_after", "run_version_after", "pr_version_after", "created_at",
)

_AMENDMENT_KEYS = (
    "seq", "repo_id", "pr_number", "change_id", "pr_remaining_before",
    "pr_remaining_after", "pr_version_before", "pr_version_after", "created_at",
)

_DELIVERY_KEYS = (
    "seq", "repo_id", "pr_number", "request_id", "pr_request_id", "created_at",
)


def _load_reservations(conn, repo_id: str, pr_number: int) -> tuple[dict, ...]:
    rows = conn.execute(
        "SELECT seq, repo_id, pr_number, run_id, request_id, pr_request_id, base_sha, head_sha, "
        "policy_id, run_remaining_after, pr_remaining_after, run_version_after, pr_version_after, created_at "
        "FROM review_budget_reservations WHERE repo_id = ? AND pr_number = ? ORDER BY seq ASC",
        (repo_id, pr_number),
    ).fetchall()
    loaded = []
    for row in rows:
        raw = dict(zip(_RESERVATION_KEYS, tuple(row)))
        validated = {
            "seq": _db_int(raw["seq"], "reservation seq", minimum=1),
            "repo_id": _db_identity(raw["repo_id"], "reservation repo_id"),
            "pr_number": _db_int(raw["pr_number"], "reservation pr_number", minimum=1),
            "run_id": _db_identity(raw["run_id"], "reservation run_id"),
            "request_id": _db_identity(raw["request_id"], "reservation request_id"),
            "pr_request_id": _db_identity(raw["pr_request_id"], "reservation pr_request_id"),
            "base_sha": _db_identity(raw["base_sha"], "reservation base_sha"),
            "head_sha": _db_identity(raw["head_sha"], "reservation head_sha"),
            "policy_id": _db_identity(raw["policy_id"], "reservation policy_id"),
            "run_remaining_after": _db_int(
                raw["run_remaining_after"], "reservation run_remaining_after", minimum=0
            ),
            "pr_remaining_after": _db_int(
                raw["pr_remaining_after"], "reservation pr_remaining_after", minimum=0
            ),
            "run_version_after": _db_int(
                raw["run_version_after"], "reservation run_version_after", minimum=1
            ),
            "pr_version_after": _db_int(
                raw["pr_version_after"], "reservation pr_version_after", minimum=1
            ),
            "created_at": _db_int(raw["created_at"], "reservation created_at", minimum=0),
        }
        if validated["repo_id"] != repo_id or validated["pr_number"] != pr_number:
            raise CorruptStateError("corrupt stored reservation scope")
        loaded.append(validated)
    return tuple(loaded)


def _load_amendments(conn, repo_id: str, pr_number: int) -> tuple[dict, ...]:
    rows = conn.execute(
        "SELECT seq, repo_id, pr_number, change_id, pr_remaining_before, pr_remaining_after, "
        "pr_version_before, pr_version_after, created_at "
        "FROM review_budget_amendments WHERE repo_id = ? AND pr_number = ? ORDER BY seq ASC",
        (repo_id, pr_number),
    ).fetchall()
    loaded = []
    for row in rows:
        raw = dict(zip(_AMENDMENT_KEYS, tuple(row)))
        validated = {
            "seq": _db_int(raw["seq"], "amendment seq", minimum=1),
            "repo_id": _db_identity(raw["repo_id"], "amendment repo_id"),
            "pr_number": _db_int(raw["pr_number"], "amendment pr_number", minimum=1),
            "change_id": _db_identity(raw["change_id"], "amendment change_id"),
            "pr_remaining_before": _db_int(
                raw["pr_remaining_before"], "amendment pr_remaining_before", minimum=0
            ),
            "pr_remaining_after": _db_int(
                raw["pr_remaining_after"], "amendment pr_remaining_after", minimum=0
            ),
            "pr_version_before": _db_int(
                raw["pr_version_before"], "amendment pr_version_before", minimum=1
            ),
            "pr_version_after": _db_int(
                raw["pr_version_after"], "amendment pr_version_after", minimum=1
            ),
            "created_at": _db_int(raw["created_at"], "amendment created_at", minimum=0),
        }
        if validated["repo_id"] != repo_id or validated["pr_number"] != pr_number:
            raise CorruptStateError("corrupt stored amendment scope")
        loaded.append(validated)
    return tuple(loaded)


def _load_deliveries(conn, repo_id: str, pr_number: int) -> tuple[dict, ...]:
    rows = conn.execute(
        "SELECT seq, repo_id, pr_number, request_id, pr_request_id, created_at "
        "FROM review_budget_deliveries WHERE repo_id = ? AND pr_number = ? ORDER BY seq ASC",
        (repo_id, pr_number),
    ).fetchall()
    loaded = []
    for row in rows:
        raw = dict(zip(_DELIVERY_KEYS, tuple(row)))
        validated = {
            "seq": _db_int(raw["seq"], "delivery seq", minimum=1),
            "repo_id": _db_identity(raw["repo_id"], "delivery repo_id"),
            "pr_number": _db_int(raw["pr_number"], "delivery pr_number", minimum=1),
            "request_id": _db_identity(raw["request_id"], "delivery request_id"),
            "pr_request_id": _db_identity(raw["pr_request_id"], "delivery pr_request_id"),
            "created_at": _db_int(raw["created_at"], "delivery created_at", minimum=0),
        }
        if validated["repo_id"] != repo_id or validated["pr_number"] != pr_number:
            raise CorruptStateError("corrupt stored delivery scope")
        loaded.append(validated)
    return tuple(loaded)


def _delivery_owners(reservations: tuple[dict, ...], deliveries: tuple[dict, ...]) -> dict:
    stable_ids = set()
    owners = {}
    for row in reservations:
        stable_ids.add(row["pr_request_id"])
        owners[row["request_id"]] = row["pr_request_id"]
    for row in deliveries:
        if row["pr_request_id"] not in stable_ids:
            raise CorruptStateError("stored delivery alias references an unknown reservation")
        prior = owners.get(row["request_id"])
        if prior is not None and prior != row["pr_request_id"]:
            raise CorruptStateError("conflicting stored delivery ownership")
        owners[row["request_id"]] = row["pr_request_id"]
    return owners


def _history(conn, repo_id: str, pr_number: int) -> tuple[tuple[str, ...], tuple[tuple[str, int], ...]]:
    reservations = tuple(
        row["pr_request_id"] for row in _load_reservations(conn, repo_id, pr_number)
    )
    amendments = tuple(
        (row["change_id"], row["pr_remaining_after"])
        for row in _load_amendments(conn, repo_id, pr_number)
    )
    return reservations, amendments


def _snapshot(conn, repo_id, pr_number, pr, run_id=None, run=None) -> BudgetSnapshot:
    reservations, amendments = _history(conn, repo_id, pr_number)
    return BudgetSnapshot(
        repo_id=repo_id,
        pr_number=pr_number,
        pr_remaining=pr["pr_remaining"],
        pr_version=pr["state_version"],
        pr_limit_initial=pr["pr_limit_initial"],
        run_id=run_id,
        run_remaining=None if run is None else run["run_remaining"],
        run_version=None if run is None else run["state_version"],
        run_limit_initial=None if run is None else run["run_limit_initial"],
        reservations=reservations,
        amendments=amendments,
    )


def initialize_pr_budget(
    conn: sqlite3.Connection,
    *,
    scope: SqliteScope | None = None,
    repo_id: str | None = None,
    pr_number: int | None = None,
    pr_limit: int,
    authorized: bool,
    now: int | None = None,
) -> BudgetSnapshot:
    """Explicitly create the PR budget from an externally granted limit.

    Re-initializing with the same limit returns the current snapshot
    untouched: a new run, a new head/base or a refreshed policy never
    reopens spent PR budget.  A different limit here is a conflict; use
    :func:`amend_pr_limit`.
    """
    repo, pr_no = _scope_parts(scope, repo_id, pr_number)
    limit = _int_value(pr_limit, "pr_limit", minimum=0)
    ts = _now(now)
    try:
        with _atomic(conn):
            _ensure_schema(conn)
            _require_authorized(authorized)
            row = conn.execute(
                "SELECT pr_limit_initial FROM review_budget_prs WHERE repo_id = ? AND pr_number = ?",
                (repo, pr_no),
            ).fetchone()
            if row is not None:
                if _db_int(row[0], "pr_limit_initial", minimum=0) != limit:
                    raise ScopeConflictError(
                        "PR budget already initialized with a different limit; "
                        "use an authorized amendment"
                    )
                return _snapshot(conn, repo, pr_no, _load_pr(conn, repo, pr_no))
            conn.execute(
                "INSERT INTO review_budget_prs "
                "(repo_id, pr_number, pr_limit_initial, pr_remaining, state_version, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 1, ?, ?)",
                (repo, pr_no, limit, limit, ts, ts),
            )
            return _snapshot(conn, repo, pr_no, _load_pr(conn, repo, pr_no))
    except sqlite3.Error as exc:
        raise ReviewBudgetError(f"budget store unavailable: {exc}") from exc


def initialize_run_budget(
    conn: sqlite3.Connection,
    *,
    scope: SqliteScope | None = None,
    repo_id: str | None = None,
    pr_number: int | None = None,
    run_id: str,
    run_limit: int,
    authorized: bool,
    policy_id: str | None = None,
    expected_pr_version: int | None = None,
    now: int | None = None,
) -> BudgetSnapshot:
    """Bind one run to an initialized PR scope with its external run limit.

    Binding is immutable: resuming the same run (same limit/policy) returns
    the live snapshot without resetting its remaining budget, and any other
    values for the same run are a conflict.  Binding a *new* run sets only
    that run's remaining; the PR remaining is never reopened here.
    """
    repo, pr_no = _scope_parts(scope, repo_id, pr_number)
    run_key = _identity(run_id, "run_id")
    limit = _int_value(run_limit, "run_limit", minimum=0)
    policy = None if policy_id is None else _identity(policy_id, "policy_id")
    expected = (
        None
        if expected_pr_version is None
        else _int_value(expected_pr_version, "expected_pr_version", minimum=0)
    )
    ts = _now(now)
    try:
        with _atomic(conn):
            _ensure_schema(conn)
            _require_authorized(authorized)
            pr = _load_pr(conn, repo, pr_no)
            existing = conn.execute(
                "SELECT run_limit_initial, policy_id FROM review_budget_runs "
                "WHERE repo_id = ? AND pr_number = ? AND run_id = ?",
                (repo, pr_no, run_key),
            ).fetchone()
            if existing is not None:
                if _db_int(existing[0], "run_limit_initial", minimum=0) != limit or existing[1] != policy:
                    raise ScopeConflictError("run budget already bound with different values")
                return _snapshot(conn, repo, pr_no, pr, run_key, _load_run(conn, repo, pr_no, run_key))
            if expected is not None and expected != pr["state_version"]:
                raise StaleVersionError("PR state version has advanced")
            conn.execute(
                "INSERT INTO review_budget_runs "
                "(repo_id, pr_number, run_id, run_limit_initial, run_remaining, policy_id, "
                "bound_pr_version, state_version, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
                (repo, pr_no, run_key, limit, limit, policy, pr["state_version"], ts, ts),
            )
            return _snapshot(conn, repo, pr_no, pr, run_key, _load_run(conn, repo, pr_no, run_key))
    except sqlite3.Error as exc:
        raise ReviewBudgetError(f"budget store unavailable: {exc}") from exc


def read_pr_budget(conn: sqlite3.Connection, *, scope: SqliteScope) -> BudgetSnapshot | None:
    """Snapshot a PR without binding a repair run or creating a ledger."""
    repo, pr_no = _scope_parts(scope, None, None)
    try:
        with _read_snapshot(conn):
            if not _tables_present(conn):
                if _present_tables(conn):
                    raise CorruptStateError("review budget schema is partially missing")
                return None
            return _snapshot(conn, repo, pr_no, _load_pr(conn, repo, pr_no))
    except BudgetNotInitializedError:
        return None
    except sqlite3.Error as exc:
        raise ReviewBudgetError(f"budget store unavailable: {exc}") from exc


def get_budget(
    conn: sqlite3.Connection,
    *,
    scope: SqliteScope | None = None,
    repo_id: str | None = None,
    pr_number: int | None = None,
    run_id: str,
) -> BudgetSnapshot:
    """Read the current snapshot.  Works at zero remaining (last review)."""
    repo, pr_no = _scope_parts(scope, repo_id, pr_number)
    run_key = _identity(run_id, "run_id")
    try:
        with _read_snapshot(conn):
            if not _tables_present(conn):
                raise BudgetNotInitializedError("PR repair budget is not initialized")
            pr = _load_pr(conn, repo, pr_no)
            run = _load_run(conn, repo, pr_no, run_key)
            return _snapshot(conn, repo, pr_no, pr, run_key, run)
    except sqlite3.Error as exc:
        raise ReviewBudgetError(f"budget store unavailable: {exc}") from exc


def list_reservations(
    conn: sqlite3.Connection,
    *,
    scope: SqliteScope | None = None,
    repo_id: str | None = None,
    pr_number: int | None = None,
) -> list[dict]:
    """Audit view of the append-only reservation history for one PR scope."""
    repo, pr_no = _scope_parts(scope, repo_id, pr_number)
    try:
        with _read_snapshot(conn):
            if not _tables_present(conn):
                raise BudgetNotInitializedError("PR repair budget is not initialized")
            _load_pr(conn, repo, pr_no)
            reservations = _load_reservations(conn, repo, pr_no)
            _load_amendments(conn, repo, pr_no)
            return [dict(row) for row in reservations]
    except sqlite3.Error as exc:
        raise ReviewBudgetError(f"budget store unavailable: {exc}") from exc


def reserve(
    conn: sqlite3.Connection,
    *,
    scope: SqliteScope | None = None,
    repo_id: str | None = None,
    pr_number: int | None = None,
    run_id: str,
    request_id: str,
    pr_request_id: str,
    base_sha: str,
    head_sha: str,
    policy_id: str,
    authorized: bool,
    expected_pr_version: int | None = None,
    expected_run_version: int | None = None,
    now: int | None = None,
) -> ReservationResult:
    """Atomically spend one run and one PR credit for a new repair.

    ``pr_request_id`` is the PR-wide stable identity of the repair: the
    caller must reuse it when retransmitting the same repair after a
    restart or in a new run (``request_id`` may be reissued per delivery).
    A genuinely new repair must use a fresh ``pr_request_id``.

    A retransmission whose scope, run, delivery id rules and verified
    inputs (base/head/policy) match the stored reservation returns
    ``DUPLICATE`` without charging again or granting re-execution — even
    if the budget is now exhausted or versions have advanced.  Reusing
    either identifier with different bound inputs is a conflict.
    """
    repo, pr_no = _scope_parts(scope, repo_id, pr_number)
    run_key = _identity(run_id, "run_id")
    delivery = _identity(request_id, "request_id")
    stable = _identity(pr_request_id, "pr_request_id")
    base = _identity(base_sha, "base_sha")
    head = _identity(head_sha, "head_sha")
    policy = _identity(policy_id, "policy_id")
    exp_pr = (
        None
        if expected_pr_version is None
        else _int_value(expected_pr_version, "expected_pr_version", minimum=0)
    )
    exp_run = (
        None
        if expected_run_version is None
        else _int_value(expected_run_version, "expected_run_version", minimum=0)
    )
    ts = _now(now)
    try:
        with _atomic(conn):
            _ensure_schema(conn)
            pr = _load_pr(conn, repo, pr_no)
            run = _load_run(conn, repo, pr_no, run_key)
            reservations = _load_reservations(conn, repo, pr_no)
            _load_amendments(conn, repo, pr_no)
            deliveries = _load_deliveries(conn, repo, pr_no)
            owners = _delivery_owners(reservations, deliveries)
            if run["policy_id"] is not None and run["policy_id"] != policy:
                raise ScopeConflictError("policy_id does not match the run binding")

            existing = next(
                (row for row in reservations if row["pr_request_id"] == stable),
                None,
            )
            if existing is not None:
                # The originating run may differ: a retransmission in a
                # restarted/new run is still the same PR-wide repair.
                # Run/PR confusion is rejected instead by the scope and
                # run-binding loads above (an unbound run never gets here).
                if existing["base_sha"] != base or existing["head_sha"] != head or existing["policy_id"] != policy:
                    raise ConflictError(
                        "pr_request_id already used with different verified inputs"
                    )
                owner = owners.get(delivery)
                if owner is not None and owner != stable:
                    raise ConflictError("request_id already used for a different repair in this PR")
                if owner is None:
                    # Preserve the freshly issued delivery -> repair binding
                    # so reusing this delivery for another repair later is
                    # rejected even after a restart/reopen.
                    conn.execute(
                        "INSERT INTO review_budget_deliveries "
                        "(repo_id, pr_number, request_id, pr_request_id, created_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (repo, pr_no, delivery, stable, ts),
                    )
                # Same repair retransmitted: no charge, no re-permission,
                # regardless of exhaustion or version progress, and even
                # if this delivery carries a freshly issued request_id.
                snap = _snapshot(conn, repo, pr_no, pr, run_key, run)
                return ReservationResult(ReservationStatus.DUPLICATE, snap, delivery, stable)

            if delivery in owners:
                raise ConflictError("request_id already used for a different repair in this PR")

            _require_authorized(authorized)
            if exp_pr is not None and exp_pr != pr["state_version"]:
                raise StaleVersionError("PR state version has advanced")
            if exp_run is not None and exp_run != run["state_version"]:
                raise StaleVersionError("run state version has advanced")
            if pr["pr_remaining"] == 0 or run["run_remaining"] == 0:
                raise BudgetExhaustedError("repair budget exhausted")

            new_pr_remaining = pr["pr_remaining"] - 1
            new_run_remaining = run["run_remaining"] - 1
            new_pr_version = pr["state_version"] + 1
            new_run_version = run["state_version"] + 1
            if new_pr_version > SQLITE_INT_MAX or new_run_version > SQLITE_INT_MAX:
                raise CorruptStateError("state version overflow")

            cur = conn.execute(
                "UPDATE review_budget_prs SET pr_remaining = ?, state_version = ?, updated_at = ? "
                "WHERE repo_id = ? AND pr_number = ? AND pr_remaining = ? AND state_version = ?",
                (new_pr_remaining, new_pr_version, ts, repo, pr_no, pr["pr_remaining"], pr["state_version"]),
            )
            if cur.rowcount != 1:
                raise StaleVersionError("PR state changed concurrently")
            cur = conn.execute(
                "UPDATE review_budget_runs SET run_remaining = ?, state_version = ?, updated_at = ? "
                "WHERE repo_id = ? AND pr_number = ? AND run_id = ? "
                "AND run_remaining = ? AND state_version = ?",
                (
                    new_run_remaining, new_run_version, ts, repo, pr_no, run_key,
                    run["run_remaining"], run["state_version"],
                ),
            )
            if cur.rowcount != 1:
                raise StaleVersionError("run state changed concurrently")
            conn.execute(
                "INSERT INTO review_budget_reservations "
                "(repo_id, pr_number, run_id, request_id, pr_request_id, base_sha, head_sha, policy_id, "
                "run_remaining_after, pr_remaining_after, run_version_after, pr_version_after, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    repo, pr_no, run_key, delivery, stable, base, head, policy,
                    new_run_remaining, new_pr_remaining, new_run_version, new_pr_version, ts,
                ),
            )
            pr_after = dict(pr, pr_remaining=new_pr_remaining, state_version=new_pr_version)
            run_after = dict(run, run_remaining=new_run_remaining, state_version=new_run_version)
            snap = _snapshot(conn, repo, pr_no, pr_after, run_key, run_after)
            return ReservationResult(ReservationStatus.RESERVED, snap, delivery, stable)
    except sqlite3.Error as exc:
        raise ReviewBudgetError(f"budget store unavailable: {exc}") from exc


def amend_pr_limit(
    conn: sqlite3.Connection,
    *,
    scope: SqliteScope | None = None,
    repo_id: str | None = None,
    pr_number: int | None = None,
    change_id: str,
    pr_remaining: int,
    authorized: bool,
    expected_pr_version: int,
    now: int | None = None,
) -> AmendmentResult:
    """Set PR remaining via an independently authorized, version-bound change.

    Mirrors ``Budget.amend``: retransmitting ``change_id`` with the same
    value is a no-op duplicate (even after later reservations); the same
    ``change_id`` with a different value is a conflict.  Amendments never
    alter reservation history or any run remaining.
    """
    repo, pr_no = _scope_parts(scope, repo_id, pr_number)
    change = _identity(change_id, "change_id")
    remaining = _int_value(pr_remaining, "pr_remaining", minimum=0)
    expected = _int_value(expected_pr_version, "expected_pr_version", minimum=0)
    ts = _now(now)
    try:
        with _atomic(conn):
            _ensure_schema(conn)
            pr = _load_pr(conn, repo, pr_no)
            _require_authorized(authorized)
            existing = conn.execute(
                "SELECT pr_remaining_after FROM review_budget_amendments "
                "WHERE repo_id = ? AND pr_number = ? AND change_id = ?",
                (repo, pr_no, change),
            ).fetchone()
            if existing is not None:
                if _db_int(existing[0], "amendment pr_remaining_after", minimum=0) != remaining:
                    raise ConflictError("change_id already applied with a different remaining value")
                return AmendmentResult(
                    AmendmentStatus.DUPLICATE,
                    _snapshot(conn, repo, pr_no, pr),
                    change,
                )
            _require_authorized(authorized)
            if expected != pr["state_version"]:
                raise StaleVersionError("PR state version has advanced")
            new_version = pr["state_version"] + 1
            if new_version > SQLITE_INT_MAX:
                raise CorruptStateError("state version overflow")
            cur = conn.execute(
                "UPDATE review_budget_prs SET pr_remaining = ?, state_version = ?, updated_at = ? "
                "WHERE repo_id = ? AND pr_number = ? AND pr_remaining = ? AND state_version = ?",
                (remaining, new_version, ts, repo, pr_no, pr["pr_remaining"], pr["state_version"]),
            )
            if cur.rowcount != 1:
                raise StaleVersionError("PR state changed concurrently")
            conn.execute(
                "INSERT INTO review_budget_amendments "
                "(repo_id, pr_number, change_id, pr_remaining_before, pr_remaining_after, "
                "pr_version_before, pr_version_after, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (repo, pr_no, change, pr["pr_remaining"], remaining, pr["state_version"], new_version, ts),
            )
            pr_after = dict(pr, pr_remaining=remaining, state_version=new_version)
            return AmendmentResult(
                AmendmentStatus.APPLIED,
                _snapshot(conn, repo, pr_no, pr_after),
                change,
            )
    except sqlite3.Error as exc:
        raise ReviewBudgetError(f"budget store unavailable: {exc}") from exc
