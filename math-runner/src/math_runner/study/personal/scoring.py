"""Family-weighted proper scores, distinct event supports and explicit stopping."""
from __future__ import annotations

from collections import Counter, defaultdict
from math import fsum, isfinite, log

from ..corpus.verify import require
from .forecast import MODEL, conditional
from .records import ANSWERS, OUTCOMES

SPACES = {"five":OUTCOMES, "decided":OUTCOMES[:4], "relative":OUTCOMES[:3],
          "direction":OUTCOMES[:2], "qualified_direction":OUTCOMES[:2], "individual":("yes","no")}


def match(predictions, answers, expected):
    require(isinstance(answers,dict) and set(answers) in (
        {"format","prediction_sha256","answers"},{"format","prediction_sha256","answers","closed_after"})
        and answers["format"] == ANSWERS and answers["prediction_sha256"] == expected
        and isinstance(answers["answers"],list), "Bind the answers to the exact frozen predictions")
    given = answers["answers"]
    last = answers.get("closed_after")
    require(0 < len(given) <= len(predictions) and (len(given) == len(predictions) or
            last == predictions[len(given)-1]["id"]) and
            (last is None or last == predictions[len(given)-1]["id"]), "Close at the last read item")
    joined = []
    for i, row in enumerate(given):
        record = predictions[i]
        pair = record["pair"]
        require(isinstance(row,dict) and set(row)=={"id","choice","qualified"} and row["id"]==record["id"]
                and row["choice"] in (OUTCOMES if pair else ("yes","no","unclear"))
                and type(row["qualified"]) is bool and (not row["qualified"] or row["choice"] in ("A","B")),
                "Use one valid answer per item in the original order")
        joined.append({**record,"choice":row["choice"],"qualified":row["qualified"]})
    return joined, [r["id"] for r in predictions[len(given):]]


def event(p, y):
    require(y in p and all(type(x) in (int,float) and 0<=x<=1 and isfinite(x) for x in p.values())
            and abs(fsum(p.values())-1)<1.e-8, "Invalid event distribution")
    hi = max(p.values())
    best = [k for k,v in p.items() if hi-v < 1.e-12]
    return {"log_loss":-log(max(p[y],1.e-300)), "brier":fsum((v-int(k==y))**2 for k,v in p.items()),
            "top1":int(y in best)/len(best), "confidence":hi}


def mean(values):
    return fsum(values)/len(values) if values else None


def _average(scores):
    return {k:mean([s[k] for s in scores]) for k in scores[0]}


def assess(examples, labels, model):
    families = defaultdict(list)
    for q in examples:
        p=conditional(q["predictions"][model], labels)
        families[q["family"]].append((p, q["choice"], event(p,q["choice"])))
    macro = {k:_average([x[-1] for x in group]) for k,group in families.items()}
    weighted = [(1./len(families)/len(block),p,y,v) for block in families.values() for p,y,v in block]
    # Five fixed confidence bins. Per-bin accuracy credits tied maxima fractionally.
    bins = []
    for i in range(5):
        rows = [(w,s) for w,_,_,s in weighted if min(4,int(s["confidence"]*5)) == i]
        mass = fsum(w for w,_ in rows)
        summary = {k:fsum(w*x[k] for w,x in rows)/mass if mass else None for k in ("confidence","top1")}
        bins.append({"index":i, "mass":mass, "n":len(rows), **summary})
    ece = fsum(x["mass"]*abs(x["top1"]-x["confidence"]) for x in bins if x["n"])
    events = {}
    for k in labels:
        n = sum(y==k for _,_,y,_ in weighted)
        tp = sum(y==k and p[k]>=.5 for _,p,y,_ in weighted)
        fp = sum(y!=k and p[k]>=.5 for _,p,y,_ in weighted)
        events[k] = {"observed":n, "brier":fsum(w*(p[k]-int(y==k))**2 for w,p,y,_ in weighted),
                     "mean_probability":fsum(w*p[k] for w,p,_,_ in weighted),
                     "observed_rate":fsum(w*int(y==k) for w,_,y,_ in weighted),
                     "tp_at_half":tp,"fp_at_half":fp,"fn_at_half":n-tp,"recall":tp/n if n else None}
    return {"n":len(examples), "families":len(families), "macro":_average(list(macro.values())),
            "questions":_average([s for _,_,_,s in weighted]), "per_family":macro,
            "events":events, "bins":bins, "ece":ece}


def _comparison(result, benchmark):
    a, b = result["per_family"], benchmark["per_family"]
    require(a.keys()==b.keys() and result["n"]==benchmark["n"], "Unmatched families")
    d = {k: a[k]["log_loss"]-b[k]["log_loss"] for k in a}
    drops = [mean([v for k,v in d.items() if k!=removed]) for removed in d] if len(d)>1 else []
    return {"log_loss_delta":mean(list(d.values())), "wins":sum(v< -1.e-12 for v in d.values()),
            "losses":sum(v>1.e-12 for v in d.values()),
            "omit_family_range":[min(drops),max(drops)] if drops else None}


def summarize(joined):
    result = {}
    for space, labels in SPACES.items():
        rows = [r for r in joined if r["pair"] == (space != "individual") and
                r["qualified"] == (space == "qualified_direction") and r["choice"] in labels]
        if not rows:
            continue
        if space == "qualified_direction":
            rows = [{**r, "predictions": r["qualified_predictions"]} for r in rows]
        methods = set.intersection(*[set(r["predictions"]) for r in rows])
        comparable = {k:assess(rows, labels, k) for k in sorted(methods)
                      if all(set(labels)<=r["predictions"][k].keys() for r in rows)}
        if comparable:
            result[space] = {"models":comparable,
                "calibrated_minus":{k:_comparison(comparable[MODEL], v)
                                    for k,v in comparable.items() if k!=MODEL}}
    return {"counts":dict(Counter(r["choice"] for r in joined)),
            "qualified":sum(r["qualified"] for r in joined), "spaces":result}


def compact(score):
    return {k:{"n":d["models"][MODEL]["n"],
               "log_loss":{m:v["macro"]["log_loss"] for m,v in d["models"].items()}}
            for k,d in score["spaces"].items() if k != "direction"}
