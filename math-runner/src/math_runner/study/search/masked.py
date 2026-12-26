"""A fixed, position-free check on the v0.10 masked tasks. Never fit or score the test chapter."""
from __future__ import annotations

from collections import Counter, defaultdict
from fractions import Fraction
from math import fsum, log2

from .metrics import distribution


def overlap_scores(item):
    """Multiset Dice, exact rationals for ties. The only input is the masked token record."""
    if set(item) != {"query", "options"} or len(item["options"]) < 2:
        raise ValueError("Only use masked words and candidate lists")
    query = Counter(item["query"])
    if not query or not all(item["options"]):
        raise ValueError("Empty masked text")
    return [Fraction(2*sum((query & Counter(terms)).values()), len(item["query"])+len(terms))
            for terms in item["options"]]


def evaluate(scores, slot):
    if type(slot) is not int or not 0 <= slot < len(scores):
        raise ValueError("Invalid target index")
    # Expected credit under a uniform ordering of the tied candidates.
    greater = sum(s > scores[slot] for s in scores)
    tied = scores.count(scores[slot])
    return {"top1": 0.0 if greater else 1/tied,
            "mrr": fsum(1/(greater+j) for j in range(1, tied+1))/tied,
            "top_tied": scores.count(max(scores)) > 1}


def _means(by_display):
    def average(rows, key):
        return fsum(r[key] for r in rows)/len(rows)
    return {k: fsum(average(rows, k) for rows in by_display.values())/len(by_display)
            for k in ("top1", "mrr", "top_tied")} if by_display else None


def assess(items, keys=None):
    counts = [len(x["options"]) for x in items]
    result = {"examples": len(items), "candidate_counts": {str(k): v for k, v in sorted(Counter(counts).items())},
              "uniform_prior_bits": distribution(log2(n) for n in counts), "scored": keys is not None}
    if keys is None:
        return result, []
    predictions = [overlap_scores(x) for x in items]
    details, dice, chance = [], defaultdict(list), defaultdict(list)
    for scores, y in zip(predictions, keys, strict=True):
        eq, target = y["equation"], y["target_slot"]
        ranked = evaluate(scores, target)
        dice[eq].append(ranked)
        chance[eq].append(evaluate([0]*len(scores), target))
        details.append({"equation": eq, "annotation": y["annotation"], **ranked,
                        "masked_dice": [float(s) for s in scores]})
    return {**result, "displays": len(dice), "weight": "equal_per_display",
            "multiset_dice": _means(dice), "uniform_random": _means(chance)}, details
