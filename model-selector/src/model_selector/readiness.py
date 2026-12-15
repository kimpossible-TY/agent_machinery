"""Dynamic readiness overlay and atomic cooldown updates for model-selector.

Keeps static policy in catalog files separate from runtime availability/cooldowns,
and enforces one-way safety boundaries so unverified runtime events never promote
profiles to 'available'.
"""
import copy
import hashlib
import json
import time

from .catalog_schema import write_json_atomic
from .core import InvalidInput, validate as validate_core
from .opengateway import apply_opengateway_pricing

from .readiness_schema import (
    MAX_READINESS_BYTES, VALID_AVAILABILITY, VALID_VERIFIERS, load_readiness,
    update_readiness, validate_readiness, _require_nonempty_str, _require_nonneg_int,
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
