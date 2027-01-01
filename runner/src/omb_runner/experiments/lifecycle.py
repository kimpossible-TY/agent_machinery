"""Local review clock and advisory choices. These records never grant approval."""

from datetime import date, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .assessment import evidence, iso, reasons, unscheduled_reasons, utc
from .common import digest
from .registry import positive

ACTIONS = (
    "take",
    "extend",
    "hold",
    "propose-limited",
    "propose-keep",
    "propose-retire",
    "link-change",
    "withdraw",
)
RATIONALES = (
    "triage",
    "insufficient-data",
    "measurement-failure",
    "risk",
    "benefit",
    "ongoing-check",
    "obsolete",
    "superseded",
)
PLANS = ("collect-more", "repair-measurement", "verify-safety", "owner-review", "cleanup")


def _calendar(raw, project):
    if (
        not isinstance(raw, dict)
        or set(raw) != {"project", "zone", "holidays", "through"}
        or raw["project"] != project
        or not isinstance(raw["zone"], str)
        or not isinstance(raw["holidays"], list)
        or len(raw["holidays"]) > 1024
    ):
        raise ValueError("invalid project calendar")
    try:
        zone = ZoneInfo(raw["zone"])
        through = date.fromisoformat(raw["through"])
        holidays = {date.fromisoformat(day) for day in raw["holidays"]}
    except (TypeError, ValueError, ZoneInfoNotFoundError):
        raise ValueError("invalid calendar date or zone") from None
    return zone, through, holidays


def _deadline(review_at, calendar, project, days):
    zone, through, holidays = _calendar(calendar, project)
    when = utc(review_at).astimezone(zone)
    while days:
        when += timedelta(days=1)
        if when.date() > through:
            raise ValueError("calendar does not cover the decision deadline")
        if when.weekday() < 5 and when.date() not in holidays:
            days -= 1
    return iso(when)


def _finish(old, state, now):
    previous = old or {}
    primary = next(iter(state["reasons"]), None)
    if primary != previous.get("priority"):
        key = [state[k] for k in ("project", "id", "revision")]
        state["occurrence"] = "exp_" + digest([key, now, state["sequence"] + 1])[:32] if primary else None
        state["detected_at"] = now if primary else None
    state["priority"] = primary
    if state != old:
        state["sequence"] += 1
        state["updated_at"] = now
    return state


def _check_clock(old, now):
    if old and utc(now) < utc(old["updated_at"]):
        raise ValueError("clock precedes the last state change")


def reconcile(old, entry, policy, now, *, report=None, start_calendar=None, missing=False):
    """Tick the clock or import a new snapshot. No report keeps the last observation."""
    _check_clock(old, now)
    when, config = utc(now), policy["review"]
    if old is None:
        state = {
            "project": entry["project"],
            "id": entry["id"],
            "revision": entry["revision"],
            "sequence": 0,
            "registered_at": now,
            "local_owner": False,
            "triage_at": iso(when + timedelta(days=config["initial_triage_calendar_days"])),
            "started_at": None,
            "calendar": None,
            "review_at": None,
            "decision_due_at": None,
            "extensions": 0,
            "choice": None,
            "link_pr": None,
            "occurrence": None,
            "detected_at": None,
            "observation": evidence(entry, policy, None),
            "observation_at": None,
        }
    else:
        if any(old[k] != entry[k] for k in ("project", "id", "revision")) or old["observation"][
            "definition"
        ] != digest([entry, policy]):
            raise ValueError("definition changed, register a separate revision")
        state = dict(old)
    if report is not None or missing:
        if report is not None and missing:
            raise ValueError("cannot import and mark missing together")
        new = evidence(entry, policy, report)
        if new != state["observation"]:
            state.update(observation=new, observation_at=now)
            if state["choice"] and state["choice"]["action"].startswith("propose-"):
                state.update(choice=None, link_pr=None)
    obs = state["observation"]
    if start_calendar is not None:
        if (
            state["started_at"]
            or not state["local_owner"]
            or entry["track"] != "candidate"
            or report is None
            or obs["source"] != "reviews_v1"
            or not obs["counts"]["rounds"]
        ):
            raise ValueError("start requires local ownership and a new candidate report")
        zone, _, _ = _calendar(start_calendar, entry["project"])
        scheduled = when.astimezone(zone) + timedelta(days=config["review_after_calendar_days"])
        state.update(
            started_at=now, calendar=start_calendar, review_at=iso(scheduled), choice=None, link_pr=None
        )
    choice = state["choice"]
    state["triage_due"] = not state["local_owner"] and now >= state["triage_at"]
    if state["started_at"]:
        hold = choice and choice["action"] == "hold"
        if not hold and obs["target_reached"] and now < state["review_at"]:
            state["review_at"] = now
        state["decision_due_at"] = _deadline(
            state["review_at"], state["calendar"], entry["project"], config["decision_business_days"]
        )
        state["reasons"] = reasons(
            obs, due=now >= state["review_at"], overdue=now >= state["decision_due_at"]
        )
    else:
        state["reasons"] = unscheduled_reasons(obs)
        if choice and choice["action"] == "hold" and now >= choice["until"]:
            state["triage_due"] = True
    return _finish(old, state, now)


def record(
    old,
    entry,
    policy,
    now,
    *,
    expected_sequence,
    expected_evidence,
    action,
    rationale,
    until=None,
    plan=None,
    change_pr=None,
):
    """Compare and append a local recommendation. Neither a name nor a proposal is an approval."""
    if (
        not old
        or not positive(expected_sequence)
        or old["sequence"] != expected_sequence
        or old["observation"]["fingerprint"] != expected_evidence
    ):
        raise ValueError("stale sequence or evidence")
    if reconcile(old, entry, policy, now) != old:
        raise ValueError("clock changed the review state, reconcile first")
    if action not in ACTIONS or rationale not in RATIONALES:
        raise ValueError("unknown action or rationale")
    if (action == "link-change") != (change_pr is not None) or (
        change_pr is not None and not positive(change_pr)
    ):
        raise ValueError("link-change requires a PR number")
    if action in ("hold", "extend"):
        if plan not in PLANS or utc(until) <= utc(now):
            raise ValueError("hold and extension require a plan and a future follow-up")
    elif until is not None or plan is not None:
        raise ValueError("unexpected follow-up fields")
    state = dict(old)
    obs, choice = state["observation"], state["choice"]
    if action == "take":
        if state["local_owner"]:
            raise ValueError("already assigned locally")
        state.update(local_owner=True, triage_due=False)
    elif not state["local_owner"]:
        raise ValueError("take local responsibility first")
    elif action == "withdraw":
        if not choice:
            raise ValueError("nothing to withdraw")
        state.update(choice=None, link_pr=None)
        if state["started_at"] and choice["action"] in ("hold", "extend"):
            state["review_at"] = now
    elif action == "link-change":
        if not choice or not choice["action"].startswith("propose-") or state["link_pr"]:
            raise ValueError("a current unlinked proposal is required")
        state["link_pr"] = change_pr
    else:
        if choice and (choice["action"].startswith("propose-") or now < choice["until"]):
            raise ValueError("withdraw the open choice before replacing it")
        if action == "extend":
            if (
                not state["started_at"]
                or now < state["review_at"]
                or obs["target_reached"]
                or state["extensions"] >= policy["review"]["max_explicit_extensions"]
                or obs["unsafe"] is True
                or rationale not in ("insufficient-data", "measurement-failure")
            ):
                raise ValueError("not eligible for an extension")
            state["extensions"] += 1
        if action == "propose-limited" and (
            entry["track"] != "candidate"
            or not state["started_at"]
            or not obs["target_reached"]
            or obs["issues"]
            or obs["unsafe"] is True
            or not obs["counts"].get("residual_anchors")
        ):
            raise ValueError("insufficient evidence for a limited trial proposal")
        if state["started_at"] and action in ("extend", "hold"):
            state["review_at"] = until
        state["choice"] = {
            "action": action,
            "rationale": rationale,
            "until": until,
            "plan": plan,
            "evidence": expected_evidence,
            "recorded_at": now,
        }
    updated = reconcile(state, entry, policy, now)
    # One new sequence for the whole operator action, including recomputed reminders.
    updated["sequence"] = old["sequence"]
    return _finish(old, updated, now)
