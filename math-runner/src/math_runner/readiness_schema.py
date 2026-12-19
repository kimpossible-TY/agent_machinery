"""Shared readiness validation, updates and legacy timer recovery."""
import hashlib
import fcntl
import time
import json
import os
from pathlib import Path
import stat

from .catalog_schema import InvalidInput, write_json_atomic

MAX_READINESS_BYTES = 1_048_576
VALID_AVAILABILITY = ("available", "unavailable", "unknown")
VALID_VERIFIERS = ("operator", "live_probe")
PROFILE_ALLOWED_KEYS = frozenset({"availability", "verified_by", "verified_at", "blocked_until", "last_error_code", "availability_changed_at", "availability_seq"})
QUOTA_GROUP_ALLOWED_KEYS = frozenset({"blocked_until", "reason", "updated_at", "source_run_id"})
ROOT_ALLOWED_KEYS = frozenset({"schema_version", "updated_at", "profiles", "quota_groups"})


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise InvalidInput("duplicate_readiness_key")
        result[key] = value
    return result


def _bad_constant(_value):
    raise InvalidInput("nonfinite_readiness_number")


def _parse_json_strict(raw: bytes) -> dict:
    try:
        data = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_bad_constant,
        )
    except (UnicodeDecodeError, ValueError) as exc:
        raise InvalidInput("invalid_readiness_json") from exc
    if not isinstance(data, dict):
        raise InvalidInput("readiness_must_be_object")
    return data


def _require_nonneg_int(value, label: str) -> int:
    if type(value) is not int or value < 0:
        raise InvalidInput(f"invalid_{label}")
    return value


def _require_nonempty_str(value, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidInput(f"invalid_{label}")
    return value


def _availability_is_stale(existing_p: dict, current_now: int) -> bool:
    """True when a newer availability change already superseded this event.

    Compared under the readiness lock against the stored row. Auth
    failures clear ``verified_at``, so the per-profile
    ``availability_changed_at`` stamp (set on every availability
    change, including auth_error) is what stops an older success
    arriving late from resurrecting ``available``; the legacy
    ``verified_at`` comparison covers rows written before the stamp.
    """
    changed_at = existing_p.get("availability_changed_at")
    if type(changed_at) is int and changed_at > current_now:
        return True
    verified_at = existing_p.get("verified_at")
    return type(verified_at) is int and verified_at > current_now


def validate_readiness(data: dict) -> dict:
    if not isinstance(data, dict):
        raise InvalidInput("readiness_must_be_object")
    if set(data.keys()) - ROOT_ALLOWED_KEYS:
        raise InvalidInput("unknown_readiness_root_keys")
    if type(data.get("schema_version")) is not int or data["schema_version"] != 1:
        raise InvalidInput("invalid_readiness_schema_version")
    _require_nonneg_int(data.get("updated_at"), "updated_at")

    profiles = data.get("profiles")
    quota_groups = data.get("quota_groups")
    if not isinstance(profiles, dict) or not isinstance(quota_groups, dict):
        raise InvalidInput("readiness_profiles_and_quota_groups_required")

    for pid, entry in profiles.items():
        _require_nonempty_str(pid, "profile_id")
        if not isinstance(entry, dict):
            raise InvalidInput("invalid_profile_entry")
        if set(entry.keys()) - PROFILE_ALLOWED_KEYS:
            raise InvalidInput("unknown_profile_entry_keys")
        availability = entry.get("availability")
        if availability is not None and availability not in VALID_AVAILABILITY:
            raise InvalidInput("invalid_profile_availability")
        verified_by = entry.get("verified_by")
        if verified_by is not None and verified_by not in VALID_VERIFIERS:
            raise InvalidInput("invalid_verified_by")
        verified_at = entry.get("verified_at")
        if verified_at is not None:
            _require_nonneg_int(verified_at, "verified_at")
        changed_at = entry.get("availability_changed_at")
        if changed_at is not None:
            _require_nonneg_int(changed_at, "availability_changed_at")
        seq = entry.get("availability_seq")
        if seq is not None:
            _require_nonneg_int(seq, "availability_seq")
        if availability == "available":
            if verified_by not in VALID_VERIFIERS or type(verified_at) is not int or verified_at < 0:
                raise InvalidInput("unverified_available_promotion")
        if entry.get("blocked_until") is not None:
            _require_nonneg_int(entry["blocked_until"], "blocked_until")
        if entry.get("last_error_code") is not None:
            _require_nonempty_str(entry["last_error_code"], "last_error_code")

    for qg, entry in quota_groups.items():
        _require_nonempty_str(qg, "quota_group")
        if not isinstance(entry, dict):
            raise InvalidInput("invalid_quota_group_entry")
        if set(entry.keys()) - QUOTA_GROUP_ALLOWED_KEYS:
            raise InvalidInput("unknown_quota_group_keys")
        if entry.get("blocked_until") is not None:
            _require_nonneg_int(entry["blocked_until"], "blocked_until")
        if entry.get("updated_at") is not None:
            _require_nonneg_int(entry["updated_at"], "quota_updated_at")
        if entry.get("reason") is not None:
            _require_nonempty_str(entry["reason"], "reason")
        if entry.get("source_run_id") is not None:
            _require_nonempty_str(entry["source_run_id"], "source_run_id")

    return data


def load_readiness(path: Path) -> dict:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise InvalidInput("readiness_unavailable") from None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or (info.st_mode & 0o077):
            raise InvalidInput("readiness_permissions_or_type")
        raw = stream.read(MAX_READINESS_BYTES + 1)
    if len(raw) > MAX_READINESS_BYTES:
        raise InvalidInput("readiness_too_large")
    return validate_readiness(_parse_json_strict(raw))

def with_cooldowns(readiness, groups, now):
    now = int(time.time()) if now is None else now
    for group, until in groups:
        _require_nonempty_str(group, "quota_group")
        if isinstance(until, str) and until.isascii() and until.isdecimal():
            until = int(until)
        _require_nonneg_int(until, "blocked_until")
        if readiness is None:
            readiness = {"schema_version": 1, "updated_at": now, "profiles": {}, "quota_groups": {}}
        entry = readiness["quota_groups"].setdefault(group, {})
        entry["blocked_until"] = max(until, entry.get("blocked_until") or 0)
    return readiness


def apply_readiness(resolved, readiness, current_now):
    """Overlay validated availability and active timers on a catalog copy."""
    canonical = json.dumps(readiness, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8", "surrogateescape")
    r_sha = hashlib.sha256(canonical).hexdigest()[:12]
    resolved["version"] = f"{resolved.get('version', 'unspecified')}+readiness:{r_sha}"

    r_profiles = readiness["profiles"]
    r_groups = readiness["quota_groups"]
    for profile in resolved["profiles"]:
        eff = profile["availability"]
        pr = r_profiles.get(profile["id"])
        if pr is not None and pr.get("availability") is not None:
            eff = pr["availability"]
        p_until = pr.get("blocked_until") if pr is not None else None
        qg_entry = r_groups.get(profile["quota_group"])
        qg_until = qg_entry.get("blocked_until") if qg_entry is not None else None
        if (type(p_until) is int and p_until > current_now) or (type(qg_until) is int and qg_until > current_now):
            eff = "unavailable"
        profile["availability"] = eff


def profile_availability_seq(path, profile_id):
    """Current availability sequence for a profile, or None if unreadable."""
    try:
        row = load_readiness(Path(path))["profiles"].get(profile_id, {})
    except (OSError, ValueError):
        return None
    seq = row.get("availability_seq")
    return seq if type(seq) is int else None


def note_auth_failure(ctx, path, profile_id, failed_at, result=None):
    """Record an auth failure and the availability seq it produced.

    Prefer the lock-committed writer result (``update_readiness`` /
    ``record_readiness_event``): it reports whether the failure was
    applied and the exact ``availability_seq`` it produced, so a
    concurrent re-verification between the locked write and this call
    cannot leak the verification's seq into ``auth_failed_seq``. Stale
    events that were superseded by a newer verification record no seq.
    Only when the writer result is unavailable (write failure or legacy
    callers) fall back to reading the file, and then never capture the
    seq of a row already superseded by a newer verification.
    """
    ctx.setdefault("auth_failed_at", {})[profile_id] = failed_at
    seqs = ctx.setdefault("auth_failed_seq", {})
    if isinstance(result, dict) and ("applied" in result or "stale" in result):
        seq = result.get("availability_seq")
        if result.get("applied") is True and not result.get("stale") and type(seq) is int:
            seqs[profile_id] = seq
        else:
            seqs.pop(profile_id, None)
        return
    if not path:
        seqs.pop(profile_id, None)
        return
    try:
        row = load_readiness(Path(path))["profiles"].get(profile_id, {})
    except (OSError, ValueError):
        seqs.pop(profile_id, None)
        return
    seq = row.get("availability_seq")
    verified_at = row.get("verified_at")
    # Only skip capturing seq when the row is already superseded by a
    # strictly newer verification; a verification at or before failed_at
    # (when the failure write did not land) must not restore on resume.
    superseded = (
        row.get("availability") == "available"
        and type(verified_at) is int
        and type(failed_at) is int
        and verified_at > failed_at
    )
    if superseded or type(seq) is not int:
        seqs.pop(profile_id, None)
    else:
        seqs[profile_id] = seq


def restore_verified_profiles(ctx, path, now):
    """Lift only auth exclusions with newer, explicit verification evidence.

    Event order, not just wall-clock seconds, decides: when the runner
    recorded the profile's ``availability_seq`` at auth-failure time, a
    shared row is restored only if a later availability write (higher
    seq) made it available -- this orders a same-second re-verification
    after the failure and a same-second failure after an earlier
    verification correctly. Contexts without a recorded seq (legacy
    rows / manually built contexts) fall back to timestamps, where a
    same-second re-verification counts because the shared row being
    ``available`` means the verification was the last write.
    """
    failures = ctx.get("auth_failed_at", {})
    if not path or not failures:
        return
    try:
        profiles = load_readiness(Path(path))["profiles"]
    except (OSError, ValueError):
        return
    seqs = ctx.get("auth_failed_seq") or {}
    for pid, failed in list(failures.items()):
        row = profiles.get(pid, {})
        if row.get("availability") != "available":
            continue
        verified_at = row.get("verified_at")
        if type(verified_at) is not int or verified_at > now:
            continue
        failed_seq, row_seq = seqs.get(pid), row.get("availability_seq")
        if type(failed_seq) is int and type(row_seq) is int:
            restored = row_seq > failed_seq
        else:
            restored = failed <= verified_at
        if restored:
            ctx["disabled_profiles"] = [p for p in ctx.get("disabled_profiles", []) if p != pid]
            del failures[pid]
            if pid in seqs:
                del seqs[pid]


def legacy_cooldowns(groups, resets, path):
    """Old snapshots sorted groups and deadlines independently."""
    if not groups or not resets:
        return {}
    try:
        saved = load_readiness(Path(path))["quota_groups"] if path else {}
    except (OSError, ValueError):
        saved = {}
    latest = max(resets)
    result = {}
    for group in groups:
        until = saved.get(group, {}).get("blocked_until")
        result[group] = until if until in resets or (until and until > latest) else latest
    return result


def update_readiness(
    path: Path,
    *,
    event: str,
    now: int | None = None,
    profile_id: str | None = None,
    quota_group: str | None = None,
    blocked_until: int | None = None,
    availability: str | None = None,
    verified_by: str | None = None,
    source_run_id: str | None = None,
    reason: str | None = None,
) -> dict:
    if path.is_symlink():
        raise InvalidInput("readiness_symlink_rejected")
    current_now = int(time.time()) if now is None else now
    _require_nonneg_int(current_now, "now")

    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = path.parent / f"{path.name}.lock"
    if lock_path.is_symlink():
        raise InvalidInput("readiness_lock_symlink_rejected")

    applied = True
    stale = False
    target_profile = None
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        deadline = time.monotonic() + 3
        while True:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if time.monotonic() >= deadline:
                    raise TimeoutError("readiness_lock_timeout") from exc
                time.sleep(0.05)
        if path.is_symlink():
            raise InvalidInput("readiness_symlink_rejected")
        if path.exists():
            data = load_readiness(path)
        else:
            data = {"schema_version": 1, "updated_at": current_now, "profiles": {}, "quota_groups": {}}

        if event == "quota_429":
            if not quota_group and not profile_id:
                raise InvalidInput("quota_429_requires_target")
            if type(blocked_until) is not int or blocked_until <= 0:
                raise InvalidInput("quota_429_requires_positive_blocked_until")
            if quota_group:
                qg_name = _require_nonempty_str(quota_group, "quota_group")
                existing_qg = data["quota_groups"].get(qg_name, {})
                prev_until = existing_qg.get("blocked_until")
                new_until = max(prev_until, blocked_until) if type(prev_until) is int else blocked_until
                prev_updated = existing_qg.get("updated_at")
                entry = {
                    "blocked_until": new_until,
                    "reason": _require_nonempty_str(reason, "reason") if reason is not None else "quota_429",
                    "updated_at": max(prev_updated, current_now) if type(prev_updated) is int else current_now,
                }
                if source_run_id is not None:
                    entry["source_run_id"] = _require_nonempty_str(source_run_id, "source_run_id")
                elif "source_run_id" in existing_qg:
                    entry["source_run_id"] = existing_qg["source_run_id"]
                data["quota_groups"][qg_name] = entry
            if profile_id:
                pid = _require_nonempty_str(profile_id, "profile_id")
                existing_p = dict(data["profiles"].get(pid, {}))
                prev_until = existing_p.get("blocked_until")
                existing_p["blocked_until"] = max(prev_until, blocked_until) if type(prev_until) is int else blocked_until
                existing_p["last_error_code"] = "quota_429"
                data["profiles"][pid] = existing_p

        elif event == "auth_error":
            pid = _require_nonempty_str(profile_id, "profile_id")
            target_profile = pid
            # Validate arguments before the staleness guard so malformed
            # events are rejected regardless of their event time.
            reason_code = _require_nonempty_str(reason, "reason") if reason is not None else "auth_error"
            existing_p = dict(data["profiles"].get(pid, {}))
            # A failure recorded late (its event time predates a later
            # availability change) must not erase that change. Compared
            # here, under the lock, against the stored row; the
            # availability_changed_at stamp this branch writes is what
            # keeps a later-arriving older success from resurrecting
            # the profile after verified_at is cleared below.
            if _availability_is_stale(existing_p, current_now):
                applied = False
                stale = True
            else:
                existing_p["availability"] = "unavailable"
                existing_p["verified_by"] = None
                existing_p["verified_at"] = None
                existing_p["availability_changed_at"] = current_now
                prev_seq = existing_p.get("availability_seq")
                existing_p["availability_seq"] = prev_seq + 1 if type(prev_seq) is int else 1
                existing_p["last_error_code"] = reason_code
                data["profiles"][pid] = existing_p

        elif event == "set-availability":
            pid = _require_nonempty_str(profile_id, "profile_id")
            target_profile = pid
            # Validate every argument before the staleness guard so a
            # stale event cannot smuggle malformed values past review.
            if availability not in VALID_AVAILABILITY:
                raise InvalidInput("invalid_profile_availability")
            if availability == "available" and verified_by not in VALID_VERIFIERS:
                raise InvalidInput("set_availability_available_requires_verifier")
            if verified_by is not None and verified_by not in VALID_VERIFIERS:
                raise InvalidInput("invalid_verified_by")
            if blocked_until is not None:
                _require_nonneg_int(blocked_until, "blocked_until")
            existing_p = dict(data["profiles"].get(pid, {}))
            if _availability_is_stale(existing_p, current_now):
                # Stale availability write: a newer availability change
                # already superseded this event time (under the lock);
                # leave the row untouched.
                applied = False
                stale = True
                existing_p = None
            else:
                existing_p["availability"] = availability
                existing_p["availability_changed_at"] = current_now
                prev_seq = existing_p.get("availability_seq")
                existing_p["availability_seq"] = prev_seq + 1 if type(prev_seq) is int else 1
            if existing_p is not None and availability == "available":
                existing_p["verified_by"] = verified_by
                existing_p["verified_at"] = current_now
                existing_p["last_error_code"] = None
            elif existing_p is not None:
                existing_p["verified_by"] = None
                existing_p["verified_at"] = None
            if existing_p is not None:
                if blocked_until == 0:
                    existing_p["blocked_until"] = None
                elif blocked_until is not None:
                    existing_p["blocked_until"] = blocked_until
                data["profiles"][pid] = existing_p

        elif event == "clear-cooldown":
            if not quota_group and not profile_id:
                raise InvalidInput("clear_cooldown_requires_target")
            if quota_group:
                qg_name = _require_nonempty_str(quota_group, "quota_group")
                if qg_name in data["quota_groups"]:
                    entry = dict(data["quota_groups"][qg_name])
                    entry["blocked_until"] = None
                    prev_updated = entry.get("updated_at")
                    entry["updated_at"] = max(prev_updated, current_now) if type(prev_updated) is int else current_now
                    data["quota_groups"][qg_name] = entry
            if profile_id:
                pid = _require_nonempty_str(profile_id, "profile_id")
                if pid in data["profiles"]:
                    entry = dict(data["profiles"][pid])
                    entry["blocked_until"] = None
                    data["profiles"][pid] = entry
        else:
            raise InvalidInput("unknown_readiness_event")

        prev_updated = data.get("updated_at")
        data["updated_at"] = max(prev_updated, current_now) if type(prev_updated) is int else current_now
        validate_readiness(data)
        write_json_atomic(path, data)
        row = data["profiles"].get(target_profile, {}) if target_profile else {}
        availability_seq = row.get("availability_seq") if isinstance(row, dict) else None
        return {
            "updated_at": data["updated_at"],
            "availability_seq": availability_seq if type(availability_seq) is int else None,
            "applied": applied,
            "stale": stale,
        }
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


def record_readiness_event(ctx, writer, config, **event):
    """Retry a busy writer once and expose failures without copying provider text.

    Returns the writer's lock-committed result (updated_at,
    availability_seq, applied, stale) on success, or ``None`` after
    recording a write failure.
    """
    for attempt in range(2):
        code, result, error = writer(config, **event)
        if not code:
            return result if isinstance(result, dict) else None
        busy = isinstance(result, dict) and result.get("reason_codes") == ["readiness_lock_timeout"]
        if not busy or attempt:
            break
    ctx.setdefault("readiness_write_failures", []).append({
        "event": event["event"], "profile_id": event.get("profile_id"),
        "quota_group": event.get("quota_group"), "blocked_until": event.get("blocked_until"),
        "at": event["now"], "exit_code": code, "attempts": attempt + 1,
        "reason": "lock_timeout" if busy else "write_failed",
    })
    return None
