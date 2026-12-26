"""Symmetric conditional event models. Previous choices never enter a held-out prediction."""
from __future__ import annotations

from math import exp, fsum, sqrt
from statistics import stdev

from . import bayes
from .files import digest
from .numeric import dot, sigmoid
from .preference import _diff, _features, _joint, _refusal, _rejections, _relative
from .writing import AXES, evidence_groups

FORMAT = "math-reader-events-v1"
OUTCOMES = ("A","B","tie","reject_both")
MODELS = ("v04","pair_only","v05")
GAPS = ("matching_steps","similar_density")
COMMON = ("shared_implicit","shared_verbal","shared_physics","shared_missing")


def endpoint(record):
    x = _features(record)
    x["step_pattern"] = [(s["formula"] is not None,s["verbal"] is not None) for s in record["steps"]]
    x["rubric"] = record["rubric"],tuple(s["id"] for s in record["steps"])
    x["missing"] = record["counts"]["neither"]/record["counts"]["required"]
    return x


def vector(x):
    return [x[k] for k in AXES]


def contrasts(a,b,bandwidth):
    if a["rubric"] != b["rubric"]:
        raise ValueError("Compare the same mathematical task and required steps")
    matches = sum(left==right for left,right in zip(a["step_pattern"],b["step_pattern"],strict=True))
    distance = abs(a[AXES[0]]-b[AXES[0]])/2
    gaps = [2*matches/len(a["step_pattern"])-1, 2*exp(-distance/bandwidth)-1]
    shared = [-max(a[AXES[1]],b[AXES[1]]), min(a[AXES[2]],b[AXES[2]]),
              min(a[AXES[4]],b[AXES[4]]), 2*min(a["missing"],b["missing"])-1]
    return gaps,shared


def _event(family,terms,obs,scale):
    positive = sum(y for _,y in obs)
    single = positive==0 or positive==len(obs)
    model = bayes.fit(family,() if single else terms,[([],y) for _,y in obs] if single else obs,scale)
    model.update(positives=positive,mode="single_class_intercept_only" if single else "feature_model")
    return model


def absolute(observations,scale):
    if {y for x,y in observations}!={0,1}:
        return None
    return bayes.fit("adoption",AXES,[(vector(x),y) for x,y in observations],scale)


def fit(rows,scale=.75,individual=None):
    if not rows or any(y not in OUTCOMES for _,_,y,_,_ in rows):
        raise ValueError("Training needs completed pair choices")
    direction = _relative(rows,AXES,scale)
    if not direction:
        raise ValueError("Training requires relative comparisons")
    # Estimate the density kernel scale using relative training rows only.
    gaps_d = [abs(a[AXES[0]]-b[AXES[0]])/2 for _,_,y,a,b in rows if y!="reject_both"]
    bandwidth = max(.01,stdev(gaps_d)) if len(gaps_d)>1 else .1
    equal,neither = [],[]
    for _,_,y,a,b in rows:
        gaps,shared = contrasts(a,b,bandwidth)
        neither.append((shared,int(y=="reject_both")))
        if y!="reject_both":
            equal.append((gaps,int(y=="tie")))
    return {"direction":direction,"old_rejection":_rejections(rows,scale),"bandwidth":bandwidth,
            "tie":_event("indifference",GAPS,equal,scale),
            "rejection":_event("rejection",COMMON,neither,scale),"individual":individual,
            "individual_weight":individual["n"]/(individual["n"]+6) if individual else 0.}


def _arguments(model,values):
    return values if len(model["terms"])>1 else []


def projections(fit,a,b):
    gaps,shared = contrasts(a,b,fit["bandwidth"])
    return {"direction":_diff(a,b,AXES),"tie":_arguments(fit["tie"],gaps),
            "rejection":_arguments(fit["rejection"],shared)}


def individual_pair(model,a,b):
    """E[(1-p_a)(1-p_b)] over *shared* posterior weights. Canonical order ensures symmetry."""
    return joint_exclusion(model,vector(a),vector(b))


def joint_exclusion(model,left,right):
    """Use one shared coefficient draw, including when covariates extend the five axes."""
    x,y = sorted(([*left,1.],[*right,1.]))
    ma,va = bayes.linear(model,x)
    mb,vb = bayes.linear(model,y)
    cross = dot(x,[dot(row,y) for row in model["covariance"]])
    sd = sqrt(va)
    loading = cross/sd if sd>1e-12 else 0.
    rest = sqrt(max(0.,vb-loading*loading))
    return fsum(w*sigmoid(-ma-sd*z)*fsum(v*sigmoid(-mb-loading*z-rest*t) for t,v in bayes.NODES)
                for z,w in bayes.NODES)


def compose(p_direction,p_equal,p_refuse):
    q = {"A":p_direction*(1-p_equal),"B":(1-p_direction)*(1-p_equal),"tie":p_equal}
    return _joint(q,p_refuse)


def forecast(fit,a,b):
    features = projections(fit,a,b)
    old = bayes.relative(fit["direction"],features["direction"])["probabilities"]
    if old["A"]+old["B"]==0:
        raise ValueError("Direction probabilities underflowed in the supplied profile")
    p = old["A"]/(old["A"]+old["B"])
    t = bayes.binary(fit["tie"],features["tie"])["probability"]
    r = bayes.binary(fit["rejection"],features["rejection"])["probability"]
    r0 = _refusal(fit["old_rejection"],a,b)["probability"]
    indiv = fit["individual"]
    proxy = individual_pair(indiv,a,b) if indiv else None
    mix = r+fit["individual_weight"]*(proxy-r) if indiv else r
    return {"models":{"v04":_joint(old,r0),"pair_only":compose(p,t,r),"v05":compose(p,t,mix)},
            "conditional":{"A_given_direction":p,"tie_given_relative":t,"pair_rejection":r,
                           "joint_individual_exclusion":proxy,"rejection":mix}}


def contributions(model,values):
    return {k:x*w for k,x,w in zip(model["terms"],[*values,1.],model["coefficients"],strict=True)}


def observed(history,x,y):
    item = history.get(digest([x,y]))
    if item is not None:
        return item
    item = history.get(digest([y,x]))
    if item is not None:
        c = item["choice"]
        return {**item,"choice":{"A":"B","B":"A"}.get(c,c)}
    return None


def predict(profile,left,right):
    from .events import load_fit
    from .event_scores import winner
    fitted = load_fit(profile)
    a,b = endpoint(left),endpoint(right)
    x,y = left["passage_sha256"],right["passage_sha256"]
    if x==y:
        raise ValueError("Choose different texts")
    f = fitted["models"]
    result = forecast(f,a,b)
    values = projections(f,a,b)
    individual = f["individual"]
    adoption = None
    if individual is not None:
        adoption = {side:{**bayes.binary(individual,vector(x)),
                          "logit_contributions":contributions(individual,vector(x))}
                    for side,x in (("A",a),("B",b))}
    probs = result["models"]["v05"]
    order = sorted(probs.values(),reverse=True)
    diagnostics = {name:{**bayes.binary(f[name],values[name]),"mode":f[name]["mode"],
                         "positive":f[name]["positives"],"n":f[name]["n"]}
                   for name in ("tie","rejection")}
    return {"format":"math-reader-events-prediction-v1","status":"predicted","advisory_only":True,
            "gate_changed":False,"call_count":0,"profile_sha256":digest(profile),
            "passage_sha256":[x,y],"observed_pair":observed(fitted["history"],x,y),
            "conditional_on_decision":probs,**result,"abstention_probability":None,
            "highest_probability_choice":winner(probs),"top_margin":order[0]-order[1],
            "individual_adoption":adoption,"individual_weight":f["individual_weight"],
            "pair_components":diagnostics,"density_bandwidth":f["bandwidth"],
            "utility_contributions":{axis:delta*w for axis,delta,w in
                                     zip(AXES,values["direction"],f["direction"]["coefficients"][:-1],strict=True)},
            "step_evidence":{"A":evidence_groups(left),"B":evidence_groups(right)},
            "logit_contributions":{name:contributions(f[name],values[name]) for name in ("tie","rejection")},
            "warnings":profile["warnings"]}
