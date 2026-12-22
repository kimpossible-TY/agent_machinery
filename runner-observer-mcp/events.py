"""Offline shadow evaluator for runner pause notifications.

This module owns the caller-owned shadow store and the pure decision function
used before anything is shown to a human.  It never writes to the runner
database, never starts a server and never claims a real wake-up.

Contract summary
----------------
* A notification is displayable only for a *current* actionable pause with
  trusted, fresh, matching host evidence.
* Missing evidence defaults to suppression.  PM text is not an input at all.
* Deliveries are deduplicated by ``(source generation, event id, recipient)``
  only after acknowledgement.
* Receiver receipt and supervisor refetch are separate milestones.
* A newer occurrence, cancellation, source replacement, expiry or changed
  evidence closes the earlier request.
* A historical-only transition keeps its occurrence and resolution and never
  reconstructs a historical candidate SHA from the current run row.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import wraps
import hashlib
import json
from pathlib import Path
import sqlite3
import time
import uuid
from typing import Any, Callable, Protocol

from reader import (
    APPROVAL_FIELDS,
    EVIDENCE_TTL_SECONDS,
    PAUSE_ACTIONS,
    PAUSED_STATES,
    ObserverError,
    _safe_fingerprint,
    _safe_int,
    _safe_label,
    _safe_run_id,
    _safe_sha,
)

AUTHORIZED_RECIPIENT = "Supervisor"
DISPLAY_TTL_SECONDS = 5 * 60
FALLBACK_POLL_INTERVAL_SECONDS = 15 * 60

# Decision reason codes (stable; safe for display/logging).
REASONS = frozenset({
    "display",
    "not_paused",
    "not_actionable",
    "missing_evidence",
    "evidence_scope_mismatch",
    "unauthorized_recipient",
    "stale_occurrence",
    "future_evidence",
    "stale_evidence",
    "candidate_mismatch",
    "missing_fingerprint",
    "fingerprint_mismatch",
    "duplicate",
    "historical",
    "closed",
    "invalid_run",
})


@dataclass(frozen=True)
class Evidence:
    """Current evidence supplied by a trusted host-side provider."""

    run_id: str
    occurrence: int
    candidate_sha: str
    observed_at: int
    fingerprint: str | None = None
    generation: str | None = None
    project: str | None = None
    recipient: str = AUTHORIZED_RECIPIENT


class EvidenceProvider(Protocol):
    def current(self, run_id: str, now: int) -> Evidence | None:
        ...


class StaticEvidenceProvider:
    """Test/dev provider.  The trusted host owns the real implementation."""

    def __init__(self, evidence: dict[str, Evidence] | None = None):
        self._evidence = dict(evidence or {})

    def set(self, evidence: Evidence) -> None:
        self._evidence[evidence.run_id] = evidence

    def current(self, run_id: str, now: int) -> Evidence | None:
        return self._evidence.get(run_id)


def _view_parts(view: dict) -> tuple[dict | None, str | None]:
    if not isinstance(view, dict):
        return None, None
    if isinstance(view.get("item"), dict):
        source = view.get("source") if isinstance(view.get("source"), dict) else {}
        generation = source.get("generation")
        return view["item"], generation if isinstance(generation, str) else None
    generation = view.get("source_generation")
    return view, generation if isinstance(generation, str) else None


def _suppressed(reason: str, *, item: dict | None = None) -> dict:
    result = {
        "display": False,
        "reason": reason,
        "display_id": None,
        "run_id": item.get("run_id") if item else None,
        "occurrence": None,
        "action": None,
        "candidate_sha": None,
        "may_change_foreground_focus": False,
        "requires_real_screen_permission": False,
        "gui_pass": False,
        "real_wake_claimed": False,
    }
    if reason == "historical":
        result["historical"] = True
    return result


def evaluate_notification(
    view: dict,
    evidence: Evidence | None,
    *,
    now: int,
    recipient: str = AUTHORIZED_RECIPIENT,
) -> dict:
    """Pure decision function.  No PM/caller note argument exists on purpose."""
    item, _generation = _view_parts(view)
    source = view.get("source") if isinstance(view, dict) else None
    if not isinstance(source, dict) or not _safe_label(_generation) or not _safe_label(source.get("project")):
        return _suppressed("invalid_run")
    if item is None or _safe_run_id(item.get("run_id")) is None:
        return _suppressed("invalid_run")
    if recipient != AUTHORIZED_RECIPIENT:
        return _suppressed("unauthorized_recipient", item=item)
    state = item.get("state")
    if state not in PAUSED_STATES:
        return _suppressed("not_paused", item=item)
    pause = item.get("pause")
    if not isinstance(pause, dict) or pause.get("actionable") is not True:
        return _suppressed("not_actionable", item=item)
    occurrence = _safe_int(pause.get("occurrence"), minimum=0)
    if occurrence is None:
        return _suppressed("not_actionable", item=item)
    if evidence is None:
        return _suppressed("missing_evidence", item=item)
    if (evidence.generation != _generation or evidence.project != view.get("source", {}).get("project")
            or evidence.recipient != recipient or evidence.run_id != item.get("run_id")):
        return _suppressed("evidence_scope_mismatch", item=item)
    if _safe_int(evidence.occurrence, minimum=1) != occurrence:
        return _suppressed("stale_occurrence", item=item)
    current_sha = _safe_sha(item.get("current_sha"))
    if current_sha != item.get("candidate_sha"):
        return _suppressed("candidate_mismatch", item=item)
    evidence_sha = _safe_sha(evidence.candidate_sha)
    if current_sha is None or evidence_sha is None or current_sha != evidence_sha:
        return _suppressed("candidate_mismatch", item=item)
    observed_at = _safe_int(evidence.observed_at, minimum=0)
    if observed_at is None:
        return _suppressed("missing_evidence", item=item)
    if observed_at > now:
        return _suppressed("future_evidence", item=item)
    if now - observed_at > EVIDENCE_TTL_SECONDS:
        return _suppressed("stale_evidence", item=item)

    action = pause.get("action")
    if field := APPROVAL_FIELDS.get(PAUSE_ACTIONS.get(pause.get("reason"))):
        if APPROVAL_FIELDS.get(action) != field:
            return _suppressed("evidence_scope_mismatch", item=item)
        pending = pause.get(field)
        pending = pending if isinstance(pending, dict) else {}
        required = _safe_fingerprint(pending.get("fingerprint"))
        pending_sha = _safe_sha(pending.get("sha"))
        if pending_sha is None or pending_sha != evidence_sha:
            return _suppressed("candidate_mismatch", item=item)
        if required is None or evidence.fingerprint is None:
            return _suppressed("missing_fingerprint", item=item)
        if not isinstance(evidence.fingerprint, str) or evidence.fingerprint != required:
            return _suppressed("fingerprint_mismatch", item=item)

    gui = pause.get("gui") if isinstance(pause.get("gui"), dict) else None
    result = {
        "display": True,
        "reason": "display",
        "display_id": None,
        "run_id": item.get("run_id"),
        "occurrence": occurrence,
        "action": action,
        "candidate_sha": current_sha,
        "may_change_foreground_focus": bool(
            gui and gui.get("may_change_foreground_focus") is True
        ),
        "requires_real_screen_permission": bool(
            gui and gui.get("pending_real_screen_permission") is True
        ),
        # A pending live GUI pause can never be reported as a GUI pass.
        "gui_pass": False,
        "real_wake_claimed": False,
        "evidence_observed_at": observed_at,
        "evidence_ttl_seconds": EVIDENCE_TTL_SECONDS,
    }
    return result


def display_recheck_reason(row, view, evidence, now):
    """Classify the current display for every milestone and poll."""
    if row["state"] == "closed":
        return row["close_reason"]
    if now - row["created_at"] > DISPLAY_TTL_SECONDS:
        return "expired"
    item, generation = _view_parts(view)
    if item is None or generation != row["source_generation"] or view.get("source", {}).get("project") != row["project"]:
        return "source_replaced"
    if item.get("run_id") != row["run_id"]:
        return "superseded"
    if item.get("state") not in PAUSED_STATES:
        return "not_paused"
    pause = item.get("pause") or {}
    if pause.get("occurrence") != row["occurrence"] or pause.get("action") != row["action"]:
        return "superseded"
    if item.get("candidate_sha") != row["candidate_sha"] or item.get("current_sha") != row["candidate_sha"]:
        return "candidate_changed"
    if field := APPROVAL_FIELDS.get(row["action"]):
        pending = pause.get(field) or {}
        if pending.get("sha") != row["candidate_sha"] or pending.get("fingerprint") != row["fingerprint"]:
            return "evidence_changed"
    decision = evaluate_notification(view, evidence, now=now)
    if decision["reason"] in ("missing_evidence", "stale_evidence", "future_evidence"):
        return "evidence_unavailable"
    if not decision["display"] or evidence.fingerprint != row["fingerprint"]:
        return "evidence_changed"
    return None


def atomic(method):
    """Serialize the read, decision, and write of one shadow transition."""
    @wraps(method)
    def run(store, *args, **kwargs):
        if store._conn.in_transaction:
            return method(store, *args, **kwargs)
        store._conn.execute("BEGIN IMMEDIATE")
        try:
            result = method(store, *args, **kwargs)
            store._conn.commit()
            return result
        except BaseException:
            store._conn.rollback()
            raise
    return run


class ShadowStore:
    """Caller-owned local store for receipt/refetch/dedupe state.

    This path is separate from the runner database.  It is safe to keep on a
    laptop or in an agent workspace and survives process restarts.
    """

    SCHEMA = """
    CREATE TABLE IF NOT EXISTS shadow_requests (
      display_id              TEXT PRIMARY KEY,
      source_generation       TEXT NOT NULL,
      project                 TEXT NOT NULL,
      recipient               TEXT NOT NULL,
      run_id                  TEXT NOT NULL,
      occurrence              INTEGER NOT NULL,
      action                  TEXT,
      candidate_sha           TEXT,
      fingerprint             TEXT,
      evidence_observed_at    INTEGER,
      state                   TEXT NOT NULL,
      resolution              TEXT,
      created_at              INTEGER NOT NULL,
      acknowledged_at         INTEGER,
      receipt_at              INTEGER,
      refetched_at            INTEGER,
      closed_at               INTEGER,
      close_reason            TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_shadow_run ON shadow_requests(run_id, created_at);
    CREATE INDEX IF NOT EXISTS idx_shadow_gen ON shadow_requests(source_generation, state);
    CREATE TABLE IF NOT EXISTS inbox (
      generation TEXT NOT NULL, seq INTEGER NOT NULL, run_id TEXT NOT NULL,
      state TEXT NOT NULL, disposition TEXT NOT NULL DEFAULT 'pending',
      PRIMARY KEY (generation, seq)
    );
    CREATE TABLE IF NOT EXISTS shadow_meta (
      key   TEXT PRIMARY KEY,
      value TEXT NOT NULL
    );
    """

    def __init__(
        self,
        path: str | Path,
        *,
        time_fn: Callable[[], float] = time.time,
    ):
        self.path = Path(path)
        self._time = time_fn
        self._conn = sqlite3.connect(str(self.path), timeout=2.0, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        tables = {r[0] for r in self._conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        if tables.difference({"shadow_requests", "shadow_meta", "inbox"}):
            self._conn.close()
            raise ObserverError("invalid_shadow_store")
        self._conn.executescript(self.SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "ShadowStore":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    def _now(self) -> int:
        return int(self._time())

    def _row(self, display_id: str) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM shadow_requests WHERE display_id = ?", (display_id,)
        ).fetchone()

    def get(self, display_id: str) -> dict | None:
        row = self._row(display_id)
        return dict(row) if row is not None else None

    def active_displays(self, generation):
        return self._conn.execute(
            "SELECT display_id FROM shadow_requests WHERE source_generation=? "
            "AND state NOT IN ('closed','historical')", (generation,)).fetchall()

    def latest_for_key(
        self, generation: str, occurrence: int, recipient: str
    ) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM shadow_requests "
            "WHERE source_generation = ? AND occurrence = ? AND recipient = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (generation, occurrence, recipient),
        ).fetchone()

    def open_for_run(self, generation: str, run_id: str) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM shadow_requests "
            "WHERE source_generation = ? AND run_id = ? "
            "AND state NOT IN ('closed', 'historical') "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (generation, run_id),
        ).fetchone()

    def active_for_run(self, generation: str, run_id: str) -> list[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM shadow_requests "
            "WHERE source_generation = ? AND run_id = ? "
            "AND state NOT IN ('closed', 'historical') "
            "ORDER BY created_at ASC, rowid ASC",
            (generation, run_id),
        ).fetchall()

    def _insert(
        self,
        *,
        display_id: str,
        generation: str,
        project: str,
        recipient: str,
        run_id: str,
        occurrence: int,
        action: str | None,
        candidate_sha: str | None,
        fingerprint: str | None,
        observed_at: int | None,
        state: str,
        resolution: str | None,
        now: int,
    ) -> None:
        self._conn.execute(
            "INSERT INTO shadow_requests ("
            "display_id, source_generation, project, recipient, run_id, occurrence, "
            "action, candidate_sha, fingerprint, evidence_observed_at, state, "
            "resolution, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                display_id,
                generation,
                project,
                recipient,
                run_id,
                occurrence,
                action,
                candidate_sha,
                fingerprint,
                observed_at,
                state,
                resolution,
                now,
            ),
        )

    @atomic
    def _close(self, display_id: str, reason: str, now: int) -> None:
        self._conn.execute(
            "UPDATE shadow_requests SET state = 'closed', closed_at = ?, "
            "close_reason = ?, resolution = ? "
            "WHERE display_id = ? AND state NOT IN ('closed','historical')",
            (now, reason, reason, display_id),
        )

    @staticmethod
    def _display_id(
        generation: str,
        occurrence: int,
        recipient: str,
        candidate_sha: str | None,
        fingerprint: str | None,
    ) -> str:
        digest = hashlib.sha256(
            "\0".join([
                generation,
                str(occurrence),
                recipient,
                candidate_sha or "",
                fingerprint or "",
            ]).encode("utf-8")
        ).hexdigest()
        return digest[:32]

    @staticmethod
    def _same_evidence(row: sqlite3.Row, evidence: Evidence) -> bool:
        return (
            row["candidate_sha"] == evidence.candidate_sha
            and row["fingerprint"] == evidence.fingerprint
        )

    @atomic
    def deliver(
        self,
        view: dict,
        evidence: Evidence | None,
        *,
        now: int | None = None,
        recipient: str = AUTHORIZED_RECIPIENT,
    ) -> dict:
        """Evaluate and persist one delivery attempt.

        Dedupe is only consumed after :meth:`acknowledge`.  Repeated delivery
        before acknowledgement returns the same display identity.
        """
        ts = self._now() if now is None else int(now)
        if recipient != AUTHORIZED_RECIPIENT:
            return _suppressed("unauthorized_recipient")
        self.expire(now=ts)
        item, generation = _view_parts(view)
        decision = evaluate_notification(view, evidence, now=ts, recipient=recipient)
        if item is None or decision["reason"] == "invalid_run":
            return decision
        if generation is None:
            # The evaluator requires an envelope carrying the source
            # generation so dedupe can never cross generations.
            return _suppressed("invalid_run", item=item)
        self.replace_source(generation, now=ts)
        run_id = item["run_id"]
        project = (view.get("source") or {}).get("project") if isinstance(view.get("source"), dict) else None
        project = project if isinstance(project, str) else "unknown"
        occurrence = _safe_int((item.get("pause") or {}).get("occurrence"), minimum=0)
        if occurrence is None:
            occurrence = _safe_int((item.get("last_event") or {}).get("seq"), minimum=0)

        if occurrence is not None:
            newest = self._conn.execute(
                "SELECT MAX(occurrence) FROM shadow_requests WHERE source_generation=? AND run_id=?",
                (generation, run_id)).fetchone()[0]
            if newest is not None and newest > occurrence:
                return _suppressed("stale_occurrence", item=item)
            for prior in self.active_for_run(generation, run_id):
                reason = display_recheck_reason(prior, view, evidence, ts)
                if reason not in (None, "evidence_unavailable"):
                    self._close(prior["display_id"], reason, ts)

        if not decision["display"]:
            if (
                decision["reason"] == "not_paused"
                and item.get("state") in {"DONE", "BLOCKED", "FAILED", "CANCELLED"}
                and occurrence is not None
            ):
                self.record_history(generation, project, run_id, occurrence, recipient, ts)
                return _suppressed("historical", item=item)
            return decision

        occurrence = decision["occurrence"]
        assert evidence is not None
        key_row = self.latest_for_key(generation, occurrence, recipient)
        renew = (key_row is not None and key_row["close_reason"] == "expired"
                 and key_row["acknowledged_at"] is None and self._same_evidence(key_row, evidence))
        if key_row is not None and not renew:
            display_id = key_row["display_id"]
            if key_row["acknowledged_at"] is not None:
                if not self._same_evidence(key_row, evidence):
                    self._close(display_id, "evidence_changed", ts)
                return {**decision, "display": False, "reason": "duplicate",
                        "display_id": display_id, "duplicate": True}
            if key_row["state"] in ("closed", "historical"):
                return {**decision, "display": False, "reason": "closed",
                        "display_id": display_id, "close_reason": key_row["close_reason"]}
            if not self._same_evidence(key_row, evidence):
                self._close(display_id, "evidence_changed", ts)
                return {**decision, "display": False, "reason": "closed",
                        "display_id": display_id, "close_reason": "evidence_changed"}
            return {**decision, "display_id": display_id, "duplicate": False}

        fingerprint = evidence.fingerprint
        display_id = self._display_id(
            generation, occurrence, recipient, evidence.candidate_sha, fingerprint
        )
        if renew:
            # Late acknowledgements for the expired lease must stay closed.
            display_id = uuid.uuid4().hex
        self._insert(
            display_id=display_id,
            generation=generation,
            project=project,
            recipient=recipient,
            run_id=run_id,
            occurrence=occurrence,
            action=decision.get("action"),
            candidate_sha=evidence.candidate_sha,
            fingerprint=fingerprint,
            observed_at=evidence.observed_at,
            state="pending",
            resolution=None,
            now=ts,
        )
        result = dict(decision)
        result["display_id"] = display_id
        result["duplicate"] = False
        return result

    @atomic
    def record_history(self, generation, project, run_id, occurrence, recipient, now):
        """Record only the observed occurrence, never a later candidate's SHA."""
        for active in self.active_for_run(generation, run_id):
            if active["occurrence"] <= occurrence:
                self._close(active["display_id"], "not_paused", now)
        display_id = self._display_id(generation, occurrence, recipient, None, None)
        if self._row(display_id) is None:
            self._insert(display_id=display_id, generation=generation, project=project,
                         recipient=recipient, run_id=run_id, occurrence=occurrence, action=None,
                         candidate_sha=None, fingerprint=None, observed_at=None,
                         state="historical", resolution="historical", now=now)

    @atomic
    def recheck_display(self, display_id, view, proof, *, milestone=None):
        row = self._row(display_id)
        if row is None:
            raise ObserverError("not_found")
        now = self._now()
        reason = display_recheck_reason(row, view, proof, now)
        if reason == "evidence_unavailable":
            raise ObserverError(reason)
        if reason is not None:
            self._close(display_id, reason, now)
        if milestone == "ack":
            return self.acknowledge(display_id, now=now)
        if milestone == "receipt":
            return self.record_receipt(display_id, now=now)

    @atomic
    def acknowledge(self, display_id: str, *, now: int | None = None) -> dict:
        ts = self._now() if now is None else int(now)
        self.expire(now=ts)
        row = self._row(display_id)
        if row is None:
            raise ObserverError("not_found")
        if row["state"] in ("closed", "historical"):
            return {
                "ack": "closed",
                "display_id": display_id,
                "state": row["state"],
                "close_reason": row["close_reason"],
            }
        if row["acknowledged_at"] is not None:
            return {
                "ack": "duplicate",
                "display_id": display_id,
                "state": row["state"],
                "acknowledged_at": row["acknowledged_at"],
            }
        self._conn.execute(
            "UPDATE shadow_requests SET acknowledged_at = ?, state = 'acknowledged' "
            "WHERE display_id = ? AND acknowledged_at IS NULL",
            (ts, display_id),
        )
        self.finish_occurrence(row["source_generation"], row["occurrence"])
        return {
            "ack": "recorded",
            "display_id": display_id,
            "state": "acknowledged",
            "acknowledged_at": ts,
        }

    @atomic
    def finish_occurrence(self, generation, seq):
        self._conn.execute("UPDATE inbox SET disposition='finished' WHERE generation=? AND seq=?", (generation, seq))
        # A later acknowledgement cannot consume an earlier outstanding item.
        frontier = self._conn.execute(
            "SELECT MAX(seq) FROM inbox WHERE generation=? AND disposition='finished' "
            "AND seq < COALESCE((SELECT MIN(seq) FROM inbox WHERE generation=? AND disposition='pending'), 9223372036854775807)",
            (generation, generation)).fetchone()[0]
        if frontier is not None:
            self._set_cursor(generation, frontier, self._now())

    @atomic
    def close_run(self, generation, run_id, reason, now):
        for row in self.active_for_run(generation, run_id):
            self._close(row["display_id"], reason, now)

    @atomic
    def check_scope(self, scope, generation):
        """Invalidate open displays when an operator replaces the underlying DB."""
        bound = self._conn.execute("SELECT value FROM shadow_meta WHERE key=?", ("scope:" + generation,)).fetchone()
        if bound is None or bound[0] == scope:
            return True
        self._conn.execute("UPDATE shadow_requests SET state='closed', closed_at=?, "
                           "close_reason='source_replaced', resolution='source_replaced' "
                           "WHERE source_generation=? AND state NOT IN ('closed','historical')",
                           (self._now(), generation))
        return False

    @atomic
    def reset_scan(self, scope, generation):
        self.replace_source(generation)
        bound = self._conn.execute("SELECT value FROM shadow_meta WHERE key=?", ("scope:" + generation,)).fetchone()
        if bound and bound[0] != scope:
            raise ObserverError("cursor_expired")
        self._conn.execute("DELETE FROM shadow_meta WHERE key=?", ("scan:" + scope,))

    @atomic
    def ingest(self, reader, project, limit):
        scope = reader._source_key()
        generation = reader.config.source_generation
        key = "scan:" + scope
        self.replace_source(generation)
        binding = "scope:" + generation
        self._conn.execute("INSERT OR IGNORE INTO shadow_meta VALUES (?,?)", (binding, scope))
        if self._conn.execute("SELECT value FROM shadow_meta WHERE key=?", (binding,)).fetchone()[0] != scope:
            raise ObserverError("cursor_expired")
        row = self._conn.execute("SELECT value FROM shadow_meta WHERE key=?", (key,)).fetchone()
        page = reader.list_events(project, after=row[0] if row else None, limit=limit)
        self._conn.executemany("INSERT OR IGNORE INTO inbox(generation,seq,run_id,state) VALUES (?,?,?,?)",
            [(generation,e["seq"],e["run_id"],e["to_state"]) for e in page["items"]])
        self._conn.execute("INSERT OR REPLACE INTO shadow_meta VALUES (?,?)", (key,page["page"]["next_cursor"]))
        return self._conn.execute("SELECT * FROM inbox WHERE generation=? AND disposition='pending' ORDER BY seq",
                                  (generation,)).fetchall()

    @atomic
    def record_receipt(self, display_id: str, *, now: int | None = None) -> dict:
        ts = self._now() if now is None else int(now)
        self.expire(now=ts)
        row = self._row(display_id)
        if row is None:
            raise ObserverError("not_found")
        if row["state"] == "closed":
            return {"receipt": "closed", "display_id": display_id, "close_reason": row["close_reason"]}
        if row["acknowledged_at"] is None:
            raise ObserverError("not_acknowledged")
        if row["receipt_at"] is not None:
            return {
                "receipt": "duplicate",
                "display_id": display_id,
                "receipt_at": row["receipt_at"],
            }
        self._conn.execute(
            "UPDATE shadow_requests SET receipt_at = ?, state = 'receipted' "
            "WHERE display_id = ? AND receipt_at IS NULL",
            (ts, display_id),
        )
        return {"receipt": "recorded", "display_id": display_id, "receipt_at": ts}

    @atomic
    def refetch(
        self,
        display_id: str,
        view: dict,
        *,
        evidence: Evidence | None = None,
        now: int | None = None,
    ) -> dict:
        ts = self._now() if now is None else int(now)
        row = self._row(display_id)
        if row is None:
            raise ObserverError("not_found")
        if row["acknowledged_at"] is None:
            raise ObserverError("not_acknowledged")
        if row["state"] == "closed":
            return {
                "state": "closed",
                "display_id": display_id,
                "close_reason": row["close_reason"],
                "refetched_at": row["refetched_at"],
            }
        reason = display_recheck_reason(row, view, evidence, ts)
        if reason == "evidence_unavailable":
            return {"state": "unavailable", "display_id": display_id, "error": reason}
        if reason is not None:
            self._close(display_id, reason, ts)
            return {"state": "closed", "display_id": display_id, "close_reason": reason}
        if row["receipt_at"] is None:
            raise ObserverError("not_receipted")
        refetched_at = ts if row["refetched_at"] is None else row["refetched_at"]
        self._conn.execute(
            "UPDATE shadow_requests SET refetched_at = ?, state = 'refetched' "
            "WHERE display_id = ?",
            (refetched_at, display_id),
        )
        return {
            "state": "refetched",
            "display_id": display_id,
            "refetched_at": refetched_at,
            "occurrence_match": True,
        }

    @atomic
    def replace_source(self, new_generation: str, *, now: int | None = None) -> int:
        ts = self._now() if now is None else int(now)
        if self._conn.execute("SELECT 1 FROM shadow_meta WHERE key=?", ("retired:" + new_generation,)).fetchone():
            raise ObserverError("cursor_expired")
        old = self._conn.execute("SELECT value FROM shadow_meta WHERE key='current_generation'").fetchone()
        if old and old[0] != new_generation:
            self._conn.execute("INSERT OR IGNORE INTO shadow_meta VALUES (?,?)", ("retired:" + old[0], str(ts)))
        self._conn.execute("INSERT OR REPLACE INTO shadow_meta VALUES ('current_generation',?)", (new_generation,))
        cur = self._conn.execute(
            "UPDATE shadow_requests SET state = 'closed', closed_at = ?, "
            "close_reason = 'source_replaced', resolution = 'source_replaced' "
            "WHERE source_generation != ? AND state NOT IN ('closed','historical')",
            (ts, new_generation),
        )
        return cur.rowcount

    @atomic
    def expire(self, *, now: int | None = None) -> int:
        ts = self._now() if now is None else int(now)
        cur = self._conn.execute(
            "UPDATE shadow_requests SET state = 'closed', closed_at = ?, "
            "close_reason = 'expired', resolution = 'expired' "
            "WHERE state NOT IN ('closed', 'historical') AND created_at < ?",
            (ts, ts - DISPLAY_TTL_SECONDS),
        )
        return cur.rowcount

    # --------------------------------------------------------------- meta
    def _set_cursor(
        self, generation: str, occurrence: int, now: int
    ) -> None:
        key = f"cursor:{generation}"
        previous = self.last_acknowledged_cursor(generation)
        if occurrence < previous:
            return
        statement = (
            "INSERT INTO shadow_meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )
        params = (key, json.dumps({"after": occurrence, "at": now}, sort_keys=True))
        self._conn.execute(statement, params)

    def last_acknowledged_cursor(self, generation: str) -> int:
        row = self._conn.execute(
            "SELECT value FROM shadow_meta WHERE key = ?", (f"cursor:{generation}",)
        ).fetchone()
        if row is None:
            return 0
        try:
            value = json.loads(row["value"])
        except (TypeError, ValueError):
            return 0
        after = value.get("after") if isinstance(value, dict) else None
        return after if isinstance(after, int) and not isinstance(after, bool) and after >= 0 else 0

    def rows_for_run(self, run_id: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM shadow_requests WHERE run_id = ? ORDER BY created_at ASC, rowid ASC",
            (run_id,),
        ).fetchall()
        return [dict(row) for row in rows]


class ShadowEvaluator:
    """Offline observer loop: read events, recheck the run, decide, never wake."""

    fallback_poll_interval_seconds = FALLBACK_POLL_INTERVAL_SECONDS

    def __init__(
        self,
        reader: Any,
        store: ShadowStore,
        provider: EvidenceProvider,
        *,
        time_fn: Callable[[], float] = time.time,
    ):
        self.reader = reader
        self.store = store
        self.provider = provider
        self._time = time_fn

    def _now(self) -> int:
        return int(self._time())

    def _check_source(self):
        if not self.store.check_scope(self.reader._source_key(), self.reader.config.source_generation):
            raise ObserverError("cursor_expired")

    def resnapshot(self, project):
        """Explicitly recover a retention gap, keeping the inbox and receipt ledger."""
        self._check_source()
        snapshot = self.reader.list_runs(project)
        self.store.reset_scan(self.reader._source_key(), self.reader.config.source_generation)
        return snapshot

    def observe(self, project: str, *, limit: int = 25) -> list[dict]:
        """Return decisions for events after the last acknowledged cursor.

        Observing never advances the cursor.  Only :meth:`acknowledge` does.
        """
        self._check_source()
        generation = self.reader.config.source_generation
        decisions = []
        self.store.expire(now=self._now())
        pending = self.store.ingest(self.reader, project, limit)
        for row in self.store.active_displays(generation):
            try:
                self._recheck_target(row["display_id"])
            except ObserverError as exc:
                if exc.code not in ("evidence_unavailable", "source_unavailable", "deadline_exceeded"):
                    raise
        for event in pending:
            run_id, seq = event["run_id"], event["seq"]
            try:
                view = self.reader.get_run(project, run_id)
            except ObserverError as exc:
                if exc.code == "not_found":
                    self.store.close_run(generation, run_id, exc.code, self._now())
                    self.store.finish_occurrence(generation, seq)
                continue
            item = view["item"]
            now = self._now()
            if event["state"] in {"DONE", "BLOCKED", "FAILED", "CANCELLED"}:
                self.store.record_history(generation, project, run_id, seq, AUTHORIZED_RECIPIENT, now)
                self.store.finish_occurrence(generation, seq)
                continue
            if event["state"] not in PAUSED_STATES:
                for row in self.store.active_for_run(generation, run_id):
                    if row["occurrence"] < seq:
                        self.store._close(row["display_id"], "superseded", now)
                self.store.finish_occurrence(generation, seq)
                continue
            if (item.get("pause") or {}).get("occurrence") != seq or item["state"] != event["state"]:
                for row in self.store.active_for_run(generation, run_id):
                    if row["occurrence"] == seq:
                        self.store._close(row["display_id"], "not_paused", now)
                self.store.record_history(generation, project, run_id, seq, AUTHORIZED_RECIPIENT, now)
                self.store.finish_occurrence(generation, seq)
                decisions.append(_suppressed("historical", item=item))
                continue
            proof = self.provider.current(run_id, now)
            self._check_source()
            current = self.reader.get_run(project, run_id)
            if (current["item"].get("pause") or {}).get("occurrence") != seq:
                # Reconcile this inbox row on the next pass. A slow evidence
                # provider may have observed a run that already moved on.
                continue
            decision = self.store.deliver(current, proof)
            decisions.append(decision)
            if decision["reason"] in ("duplicate", "closed", "not_actionable"):
                self.store.finish_occurrence(generation, seq)
        return decisions

    def _recheck_target(self, display_id, milestone=None):
        self._check_source()
        row = self.store.get(display_id)
        if row is None or row["source_generation"] != self.reader.config.source_generation or row["project"] != self.reader.config.project:
            raise ObserverError("not_found")
        proof = self.provider.current(row["run_id"], self._now())
        self._check_source()
        try:
            view = self.reader.get_run(row["project"], row["run_id"])
        except ObserverError as exc:
            if exc.code == "not_found":
                self.store.close_run(row["source_generation"], row["run_id"], exc.code, self._now())
                return self.store.recheck_display(display_id, {}, None, milestone=milestone)
            else:
                raise
            return
        return self.store.recheck_display(display_id, view, proof, milestone=milestone)

    def acknowledge(self, display_id: str) -> dict:
        return self._recheck_target(display_id, "ack")

    def record_receipt(self, display_id: str) -> dict:
        return self._recheck_target(display_id, "receipt")

    def refetch(self, display_id: str, project: str) -> dict:
        self._check_source()
        row = self.store.get(display_id)
        if (row is None or project != self.reader.config.project or row["project"] != project
                or row["source_generation"] != self.reader.config.source_generation):
            raise ObserverError("not_found")
        proof = self.provider.current(row["run_id"], self._now())
        self._check_source()
        try:
            view = self.reader.get_run(project, row["run_id"])
        except ObserverError as exc:
            if exc.code == "not_found":
                self.store.close_run(row["source_generation"], row["run_id"], exc.code, self._now())
                return {"state": "closed", "display_id": display_id, "close_reason": exc.code}
            return {"state": "unavailable", "display_id": display_id, "error": exc.code}
        return self.store.refetch(display_id, view, evidence=proof)
