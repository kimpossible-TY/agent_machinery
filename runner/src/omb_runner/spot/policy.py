"""Host-owned admission for a batch of replayable checks. Money is integer micro-USD."""
from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

USD = 1_000_000
IDLE_SECONDS = 45 * 60
WARM_SECONDS = 10 * 60
ZONES = ("asia-northeast3-c", "asia-northeast3-a", "asia-northeast3-b")
INSTANCE_ID_RE = r"[0-9]{1,20}"
ED25519_BLOB_RE = r"[a-zA-Z0-9+/]+=*"
HOST_KEY_RE = rf"ssh-ed25519 {ED25519_BLOB_RE}"


def valid_instance_id(value) -> bool:
    return isinstance(value, str) and re.fullmatch(INSTANCE_ID_RE, value) is not None


def valid_ed25519_blob(value) -> bool:
    return isinstance(value, str) and re.fullmatch(ED25519_BLOB_RE, value) is not None


def valid_host_key(value) -> bool:
    return isinstance(value, str) and re.fullmatch(HOST_KEY_RE, value) is not None


def worker_lifetime(policy: Policy, duration: int) -> int:
    """Single lifetime calculation shared by budget quotes and VM creation."""
    return duration + (WARM_SECONDS if policy.reuse else 0)


class Unavailable(RuntimeError):
    """Infrastructure failure, never a test failure or a reason to edit product code."""


class ApprovalRequired(Unavailable):
    """No new paid work without an operator decision."""

    def __init__(self, message, quote):
        super().__init__(message)
        self.quote = quote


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
    local_commands: list[str] = field(default_factory=list)
    reuse: bool = True

    @classmethod
    def read(cls, repo: str | None = None) -> Policy:
        directory = Path.home() / ".config/omb-runner"
        cfg = _private_json(directory / "spot.json")
        if repo is None:
            repo = cfg.get("repo")
        if not isinstance(repo, str) or directory.resolve().is_relative_to(Path(repo).resolve()):
            raise ValueError("spot configuration must be outside the checkout")
        cfg.setdefault("local_commands", [])
        cfg.setdefault("reuse", True)
        if type(cfg["reuse"]) is not bool:
            raise ValueError("reuse must be boolean")
        if cfg.keys() != cls.__annotations__.keys():
            raise ValueError("invalid spot configuration keys")
        policy = cls(**cfg)
        for name, pattern in (
            ("project", r"[a-z][a-z0-9-]{4,28}[a-z0-9]"),
            ("image", r"projects/[a-z][a-z0-9-]+/global/images/[a-z][a-z0-9-]{0,62}"),
            ("user", r"[a-z_][a-z0-9_-]{0,30}"),
            ("standard", r"[a-z][a-z0-9-]{0,62}"),
            ("standard_id", INSTANCE_ID_RE),
            ("standard_key", HOST_KEY_RE),
        ):
            value = getattr(policy, name)
            if not isinstance(value, str) or not re.fullmatch(pattern, value):
                raise ValueError(f"invalid spot field: {name}")
        if not isinstance(policy.key, str) or not Path(policy.key).is_absolute():
            raise ValueError("absolute SSH identity path required")
        for key_path in (Path(policy.key), Path(policy.key + ".pub")):
            if key_path.resolve().is_relative_to(Path(repo).resolve()):
                raise ValueError("SSH identity must be outside the checkout")
        if policy.repo != str(Path(repo).resolve()):
            raise ValueError("spot checkout does not match operator configuration")
        for commands in (policy.commands, policy.local_commands):
            if not isinstance(commands, list) or not all(
                isinstance(x, str) and x.strip() and "\0" not in x and len(json.dumps(x)) < 60000
                for x in commands
            ):
                raise ValueError("invalid command list")
        if not policy.commands or set(policy.commands).intersection(policy.local_commands):
            raise ValueError("explicit, disjoint Linux and local commands required")
        for rate in (policy.spot_rate, policy.standard_rate):
            if type(rate) is not int or not 0 < rate <= 100 * USD:
                raise ValueError("positive integer micro-USD hourly rate required")
        return policy

    def read_public_key(self) -> str:
        """Open and validate the SSH public key without following links."""
        path = Path(self.key + ".pub")
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError as exc:
            raise Unavailable("invalid SSH identity file or permissions") from exc
        with os.fdopen(fd, "rb") as f:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o022 or info.st_size > 8192):
                raise Unavailable("invalid SSH identity file or permissions")
            raw = f.read(8193)
        if len(raw) > 8192:
            raise Unavailable("invalid SSH identity file or permissions")
        try:
            lines = [line.strip() for line in raw.decode("utf-8").splitlines() if line.strip()]
        except UnicodeDecodeError as exc:
            raise Unavailable("dedicated ed25519 identity required") from exc
        if len(lines) != 1:
            raise Unavailable("dedicated ed25519 identity required")
        pubkey = lines[0].split()
        if (len(pubkey) < 2 or pubkey[0] != "ssh-ed25519"
                or not valid_ed25519_blob(pubkey[1])):
            raise Unavailable("dedicated ed25519 identity required")
        return pubkey[1]

    def validate_identity(self):
        """Detect missing, invalid, or non-private SSH files before buying compute. Never read the private key."""
        try:
            key = Path(self.key).lstat()
        except OSError as exc:
            raise Unavailable("invalid SSH identity file or permissions") from exc
        if not stat.S_ISREG(key.st_mode) or key.st_uid != os.getuid() or key.st_mode & 0o077:
            raise Unavailable("invalid SSH identity file or permissions")
        self.read_public_key()

    def fingerprint(self) -> str:
        return hashlib.sha256(json.dumps(vars(self), sort_keys=True).encode()).hexdigest()

    @property
    def ledger(self) -> Path:
        return Path.home() / ".local/state/omb-runner/spot" / self.project / "charges.sqlite3"


def charge(rate: int, seconds: int) -> int:
    return (rate * max(60, seconds) + 3599) // 3600


def _check_private_regular(info: os.stat_result, label: str) -> None:
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise Unavailable(f"private regular file required: {label}")


def open_lock_file(path: Path) -> int:
    """Open an existing or new private regular lock file without following links."""
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise OSError(errno.ELOOP, f"refusing symlink lock file: {path.name}") from exc
        raise
    try:
        opened = os.fstat(fd)
        current = path.lstat()
        if (not stat.S_ISREG(opened.st_mode) or opened.st_uid != os.getuid()
                or opened.st_mode & 0o077
                or not stat.S_ISREG(current.st_mode) or current.st_uid != os.getuid()
                or current.st_mode & 0o077
                or (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)):
            raise OSError(f"private regular lock file required: {path.name}")
    except BaseException:
        os.close(fd)
        raise
    return fd


@contextmanager
def file_lock(path: Path):
    """Non-blocking flock shared by controller, cleanup and resume locks."""
    fd = open_lock_file(path)
    with os.fdopen(fd, "r+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def _check_ledger_ancestors(policy: Policy, *, create: bool) -> Path:
    home = Path.home()
    path = policy.ledger
    ancestors = (
        home / ".local",
        home / ".local/state",
        home / ".local/state/omb-runner",
        home / ".local/state/omb-runner/spot",
        path.parent,
    )
    for parent in ancestors:
        if parent.is_symlink():
            raise Unavailable("refusing symlink Spot ledger directory")
    if create:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        for parent in ancestors:
            if parent.is_symlink():
                raise Unavailable("refusing symlink Spot ledger directory")
    if path.parent.exists():
        info = path.parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise Unavailable("private Spot ledger directory required")
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = path.with_name(path.name + suffix)
        if sidecar.is_symlink():
            raise Unavailable("refusing symlink Spot ledger sidecar")
        try:
            side_info = sidecar.lstat()
        except FileNotFoundError:
            continue
        _check_private_regular(side_info, sidecar.name)
    return path


def open_ledger(policy: Policy, *, readonly: bool = False, create: bool = False) -> sqlite3.Connection | None:
    """Single owner for opening the Spot cost/approval ledger safely."""
    path = _check_ledger_ancestors(policy, create=create)
    if path.is_symlink():
        raise Unavailable("refusing symlink Spot ledger path")
    flags = (os.O_RDONLY if readonly else os.O_RDWR) | os.O_NOFOLLOW | os.O_NONBLOCK
    if create:
        flags |= os.O_CREAT
    try:
        fd = os.open(path, flags, 0o600)
    except FileNotFoundError:
        if create:
            raise
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise Unavailable("refusing symlink Spot ledger path") from exc
        raise
    try:
        opened_info = os.fstat(fd)
        _check_private_regular(opened_info, path.name)
    finally:
        os.close(fd)
    if readonly:
        db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    else:
        db = sqlite3.connect(path, timeout=10)
    try:
        current_info = path.lstat()
        _check_private_regular(current_info, path.name)
        if (current_info.st_dev, current_info.st_ino) != (opened_info.st_dev, opened_info.st_ino):
            raise Unavailable("Spot ledger changed during open")
    except BaseException:
        db.close()
        raise
    return db


@dataclass
class Reservation:
    zones: tuple[str, ...]
    hold: int
    estimate: int
    needs_approval: bool
    used: int = 0
    receipt: int | None = None
    month: str = ""
    idle: dict | None = None
    refund: tuple[int, int] | None = None

    def summary(self) -> dict:
        return {
            "estimated_month_usd": self.estimate / USD,
            "credit_warning": self.estimate + self.hold >= 40 * USD,
            "projected_month_usd": (self.estimate + self.hold) / USD,
            "needs_approval": self.needs_approval,
            "receipt": self.receipt,
            "reserved_usd": self.hold / USD,
            "routes": list(self.zones),
        }


LEDGER_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS charges (
        month TEXT NOT NULL, started INTEGER NOT NULL, amount INTEGER NOT NULL,
        settled INTEGER NOT NULL DEFAULT 0, approval TEXT UNIQUE)""",
    """CREATE TABLE IF NOT EXISTS idle (
        receipt INTEGER PRIMARY KEY, policy TEXT NOT NULL, parked INTEGER NOT NULL,
        deadline INTEGER NOT NULL, data TEXT NOT NULL, draining INTEGER NOT NULL DEFAULT 0)""",
)


def initialize_ledger(db: sqlite3.Connection) -> None:
    for statement in LEDGER_SCHEMA:
        db.execute(statement)


def table_exists(db: sqlite3.Connection, name: str) -> bool:
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _budget(policy):
    month = datetime.now(UTC).strftime("%Y-%m")
    budget = _private_json(Path.home() / ".config/omb-runner/spot-budget.json")
    other = budget.get("other_micro_usd")
    if (budget.get("month") != month or budget.get("project") != policy.project
            or type(other) is not int or not 0 <= other <= 1_000_000 * USD):
        raise Unavailable("supply a current UTC month/project and non-negative other_micro_usd")
    return month, other


def _booked(db, month):
    if not table_exists(db, "charges"):
        return 0
    return db.execute(
        "SELECT COALESCE(SUM(amount),0) FROM charges WHERE month=?", (month,)
    ).fetchone()[0]


def approval_fields(ticket: Reservation) -> dict:
    """Record the UTC month and $60 budget judgment an operator approved."""
    return {"month": ticket.month, "over_budget": ticket.estimate + ticket.hold >= 60 * USD}


def quote(policy, duration, *, urgent, estimate, approved=False, standard_only=False):
    lifetime = worker_lifetime(policy, duration)
    spot = 0 if standard_only else 2 * charge(policy.spot_rate, lifetime)
    # b is shared. Its operator's idle timer, not this client, owns shutdown.
    standard = charge(policy.standard_rate, duration + IDLE_SECONDS)
    allow_standard = approved or urgent or estimate + spot + standard < 50 * USD
    pause = not approved and (standard_only or (
        estimate + spot + (standard if allow_standard else 0) >= 60 * USD
    ))
    # An override enables the full route. Show the operator the full cost before asking.
    routes = ZONES if allow_standard or pause else ZONES[:2]
    hold = spot + (standard if ZONES[-1] in routes else 0)
    return Reservation(ZONES[2:] if standard_only else routes, hold, estimate, pause)


def preview_cost(policy, duration, urgent):
    month, estimate = _budget(policy)
    db = open_ledger(policy, readonly=True)
    if db is not None:
        with closing(db):
            estimate += _booked(db, month)
    return quote(policy, duration, urgent=urgent, estimate=estimate)


@contextmanager
def reserve(policy: Policy, duration: int, *, urgent: bool, approval: dict | None = None,
            standard_only: bool = False):
    """Commit a hold before any VM call. Interrupted controllers leave their hold intact."""
    month, other = _budget(policy)
    approval_token = None
    if approval is not None:
        if isinstance(approval, str):
            approval = {"token": approval}
        if not isinstance(approval, dict):
            raise Unavailable("invalid Spot budget approval")
        token = approval.get("token")
        if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token):
            raise Unavailable("invalid Spot budget approval")
        approval_token = token
    db = open_ledger(policy, create=True)
    with closing(db):
        initialize_ledger(db)
        db.execute("BEGIN IMMEDIATE")
        estimate = other + _booked(db, month)
        ticket = quote(policy, duration, urgent=urgent, estimate=estimate,
                       approved=approval is not None, standard_only=standard_only)
        ticket.month = month
        if approval is not None:
            over_budget = ticket.estimate + ticket.hold >= 60 * USD
            if (approval.get("month") != month
                    or type(approval.get("over_budget")) is not bool
                    or (over_budget and approval["over_budget"] is not True)):
                approval_token = None
                ticket = quote(policy, duration, urgent=urgent, estimate=estimate,
                               approved=False, standard_only=standard_only)
                ticket.month = month
        if ticket.needs_approval:
            raise ApprovalRequired(
                f"Estimated month ${ticket.estimate/USD:.2f}. Approve up to "
                f"${ticket.hold/USD:.4f} for this batch including standard b?", ticket,
            )
        ticket.receipt = db.execute(
            "INSERT INTO charges(month,started,amount,approval) VALUES(?,?,?,?)",
            (month, int(time.time()), ticket.hold, approval_token),
        ).lastrowid
        db.commit()
        yield ticket
        # Leave the full reservation in place on crash, interruption or uncertain cleanup.
        db.execute("BEGIN IMMEDIATE")
        if ticket.refund:
            cur = db.execute(
                "UPDATE charges SET amount=amount-? WHERE rowid=? AND month=?",
                (*ticket.refund, month),
            )
            if cur.rowcount != 1:
                raise Unavailable("refusing cross-month or missing Spot refund")
        if ticket.idle:
            item = ticket.idle
            db.execute("INSERT INTO idle(receipt,policy,parked,deadline,data) VALUES(?,?,?,?,?)",
                       (ticket.receipt, policy.fingerprint(), item["parked"], item["deadline"], json.dumps(item)))
        db.execute("UPDATE charges SET amount=?, settled=1 WHERE rowid=?", (ticket.used, ticket.receipt))
        db.commit()
