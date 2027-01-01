"""Unmounted Experiment Manager protocol rehearsal. Only an injected test peer is supported."""

import secrets
from copy import deepcopy
from datetime import UTC, datetime
from math import ceil, floor
from threading import RLock

from dots_gateway import renew_subscription, subscription_result
from dots_webhook import signing_key, target

NAME = "runner.experiment_recheck"
FILTER = {"project": "agent_machinery"}
HOST = "events.invalid"
DESTINATION = "https://" + HOST + "/experiment"


def timestamp(seconds):
    return datetime.fromtimestamp(seconds, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _request(params, remove):
    if (
        not isinstance(params, dict)
        or params.get("name") != NAME
        or params.get("arguments") != FILTER
        or set(params) - {"name", "arguments", "delivery", "ttlMs", "cursor", "_meta"}
        or params.get("cursor") is not None
        or not isinstance(params.get("_meta", {}), dict)
    ):
        raise ValueError("invalid experiment filter")
    delivery, ttl = params.get("delivery"), params.get("ttlMs", 86400000)
    if (
        not isinstance(delivery, dict)
        or set(delivery) - {"mode", "url", "secret"}
        or delivery.get("mode") != "webhook"
        or delivery.get("url") != DESTINATION
        or type(ttl) is not int
        or ttl <= 0
    ):
        raise ValueError("invalid replay delivery")
    target(delivery["url"], HOST)
    if not remove:
        signing_key(delivery.get("secret"))
    return delivery, ttl


class ExperimentReplay:
    """One mock pairing. No WSGI entry point, fallback transport or persisted credential."""

    def __init__(self, *, owner, allowed, compatible, definition, queue, peer, clock):
        if (
            not owner
            or definition.get("name") != NAME
            or definition.get("delivery") != ["webhook"]
            or queue.entry["project"] != FILTER["project"]
        ):
            raise ValueError("invalid experiment pairing")
        self.owner = owner
        self.allowed = allowed
        self.compatible = compatible
        self.definition = deepcopy(definition)
        self.queue = queue
        self.peer = peer
        self.clock = clock
        self.lock = RLock()
        self.subscription = None
        self.generation = None

    def close(self):
        with self.lock:
            generation = self.generation
            self.subscription = self.generation = None
            if generation:
                self.queue.revoke(generation)

    def permitted(self):
        okay = self.compatible() is True and self.allowed(self.owner, NAME, FILTER["project"]) is True
        if not okay or (self.subscription and self.subscription["expires"] <= self.clock()):
            self.close()
        return okay

    def request(self, subject, method, params):
        with self.lock:
            if subject != self.owner or not self.permitted():
                raise PermissionError("experiment access unavailable")
            if method == "events/list" and params == {}:
                return {"events": [deepcopy(self.definition)]}
            if method not in ("events/subscribe", "events/unsubscribe"):
                raise ValueError("unsupported experiment request")
            remove = method == "events/unsubscribe"
            delivery, ttl = _request(params, remove)
            if remove:
                self.close()
                return {}
            old = self.subscription or {}
            generation = self.generation or secrets.token_hex(32)
            sid = old.get("id") or "sub_" + secrets.token_hex(16)
            sub, verified, expires = renew_subscription(
                sid, delivery, ttl, old, old.get("verified"), HOST, self.peer, self.clock
            )
            if not self.permitted() or (old and self.generation != generation):
                raise PermissionError("pairing changed during verification")
            now = self.clock()
            if expires <= now:
                raise ValueError("expired during subscription")
            # Queue times use whole seconds. Keep a partial final second in the
            # queue, but enforce the exact deadline in permitted() before sending.
            expires = min(expires, floor(now) + self.queue.limits["max_subscription_seconds"])
            self.queue.enroll(generation, timestamp(now), timestamp(ceil(expires)), renewal=bool(old))
            self.generation = generation
            self.subscription = dict(sub, verified=verified, expires=expires)
            return subscription_result(sid, expires)
