"""Read-only readiness contract shared by Model Selector and standalone Math Runner."""
import json
import os
from pathlib import Path
import stat

from .catalog_schema import InvalidInput

MAX_READINESS_BYTES = 1_048_576
VALID_AVAILABILITY = ("available", "unavailable", "unknown")
VALID_VERIFIERS = ("operator", "live_probe")
PROFILE_ALLOWED_KEYS = frozenset({"availability", "verified_by", "verified_at", "blocked_until", "last_error_code"})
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
