"""Opt-in Dots MCP endpoint. Mount behind authenticated WSGI middleware."""
from contextlib import contextmanager, closing
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
from urllib.parse import urlsplit
import secrets
import sqlite3
import time

from dispatch import current_hint, dispatch
from dots_webhook import post, signed_request, signing_key, target
from mcp_stdio import decode_json
from reader import ObserverError
from server import RpcServer, MAX_REQUEST_BYTES, _error, rpc_envelope

NAME = "runner.approval_recheck"
FILTER = {"project": "lagrangian"}
EVENT = {
    "name": NAME, "delivery": ["webhook"],
    "description": "Recheck a Lagrangian approval wait with get_run. Never authorizes action.",
    "inputSchema": {"type": "object", "properties": {"project": {"type": "string", "enum": ["lagrangian"]}},
                    "required": ["project"], "additionalProperties": False},
    "payloadSchema": {"type": "object", "properties": {
        name: {"type": "string"} for name in ("project", "run_id", "occurrence")},
        "required": ["project", "run_id", "occurrence"], "additionalProperties": False},
}


def validate_subscription(params, remove):
    if not isinstance(params, dict) or not isinstance(params.get("_meta", {}), dict):
        raise ValueError
    delivery = params.get("delivery")
    if (params.get("arguments") != FILTER or params.get("name") != NAME
            or not isinstance(delivery, dict) or delivery.get("mode") != "webhook"
            or set(params) - {"name", "arguments", "delivery", "ttlMs", "cursor", "_meta"}
            or set(delivery) - {"mode", "url", "secret"} or params.get("cursor") is not None):
        raise ValueError
    url = delivery.get("url")
    if not isinstance(url, str):
        raise ValueError
    ttl = params.get("ttlMs")
    if ttl is None:
        ttl = 86400000
    if type(ttl) is not int or ttl < 1:
        raise ValueError
    if not remove:
        signing_key(delivery.get("secret"))
    return delivery, ttl


def event_due(at, now, ttl=None):
    return at <= now and (ttl is None or now - at < ttl)


def renew_subscription(sid, delivery, ttl, old, verified, host, send, clock):
    """Verify the destination and compute key overlap and expiration before storage."""
    url, secret = delivery["url"], delivery["secret"]
    now = clock()
    sub = {"id": sid, "secret": secret, "url": url}
    changed = old.get("secret") != secret
    if old and changed:
        sub.update(previous=old["secret"], rotate_until=now + 300)
    elif old.get("rotate_until", 0) > now:
        sub.update(previous=old["previous"], rotate_until=old["rotate_until"])
    if verified is None or changed or not 0 <= now - verified < 300:
        challenge = secrets.token_urlsafe(32)
        raw, headers = signed_request({"id": sid, "secret": secret},
                                      {"type": "verification", "challenge": challenge},
                                      "verify_" + secrets.token_hex(16), now)
        status, body = send(host, url, raw, headers)
        try:
            reply = decode_json(body) if len(body) <= 4096 else None
        except (ValueError, RecursionError):
            reply = None
        if (not 200 <= status < 300 or not 0 <= clock() - now < 30
                or not isinstance(reply, dict) or not isinstance(reply.get("challenge"), str)
                or not hmac.compare_digest(reply["challenge"].encode(), challenge.encode())):
            raise OSError
        verified = clock()
    expires = clock() + min(ttl, 86400000) / 1000
    return sub, verified, expires


def subscription_result(sid, expires):
    return {"id": sid, "refreshBefore": iso(expires), "cursor": None, "truncated": False}


def is_json_type(content_type):
    return isinstance(content_type, str) and content_type.split(";")[0].strip().lower() == "application/json"


def json_length(length, content_type, limit):
    if not is_json_type(content_type):
        raise ValueError
    if not isinstance(length, str) or not length.isascii() or not length.isdigit():
        raise ValueError
    size = int(length)
    if not 0 < size <= limit:
        raise ValueError
    return size


def read_body(stream, length, content_type, limit):
    size = json_length(length, content_type, limit)
    raw = stream.read(size)
    if len(raw) != size:
        raise ValueError
    return raw


def iso(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Dots:
    """One trusted Supervisor binding. The host supplies a revocable access check."""

    def __init__(self, reader, directory, owner, callback_host, allowed, *, send=post, clock=time.time):
        if not owner or reader.config.project != FILTER["project"]:
            raise ValueError("invalid binding")
        target(f"https://{callback_host}/", callback_host)
        self.owner = owner
        self.allowed = allowed
        self.host = callback_host
        self.reader = reader
        self.rpc = RpcServer(reader.config, reader=reader)
        self.send = send
        self.clock = clock
        root = Path(directory)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if root.is_symlink() or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
            raise ValueError("private state directory required")
        self.path = root / "dots.sqlite3"
        if self.path.is_symlink() or self.path.resolve() == reader.config.db_path.resolve():
            raise ValueError("invalid state path")
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        if self.path.stat().st_mode & 0o077 or self.path.stat().st_nlink != 1:
            raise ValueError("private state file required")
        self.source = reader._source_key()
        binding = self.digest([owner, callback_host, self.source, NAME, FILTER])
        with self.transaction(initialize=True) as db:
            db.execute("CREATE TABLE IF NOT EXISTS binding (id INTEGER PRIMARY KEY, value TEXT)")
            db.execute("INSERT OR IGNORE INTO binding VALUES (1,?)", (binding,))
            if db.execute("SELECT value FROM binding WHERE id=1").fetchone()[0] != binding:
                raise ValueError("different source or recipient requires separate state")
            db.execute("""CREATE TABLE IF NOT EXISTS subscriptions (
                id TEXT PRIMARY KEY, url TEXT, secret TEXT, previous TEXT,
                rotate_until REAL, verified REAL, expires REAL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS attempts (
                subscription TEXT REFERENCES subscriptions(id) ON DELETE CASCADE,
                event TEXT, count INTEGER, due REAL, status INTEGER,
                PRIMARY KEY(subscription,event))""")

    def digest(self, value):
        raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
        return hmac.digest(self.reader.config.cursor_secret, raw, hashlib.sha256).hex()

    @contextmanager
    def transaction(self, *, initialize=False):
        with closing(sqlite3.connect(self.path, timeout=6)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA secure_delete=ON")
            with db:
                db.execute("BEGIN IMMEDIATE")
                if initialize:
                    yield db
                    return
                db.execute("DELETE FROM subscriptions WHERE expires<=?", (self.clock(),))
                db.execute("UPDATE subscriptions SET previous=NULL WHERE rotate_until<=? AND previous IS NOT NULL",
                           (self.clock(),))
                yield db

    def active(self):
        return self.allowed(self.owner) and self.reader._source_key() == self.source

    def destination(self, url):
        host = self.host
        if host == "openai-callbacks":
            if not isinstance(url, str):
                raise ValueError
            host = urlsplit(url).hostname
            if not host or not any(host == root or host.endswith("." + root)
                                   for root in ("chatgpt.com", "openai.com")):
                raise ValueError
        target(url, host)
        return host

    def subscribe(self, params, remove):
        delivery, ttl = validate_subscription(params, remove)
        url = delivery["url"]
        host = self.destination(url)
        sid = "sub_" + self.digest([self.owner, NAME, FILTER, url])
        with self.transaction() as db:
            if remove:
                db.execute("DELETE FROM subscriptions WHERE id=?", (sid,))
                return {}
            row = db.execute("SELECT * FROM subscriptions WHERE id=?", (sid,)).fetchone()
            sub, verified, expires = renew_subscription(
                sid, delivery, ttl, dict(row) if row else {}, row["verified"] if row else None,
                host, self.send, self.clock)
            db.execute("""INSERT INTO subscriptions VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET secret=excluded.secret, previous=excluded.previous,
                rotate_until=excluded.rotate_until, verified=excluded.verified, expires=excluded.expires""",
                       (sid, url, sub["secret"], sub.get("previous"), sub.get("rotate_until", 0), verified, expires))
            return subscription_result(sid, expires)

    def tick(self):
        if not self.active():
            return
        with self.transaction() as db:
            if not db.execute("SELECT 1 FROM subscriptions LIMIT 1").fetchone():
                return
        dispatch(self.reader, (self,))

    def deliver(self, hint):
        with self.transaction() as db:
            ids = [row[0] for row in db.execute("SELECT id FROM subscriptions")]
        for sid in ids:
            with self.transaction() as db:
                sub = db.execute("SELECT * FROM subscriptions WHERE id=?", (sid,)).fetchone()
                if not sub:
                    continue
                eid = "evt_" + self.digest([sid, hint.occurrence])
                prior = db.execute("SELECT * FROM attempts WHERE subscription=? AND event=?", (sid, eid)).fetchone()
                if prior and (prior["due"] is None or prior["due"] > self.clock()):
                    continue
                try:
                    item = self.reader.get_run(hint.project, hint.run_id)["item"]
                except ObserverError as exc:
                    if exc.code == "not_found":
                        continue
                    raise
                if current_hint(self.reader, item) != hint or not self.active():
                    continue
                body = {"eventId": eid, "timestamp": iso(hint.timestamp), "cursor": None, "name": NAME,
                        "data": {"project": hint.project, "run_id": hint.run_id, "occurrence": hint.occurrence}}
                now = self.clock()
                if sub["expires"] <= now or not event_due(hint.timestamp, now):
                    continue
                raw, headers = signed_request(dict(sub), body, eid, now)
                try:
                    status, _ = self.send(self.destination(sub["url"]), sub["url"], raw, headers)
                except OSError:
                    status = 0
                if status == 410:
                    db.execute("DELETE FROM subscriptions WHERE id=?", (sid,))
                    continue
                count = prior["count"] + 1 if prior else 1
                transient = status in (0, 408, 429) or 500 <= status < 600
                due = self.clock() + 5 * 2 ** (count - 1) if transient and count < 6 else None
                db.execute("INSERT OR REPLACE INTO attempts VALUES (?,?,?,?,?)", (sid, eid, count, due, status))

    def handle(self, message):
        params, reply = rpc_envelope(message)
        if params is None:
            return reply
        method = message["method"]
        ident = message["id"]
        try:
            if method == "events/list":
                result = {"events": [EVENT]}
            elif method in ("events/subscribe", "events/unsubscribe"):
                result = self.subscribe(params, method == "events/unsubscribe")
            else:
                reply = self.rpc.handle(message)
                if method == "initialize" and "result" in reply:
                    reply["result"]["capabilities"]["events"] = {}
                return reply
            return self.rpc._result(ident, result)
        except ValueError:
            return _error(ident, -32602, "invalid_params")
        except OSError as exc:
            error = _error(ident, -32015, "CallbackEndpointError")
            error["error"]["data"] = {"reason": "timeout" if isinstance(exc, TimeoutError) else "challenge_failed"}
            return error

    def __call__(self, env, start):
        # REMOTE_USER is set only by trusted authentication middleware.
        try:
            if (env.get("wsgi.url_scheme") != "https" or env.get("REMOTE_USER") != self.owner
                    or not self.active()):
                start("403 Forbidden", [])
                return []
            if env.get("REQUEST_METHOD") != "POST":
                start("405 Method Not Allowed", [("Allow", "POST")])
                return []
            try:
                message = read_body(env["wsgi.input"], env.get("CONTENT_LENGTH"),
                                         env.get("CONTENT_TYPE"), MAX_REQUEST_BYTES)
            except ValueError:
                start("400 Bad Request", [])
                return []
            reply = self.handle(decode_json(message))
        except (ValueError, RecursionError):
            reply = _error(None, -32700, "parse_error")
        except (sqlite3.Error, ObserverError, OSError):
            start("503 Service Unavailable", [])
            return []
        if reply is None:
            start("202 Accepted", [])
            return []
        start("200 OK", [("Content-Type", "application/json"), ("Cache-Control", "no-store")])
        return [json.dumps(reply).encode()]


def create_app():
    """WSGI factory and one-shot worker share the same private state."""
    from reader import Reader
    from server import load_config

    owner = os.environ["OMB_DOTS_SUBJECT"]
    access = Path(os.environ["OMB_DOTS_ACCESS_FILE"])

    def allowed(subject):
        try:
            return (not access.is_symlink() and access.stat().st_uid == os.getuid()
                    and not access.stat().st_mode & 0o077
                    and access.read_text(encoding="utf-8").strip() == subject)
        except (OSError, UnicodeError):
            return False

    return Dots(Reader(load_config([])), os.environ["OMB_DOTS_STATE"], owner,
                os.environ["OMB_DOTS_CALLBACK_HOST"], allowed)


if __name__ == "__main__":
    create_app().tick()
