"""Frozen, observation-only Finder ranking. No runner or model dependencies."""
import math
from collections import Counter
from itertools import groupby

VERSION = "mix/ppr-cited-s-0.5@1"
DECAY = 0.65
RESTART = 0.35
BUDGETS = (25, 50, 75, 90)
ORDERS = ("manifest", "history", "ppr")


def ppr(nodes, edges, changed):
    """Solve the restart equation by contraction on the sparse transition matrix."""
    seeds = set(nodes) & set(changed)
    if not seeds:
        return dict.fromkeys(nodes, 0.0)
    index = {p: i for i, p in enumerate(nodes)}
    neighbors = [[] for _ in nodes]
    for (a, b), weight in sorted(edges.items()):
        i, j = index[a], index[b]
        if i == j or not math.isfinite(weight) or weight <= 0:
            raise ValueError("invalid_graph")
        neighbors[i].append((j, weight))
        neighbors[j].append((i, weight))
    incoming = [[] for _ in nodes]
    for i, links in enumerate(neighbors):
        if not links:
            links.append((i, 1.0))
        degree = math.fsum(w for _, w in links)
        for j, w in links:
            incoming[j].append((i, w / degree))
    seed = [float(p in seeds) / len(seeds) for p in nodes]
    v = seed
    for _ in range(128):
        new = [
            RESTART * s + (1 - RESTART) * math.fsum(v[i] * w for i, w in row)
            for s, row in zip(seed, incoming, strict=True)
        ]
        if math.fsum(abs(x - y) for x, y in zip(v, new, strict=True)) <= 1e-15:
            return dict(zip(nodes, new, strict=True))
        v = new
    raise ValueError("ppr_did_not_converge")


def _normalize(signal, remaining):
    mean = math.fsum(signal[p] for p in remaining) / len(remaining) if remaining else 0.0
    return {p: value / mean if mean else 0.0 for p, value in signal.items()}


def ranking_value(value):
    """Keep solver roundoff below the 1e-11 comparison tolerance out of path ties."""
    return float(format(value, ".12g"))


def score(files, citations, walk):
    """`files` contains only cumulative paths. Reverts are mandatory extras."""
    remaining = [p for p, f in files.items() if not f["mandatory"]]
    history = {p: citations.get(p, 0.0) for p in files}
    h = _normalize(history, remaining)
    z = _normalize(walk, remaining)
    scores = {}
    for p, f in files.items():
        cost = f["patch_tokens"]
        if type(cost) is not int or cost <= 0:
            raise ValueError("invalid_patch_cost")
        weight = {"code": 1.0, "test": 0.45}.get(f["kind"], 0.25)
        scale = weight / math.sqrt(cost / 1000)
        # The published "mix/none-cited" control uses a constant field of one.
        scores[p] = {
            "weight": weight, "history": history[p], "history_norm": h[p],
            "ppr": walk[p], "ppr_norm": z[p], "score": ranking_value(scale * (1 + z[p] + h[p])),
            "history_score": scale * (2 + h[p]), "rank": None,
        }
    for rank, path in enumerate(sorted(remaining, key=lambda p: (-scores[p]["score"], p)), 1):
        scores[path]["rank"] = rank
    return scores


def ordering(files, scores, policy):
    remaining = [p for p, f in files.items() if not f["mandatory"]]
    if policy == "manifest":
        return {p: -i for i, p in enumerate(remaining)}
    key = {"history": "history_score", "ppr": "score"}[policy]
    return {p: scores[p][key] for p in sorted(remaining, key=lambda p: (-scores[p][key], p))}


def select(files, order, budget):
    """Fit whole files in priority order, continuing past ones that do not fit."""
    selected = {p for p, f in files.items() if f["mandatory"]}
    left = sum(files[p]["patch_tokens"] for p in order) * budget // 100
    for p in order:
        cost = files[p]["patch_tokens"]
        if cost <= left:
            selected.add(p)
            left -= cost
    return selected


def evaluate(files, scores, targets, extra=0):
    """Compare counterfactual orders after adjudication; never infer inspection.

    Targets are (severity, anchor, set of cited cumulative paths), deduplicated
    within the one accepted synthesis. AUC uses the mean midpoint for tied scores.
    """
    counts = Counter(p for _, p, _ in targets)
    costs = {p: f["patch_tokens"] for p, f in files.items()}
    result = {}
    for policy in ORDERS:
        order = ordering(files, scores, policy)
        residual = sum(costs[p] for p in order)
        used = 0
        area = 0.0
        for _, group in groupby(order, key=order.get):
            paths = list(group)
            mass = sum(costs[p] for p in paths)
            area += sum(counts[p] for p in paths) * (1 - (used + mass / 2) / residual)
            used += mass
        n = sum(counts[p] for p in order)
        budgets = {}
        for budget in BUDGETS:
            selected = select(files, order, budget)
            budgets[budget] = {
                "patch_tokens": extra + sum(costs[p] for p in selected),
                "anchors": sum(counts[p] for p in selected),
                "blockers": sum(s == "BLOCKER" and p in selected for s, p, _ in targets),
                "multi": sum(len(cited) > 1 and cited <= selected for _, _, cited in targets),
                "all_cited": sum(cited <= selected for _, _, cited in targets),
            }
        result[policy] = {"residual_anchors": n, "residual_auc": area / n if n else None, "budgets": budgets}
    return {
        "anchors": len(targets), "blockers": sum(s == "BLOCKER" for s, _, _ in targets),
        "multi": sum(len(cited) > 1 for _, _, cited in targets),
        "full_patch_tokens": extra + sum(costs.values()), "orders": result,
    }
