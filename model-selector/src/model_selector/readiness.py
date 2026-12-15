"""Dynamic readiness overlay and atomic cooldown updates for model-selector.

Keeps static policy in catalog files separate from runtime availability/cooldowns,
and enforces one-way safety boundaries so unverified runtime events never promote
profiles to 'available'.
"""
import copy
import time

from .catalog_schema import write_json_atomic
from .core import InvalidInput, validate as validate_core
from .opengateway import apply_opengateway_pricing

from .readiness_schema import (
    MAX_READINESS_BYTES, VALID_AVAILABILITY, VALID_VERIFIERS, load_readiness,
    apply_readiness, update_readiness, validate_readiness, _require_nonempty_str, _require_nonneg_int,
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

    apply_readiness(resolved, readiness, current_now)
    if pricing is not None:
        resolved = apply_opengateway_pricing(resolved, pricing)
    return resolved
