"""Pure tier-scoped OpenGateway dynamic model switching policy.

Computes weighted effective agent-loop cost and reorders same-tier,
non-fallback OpenGateway profiles in-place within `routing_preferences`
without touching external providers or lower-tier models.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math

from .pricing import OPENGATEWAY_QUOTA_GROUP, extract_opengateway_model_id

# Calibrated from real OpenCode agentic runs (~1.62M input, ~0.62M output+reasoning, ~195M cache read).
DEFAULT_WEIGHTS = (1.0, 0.4, 120.0)


def effective_agent_cost(
    entry: dict | None,
    weights: tuple[float, float, float] = DEFAULT_WEIGHTS,
) -> float | None:
    """Compute weighted effective agent-loop cost for a model pricing entry."""
    if not isinstance(entry, dict):
        return None
    try:
        p_in = float(entry["prompt_per_1m"])
        p_out = float(entry["completion_per_1m"])
        p_cr = float(entry.get("cache_read_per_1m", p_in))
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if not all(math.isfinite(x) and x >= 0.0 for x in (p_in, p_out, p_cr)):
        return None
    w_in, w_out, w_cr = weights
    return w_in * p_in + w_out * p_out + w_cr * p_cr


def apply_opengateway_pricing(
    catalog: dict,
    pricing_snapshot: dict | None,
    *,
    weights: tuple[float, float, float] = DEFAULT_WEIGHTS,
) -> dict:
    """Reorder same-tier non-fallback OpenGateway profiles in routing_preferences by effective cost."""
    resolved = copy.deepcopy(catalog)
    if not isinstance(pricing_snapshot, dict):
        return resolved
    models = pricing_snapshot.get("models")
    if not isinstance(models, dict) or not models:
        return resolved

    by_id = {
        p["id"]: p
        for p in (resolved.get("profiles") or ())
        if isinstance(p, dict) and isinstance(p.get("id"), str)
    }

    cost_by_profile: dict[str, float] = {}
    for pid, profile in by_id.items():
        if profile.get("quota_group") != OPENGATEWAY_QUOTA_GROUP:
            continue
        if profile.get("fallback_only", False):
            continue
        mid = extract_opengateway_model_id(profile.get("model"))
        if not mid:
            continue
        eff = effective_agent_cost(models.get(mid), weights=weights)
        if eff is not None:
            cost_by_profile[pid] = eff

    if len(cost_by_profile) < 2:
        return resolved

    prefs = resolved.get("routing_preferences")
    if not isinstance(prefs, dict):
        return resolved

    changed = False
    for intent, ordered_ids in list(prefs.items()):
        if not isinstance(ordered_ids, list):
            continue
        slots_by_tier: dict[int, list[tuple[int, str, float]]] = {}
        for idx, pid in enumerate(ordered_ids):
            if pid not in cost_by_profile:
                continue
            tier = int(by_id[pid].get("capability_tier", 0))
            slots_by_tier.setdefault(tier, []).append((idx, pid, cost_by_profile[pid]))

        new_order = list(ordered_ids)
        for group in slots_by_tier.values():
            if len(group) < 2:
                continue
            positions = [idx for idx, _, _ in group]
            sorted_ids = [pid for _, pid, _ in sorted(group, key=lambda item: (item[2], item[0]))]
            for pos, pid in zip(positions, sorted_ids):
                if new_order[pos] != pid:
                    changed = True
                new_order[pos] = pid
        prefs[intent] = new_order

    if changed:
        canonical = json.dumps(
            {pid: round(cost_by_profile[pid], 8) for pid in sorted(cost_by_profile)},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        p_sha = hashlib.sha256(canonical).hexdigest()[:8]
        resolved["version"] = f"{resolved.get('version', 'unspecified')}+ogprice:{p_sha}"
    return resolved


def ranking_summary(
    catalog: dict,
    pricing_snapshot: dict | None,
    *,
    weights: tuple[float, float, float] = DEFAULT_WEIGHTS,
) -> list[dict]:
    """Return diagnostic effective-cost ranking for tracked OpenGateway profiles."""
    models = (pricing_snapshot or {}).get("models") if isinstance(pricing_snapshot, dict) else {}
    rows: list[dict] = []
    for p in catalog.get("profiles") or ():
        if not isinstance(p, dict) or p.get("quota_group") != OPENGATEWAY_QUOTA_GROUP:
            continue
        mid = extract_opengateway_model_id(p.get("model"))
        entry = models.get(mid) if (mid and isinstance(models, dict)) else None
        eff = effective_agent_cost(entry, weights=weights)
        rows.append({
            "profile_id": p["id"],
            "model": mid,
            "capability_tier": p.get("capability_tier"),
            "availability": p.get("availability"),
            "effective_cost": round(eff, 6) if eff is not None else None,
            "pricing": entry,
        })
    rows.sort(key=lambda r: (r["effective_cost"] is None, r["effective_cost"] or 0.0, r["profile_id"]))
    return rows
