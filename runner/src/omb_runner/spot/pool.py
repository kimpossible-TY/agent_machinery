"""Hand off idle Spot VMs using the same local transaction as their cost receipt."""
from contextlib import closing
import json
import sqlite3
import subprocess
import time

from . import gce
from .policy import Policy, Unavailable, WARM_SECONDS, charge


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


def _retire(db, receipt, item, now):
    gap = min(item["hold"], charge(item["rate"], now - item["parked"]))
    db.execute("UPDATE charges SET amount=amount-? WHERE rowid=?", (item["hold"] - gap, receipt))
    db.execute("DELETE FROM idle WHERE receipt=?", (receipt,))


def claim(policy, duration):
    """Take a single idle instance. No idle row exists while a check is running."""
    if not policy.reuse:
        return None
    with closing(sqlite3.connect(policy.ledger, timeout=10)) as db:
        db.execute("BEGIN IMMEDIATE")
        now = int(time.time())
        row = db.execute(
            """SELECT receipt, data FROM idle WHERE policy=? AND draining=0 AND parked>?
               AND deadline>? ORDER BY deadline LIMIT 1""",
            (policy.fingerprint(), now - WARM_SECONDS, now + duration),
        ).fetchone()
        if not row:
            return None
        receipt, item = row[0], json.loads(row[1])
        worker = gce.Worker.restore(policy, item)
        _retire(db, receipt, item, now)
        db.commit()
        return worker


def release_due():
    """Called by the existing resume --due tick. Never start a VM or touch b."""
    try:
        policy = Policy.read()
        if not policy.ledger.is_file():
            return {}
        with closing(sqlite3.connect(policy.ledger, timeout=10)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='idle'").fetchone():
                return {}
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE idle SET draining=1 WHERE parked<=?", (int(time.time()) - WARM_SECONDS,))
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
                    with db:
                        # Concurrent ticks may both observe a draining row.
                        db.execute("BEGIN IMMEDIATE")
                        if db.execute("SELECT 1 FROM idle WHERE receipt=?", (receipt,)).fetchone():
                            _retire(db, receipt, item, int(time.time()))
                    released.append(receipt)
                except (Unavailable, OSError, ValueError, TypeError, KeyError, AttributeError,
                        subprocess.SubprocessError, sqlite3.Error):
                    failed.append(receipt)
            return {"spot_cleanup": {"released": released, "failed": failed}}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, sqlite3.Error):
        return {"spot_cleanup": {"status": "unavailable"}}
