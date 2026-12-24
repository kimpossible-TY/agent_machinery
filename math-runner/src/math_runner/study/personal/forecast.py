"""Posterior predictive distributions, independent temperature calibration and evidence traces."""
from __future__ import annotations

from collections import Counter
from math import fsum

import numpy as np

from .. import structure_model
from ..corpus.verify import require
from . import posterior
from .records import ADOPTION, CONTEXTS, OUTCOMES, RELATIVE

CAL_SD = .35
MODEL = "hierarchical"
POOLED = "pooled"
PRIOR = "symmetric_frequency"
BASE = "structure_v06"
METHODS = (MODEL, POOLED)
LEVELS = (.05, .50, .95)


def interval(x):
    a, b, c = map(float, np.quantile(x, LEVELS))
    return {"mean": float(x.mean()), "sd": float(x.std(ddof=1)), "p05": a, "median": b, "p95": c}


def density_profile(weights):
    """Hold the other coordinates fixed. An optimum is a distribution, never a writing target."""
    slope = weights[:, RELATIVE.index("symbolic_density")]
    curve = weights[:, RELATIVE.index("symbolic_density^2")]
    inside = (curve < 0) & (np.abs(slope) < -2*curve)
    boundary = ~inside
    flat = boundary & (slope == 0)
    return {"interior": float(inside.mean()),
            "prose_endpoint": float((boundary & (slope < 0)).mean()),
            "symbol_endpoint": float((boundary & (slope > 0)).mean()),
            "nonunique": float(flat.mean()),
            "conditional_interior": interval(.5-slope[inside]/(4*curve[inside]))
                                    if inside.sum() >= 2 else None}


def coefficients(z, hierarchical):
    heads, adoption, w, contexts, tau, _ = posterior.unpack(z, hierarchical)
    def summarize(values, keys):
        return {k: {**interval(values[:, j]), "prob_positive":float((values[:, j] > 0).mean())}
                for j, k in enumerate(keys)}
    return {"scale": interval(tau), "population": summarize(w, RELATIVE),
            "contexts": {name: summarize(contexts[:, k], RELATIVE) for k, name in enumerate(CONTEXTS)},
            "density_optimum": {"global": density_profile(w), **{
                name: density_profile(contexts[:, k]) for k, name in enumerate(CONTEXTS)}},
            "adoption": summarize(adoption, ("intercept", *ADOPTION)),
            "decision": summarize(heads, posterior.names(False)[:4])}


def _tempered(probabilities, log_t):
    raw = np.log(np.maximum(1.e-300, probabilities))
    return posterior.log_softmax(raw[None, :, :]*np.exp(-log_t[:, None, None]))


def calibrate(raw, rows):
    """One unit of calibration weight per independent family. Skip qualified answers."""
    require(raw.shape == (len(rows), len(OUTCOMES)) and all(r.b for r in rows), "Calibration row mismatch")
    used = [i for i,r in enumerate(rows) if not r.weak]
    counts = Counter(rows[i].family for i in used)
    meta = {"families": len(counts), "used": len(used), "excluded_weak": len(rows)-len(used)}
    if len(counts) < 2:
        return {**meta, "status":"insufficient_families", "log_grid":[0.], "mass":[1.], "mean_T":1.}
    grid = np.linspace(-1.4, 1.4, 113)
    log_prob = _tempered(raw, grid)
    log_density = -.5*(grid/CAL_SD)**2
    for i in used:
        r = rows[i]
        outcome = r.outcome()
        x = (np.logaddexp(log_prob[:, i, 3], log_prob[:, i, 4]) if outcome == "coarsened"
             else log_prob[:, i, OUTCOMES.index(outcome)])
        log_density += x/counts[r.family]
    p = np.exp(log_density-log_density.max())
    p /= p.sum()
    return {**meta, "status": "calibrated", "log_grid":grid.tolist(), "mass":p.tolist(),
            "mean_T":float(p@np.exp(grid)), "log_sd_prior":CAL_SD}


def calibrated(probs, calibration):
    w = np.asarray(calibration["mass"])
    if calibration["status"] == "insufficient_families":
        return probs.copy()
    log_t = np.asarray(calibration["log_grid"])
    require(w.shape == log_t.shape and np.isfinite(log_t).all() and abs(w.sum()-1) <= 1.e-10
            and (w >= 0).all(), "Invalid calibration profile")
    return np.einsum("t,tij->ij",w,np.exp(_tempered(probs, log_t)))


def conditional(d, labels):
    scale = fsum(d[k] for k in labels)
    require(scale > 0, "No conditional probability mass")
    return {k:d[k]/scale for k in labels}


def _vector(p):
    require(np.all(np.isfinite(p)) and np.all(p>=0) and abs(p.sum()-1.) <= 1.e-10,
            "Nonfinite choice probabilities")
    return dict(zip(OUTCOMES, map(float,p), strict=True))


def benchmarks(rows):
    # The v0.6 four-event comparator has no category for a non-decision.
    scored = [r for r in rows if r.b and r.choice in OUTCOMES[:4] and not r.weak]
    count = Counter(r.choice for r in scored)
    count["unclear"] = sum(r.outcome()=="unclear" for r in rows)
    freq = np.asarray([1.+count[k] for k in OUTCOMES])
    freq[0] = freq[1] = (freq[0]+freq[1])/2
    # This previous model needs different training families and relative choices.
    solo = [(r.a.previous, int(r.choice=="yes")) for r in rows if not r.b]
    old = None
    if len({r.topic for r in scored}) >= 2 and any(r.choice in ("A","B","tie") for r in scored):
        old = structure_model.fit([(r.topic,r.uid,r.choice,r.a.previous,r.b.previous) for r in scored], .75, solo)
    return {"constant": _vector(freq/freq.sum()), "previous": old, "v06_rows":len(scored)}


def _point(pt):
    return {"passage":pt.key, "relative":dict(zip(RELATIVE,pt.relative,strict=True)),
            "adoption":dict(zip(ADOPTION,pt.adoption,strict=True)), "evidence":pt.trace}


def _prior_support(d, design):
    if not design["rows"]:
        return "unseen_context"
    residual = sum(np.dot(d,v)**2 for v in design.get("null_space", ()))
    if not any(d):
        return "identical_features"
    return "outside_contrast_span" if residual > 1.e-16 else "in_span"


def predict(rows, model, detail=True):
    """Compute predictions without passing observation labels to the likelihood or the baseline."""
    require(all(r.choice is None for r in rows), "Prediction requires a blinded set of rows")
    pairs = [r for r in rows if r.b]
    solo = [r for r in rows if not r.b]
    out = {}
    for r in rows:
        out[r.uid] = {"id":r.uid,"topic":r.topic,"family":r.family,"context":r.context,
                      "pair":bool(r.b),"input":r.key(),"predictions":{}}
        obj = out[r.uid]
        if detail:
            obj["a"] = _point(r.a)
        if r.b:
            if detail:
                obj["b"] = _point(r.b)
            obj["predictions"][PRIOR] = model["benchmark"]["constant"]
            obj["qualified_predictions"] = {PRIOR: {"A": .5, "B": .5}}
            if model["benchmark"]["previous"]:
                old = structure_model.forecast(model["benchmark"]["previous"],r.a.previous,r.b.previous)
                obj["predictions"][BASE] = old["models"]["v06"]
    for which in METHODS:
        hierarchical = which == MODEL
        z = np.asarray(model["samples"][which], dtype=float)
        require(z.ndim == 2 and z.shape[1] == len(posterior.names(hierarchical))
                and np.isfinite(z).all(), "Invalid posterior draws")
        params = posterior.unpack(z, hierarchical)
        probs,delta,a,b,individual = posterior.Likelihood(rows,hierarchical).distribution(z)
        raw = probs.mean(0)
        adjusted = calibrated(raw, model["calibration"][which])
        for i, r in enumerate(pairs):
            target = out[r.uid]
            target["predictions"][which+"_raw"] = _vector(raw[i])
            target["predictions"][which] = _vector(adjusted[i])
            weak = float(posterior.sigmoid(delta[:, i]/2).mean())
            target["qualified_predictions"][which] = {"A": weak, "B": 1-weak}
            if hierarchical and detail:
                w = params[3][:, CONTEXTS.index(r.context)]
                dx = r.contrast()
                effects = {k:interval(w[:,j]*dx[j]) for j,k in enumerate(RELATIVE) if dx[j]}
                require(abs(fsum(v["mean"] for v in effects.values()) - delta[:,i].mean()) <= 1.e-9,
                        "Hidden contribution to relative utility")
                support = model["design"]["contexts"][r.context]
                target["utility"] = {"delta_A_minus_B":interval(delta[:,i]),
                      "contributions":effects, "context_rank":support["rank"],
                      "support": _prior_support(dx,support),
                      "probability_positive":float((delta[:,i]>0).mean())}
                target["adoption"] = {"A":interval(a[:,i]), "B":interval(b[:,i])}
                target["raw_intervals"] = {k:interval(probs[:,i,j]) for j,k in enumerate(OUTCOMES)}
        for i, r in enumerate(solo):
            yes = individual[:, i]
            out[r.uid]["predictions"][which]={"yes":float(yes.mean()),"no":float(1-yes.mean())}
            if hierarchical:
                out[r.uid]["adoption"] = interval(yes)
    return [out[r.uid] for r in rows]
