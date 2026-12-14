"""Hypothetical Selector loss units. These experiments cannot clear a hold."""
from math import fsum

from decision_engine.information import evaluate, value

RISK = dict(alpha=.9, aversion=.08)


def belief(inputs, sufficient):
    """Latent state 0 requires a hold. States 1..3 are the required tier."""
    (left, _, a), (right, _, b) = inputs
    atoms = [[], [], []]
    for i, x in enumerate(left):
        for j, y in enumerate(right):
            atoms[max(i, j, a, b) - 1].append(x * y)
    masses = tuple(map(fsum, atoms))
    total = fsum(masses)
    return (1 - sufficient, *(sufficient * (v / total) for v in masses))


def losses(tier, rework):
    # Under-tier and must-hold violations include a rework event. Excess
    # tiers are linear. No actual cost or outcome is inferred from a label.
    return tuple(14. + rework if not truth or tier < truth else tier - truth for truth in range(4))


def assigned(inputs, sufficient, tier):
    prior = belief(inputs, sufficient)
    return dict(hypothetical=True, **evaluate(zip(losses(tier, 3.), prior), **RISK))


def experiments(accuracy):
    # Costs in hypothetical loss units. Paid observations include USD and
    # latency. Human evidence and clarification include effort and latency.
    rejudge = tuple(tuple(accuracy if i == j else (1 - accuracy) / 3 for j in range(4))
                    for i in range(4))
    return {
        "rejudge": (rejudge, .9, 300 * .00017 + .0003 * 500),
        "evidence": (((.5, .5), (.97, .03), (.85, .15), (.03, .97)), .85, .12 + .0003 * 800),
        "clarify": (((.995, .005), (.005, .995), (.005, .995), (.005, .995)), .85, .4 + .0003 * 1200),
    }


def information(inputs, sufficient, tiers):
    """Sensitivity screen on soft holds only. No model or user is contacted."""
    prior = belief(inputs, sufficient)
    votes = set()
    for rework in (1., 3., 5.):
        actions = [(0., 5., 5., 5.), *(losses(tier, rework) for tier in tiers)]
        for accuracy in (.60, .78, .90):
            values = {name: value(prior, actions, likelihood, cost=cost, success=success, **RISK)
                      for name, (likelihood, success, cost) in experiments(accuracy).items()}
            if rework == 3. and accuracy == .78:
                nominal = values
            best = max(values, key=values.get)
            votes.add(best if values[best] > 1e-12 else "retain_review")
    return dict(hypothetical=True, advisory_only=True, unanimous=len(votes) == 1,
                suggestion=next(iter(votes)) if len(votes) == 1 else "retain_review",
                net_value=nominal)
