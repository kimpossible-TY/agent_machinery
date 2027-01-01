"""Validated, non-executable definitions from this installation of the runner."""

import json
import math
import os
import re
import stat
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
DATA = ROOT / "experiments"
ID = re.compile(r"[a-z][a-z0-9-]{0,62}")
PROJECT = re.compile(r"[a-z][a-z0-9_-]{0,62}")
CATEGORIES = {"named", "support", "related", "warn", "planned"}
TRACKS = {"candidate", "research", "offline", "support", "advisory", "unconfirmed", "future"}
ORIGINS = {"main", "pr14", "pr19", "external", "research", "planned"}
REASONS = ("rollback_needed", "safety_violation", "decision_overdue", "measurement_blocked", "review_due")
_MAX_JSON_FLOAT = Decimal.from_float(sys.float_info.max)
TEXT = {
    "project",
    "id",
    "title",
    "category",
    "track",
    "origin",
    "source",
    "owner_role_proposed",
    "decision_role_proposed",
    "baseline",
    "unit",
    "metric",
    "stop_condition",
    "review",
    "next_action",
    "rollback",
}


def _exact_int(value):
    """Return int for exact JSON integers (including integral finite floats), else None."""
    if type(value) is int:
        return value
    if type(value) is float:
        if math.isfinite(value) and value.is_integer():
            return int(value)
        return None
    if type(value) is Decimal:
        if not value.is_finite():
            return None
        sign, digits, exponent = value.as_tuple()
        if not any(digits):
            return 0
        if exponent >= 0:
            try:
                return int(value)
            except (ValueError, OverflowError):
                return None
        places = -exponent
        if places >= len(digits) or any(digits[-places:]):
            return None
        try:
            magnitude = int("".join(map(str, digits[:-places])))
        except (ValueError, OverflowError):
            return None
        return -magnitude if sign else magnitude
    return None


def positive(n):
    value = _exact_int(n)
    return value is not None and 0 < value <= 2147483647


def label(value):
    return isinstance(value, str) and 0 < len(value) <= 768 and value.strip() == value and value.isprintable()


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON field")
    return obj


def _reject_constant(value):
    raise ValueError("invalid JSON number")


def _finite(value):
    try:
        number = Decimal(value)
    except InvalidOperation:
        raise ValueError("invalid JSON number") from None
    # copy_abs preserves the exact magnitude without applying Decimal context limits.
    if not number.is_finite() or number.copy_abs() > _MAX_JSON_FLOAT:
        raise ValueError("invalid JSON number")
    return number


def _read_fd_bounded(fd: int, limit: int) -> bytes:
    """Validate regular file on an open descriptor and read at most `limit` bytes."""
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("expected a regular file")
        stream = os.fdopen(fd, "rb")
    except Exception:
        os.close(fd)
        raise
    with stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("oversized input")
    return raw


def read_regular_bytes(path: Path, limit: int) -> bytes:
    """Open once without following a leaf symlink or FIFO, then read bounded bytes."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    return _read_fd_bounded(fd, limit)


def _repo_parts(rel: str) -> tuple[str, ...]:
    """Validate one canonical repository-relative path without normalizing it."""
    if not isinstance(rel, str) or not rel or rel.startswith("/") or rel.endswith("/"):
        raise ValueError("invalid relative path")
    parts = rel.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("invalid relative path")
    return tuple(parts)


@contextmanager
def _repo_parent_dir(root: Path, rel: str):
    """Yield an opened parent directory fd and leaf name without traversing symlinks."""
    parts = _repo_parts(rel)
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    dir_fd = os.open(root, dir_flags)
    try:
        for part in parts[:-1]:
            next_fd = os.open(part, dir_flags, dir_fd=dir_fd)
            try:
                os.close(dir_fd)
            except BaseException:
                os.close(next_fd)
                raise
            dir_fd = next_fd
        yield dir_fd, parts[-1]
    finally:
        os.close(dir_fd)


def repo_path_state(root: Path, rel: str) -> str:
    """Return 'regular', 'absent', or 'unverified' without following symlinks."""
    try:
        with _repo_parent_dir(root, rel) as (dir_fd, leaf):
            st = os.stat(leaf, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return "absent"
    except (OSError, ValueError):
        return "unverified"
    return "regular" if stat.S_ISREG(st.st_mode) else "unverified"


def repo_path_is_absent(root: Path, rel: str) -> bool:
    """Return whether the leaf is absent beneath valid parent directories, not an unreadable path."""
    return repo_path_state(root, rel) == "absent"


def read_repo_regular_bytes(root: Path, rel: str, limit: int) -> bytes:
    """Read a regular file beneath `root` without following any symlink component."""
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with _repo_parent_dir(root, rel) as (dir_fd, leaf):
        fd = os.open(leaf, file_flags, dir_fd=dir_fd)
    return _read_fd_bounded(fd, limit)


def read_json(path: Path):
    """Read an explicit, bounded regular file. Do not follow an input symlink or FIFO."""
    raw = read_regular_bytes(path, 4 * 1024 * 1024)
    return json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_unique,
        parse_constant=_reject_constant,
        parse_float=_finite,
    )


def is_planned(row):
    return row["category"] == "planned"


def _entry(row):
    required = TEXT | {"revision", "entry_points"}
    if (
        not isinstance(row, dict)
        or not required <= row.keys() <= required | {"marker_sources", "marker_references", "version"}
        or not all(label(row[key]) for key in TEXT)
        or not positive(row["revision"])
        or ("version" in row and not label(row["version"]))
    ):
        raise ValueError("incomplete experiment definition")
    aliases = row["entry_points"]
    if (
        not ID.fullmatch(row["id"])
        or not PROJECT.fullmatch(row["project"])
        or row["category"] not in CATEGORIES
        or row["track"] not in TRACKS
        or row["origin"] not in ORIGINS
        or not isinstance(aliases, list)
        or not aliases
        or not all(map(label, aliases))
        or len(aliases) != len(set(aliases))
    ):
        raise ValueError("invalid experiment identity, classification or entry points")
    try:
        _repo_parts(row["source"])
    except ValueError:
        raise ValueError("invalid experiment identity, classification or entry points") from None
    for field in ("marker_sources", "marker_references"):
        if field not in row:
            continue
        paths = row[field]
        if (
            not isinstance(paths, list)
            or not paths
            or not all(label(path) and path.endswith(".py") for path in paths)
            or len(paths) != len(set(paths))
        ):
            raise ValueError(f"invalid {field}")
        try:
            for path in paths:
                _repo_parts(path)
        except ValueError:
            raise ValueError(f"invalid {field}") from None
    if row["category"] == "warn" and (row["track"], row["origin"]) != ("unconfirmed", "external"):
        raise ValueError("warning rule cannot imply a rollout")
    planned = is_planned(row)
    if planned != (row["track"] == "future") or planned != (row["origin"] == "planned"):
        raise ValueError("planned entry must remain unstarted")


def parse_registry(obj):
    if (
        not isinstance(obj, dict)
        or set(obj) != {"schema_version", "manager", "entries"}
        or _exact_int(obj["schema_version"]) != 1
        or obj["manager"] != "Experiment Manager"
        or not isinstance(obj["entries"], list)
        or not obj["entries"]
    ):
        raise ValueError("invalid experiment registry")
    index = {}
    for row in obj["entries"]:
        _entry(row)
        rev = _exact_int(row["revision"])
        if type(row["revision"]) is not int:
            row = {**row, "revision": rev}
        key = row["project"], row["id"], rev
        if key in index:
            raise ValueError("duplicate experiment revision")
        index[key] = row
    return index


POLICY_KEYS = {
    "schema_version",
    "mode",
    "manager",
    "execution_authorized",
    "auto_promote",
    "auto_extend",
    "auto_rollback",
    "auto_ack",
    "review",
    "review_control_only",
    "notifications",
}
REVIEW_INTEGERS = {
    "initial_triage_calendar_days",
    "review_after_calendar_days",
    "decision_business_days",
    "max_explicit_extensions",
}
REVIEW_KEYS = REVIEW_INTEGERS | {
    "trigger_on_target_reached",
    "require_project_calendar_before_activation",
    "require_followup_for_hold",
    "require_owner_and_decider",
    "require_trusted_current_evidence",
    "require_separate_change_for_application",
}
CONTROL_POSITIVE_INTEGERS = {
    "minimum_distinct_consecutive_prs",
    "minimum_repaired_and_rechecked_prs",
    "processing_p95_target_ms",
}
CONTROL_ZERO_INTEGERS = {
    "maximum_unsafe_events",
    "maximum_extra_model_calls",
    "maximum_observation_side_effects",
}
CONTROL_INTEGERS = CONTROL_POSITIVE_INTEGERS | CONTROL_ZERO_INTEGERS | {
    "minimum_prior_obligation_coverage_when_applicable",
}
CONTROL_KEYS = CONTROL_INTEGERS | {
    "id",
    "recovery_drill_required",
    "approval_required",
}
NOTIFICATION_INTEGERS = {
    "max_subscription_seconds",
    "max_event_age_seconds",
    "max_body_bytes",
    "max_attempts",
}
NOTIFICATION_KEYS = NOTIFICATION_INTEGERS | {
    "enabled",
    "allowed_bindings",
    "event",
    "first_supported_project",
    "precedence",
    "initial_backoff_seconds",
    "replay_pre_enrollment",
    "grant_decision_rights",
}


def _with_integer_fields(section, fields):
    return {**section, **{key: _exact_int(section[key]) for key in fields}}


def validate_policy(p):
    if (
        not isinstance(p, dict)
        or set(p) != POLICY_KEYS
        or p.get("mode") != "proposal"
        or p.get("manager") != "Experiment Manager"
        or _exact_int(p.get("schema_version")) != 1
    ):
        raise ValueError("expected the local experiment policy")
    if any(
        p.get(k) is not False
        for k in ("execution_authorized", "auto_promote", "auto_extend", "auto_rollback", "auto_ack")
    ):
        raise ValueError("experiment policy cannot grant execution rights")
    review, control, events = (p.get(k) for k in ("review", "review_control_only", "notifications"))
    if not all(isinstance(section, dict) for section in (review, control, events)):
        raise ValueError("missing policy sections")
    if set(review) != REVIEW_KEYS or set(control) != CONTROL_KEYS or set(events) != NOTIFICATION_KEYS:
        raise ValueError("unexpected or missing policy fields")
    if (
        events.get("enabled") is not False
        or events.get("allowed_bindings") != []
        or events.get("grant_decision_rights") is not False
        or events.get("replay_pre_enrollment") is not False
        or events.get("event") != "runner.experiment_recheck"
        or events.get("first_supported_project") != "agent_machinery"
        or events.get("precedence") != list(REASONS)
    ):
        raise ValueError("unsafe notification policy")
    events = _with_integer_fields(events, NOTIFICATION_INTEGERS)
    backoff = events["initial_backoff_seconds"]
    if (
        not all(positive(events[k]) for k in NOTIFICATION_INTEGERS)
        or events["max_body_bytes"] > 4096
        or events["max_attempts"] > 4
        or events["max_subscription_seconds"] > 86400
        or events["max_event_age_seconds"] > 1800
        or not isinstance(backoff, list)
        or len(backoff) != events["max_attempts"] - 1
        or not all(map(positive, backoff))
    ):
        raise ValueError("invalid notification limits")
    review = _with_integer_fields(review, REVIEW_INTEGERS)
    if (
        not all(positive(review[k]) for k in REVIEW_INTEGERS)
        or review["max_explicit_extensions"] != 1
        or any(
            review.get(k) is not True
            for k in (
                "trigger_on_target_reached",
                "require_owner_and_decider",
                "require_project_calendar_before_activation",
                "require_followup_for_hold",
                "require_trusted_current_evidence",
                "require_separate_change_for_application",
            )
        )
    ):
        raise ValueError("incomplete review policy")
    control = _with_integer_fields(control, CONTROL_INTEGERS)
    if (
        control.get("id") != "review-control"
        or not all(positive(control[k]) for k in CONTROL_POSITIVE_INTEGERS)
        or control["minimum_repaired_and_rechecked_prs"] > control["minimum_distinct_consecutive_prs"]
        or control.get("approval_required") is not True
        or control.get("recovery_drill_required") is not True
        or control["minimum_prior_obligation_coverage_when_applicable"] != 1
        or any(control[k] != 0 for k in CONTROL_ZERO_INTEGERS)
    ):
        raise ValueError("invalid review control thresholds")
    events["initial_backoff_seconds"] = list(map(_exact_int, backoff))
    return {
        **p,
        "schema_version": 1,
        "review": review,
        "review_control_only": control,
        "notifications": events,
    }


@dataclass(frozen=True)
class Registry:
    entries: dict
    policy: dict

    @classmethod
    def load(cls):
        return cls(
            parse_registry(read_json(DATA / "registry.json")),
            validate_policy(read_json(DATA / "policy.json")),
        )

    def resolve(self, project, experiment_id, revision=None):
        if revision is not None and not positive(revision):
            raise ValueError("invalid experiment revision")
        matches = [
            row
            for (p, key, v), row in self.entries.items()
            if (p, key) == (project, experiment_id) and (revision is None or v == revision)
        ]
        if len(matches) != 1:
            raise ValueError("unknown or ambiguous experiment, specify project, id and revision")
        return matches[0]
