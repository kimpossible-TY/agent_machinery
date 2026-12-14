"""Finite loss and expected sample information. No action dispatch."""
from math import fsum

from .statistics import cvar, number


def evaluate(events, *, alpha, aversion):
    """Mixture of expected loss and upper-tail conditional value at risk."""
    number(aversion, 0, 1)
    events = list(events)
    tail = cvar(events, alpha)
    avg = fsum(v * p for v, p in events)
    return dict(mean=avg, cvar=tail, risk=(1 - aversion) * avg + aversion * tail)


def value(prior, losses, likelihood, *, success, cost, alpha, aversion):
    """Net value of an observation, with a separate uninformative failure.

    Rows of losses index available actions, rows of likelihood index latent
    states. Optimize contingent actions with a single VaR threshold across
    signals. Averaging posterior CVaRs would change the risk measure.
    """
    number(success, 0, 1)
    number(cost)
    if (not prior or not losses or len(prior) != len(likelihood) or not likelihood[0]
            or any(len(row) != len(prior) for row in losses)):
        raise ValueError("incompatible experiment")
    for row in likelihood:
        if len(row) != len(likelihood[0]) or abs(fsum(number(v, 0, 1) for v in row) - 1) > 1e-10:
            raise ValueError("invalid likelihood")
    initial = min(evaluate(zip(row, prior), alpha=alpha, aversion=aversion)["risk"] for row in losses)
    signals = [tuple(p * v * success for p, v in zip(prior, column)) for column in zip(*likelihood)]
    signals.append(tuple(p * (1 - success) for p in prior))

    def risk(eta):
        adjusted = [[(1 - aversion) * x + aversion * max(x - eta, 0) / (1 - alpha) for x in row]
                    for row in losses]
        return aversion * eta + fsum(
            min(fsum(x * p for x, p in zip(row, signal)) for row in adjusted) for signal in signals)

    thresholds = {x for row in losses for x in row} if aversion else {0.}
    return initial - min(map(risk, thresholds)) - cost
