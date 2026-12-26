"""Isolated, durable replay queue. Never opened by the default CLI or the merge gate.

The adapter supplies an opaque generation per verified subscription. No destination,
credential, sender, scheduler or production enable switch lives in this module.
"""

import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import timedelta

from .assessment import iso, utc
from .events import CANDIDATE, candidate, envelope, validate
from .journal import private_db
from .registry import digest

SCHEMA = (
    """CREATE TABLE readers (
        generation TEXT PRIMARY KEY, since TEXT NOT NULL, expires TEXT NOT NULL,
        position INTEGER NOT NULL, occurrence TEXT, revoked INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE deliveries (
        generation TEXT NOT NULL, event TEXT NOT NULL, body TEXT NOT NULL,
        status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, due TEXT NOT NULL,
        PRIMARY KEY(generation, event))""",
)
LIVE = "status IN ('queued','leased')"


def _last(source):
    if source is None:
        return 0, None
    row = source.execute(
        "SELECT position,snapshot FROM changes WHERE project=? AND experiment=? AND revision=? "
        "ORDER BY position DESC LIMIT 1",
        CANDIDATE,
    ).fetchone()
    return (row[0], json.loads(row[1])) if row else (0, None)


def _revoke(db, generation):
    db.execute("UPDATE readers SET revoked=1 WHERE generation=?", (generation,))
    db.execute(f"UPDATE deliveries SET status='revoked' WHERE generation=? AND {LIVE}", (generation,))


class ReplayOutbox:
    """A separate transaction for the subscription watermark and its pending event."""

    def __init__(self, registry, journal):
        self.registry = registry
        self.entry = candidate(registry)
        self.limits = registry.policy["notifications"]
        self.journal = journal

    @contextmanager
    def _db(self, write=True):
        with private_db(
            self.journal.directory, "experiment-replay.sqlite3", 0x4F4D4502, SCHEMA, write=write
        ) as db:
            if db is not None:
                db.row_factory = sqlite3.Row
            yield db

    def enroll(self, generation, now, expires, *, renewal=False):
        if (
            not isinstance(generation, str)
            or not re.fullmatch("[a-f0-9]{64}", generation)
            or not 0 < (utc(expires) - utc(now)).total_seconds() <= self.limits["max_subscription_seconds"]
        ):
            raise ValueError("invalid generation or expiration")
        with self._db() as db:
            if renewal:
                changed = db.execute(
                    "UPDATE readers SET expires=? WHERE generation=? AND revoked=0 "
                    "AND since<=? AND expires>?",
                    (expires, generation, now, now),
                )
                if changed.rowcount != 1:
                    raise ValueError("inactive generation")
                return
            with self.journal.connection() as source:
                pos, state = _last(source)
                occurrence = state["occurrence"] if state else None
                db.execute(
                    "INSERT INTO readers VALUES(?,?,?,?,?,0)", (generation, now, expires, pos, occurrence)
                )

    def revoke(self, generation):
        with self._db() as db:
            _revoke(db, generation)

    def inspect(self, generation):
        with self._db(write=False) as db:
            if db is None:
                return []
            rows = db.execute(
                "SELECT event,status,attempts,due FROM deliveries WHERE generation=? ORDER BY rowid",
                (generation,),
            )
            return [dict(row) for row in rows]

    def _fresh(self, stamp, now):
        return 0 <= (utc(now) - utc(stamp)).total_seconds() < self.limits["max_event_age_seconds"]

    def _project(self, db, generation, now):
        reader = db.execute("SELECT * FROM readers WHERE generation=?", (generation,)).fetchone()
        if not reader or reader["revoked"]:
            return None
        if not reader["since"] <= now < reader["expires"]:
            _revoke(db, generation)
            return None
        with self.journal.connection() as source:
            position, state = _last(source)
        if position < reader["position"]:
            _revoke(db, generation)
            return None
        if state is None:
            return None
        if state["updated_at"] > now:
            # A stale reader clock must not consume a future change or send its predecessor.
            return None
        if state["observation"]["definition"] != digest([self.entry, self.registry.policy]):
            _revoke(db, generation)
            return None
        # Only the current occurrence is actionable. Intermediate closed states must
        # not be backfilled, even when several journal entries arrive during downtime.
        active = state["occurrence"]
        changed = reader["occurrence"] != active
        fresh = bool(
            active and state["detected_at"] >= reader["since"] and self._fresh(state["detected_at"], now)
        )
        if changed or not fresh:
            db.execute(
                f"UPDATE deliveries SET status=? WHERE generation=? AND {LIVE}",
                ("superseded" if changed else "expired", generation),
            )
        if position > reader["position"]:
            if changed and fresh:
                body = envelope(self.registry, generation, state)
                db.execute(
                    "INSERT INTO deliveries(generation,event,body,status,due) VALUES(?,?,?,'queued',?)",
                    (generation, body["eventId"], json.dumps(body, sort_keys=True), now),
                )
            db.execute(
                "UPDATE readers SET position=?, occurrence=? WHERE generation=?",
                (position, active, generation),
            )
        return envelope(self.registry, generation, state) if fresh else None

    def project(self, generation, now):
        utc(now)
        with self._db() as db:
            self._project(db, generation, now)

    def claim(self, generation, now):
        """Lease a current delivery once. A lost response is retryable with the same event ID."""
        stamp = utc(now)
        with self._db() as db:
            expected = self._project(db, generation, now)
            if expected is None:
                return None
            key = generation, expected["eventId"]
            row = db.execute(
                f"SELECT * FROM deliveries WHERE generation=? AND event=? AND {LIVE} AND due<=?", (*key, now)
            ).fetchone()
            if not row or validate(self.registry, json.loads(row["body"])) != expected:
                return None
            if row["attempts"] >= self.limits["max_attempts"]:
                db.execute("UPDATE deliveries SET status='exhausted' WHERE generation=? AND event=?", key)
                return None
            db.execute(
                "UPDATE deliveries SET status='leased', attempts=attempts+1, due=? "
                "WHERE generation=? AND event=?",
                (iso(stamp + timedelta(seconds=60)), *key),
            )
            return expected, row["attempts"] + 1

    def current(self, generation, now, packet):
        """Check the lease and the journal again immediately before crossing a transport boundary."""
        utc(now)
        body, attempt = packet
        with self._db() as db:
            expected = self._project(db, generation, now)
            if not expected or validate(self.registry, body) != expected:
                return False
            return bool(
                db.execute(
                    "SELECT 1 FROM deliveries WHERE generation=? AND event=? AND status='leased' "
                    "AND attempts=? AND due>?",
                    (generation, expected["eventId"], attempt, now),
                ).fetchone()
            )

    def finish(self, generation, now, packet, status, *, retry_after=0, jitter=0):
        stamp = utc(now)
        body, attempt = packet
        if (
            type(status) is not int
            or type(retry_after) is not int
            or retry_after < 0
            or type(jitter) is not int
            or not 0 <= jitter <= 30
        ):
            raise ValueError("invalid response metadata")
        with self._db() as db:
            expected = self._project(db, generation, now)
            if not expected or validate(self.registry, body) != expected:
                return False
            key = generation, expected["eventId"], attempt
            lease = db.execute(
                "SELECT 1 FROM deliveries WHERE generation=? AND event=? AND attempts=? "
                "AND status='leased' AND due>?",
                (*key, now),
            ).fetchone()
            if not lease:
                return False
            due = now
            if status == 410:
                _revoke(db, generation)
                return True
            if 200 <= status < 300:
                result = "accepted"
            elif status in (0, 408, 429) or 500 <= status < 600:
                result = "exhausted"
                if attempt < self.limits["max_attempts"]:
                    wait = max(retry_after, self.limits["initial_backoff_seconds"][attempt - 1]) + jitter
                    due = iso(stamp + timedelta(seconds=min(wait, self.limits["max_event_age_seconds"])))
                    expires = db.execute(
                        "SELECT expires FROM readers WHERE generation=?", (generation,)
                    ).fetchone()[0]
                    result = (
                        "queued" if due < expires and self._fresh(expected["timestamp"], due) else "expired"
                    )
            else:
                result = "too_large" if status == 413 else "permanent_failure"
            db.execute(
                "UPDATE deliveries SET status=?, due=? WHERE generation=? AND event=? AND attempts=?",
                (result, due, *key),
            )
            return True
