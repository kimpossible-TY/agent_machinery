"""Dynamic readiness overlay and atomic cooldown updates for model-selector.

Keeps static policy in catalog files separate from runtime availability/cooldowns,
and enforces one-way safety boundaries so unverified runtime events never promote
profiles to 'available'.
"""
import copy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time

from .core import InvalidInput, validate as validate_core
from .opengateway import apply_opengateway_pricing

from .readiness_schema import (
    MAX_READINESS_BYTES, VALID_AVAILABILITY, VALID_VERIFIERS, load_readiness,
    validate_readiness, _require_nonempty_str, _require_nonneg_int,
)


def resolve_catalog(
    catalog: dict,
    readiness: dict | None,
    *,
    now: int | None = None,
    pricing: dict | None = None,
) -> dict:
    validate_core({"task_id": "_catalog_check", "goal": "_catalog_check"}, catalog)
    resolved = copy.deepcopy(catalog)
    if readiness is None:
        return apply_opengateway_pricing(resolved, pricing) if pricing is not None else resolved

    validate_readiness(readiness)
    current_now = int(time.time()) if now is None else now
    _require_nonneg_int(current_now, "now")

    canonical = json.dumps(readiness, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    r_sha = hashlib.sha256(canonical).hexdigest()[:12]
    resolved["version"] = f"{catalog.get('version', 'unspecified')}+readiness:{r_sha}"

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
    if pricing is not None:
        resolved = apply_opengateway_pricing(resolved, pricing)
    return resolved


def write_json_atomic(path: Path, payload: dict) -> None:
    if path.is_symlink():
        raise InvalidInput("refusing_symlink_target")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        os.fchmod(tmp_fd, 0o600)
        encoded = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        with os.fdopen(tmp_fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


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

    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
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
                entry = {
                    "blocked_until": new_until,
                    "reason": _require_nonempty_str(reason, "reason") if reason is not None else "quota_429",
                    "updated_at": current_now,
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
            existing_p = dict(data["profiles"].get(pid, {}))
            existing_p["availability"] = "unavailable"
            existing_p["verified_by"] = None
            existing_p["verified_at"] = None
            existing_p["last_error_code"] = _require_nonempty_str(reason, "reason") if reason is not None else "auth_error"
            data["profiles"][pid] = existing_p

        elif event == "set-availability":
            pid = _require_nonempty_str(profile_id, "profile_id")
            if availability not in VALID_AVAILABILITY:
                raise InvalidInput("invalid_profile_availability")
            existing_p = dict(data["profiles"].get(pid, {}))
            existing_p["availability"] = availability
            if availability == "available":
                if verified_by not in VALID_VERIFIERS:
                    raise InvalidInput("set_availability_available_requires_verifier")
                existing_p["verified_by"] = verified_by
                existing_p["verified_at"] = current_now
                existing_p["last_error_code"] = None
            else:
                existing_p["verified_by"] = None
                existing_p["verified_at"] = None
            if blocked_until == 0:
                existing_p["blocked_until"] = None
            elif blocked_until is not None:
                _require_nonneg_int(blocked_until, "blocked_until")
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
                    entry["updated_at"] = current_now
                    data["quota_groups"][qg_name] = entry
            if profile_id:
                pid = _require_nonempty_str(profile_id, "profile_id")
                if pid in data["profiles"]:
                    entry = dict(data["profiles"][pid])
                    entry["blocked_until"] = None
                    data["profiles"][pid] = entry
        else:
            raise InvalidInput("unknown_readiness_event")

        data["updated_at"] = current_now
        validate_readiness(data)
        write_json_atomic(path, data)
        return data
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)
