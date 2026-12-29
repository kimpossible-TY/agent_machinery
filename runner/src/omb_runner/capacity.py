"""Cross-process VM admission. One local database per trusted execution host."""
from contextlib import closing, contextmanager
from contextvars import ContextVar
import math
import os
from pathlib import Path
import sqlite3
import sys
import time

WAIT_SECONDS = 1800
_PEAK = ContextVar("observed_peak", default=0)


def sample(rss):
    if rss and rss > _PEAK.get():
        _PEAK.set(math.ceil(rss))


def available_mb():
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def owner(pid):
    # Include start time and boot ID to distinguish PID reuse and VM restarts.
    try:
        fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b") ", 1)[1].split()
        if fields[0] in (b"Z", b"X"):
            return None
        stamp = fields[19]
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip() + ":" + stamp.decode()
    except (FileNotFoundError, ProcessLookupError):
        return None


def connect(root):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = root / "capacity.sqlite3"
    if root.is_symlink() or path.is_symlink():
        raise ValueError("unsafe shared capacity path")
    db = sqlite3.connect(path, timeout=15, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE IF NOT EXISTS tickets (
          id INTEGER PRIMARY KEY AUTOINCREMENT, pid INTEGER, owner TEXT, job TEXT,
          kind TEXT, bucket TEXT, active INTEGER DEFAULT 0, generation INTEGER DEFAULT 0,
          requested REAL, started REAL, reserved INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS cli_groups (
          ticket INTEGER PRIMARY KEY, pgid INTEGER NOT NULL, boot TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS quota (
          bucket TEXT PRIMARY KEY, until_ts INTEGER DEFAULT 0, ceiling INTEGER,
          successes INTEGER DEFAULT 0, raised_at INTEGER DEFAULT 0, generation INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS usage (
          kind TEXT PRIMARY KEY, seconds REAL, updated INTEGER);
        CREATE TABLE IF NOT EXISTS peaks (kind TEXT PRIMARY KEY, mb INTEGER);
    """)
    return db


@contextmanager
def transaction(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


# Relative shares of model time under contention. Idle shares are loaned.
WEIGHTS = {"implement": 15, "review": 40, "fix": 20, "reverify": 15, "merge": 10}


def workload(run, *, coding=False):
    if coding:
        return "fix" if run.get("retry_count") else "implement"
    if run.get("retry_count"):
        return "reverify"
    return "merge" if run.get("context", {}).get("merge_candidate") else "review"


def memory_class(kind):
    # Scheduling lanes change between retries. Retain the pre-lane peak keys.
    if kind in ("implement", "fix"):
        return "worker"
    if kind in ("review", "merge", "reverify"):
        return "verifier"
    return kind


def usage(db, now):
    # Decay rather than accumulating an unbounded debt during idle periods.
    return {kind: seconds * 0.5 ** (max(0, now - updated) / 300)
            for kind, seconds, updated in db.execute("SELECT kind,seconds,updated FROM usage")}


def priority(row, active, spent, now):
    if now - row["requested"] >= 60:
        return (0, 0, 0)
    kind = row["kind"]
    peers = sum(a["job"] == row["job"] for a in active)
    occupied = sum(a["kind"] == kind for a in active)
    cost = (spent.get(kind, 0) + 30 * occupied) / WEIGHTS.get(kind, 1)
    return (1, peers, cost)


def group_alive(db, ticket):
    group = db.execute("SELECT pgid,boot FROM cli_groups WHERE ticket=?", (ticket,)).fetchone()
    if group is None:
        return False
    pgid, boot = group
    if Path("/proc/sys/kernel/random/boot_id").read_text().strip() != boot:
        return False
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A leader can exit before its workers. Zombies no longer consume a slot.
    for path in Path("/proc").glob("[0-9]*/stat"):
        try:
            fields = path.read_bytes().rsplit(b") ", 1)[1].split()
        except (FileNotFoundError, ProcessLookupError):
            continue
        except PermissionError:
            return True
        if int(fields[2]) == pgid and fields[0] not in (b"X", b"Z"):
            return True
    return False


def release(db, ticket):
    if group_alive(db, ticket):
        # finish() may have returned while descendants outlive their leader.
        db.execute("UPDATE tickets SET pid=0 WHERE id=?", (ticket,))
        return False
    db.execute("DELETE FROM cli_groups WHERE ticket=?", (ticket,))
    db.execute("DELETE FROM tickets WHERE id=?", (ticket,))
    return True


def exec_reserved(root, ticket, argv):
    # Register from inside the new session *before* exec. If the parent died
    # and its reservation was reclaimed first, the model will never start.
    pid = os.getpid()
    if os.getpgrp() != pid or os.getsid(0) != pid:
        raise RuntimeError("expected a fresh CLI session")
    with closing(connect(root)) as db, transaction(db):
        row = db.execute("SELECT * FROM tickets WHERE id=? AND active=1", (ticket,)).fetchone()
        if not row or row["pid"] != os.getppid() or owner(row["pid"]) != row["owner"]:
            raise RuntimeError("lost VM capacity reservation")
        db.execute("INSERT INTO cli_groups VALUES (?,?,?)",
                   (ticket, pid, row["owner"].split(":")[0]))
    os.execvp(argv[0], argv)


def select_ticket(db, config, free, now, runs):
    """Skip blocked groups. Prefer a run without a reviewer, then FIFO."""
    rows = db.execute("SELECT * FROM tickets ORDER BY id").fetchall()
    live = []
    for row in rows:
        if owner(row["pid"]) != row["owner"] and release(db, row["id"]):
            continue
        if (row["kind"] == "run") == runs:
            live.append(row)
    active = [row for row in live if row["active"]]
    pending = [row for row in live if not row["active"]]
    if free is None:
        return None
    # Conservatively reserve a full observed peak until completion. MemAvailable
    # may already reflect some of it, but never counts an unstarted child.
    budget = free - config.linux_critical_mem_available_mb
    budget -= db.execute("SELECT coalesce(sum(reserved),0) FROM tickets WHERE active=1").fetchone()[0]
    limit = config.max_parallel_verifiers
    peaks = {}
    for kind, mb in db.execute("SELECT kind,mb FROM peaks"):
        key = memory_class(kind)
        peaks[key] = max(peaks.get(key, 0), mb)

    def reservation(peak):
        amount = max(1536, math.ceil(peak * 1.2))
        return min(amount, config.max_subprocess_rss_mb) if config.max_subprocess_rss_mb else amount

    if runs:
        # New runners must leave room for at least one model process.
        minimum = 512 + reservation(max(peaks.values(), default=0))
        if len(active) >= config.max_concurrent_runs or not pending or budget < minimum:
            return None
        # Prefer draining existing reviews before feeding more work. Ageing
        # restores FIFO for long-waiting tasks. No idle reserved slots.
        pending.sort(key=lambda r: (0 if now - r["requested"] >= 60 else
                                    2 if r["bucket"] == "implement" else 1))
        return pending[0]["id"], 512, 0
    if len(active) >= limit:
        return None
    groups = {r["bucket"]: r for r in db.execute("SELECT * FROM quota")}
    spent = usage(db, now)
    pending.sort(key=lambda r: priority(r, active, spent, now))
    for row in pending:
        group = row["bucket"]
        q = groups[group]
        cap = 1 if group in config.serialized_quota_groups else min(limit, q["ceiling"])
        if now < q["until_ts"] or sum(a["bucket"] == group for a in active) >= cap:
            continue
        reserve = reservation(peaks.get(memory_class(row["kind"]), 0))
        if budget >= reserve:
            return row["id"], reserve, q["generation"]
    return None


def finish(db, ticket, result, config, now, peak):
    with transaction(db):
        row = db.execute("SELECT * FROM tickets WHERE id=?", (ticket,)).fetchone()
        release(db, ticket)
        if not row or not row["active"] or row["kind"] == "run":
            return
        if row["kind"] in WEIGHTS:
            total = usage(db, now).get(row["kind"], 0) + max(1, now - row["started"])
            db.execute("INSERT OR REPLACE INTO usage VALUES (?,?,?)", (row["kind"], total, now))
        if peak:
            db.execute("""INSERT INTO peaks VALUES (?,?) ON CONFLICT(kind)
                          DO UPDATE SET mb=max(excluded.mb,cast(mb*0.9 AS INTEGER))""",
                       (memory_class(row["kind"]), peak))
        group = row["bucket"]
        if result and result.status == "quota_429":
            delay = result.retry_after_sec or config.default_quota_cooldown_sec
            delay = max(1, min(delay, 2**62))
            db.execute("""UPDATE quota SET until_ts=max(until_ts,?), ceiling=1, successes=0,
                          generation=generation+1, raised_at=max(raised_at,?) WHERE bucket=?""",
                       (now + delay, now + delay, group))
        elif result and result.status == "ok":
            db.execute("""UPDATE quota SET successes=successes+1
                          WHERE bucket=? AND generation=? AND until_ts<=?""",
                       (group, row["generation"], now))
            db.execute("""UPDATE quota SET successes=0, raised_at=?, ceiling=ceiling+1
                          WHERE bucket=? AND successes>=4 AND raised_at<=? AND ceiling<?""",
                       (now, group, now - 120, config.max_parallel_verifiers))
        else:
            db.execute("UPDATE quota SET successes=0 WHERE bucket=?", (group,))


class Ticket:
    result = None
    cooldown = 0
    expired = False
    key = None
    deadline = None

    def wait(self, interval):
        if self.deadline is not None:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                self.expired = True
                return False
            interval = min(interval, remaining)
        time.sleep(interval)
        if self.deadline is not None and time.monotonic() >= self.deadline:
            self.expired = True
            return False
        return True

    def command(self, argv):
        if self.key is None:
            return argv
        return [sys.executable, "-I", "-B", str(Path(__file__).resolve()),
                str(self.root), str(self.key), *argv]


@contextmanager
def admit(config, job, kind="run", group=None):
    ticket = Ticket()
    if os.environ.get("OMB_VM_CAPACITY") != "1":
        yield ticket
        return
    ticket.deadline = time.monotonic() + WAIT_SECONDS
    ticket.root = Path.home() / ".local/state/omb-capacity"
    with closing(connect(ticket.root)) as db:
        pid = os.getpid()
        identity = owner(pid)
        if not identity:
            raise RuntimeError("VM capacity requires Linux procfs")
        group = group or "unknown"
        with transaction(db):
            db.execute("INSERT OR IGNORE INTO quota(bucket,ceiling) VALUES (?,?)",
                       (group, config.max_parallel_verifiers))
            key = db.execute("""INSERT INTO tickets(pid,owner,job,kind,bucket,requested)
                                VALUES(?,?,?,?,?,?)""",
                             (pid, identity, job, kind, group, time.time())).lastrowid
        token = _PEAK.set(0)
        try:
            while True:
                with transaction(db):
                    now = int(time.time())
                    if kind != "run":
                        until = db.execute("SELECT until_ts FROM quota WHERE bucket=?", (group,)).fetchone()[0]
                        if until > now:
                            ticket.cooldown = until - now
                            break
                    winner = select_ticket(db, config, available_mb(), now, kind == "run")
                    if winner and winner[0] == key:
                        ticket.key = key
                        db.execute("""UPDATE tickets SET active=1,started=?,reserved=?,generation=?
                                      WHERE id=?""", (now, winner[1], winner[2], key))
                        break
                if not ticket.wait(0.25):
                    break
            yield ticket
        finally:
            peak = _PEAK.get()
            _PEAK.reset(token)
            finish(db, key, ticket.result, config, int(time.time()), peak)


if __name__ == "__main__":
    exec_reserved(Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3:])
