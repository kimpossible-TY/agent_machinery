"""Dynamic readiness overlay and atomic cooldown updates for model-selector.

Keeps static policy in catalog files separate from runtime availability/cooldowns,
and enforces one-way safety boundaries so unverified runtime events never promote
profiles to 'available'.
"""
import copy
import time

from .catalog_schema import InvalidInput, validate_catalog, write_json_atomic
from .opengateway import apply_opengateway_pricing

from .readiness_schema import (
    MAX_READINESS_BYTES, VALID_AVAILABILITY, VALID_VERIFIERS, load_readiness,
    apply_readiness, update_readiness, validate_readiness, with_cooldowns,
    _require_nonempty_str, _require_nonneg_int,
)


def resolve_catalog(
    catalog: dict,
    readiness: dict | None,
    *,
    now: int | None = None,
    pricing: dict | None = None,
) -> dict:
    validate_catalog(catalog)
    # Validate the clock before any early return: a negative --now must
    # never reach pricing freshness checks, which would treat an expired
    # cache as fresh (fetched_at + ttl <= negative is False).
    current_now = _require_nonneg_int(int(time.time()) if now is None else now, "now")
    resolved = copy.deepcopy(catalog)
    if readiness is None:
        # Static catalog fields are never verification evidence: only a
        # validated readiness snapshot can stamp verified_availability.
        for profile in resolved["profiles"]:
            profile["verified_availability"] = False
        return apply_opengateway_pricing(resolved, pricing) if pricing is not None else resolved

    validate_readiness(readiness)

    apply_readiness(resolved, readiness, current_now)
    if pricing is not None:
        resolved = apply_opengateway_pricing(resolved, pricing)
    return resolved
