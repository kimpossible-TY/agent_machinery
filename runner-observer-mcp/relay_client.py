"""Local-only model of Mac publishing and Supervisor's independent recheck."""
from datetime import datetime
import hmac
import time

from approval_relay import TTL, encode, valid
from dispatch import current_hint
from dots_gateway import NAME, FILTER
from reader import APPROVAL_FIELDS, ObserverError


class MacPublisher:
    """A dispatch.Receiver with an injected outbound authenticated transport."""

    def __init__(self, reader, post_ingest, clock=time.time):
        self.reader = reader
        self.post = post_ingest
        self.clock = clock

    def deliver(self, hint):
        if hint.project != FILTER["project"] or self.reader.config.project != hint.project:
            return
        try:
            view = self.reader.get_run(hint.project, hint.run_id)
        except ObserverError as exc:
            if exc.code == "not_found":
                return
            raise
        if current_hint(self.reader, view["item"]) != hint or not 0 <= self.clock() - hint.timestamp < TTL:
            return
        data = {"run_id": hint.run_id, "occurrence": hint.occurrence}
        return self.post(encode(data), {"Content-Type": "application/json",
                                        "X-Runner-Occurred": str(hint.timestamp)})


def matches_current_wait(event, get_run, clock=time.time):
    """Accept only a wake hint for an existing wait. Never represents authorization."""
    if not isinstance(event, dict) or event.get("name") != NAME or not valid(event.get("data")):
        return False
    try:
        stamp = datetime.fromisoformat(event["timestamp"])
        if stamp.tzinfo is None:
            return False
        at = stamp.timestamp()
    except (ValueError, TypeError, KeyError, OverflowError, OSError):
        return False
    if not 0 <= clock() - at < TTL:
        return False
    data = event["data"]
    view = get_run(data["run_id"])
    if not isinstance(view, dict) or view.get("source", {}).get("project") != FILTER["project"]:
        return False
    item = view.get("item") or {}
    pause = item.get("pause") or {}
    occurrence = pause.get("occurrence")
    if not (item.get("run_id") == data["run_id"] and item.get("state") == "PAUSED_APPROVAL"
            and pause.get("actionable") is True and isinstance(occurrence, str) and occurrence.isascii()
            and hmac.compare_digest(occurrence, data["occurrence"]) and 0 <= clock() - at < TTL):
        return False
    sha = item.get("current_sha")
    if not sha or sha != item.get("candidate_sha"):
        return False
    if field := APPROVAL_FIELDS.get(pause.get("action")):
        pending = pause.get(field) or {}
        return pending.get("sha") == sha and bool(pending.get("fingerprint"))
    return True
