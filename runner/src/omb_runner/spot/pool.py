"""Hand off idle Spot VMs using the same local transaction as their cost receipt."""
from contextlib import closing, contextmanager
import fcntl
import json
import os
import sqlite3
import subprocess
import time

from . import gce
from .policy import WARM_SECONDS, Policy, Unavailable, charge, open_ledger


@contextmanager
def _cleanup_lock(directory):
    fd = os.open(directory / "spot-cleanup.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def park(ticket, worker):
    """Reserve all remaining lifetime until reuse or confirmed deletion refunds the difference."""
    now = int(time.time())
    if worker.deadline <= now or not worker.spot or not worker.policy.reuse:
        return
    rate = worker.policy.spot_rate
    hold = charge(rate, worker.deadline - now)
    ticket.idle = {
        "token": worker.token, "id": worker.instance_id, "zone": worker.zone,
        "key": worker.host_key, "parked": now, "deadline": worker.deadline, "rate": rate, "hold": hold,
    }
    ticket.used += hold
    worker.retained = True


def _refund(receipt, item, now):
    gap = min(item["hold"], charge(item["rate"], now - item["parked"]))
    return item["hold"] - gap, receipt


def claim(policy, duration, ticket):
    """Take a single idle instance from the same UTC month. No idle row exists while a check is running."""
    if not policy.reuse:
        return None
    db = open_ledger(policy)
    if db is None:
        return None
    with closing(db):
        db.execute("BEGIN IMMEDIATE")
        now = int(time.time())
        row = db.execute(
            """SELECT idle.receipt, idle.data
               FROM idle
               JOIN charges ON charges.rowid = idle.receipt
               WHERE idle.policy=? AND idle.draining=0 AND idle.parked>?
                 AND idle.deadline>? AND charges.month=?
               ORDER BY idle.deadline LIMIT 1""",
            (policy.fingerprint(), now - WARM_SECONDS, now + duration, ticket.month),
        ).fetchone()
        if not row:
            return None
        receipt, item = row[0], json.loads(row[1])
        worker = gce.Worker.restore(policy, item)
        # A shorter batch can borrow a long-lived VM. Keep its previous hold
        # until settlement in case the controller dies before deleting or parking it.
        ticket.refund = _refund(receipt, item, now)
        db.execute("DELETE FROM idle WHERE receipt=?", (receipt,))
        db.commit()
        return worker


def release_due(*, now: int | None = None):
    """Called by the existing resume --due tick. Never start a VM or touch b."""
    try:
        policy = Policy.read()
        db = open_ledger(policy)
        if db is None:
            return {}
        with closing(db), _cleanup_lock(policy.ledger.parent) as acquired:
            if not acquired:
                return {"spot_cleanup": {"status": "skipped_locked"}}
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='idle'").fetchone():
                return {}
            current = int(time.time()) if now is None else int(now)
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE idle SET draining=1 WHERE parked<=?", (current - WARM_SECONDS,))
            rows = db.execute("SELECT receipt,data FROM idle WHERE draining=1").fetchall()
            db.commit()
            if not rows:
                return {}
            released, failed = [], []
            for receipt, raw in rows:
                try:
                    item = json.loads(raw)
                    worker = gce.Worker.restore(policy, item)
                    worker.delete_spot()
                    refund_at = int(time.time()) if now is None else int(now)
                    with db:
                        # Concurrent ticks may both observe a draining row.
                        db.execute("BEGIN IMMEDIATE")
                        if db.execute("SELECT 1 FROM idle WHERE receipt=?", (receipt,)).fetchone():
                            refund = _refund(receipt, item, refund_at)
                            db.execute("UPDATE charges SET amount=amount-? WHERE rowid=?", refund)
                            db.execute("DELETE FROM idle WHERE receipt=?", (receipt,))
                    released.append(receipt)
                except (Unavailable, OSError, ValueError, TypeError, KeyError, AttributeError,
                        subprocess.SubprocessError, sqlite3.Error):
                    failed.append(receipt)
            return {"spot_cleanup": {"released": released, "failed": failed}}
    except FileNotFoundError:
        return {}
    except (Unavailable, OSError, ValueError, sqlite3.Error):
        return {"spot_cleanup": {"status": "unavailable"}}
