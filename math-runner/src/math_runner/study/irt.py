"""Exploratory Rasch calibration of the six *model* probes, independently of readers."""
from __future__ import annotations

from collections import Counter, defaultdict
from itertools import combinations
from math import exp, fsum, log, sqrt
from statistics import mean

from .design import PROBES, design
from .numeric import dot, sigmoid, solve

M = len(PROBES)
ITEM_PENALTY = .25
DOCUMENT_PENALTY = .25


def documents(reports):
    rows = []
    levels = [z[0] for z in design()["points"]]
    for topic, report in enumerate(reports):
        answers = [[None]*M for _ in levels]
        for packet, results in zip(report["packets"], report["results"]):
            for key, label in packet["labels"].items():
                if "probe" in label:
                    answers[label["vertex"]][label["probe"]-1] = {
                        "yes": 1, "no": 0, "unclear": None,
                    }[results[key]["choice"]]
        for i, row in enumerate(answers):
            rows.append((topic, levels[i], report["passage_sha256"][i], row))
    return rows


def _informative(row):
    return 0 in row and 1 in row


def _patterns(rows):
    # Conditional on a document's total, the latent document location cancels.
    # Group by observed item set as well, so an abstention never counts as a no.
    observed = [0]*M
    groups = Counter()
    for row in rows:
        mask = tuple(i for i, x in enumerate(row) if x is not None)
        groups[mask, sum(row[i] for i in mask)] += 1
        for i in mask:
            observed[i] += row[i]
    return observed, [(count, list(combinations(mask, total)))
                      for (mask, total), count in groups.items()]


def _loss(b, data):
    observed, groups = data
    loss = dot(b, observed) + ITEM_PENALTY*dot(b, b)/2
    grad = [obs+ITEM_PENALTY*d for obs, d in zip(observed, b)]
    hessian = [[ITEM_PENALTY*int(i == j) for j in range(M)] for i in range(M)]
    for n, patterns in groups:
        log_weights = [-fsum(b[i] for i in pattern) for pattern in patterns]
        top = max(log_weights)
        weights = [exp(w-top) for w in log_weights]
        norm = fsum(weights)
        loss += n*(top+log(norm))
        marginal = [0.0]*M
        for w, pattern in zip(weights, patterns):
            p = w/norm
            for i in pattern:
                marginal[i] += p
                for j in pattern:
                    hessian[i][j] += n*p
        for i, pi in enumerate(marginal):
            grad[i] -= n*pi
            for j, pj in enumerate(marginal):
                hessian[i][j] -= n*pi*pj
    return loss, grad, hessian


def _fit(rows):
    data = _patterns(rows)
    b = [0.0]*M
    for step in range(60):
        old, g, h = _loss(b, data)
        if max(map(abs, g)) < 1e-8:
            # Ridge fixes the additive ambiguity; center again to remove roundoff.
            return [x-mean(b) for x in b], step, old
        update = solve(h, g)
        for k in range(24):
            trial = [x-d*2**(-k) for x,d in zip(b,update)]
            if _loss(trial, data)[0] <= old + 1e-12:
                b = trial
                break
        else:
            break
    raise ValueError("Rasch calibration did not converge")


def _location(row, b):
    valid = [(x, d) for x,d in zip(row,b) if x is not None]
    if not valid:
        return None, None
    # Posterior score is strictly decreasing. Fixed bracket follows from |score| <= M.
    lo, hi = -M/DOCUMENT_PENALTY, M/DOCUMENT_PENALTY
    for _ in range(55):
        t = (lo+hi)/2
        if fsum(x-sigmoid(t-d) for x,d in valid) > DOCUMENT_PENALTY*t:
            lo = t
        else:
            hi = t
    theta = (lo+hi)/2
    ps = [sigmoid(theta-d) for _,d in valid]
    return theta, 1/sqrt(DOCUMENT_PENALTY + fsum(p*(1-p) for p in ps))


def _correlation(pairs):
    if len(pairs) < 3:
        return None
    x, y = zip(*pairs)
    mx, my = mean(x), mean(y)
    u, v = [a-mx for a in x], [a-my for a in y]
    scale = sqrt(dot(u,u)*dot(v,v))
    return dot(u,v)/scale if scale > 1e-12 else None


def _item(docs, i):
    levels = [Counter() for _ in range(3)]
    rest = []
    for topic, level, sha, row in docs:
        x = row[i]
        if x is None:
            continue
        levels[level+1][x] += 1
        others = [v for k,v in enumerate(row) if k != i and v is not None]
        if others:
            rest.append((x, mean(others)))
    rates = [c[1]/c.total() if c else None for c in levels]
    return {
        "number": i+1, "question": PROBES[i], "n": sum(c.total() for c in levels),
        "by_symbolic_level": [{"yes": c[1], "observed": c.total(), "rate": p}
                              for c,p in zip(levels,rates)],
        "corrected_item_total_r": _correlation(rest),
        "extreme_levels_separate": {rates[0], rates[-1]} == {0, 1},
    }


def _connected(rows):
    # Every item must be connected through at least one informative response pattern.
    seen = {0}
    for _ in range(M):
        for row in rows:
            if any(row[i] is not None for i in seen):
                seen.update(i for i,x in enumerate(row) if x is not None)
    return len(seen) == M


def _topic_diagnostics(docs):
    # Descriptive comparison within the same observed set and raw total.
    # No formal DIF claim on these small and partially repeated topic samples.
    strata = defaultdict(list)
    for topic, _, _, row in docs:
        if _informative(row):
            obs = tuple(i for i,x in enumerate(row) if x is not None)
            strata[obs, sum(row[i] for i in obs)].append((topic,row))
    residuals = defaultdict(list)
    for (mask, _), group in strata.items():
        if len({t for t,_ in group}) < 2:
            continue
        for i in mask:
            avg = mean(row[i] for _,row in group)
            for topic,row in group:
                residuals[topic,i].append(row[i]-avg)
    return [{"topic": k[0], "item": k[1]+1, "n": len(v), "mean_delta": mean(v)}
            for k,v in sorted(residuals.items())]


def rasch(reports):
    docs = documents(reports)
    informative = [row for *_,row in docs if _informative(row)]
    items = [_item(docs, i) for i in range(M)]
    result = {
        "method": "conditional_rasch_ridge", "item_slope": 1,
        "item_penalty": ITEM_PENALTY, "document_penalty": DOCUMENT_PENALTY,
        "location": "mean_item_difficulty_zero", "reader_anchored": False,
        "documents": len(docs), "informative_documents": len(informative),
        "missing_responses": sum(row.count(None) for *_,row in docs),
        "items": items, "document_estimates": [], "residual_pairs": [],
        "matched_score_topic_deltas": _topic_diagnostics(docs),
    }
    if not informative or not _connected(informative):
        return {**result, "status": "insufficient_item_overlap"}
    b, steps, loss = _fit(informative)
    residuals = []
    for topic, level, sha, row in docs:
        theta, se = _location(row, b)
        result["document_estimates"].append({
            "topic": topic, "passage_sha256": sha, "theta_map": theta,
            "conditional_se": se, "informative_for_difficulty": _informative(row),
        })
        residuals.append([None if y is None else y-sigmoid(theta-d) for y,d in zip(row,b)])
    for i, item in enumerate(items):
        item["difficulty"] = b[i]
        item["one_sided_conditional_data"] = len({r[i] for r in informative if r[i] is not None}) < 2
        item["information_at_zero"] = sigmoid(-b[i])*sigmoid(b[i])
    for i,j in combinations(range(M),2):
        sample = [(r[i],r[j]) for r in residuals if r[i] is not None and r[j] is not None]
        result["residual_pairs"].append({"items": [i+1,j+1], "n": len(sample),
                                         "q3": _correlation(sample)})
    return {**result, "status": "exploratory", "iterations": steps, "penalized_loss": loss}
