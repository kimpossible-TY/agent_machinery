"""Closed event format for local replays. No subscription or network functions."""

import json
import re

from .assessment import utc
from .common import digest
from .registry import DATA, REASONS, positive, read_json

EVENT = "runner.experiment_recheck"
CANDIDATE = ("agent_machinery", "finder-ranking", 1)
OCCURRENCE = re.compile(r"exp_[0-9a-f]{32}")
EVENT_ID = re.compile(r"evt_[0-9a-f]{32}")


def candidate(registry):
    project, key, revision = CANDIDATE
    row = registry.resolve(project, key)
    if row["revision"] != revision or row["track"] != "candidate":
        raise ValueError("event binding needs review")
    return row


def validate(registry, body):
    candidate(registry)
    if (
        not isinstance(body, dict)
        or set(body) != {"eventId", "name", "cursor", "timestamp", "data"}
        or body["cursor"] is not None
        or body["name"] != EVENT
        or not isinstance(body["eventId"], str)
        or not EVENT_ID.fullmatch(body["eventId"])
    ):
        raise ValueError("invalid experiment envelope")
    utc(body["timestamp"])
    data = body["data"]
    if (
        not isinstance(data, dict)
        or set(data) != {"project", "experiment_id", "revision", "occurrence", "reason"}
        or not positive(data["revision"])
        or (data["project"], data["experiment_id"], data["revision"]) != CANDIDATE
        or not isinstance(data["occurrence"], str)
        or not OCCURRENCE.fullmatch(data["occurrence"])
        or data["reason"] not in REASONS
    ):
        raise ValueError("invalid experiment payload")
    if (
        len(json.dumps(body, separators=(",", ":")).encode())
        > registry.policy["notifications"]["max_body_bytes"]
    ):
        raise ValueError("oversized event")
    return body


def envelope(registry, generation, state):
    occurrence = state["occurrence"]
    event_id = "evt_" + digest([EVENT, generation, CANDIDATE, occurrence])[:32]
    return validate(
        registry,
        {
            "eventId": event_id,
            "name": EVENT,
            "timestamp": state["detected_at"],
            "cursor": None,
            "data": {
                "project": state["project"],
                "experiment_id": state["id"],
                "revision": state["revision"],
                "occurrence": occurrence,
                "reason": state["priority"],
            },
        },
    )


def example(registry, reason, as_of):
    row = candidate(registry)
    occurrence = "exp_" + digest(["example", reason, as_of])[:32]
    summary = {**row, "occurrence": occurrence, "detected_at": as_of, "priority": reason}
    return {
        "simulation": True,
        "event_definition": read_json(DATA / "dots-event.json"),
        "example": envelope(registry, "example", summary),
    }
