"""Shadow-only SQLite ledger for externally verified review obligations.

This module persists normalized, caller-verified cause IDs, separate
observations, and closure evidence digests in a caller-provided SQLite
connection. It never parses reports, never interprets prose or ``verified-fix/v1``
lines, never makes convergence decisions, and never grants merge/approval
authority.
"""
from __future__ import annotations

from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
import json
import re
import sqlite3
from typing import Iterator

SCHEMA_VERSION = 1
SHADOW_ONLY = True
AUTHORIZES_MERGE = False

_CAUSE_SEGMENT = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}"
_CAUSE_RE = re.compile(rf"^{_CAUSE_SEGMENT}/{_CAUSE_SEGMENT}/{_CAUSE_SEGMENT}$")
_REPO_SEGMENT = r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}"
_REPO_RE = re.compile(rf"^{_REPO_SEGMENT}(?:/{_REPO_SEGMENT}){{1,2}}$")
_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_OBLIGATION_ID_RE = re.compile(r"^obl_[0-9a-f]{64}$")
_TOKEN_RE = re.compile(
    r"^(?:"
    r"gh[pousr]_[A-Za-z0-9_]{6,}|"
    r"github_pat_[A-Za-z0-9_]{6,}|"
    r"glpat-[A-Za-z0-9_-]{6,}|"
    r"sk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{8,}|"
    r"pk_(?:live|test)_[A-Za-z0-9_-]{8,}|"
    r"xox[baprs]-[A-Za-z0-9_-]{6,}|"
    r"AKIA[0-9A-Z]{16}|"
    r"ASIA[0-9A-Z]{16}|"
    r"AIza[0-9A-Za-z_-]{20,}|"
    r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    r")$",
    re.IGNORECASE,
)

_HISTORY_BREAKING_GAPS = frozenset(
    {
        "incomplete_round",
        "unverified_predecessor",
        "missing_predecessor_link",
        "sequence_gap",
        "policy_changed",
        "spec_changed",
        "contradictory_pass",
        "rereported_overrides_closure",
        "same_candidate_closure",
        "closure_blocked_by_context_change",
        "closure_blocked_by_incomplete_round",
        "missing_initial_rounds",
    }
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS obligation_schema_meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS obligations (
  obligation_id  TEXT PRIMARY KEY CHECK(length(obligation_id) = 68 AND obligation_id GLOB 'obl_*'),
  repo           TEXT NOT NULL CHECK(length(trim(repo)) > 0),
  pr             INTEGER NOT NULL CHECK(typeof(pr) = 'integer' AND pr > 0),
  cause_id       TEXT NOT NULL CHECK(length(trim(cause_id)) > 0),
  UNIQUE (repo, pr, cause_id)
);

CREATE TABLE IF NOT EXISTS obligation_rounds (
  round_id                TEXT PRIMARY KEY CHECK(length(trim(round_id)) > 0),
  repo                    TEXT NOT NULL CHECK(length(trim(repo)) > 0),
  pr                      INTEGER NOT NULL CHECK(typeof(pr) = 'integer' AND pr > 0),
  scope                   TEXT NOT NULL CHECK(length(trim(scope)) > 0),
  round_seq               INTEGER NOT NULL CHECK(typeof(round_seq) = 'integer' AND round_seq > 0),
  run_id                  TEXT NOT NULL CHECK(length(trim(run_id)) > 0),
  source_id               TEXT NOT NULL CHECK(length(trim(source_id)) > 0),
  base_sha                TEXT NOT NULL CHECK(length(base_sha) IN (40, 64)),
  head_sha                TEXT NOT NULL CHECK(length(head_sha) IN (40, 64)),
  candidate_sha           TEXT NOT NULL CHECK(length(candidate_sha) IN (40, 64)),
  policy_id               TEXT NOT NULL CHECK(length(trim(policy_id)) > 0),
  spec_id                 TEXT NOT NULL CHECK(length(trim(spec_id)) > 0),
  verdict                 TEXT NOT NULL CHECK(verdict IN ('pass', 'fail', 'incomplete')),
  complete                INTEGER NOT NULL CHECK(complete IN (0, 1)),
  provenance_verified     INTEGER NOT NULL CHECK(provenance_verified = 1),
  previous_round_id       TEXT,
  repair_id               TEXT,
  recorded_at             INTEGER CHECK(recorded_at IS NULL OR (typeof(recorded_at) = 'integer' AND recorded_at >= 0)),
  payload_sha256          TEXT NOT NULL CHECK(length(payload_sha256) = 64),
  incomplete_reasons_json TEXT NOT NULL,
  tracking_gaps_json      TEXT NOT NULL,
  confirmed_open_json     TEXT NOT NULL,
  verified_closed_json    TEXT NOT NULL,
  uncertain_json          TEXT NOT NULL,
  reopened_json           TEXT NOT NULL,
  authorizes_merge        INTEGER NOT NULL DEFAULT 0 CHECK(authorizes_merge = 0),
  UNIQUE (repo, pr, scope, round_seq)
);

CREATE TABLE IF NOT EXISTS obligation_observations (
  id                          INTEGER PRIMARY KEY AUTOINCREMENT,
  round_id                    TEXT NOT NULL REFERENCES obligation_rounds(round_id),
  obligation_id               TEXT NOT NULL REFERENCES obligations(obligation_id),
  attempt_id                  INTEGER NOT NULL CHECK(typeof(attempt_id) = 'integer' AND attempt_id > 0),
  ref                         TEXT NOT NULL CHECK(length(trim(ref)) > 0),
  observation_digest          TEXT NOT NULL CHECK(length(observation_digest) = 64),
  severity                    TEXT NOT NULL CHECK(severity IN ('BLOCKER', 'SHOULD_FIX', 'NIT', 'FOLLOW_UP')),
  blocking                    INTEGER NOT NULL CHECK(blocking IN (0, 1)),
  provenance_verified         INTEGER NOT NULL CHECK(provenance_verified = 1),
  related_prior_obligation_id TEXT REFERENCES obligations(obligation_id),
  UNIQUE (round_id, obligation_id, attempt_id, ref)
);

CREATE TABLE IF NOT EXISTS obligation_closures (
  id                          INTEGER PRIMARY KEY AUTOINCREMENT,
  round_id                    TEXT NOT NULL REFERENCES obligation_rounds(round_id),
  obligation_id               TEXT NOT NULL REFERENCES obligations(obligation_id),
  attempt_id                  INTEGER NOT NULL CHECK(typeof(attempt_id) = 'integer' AND attempt_id > 0),
  ref                         TEXT NOT NULL CHECK(length(trim(ref)) > 0),
  evidence_digest             TEXT NOT NULL CHECK(length(evidence_digest) = 64),
  base_sha                    TEXT NOT NULL CHECK(length(base_sha) IN (40, 64)),
  candidate_sha               TEXT NOT NULL CHECK(length(candidate_sha) IN (40, 64)),
  policy_id                   TEXT NOT NULL CHECK(length(trim(policy_id)) > 0),
  spec_id                     TEXT NOT NULL CHECK(length(trim(spec_id)) > 0),
  provenance_verified         INTEGER NOT NULL CHECK(provenance_verified = 1),
  related_prior_obligation_id TEXT REFERENCES obligations(obligation_id),
  credited                    INTEGER NOT NULL CHECK(credited IN (0, 1)),
  rejection_reason            TEXT,
  UNIQUE (round_id, obligation_id, attempt_id, ref, evidence_digest)
);

CREATE TABLE IF NOT EXISTS obligation_scope_states (
  repo                        TEXT NOT NULL,
  pr                          INTEGER NOT NULL CHECK(typeof(pr) = 'integer' AND pr > 0),
  scope                       TEXT NOT NULL,
  obligation_id               TEXT NOT NULL REFERENCES obligations(obligation_id),
  status                      TEXT NOT NULL CHECK(status IN ('open', 'verified_closed', 'uncertain', 'non_blocking')),
  reopen_count                INTEGER NOT NULL DEFAULT 0 CHECK(typeof(reopen_count) = 'integer' AND reopen_count >= 0),
  first_seen_round_id         TEXT NOT NULL REFERENCES obligation_rounds(round_id),
  last_seen_round_id          TEXT NOT NULL REFERENCES obligation_rounds(round_id),
  last_opened_round_id        TEXT REFERENCES obligation_rounds(round_id),
  last_opened_candidate_sha   TEXT,
  last_opened_base_sha        TEXT,
  last_opened_policy_id       TEXT,
  last_opened_spec_id         TEXT,
  last_closed_round_id        TEXT REFERENCES obligation_rounds(round_id),
  last_closed_evidence_digest TEXT,
  PRIMARY KEY (repo, pr, scope, obligation_id)
);

CREATE INDEX IF NOT EXISTS idx_obligation_rounds_scope_seq
  ON obligation_rounds (repo, pr, scope, round_seq);
CREATE INDEX IF NOT EXISTS idx_obligation_observations_obl
  ON obligation_observations (obligation_id, round_id);
CREATE INDEX IF NOT EXISTS idx_obligation_closures_obl
  ON obligation_closures (obligation_id, round_id);
"""

_REQUIRED_TABLES = frozenset(
    {
        "obligation_schema_meta",
        "obligations",
        "obligation_rounds",
        "obligation_observations",
        "obligation_closures",
        "obligation_scope_states",
    }
)


class Severity(StrEnum):
    BLOCKER = "BLOCKER"
    SHOULD_FIX = "SHOULD_FIX"
    NIT = "NIT"
    FOLLOW_UP = "FOLLOW_UP"


BLOCKING_SEVERITIES = frozenset({Severity.BLOCKER, Severity.SHOULD_FIX})


class RoundVerdict(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    INCOMPLETE = "incomplete"


class ObligationStatus(StrEnum):
    OPEN = "open"
    VERIFIED_CLOSED = "verified_closed"
    UNCERTAIN = "uncertain"
    NON_BLOCKING = "non_blocking"


class ObligationLedgerError(ValueError):
    """Base error raised by the review obligation ledger."""


class ValidationError(ObligationLedgerError):
    """Raised when normalized scalar, identifier, path, or token rules fail."""


class UnverifiedProvenanceError(ObligationLedgerError):
    """Raised when an input has not been externally provenance-verified."""


class ForeignEvidenceError(ObligationLedgerError):
    """Raised when evidence or a prior obligation reference crosses scope/target boundaries."""


class RoundConflictError(ObligationLedgerError):
    """Raised when a round or observation key collides with different content."""


class RoundOrderingError(ObligationLedgerError):
    """Raised when a new round reverses sequence or lineage ordering."""


@dataclass(frozen=True)
class ObservationInput:
    """Externally verified, normalized observation linked to a cause ID."""

    cause_id: str
    attempt_id: int
    ref: str
    observation_digest: str
    severity: Severity | str
    provenance_verified: bool
    related_prior_obligation_id: str | None = None


@dataclass(frozen=True)
class ClosureEvidenceInput:
    """Externally verified closure evidence bound to a prior obligation and round context."""

    cause_id: str
    obligation_id: str
    repo: str
    pr: int
    scope: str
    base_sha: str
    candidate_sha: str
    policy_id: str
    spec_id: str
    attempt_id: int
    ref: str
    evidence_digest: str
    provenance_verified: bool
    related_prior_obligation_id: str | None = None


@dataclass(frozen=True)
class RoundInput:
    """Externally verified, normalized review round to persist atomically."""

    round_id: str
    round_seq: int
    run_id: str
    source_id: str
    repo: str
    pr: int
    scope: str
    base_sha: str
    head_sha: str
    candidate_sha: str
    policy_id: str
    spec_id: str
    verdict: RoundVerdict | str
    complete: bool
    provenance_verified: bool
    observations: tuple[ObservationInput, ...] = ()
    closures: tuple[ClosureEvidenceInput, ...] = ()
    previous_round_id: str | None = None
    repair_id: str | None = None
    incomplete_reasons: tuple[str, ...] = ()
    recorded_at: int | None = None


@dataclass(frozen=True)
class ObservationRecord:
    round_id: str
    round_seq: int
    obligation_id: str
    cause_id: str
    attempt_id: int
    ref: str
    observation_digest: str
    severity: Severity
    blocking: bool
    related_prior_obligation_id: str | None


@dataclass(frozen=True)
class ClosureRecord:
    round_id: str
    round_seq: int
    obligation_id: str
    cause_id: str
    attempt_id: int
    ref: str
    evidence_digest: str
    base_sha: str
    candidate_sha: str
    policy_id: str
    spec_id: str
    related_prior_obligation_id: str | None
    credited: bool
    rejection_reason: str | None


@dataclass(frozen=True)
class ObligationRecord:
    obligation_id: str
    repo: str
    pr: int
    scope: str
    cause_id: str
    status: ObligationStatus
    reopened: bool
    reopen_count: int
    first_seen_round_id: str
    last_seen_round_id: str
    last_opened_round_id: str | None
    last_opened_candidate_sha: str | None
    last_opened_base_sha: str | None
    last_opened_policy_id: str | None
    last_opened_spec_id: str | None
    last_closed_round_id: str | None
    last_closed_evidence_digest: str | None
    observation_count: int


@dataclass(frozen=True)
class RoundSnapshot:
    round_id: str
    round_seq: int
    run_id: str
    source_id: str
    repo: str
    pr: int
    scope: str
    base_sha: str
    head_sha: str
    candidate_sha: str
    policy_id: str
    spec_id: str
    verdict: RoundVerdict
    complete: bool
    repair_id: str | None
    previous_round_id: str | None
    payload_sha256: str
    confirmed_open_ids: frozenset[str]
    verified_closed_ids: frozenset[str]
    uncertain_ids: frozenset[str]
    reopened_ids: frozenset[str]
    confirmed_open_causes: frozenset[str]
    verified_closed_causes: frozenset[str]
    uncertain_causes: frozenset[str]
    reopened_causes: frozenset[str]
    tracking_gaps: tuple[str, ...]
    replayed: bool = False
    shadow_only: bool = SHADOW_ONLY
    authorizes_merge: bool = AUTHORIZES_MERGE


@dataclass(frozen=True)
class DecisionRoundView:
    """Projection aligned with #27 ``review_decision.Round`` inputs."""

    base: str
    head: str
    open_ids: frozenset[str]
    verified_closed: frozenset[str]
    complete: bool
    repair_id: str | None
    uncertain_ids: frozenset[str]
    tracking_gaps: tuple[str, ...]
    shadow_only: bool = SHADOW_ONLY
    authorizes_merge: bool = AUTHORIZES_MERGE

    def as_round_kwargs(self) -> dict[str, object]:
        return {
            "base": self.base,
            "head": self.head,
            "open_ids": self.open_ids,
            "verified_closed": self.verified_closed,
            "complete": self.complete,
            "repair_id": self.repair_id,
        }


@dataclass(frozen=True)
class ScopeState:
    """Current shadow state for one trusted (repo, pr, scope)."""

    repo: str
    pr: int
    scope: str
    latest_round_id: str | None
    latest_round_seq: int | None
    round_count: int
    confirmed_open: tuple[ObligationRecord, ...]
    verified_closed: tuple[ObligationRecord, ...]
    uncertain: tuple[ObligationRecord, ...]
    reopened: tuple[ObligationRecord, ...]
    non_blocking: tuple[ObligationRecord, ...]
    tracking_gaps: tuple[str, ...]
    latest_round_gaps: tuple[str, ...]
    history_intact: bool
    shadow_only: bool = SHADOW_ONLY
    authorizes_merge: bool = AUTHORIZES_MERGE


def _require_connection(conn: sqlite3.Connection) -> None:
    if not isinstance(conn, sqlite3.Connection):
        raise ValidationError("expected a caller-owned sqlite3.Connection")


def _require_bool(value: object, field: str) -> bool:
    if type(value) is not bool:
        raise ValidationError(f"{field} must be a bool")
    return value


def _require_positive_int(value: object, field: str) -> int:
    if type(value) is not int or value <= 0:
        raise ValidationError(f"{field} must be a positive int")
    return value


def _require_optional_non_negative_int(value: object, field: str) -> int | None:
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise ValidationError(f"{field} must be a non-negative int or None")
    return value


def _reject_forbidden_text(value: str, field: str) -> None:
    if not value or value != value.strip() or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValidationError(f"{field} must be a non-empty token without whitespace or control characters")
    if value.startswith(("/", "\\", "~")) or "://" in value or "\\" in value:
        raise ValidationError(f"{field} must not contain local paths or URIs")
    if len(value) >= 2 and value[1] == ":" and value[0].isalpha():
        raise ValidationError(f"{field} must not contain a drive-letter path")
    if _TOKEN_RE.fullmatch(value) is not None:
        raise ValidationError(f"{field} must not contain a secret or credential token")


def _require_repo(value: object, field: str = "repo") -> str:
    if type(value) is not str:
        raise ValidationError(f"{field} must be a str")
    _reject_forbidden_text(value, field)
    if _REPO_RE.fullmatch(value) is None:
        raise ValidationError(f"{field} must be a trusted repository identifier (e.g. owner/repo)")
    if any(seg in (".", "..") for seg in value.split("/")):
        raise ValidationError(f"{field} must not contain relative path segments")
    return value


def _require_cause_id(value: object, field: str = "cause_id") -> str:
    if type(value) is not str:
        raise ValidationError(f"{field} must be a str")
    _reject_forbidden_text(value, field)
    if _CAUSE_RE.fullmatch(value) is None:
        raise ValidationError(f"{field} must match rule/behavior/counterexample format")
    if any(seg in (".", "..") for seg in value.split("/")):
        raise ValidationError(f"{field} must not contain relative path segments")
    return value


def _require_ident(value: object, field: str) -> str:
    if type(value) is not str:
        raise ValidationError(f"{field} must be a str")
    _reject_forbidden_text(value, field)
    if _IDENT_RE.fullmatch(value) is None:
        raise ValidationError(f"{field} must be a clean ASCII identifier")
    return value


def _require_optional_ident(value: object, field: str) -> str | None:
    if value is None:
        return None
    return _require_ident(value, field)


def _require_ref(value: object, field: str = "ref") -> str:
    if type(value) is not str:
        raise ValidationError(f"{field} must be a str")
    _reject_forbidden_text(value, field)
    if _REF_RE.fullmatch(value) is None:
        raise ValidationError(f"{field} must be a clean source reference")
    return value


def _require_git_sha(value: object, field: str) -> str:
    if type(value) is not str:
        raise ValidationError(f"{field} must be a str")
    _reject_forbidden_text(value, field)
    if _GIT_SHA_RE.fullmatch(value) is None:
        raise ValidationError(f"{field} must be a 40- or 64-character lowercase hex SHA")
    return value


def _require_digest(value: object, field: str) -> str:
    if type(value) is not str:
        raise ValidationError(f"{field} must be a str")
    _reject_forbidden_text(value, field)
    if _DIGEST_RE.fullmatch(value) is None:
        raise ValidationError(f"{field} must be a 64-character lowercase hex SHA-256 digest")
    return value


def _require_obligation_id(value: object, field: str = "obligation_id") -> str:
    if type(value) is not str:
        raise ValidationError(f"{field} must be a str")
    _reject_forbidden_text(value, field)
    if _OBLIGATION_ID_RE.fullmatch(value) is None:
        raise ValidationError(f"{field} must be a valid obligation ID")
    return value


def _require_optional_obligation_id(value: object, field: str) -> str | None:
    if value is None:
        return None
    return _require_obligation_id(value, field)


def _require_severity(value: object, field: str = "severity") -> Severity:
    if isinstance(value, Severity):
        return value
    if type(value) is not str:
        raise ValidationError(f"{field} must be a Severity")
    try:
        return Severity(value)
    except ValueError as exc:
        raise ValidationError(f"{field} must be one of {[s.value for s in Severity]}") from exc


def _require_verdict(value: object, field: str = "verdict") -> RoundVerdict:
    if isinstance(value, RoundVerdict):
        return value
    if type(value) is not str:
        raise ValidationError(f"{field} must be a RoundVerdict")
    try:
        return RoundVerdict(value)
    except ValueError as exc:
        raise ValidationError(f"{field} must be one of {[v.value for v in RoundVerdict]}") from exc


def _require_sequence(value: object, field: str) -> Sequence[object]:
    if isinstance(value, (str, bytes, bytearray, dict)) or not isinstance(value, Sequence):
        raise ValidationError(f"{field} must be a tuple or list")
    return value


def make_obligation_id(repo: str, pr: int, cause_id: str) -> str:
    """Compute the deterministic obligation ID stabilized by trusted (repo, pr, cause_id)."""
    clean_repo = _require_repo(repo)
    clean_pr = _require_positive_int(pr, "pr")
    clean_cause = _require_cause_id(cause_id)
    raw = f"{clean_repo}\0{clean_pr}\0{clean_cause}".encode("utf-8")
    return f"obl_{sha256(raw).hexdigest()}"


@contextmanager
def _write_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Cursor]:
    _require_connection(conn)
    nested = conn.in_transaction
    if not nested:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE")
    else:
        conn.execute("SAVEPOINT omb_review_obligations_sp")
    cur = conn.cursor()
    cur.row_factory = sqlite3.Row
    try:
        yield cur
    except BaseException:
        cur.close()
        if not nested:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        else:
            conn.execute("ROLLBACK TO SAVEPOINT omb_review_obligations_sp")
            conn.execute("RELEASE SAVEPOINT omb_review_obligations_sp")
        raise
    else:
        cur.close()
        if not nested:
            conn.execute("COMMIT")
        else:
            conn.execute("RELEASE SAVEPOINT omb_review_obligations_sp")


def _read_cursor(conn: sqlite3.Connection) -> sqlite3.Cursor:
    _require_connection(conn)
    cur = conn.cursor()
    cur.row_factory = sqlite3.Row
    return cur


def _ensure_schema_in_cursor(cur: sqlite3.Cursor) -> None:
    for stmt in _SCHEMA_SQL.strip().split(";"):
        sql = stmt.strip()
        if sql:
            cur.execute(sql)
    cur.execute(
        "INSERT OR IGNORE INTO obligation_schema_meta(key, value) VALUES ('schema_version', ?)",
        (str(SCHEMA_VERSION),),
    )
    cur.execute(
        "INSERT OR IGNORE INTO obligation_schema_meta(key, value) VALUES ('purpose', 'shadow_only')",
    )


def _verify_schema_exists(cur: sqlite3.Cursor) -> None:
    rows = cur.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE 'obligation%'"
    ).fetchall()
    existing = {row["name"] for row in rows}
    if not _REQUIRED_TABLES.issubset(existing):
        raise ObligationLedgerError("review obligation ledger schema is not initialized")


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the shadow obligation ledger tables on the caller's connection."""
    with _write_transaction(conn) as cur:
        _ensure_schema_in_cursor(cur)


@dataclass(frozen=True)
class _NormalizedObservation:
    obligation_id: str
    cause_id: str
    attempt_id: int
    ref: str
    observation_digest: str
    severity: Severity
    blocking: bool
    related_prior_obligation_id: str | None


@dataclass(frozen=True)
class _NormalizedClosure:
    obligation_id: str
    cause_id: str
    repo: str
    pr: int
    scope: str
    base_sha: str
    candidate_sha: str
    policy_id: str
    spec_id: str
    attempt_id: int
    ref: str
    evidence_digest: str
    related_prior_obligation_id: str | None


@dataclass(frozen=True)
class _NormalizedRound:
    round_id: str
    round_seq: int
    run_id: str
    source_id: str
    repo: str
    pr: int
    scope: str
    base_sha: str
    head_sha: str
    candidate_sha: str
    policy_id: str
    spec_id: str
    verdict: RoundVerdict
    complete: bool
    previous_round_id: str | None
    repair_id: str | None
    incomplete_reasons: tuple[str, ...]
    recorded_at: int | None
    observations: tuple[_NormalizedObservation, ...]
    closures: tuple[_NormalizedClosure, ...]
    payload_sha256: str


def _normalize_round(round_input: RoundInput) -> _NormalizedRound:
    if not isinstance(round_input, RoundInput):
        raise ValidationError("expected a RoundInput instance")
    round_id = _require_ident(round_input.round_id, "round_id")
    round_seq = _require_positive_int(round_input.round_seq, "round_seq")
    run_id = _require_ident(round_input.run_id, "run_id")
    source_id = _require_ident(round_input.source_id, "source_id")
    repo = _require_repo(round_input.repo, "repo")
    pr = _require_positive_int(round_input.pr, "pr")
    scope = _require_ident(round_input.scope, "scope")
    base_sha = _require_git_sha(round_input.base_sha, "base_sha")
    head_sha = _require_git_sha(round_input.head_sha, "head_sha")
    candidate_sha = _require_git_sha(round_input.candidate_sha, "candidate_sha")
    policy_id = _require_ident(round_input.policy_id, "policy_id")
    spec_id = _require_ident(round_input.spec_id, "spec_id")
    verdict = _require_verdict(round_input.verdict, "verdict")
    complete = _require_bool(round_input.complete, "complete")
    provenance_verified = _require_bool(round_input.provenance_verified, "provenance_verified")
    if provenance_verified is not True:
        raise UnverifiedProvenanceError("round provenance must be externally verified")
    if verdict is RoundVerdict.INCOMPLETE and complete is True:
        raise ValidationError("verdict='incomplete' cannot have complete=True")
    previous_round_id = _require_optional_ident(round_input.previous_round_id, "previous_round_id")
    if previous_round_id == round_id:
        raise RoundOrderingError("previous_round_id must not equal round_id")
    repair_id = _require_optional_ident(round_input.repair_id, "repair_id")
    recorded_at = _require_optional_non_negative_int(round_input.recorded_at, "recorded_at")

    raw_reasons = _require_sequence(round_input.incomplete_reasons, "incomplete_reasons")
    reasons_seen: set[str] = set()
    for item in raw_reasons:
        reason = _require_ident(item, "incomplete_reasons")
        if reason in reasons_seen:
            raise ValidationError(f"duplicate incomplete_reason: {reason}")
        reasons_seen.add(reason)
    incomplete_reasons = tuple(sorted(reasons_seen))
    if complete is True and incomplete_reasons:
        raise ValidationError("complete=True cannot specify incomplete_reasons")

    raw_observations = _require_sequence(round_input.observations, "observations")
    norm_obs: list[_NormalizedObservation] = []
    obs_keys: set[tuple[str, int, str]] = set()
    ref_signatures: dict[tuple[int, str], tuple[str, Severity]] = {}
    for item in raw_observations:
        if not isinstance(item, ObservationInput):
            raise ValidationError("observations must contain ObservationInput instances")
        obs_provenance = _require_bool(item.provenance_verified, "observation.provenance_verified")
        if obs_provenance is not True:
            raise UnverifiedProvenanceError("observation provenance must be externally verified")
        cause_id = _require_cause_id(item.cause_id, "observation.cause_id")
        attempt_id = _require_positive_int(item.attempt_id, "observation.attempt_id")
        ref = _require_ref(item.ref, "observation.ref")
        obs_digest = _require_digest(item.observation_digest, "observation.observation_digest")
        severity = _require_severity(item.severity, "observation.severity")
        related_prior = _require_optional_obligation_id(
            item.related_prior_obligation_id, "observation.related_prior_obligation_id"
        )
        obligation_id = make_obligation_id(repo, pr, cause_id)
        obs_key = (obligation_id, attempt_id, ref)
        if obs_key in obs_keys:
            raise RoundConflictError("duplicate observation key for the same cause, attempt, and ref")
        obs_keys.add(obs_key)
        ref_key = (attempt_id, ref)
        sig = (obs_digest, severity)
        if ref_key in ref_signatures and ref_signatures[ref_key] != sig:
            raise RoundConflictError("conflicting digest or severity for the same attempt and ref")
        ref_signatures[ref_key] = sig
        norm_obs.append(
            _NormalizedObservation(
                obligation_id=obligation_id,
                cause_id=cause_id,
                attempt_id=attempt_id,
                ref=ref,
                observation_digest=obs_digest,
                severity=severity,
                blocking=severity in BLOCKING_SEVERITIES,
                related_prior_obligation_id=related_prior,
            )
        )

    raw_closures = _require_sequence(round_input.closures, "closures")
    norm_closures: list[_NormalizedClosure] = []
    closure_keys: set[tuple[str, int, str, str]] = set()
    for item in raw_closures:
        if not isinstance(item, ClosureEvidenceInput):
            raise ValidationError("closures must contain ClosureEvidenceInput instances")
        closure_provenance = _require_bool(item.provenance_verified, "closure.provenance_verified")
        if closure_provenance is not True:
            raise UnverifiedProvenanceError("closure evidence provenance must be externally verified")
        cause_id = _require_cause_id(item.cause_id, "closure.cause_id")
        obligation_id = _require_obligation_id(item.obligation_id, "closure.obligation_id")
        c_repo = _require_repo(item.repo, "closure.repo")
        c_pr = _require_positive_int(item.pr, "closure.pr")
        c_scope = _require_ident(item.scope, "closure.scope")
        c_base_sha = _require_git_sha(item.base_sha, "closure.base_sha")
        c_candidate_sha = _require_git_sha(item.candidate_sha, "closure.candidate_sha")
        c_policy_id = _require_ident(item.policy_id, "closure.policy_id")
        c_spec_id = _require_ident(item.spec_id, "closure.spec_id")
        c_attempt_id = _require_positive_int(item.attempt_id, "closure.attempt_id")
        c_ref = _require_ref(item.ref, "closure.ref")
        c_digest = _require_digest(item.evidence_digest, "closure.evidence_digest")
        c_related_prior = _require_optional_obligation_id(
            item.related_prior_obligation_id, "closure.related_prior_obligation_id"
        )
        if (
            c_repo != repo
            or c_pr != pr
            or c_scope != scope
            or c_base_sha != base_sha
            or c_candidate_sha != candidate_sha
            or c_policy_id != policy_id
            or c_spec_id != spec_id
        ):
            raise ForeignEvidenceError("closure evidence does not match round repo, PR, scope, base, candidate, policy, or spec")
        expected_obl_id = make_obligation_id(repo, pr, cause_id)
        if obligation_id != expected_obl_id:
            raise ForeignEvidenceError("closure obligation_id does not match (repo, pr, cause_id)")
        closure_key = (obligation_id, c_attempt_id, c_ref, c_digest)
        if closure_key in closure_keys:
            raise RoundConflictError("duplicate closure evidence in the same round")
        closure_keys.add(closure_key)
        norm_closures.append(
            _NormalizedClosure(
                obligation_id=obligation_id,
                cause_id=cause_id,
                repo=c_repo,
                pr=c_pr,
                scope=c_scope,
                base_sha=c_base_sha,
                candidate_sha=c_candidate_sha,
                policy_id=c_policy_id,
                spec_id=c_spec_id,
                attempt_id=c_attempt_id,
                ref=c_ref,
                evidence_digest=c_digest,
                related_prior_obligation_id=c_related_prior,
            )
        )

    sorted_obs = tuple(
        sorted(
            norm_obs,
            key=lambda o: (
                o.attempt_id,
                o.ref,
                o.cause_id,
                o.observation_digest,
                o.severity.value,
                o.related_prior_obligation_id or "",
            ),
        )
    )
    sorted_closures = tuple(
        sorted(
            norm_closures,
            key=lambda c: (
                c.obligation_id,
                c.attempt_id,
                c.ref,
                c.evidence_digest,
                c.related_prior_obligation_id or "",
            ),
        )
    )
    canonical_payload = {
        "round_id": round_id,
        "round_seq": round_seq,
        "run_id": run_id,
        "source_id": source_id,
        "repo": repo,
        "pr": pr,
        "scope": scope,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "candidate_sha": candidate_sha,
        "policy_id": policy_id,
        "spec_id": spec_id,
        "verdict": verdict.value,
        "complete": complete,
        "provenance_verified": True,
        "previous_round_id": previous_round_id,
        "repair_id": repair_id,
        "incomplete_reasons": list(incomplete_reasons),
        "recorded_at": recorded_at,
        "observations": [
            {
                "obligation_id": o.obligation_id,
                "cause_id": o.cause_id,
                "attempt_id": o.attempt_id,
                "ref": o.ref,
                "observation_digest": o.observation_digest,
                "severity": o.severity.value,
                "related_prior_obligation_id": o.related_prior_obligation_id,
            }
            for o in sorted_obs
        ],
        "closures": [
            {
                "obligation_id": c.obligation_id,
                "cause_id": c.cause_id,
                "attempt_id": c.attempt_id,
                "ref": c.ref,
                "evidence_digest": c.evidence_digest,
                "related_prior_obligation_id": c.related_prior_obligation_id,
            }
            for c in sorted_closures
        ],
    }
    payload_sha256 = sha256(
        json.dumps(canonical_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return _NormalizedRound(
        round_id=round_id,
        round_seq=round_seq,
        run_id=run_id,
        source_id=source_id,
        repo=repo,
        pr=pr,
        scope=scope,
        base_sha=base_sha,
        head_sha=head_sha,
        candidate_sha=candidate_sha,
        policy_id=policy_id,
        spec_id=spec_id,
        verdict=verdict,
        complete=complete,
        previous_round_id=previous_round_id,
        repair_id=repair_id,
        incomplete_reasons=incomplete_reasons,
        recorded_at=recorded_at,
        observations=sorted_obs,
        closures=sorted_closures,
        payload_sha256=payload_sha256,
    )


def _cause_map_for_ids(cur: sqlite3.Cursor, obligation_ids: set[str] | frozenset[str]) -> dict[str, str]:
    if not obligation_ids:
        return {}
    ordered = sorted(obligation_ids)
    placeholders = ",".join("?" for _ in ordered)
    rows = cur.execute(
        f"SELECT obligation_id, cause_id FROM obligations WHERE obligation_id IN ({placeholders})",
        ordered,
    ).fetchall()
    return {row["obligation_id"]: row["cause_id"] for row in rows}


def _snapshot_from_row(cur: sqlite3.Cursor, row: sqlite3.Row, *, replayed: bool) -> RoundSnapshot:
    open_ids = frozenset(json.loads(row["confirmed_open_json"]))
    closed_ids = frozenset(json.loads(row["verified_closed_json"]))
    uncertain_ids = frozenset(json.loads(row["uncertain_json"]))
    reopened_ids = frozenset(json.loads(row["reopened_json"]))
    causes = _cause_map_for_ids(cur, open_ids | closed_ids | uncertain_ids | reopened_ids)
    return RoundSnapshot(
        round_id=row["round_id"],
        round_seq=row["round_seq"],
        run_id=row["run_id"],
        source_id=row["source_id"],
        repo=row["repo"],
        pr=row["pr"],
        scope=row["scope"],
        base_sha=row["base_sha"],
        head_sha=row["head_sha"],
        candidate_sha=row["candidate_sha"],
        policy_id=row["policy_id"],
        spec_id=row["spec_id"],
        verdict=RoundVerdict(row["verdict"]),
        complete=bool(row["complete"]),
        repair_id=row["repair_id"],
        previous_round_id=row["previous_round_id"],
        payload_sha256=row["payload_sha256"],
        confirmed_open_ids=open_ids,
        verified_closed_ids=closed_ids,
        uncertain_ids=uncertain_ids,
        reopened_ids=reopened_ids,
        confirmed_open_causes=frozenset(causes[i] for i in open_ids),
        verified_closed_causes=frozenset(causes[i] for i in closed_ids),
        uncertain_causes=frozenset(causes[i] for i in uncertain_ids),
        reopened_causes=frozenset(causes[i] for i in reopened_ids),
        tracking_gaps=tuple(json.loads(row["tracking_gaps_json"])),
        replayed=replayed,
        shadow_only=SHADOW_ONLY,
        authorizes_merge=AUTHORIZES_MERGE,
    )


def _validate_prior_obligation_ref(
    cur: sqlite3.Cursor,
    obligation_id: str | None,
    *,
    repo: str,
    pr: int,
) -> None:
    if obligation_id is None:
        return
    row = cur.execute(
        "SELECT repo, pr FROM obligations WHERE obligation_id = ?",
        (obligation_id,),
    ).fetchone()
    if row is None or row["repo"] != repo or row["pr"] != pr:
        raise ForeignEvidenceError("related_prior_obligation_id must reference an existing obligation in the same repo and PR")


def record_round(conn: sqlite3.Connection, round_input: RoundInput) -> RoundSnapshot:
    """Atomically validate and record one externally verified review round."""
    norm = _normalize_round(round_input)
    with _write_transaction(conn) as cur:
        _ensure_schema_in_cursor(cur)

        existing = cur.execute(
            "SELECT * FROM obligation_rounds WHERE round_id = ?",
            (norm.round_id,),
        ).fetchone()
        if existing is not None:
            if (
                existing["payload_sha256"] == norm.payload_sha256
                and existing["repo"] == norm.repo
                and existing["pr"] == norm.pr
                and existing["scope"] == norm.scope
            ):
                return _snapshot_from_row(cur, existing, replayed=True)
            raise RoundConflictError(f"round_id {norm.round_id!r} already exists with different content")

        latest = cur.execute(
            """
            SELECT * FROM obligation_rounds
            WHERE repo = ? AND pr = ? AND scope = ?
            ORDER BY round_seq DESC
            LIMIT 1
            """,
            (norm.repo, norm.pr, norm.scope),
        ).fetchone()

        gaps: set[str] = set()
        if not norm.complete:
            gaps.add("incomplete_round")
        for reason in norm.incomplete_reasons:
            gaps.add(f"incomplete_reason:{reason}")

        if latest is None:
            if norm.round_seq > 1:
                gaps.add("missing_initial_rounds")
            if norm.previous_round_id is not None:
                foreign_prev = cur.execute(
                    "SELECT repo, pr, scope FROM obligation_rounds WHERE round_id = ?",
                    (norm.previous_round_id,),
                ).fetchone()
                if foreign_prev is not None:
                    raise ForeignEvidenceError("previous_round_id belongs to a different repo, PR, or scope")
                gaps.add("unverified_predecessor")
        else:
            if norm.round_seq < latest["round_seq"]:
                raise RoundOrderingError(
                    f"round_seq {norm.round_seq} is earlier than latest round_seq {latest['round_seq']}"
                )
            if norm.round_seq == latest["round_seq"]:
                raise RoundConflictError(
                    f"round_seq {norm.round_seq} is already occupied by round {latest['round_id']!r}"
                )
            if norm.round_seq > latest["round_seq"] + 1:
                gaps.add("sequence_gap")
            if norm.previous_round_id is None:
                gaps.add("missing_predecessor_link")
            elif norm.previous_round_id != latest["round_id"]:
                prev_row = cur.execute(
                    "SELECT repo, pr, scope, round_seq FROM obligation_rounds WHERE round_id = ?",
                    (norm.previous_round_id,),
                ).fetchone()
                if prev_row is not None:
                    if (
                        prev_row["repo"] != norm.repo
                        or prev_row["pr"] != norm.pr
                        or prev_row["scope"] != norm.scope
                    ):
                        raise ForeignEvidenceError("previous_round_id belongs to a different repo, PR, or scope")
                    raise RoundOrderingError(
                        "previous_round_id points to a superseded round rather than the latest round"
                    )
                gaps.add("unverified_predecessor")
            if latest["policy_id"] != norm.policy_id:
                gaps.add("policy_changed")
            if latest["spec_id"] != norm.spec_id:
                gaps.add("spec_changed")
            if latest["base_sha"] != norm.base_sha:
                gaps.add("base_changed")

        # Load prior scope states before mutating anything.
        prior_state_rows = cur.execute(
            """
            SELECT * FROM obligation_scope_states
            WHERE repo = ? AND pr = ? AND scope = ?
            """,
            (norm.repo, norm.pr, norm.scope),
        ).fetchall()
        prior_states: dict[str, dict[str, object]] = {
            row["obligation_id"]: dict(row) for row in prior_state_rows
        }

        # Validate all related_prior_obligation_id references and closure targets before writing.
        for obs in norm.observations:
            _validate_prior_obligation_ref(cur, obs.related_prior_obligation_id, repo=norm.repo, pr=norm.pr)

        closures_by_obl: dict[str, list[_NormalizedClosure]] = {}
        for closure in norm.closures:
            _validate_prior_obligation_ref(cur, closure.related_prior_obligation_id, repo=norm.repo, pr=norm.pr)
            target_state = prior_states.get(closure.obligation_id)
            if target_state is None or target_state["status"] == ObligationStatus.NON_BLOCKING.value:
                raise ForeignEvidenceError(
                    "closure evidence must target an existing prior blocking obligation in this scope"
                )
            closures_by_obl.setdefault(closure.obligation_id, []).append(closure)

        # Group observations by obligation.
        obs_by_obl: dict[str, list[_NormalizedObservation]] = {}
        blocking_reported: set[str] = set()
        for obs in norm.observations:
            obs_by_obl.setdefault(obs.obligation_id, []).append(obs)
            if obs.blocking:
                blocking_reported.add(obs.obligation_id)

        if norm.verdict is RoundVerdict.PASS and blocking_reported:
            gaps.add("contradictory_pass")

        # Evaluate closure eligibility and next states.
        closure_outcomes: list[tuple[_NormalizedClosure, bool, str | None]] = []
        verified_closed_now: set[str] = set()
        credited_digest_by_obl: dict[str, str] = {}

        for closure in norm.closures:
            prior = prior_states[closure.obligation_id]
            prior_status = ObligationStatus(str(prior["status"]))
            rejection: str | None = None
            if closure.obligation_id in blocking_reported:
                rejection = "rereported_in_same_round"
                gaps.add("rereported_overrides_closure")
            elif not norm.complete:
                rejection = "incomplete_round"
                gaps.add("closure_blocked_by_incomplete_round")
            elif prior_status is ObligationStatus.VERIFIED_CLOSED:
                rejection = "already_closed"
            elif (
                prior["last_opened_policy_id"] != norm.policy_id
                or prior["last_opened_spec_id"] != norm.spec_id
                or prior["last_opened_base_sha"] != norm.base_sha
                or "policy_changed" in gaps
                or "spec_changed" in gaps
                or "base_changed" in gaps
            ):
                rejection = "context_changed"
                gaps.add("closure_blocked_by_context_change")
            elif prior["last_opened_candidate_sha"] == norm.candidate_sha:
                rejection = "same_candidate"
                gaps.add("same_candidate_closure")

            credited = rejection is None
            if credited:
                verified_closed_now.add(closure.obligation_id)
                credited_digest_by_obl.setdefault(closure.obligation_id, closure.evidence_digest)
            closure_outcomes.append((closure, credited, rejection))

        reopened_now: set[str] = set()
        uncertain_now: set[str] = set()
        next_states: dict[str, dict[str, object]] = {}

        all_obl_ids = set(prior_states) | set(obs_by_obl)
        for obl_id in sorted(all_obl_ids):
            prior = prior_states.get(obl_id)
            obs_list = obs_by_obl.get(obl_id, [])
            is_blocking_reported = obl_id in blocking_reported
            is_verified_closed = obl_id in verified_closed_now

            if prior is None:
                if is_blocking_reported:
                    next_states[obl_id] = {
                        "status": ObligationStatus.OPEN.value,
                        "reopen_count": 0,
                        "first_seen_round_id": norm.round_id,
                        "last_seen_round_id": norm.round_id,
                        "last_opened_round_id": norm.round_id,
                        "last_opened_candidate_sha": norm.candidate_sha,
                        "last_opened_base_sha": norm.base_sha,
                        "last_opened_policy_id": norm.policy_id,
                        "last_opened_spec_id": norm.spec_id,
                        "last_closed_round_id": None,
                        "last_closed_evidence_digest": None,
                    }
                else:
                    next_states[obl_id] = {
                        "status": ObligationStatus.NON_BLOCKING.value,
                        "reopen_count": 0,
                        "first_seen_round_id": norm.round_id,
                        "last_seen_round_id": norm.round_id,
                        "last_opened_round_id": None,
                        "last_opened_candidate_sha": None,
                        "last_opened_base_sha": None,
                        "last_opened_policy_id": None,
                        "last_opened_spec_id": None,
                        "last_closed_round_id": None,
                        "last_closed_evidence_digest": None,
                    }
                continue

            prior_status = ObligationStatus(str(prior["status"]))
            reopen_count = int(prior["reopen_count"])
            last_seen = norm.round_id if (obs_list or obl_id in closures_by_obl) else str(prior["last_seen_round_id"])

            if is_blocking_reported:
                if prior_status is ObligationStatus.VERIFIED_CLOSED:
                    reopen_count += 1
                    reopened_now.add(obl_id)
                next_states[obl_id] = {
                    "status": ObligationStatus.OPEN.value,
                    "reopen_count": reopen_count,
                    "first_seen_round_id": prior["first_seen_round_id"],
                    "last_seen_round_id": norm.round_id,
                    "last_opened_round_id": norm.round_id,
                    "last_opened_candidate_sha": norm.candidate_sha,
                    "last_opened_base_sha": norm.base_sha,
                    "last_opened_policy_id": norm.policy_id,
                    "last_opened_spec_id": norm.spec_id,
                    "last_closed_round_id": prior["last_closed_round_id"],
                    "last_closed_evidence_digest": prior["last_closed_evidence_digest"],
                }
            elif is_verified_closed:
                next_states[obl_id] = {
                    "status": ObligationStatus.VERIFIED_CLOSED.value,
                    "reopen_count": reopen_count,
                    "first_seen_round_id": prior["first_seen_round_id"],
                    "last_seen_round_id": norm.round_id,
                    "last_opened_round_id": prior["last_opened_round_id"],
                    "last_opened_candidate_sha": prior["last_opened_candidate_sha"],
                    "last_opened_base_sha": prior["last_opened_base_sha"],
                    "last_opened_policy_id": prior["last_opened_policy_id"],
                    "last_opened_spec_id": prior["last_opened_spec_id"],
                    "last_closed_round_id": norm.round_id,
                    "last_closed_evidence_digest": credited_digest_by_obl[obl_id],
                }
            elif prior_status in (ObligationStatus.OPEN, ObligationStatus.UNCERTAIN):
                uncertain_now.add(obl_id)
                if obl_id not in closures_by_obl and norm.complete:
                    gaps.add("unexplained_disappearance")
                next_states[obl_id] = {
                    "status": ObligationStatus.UNCERTAIN.value,
                    "reopen_count": reopen_count,
                    "first_seen_round_id": prior["first_seen_round_id"],
                    "last_seen_round_id": last_seen,
                    "last_opened_round_id": prior["last_opened_round_id"],
                    "last_opened_candidate_sha": prior["last_opened_candidate_sha"],
                    "last_opened_base_sha": prior["last_opened_base_sha"],
                    "last_opened_policy_id": prior["last_opened_policy_id"],
                    "last_opened_spec_id": prior["last_opened_spec_id"],
                    "last_closed_round_id": prior["last_closed_round_id"],
                    "last_closed_evidence_digest": prior["last_closed_evidence_digest"],
                }
            else:
                # Remains VERIFIED_CLOSED or NON_BLOCKING.
                next_states[obl_id] = {
                    "status": prior_status.value,
                    "reopen_count": reopen_count,
                    "first_seen_round_id": prior["first_seen_round_id"],
                    "last_seen_round_id": last_seen,
                    "last_opened_round_id": prior["last_opened_round_id"],
                    "last_opened_candidate_sha": prior["last_opened_candidate_sha"],
                    "last_opened_base_sha": prior["last_opened_base_sha"],
                    "last_opened_policy_id": prior["last_opened_policy_id"],
                    "last_opened_spec_id": prior["last_opened_spec_id"],
                    "last_closed_round_id": prior["last_closed_round_id"],
                    "last_closed_evidence_digest": prior["last_closed_evidence_digest"],
                }

        sorted_gaps = sorted(gaps)
        sorted_open = sorted(blocking_reported)
        sorted_closed = sorted(verified_closed_now)
        sorted_uncertain = sorted(uncertain_now)
        sorted_reopened = sorted(reopened_now)

        # Insert round row.
        cur.execute(
            """
            INSERT INTO obligation_rounds (
              round_id, repo, pr, scope, round_seq, run_id, source_id,
              base_sha, head_sha, candidate_sha, policy_id, spec_id,
              verdict, complete, provenance_verified, previous_round_id,
              repair_id, recorded_at, payload_sha256,
              incomplete_reasons_json, tracking_gaps_json,
              confirmed_open_json, verified_closed_json,
              uncertain_json, reopened_json, authorizes_merge
            ) VALUES (
              ?, ?, ?, ?, ?, ?, ?,
              ?, ?, ?, ?, ?,
              ?, ?, 1, ?,
              ?, ?, ?,
              ?, ?,
              ?, ?,
              ?, ?, 0
            )
            """,
            (
                norm.round_id,
                norm.repo,
                norm.pr,
                norm.scope,
                norm.round_seq,
                norm.run_id,
                norm.source_id,
                norm.base_sha,
                norm.head_sha,
                norm.candidate_sha,
                norm.policy_id,
                norm.spec_id,
                norm.verdict.value,
                1 if norm.complete else 0,
                norm.previous_round_id,
                norm.repair_id,
                norm.recorded_at,
                norm.payload_sha256,
                json.dumps(list(norm.incomplete_reasons)),
                json.dumps(sorted_gaps),
                json.dumps(sorted_open),
                json.dumps(sorted_closed),
                json.dumps(sorted_uncertain),
                json.dumps(sorted_reopened),
            ),
        )

        # Upsert stable obligation identities.
        for obs in norm.observations:
            cur.execute(
                """
                INSERT OR IGNORE INTO obligations (obligation_id, repo, pr, cause_id)
                VALUES (?, ?, ?, ?)
                """,
                (obs.obligation_id, norm.repo, norm.pr, obs.cause_id),
            )

        # Insert separate observations (preserving multiple observations per cause).
        for obs in norm.observations:
            cur.execute(
                """
                INSERT INTO obligation_observations (
                  round_id, obligation_id, attempt_id, ref, observation_digest,
                  severity, blocking, provenance_verified, related_prior_obligation_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    norm.round_id,
                    obs.obligation_id,
                    obs.attempt_id,
                    obs.ref,
                    obs.observation_digest,
                    obs.severity.value,
                    1 if obs.blocking else 0,
                    obs.related_prior_obligation_id,
                ),
            )

        # Insert closure evidence audit rows.
        for closure, credited, rejection in closure_outcomes:
            cur.execute(
                """
                INSERT INTO obligation_closures (
                  round_id, obligation_id, attempt_id, ref, evidence_digest,
                  base_sha, candidate_sha, policy_id, spec_id,
                  provenance_verified, related_prior_obligation_id,
                  credited, rejection_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (
                    norm.round_id,
                    closure.obligation_id,
                    closure.attempt_id,
                    closure.ref,
                    closure.evidence_digest,
                    closure.base_sha,
                    closure.candidate_sha,
                    closure.policy_id,
                    closure.spec_id,
                    closure.related_prior_obligation_id,
                    1 if credited else 0,
                    rejection,
                ),
            )

        # Persist updated obligation scope states.
        for obl_id, state in next_states.items():
            cur.execute(
                """
                INSERT INTO obligation_scope_states (
                  repo, pr, scope, obligation_id, status, reopen_count,
                  first_seen_round_id, last_seen_round_id,
                  last_opened_round_id, last_opened_candidate_sha,
                  last_opened_base_sha, last_opened_policy_id, last_opened_spec_id,
                  last_closed_round_id, last_closed_evidence_digest
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(repo, pr, scope, obligation_id) DO UPDATE SET
                  status = excluded.status,
                  reopen_count = excluded.reopen_count,
                  last_seen_round_id = excluded.last_seen_round_id,
                  last_opened_round_id = excluded.last_opened_round_id,
                  last_opened_candidate_sha = excluded.last_opened_candidate_sha,
                  last_opened_base_sha = excluded.last_opened_base_sha,
                  last_opened_policy_id = excluded.last_opened_policy_id,
                  last_opened_spec_id = excluded.last_opened_spec_id,
                  last_closed_round_id = excluded.last_closed_round_id,
                  last_closed_evidence_digest = excluded.last_closed_evidence_digest
                """,
                (
                    norm.repo,
                    norm.pr,
                    norm.scope,
                    obl_id,
                    state["status"],
                    state["reopen_count"],
                    state["first_seen_round_id"],
                    state["last_seen_round_id"],
                    state["last_opened_round_id"],
                    state["last_opened_candidate_sha"],
                    state["last_opened_base_sha"],
                    state["last_opened_policy_id"],
                    state["last_opened_spec_id"],
                    state["last_closed_round_id"],
                    state["last_closed_evidence_digest"],
                ),
            )

        saved = cur.execute(
            "SELECT * FROM obligation_rounds WHERE round_id = ?",
            (norm.round_id,),
        ).fetchone()
        return _snapshot_from_row(cur, saved, replayed=False)


def get_round_history(
    conn: sqlite3.Connection,
    *,
    repo: str,
    pr: int,
    scope: str,
) -> tuple[RoundSnapshot, ...]:
    """Return recorded rounds in chronological order for one trusted (repo, pr, scope)."""
    clean_repo = _require_repo(repo)
    clean_pr = _require_positive_int(pr, "pr")
    clean_scope = _require_ident(scope, "scope")
    cur = _read_cursor(conn)
    try:
        _verify_schema_exists(cur)
        rows = cur.execute(
            """
            SELECT * FROM obligation_rounds
            WHERE repo = ? AND pr = ? AND scope = ?
            ORDER BY round_seq ASC
            """,
            (clean_repo, clean_pr, clean_scope),
        ).fetchall()
        return tuple(_snapshot_from_row(cur, row, replayed=False) for row in rows)
    finally:
        cur.close()


def get_decision_rounds(
    conn: sqlite3.Connection,
    *,
    repo: str,
    pr: int,
    scope: str,
) -> tuple[DecisionRoundView, ...]:
    """Return #27 ``Round``-compatible views without hiding history or context gaps."""
    history = get_round_history(conn, repo=repo, pr=pr, scope=scope)
    views: list[DecisionRoundView] = []
    for snap in history:
        has_breaking_gap = any(
            gap in _HISTORY_BREAKING_GAPS or gap.startswith("incomplete_reason:")
            for gap in snap.tracking_gaps
        )
        views.append(
            DecisionRoundView(
                base=snap.base_sha,
                head=snap.head_sha,
                open_ids=snap.confirmed_open_ids,
                verified_closed=snap.verified_closed_ids,
                complete=snap.complete and not has_breaking_gap,
                repair_id=snap.repair_id,
                uncertain_ids=snap.uncertain_ids,
                tracking_gaps=snap.tracking_gaps,
                shadow_only=SHADOW_ONLY,
                authorizes_merge=AUTHORIZES_MERGE,
            )
        )
    return tuple(views)


def get_scope_state(
    conn: sqlite3.Connection,
    *,
    repo: str,
    pr: int,
    scope: str,
) -> ScopeState:
    """Return confirmed open, verified closed, uncertain, reopened, and tracking gaps."""
    clean_repo = _require_repo(repo)
    clean_pr = _require_positive_int(pr, "pr")
    clean_scope = _require_ident(scope, "scope")
    cur = _read_cursor(conn)
    try:
        _verify_schema_exists(cur)
        round_rows = cur.execute(
            """
            SELECT round_id, round_seq, tracking_gaps_json
            FROM obligation_rounds
            WHERE repo = ? AND pr = ? AND scope = ?
            ORDER BY round_seq ASC
            """,
            (clean_repo, clean_pr, clean_scope),
        ).fetchall()
        if not round_rows:
            return ScopeState(
                repo=clean_repo,
                pr=clean_pr,
                scope=clean_scope,
                latest_round_id=None,
                latest_round_seq=None,
                round_count=0,
                confirmed_open=(),
                verified_closed=(),
                uncertain=(),
                reopened=(),
                non_blocking=(),
                tracking_gaps=("no_rounds_recorded",),
                latest_round_gaps=("no_rounds_recorded",),
                history_intact=False,
                shadow_only=SHADOW_ONLY,
                authorizes_merge=AUTHORIZES_MERGE,
            )

        all_gaps: set[str] = set()
        latest_round_gaps: tuple[str, ...] = ()
        for row in round_rows:
            row_gaps = tuple(json.loads(row["tracking_gaps_json"]))
            all_gaps.update(row_gaps)
            latest_round_gaps = row_gaps

        state_rows = cur.execute(
            """
            SELECT s.*, o.cause_id,
                   (
                     SELECT COUNT(*)
                     FROM obligation_observations obs
                     JOIN obligation_rounds r ON r.round_id = obs.round_id
                     WHERE obs.obligation_id = s.obligation_id
                       AND r.repo = s.repo
                       AND r.pr = s.pr
                       AND r.scope = s.scope
                   ) AS observation_count
            FROM obligation_scope_states s
            JOIN obligations o ON o.obligation_id = s.obligation_id
            WHERE s.repo = ? AND s.pr = ? AND s.scope = ?
            ORDER BY o.cause_id ASC
            """,
            (clean_repo, clean_pr, clean_scope),
        ).fetchall()

        confirmed_open: list[ObligationRecord] = []
        verified_closed: list[ObligationRecord] = []
        uncertain: list[ObligationRecord] = []
        reopened: list[ObligationRecord] = []
        non_blocking: list[ObligationRecord] = []

        for row in state_rows:
            status = ObligationStatus(row["status"])
            reopen_count = int(row["reopen_count"])
            is_reopened = status is ObligationStatus.OPEN and reopen_count > 0
            rec = ObligationRecord(
                obligation_id=row["obligation_id"],
                repo=row["repo"],
                pr=row["pr"],
                scope=row["scope"],
                cause_id=row["cause_id"],
                status=status,
                reopened=is_reopened,
                reopen_count=reopen_count,
                first_seen_round_id=row["first_seen_round_id"],
                last_seen_round_id=row["last_seen_round_id"],
                last_opened_round_id=row["last_opened_round_id"],
                last_opened_candidate_sha=row["last_opened_candidate_sha"],
                last_opened_base_sha=row["last_opened_base_sha"],
                last_opened_policy_id=row["last_opened_policy_id"],
                last_opened_spec_id=row["last_opened_spec_id"],
                last_closed_round_id=row["last_closed_round_id"],
                last_closed_evidence_digest=row["last_closed_evidence_digest"],
                observation_count=int(row["observation_count"]),
            )
            if status is ObligationStatus.OPEN:
                confirmed_open.append(rec)
                if is_reopened:
                    reopened.append(rec)
            elif status is ObligationStatus.VERIFIED_CLOSED:
                verified_closed.append(rec)
            elif status is ObligationStatus.UNCERTAIN:
                uncertain.append(rec)
            else:
                non_blocking.append(rec)

        latest = round_rows[-1]
        sorted_all_gaps = tuple(sorted(all_gaps))
        return ScopeState(
            repo=clean_repo,
            pr=clean_pr,
            scope=clean_scope,
            latest_round_id=latest["round_id"],
            latest_round_seq=latest["round_seq"],
            round_count=len(round_rows),
            confirmed_open=tuple(confirmed_open),
            verified_closed=tuple(verified_closed),
            uncertain=tuple(uncertain),
            reopened=tuple(reopened),
            non_blocking=tuple(non_blocking),
            tracking_gaps=sorted_all_gaps,
            latest_round_gaps=latest_round_gaps,
            history_intact=not sorted_all_gaps,
            shadow_only=SHADOW_ONLY,
            authorizes_merge=AUTHORIZES_MERGE,
        )
    finally:
        cur.close()


def get_observations(
    conn: sqlite3.Connection,
    *,
    repo: str,
    pr: int,
    scope: str,
    cause_id: str | None = None,
    round_id: str | None = None,
) -> tuple[ObservationRecord, ...]:
    """Return preserved observations for a scope, optionally filtered by cause or round."""
    clean_repo = _require_repo(repo)
    clean_pr = _require_positive_int(pr, "pr")
    clean_scope = _require_ident(scope, "scope")
    clean_cause = _require_cause_id(cause_id) if cause_id is not None else None
    clean_round = _require_ident(round_id, "round_id") if round_id is not None else None
    cur = _read_cursor(conn)
    try:
        _verify_schema_exists(cur)
        clauses = ["r.repo = ?", "r.pr = ?", "r.scope = ?"]
        params: list[object] = [clean_repo, clean_pr, clean_scope]
        if clean_cause is not None:
            clauses.append("o.cause_id = ?")
            params.append(clean_cause)
        if clean_round is not None:
            clauses.append("r.round_id = ?")
            params.append(clean_round)
        rows = cur.execute(
            f"""
            SELECT obs.*, r.round_seq, o.cause_id
            FROM obligation_observations obs
            JOIN obligation_rounds r ON r.round_id = obs.round_id
            JOIN obligations o ON o.obligation_id = obs.obligation_id
            WHERE {' AND '.join(clauses)}
            ORDER BY r.round_seq ASC, obs.attempt_id ASC, obs.ref ASC, o.cause_id ASC
            """,
            params,
        ).fetchall()
        return tuple(
            ObservationRecord(
                round_id=row["round_id"],
                round_seq=row["round_seq"],
                obligation_id=row["obligation_id"],
                cause_id=row["cause_id"],
                attempt_id=row["attempt_id"],
                ref=row["ref"],
                observation_digest=row["observation_digest"],
                severity=Severity(row["severity"]),
                blocking=bool(row["blocking"]),
                related_prior_obligation_id=row["related_prior_obligation_id"],
            )
            for row in rows
        )
    finally:
        cur.close()


def get_closures(
    conn: sqlite3.Connection,
    *,
    repo: str,
    pr: int,
    scope: str,
    cause_id: str | None = None,
    round_id: str | None = None,
) -> tuple[ClosureRecord, ...]:
    """Return closure evidence records (credited and uncredited) for a scope."""
    clean_repo = _require_repo(repo)
    clean_pr = _require_positive_int(pr, "pr")
    clean_scope = _require_ident(scope, "scope")
    clean_cause = _require_cause_id(cause_id) if cause_id is not None else None
    clean_round = _require_ident(round_id, "round_id") if round_id is not None else None
    cur = _read_cursor(conn)
    try:
        _verify_schema_exists(cur)
        clauses = ["r.repo = ?", "r.pr = ?", "r.scope = ?"]
        params: list[object] = [clean_repo, clean_pr, clean_scope]
        if clean_cause is not None:
            clauses.append("o.cause_id = ?")
            params.append(clean_cause)
        if clean_round is not None:
            clauses.append("r.round_id = ?")
            params.append(clean_round)
        rows = cur.execute(
            f"""
            SELECT c.*, r.round_seq, o.cause_id
            FROM obligation_closures c
            JOIN obligation_rounds r ON r.round_id = c.round_id
            JOIN obligations o ON o.obligation_id = c.obligation_id
            WHERE {' AND '.join(clauses)}
            ORDER BY r.round_seq ASC, c.attempt_id ASC, c.ref ASC, o.cause_id ASC
            """,
            params,
        ).fetchall()
        return tuple(
            ClosureRecord(
                round_id=row["round_id"],
                round_seq=row["round_seq"],
                obligation_id=row["obligation_id"],
                cause_id=row["cause_id"],
                attempt_id=row["attempt_id"],
                ref=row["ref"],
                evidence_digest=row["evidence_digest"],
                base_sha=row["base_sha"],
                candidate_sha=row["candidate_sha"],
                policy_id=row["policy_id"],
                spec_id=row["spec_id"],
                related_prior_obligation_id=row["related_prior_obligation_id"],
                credited=bool(row["credited"]),
                rejection_reason=row["rejection_reason"],
            )
            for row in rows
        )
    finally:
        cur.close()


__all__ = [
    "AUTHORIZES_MERGE",
    "BLOCKING_SEVERITIES",
    "ClosureEvidenceInput",
    "ClosureRecord",
    "DecisionRoundView",
    "ForeignEvidenceError",
    "ObligationLedgerError",
    "ObligationRecord",
    "ObligationStatus",
    "ObservationInput",
    "ObservationRecord",
    "RoundConflictError",
    "RoundInput",
    "RoundOrderingError",
    "RoundSnapshot",
    "RoundVerdict",
    "SCHEMA_VERSION",
    "SHADOW_ONLY",
    "ScopeState",
    "Severity",
    "UnverifiedProvenanceError",
    "ValidationError",
    "ensure_schema",
    "get_closures",
    "get_decision_rounds",
    "get_observations",
    "get_round_history",
    "get_scope_state",
    "make_obligation_id",
    "record_round",
]
