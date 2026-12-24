"""Bind a v0.6 profile to an unchanged reader history, graph evidence and anchor labels."""
from __future__ import annotations

from . import discrimination as de, event_scores, events, structure_model as model
from .files import decode, digest, read
from .structure import RULE, SIGNALS
from .writing import sha

FORMAT = "math-reader-structure-profile-v1"
CORPUS = "math-structured-corpus-v1"


def passages(corpus):
    if (not isinstance(corpus,dict) or corpus.get("format")!=CORPUS
            or not isinstance(corpus.get("by_passage"),dict) or not corpus["by_passage"]
            or not all(sha(k) for k in corpus["by_passage"])):
        raise ValueError("Expected structured measurements keyed by passage hash")
    return corpus["by_passage"]


def _qualifications(previous, paths):
    """Keep weaker relative labels separate. A 'qualified B' is not a yes on B."""
    if not paths:
        return {}
    selections = previous["fit"]["selections"]
    stop, allowed = len(selections),{}
    source = previous.get("source")
    if not isinstance(source,dict) or not isinstance(source.get("rounds"),list):
        raise ValueError("Qualifiers require their original rounds")
    for r in reversed(source["rounds"]):
        if (not isinstance(r,dict) or not sha(r.get("answers_sha256"))
                or r["answers_sha256"] in allowed or not isinstance(r.get("counts"),dict)
                or any(type(n) is not int or n<0 for n in r["counts"].values())):
            raise ValueError("Invalid round attribution")
        start = stop-sum(n for k,n in r["counts"].items() if k!="pending")
        if start<0:
            raise ValueError("Mismatched round boundaries")
        allowed[r["answers_sha256"]] = {q["id"]:q["choice"] for q in selections[start:stop]}
        stop = start
    seen, result = set(),{}
    for path in paths:
        info = decode(read(path))
        if (not isinstance(info,dict) or not sha(info.get("answers_sha256"))
                or info["answers_sha256"] not in allowed.keys()-seen or not isinstance(info.get("qualified"),dict)
                or any(label not in ("A","B") or uid in result or allowed[info["answers_sha256"]].get(uid)!=label
                       for uid,label in info["qualified"].items())):
            raise ValueError("Match the original selected side and answer hash for each qualification")
        seen.add(info["answers_sha256"])
        result.update(info["qualified"])
    return result


def prepare(previous, corpus, individual=None):
    prior = events.load_fit(previous)
    measurements = passages(corpus)
    keys = {s[side] for s in prior["selections"] for side in ("a","b")}
    points = {}
    signatures = {}
    for k in sorted(keys | set(prior["individual_hashes"])):
        if k not in measurements:
            raise ValueError("Missing structured passage from the existing history")
        points[k] = model.point(measurements[k])
        if k!=points[k]["passage"]:
            raise ValueError("Incorrect structured measurement key")
    for q in prior["selections"]:
        for side in ("a","b"):
            events.bind_task(signatures,q["topic"],measurements[q[side]]["writing"])
    if signatures != prior["tasks"]:
        raise ValueError("Changed derivation tasks")

    def resolve(record):
        k = record["passage_sha256"]
        if k not in points or digest(record)!=digest(measurements[k]["writing"]):
            raise ValueError("Individual anchor evidence changed")
        return points[k]

    obs,meta,hashes = events.individuals(individual,{k:measurements[k]["writing"] for k in keys},
                                        project=resolve)
    if hashes!=prior["individual_hashes"] or meta!=previous.get("individual"):
        raise ValueError("Use the same individual calibration as the v0.5 profile")
    rows = [(q["topic"],q["id"],q["choice"],points[q["a"]],points[q["b"]])
            for q in prior["selections"] if q["choice"] in de.OUTCOMES]
    scale = prior["models"]["direction"].get("prior_sd")
    if type(scale) not in (float,int) or not .1<=scale<=2:
        raise ValueError("Invalid v0.5 prior scale")
    return rows,obs,points,scale


def profile(previous,corpus,individual=None,qualified=()):
    rows,obs,points,scale = prepare(previous,corpus,individual)
    fitted = model.fit(rows,scale,obs)
    if digest(fitted.pop("base"))!=digest(previous["fit"]["models"]):
        raise ValueError("Training data must reproduce the original event models")
    quals = _qualifications(previous,qualified)
    fit = {"prior":previous["fit"],"prior_sha256":previous["fit_sha256"],
           "graphs":{k:p["graph"] for k,p in points.items()},
           "qualified":quals,"models":fitted,"direction_design":model.support(rows)}
    return {"format":FORMAT, **events.META, "status":"fitted","primary":"v06",
            "fit":fit,"fit_sha256":digest(fit),"n_scored":len(rows),
            "previous_sha256":digest(previous),"corpus_sha256":digest(corpus),
            "n_qualified":len(quals),"individual_n":len(obs),
            "n_retired":len(previous["fit"].get("retired",[])),
            "validation":model.validate(rows,scale,obs),
            "warnings":["retrospective_features_after_reader_feedback","conditional_on_decision",
                        "wording_is_a_cue_only","independent_adoption_is_a_proxy",
                        "weak_relative_choices_are_not_individual_adoptions",
                        "no_new_reader_validation"]}


def load_fit(profile):
    if (not isinstance(profile,dict) or profile.get("format")!=FORMAT
            or not isinstance(profile.get("fit"),dict) or digest(profile["fit"])!=profile.get("fit_sha256")
            or not isinstance(profile.get("warnings"),list)):
        raise ValueError("Use an intact structural profile")
    fit = profile["fit"]
    prior = events.load_fit({"format":de.FORMAT,"fit":fit.get("prior"),"fit_sha256":fit.get("prior_sha256"),
                             "warnings":[]})
    choices = {q["id"]:q["choice"] for q in prior["selections"]}
    keys = {q[k] for q in prior["selections"] for k in ("a","b")} | set(prior["individual_hashes"])
    if (not isinstance(fit.get("qualified"),dict)
            or any(v not in ("A","B") or choices.get(k)!=v for k,v in fit["qualified"].items())
            or not isinstance(fit.get("graphs"),dict) or set(fit["graphs"])!=keys
            or any(not sha(k) for k in fit["graphs"].values())
            or not isinstance(fit.get("models"),dict)):
        raise ValueError("Invalid structural profile metadata")
    models = {**fit["models"],"base":prior["models"]}
    model.check_models(models)
    design = fit.get("direction_design")
    n = len(model.DESIGN)
    if (not isinstance(design,dict) or design.get("terms")!=list(model.DESIGN)
            or design.get("columns")!=n or type(design.get("rows")) is not int
            or design.get("rows")!=models["direction"].get("n")
            or type(design.get("rank")) is not int or not 0<=design["rank"]<=n
            or not isinstance(design.get("null_space"),list) or len(design["null_space"])!=n-design["rank"]
            or any(not isinstance(row,list) or len(row)!=n or
                   any(type(v) not in (float,int) or not -1.001<=v<=1.001 for v in row)
                   for row in design["null_space"])
            or not isinstance(design.get("changed_alone"),dict)
            or set(design["changed_alone"])!=set(model.DESIGN)):
        raise ValueError("Invalid structural direction design")
    return fit,models


def _trace(entry):
    graph = entry["structure"]
    return {"graph_sha256":graph["graph_sha256"], "signals":graph["signals"],
            "support":graph["support"],"coverage":graph["coverage"],
            "findings":graph["findings"]}


def predict(saved,left,right):
    fit,models = load_fit(saved)
    a,b = model.point(left),model.point(right)
    x,y = a["passage"],b["passage"]
    if x==y:
        raise ValueError("Compare different passages")
    for p in (a,b):
        if fit["graphs"].get(p["passage"],p["graph"])!=p["graph"]:
            raise ValueError("Training passages must retain the same structural evidence")
    result = model.forecast(models,a,b)
    observed = de.observed(fit["prior"]["history"],x,y)
    if observed is not None:
        observed = {**observed,"qualified":observed["id"] in fit["qualified"]}
    p = result["models"]["v06"]
    support = model.diagnose(fit["direction_design"],a,b,result["conditional"]["A_given_direction"])
    warnings = list(saved["warnings"])
    if observed is not None:
        warnings.append("pair_already_observed_not_a_holdout")
    if support["outside_direction_span"]:
        warnings.append("direction_contrast_depends_on_prior")
    if support["direction_opposes_cues"]:
        warnings.append("learned_direction_opposes_fewer_cues_keep_editorial_guidance")
    return {"format":"math-reader-structure-prediction-v1", **events.META,
            "status":"predicted","profile_sha256":digest(saved),"passage_sha256":[x,y],
            "observed_pair":observed, "conditional_on_decision":p,"highest_probability_choice":event_scores.winner(p),
            "abstention_probability":None, "direction_support":support, **result,
            "trace":{"A":_trace(left),"B":_trace(right),"policy_by_signal":RULE,
                     "unused_direction_signals":[s for s in SIGNALS if s not in result["direction_contributions"]]},
            "warnings":warnings}
