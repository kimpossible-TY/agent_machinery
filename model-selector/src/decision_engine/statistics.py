"""Distribution calculus for finite decisions. No domain defaults or transport."""
import math
from math import fsum


def number(x, lower=0, upper=math.inf):
    if type(x) not in (float, int) or not math.isfinite(x) or not lower <= x <= upper:
        raise ValueError("expected a finite number in range")
    return x


def tilt(p, h):
    # Shift by the dominant *supported* endpoint before multiplying, including for huge h.
    number(h, -math.inf)
    p = tuple(number(x, 0, 1) for x in p)
    if not p or abs(fsum(p)-1) > 1e-9:
        raise ValueError("invalid distribution")
    end = (max if h >= 0 else min)(i for i, x in enumerate(p) if x)
    logs = [math.log(x) + (i-end)*h if x else -math.inf for i, x in enumerate(p)]
    peak = max(logs)
    weights = [math.exp(x-peak) for x in logs]
    z = math.fsum(weights)
    return tuple(w/z for w in weights)


def relative_entropy(q, p):
    # Sum nonnegative pointwise divergences so near-boundary distances stay accurate.
    q, p = tuple(q), tuple(p)
    if not p or len(q) != len(p):
        raise ValueError("support mismatch")
    for values in (q, p):
        if abs(fsum(number(v, 0, 1) for v in values)-1) > 1e-9:
            raise ValueError("invalid distribution")
    def term(x, y):
        if not x:
            return y
        if not y:
            return math.inf
        d = (x-y)/y
        if abs(d) < 1e-5:
            return y*d*d*(.5-d/6+d*d/12)
        return x*(math.log(x)-math.log(y))-x+y
    return max(0., math.fsum(term(x, y) for x, y in zip(q, p)))


def cvar(events, alpha):
    """Upper-tail conditional mean, splitting the atom at VaR."""
    number(alpha, 0, 1)
    events = [(number(value), number(prob, 0, 1)) for value, prob in events]
    if alpha == 1 or abs(fsum(p for _, p in events)-1) > 1e-10:
        raise ValueError("invalid tail measure")
    remaining, total = 1-alpha, 0.
    for value, prob in sorted(events, reverse=True):
        take = min(prob, remaining)
        total += value*take
        remaining -= take
        if remaining <= 0:
            break
    return total/(1-alpha)
