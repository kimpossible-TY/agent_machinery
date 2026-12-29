"""Response identity and transition data for the OpenCode stream reducer."""
from __future__ import annotations

from dataclasses import dataclass


class EarlyDiagnosticBuffer:
    """Bounded pre-parent diagnostic buffer with O(1) size tracking.

    Once the tracked size exceeds the limit only the most recent entry is
    retained, without rescanning the whole list on every append.
    """

    def __init__(self, limit: int):
        self.limit = limit
        self.items: list[tuple] = []
        self.size = 0

    def append(self, sid, text: str, kind):
        self.items.append((sid, text, kind))
        self.size += len(text)
        if self.size > self.limit:
            self.items = self.items[-1:]
            self.size = len(self.items[0][1]) if self.items else 0

    def matching(self, parent, *, keep_others=False):
        """Take entries attributable to parent or the process."""
        result = []
        remaining = []
        for sid, text, kind in self.items:
            if sid == parent or sid is None:
                result.append((text, kind))
            elif keep_others:
                remaining.append((sid, text, kind))
        self.items = remaining
        self.size = sum(len(text) for _, text, _ in remaining)
        return result

    def discard_sessions(self):
        """Drop entries attributed to a concrete session, keeping unattributed."""
        self.items = [item for item in self.items if item[0] is None]
        self.size = sum(len(text) for _, text, _ in self.items)

    def texts(self, *, startup_only: bool):
        return [text for sid, text, _ in self.items if sid is None or startup_only]

    def __bool__(self):
        return bool(self.items)


def response_message_id(event, part):
    """Return a hashable tracking key distinguishing message identities.

    Categories never collapse into one another:
    - a non-empty string (including literal ``"_default"``) keys as
      ``("str", value)`` and matches only the identical string;
    - a messageID absent from both part and event keys as
      ``("absent",)``, so two missing ids stay compatible with each
      other (legacy streams) but never certify a literal
      ``"_default"`` message;
    - an explicitly present but invalid messageID fails closed: each
      call returns a fresh sentinel that equals nothing else (not a
      valid event id, not missing, not another malformed id), and a
      malformed part id never falls back to the event id. In
      particular two explicit JSON ``null`` ids must never complete a
      response. An empty-string part id is the one legacy exception:
      it keeps the part->event fallback to a valid event id (and keys
      as ``("empty",)`` only when no valid id exists anywhere).
    """
    fallback = None
    for source in (part, event):
        if not isinstance(source, dict) or "messageID" not in source:
            continue
        value = source.get("messageID")
        if isinstance(value, str) and value:
            return ("str", value)
        if isinstance(value, str):  # empty string: legacy fallback
            if fallback is None:
                fallback = ("empty",)
            continue
        return ("malformed", object())
    return fallback if fallback is not None else ("absent",)


def message_id_string(key) -> str | None:
    """The real string message id for a tracking key, else None.

    Only an actual string id (including literal ``"_default"``) is
    reported; missing/malformed ids are ``None`` so they can never
    collide with a transcript message whose id is ``"_default"``.
    """
    if isinstance(key, tuple) and len(key) == 2 and key[0] == "str" and isinstance(key[1], str) and key[1]:
        return key[1]
    return None


def part_id_of(part):
    if isinstance(part, dict):
        pid = part.get("id")
        if isinstance(pid, str):
            return pid
    return None


def response_key(event, part):
    """Tracking key for an event/part pair.

    Text fragments of one message can arrive in different part ids; they
    belong to the same response and are assembled until the matching
    ``step_finish`` certifies completion.
    """
    return response_message_id(event, part)


def finishes_response(event, message_id):
    part = event.get("part")
    if part is None:
        finish = event
    elif isinstance(part, dict):
        finish = part
    else:
        return False
    # Per-key fallback (part first, then top-level event): a part carrying a
    # reason decides by it, while a part without one inherits event["reason"].
    if isinstance(part, dict) and "reason" in part:
        reason = part.get("reason")
    else:
        reason = event.get("reason")
    return reason == "stop" and response_message_id(event, finish) == message_id


@dataclass(frozen=True)
class StreamStepResult:
    """Transition outcome emitted by ``OpenCodeStreamReducer``."""
    ignored: bool = False
    kind: str | None = None
    response_reset: bool = False
    response_invalidated: bool = False
    key_switched: bool = False
    response_accepted: bool = False
    diagnostic: bool = False
    completed: bool = False
    completed_key: tuple | None = None
    completed_structured: dict | None = None
    completed_text: str = ""
