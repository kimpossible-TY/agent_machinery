"""A conservative two-axis ordinal decision and counterfactual review signals.

The decision uses the reported scores and the original masses. Geometry uses
normalized probabilities and asks what happens if the scores are re-estimated.
Only a fixed floor survives that counterfactual. No inputs are retained.
"""
from dataclasses import dataclass
import math

from .statistics import number, relative_entropy, tilt


@dataclass(frozen=True)
class Axis:
    probabilities: tuple[float, ...]
    reported: float
    floor: int


def _mean(p):
    return math.fsum(i * v for i, v in enumerate(p))


def _root(p, target, *, tail=False):
    """Signed h with E_h[k]=target or p_h(last)=target on interior support."""
    def residual(q):
        if tail:
            return q[-1] - target
        return math.fsum((i - target) * v for i, v in enumerate(q))

    if residual(p) == 0:
        return 0.
    # Shifted log weights and bounded bisection also handle subnormal masses.
    lo, hi = -1024., 1024.
    for _ in range(70):
        mid = (lo + hi) / 2
        if residual(tilt(p, mid)) < 0:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def _project(p, target):
    """KL projection onto an attainable mean. Endpoints need infinite field."""
    support = [i for i, v in enumerate(p) if v]
    if not support[0] <= target <= support[-1]:
        raise ValueError("unattainable mean")
    if target in (support[0], support[-1]):
        return tuple(float(i == target) for i in range(len(p))), None
    h = _root(p, target)
    return tilt(p, h), h


def _tail_fit(p, tail):
    rest = math.fsum(p[:-1])
    return (*(v / rest * (1 - tail) for v in p[:-1]), tail)


def _up(p, tier, tail):
    # Either mean > tier or upper-tail mass >= tail is sufficient.
    if tier == len(p) - 1:
        return None, None
    costs, fields = [], []
    if any(p[tier + 1:]):
        # A positive upper mass smaller than one ulp can leave the rounded
        # mean at its supported minimum. The open mean boundary then has
        # zero infimum, even though projecting onto the endpoint needs -∞.
        if _mean(p) == tier or not any(p[:tier]):
            return 0., 0.
        q, h = _project(p, tier)
        costs.append(relative_entropy(q, p))
        fields.append(h)
    if p[-1]:
        costs.append(relative_entropy(_tail_fit(p, tail), p))
        fields.append(_root(p, tail, tail=True))
    return min(costs, default=None), min(fields, default=None)


def _down(p, tier, tail):
    """Infimum on the intersection of mean <= tier-1 and tail < threshold."""
    limit = tier - 1
    if not any(p[:limit + 1]):
        return None, None
    # Along the one-parameter tilt, both inequalities must hold. The
    # unconstrained KL projection can follow a different path.
    fields = []
    if _mean(p) > limit:
        fit, h = _project(p, limit)
        fields.append(h)
    else:
        fit = p
    if p[-1] >= tail:
        fields.append(_root(p, tail, tail=True))
    if fit[-1] > tail:
        fit = _tail_fit(p, tail)
        if _mean(fit) > limit:
            # Both constraints bind. Project the conditional non-tail law.
            rest = math.fsum(p[:-1])
            target = (limit - (len(p) - 1) * tail) / (1 - tail)
            conditional, _ = _project(tuple(v / rest for v in p[:-1]), target)
            fit = (*(v * (1 - tail) for v in conditional), tail)
    # Even if a point mass is reachable at finite KL, a finite tilt cannot
    # remove the last positive mass above a support endpoint.
    h = min(fields) if any(p[:limit]) and fields and None not in fields else None
    return relative_entropy(fit, p), h


def _axis(axis, tail, tolerance, step):
    raw = tuple(number(v, 0, 1) for v in axis.probabilities)
    last = len(raw) - 1
    if last < 2 or type(axis.floor) is not int or not 1 <= axis.floor <= last:
        raise ValueError("invalid ordinal scale or fixed floor")
    mass = math.fsum(raw)
    if not mass or abs(mass - 1) > tolerance:
        raise ValueError("invalid probability mass")
    reported = number(axis.reported, 0, last)
    # Keep the original summation order, even for tolerated rounding drift.
    expected = sum(i * v for i, v in enumerate(raw))
    tier = max(axis.floor, math.ceil(max(reported, expected)), last if raw[-1] >= tail else 1)
    p = tuple(v / mass for v in raw)
    mean = _mean(p)
    free = max(axis.floor, math.ceil(mean), last if p[-1] >= tail else 1)
    variance = math.fsum(v * (i - mean) ** 2 for i, v in enumerate(p))
    stats = dict(tier=tier, distribution_tier=free, fixed_floor=axis.floor,
                 mean=mean, susceptibility=variance, linear_mean=mean + step * variance,
                 tilted_mean=_mean(tilt(p, step)))
    return p, stats


def decide(left: Axis, right: Axis, *, tail: float, tolerance: float, step: float):
    """Max of two ordinal requirements, with nonbinding review diagnostics."""
    if len(left.probabilities) != len(right.probabilities) or not 0 < number(tail) < 1:
        raise ValueError("incompatible scale or tail")
    number(tolerance, 0, 1)
    number(step, -1, 1)
    pairs = [_axis(axis, tail, tolerance, step) for axis in (left, right)]
    tier = max(a["tier"] for _, a in pairs)
    floor = max(left.floor, right.floor)
    same = tier == max(a["distribution_tier"] for _, a in pairs)
    down_kl = down_field = up_kl = up_field = None
    if same:
        # Either axis can raise the maximum. All binding axes must fall.
        up = [_up(p, tier, tail) for p, _ in pairs]
        up_kl = min((x for x, _ in up if x is not None), default=None)
        up_field = min((h for _, h in up if h is not None), default=None)
        if tier > floor:
            down = [_down(p, tier, tail) for p, a in pairs if a["distribution_tier"] == tier]
            if all(x is not None for x, _ in down):
                down_kl = math.fsum(x for x, _ in down)
            if all(h is not None for _, h in down):
                down_field = min(h for _, h in down)
    # The working product assumes independence. Bounds cover arbitrary
    # dependence. Neither estimate grants a lower grade.
    cdfs = [[min(1., math.fsum(p[:k])) for p, _ in pairs] for k in range(floor + 1, tier + 1)]
    a, b = cdfs[-1] if cdfs else (0., 0.)
    review = dict(lower_mass=a * b, mass_min=max(0., a + b - 1), mass_max=min(a, b),
                  excess_units=math.fsum(math.prod(pair) for pair in cdfs),
                  aligned=same, down_kl=down_kl, up_kl=up_kl,
                  down_field=down_field, up_field=up_field)
    return dict(tier=tier, axes=[a for _, a in pairs], step=step, review=review)
