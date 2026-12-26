"""Fan out current approval recheck hints, without granting approval."""
from dataclasses import dataclass
from typing import Protocol

from reader import APPROVAL_FIELDS, Reader, ObserverError


@dataclass(frozen=True)
class Recheck:
    occurrence: str
    run_id: str
    project: str
    timestamp: int


class Receiver(Protocol):
    def deliver(self, hint: Recheck) -> None: ...


def current_hint(reader: Reader, item: dict) -> Recheck | None:
    pause = item.get("pause") or {}
    sha = item["current_sha"]
    if (item["state"] != "PAUSED_APPROVAL" or not pause.get("actionable")
            or not sha or item["candidate_sha"] != sha):
        return None
    if field := APPROVAL_FIELDS.get(pause["action"]):
        pending = pause.get(field) or {}
        if pending.get("sha") != sha or not pending.get("fingerprint"):
            return None
    return Recheck(reader.event_id(pause["occurrence"]), item["run_id"],
                   reader.config.project, item["last_event"]["at"])


def dispatch(reader: Reader, receivers: tuple[Receiver, ...]) -> None:
    """Rescan current pauses so offline consumers can recover without replaying stale ones."""
    source = reader._source_key()
    cursor = None
    while True:
        page = reader.list_runs(reader.config.project, state="PAUSED_APPROVAL", cursor=cursor)
        for item in page["items"]:
            hint = current_hint(reader, item)
            if hint is None:
                continue
            for receiver in receivers:
                if source != reader._source_key():
                    raise ObserverError("cursor_expired")
                receiver.deliver(hint)
        cursor = page["page"]["next_cursor"]
        if not cursor:
            return
