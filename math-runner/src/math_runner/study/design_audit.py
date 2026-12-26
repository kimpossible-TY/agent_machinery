"""Offline design diagnostics in the eleven coordinates of the relative-choice model."""
from __future__ import annotations

from collections import Counter
from math import fsum, log1p
from random import Random
import re

from . import bayes, discrimination as de, event_scores, events
from . import structure_model as sm, structure_profile as sp
from .files import digest
from .numeric import dot, spectrum
from .writing import label, sha

NAMES = sm.DESIGN
POOL = "math-reader-contrasts-v1"
PLAN = "math-reader-design-v1"
MODES = ("training", "retest", "holdout")
ADDED = "additional_measurements"


def geometry(matrix):
    """The same SVD and scaling as structure-fit. No prior in the rank calculation."""
    spec = spectrum(matrix, NAMES, include_null_space=True)
    return {k:spec[k] for k in ("rows", "columns", "rank", "nullity", "tolerance",
                                "singular_values", "null_space", "condition_number")}


def delta(a,b):
    if a["rubric"] != b["rubric"]:
        raise ValueError("Compare the same task and step rubric")
    return [a[k]-b[k] for k in NAMES]


def projection(z,design):
    """Squared length of the component invisible to all earlier contrasts."""
    return fsum(dot(z,h)**2 for h in design["null_space"])


def restore(profile,corpus):
    """Use just the passages that belonged to the saved fit, never retired examples."""
    fit,models = sp.load_fit(profile)
    entries = sp.passages(corpus)
    extra = fit.get(ADDED,{})
    if not isinstance(extra,dict) or not extra.keys()<=fit["graphs"].keys():
        raise ValueError("Incorrect additional evidence")
    records,points = {},{}
    for h,expected in fit["graphs"].items():
        if h in extra and h in entries and extra[h]!=entries[h]:
            raise ValueError("Conflicting evidence for a historical passage")
        item = extra.get(h,entries.get(h))
        p = sm.point(item)
        if p["passage"]!=h or p["graph"]!=expected:
            raise ValueError("Original graph or passage changed")
        records[h],points[h] = item,p
    rows = [(q["topic"],q["id"],q["choice"],points[q["a"]],points[q["b"]])
            for q in fit["prior"]["selections"] if q["choice"] in de.OUTCOMES]
    if digest(sm.support(rows))!=digest(fit["direction_design"]):
        raise ValueError("Cannot reproduce the original relative design")
    return fit,models,records,rows


def matrix_of(rows):
    return [delta(a,b) for _,_,y,a,b in rows if y!="reject_both"]


def _covariance(direction):
    """Posterior slope covariance, adding untouched prior axes absent in training."""
    terms = direction["terms"][:-1]
    if (type(direction.get("prior_sd")) not in (int,float)
            or not .1<=direction["prior_sd"]<=2):
        raise ValueError("Invalid slope prior")
    idx = {k:i for i,k in enumerate(terms)}
    cov = direction["covariance"]
    return [[cov[idx[i]][idx[j]] if i in idx and j in idx
             else direction["prior_sd"]**2 if i==j else 0. for j in NAMES] for i in NAMES]


def curvature(direction,z):
    """Local Davidson utility curvature with log tie weight fixed at its MAP."""
    args = [z[NAMES.index(k)] for k in direction["terms"][:-1]]
    coefs = direction["coefficients"]
    u = dot(args,coefs[:-1])
    a,b,_,_ = bayes._softmax(u/2,-u/2,coefs[-1])
    return max(0., (a+b-(a-b)**2)/4)


def assess_vector(z,design,cov,weight,p_relative):
    null2 = projection(z,design)
    norm2 = dot(z,z)
    variance = max(0.,dot(z,[dot(row,z) for row in cov]))
    amount = weight*p_relative
    return {"null_projection_squared":null2,"unseen_fraction":null2/norm2 if norm2 else 0.,
            "usable_if_decided":p_relative,"weighted_projection":p_relative*null2,
            "utility_curvature":weight,"working_information":amount,
            "contrast_variance":variance,"local_logdet_gain":log1p(amount*variance)}


def precision_step(cov,z,w):
    """Sherman–Morrison for a local, expected-information design update only."""
    v = [dot(row,z) for row in cov]
    factor = w/(1+w*dot(z,v))
    return [[c-factor*x*y for c,y in zip(row,v,strict=True)] for row,x in zip(cov,v,strict=True)]


def _pool(pool,fit,purpose):
    if (not isinstance(pool,dict) or pool.get("format")!=POOL
            or not isinstance(pool.get("pairs"),list) or not 1<=len(pool["pairs"])<=300
            or not isinstance(pool.get("by_passage"),dict)):
        raise ValueError("Use a bounded, paired structured candidate pool")
    prior = fit["prior"]
    tasks = {k:list(v) for k,v in prior["tasks"].items()}
    earlier = {q["id"]:q for q in prior["selections"]}
    retired = {q[k] for q in prior.get("retired",[]) for k in ("a","b")}
    old = set(fit["graphs"])|retired
    items,keys,used = [],set(),set()
    for q in pool["pairs"]:
        if (not isinstance(q,dict) or not label(q.get("id")) or q["id"] in keys
                or not label(q.get("topic")) or not sha(q.get("a")) or not sha(q.get("b"))
                or q["a"]==q["b"] or any(k in q for k in ("choice","answer","models"))):
            raise ValueError("Use unique unlabeled contrast ids and distinct passage hashes")
        keys.add(q["id"])
        if purpose=="retest":
            original = earlier.get(q["id"])
            if not original or any(q[k]!=original[k] for k in ("a","b","topic")):
                raise ValueError("Retests must identify the original pair in its original order")
        elif purpose=="holdout" and q["topic"] in prior["tasks"]:
            raise ValueError("A holdout requires a new topic")
        points = []
        for side in ("a","b"):
            h = q[side]
            if h in used or h in retired or (h in old and purpose!="retest"):
                raise ValueError("Passages must be disjoint from other pairs and retired or rated material")
            record = pool["by_passage"].get(h)
            x = sm.point(record)
            if x["passage"]!=h or (purpose=="retest" and x["graph"]!=fit["graphs"][h]):
                raise ValueError("Incorrect contrast measurement")
            events.bind_task(tasks,q["topic"],record["writing"])
            if x["rubric"][0] in prior["individual_rubrics"]:
                raise ValueError("Keep independent adoption tasks separate")
            points.append(x)
            used.add(h)
        items.append((q,*points))
    if used!=pool["by_passage"].keys():
        raise ValueError("Unassigned candidate measurements")
    return items


def _contrast(item,models):
    pair,a,b = item
    z = delta(a,b)
    forecast = sm.forecast(models,a,b)["models"]
    return {"source_id":pair["id"],"topic":pair["topic"],"a":a["passage"],"b":b["passage"],
            "delta":z, "models":forecast,"changed":[k for k,d in zip(NAMES,z) if d!=0],
            "curvature":curvature(models["direction"],z),
            "p_relative":1-forecast["v06"]["reject_both"]}


def _orient(q,flip):
    if not flip:
        return dict(q)
    preds = {k:{**p,"A":p["B"],"B":p["A"]} for k,p in q["models"].items()}
    return {**q,"a":q["b"],"b":q["a"],"delta":[-x for x in q["delta"]],"models":preds}


def _marginal(q,design,cov):
    return assess_vector(q["delta"],design,cov,q["curvature"],q["p_relative"])


def _anchor(q):
    """Use a single changed structural signal, otherwise the largest coordinate gap."""
    changes = [(key,d) for key,d in zip(NAMES,q["delta"],strict=True) if d]
    structural = [(k,d) for k,d in changes if k in sm.SIGNALS]
    if len(structural)==1:
        return structural[0]
    return max(changes,key=lambda x:abs(x[1]),default=(None,0.))


def order_report(selected):
    """Keep actual side counts distinct from marginal randomization probabilities."""
    groups,winners = {},Counter()
    for q in selected:
        key,value = _anchor(q)
        if key is not None:
            row = groups.setdefault(key,{"higher_on_A":0,"higher_on_B":0})
            row["higher_on_A" if value>0 else "higher_on_B"]+=1
        winners[event_scores.winner(q["models"]["v06"])]+=1
    one_side = [k for k,v in groups.items() if sum(v.values())>=2 and not min(v.values())]
    return {"by_coordinate":groups,"one_sided_repeated":one_side,
            "predicted_winners":dict(winners),"constant_side_prediction":len(selected)>1 and
            len(winners)==1 and next(iter(winners)) in ("A","B")}


def audit(profile,corpus,pool,*,count=None,seed=20261223,prefix="I",purpose="training",
          balance_order=False):
    fit,models,_,rows = restore(profile,corpus)
    if (purpose not in MODES or not isinstance(prefix,str) or not re.fullmatch("[A-Z]{1,6}",prefix)
            or type(seed) is not int):
        raise ValueError("Use a valid purpose, uppercase batch prefix and integer seed")
    if type(balance_order) is not bool or balance_order and purpose=="retest":
        raise ValueError("A retest must reverse the original order")
    items = _pool(pool,fit,purpose)
    if count is None:
        count = len(items)
    if (type(count) is not int or not 1<=count<=min(100,len(items))
            or purpose!="training" and count!=len(items)):
        raise ValueError("Select 1 to 100 pairs. Retest and holdout sets must be complete")
    old_ids = {q["id"] for q in fit["prior"]["selections"]+fit["prior"].get("retired",[])}
    if any(f"{prefix}{j:02}" in old_ids for j in range(1,count+1)):
        raise ValueError("Reuse of an earlier question id")
    matrix = matrix_of(rows)
    start = geometry(matrix)
    design = start
    cov = _covariance(models["direction"])
    remaining = [_contrast(item,models) for item in items]
    rng = Random(seed)
    rng.shuffle(remaining)
    for q in remaining:
        q["initial"] = _marginal(q,start,cov)
    summary = [{k:q[k] for k in ("source_id","topic","changed","initial")} for q in remaining]
    selected,unpaired = [],{}
    hypothetical = list(matrix)
    for slot in range(1,count+1):
        def priority(q):
            d = _marginal(q,design,cov)
            new = d["null_projection_squared"]>1e-18*max(1.,dot(q["delta"],q["delta"]))
            return (new,d["weighted_projection"] if new else 0.,d["local_logdet_gain"])
        pick = max(remaining,key=priority) if purpose=="training" else remaining[0]
        remaining.remove(pick)
        flip = purpose=="retest" or bool(rng.getrandbits(1))
        if balance_order:
            key,value = _anchor(pick)
            fixed = key in unpaired
            if fixed:
                flip = (value>0)==unpaired.pop(key)
            elif key is not None:
                unpaired[key] = (value>0)!=flip
        q = _orient(pick,flip)
        if balance_order:
            q.update(order_coordinate=key,conditional_orientation_probability=1. if fixed else .5)
        q.update(id=f"{prefix}{slot:02}", orientation_probability=1. if purpose=="retest" else .5,
                 marginal=_marginal(q,design,cov))
        hypothetical.append(q["delta"])
        after = geometry(hypothetical)
        q["rank_gain_if_relative"] = after["rank"]-design["rank"]
        q["rank_if_all_relative"] = after["rank"]
        selected.append(q)
        cov = precision_step(cov,q["delta"],q["marginal"]["working_information"])
        design = after
    records = {q[k]:pool["by_passage"][q[k]] for q in selected for k in ("a","b")}
    out = {"format":PLAN,"status":"frozen",**events.META,"purpose":purpose,"prefix":prefix,
           "profile_sha256":digest(profile),"pool_sha256":digest(pool),"seed":seed,
           "terms":list(NAMES),"training_matrix":matrix,"before":start,
           "if_all_relative":design,"eligible_for_update":purpose=="training",
           "candidates":summary,"selected":selected,"records":records,
           "selected_count":count,"candidate_count":len(items),
           "policy":"null_projection_then_fisher" if purpose=="training" else "fixed_blind_set",
           "warnings":["potential_rank_only","working_fisher_conditioned_on_deciding",
                       "no_response_or_gating_effect"]}
    if balance_order:
        out.update(balance_order=True,order_report=order_report(selected))
    return {**out,"plan_sha256":digest(out)}
