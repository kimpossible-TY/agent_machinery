"""Recover standalone runner state from committed readiness events."""
from pathlib import Path

from .readiness_schema import load_readiness


def profile_availability_seq(path, profile_id):
    """Current availability sequence for a profile, or None if unreadable."""
    try:
        row = load_readiness(Path(path))["profiles"].get(profile_id, {})
    except (OSError, ValueError):
        return None
    seq = row.get("availability_seq")
    return seq if type(seq) is int else None


_LEGACY_AUTH_WRITE = object()


def note_auth_failure(ctx, path, profile_id, failed_at, result=_LEGACY_AUTH_WRITE):
    """Use the committed sequence to avoid racing a concurrent verification."""
    ctx.setdefault("auth_failed_at", {})[profile_id] = failed_at
    seqs = ctx.setdefault("auth_failed_seq", {})
    if result is not _LEGACY_AUTH_WRITE or not path:
        seqs.pop(profile_id, None)
        if isinstance(result, dict) and result.get("applied") is True and not result.get("stale"):
            seq = result.get("availability_seq")
            if type(seq) is int:
                seqs[profile_id] = seq
        return
    try:
        row = load_readiness(Path(path))["profiles"].get(profile_id, {})
    except (OSError, ValueError):
        seqs.pop(profile_id, None)
        return
    seq = row.get("availability_seq")
    verified_at = row.get("verified_at")
    # Legacy callers may read a row already superseded by verification.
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
    """Require a later sequence or, without sequence evidence, a newer timestamp."""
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
            restored = failed < verified_at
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
