"""Pure selection rules. Edit here in model-selector; run tools/sync_selection_policy.py."""

PROFILE_FIELDS = ("id", "executor", "model", "effort", "environment", "quota_group")
DEFAULT_MATH_PROFILE_ORDER = (
    "codex-sol", "agy-neon-high", "opencode-neon-high", "agy-hydrogen-high", "opencode-deepseek",
)
MATH_TOOLS = ("repository", "shell")


def candidate(profile):
    return {key: profile[key] for key in PROFILE_FIELDS}


def eligible_profile(profile, *, environment=None, tools=(), blocked=(), disabled=()):
    """Use only resolved availability. A missing or provisional state cannot grant execution."""
    if not isinstance(profile, dict) or profile.get("availability") != "available":
        return False
    if not all(isinstance(profile.get(k), str) and profile[k].strip() and "\x00" not in profile[k] for k in PROFILE_FIELDS):
        return False
    if (environment and profile["environment"] != environment
            or profile["id"] in disabled or profile["quota_group"] in blocked
            or type(profile.get("fallback_only", False)) is not bool):
        return False
    supplied = profile.get("tools", [])
    return (isinstance(supplied, list) and all(isinstance(t, str) and t.strip() and "\x00" not in t for t in supplied)
            and set(tools).issubset(supplied))


def preference_key(profile, preference):
    cap = profile.get("capability_tier", 0)
    priority = profile.get("priority", 0)
    latency = profile.get("latency_rank", 0)
    usage = profile.get("usage_rank", 0)
    if any(type(n) is not int or n < 0 for n in (cap, priority, latency, usage)):
        raise ValueError("invalid profile ranking")
    if preference == "quality":
        return (-cap, priority, latency, profile["id"])
    if preference == "economy":
        return (usage, priority, latency, profile["id"])
    return (usage + latency, priority, profile["id"])


def _preference_rank(order_source):
    """First occurrence wins; unlisted ids rank after ``len(order_source)``."""
    rank = {}
    for index, pid in enumerate(order_source):
        rank.setdefault(pid, index)
    return rank, len(order_source)


def _validated_preference_list(value, name):
    if (not isinstance(value, list)
            or any(not isinstance(pid, str) or not pid.strip() or "\x00" in pid for pid in value)):
        raise ValueError(f"invalid {name}")
    return value


def sort_candidates(candidates, task, catalog, *, review_only=False):
    """Preserve the generic review queue's soft Tier 2 preference after explicit intent."""
    if not isinstance(task, dict):
        raise ValueError("task must be an object")
    if not isinstance(catalog, dict):
        raise ValueError("catalog must be an object")
    raw_intent = task.get("routing_intent")
    # Malformed intents (unhashable, non-string, falsy "") must fail
    # closed, not crash on ``intent in preferences`` or silently fall
    # back to review/default ordering.
    if raw_intent is not None and not (isinstance(raw_intent, str) and raw_intent.strip()
                                       and "\x00" not in raw_intent):
        raise ValueError("invalid routing_intent")
    intent = raw_intent or ("review" if review_only else None)
    preferences = catalog.get("routing_preferences")
    if preferences is None:
        preferred = []
    elif not isinstance(preferences, dict):
        raise ValueError("routing_preferences must be a mapping")
    elif intent and intent in preferences:
        preferred = _validated_preference_list(preferences[intent], "routing_preferences")
    else:
        preferred = []
    rank, unlisted_rank = _preference_rank(preferred)
    candidates.sort(key=lambda p: (
        p.get("fallback_only", False),
        rank.get(p["id"], unlisted_rank),
        review_only and p.get("capability_tier", 0) < 2,
        preference_key(p, task.get("preference", "balanced")),
    ))


def pinned_pool(profiles, pin):
    """An unavailable pin cannot silently select a substitute or lower the capability floor."""
    chosen = next((p for p in profiles if p["id"] == pin), None)
    if chosen is None:
        return []
    return [chosen, *(p for p in profiles if p["id"] != pin and not p.get("fallback_only")
                      and p["capability_tier"] >= chosen["capability_tier"])]


def local_pool(catalog, *, tools, blocked=(), disabled=()):
    profiles = catalog.get("profiles") if isinstance(catalog, dict) else None
    if not isinstance(profiles, list):
        raise ValueError("invalid profiles")
    seen = set()
    pool = []
    for profile in profiles:
        pid = profile.get("id") if isinstance(profile, dict) else None
        if not isinstance(pid, str) or not pid.strip() or "\x00" in pid or pid in seen:
            raise ValueError("invalid or duplicate profile id")
        seen.add(pid)
        if eligible_profile(profile, environment="local", tools=tools, blocked=blocked, disabled=disabled):
            pool.append(profile)
    return pool


def review_candidates(catalog, task, blocked, disabled):
    pool = local_pool(catalog, tools=task.get("required_tools", ()), blocked=blocked, disabled=disabled)
    sort_candidates(pool, task, catalog, review_only=True)
    return [candidate(p) for p in pool]


def math_candidates(catalog, pin, blocked, disabled):
    if not isinstance(catalog, dict):
        raise ValueError("catalog must be an object")
    if type(catalog.get("require_verified_math_profiles", False)) is not bool:
        raise ValueError("require_verified_math_profiles must be a boolean")
    pool = local_pool(catalog, tools=MATH_TOOLS, blocked=blocked, disabled=disabled)
    # Same single-owner rule as model_selector.core.eligible: when the
    # catalog requires verified math profiles, only profiles stamped by
    # a validated readiness snapshot (verified_by + verified_at) qualify.
    if catalog.get("require_verified_math_profiles", False):
        pool = [p for p in pool if p.get("verified_availability") is True]
    if pin:
        if any(type(p.get("capability_tier")) is not int or p["capability_tier"] < 0 for p in pool):
            raise ValueError("pin requires capability tiers")
        pool = pinned_pool(pool, pin)
    prefs = catalog.get("routing_preferences")
    if prefs is None:
        order_source = DEFAULT_MATH_PROFILE_ORDER
    elif not isinstance(prefs, dict):
        raise ValueError("routing_preferences must be a mapping")
    elif "math" not in prefs or prefs["math"] == []:
        order_source = DEFAULT_MATH_PROFILE_ORDER
    else:
        # Present but malformed preferences fail closed (like validate_catalog);
        # only an omitted or empty math list falls back to the default order.
        order_source = _validated_preference_list(prefs["math"], "routing_preferences.math")
    order, unlisted_rank = _preference_rank(order_source)
    pool.sort(key=lambda p: (p["id"] != pin, p.get("fallback_only", False), order.get(p["id"], unlisted_rank)))
    return [candidate(p) for p in pool]


def next_candidate(ctx, eligible_ids=None):
    """Walk a previously selected chain without reintroducing disabled or cooling profiles."""
    candidates = ctx.get("candidates") or []
    blocked = set(ctx.get("blocked_quota_groups") or ())
    disabled = set(ctx.get("disabled_profiles") or ())
    for index in range(int(ctx.get("active_candidate_idx") or 0), len(candidates)):
        item = candidates[index]
        if eligible_ids is not None and item["id"] not in eligible_ids:
            continue
        if item["quota_group"] not in blocked and item["id"] not in disabled:
            return index, item
    return None, None
