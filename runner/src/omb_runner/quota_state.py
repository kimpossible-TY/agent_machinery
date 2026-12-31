"""Single-owner quota/cooldown handoff helpers for runner context state."""


def merge_quota_resets(ctx: dict, resets, *, now: int | None = None) -> None:
    """Keep existing future deadlines and union newly reported ones.

    An empty or partial recheck response must never erase a runtime deadline
    the runner already knows about.
    """
    current = ctx.get("quota_resets")
    values = list(current) if isinstance(current, list) else []
    if isinstance(resets, (list, tuple, set)):
        values.extend(resets)
    merged: list[int] = []
    for value in values:
        if type(value) is not int or value <= 0:
            continue
        if now is not None and value <= now:
            continue
        if value not in merged:
            merged.append(value)
    ctx["quota_resets"] = sorted(merged)


def record_runtime_cooldown(ctx: dict, quota_group, until, *, now: int | None = None) -> None:
    """Record a runtime quota-group cooldown not yet persisted in readiness."""
    if isinstance(quota_group, str) and quota_group and type(until) is int and until > 0:
        cooldowns = ctx.get("runtime_cooldowns")
        cooldowns = dict(cooldowns) if isinstance(cooldowns, dict) else {}
        previous = cooldowns.get(quota_group)
        cooldowns[quota_group] = max(previous, until) if type(previous) is int else until
        ctx["runtime_cooldowns"] = cooldowns
    merge_quota_resets(ctx, [until], now=now)


def active_runtime_cooldowns(ctx: dict, now: int) -> dict[str, int]:
    cooldowns = ctx.get("runtime_cooldowns")
    if not isinstance(cooldowns, dict):
        return {}
    return {
        group: until for group, until in cooldowns.items()
        if isinstance(group, str) and group and type(until) is int and until > now
    }


def adopt_reported_cooldowns(ctx: dict, rows, *, now: int | None = None) -> None:
    """Merge per-candidate cooldown rows (``[{until: ...}]``) into wait state."""
    if not isinstance(rows, list):
        return
    untils = []
    for row in rows:
        if isinstance(row, dict) and type(row.get("until")) is int:
            untils.append(row["until"])
    merge_quota_resets(ctx, untils, now=now)
