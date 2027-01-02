"""Deterministic observation and scheduling, independent of the repair dispatcher."""

from datetime import UTC, datetime, timedelta

from .adapters import observe
from .common import digest
from .registry import REASONS


def utc(value):
    if not isinstance(value, str) or len(value) != 20:
        raise ValueError("expected UTC with second precision")
    try:
        stamp = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        raise ValueError("invalid UTC instant") from None
    if iso(stamp) != value:
        raise ValueError("invalid UTC instant")
    return stamp


def iso(value):
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def evidence(entry, policy, report):
    result = observe(entry, policy, report)
    # Keep a content binding, never the source file, in the local journal.
    return dict(
        **result,
        fingerprint=digest([entry, policy, report]),
        definition=digest([entry, policy]),
    )


def reasons(observation, *, due, overdue, applied=False):
    signals = {
        "rollback_needed": applied and observation["unsafe"] is True,
        "safety_violation": observation["unsafe"] is True,
        "decision_overdue": overdue,
        "measurement_blocked": bool(observation["issues"]),
        "review_due": due,
    }
    return [code for code in REASONS if signals[code]]


def unscheduled_reasons(observation):
    """Confirmed incidents do not depend on enrollment or a decision deadline."""
    return [
        code
        for code in reasons(observation, due=False, overdue=False)
        if code in ("rollback_needed", "safety_violation")
    ]


def assess(entry, policy, report, *, as_of, started_at=None, decision_due_at=None):
    """Optional times are hypothetical for read-only replay. No owner or authority inferred."""
    result = evidence(entry, policy, report)
    now = utc(as_of)
    review_at, due, overdue = None, False, False
    if started_at is not None:
        start = utc(started_at)
        if start > now:
            raise ValueError("observation cannot begin in the future")
        scheduled = start + timedelta(days=policy["review"]["review_after_calendar_days"])
        due = now >= scheduled or result["target_reached"]
        review_at = iso(scheduled)
        if decision_due_at is not None:
            deadline = utc(decision_due_at)
            overdue = now >= deadline
            if not due or deadline <= start or (not result["target_reached"] and deadline <= scheduled):
                raise ValueError("decision deadline requires a preceding review")
        signals = reasons(result, due=due, overdue=overdue)
    else:
        if decision_due_at is not None:
            raise ValueError("deadline requires an observation start")
        signals = unscheduled_reasons(result)
    return {
        "project": entry["project"],
        "id": entry["id"],
        "revision": entry["revision"],
        "observation": result,
        "current_enabled": None,
        "owner_confirmed": False,
        "as_of": as_of,
        "simulated_start": started_at,
        "scheduled_review_at": review_at,
        "decision_due_at": decision_due_at,
        "reasons": signals,
        "priority": signals[0] if signals else None,
        "next_action": entry["next_action"],
    }
