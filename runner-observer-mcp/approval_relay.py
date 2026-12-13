"""Private prototype. Mount only behind a trusted OAuth and mTLS terminator."""
from contextlib import closing, contextmanager
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time

from dots_gateway import NAME, FILTER, iso
from dots_webhook import signed_request, signing_key, target
from mcp_stdio import decode_json
from reader import _safe_run_id
from server import _error

TTL = 120
MAX_BODY = 16384
EVENT = {
    "name": NAME,
    "description": "A Lagrangian run requires a fresh approval-state lookup.",
    "delivery": ["webhook"],
    "inputSchema": {"type": "object", "properties": {"project": {"type": "string", "enum": ["lagrangian"]}},
                    "required": ["project"], "additionalProperties": False},
    "payloadSchema": {"type": "object", "required": ["run_id", "occurrence"],
                      "properties": {"run_id": {"type": "string"}, "occurrence": {"type": "string"}},
                      "additionalProperties": False},
}


def encode(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode()


def valid(data):
    return (isinstance(data, dict) and set(data) == {"run_id", "occurrence"}
            and _safe_run_id(data["run_id"]) is not None
            and isinstance(data["occurrence"], str)
            and re.fullmatch(r"[A-Za-z0-9_-]{43}", data["occurrence"]) is not None)


class Gateway:
    """Bind the request to a principal supplied by a trusted credential verifier."""

    def __init__(self, app, verify):
        self.app = app
        self.verify = verify

    def __call__(self, env, start):
        request = dict(env)
        request.pop("relay.identity", None)
        if request.get("wsgi.url_scheme") == "https":
            try:
                request["relay.identity"] = self.verify(request)
            except (ValueError, OSError):
                pass
        request.pop("HTTP_AUTHORIZATION", None)
        return self.app(request, start)


class Relay:
    """Single project, one Supervisor grant and at most one verified callback.

    Authentication middleware must supply relay.identity, never HTTP headers.
    The vault seals callback credentials with the subscription ID as context.
    """

    def __init__(self, path, vault, host, send, enabled, clock=time.time, *, principal="supervisor"):
        self.principal = principal
        self.path = path
        self.vault = vault
        self.host = host
        self.send = send
        self.enabled = enabled
        self.clock = clock
        with self.lock() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS subscription (
                slot INTEGER PRIMARY KEY CHECK(slot=1), sid TEXT, sealed BLOB,
                verified REAL, expires REAL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS deliveries (
                eid TEXT PRIMARY KEY, expires REAL, tries INTEGER, retry_at REAL)""")

    @contextmanager
    def lock(self):
        # Serialize cancellation, refresh and delivery for this single recipient.
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield db

    def validate_subscription(self, params, remove):
        delivery = params.get("delivery")
        if (params.get("arguments") != FILTER or params.get("name") != NAME
                or not isinstance(delivery, dict) or delivery.get("mode") != "webhook"
                or set(params) - {"name", "arguments", "delivery", "ttlMs", "cursor"}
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

    def subscribe(self, params, remove):
        delivery, ttl = self.validate_subscription(params, remove)
        target(delivery["url"], self.host)
        return self._subscribe(delivery, ttl, remove)

    def _subscribe(self, delivery, ttl, remove):
        url = delivery["url"]
        sid = "sub_" + hashlib.sha256(encode([self.principal, NAME, FILTER, url])).hexdigest()
        with self.lock() as db:
            if remove:
                db.execute("DELETE FROM subscription WHERE sid=?", (sid,))
                return {}
            secret = delivery["secret"]
            now = self.clock()
            row = db.execute("SELECT * FROM subscription WHERE expires>?", (now,)).fetchone()
            if row and row["sid"] != sid:
                raise ValueError
            old = decode_json(self.vault.open(sid, row["sealed"])) if row else {}
            sub = {"id": sid, "secret": secret, "url": url}
            changed = old.get("secret") != secret
            if row and changed:
                sub.update(previous=old["secret"], rotate_until=now + 300)
            elif old.get("rotate_until", 0) > now:
                sub.update(previous=old["previous"], rotate_until=old["rotate_until"])
            if not row or changed or not 0 <= now - row["verified"] < 300:
                challenge = secrets.token_urlsafe(32)
                raw, headers = signed_request({"id": sid, "secret": secret},
                                              {"type": "verification", "challenge": challenge},
                                              "verify_" + secrets.token_hex(16), now)
                status, body = self.send(self.host, url, raw, headers)
                try:
                    reply = decode_json(body) if len(body) <= 4096 else None
                except (ValueError, RecursionError):
                    reply = None
                if (not 200 <= status < 300 or not 0 <= self.clock() - now < 30
                        or not isinstance(reply, dict) or not isinstance(reply.get("challenge"), str)
                        or not hmac.compare_digest(reply["challenge"].encode(), challenge.encode())):
                    raise OSError
                verified = self.clock()
            else:
                verified = row["verified"]
            expires = self.clock() + min(ttl, 86400000) / 1000
            db.execute("INSERT OR REPLACE INTO subscription VALUES(1,?,?,?,?)",
                       (sid, self.vault.seal(sid, encode(sub)), verified, expires))
            return {"id": sid, "refreshBefore": iso(expires), "cursor": None, "truncated": False}

    def rpc(self, request):
        ident = request.get("id")
        method = request.get("method")
        params = request.get("params", {})
        if request.get("jsonrpc") != "2.0" or not isinstance(method, str):
            return _error(None, -32600, "invalid_request")
        if "id" not in request and method == "notifications/initialized":
            return None
        if type(ident) not in (str, int) or not isinstance(params, dict):
            return _error(None, -32600, "invalid_request")
        if method == "initialize":
            result = {"protocolVersion": "2025-06-18", "capabilities": {"events": {}, "tools": {}},
                      "serverInfo": {"name": "runner-recheck-relay", "version": "0.1.0"}}
        elif method == "events/list":
            result = {"events": [EVENT]}
        elif method == "tools/list":
            result = {"tools": []}
        elif method == "ping":
            result = {}
        elif method in ("events/subscribe", "events/unsubscribe"):
            try:
                result = self.subscribe(params, method == "events/unsubscribe")
            except ValueError:
                return _error(ident, -32602, "invalid_params")
            except OSError:
                error = _error(ident, -32015, "CallbackEndpointError")
                error["error"]["data"] = {"reason": "challenge_failed"}
                return error
        else:
            return _error(ident, -32601, "method_not_found")
        return {"jsonrpc": "2.0", "id": ident, "result": result}

    def ingest(self, data, occurred):
        if not valid(data) or not occurred.isascii() or not occurred.isdecimal() or len(occurred) > 11:
            raise ValueError
        at = int(occurred)
        eid = "evt_" + hashlib.sha256(encode([NAME, FILTER, data])).hexdigest()
        with self.lock() as db:
            now = self.clock()
            db.execute("DELETE FROM deliveries WHERE expires<=?", (now,))
            db.execute("DELETE FROM subscription WHERE expires<=?", (now,))
            row = db.execute("SELECT * FROM subscription").fetchone()
            if not row or not 0 <= now - at < TTL or not self.enabled(self.principal):
                return 204
            prior = db.execute("SELECT * FROM deliveries WHERE eid=?", (eid,)).fetchone()
            if prior and (prior["expires"] != at + TTL or prior["retry_at"] is None
                          or now < prior["retry_at"]):
                return 204
            sub = decode_json(self.vault.open(row["sid"], row["sealed"]))
            target(sub["url"], self.host)
            now = self.clock()
            if row["expires"] <= now or not 0 <= now - at < TTL:
                return 204
            event = {"eventId": eid, "timestamp": iso(at), "cursor": None, "name": NAME, "data": data}
            raw, headers = signed_request(sub, event, eid, now)
            try:
                status, _ = self.send(self.host, sub["url"], raw, headers)
            except OSError:
                status = 0
            if status == 410:
                db.execute("DELETE FROM subscription")
            tries = prior["tries"] + 1 if prior else 1
            retry = status in (0, 408, 429) or 500 <= status < 600
            due = self.clock() + 5 * 2 ** (tries - 1) if retry and tries < 5 else None
            db.execute("INSERT OR REPLACE INTO deliveries VALUES(?,?,?,?)", (eid, at + TTL, tries, due))
            return 503 if due else 204

    def __call__(self, env, start):
        def response(status, payload=None):
            start(status, [("Content-Type", "application/json"), ("Cache-Control", "no-store")])
            return [] if payload is None else [encode(payload)]

        route = env.get("PATH_INFO")
        expected = {"/mcp": self.principal, "/ingest": "mac-runner"}.get(route)
        if (not expected or env.get("wsgi.url_scheme") != "https"
                or env.get("relay.identity") != expected or not self.enabled(expected)):
            return response("403 Forbidden")
        if env.get("REQUEST_METHOD") != "POST":
            return response("405 Method Not Allowed")
        try:
            length = int(env.get("CONTENT_LENGTH") or 0)
            if not 0 < length <= MAX_BODY or env.get("CONTENT_TYPE", "").split(";")[0] != "application/json":
                raise ValueError
            raw = env["wsgi.input"].read(length)
            data = decode_json(raw)
            if len(raw) != length or not isinstance(data, dict):
                raise ValueError
            if route == "/ingest":
                status = self.ingest(data, env.get("HTTP_X_RUNNER_OCCURRED", ""))
                return response("503 Service Unavailable" if status == 503 else "204 No Content")
            reply = self.rpc(data)
            return response("202 Accepted") if reply is None else response("200 OK", reply)
        except (ValueError, RecursionError):
            return response("400 Bad Request")
        except (sqlite3.Error, OSError):
            return response("503 Service Unavailable")
