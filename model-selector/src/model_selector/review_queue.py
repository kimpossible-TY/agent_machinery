"""Read-only, provenance-separated review order over existing assignments."""
from contextlib import closing
import hashlib
import heapq
import json
import math
import sqlite3
from pathlib import Path

from . import core, routing
from .catalog_schema import (
    ESCAPED_STORAGE_PREFIX, json_loads_bounded, reject_symlink_loops_in_family, safe_resolve_path,
)


def checksum(digest, result):
    """Detect accidental swaps and stale metadata. This is not authentication."""
    fields = (digest, result["task_id"], result["policy_version"], result["catalog_version"],
              result["decision_source"], result.get("simulation"), result["assessment"],
              result["selection"], result["fallbacks"], result.get("floor_policy"), result["decision_engine"])
    for key in ("candidate_order", "deferred_fallbacks", "fallback_order", "quota_resets",
                "deferred_fallback_resets"):
        if key in result:
            fields += ((key, result[key]),)
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def valid_assignment(task_id, digest, result):
    """Original pre-engine rows retain the existing resume contract."""
    if not isinstance(result, dict) or result.get("task_id") != task_id:
        return False
    if "decision_engine" not in result and "review_checksum" not in result:
        return True
    try:
        source = result["decision_source"]
        return (result["policy_version"] == core.POLICY_VERSION
                and result["decision_engine"]["version"] == routing.VERSION
                and source in ("gemini_api", "fixture")
                and result.get("simulation", False) is (source == "fixture")
                and result["status"] == "assigned" and result["execution_authorized"] is False
                and result["review_checksum"] == checksum(digest, result))
    except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
        return False


def _row(task_id, digest, result, fixtures):
    if not isinstance(task_id, str) or not isinstance(result, dict):
        raise ValueError
    if "decision_engine" not in result and "review_checksum" not in result:
        return "unscored"
    if not valid_assignment(task_id, digest, result):
        raise ValueError
    engine = result["decision_engine"]
    if engine["status"] != "computed":
        return "unscored"
    if (result["decision_source"] == "fixture") != fixtures:
        return "other_source"
    assessment = result["assessment"]
    tier = assessment["minimum_tier"]
    # Routing rounds the raw expectation up. The accepted probability
    # tolerance permits a value just above 3 for a concentrated distribution.
    if type(tier) is not int or tier not in (1, 2, 3, 4) or tier != max(
            assessment[f"{name}_tier"] for name in routing.AXES):
        raise ValueError
    review = engine["review"]
    mass, distance = review["lower_mass"], review["down_kl"]
    if (type(mass) not in (int, float) or not 0 <= mass <= 1
            or (distance is not None and (type(distance) not in (int, float)
                                          or not math.isfinite(distance) or distance < 0))):
        raise ValueError
    return dict(task_id=task_id, minimum_tier=tier, lower_mass=mass, down_kl=distance,
                independent_verification_recommended=assessment["independent_verification_recommended"])


def review_queue(path, *, limit, fixtures=False, order="lower_mass"):
    if type(limit) is not int or not 1 <= limit <= 1000 or order not in ("lower_mass", "down_kl"):
        raise ValueError("invalid review queue options")
    counts = dict(eligible=0, unscored=0, other_source=0, invalid=0)

    def rows(db):
        for task_id, digest, raw in db.execute("SELECT task_id, digest, result FROM assignments"):
            # Escaped non-UTF-8 rows are stored under a namespaced key; the
            # assignment identity inside the result is the escaped task_id.
            if isinstance(task_id, str) and task_id.startswith(ESCAPED_STORAGE_PREFIX):
                task_id = task_id[len(ESCAPED_STORAGE_PREFIX):]
            try:
                item = _row(task_id, digest, json_loads_bounded(raw), fixtures)
            except (ValueError, KeyError, AttributeError, TypeError, OverflowError, RecursionError):
                counts["invalid"] += 1
                continue
            if isinstance(item, str):
                counts[item] += 1
                continue
            if order == "down_kl" and item["down_kl"] is None:
                counts["unscored"] += 1
                continue
            counts["eligible"] += 1
            yield item

    def key(item):
        score = -item["lower_mass"] if order == "lower_mass" else item["down_kl"]
        return score, item["task_id"]

    state_path = Path(path)
    reject_symlink_loops_in_family(state_path)
    resolved_state = safe_resolve_path(state_path)
    reject_symlink_loops_in_family(resolved_state)
    with closing(sqlite3.connect(resolved_state.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        items = heapq.nsmallest(limit, rows(db), key=key)
    return dict(status="ok", version=routing.VERSION, simulation=fixtures, order=order,
                execution_authorized=False, counts=counts, items=items)
