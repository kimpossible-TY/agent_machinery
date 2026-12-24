"""Strict, independently supervised bottleneck. The ranker accepts only named binary concepts."""
from __future__ import annotations

from collections import Counter, defaultdict
from math import fsum, isfinite, sqrt

import numpy as np

from ..corpus.verify import require
from ..numeric import spectrum
from .evidence import AXES

WEIGHTS = ("sqrt", "question", "display", "topic")
PRIORS = (0.5, 1.0, 2.0)


def weights(cases, mode="sqrt"):
    """One task at a time, with normalized mass and equal question weights inside a display."""
    require(mode in WEIGHTS and bool(cases), "Unknown weighting or empty data")
    sizes = Counter((c.origin.topic, c.origin.equation) for c in cases)
    counts = Counter(topic for topic, _ in sizes)
    if mode == "question":
        return [1/len(cases)]*len(cases)
    power = {"display": 1.0, "topic": 0.0, "sqrt": 0.5}[mode]
    scale = fsum(n**power for n in counts.values())
    return [counts[c.origin.topic]**(power-1)/scale/sizes[c.origin.topic, c.origin.equation] for c in cases]


def concentration(cases):
    result = {}
    for mode in WEIGHTS:
        w = weights(cases, mode)
        topics, displays = Counter(), Counter()
        for c, value in zip(cases, w, strict=True):
            topics[c.origin.topic] += value
            displays[c.origin.equation] += value
        result[mode] = {"topic_mass": dict(topics), "largest_display": max(displays.values()),
                        "effective_topics": 1/fsum(x*x for x in topics.values()),
                        "effective_displays": 1/fsum(x*x for x in displays.values()),
                        "effective_questions": 1/fsum(x*x for x in w)}
    return result


def _validate(labels):
    require(len(labels) >= 2 and all(len(r) == len(AXES) and
            all(v is None or type(v) is int and v in (0, 1) for v in r) for r in labels),
            "Only binary concepts and explicit unknowns can reach the bottleneck")


def contrasts(labels):
    """Remove common offsets. An incomplete column contributes no advantage to any candidate."""
    _validate(labels)
    a = np.array(labels, dtype=float)
    a[:, np.isnan(a).any(axis=0)] = 0.
    return a-a.mean(axis=0)


def _spectrum(matrix, axes):
    if not axes:
        return {"names": [], "rank": 0, "nullity": 0, "condition_number": None,
                "singular_values": [], "null_space": []}
    a = matrix[:, [AXES.index(k) for k in axes]]
    norms = np.linalg.norm(a, axis=0)
    a = a / np.where(norms > 0, norms, 1.)
    return {"names": list(axes), **spectrum(a.tolist(), axes, include_null_space=True)}


def design(cases):
    """Assess the weighted conditional-choice design. Never use the answer column here."""
    pieces, col = [], {}
    for c, w in zip(cases, weights(cases), strict=True):
        pieces.append(contrasts(c.labels)*sqrt(w/len(c.labels)))
    full = np.vstack(pieces)
    blocks = {}
    for attr in ("topic", "equation"):
        values = [getattr(c.origin, attr) for c in cases for _ in c.labels]
        blocks[attr] = {v: np.asarray([x != v for x in values]) for v in sorted(set(values))}
    for j, axis in enumerate(AXES):
        different = [c for c, x in zip(cases, pieces, strict=True) if (x[:, j] != 0).any()]
        col[axis] = {"observed_cells": sum(row[j] is not None for c in cases for row in c.labels),
                     "positive_cells": sum(row[j] == 1 for c in cases for row in c.labels),
                     "varying_questions": len(different),
                     "varying_displays": len({c.origin.equation for c in different}),
                     "varying_topics": len({c.origin.topic for c in different})}
    # Stable independence requires full rank even with any one training topic removed.
    # Every subset dropping one equation contains a corresponding topic-deleted subset.
    chosen = []
    for axis in AXES:
        trial = [*chosen, axis]
        if col[axis]["varying_topics"] < 2:
            reason = "constant_or_missing" if not col[axis]["varying_questions"] else "only_one_topic"
        elif any(_spectrum(full[keep], trial)["rank"] < len(trial) for keep in blocks["topic"].values()):
            reason = "unstable_or_dependent"
        else:
            reason = None
            chosen.append(axis)
        col[axis]["excluded_from_ranker"] = reason
    result = {"all": _spectrum(full, AXES), "active": _spectrum(full, chosen), "columns": col}
    for attr, masks in blocks.items():
        group = {}
        for name, mask in masks.items():
            a = _spectrum(full[mask], chosen)
            group[name] = {"raw_rank": _spectrum(full[mask], AXES)["rank"],
                           "active_rank": a["rank"], "condition_number": a["condition_number"]}
        result["drop_"+attr] = group
    return result


def resolution(groups, axes):
    """Actual contrast rank and collisions, without knowing any correct slots or refitting."""
    require(bool(groups) and set(axes) <= set(AXES), "Unknown axes or empty groups")
    indices = [AXES.index(k) for k in axes]
    matrices = [contrasts(group) for group in groups]
    distinct = [len({tuple(v) for v in x[:, indices]}) for x in matrices]
    return {"spectrum": _spectrum(np.vstack(matrices), axes),
            "questions": len(groups), "indistinguishable": distinct.count(1),
            "any_collision": sum(n < len(x) for n, x in zip(distinct, matrices, strict=True)),
            "varying_questions": {k: sum(bool((x[:, AXES.index(k)] != 0).any()) for x in matrices)
                                  for k in axes}}


def _softmax(x):
    shifted = x-np.max(x)
    p = np.exp(shifted)
    return p/p.sum()


def _choice_fit(matrices, targets, w, prior):
    """Strictly convex conditional logit MAP with an isotropic Gaussian prior."""
    n = matrices[0].shape[1]
    theta = np.zeros(n)
    if not n:
        return theta
    sizes = np.array([len(m) for m in matrices])
    starts = np.cumsum(np.r_[0, sizes[:-1]])
    x = np.vstack(matrices)
    y = starts+np.array(targets, dtype=int)
    w = np.asarray(w)
    precision = 1/prior**2

    def calc(t):
        z = x@t
        gap = z-np.repeat(np.maximum.reduceat(z, starts), sizes)
        den = np.add.reduceat(np.exp(gap), starts)
        loss = w @ (np.log(den)-gap[y]) + .5*precision*(t@t)
        return loss, np.exp(gap)/np.repeat(den, sizes)

    for _ in range(60):
        loss, p = calc(theta)
        mean = np.add.reduceat(x*p[:, None], starts, axis=0)
        gradient = w@(mean-x[y])+precision*theta
        if np.max(np.abs(gradient)) < 1.e-9:
            break
        centered = x-np.repeat(mean, sizes, axis=0)
        hessian = centered.T@(centered*(p*np.repeat(w, sizes))[:, None])+precision*np.eye(n)
        step = np.linalg.solve(hessian, gradient)
        alpha = 1.
        while alpha > 1.e-9 and calc(theta-alpha*step)[0] > loss+1.e-12:
            alpha /= 2.
        theta -= alpha*step
    require(np.isfinite(theta).all(), "Nonfinite choice model")
    return theta


def fit(cases, axes, mode="sqrt", prior=1.0):
    ids = [AXES.index(k) for k in axes]
    x = [contrasts(c.labels)[:, ids] for c in cases]
    # Keep the total precision budget constant across weighting arms.
    mass = len({c.origin.equation for c in cases})
    w = mass*np.array(weights(cases, mode))
    beta = _choice_fit(x, [c.record.answer[0] for c in cases], w, prior)
    return {"coefficients": dict(zip(axes, beta.tolist(), strict=True)), "prior_sd": prior, "mode": mode}


def predict(labels, ranker):
    """No embeddings, confidence scores, identifiers, positions or gold labels in this interface."""
    coeff = ranker["coefficients"]
    require(set(coeff) <= set(AXES) and all(type(v) in (int, float) and isfinite(v) for v in coeff.values()),
            "Invalid ranker")
    x = contrasts(labels)
    contributions = {axis: (x[:, AXES.index(axis)]*value).tolist() for axis, value in sorted(coeff.items())}
    logits = [fsum(column[i] for column in contributions.values()) for i in range(len(x))]
    return {"probabilities": _softmax(np.asarray(logits)).tolist(), "logits": logits,
            "contributions": contributions}


def change(labels, ranker, axis, replacements):
    """Replace a concept only. Multiple cells allow a coordinated per-column correction."""
    require(axis in AXES and replacements, "Choose one modelled concept and at least one candidate")
    j = AXES.index(axis)
    revised = [list(r) for r in labels]
    for i, value in replacements.items():
        require(type(i) is int and 0 <= i < len(labels) and type(value) is int and value in (0, 1),
                "Invalid candidate or correction value")
        revised[i][j] = value
    before, after = predict(labels, ranker), predict(revised, ranker)
    delta = [y-x for x, y in zip(before["probabilities"], after["probabilities"], strict=True)]
    require(all(before["contributions"][k] == after["contributions"][k]
                for k in ranker["coefficients"] if k != axis), "Intervention changed another concept")
    return {"axis": axis, "active": axis in ranker["coefficients"], "before": before,
            "after": after, "updated": revised, "probability_delta": delta}
