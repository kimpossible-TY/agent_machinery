"""Host-owned admission for a batch of replayable checks. Money is integer micro-USD."""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time

USD = 1_000_000
ZONES = ("asia-northeast3-c", "asia-northeast3-a", "asia-northeast3-b")


class Unavailable(RuntimeError):
    """Infrastructure failure, never a test failure or a reason to edit product code."""


class ApprovalRequired(Unavailable):
    """No new paid work without an operator decision."""


def _private_json(path: Path) -> dict:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size > 65536):
            raise ValueError(f"private regular file required: {path.name}")
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"expected object: {path.name}")
    return data


@dataclass(frozen=True)
class Policy:
    project: str
    repo: str
    image: str
    user: str
    key: str
    standard: str
    standard_id: str
    standard_key: str
    commands: list[str]
    spot_rate: int
    standard_rate: int

    @classmethod
    def read(cls, repo: str) -> Policy:
        directory = Path.home() / ".config/omb-runner"
        if directory.resolve().is_relative_to(Path(repo).resolve()):
            raise ValueError("spot configuration must be outside the checkout")
        cfg = _private_json(directory / "spot.json")
        if cfg.keys() != cls.__annotations__.keys():
            raise ValueError("invalid spot configuration keys")
        policy = cls(**cfg)
        for field, pattern in (
            ("project", r"[a-z][a-z0-9-]{4,28}[a-z0-9]"),
            ("image", r"projects/[a-z][a-z0-9-]+/global/images/[a-z][a-z0-9-]{0,62}"),
            ("user", r"[a-z_][a-z0-9_-]{0,30}"),
            ("standard", r"[a-z][a-z0-9-]{0,62}"),
            ("standard_id", r"[0-9]{1,20}"),
            ("standard_key", r"ssh-ed25519 [a-zA-Z0-9+/]+=*"),
        ):
            value = getattr(policy, field)
            if not isinstance(value, str) or not re.fullmatch(pattern, value):
                raise ValueError(f"invalid spot field: {field}")
        if not isinstance(policy.key, str) or not Path(policy.key).is_absolute():
            raise ValueError("absolute SSH identity path required")
        if policy.repo != str(Path(repo).resolve()):
            raise ValueError("spot checkout does not match operator configuration")
        if (not isinstance(policy.commands, list) or not policy.commands
                or not all(isinstance(x, str) and x.strip() and "\0" not in x for x in policy.commands)):
            raise ValueError("explicit replayable commands required")
        for rate in (policy.spot_rate, policy.standard_rate):
            if type(rate) is not int or not 0 < rate <= 100 * USD:
                raise ValueError("positive integer micro-USD hourly rate required")
        return policy

    def fingerprint(self) -> str:
        return hashlib.sha256(json.dumps(vars(self), sort_keys=True).encode()).hexdigest()

    @property
    def ledger(self) -> Path:
        return Path.home() / ".local/state/omb-runner/spot" / self.project / "charges.sqlite3"


def charge(rate: int, seconds: int) -> int:
    return (rate * max(60, seconds) + 3599) // 3600


@dataclass
class Reservation:
    zones: tuple[str, ...]
    hold: int
    estimate: int
    used: int = 0

    def summary(self) -> dict:
        return {
            "estimated_month_usd": self.estimate / USD,
            "credit_warning": self.estimate >= 40 * USD,
            "reserved_usd": self.hold / USD,
            "routes": list(self.zones),
        }


@contextmanager
def reserve(policy: Policy, duration: int, *, urgent: bool, approval: str | None = None,
            standard_only: bool = False):
    """Commit a hold before any VM call. Interrupted controllers leave their hold intact."""
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    budget = _private_json(Path.home() / ".config/omb-runner/spot-budget.json")
    other = budget.get("other_micro_usd")
    if (budget.get("month") != month or budget.get("project") != policy.project
            or type(other) is not int or not 0 <= other <= 1_000_000 * USD):
        raise Unavailable("supply a current UTC month/project and non-negative other_micro_usd")
    path = policy.ledger
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(path, timeout=10)) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS charges (
            month TEXT NOT NULL, started INTEGER NOT NULL, amount INTEGER NOT NULL,
            settled INTEGER NOT NULL DEFAULT 0, approval TEXT UNIQUE)""")
        db.execute("BEGIN IMMEDIATE")
        booked, = db.execute(
            "SELECT COALESCE(SUM(amount),0) FROM charges WHERE month=?", (month,)
        ).fetchone()
        estimate = booked + other
        spot = 0 if standard_only else 2 * charge(policy.spot_rate, duration)
        # b is shared. Its operator's idle timer, not this client, owns shutdown.
        standard = charge(policy.standard_rate, duration + 45 * 60)
        if standard_only and not approval:
            raise Unavailable("missing fallback approval")
        allow_standard = approval or urgent or estimate + spot + standard <= 50 * USD
        hold = spot + (standard if allow_standard else 0)
        if not approval and estimate + hold > 60 * USD:
            raise ApprovalRequired(
                f"estimated ${estimate/USD:.2f} plus up to ${hold/USD:.2f} exceeds $60"
            )
        routes = ZONES if allow_standard else ZONES[:2]
        ticket = Reservation(ZONES[2:] if standard_only else routes, hold, estimate)
        row = db.execute(
            "INSERT INTO charges(month,started,amount,approval) VALUES(?,?,?,?)",
            (month, int(time.time()), hold, approval),
        ).lastrowid
        db.commit()
        yield ticket
        # Leave the full reservation in place on crash, interruption or uncertain cleanup.
        db.execute("UPDATE charges SET amount=?, settled=1 WHERE rowid=?", (ticket.used, row))
        db.commit()
