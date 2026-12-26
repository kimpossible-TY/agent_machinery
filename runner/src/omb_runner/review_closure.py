"""Compare observed causes. No runner actions, approval, budgets or model calls."""


def evaluate(previous, reported, verified):
    """Re-evaluate every prior cause, even a previously closed one, exactly once."""
    current = set(reported)
    prior = {}
    for cause in sorted(previous):
        if cause in current:
            prior[cause] = "still_open"  # A current finding outranks contradictory evidence.
        elif cause in verified:
            prior[cause] = "closed"
        else:
            prior[cause] = "unclear"
    return {
        "prior": prior,
        "new": sorted(current - previous.keys()),
        "reopened": sorted(c for c in current if previous.get(c) == "closed"),
        "unresolved": sorted(current | {c for c in prior if prior[c] != "closed"}),
    }


def states(comparison):
    return comparison["prior"] | dict.fromkeys(comparison["new"], "still_open")


def progress(previous, comparison, *, eligible):
    """Count comparable candidate changes, never repeated saves or incomplete rounds."""
    streak = 0
    if eligible and previous and previous["sample"]:
        before = previous["comparison"]["unresolved"]
        if before and len(comparison["unresolved"]) >= len(before):
            streak = previous["nondecreasing"] + 1
    return {"nondecreasing": streak, "stall_reason": "unresolved_not_decreasing" if streak >= 2 else None}
