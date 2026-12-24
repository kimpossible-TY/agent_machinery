"""Task-local search proxies. No estimated reader probabilities, utilities or latencies."""
from __future__ import annotations

from collections import Counter
from math import comb, fsum, isfinite, log2, sqrt, ulp
from statistics import median

from ..numeric import dot, spectrum

# A numerical comparison tolerance. This is not a perceptual threshold.
PT_EPS = 1e-6


def distribution(values):
    data = list(values)
    seen = [v for v in data if v is not None]
    return {"observed": len(seen), "missing": len(data)-len(seen),
            "min": min(seen, default=None), "max": max(seen, default=None),
            "median": median(seen) if seen else None, "mean": fsum(seen)/len(seen) if seen else None}


def partition_bits(categories):
    """I(X; category(X)) over all sites at uniform X. Unknown categories are missing."""
    if not categories or any(item is None for item in categories):
        return None
    n = len(categories)
    return log2(n) - fsum(k*log2(k) for k in Counter(categories).values())/n


def cue_metrics(pool, origins, targets, hits, faint=()):
    """An incomplete cue provides no certified exclusion. Faint rivals stay in the pool."""
    choices, start, end = set(pool), set(origins), set(targets)
    solid, weak = set(hits), set(faint)
    if (not end or not end <= choices or start & choices or solid & weak
            or (solid | weak) - (choices | start)
            or any(len(set(group)) != len(group) for group in (pool, origins, targets, hits, faint))):
        raise ValueError("Check disjoint origins, distinct candidates, required targets and ink sites")
    missing = (start | end) - solid
    rivals = choices - end
    extra = rivals & solid
    retained = choices if missing else end | extra | (rivals & weak)
    n, m, k = len(choices), len(retained), len(end)
    local = log2(n/m)
    # A uniform target k-subset is a different question from a single site.
    set_gain = log2(comb(n, k)) - log2(comb(m, k))
    return {
        "candidates": n, "target_count": k, "complete": not missing,
        "missing_origins": sorted(start - solid), "missing_targets": sorted(end - solid),
        "extra_targets": sorted(extra), "faint": sorted(weak),
        "missed": len(missing), "extra": len(extra), "remaining": m,
        "same_ink_competitors": len(extra), "remaining_competitors": m-k,
        "retained": sorted(retained), "uniform_prior_bits": log2(n),
        "uniform_remaining_bits": log2(m), "local_reduction_bits": local,
        "max_local_reduction_bits": log2(n/k), "subset_reduction_bits": set_gain,
        "binary_partition_bits": partition_bits([None if p in weak else p in solid for p in pool]),
    }


def design(rows, names):
    """Centered, unit-column-norm SVD. Inputs are measured variables, not responses."""
    if not names or len(set(names)) != len(names):
        raise ValueError("Choose distinct design columns")
    matrix = []
    missing = Counter()
    for row in rows:
        values = [row[k] for k in names]
        for key, value in zip(names, values, strict=True):
            if value is None:
                missing[key] += 1
            elif type(value) not in (int, float) or not isfinite(value):
                raise ValueError("Design values must be finite numbers or null")
        if None not in values:
            matrix.append(values)
    result = {"names": list(names), "rows": len(matrix), "omitted": len(rows)-len(matrix),
              "missing_by_column": dict(missing), "scaling": "center_then_unit_l2",
              "columns": len(names), "rank": None, "nullity": None, "condition_number": None,
              "constant_tolerance_pt": PT_EPS}
    if not matrix:
        return {**result, "status": "no_complete_cases"}
    columns, constant = [], []
    for name, values in zip(names, zip(*matrix), strict=True):
        mean = fsum(values)/len(values)
        length = sqrt(fsum((x-mean)**2 for x in values))
        # Centering and normalizing rounding noise can create a fictitious dimension.
        tol = max(PT_EPS if name.endswith("_pt") else 0, 32*ulp(max(map(abs, values))))
        if max(values)-min(values) <= tol or not length:
            columns.append([0.0]*len(values))
            constant.append(name)
        else:
            columns.append([(x-mean)/length for x in values])
    report = spectrum(list(zip(*columns)), names, include_null_space=True)
    report.pop("local_binary_logit_information_eigenvalues_at_zero")
    high = []
    for j, b in enumerate(columns):
        for i, a in enumerate(columns[:j]):
            r = dot(a, b)
            if abs(r) >= 0.9:
                high.append({"a": names[i], "b": names[j], "r": max(-1.0, min(1.0, r))})
    return {**result, **report, "status": "descriptive", "constant": constant,
            "absolute_correlations_ge_0_9": high}


def support(rows, names, unit):
    """Block deletion on complete cases. Expose designs propped up by a single display or topic."""
    complete = [r for r in rows if all(r[k] is not None for k in names)]
    counts = Counter(row[unit] for row in complete)
    baseline = design(complete, names)
    weaker, ranks, conditions = Counter(), [], []
    for group in counts:
        rest = [r for r in complete if r[unit] != group]
        audit = design(rest, names)
        if rest:
            ranks.append(audit["rank"])
            if audit["condition_number"] is not None:
                conditions.append(audit["condition_number"])
            if audit["rank"] < baseline["rank"]:
                weaker.update(set(audit["constant"]) - set(baseline["constant"]))
    return {"unit": unit, "groups": len(counts), "complete_rows": len(complete),
            "largest_block": max(counts.values(), default=None),
            "base_rank": baseline["rank"], "min_rank_after_deletion": min(ranks, default=None),
            "lost_rank": sum(rank < baseline["rank"] for rank in ranks),
            "no_data_after_deletion": len(counts)-len(ranks),
            "new_constants": dict(sorted(weaker.items())),
            "max_full_rank_condition": max(conditions, default=None)}


def blocked_design(rows, names, units):
    return {**design(rows, names),
            "block_deletion": {unit: support(rows, names, unit) for unit in units}}
