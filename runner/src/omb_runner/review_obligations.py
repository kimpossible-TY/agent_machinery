"""Shadow-only SQLite ledger for externally verified review obligations.

The caller parses reports, assigns cause IDs, reads closure evidence and
verifies provenance (receipt reading belongs to the caller, not here).
This module persists normalized digests on a caller-owned connection,
rejects unverified or cross-round/run/source evidence, and derives scope
state by sequential projection. It grants no approval/merge authority.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
from enum import StrEnum
from hashlib import sha256
import json
import re
import sqlite3

SCHEMA_VERSION = 1
SHADOW_ONLY = True
AUTHORIZES_MERGE = False

_SEG = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}"
_PATTERNS = {
    "repo": re.compile(rf"^{_SEG}(?:/{_SEG}){{1,2}}$"),
    "cause": re.compile(rf"^{_SEG}/{_SEG}/{_SEG}$"),
    "ident": re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"),
    "ref": re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"),
    "sha": re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$"),
    "digest": re.compile(r"^[0-9a-f]{64}$"),
    "obligation": re.compile(r"^obl_[0-9a-f]{64}$"),
}
_TOKEN = re.compile(r"(?:gh[pousr]_|github_pat_|glpat-|"
                    r"(?<![A-Za-z0-9])sk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{8,}|"
                    r"pk_(?:live|test)_|xox[baprs]-|AKIA[0-9A-Z]{16}|ASIA[0-9A-Z]{16}|"
                    r"AIza[0-9A-Za-z_-]{20,}|eyJ[A-Za-z0-9_-]{10,}\.)",
                    re.IGNORECASE)
_BREAKING = frozenset({
    "incomplete_round", "unverified_predecessor", "missing_predecessor_link",
    "sequence_gap", "missing_initial_rounds", "policy_changed", "spec_changed",
    "candidate_context_conflict", "contradictory_pass", "rereported_overrides_closure",
    "same_candidate_closure", "closure_blocked_by_context_change",
    "closure_blocked_by_incomplete_round"})
_SCHEMA = """
CREATE TABLE IF NOT EXISTS obligations (obligation_id TEXT PRIMARY KEY, repo TEXT NOT NULL,
  pr INTEGER NOT NULL CHECK(pr > 0), cause_id TEXT NOT NULL, UNIQUE(repo, pr, cause_id));
CREATE TABLE IF NOT EXISTS obligation_rounds (round_id TEXT PRIMARY KEY, repo TEXT NOT NULL,
  pr INTEGER NOT NULL CHECK(pr > 0), scope TEXT NOT NULL, round_seq INTEGER NOT NULL CHECK(round_seq > 0),
  run_id TEXT NOT NULL, source_id TEXT NOT NULL, base_sha TEXT NOT NULL, head_sha TEXT NOT NULL,
  candidate_sha TEXT NOT NULL, policy_id TEXT NOT NULL, spec_id TEXT NOT NULL,
  verdict TEXT NOT NULL CHECK(verdict IN ('pass','fail','incomplete')),
  complete INTEGER NOT NULL CHECK(complete IN (0,1)), previous_round_id TEXT, repair_id TEXT,
  incomplete_reasons_json TEXT NOT NULL, recorded_at INTEGER, payload_sha256 TEXT NOT NULL,
  UNIQUE(repo, pr, scope, round_seq));
CREATE TABLE IF NOT EXISTS obligation_observations (round_id TEXT NOT NULL REFERENCES obligation_rounds(round_id),
  obligation_id TEXT NOT NULL REFERENCES obligations(obligation_id), attempt_id INTEGER NOT NULL,
  ref TEXT NOT NULL, observation_digest TEXT NOT NULL, severity TEXT NOT NULL,
  related_prior_obligation_id TEXT REFERENCES obligations(obligation_id),
  UNIQUE(round_id, obligation_id, attempt_id, ref));
CREATE TABLE IF NOT EXISTS obligation_closures (round_id TEXT NOT NULL REFERENCES obligation_rounds(round_id),
  obligation_id TEXT NOT NULL REFERENCES obligations(obligation_id), attempt_id INTEGER NOT NULL,
  ref TEXT NOT NULL, evidence_digest TEXT NOT NULL,
  related_prior_obligation_id TEXT REFERENCES obligations(obligation_id),
  UNIQUE(round_id, obligation_id, attempt_id, ref, evidence_digest));
CREATE INDEX IF NOT EXISTS idx_obl_obs ON obligation_observations(obligation_id, round_id);
CREATE INDEX IF NOT EXISTS idx_obl_clo ON obligation_closures(obligation_id, round_id);
"""


class LedgerError(ValueError):
    """Base error for the review obligation ledger."""


class ValidationError(LedgerError):
    """Bad scalar, identifier, path-like or token-like input."""


class UnverifiedProvenanceError(LedgerError):
    """Input was not externally provenance-verified."""


class ForeignEvidenceError(LedgerError):
    """Evidence or a prior reference crosses repo/PR/scope/context bounds."""


class RoundConflictError(LedgerError):
    """A round or observation key collides with different content."""


class RoundOrderingError(LedgerError):
    """Sequence or lineage ordering is reversed."""


ObligationLedgerError = LedgerError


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


@dataclass(frozen=True)
class Observation:
    cause_id: str
    attempt_id: int
    ref: str
    observation_digest: str
    severity: Severity | str
    provenance_verified: bool
    related_prior_obligation_id: str | None = None


@dataclass(frozen=True)
class Closure:
    """Closure evidence pre-bound by the caller to one round context.

    The caller binds ``head_sha``, ``source_id``, ``run_id`` and
    ``round_id`` (plus base/candidate/policy/spec) to the current round.
    ``attempt_id`` is this evidence's own attempt; it may legitimately
    differ from the observing attempt and is not forced to match it.
    """

    cause_id: str
    obligation_id: str
    repo: str
    pr: int
    scope: str
    base_sha: str
    candidate_sha: str
    policy_id: str
    spec_id: str
    head_sha: str
    source_id: str
    run_id: str
    round_id: str
    attempt_id: int
    ref: str
    evidence_digest: str
    provenance_verified: bool
    related_prior_obligation_id: str | None = None


@dataclass(frozen=True)
class Round:
    """One externally verified, normalized round (the single input unit)."""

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
    observations: tuple[Observation, ...] = ()
    closures: tuple[Closure, ...] = ()
    previous_round_id: str | None = None
    repair_id: str | None = None
    incomplete_reasons: tuple[str, ...] = ()
    recorded_at: int | None = None


ObservationInput = Observation
ClosureEvidenceInput = Closure
RoundInput = Round


@dataclass(frozen=True)
class RoundView:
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
    tracking_gaps: tuple[str, ...]
    replayed: bool = False
    shadow_only: bool = SHADOW_ONLY
    authorizes_merge: bool = AUTHORIZES_MERGE

    @property
    def decision_complete(self) -> bool:
        """False when this round or its lineage has a history-breaking gap."""
        return self.complete and not any(
            g in _BREAKING or g.startswith("incomplete_reason:") for g in self.tracking_gaps)

    def as_round_kwargs(self) -> dict[str, object]:
        """#27 Round-compatible kwargs; gaps stay visible via tracking_gaps."""
        return {"base": self.base_sha, "head": self.head_sha,
                "open_ids": self.confirmed_open_ids,
                "verified_closed": self.verified_closed_ids,
                "complete": self.decision_complete, "repair_id": self.repair_id}


@dataclass(frozen=True)
class ObligationView:
    obligation_id: str
    cause_id: str
    status: ObligationStatus
    reopen_count: int
    observation_count: int
    last_closed_evidence_digest: str | None


@dataclass(frozen=True)
class ObservationView:
    round_id: str
    obligation_id: str
    cause_id: str
    attempt_id: int
    ref: str
    observation_digest: str
    severity: Severity
    related_prior_obligation_id: str | None


@dataclass(frozen=True)
class ClosureView:
    round_id: str
    obligation_id: str
    cause_id: str
    attempt_id: int
    ref: str
    evidence_digest: str
    related_prior_obligation_id: str | None
    credited: bool
    rejection_reason: str | None


@dataclass(frozen=True)
class ScopeState:
    """Projected state for one (repo, pr, scope); the single read result."""

    repo: str
    pr: int
    scope: str
    latest_round_id: str | None
    latest_round_seq: int | None
    round_count: int
    confirmed_open: tuple[ObligationView, ...]
    verified_closed: tuple[ObligationView, ...]
    uncertain: tuple[ObligationView, ...]
    reopened: tuple[ObligationView, ...]
    non_blocking: tuple[ObligationView, ...]
    observations: tuple[ObservationView, ...]
    closures: tuple[ClosureView, ...]
    rounds: tuple[RoundView, ...]
    tracking_gaps: tuple[str, ...]
    latest_round_gaps: tuple[str, ...]
    history_intact: bool
    shadow_only: bool = SHADOW_ONLY
    authorizes_merge: bool = AUTHORIZES_MERGE

    def decision_rounds(self) -> tuple[dict[str, object], ...]:
        return tuple(v.as_round_kwargs() for v in self.rounds)


def closure_rejection(*, complete: bool, rereported: bool, prior_status: str | None,
                      prior_base_sha: str | None, prior_candidate_sha: str | None,
                      prior_policy_id: str | None, prior_spec_id: str | None,
                      base_sha: str, candidate_sha: str, policy_id: str,
                      spec_id: str) -> str | None:
    """Pure closure-acceptance condition (mirrorable in Lean).

    Returns None only when every input is well-formed, a real prior
    obligation is ``open``/``uncertain``, the opened context matches,
    and the candidate differs. Any missing/abnormal status, missing
    prior context, or incomplete current context is a rejection,
    never None. Precedence: same-round re-report > invalid re-report
    flag > incomplete > invalid/missing prior status > already
    closed/non-blocking > incomplete context > changed
    base/policy/spec > same candidate as last opened.
    """
    if rereported is True:
        return "rereported_in_same_round"
    if rereported is not False:
        return "invalid_closure_input"
    if complete is not True:
        return "incomplete_round"
    status = prior_status.value if isinstance(prior_status, ObligationStatus) else prior_status
    if type(status) is not str or status not in (
            ObligationStatus.OPEN.value, ObligationStatus.UNCERTAIN.value,
            ObligationStatus.VERIFIED_CLOSED.value, ObligationStatus.NON_BLOCKING.value):
        return "invalid_prior_status"
    if status == ObligationStatus.VERIFIED_CLOSED.value:
        return "already_closed"
    if status == ObligationStatus.NON_BLOCKING.value:
        return "non_blocking_prior"
    context = (prior_base_sha, prior_policy_id, prior_spec_id,
               base_sha, policy_id, spec_id, prior_candidate_sha, candidate_sha)
    if any(type(v) is not str or not v
           or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in v)
           for v in context):
        return "invalid_closure_input"
    if (prior_base_sha, prior_policy_id, prior_spec_id) != (base_sha, policy_id, spec_id):
        return "context_changed"
    if prior_candidate_sha == candidate_sha:
        return "same_candidate"
    return None


def _text(value: object, kind: str, field: str) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise ValidationError(f"{field} must be a clean string")
    if (any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value)
            or value[0] in "/\\~" or "://" in value or "\\" in value
            or (len(value) > 1 and value[1] == ":" and value[0].isalpha())
            or _TOKEN.search(value) or ".." in value.split("/")):
        raise ValidationError(f"{field} must not contain paths, tokens or whitespace")
    if not _PATTERNS[kind].fullmatch(value):
        raise ValidationError(f"{field} has an invalid format")
    return value


def _pos_int(value: object, field: str) -> int:
    if type(value) is not int or value <= 0:
        raise ValidationError(f"{field} must be a positive int")
    return value


def _bool(value: object, field: str) -> bool:
    if type(value) is not bool:
        raise ValidationError(f"{field} must be a bool")
    return value


def _verified(value: object, field: str) -> None:
    if _bool(value, field) is not True:
        raise UnverifiedProvenanceError(f"{field} must be externally verified")


def _opt(value: object, kind: str, field: str) -> str | None:
    return None if value is None else _text(value, kind, field)


def _seq(value: object, field: str) -> tuple:
    if not isinstance(value, (tuple, list)):
        raise ValidationError(f"{field} must be a tuple or list")
    return tuple(value)


def _enum(value: object, cls, field: str):
    if isinstance(value, cls):
        return value
    if type(value) is not str:
        raise ValidationError(f"{field} must be a {cls.__name__}")
    try:
        return cls(value)
    except ValueError as exc:
        raise ValidationError(f"{field} is invalid") from exc


def make_obligation_id(repo: str, pr: int, cause_id: str) -> str:
    """Stable identity from trusted (repo, pr, cause_id); never from wording."""
    raw = f"{_text(repo, 'repo', 'repo')}\0{_pos_int(pr, 'pr')}\0{_text(cause_id, 'cause', 'cause_id')}"
    return f"obl_{sha256(raw.encode()).hexdigest()}"


def _obl(rnd: Round, cause_id: str) -> str:
    return make_obligation_id(rnd.repo, rnd.pr, cause_id)


def _normalize(rnd: Round) -> tuple[Round, str]:
    if not isinstance(rnd, Round):
        raise ValidationError("expected a Round instance")
    f = {"round_id": _text(rnd.round_id, "ident", "round_id"),
         "run_id": _text(rnd.run_id, "ident", "run_id"),
         "source_id": _text(rnd.source_id, "ident", "source_id"),
         "repo": _text(rnd.repo, "repo", "repo"), "scope": _text(rnd.scope, "ident", "scope"),
         "base_sha": _text(rnd.base_sha, "sha", "base_sha"),
         "head_sha": _text(rnd.head_sha, "sha", "head_sha"),
         "candidate_sha": _text(rnd.candidate_sha, "sha", "candidate_sha"),
         "policy_id": _text(rnd.policy_id, "ident", "policy_id"),
         "spec_id": _text(rnd.spec_id, "ident", "spec_id")}
    pr, seq = _pos_int(rnd.pr, "pr"), _pos_int(rnd.round_seq, "round_seq")
    verdict = _enum(rnd.verdict, RoundVerdict, "verdict")
    complete = _bool(rnd.complete, "complete")
    _verified(rnd.provenance_verified, "provenance_verified")
    if verdict is RoundVerdict.INCOMPLETE and complete:
        raise ValidationError("incomplete verdict cannot be complete")
    prev = _opt(rnd.previous_round_id, "ident", "previous_round_id")
    if prev == f["round_id"]:
        raise RoundOrderingError("previous_round_id must not equal round_id")
    repair = _opt(rnd.repair_id, "ident", "repair_id")
    if rnd.recorded_at is not None and (type(rnd.recorded_at) is not int or rnd.recorded_at < 0):
        raise ValidationError("recorded_at must be a non-negative int or None")
    raw_reasons = _seq(rnd.incomplete_reasons, "incomplete_reasons")
    reasons = tuple(sorted({_text(x, "ident", "incomplete_reasons") for x in raw_reasons}))
    if len(reasons) != len(raw_reasons):
        raise ValidationError("duplicate incomplete_reasons")
    if complete and reasons:
        raise ValidationError("complete round cannot specify incomplete_reasons")

    obs, seen, ref_sig = [], set(), {}
    for item in _seq(rnd.observations, "observations"):
        if not isinstance(item, Observation):
            raise ValidationError("observations must contain Observation instances")
        _verified(item.provenance_verified, "observation.provenance_verified")
        cause = _text(item.cause_id, "cause", "observation.cause_id")
        attempt = _pos_int(item.attempt_id, "observation.attempt_id")
        ref = _text(item.ref, "ref", "observation.ref")
        digest = _text(item.observation_digest, "digest", "observation.observation_digest")
        sev = _enum(item.severity, Severity, "observation.severity")
        rel = _opt(item.related_prior_obligation_id, "obligation",
                   "observation.related_prior_obligation_id")
        key = (make_obligation_id(f["repo"], pr, cause), attempt, ref)
        if key in seen:
            raise RoundConflictError("duplicate observation key")
        seen.add(key)
        if ref_sig.setdefault((attempt, ref), (digest, sev)) != (digest, sev):
            raise RoundConflictError("conflicting digest/severity for attempt+ref")
        obs.append(replace(item, cause_id=cause, attempt_id=attempt, ref=ref,
                           observation_digest=digest, severity=sev,
                           related_prior_obligation_id=rel))

    closures, seen_c, seen_ident = [], set(), {}
    for item in _seq(rnd.closures, "closures"):
        if not isinstance(item, Closure):
            raise ValidationError("closures must contain Closure instances")
        _verified(item.provenance_verified, "closure.provenance_verified")
        cause = _text(item.cause_id, "cause", "closure.cause_id")
        obl_id = _text(item.obligation_id, "obligation", "closure.obligation_id")
        bound = (_text(item.repo, "repo", "closure.repo") == f["repo"]
                 and _pos_int(item.pr, "closure.pr") == pr
                 and _text(item.scope, "ident", "closure.scope") == f["scope"]
                 and _text(item.base_sha, "sha", "closure.base_sha") == f["base_sha"]
                 and _text(item.candidate_sha, "sha", "closure.candidate_sha") == f["candidate_sha"]
                 and _text(item.policy_id, "ident", "closure.policy_id") == f["policy_id"]
                 and _text(item.spec_id, "ident", "closure.spec_id") == f["spec_id"]
                 and _text(item.head_sha, "sha", "closure.head_sha") == f["head_sha"]
                 and _text(item.source_id, "ident", "closure.source_id") == f["source_id"]
                 and _text(item.run_id, "ident", "closure.run_id") == f["run_id"]
                 and _text(item.round_id, "ident", "closure.round_id") == f["round_id"])
        if not bound:
            raise ForeignEvidenceError(
                "closure does not match round repo/PR/scope/base/head/candidate/policy/spec"
                " or trusted source/run/round binding")
        if obl_id != make_obligation_id(f["repo"], pr, cause):
            raise ForeignEvidenceError("closure obligation_id does not match (repo, PR, cause_id)")
        cleaned = replace(item, cause_id=cause, obligation_id=obl_id,
                          attempt_id=_pos_int(item.attempt_id, "closure.attempt_id"),
                          ref=_text(item.ref, "ref", "closure.ref"),
                          evidence_digest=_text(item.evidence_digest, "digest",
                                                "closure.evidence_digest"),
                          related_prior_obligation_id=_opt(
                              item.related_prior_obligation_id, "obligation",
                              "closure.related_prior_obligation_id"))
        identity = (cleaned.obligation_id, cleaned.attempt_id, cleaned.ref)
        key = (*identity, cleaned.evidence_digest)
        if key in seen_c:
            raise RoundConflictError("duplicate closure evidence")
        if identity in seen_ident:
            raise RoundConflictError("ambiguous closure evidence identity")
        seen_c.add(key)
        seen_ident[identity] = cleaned.evidence_digest
        closures.append(cleaned)

    obs_t = tuple(sorted(obs, key=lambda o: (o.attempt_id, o.ref, o.cause_id)))
    clo_t = tuple(sorted(closures, key=lambda c: (
        c.obligation_id, c.attempt_id, c.ref, c.evidence_digest)))
    clean = replace(rnd, **f, pr=pr, round_seq=seq, verdict=verdict, complete=complete,
                    previous_round_id=prev, repair_id=repair, incomplete_reasons=reasons,
                    observations=obs_t, closures=clo_t)
    payload = {"round_id": f["round_id"], "round_seq": seq, "run_id": f["run_id"],
               "source_id": f["source_id"], "repo": f["repo"], "pr": pr, "scope": f["scope"],
               "base_sha": f["base_sha"], "head_sha": f["head_sha"],
               "candidate_sha": f["candidate_sha"], "policy_id": f["policy_id"],
               "spec_id": f["spec_id"], "verdict": verdict.value, "complete": complete,
               "provenance_verified": True, "previous_round_id": prev, "repair_id": repair,
               "incomplete_reasons": list(reasons), "recorded_at": rnd.recorded_at,
               "observations": [{k: (v.value if isinstance(v, Severity) else v)
                                 for k, v in o.__dict__.items()} for o in obs_t],
               "closures": [c.__dict__ for c in clo_t]}
    digest = sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return clean, digest


@contextmanager
def _tx(conn):
    if not isinstance(conn, sqlite3.Connection):
        raise ValidationError("expected a caller-owned sqlite3.Connection")
    nested = conn.in_transaction
    if nested:
        conn.execute("SAVEPOINT omb_obl_sp")
    else:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE")
    cur = conn.cursor()
    cur.row_factory = sqlite3.Row
    try:
        yield cur
        cur.close()
        conn.execute("RELEASE SAVEPOINT omb_obl_sp" if nested else "COMMIT")
    except BaseException as exc:
        cur.close()
        try:
            if conn.in_transaction:
                if nested:
                    conn.execute("ROLLBACK TO SAVEPOINT omb_obl_sp")
                    conn.execute("RELEASE SAVEPOINT omb_obl_sp")
                else:
                    conn.execute("ROLLBACK")
        except BaseException as cleanup:
            exc.add_note(f"transaction cleanup failed: {cleanup}")
        raise


@contextmanager
def _read_snapshot(conn):
    if not isinstance(conn, sqlite3.Connection):
        raise ValidationError("expected a caller-owned sqlite3.Connection")
    nested = conn.in_transaction
    if not nested:
        conn.execute("BEGIN")
    try:
        yield
    except BaseException as exc:
        try:
            if not nested and conn.in_transaction:
                conn.execute("ROLLBACK")
        except BaseException as cleanup:
            exc.add_note(f"read transaction cleanup failed: {cleanup}")
        raise
    if not nested and conn.in_transaction:
        conn.execute("ROLLBACK")


def _schema(cur) -> None:
    for stmt in _SCHEMA.split(";"):
        if stmt.strip():
            cur.execute(stmt)


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create ledger tables on the caller's connection."""
    with _tx(conn) as cur:
        _schema(cur)


@dataclass
class _State:
    cause_id: str
    status: str
    reopen_count: int = 0
    opened_context: tuple[str, str, str, str] | None = None
    last_closed_digest: str | None = None
    observation_count: int = 0


def _candidate_key(rnd: Round) -> tuple[str, str, str, str, str, str | None]:
    """Precise candidate identity for proof binding and supplement ordering."""
    return (rnd.base_sha, rnd.head_sha, rnd.candidate_sha,
            rnd.policy_id, rnd.spec_id, rnd.repair_id)


def _project(rounds: tuple[Round, ...], payloads: dict[str, str]):
    """Pure projection: stored rounds -> views, states, closures.

    Rounds are projected in authoritative candidate order: first occurrence of
    each ``_candidate_key``. Later rounds for an earlier candidate supplement
    it and are applied at that candidate's original position before subsequent
    candidates are reprojected. Recorded lineage gaps stay attached to the
    recorded round chain. Each candidate keeps its own proof cache, and the
    live closed set prunes every cache after recurrence.
    """
    grouped: dict[tuple, list[Round]] = {}
    for rnd in rounds:
        grouped.setdefault(_candidate_key(rnd), []).append(rnd)
    ordered = tuple(rnd for group in grouped.values() for rnd in group)
    lineage: dict[str, set[str]] = {}
    for index, rnd in enumerate(rounds):
        gaps: set[str] = set()
        if not rnd.complete:
            gaps.add("incomplete_round")
        gaps.update(f"incomplete_reason:{r}" for r in rnd.incomplete_reasons)
        if index == 0:
            if rnd.round_seq > 1:
                gaps.add("missing_initial_rounds")
            if rnd.previous_round_id is not None:
                gaps.add("unverified_predecessor")
        else:
            recorded_prev = rounds[index - 1]
            if rnd.round_seq > recorded_prev.round_seq + 1:
                gaps.add("sequence_gap")
            if rnd.previous_round_id is None:
                gaps.add("missing_predecessor_link")
            elif rnd.previous_round_id != recorded_prev.round_id:
                gaps.add("unverified_predecessor")
        lineage[rnd.round_id] = gaps
    states: dict[str, _State] = {}
    views, closures_out = [], []
    candidate_closed: dict[tuple, set[str]] = {}
    candidate_by_head: dict[tuple[str, str], tuple] = {}
    prev: Round | None = None
    for rnd in ordered:
        key = _candidate_key(rnd)
        gaps: set[str] = set(lineage[rnd.round_id])
        if prev is not None:
            gaps.update(g for fld, g in (("policy_id", "policy_changed"),
                                         ("spec_id", "spec_changed"),
                                         ("base_sha", "base_changed"))
                        if getattr(rnd, fld) != getattr(prev, fld))
        head_key = (rnd.base_sha, rnd.head_sha)
        first_key = candidate_by_head.setdefault(head_key, key)
        if first_key != key:
            gaps.add("candidate_context_conflict")
        blocking = {_obl(rnd, o.cause_id) for o in rnd.observations
                    if o.severity in BLOCKING_SEVERITIES}
        if rnd.verdict is RoundVerdict.PASS and blocking:
            gaps.add("contradictory_pass")
        closed_now, closed_digest = set(), {}
        for clo in rnd.closures:
            obl = clo.obligation_id
            st = states.get(obl)
            ctx = st.opened_context if st else None
            reason = closure_rejection(
                complete=rnd.complete, rereported=obl in blocking,
                prior_status=st.status if st else None,
                prior_base_sha=ctx[0] if ctx else None,
                prior_candidate_sha=ctx[1] if ctx else None,
                prior_policy_id=ctx[2] if ctx else None,
                prior_spec_id=ctx[3] if ctx else None, base_sha=rnd.base_sha,
                candidate_sha=rnd.candidate_sha, policy_id=rnd.policy_id, spec_id=rnd.spec_id)
            if reason is None and st is not None:
                closed_now.add(obl)
                closed_digest.setdefault(obl, clo.evidence_digest)
            elif reason == "rereported_in_same_round":
                gaps.add("rereported_overrides_closure")
            elif reason == "incomplete_round":
                gaps.add("closure_blocked_by_incomplete_round")
            elif reason == "same_candidate":
                gaps.add("same_candidate_closure")
            elif reason == "context_changed":
                gaps.add("closure_blocked_by_context_change")
            closures_out.append(ClosureView(rnd.round_id, obl, clo.cause_id, clo.attempt_id,
                                            clo.ref, clo.evidence_digest,
                                            clo.related_prior_obligation_id,
                                            reason is None, reason))
        candidate_closed.setdefault(key, set()).update(closed_now)
        reopened, uncertain = set(), set()
        targets = {c.obligation_id for c in rnd.closures}
        ctx_now = (rnd.base_sha, rnd.candidate_sha, rnd.policy_id, rnd.spec_id)
        for o in rnd.observations:
            obl = _obl(rnd, o.cause_id)
            st = states.get(obl) or states.setdefault(obl, _State(o.cause_id, "non_blocking"))
            st.observation_count += 1
        for obl in sorted(set(states) | blocking):
            st = states[obl]
            if obl in blocking:
                if st.status == "verified_closed":
                    st.reopen_count += 1
                    reopened.add(obl)
                st.status, st.opened_context = "open", ctx_now
            elif obl in closed_now:
                st.status, st.last_closed_digest = "verified_closed", closed_digest[obl]
            elif st.status in ("open", "uncertain"):
                st.status = "uncertain"
                uncertain.add(obl)
                if rnd.complete and obl not in targets:
                    gaps.add("unexplained_disappearance")
        live_closed = {obl for obl, st in states.items() if st.status == "verified_closed"}
        for cached in candidate_closed.values():
            cached.intersection_update(live_closed)
        views.append(RoundView(
            rnd.round_id, rnd.round_seq, rnd.run_id, rnd.source_id, rnd.repo, rnd.pr,
            rnd.scope, rnd.base_sha, rnd.head_sha, rnd.candidate_sha, rnd.policy_id,
            rnd.spec_id, rnd.verdict, rnd.complete, rnd.repair_id, rnd.previous_round_id,
            payloads[rnd.round_id], frozenset(blocking),
            frozenset(candidate_closed[key]),
            frozenset(uncertain), frozenset(reopened), tuple(sorted(gaps))))
        prev = rnd
    return tuple(views), states, tuple(closures_out)


def _load(cur, repo: str, pr: int, scope: str) -> tuple[tuple[Round, ...], dict[str, str]]:
    rows = cur.execute("SELECT * FROM obligation_rounds WHERE repo=? AND pr=? AND scope=?"
                       " ORDER BY round_seq", (repo, pr, scope)).fetchall()
    by_id = {r["round_id"]: r for r in rows}
    obs: dict[str, list[Observation]] = {}
    for r in cur.execute("SELECT o.*, b.cause_id FROM obligation_observations o"
                         " JOIN obligations b USING(obligation_id)"
                         " JOIN obligation_rounds q USING(round_id)"
                         " WHERE q.repo=? AND q.pr=? AND q.scope=?"
                         " ORDER BY o.attempt_id, o.ref, b.cause_id", (repo, pr, scope)):
        obs.setdefault(r["round_id"], []).append(Observation(
            r["cause_id"], r["attempt_id"], r["ref"], r["observation_digest"],
            Severity(r["severity"]), True, r["related_prior_obligation_id"]))
    clo: dict[str, list[Closure]] = {}
    for r in cur.execute("SELECT c.*, b.cause_id FROM obligation_closures c"
                         " JOIN obligations b USING(obligation_id)"
                         " JOIN obligation_rounds q USING(round_id)"
                         " WHERE q.repo=? AND q.pr=? AND q.scope=?"
                         " ORDER BY c.obligation_id, c.attempt_id, c.ref, c.evidence_digest",
                         (repo, pr, scope)):
        q = by_id[r["round_id"]]
        clo.setdefault(r["round_id"], []).append(Closure(
            r["cause_id"], r["obligation_id"], q["repo"], q["pr"], q["scope"], q["base_sha"],
            q["candidate_sha"], q["policy_id"], q["spec_id"], q["head_sha"], q["source_id"],
            q["run_id"], q["round_id"], r["attempt_id"], r["ref"],
            r["evidence_digest"], True, r["related_prior_obligation_id"]))
    rounds = tuple(Round(
        r["round_id"], r["round_seq"], r["run_id"], r["source_id"], r["repo"], r["pr"],
        r["scope"], r["base_sha"], r["head_sha"], r["candidate_sha"], r["policy_id"],
        r["spec_id"], RoundVerdict(r["verdict"]), bool(r["complete"]), True,
        tuple(obs.get(r["round_id"], ())), tuple(clo.get(r["round_id"], ())),
        r["previous_round_id"], r["repair_id"],
        tuple(json.loads(r["incomplete_reasons_json"])), r["recorded_at"]) for r in rows)
    return rounds, {r["round_id"]: r["payload_sha256"] for r in rows}


def _foreign_prev(cur, prev_id, data: Round) -> None:
    row = cur.execute("SELECT repo, pr, scope FROM obligation_rounds WHERE round_id=?",
                      (prev_id,)).fetchone()
    if row is not None and (row["repo"], row["pr"], row["scope"]) != (data.repo, data.pr, data.scope):
        raise ForeignEvidenceError("previous_round_id is foreign")


def _prior_ref(cur, obl_id: str | None, repo: str, pr: int) -> None:
    if obl_id is None:
        return
    row = cur.execute("SELECT repo, pr FROM obligations WHERE obligation_id=?",
                      (obl_id,)).fetchone()
    if row is None or row["repo"] != repo or row["pr"] != pr:
        raise ForeignEvidenceError("related prior obligation is foreign or unknown")


def record_round(conn: sqlite3.Connection, rnd: Round) -> RoundView:
    """Atomically validate and persist one round; idempotent on exact replay."""
    data, payload = _normalize(rnd)
    with _tx(conn) as cur:
        _schema(cur)
        existing = cur.execute("SELECT * FROM obligation_rounds WHERE round_id=?",
                               (data.round_id,)).fetchone()
        prior, payloads = _load(cur, data.repo, data.pr, data.scope)
        if existing is not None:
            if (existing["payload_sha256"] == payload and existing["repo"] == data.repo
                    and existing["pr"] == data.pr and existing["scope"] == data.scope):
                views, _, _ = _project(prior, payloads)
                return replace(next(v for v in views if v.round_id == data.round_id), replayed=True)
            raise RoundConflictError(f"round_id {data.round_id!r} exists with different content")
        if prior:
            latest = prior[-1]
            if data.round_seq < latest.round_seq:
                raise RoundOrderingError("round_seq is earlier than the latest round")
            if data.round_seq == latest.round_seq:
                raise RoundConflictError("round_seq is already occupied")
            if data.previous_round_id is not None and data.previous_round_id != latest.round_id:
                _foreign_prev(cur, data.previous_round_id, data)
                if any(r.round_id == data.previous_round_id for r in prior):
                    raise RoundOrderingError("previous_round_id is superseded, not latest")
        elif data.previous_round_id is not None:
            _foreign_prev(cur, data.previous_round_id, data)
        _, prior_states, _ = _project(prior, payloads)
        for o in data.observations:
            _prior_ref(cur, o.related_prior_obligation_id, data.repo, data.pr)
        for clo in data.closures:
            _prior_ref(cur, clo.related_prior_obligation_id, data.repo, data.pr)
            st = prior_states.get(clo.obligation_id)
            if st is None or st.status == "non_blocking":
                raise ForeignEvidenceError(
                    "closure must target an existing prior blocking obligation in this scope")
        views, _, _ = _project(prior + (data,), {**payloads, data.round_id: payload})
        for o in data.observations:
            cur.execute("INSERT OR IGNORE INTO obligations VALUES (?,?,?,?)",
                        (_obl(data, o.cause_id), data.repo, data.pr, o.cause_id))
        cur.execute("INSERT INTO obligation_rounds VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (data.round_id, data.repo, data.pr, data.scope, data.round_seq, data.run_id,
                     data.source_id, data.base_sha, data.head_sha, data.candidate_sha,
                     data.policy_id, data.spec_id, data.verdict.value,
                     1 if data.complete else 0, data.previous_round_id, data.repair_id,
                     json.dumps(list(data.incomplete_reasons)), data.recorded_at, payload))
        cur.executemany("INSERT INTO obligation_observations VALUES (?,?,?,?,?,?,?)",
                        [(data.round_id, _obl(data, o.cause_id), o.attempt_id, o.ref,
                          o.observation_digest, o.severity.value,
                          o.related_prior_obligation_id) for o in data.observations])
        cur.executemany("INSERT INTO obligation_closures VALUES (?,?,?,?,?,?)",
                        [(data.round_id, c.obligation_id, c.attempt_id, c.ref,
                          c.evidence_digest, c.related_prior_obligation_id)
                         for c in data.closures])
        return next(v for v in views if v.round_id == data.round_id)


def get_scope_state(conn: sqlite3.Connection, *, repo: str, pr: int, scope: str) -> ScopeState:
    """Return confirmed open, verified closed, uncertain, gaps and history."""
    repo = _text(repo, "repo", "repo")
    pr = _pos_int(pr, "pr")
    scope = _text(scope, "ident", "scope")
    with _read_snapshot(conn):
        cur = conn.cursor()
        cur.row_factory = sqlite3.Row
        try:
            names = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"obligations", "obligation_rounds", "obligation_closures"}.issubset(names):
                raise LedgerError("review obligation ledger schema is not initialized")
            rounds, payloads = _load(cur, repo, pr, scope)
        finally:
            cur.close()
    views, states, closures = _project(rounds, payloads)
    observations = tuple(ObservationView(d.round_id, _obl(d, o.cause_id), o.cause_id,
                                         o.attempt_id, o.ref, o.observation_digest,
                                         o.severity, o.related_prior_obligation_id)
                         for d in rounds for o in d.observations)
    grouped: dict[str, list[ObligationView]] = {s.value: [] for s in ObligationStatus}
    for obl, st in sorted(states.items(), key=lambda kv: kv[1].cause_id):
        grouped[st.status].append(ObligationView(
            obl, st.cause_id, ObligationStatus(st.status), st.reopen_count,
            st.observation_count, st.last_closed_digest))
    if views:
        all_gaps = tuple(sorted({g for v in views for g in v.tracking_gaps}))
        latest_gaps = views[-1].tracking_gaps
        history_intact = not all_gaps
    else:
        all_gaps = latest_gaps = ("no_rounds_recorded",)
        history_intact = False
    return ScopeState(
        repo, pr, scope, views[-1].round_id if views else None,
        views[-1].round_seq if views else None, len(views),
        tuple(grouped["open"]), tuple(grouped["verified_closed"]), tuple(grouped["uncertain"]),
        tuple(v for v in grouped["open"] if v.reopen_count > 0), tuple(grouped["non_blocking"]),
        observations, closures, views, all_gaps, latest_gaps, history_intact)


__all__ = [
    "AUTHORIZES_MERGE", "BLOCKING_SEVERITIES", "Closure", "ClosureEvidenceInput",
    "ClosureView", "ForeignEvidenceError", "LedgerError", "ObligationLedgerError",
    "ObligationStatus", "ObligationView", "Observation", "ObservationInput",
    "ObservationView", "Round", "RoundConflictError", "RoundInput",
    "RoundOrderingError", "RoundVerdict", "RoundView", "SCHEMA_VERSION",
    "SHADOW_ONLY", "ScopeState", "Severity", "UnverifiedProvenanceError",
    "ValidationError", "closure_rejection", "ensure_schema", "get_scope_state",
    "make_obligation_id", "record_round",
]
