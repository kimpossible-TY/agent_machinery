"""Matched visual choices. Fit only the first block, predict a disjoint second block."""
from __future__ import annotations

from collections import Counter
from math import isfinite, log

from . import bayes
from .design_results import _weaker
from .events import closed_prefix
from .feedback import RELATIVE, _rows
from .files import digest
from .numeric import spectrum
from .role_trials import _score
from .visual_search import FORMAT as MEASURED, META, MODES
from .writing import sha

POOL="math-visual-pool-v1"
PLAN="math-visual-plan-v1"
PROFILE="math-visual-profile-v1"
TERMS={"format_only":("present","linked","condition_present","condition_linked"),
       "distance":("present","linked","distance","condition_present","condition_linked","condition_distance")}
TARGETS=("direct","condition")
EXPECTED={frozenset(("bare","prose")),frozenset(("bare","near")),
          frozenset(("prose","near")),frozenset(("near","far"))}
SCALE=.75


def _validate(obj,fmt,field):
    if (not isinstance(obj,dict) or obj.get("format")!=fmt or
            obj.get(field)!=digest({k:v for k,v in obj.items() if k!=field})):
        raise ValueError("Use an intact "+fmt)


def _point(link):
    mode=link["mode"]
    term=link["term"]
    g=link["geometry"]
    if mode not in MODES or not sha(term["source"]["sha256"]):
        raise ValueError("Unrecognized visual stimulus")
    if mode=="bare":
        if link["note"] is not None or g["status"]!="bare" or g["center_word_heights"] is not None:
            raise ValueError("A bare display has no explanation distance")
        return [0.,0.,0.]
    d=g["center_word_heights"]
    if (g["status"]!="same_page" or g["overlap"] or type(d) not in (float,int)
            or not 0<d<=100 or not isfinite(d) or link["note"]["page"]!=term["page"]):
        raise ValueError("Calibrate on disjoint, same-page labels only")
    # The last term is a masked covariate. A bare display has no measured distance.
    return [1.,float(mode=="mannot_cetz"),(d-2.)/4.]


def _features(a,b,kind):
    if kind not in TARGETS:
        raise ValueError("Specify a reviewed direct or condition-dependent task")
    delta=[u-v for u,v in zip(_point(a),_point(b),strict=True)]
    k=.5 if kind=="condition" else -.5
    return {name:x+[k*v for v in x] for name,x in
            (("format_only",delta[:2]),("distance",delta))}


def _block(data,prefix,seen):
    if (not isinstance(data,dict) or set(data)!={"items","measurement"}
            or not isinstance(data["items"],list) or len(data["items"])!=8):
        raise ValueError("Expect eight reviewed items and a measured PDF")
    doc=data["measurement"]
    _validate(doc,MEASURED,"measurement_sha256")
    if (doc.get("status")!="reviewed_links" or len(doc["links"])!=16
            or not all(sha(doc.get(k)) for k in ("source_sha256","pdf_sha256","map_sha256"))):
        raise ValueError("Use 16 reviewed visual links")
    links={r["id"]:r for r in doc["links"]}
    out=[]
    combos={}
    for i,q in enumerate(data["items"],1):
        uid=f"{prefix}{i:02}"
        if (not isinstance(q,dict) or set(q)!={"id","kind","task","display","left","right"}
                or q["id"]!=uid or q["kind"] not in TARGETS
                or any(not sha(q[k]) or q[k] in seen for k in ("task","display"))):
            raise ValueError("Use disjoint tasks and displays with the planned IDs")
        seen.update((q["task"],q["display"]))
        if not all(q[k] in ("bare","prose","near","far") for k in ("left","right")):
            raise ValueError("Unknown task variant")
        arms=(q["left"],q["right"])
        pair=frozenset(arms)
        key=q["kind"],pair
        if pair not in EXPECTED or key in combos:
            raise ValueError("Use the four distinct layout contrasts per context")
        combos[key]=arms
        a,b=(links[uid+s] for s in "AB")
        term=a["term"]["source"]["sha256"]
        if (not sha(term) or term!=b["term"]["source"]["sha256"] or
                a["term"]["page"]!=i or b["term"]["page"]!=i):
            raise ValueError("Each pair must refer to the same term and page")
        # Item IDs, declared task hashes and A/B order can all change without
        # changing the measured stimulus. A term alone may recur in other work.
        anchors={(kind,doc[kind],i,term) for kind in ("source_sha256","pdf_sha256")}
        if seen.intersection(anchors):
            raise ValueError("Use disjoint measured terms for training and holdout")
        seen.update(anchors)
        for arm,side in zip(arms,(a,b),strict=True):
            if side["mode"]!=("mannot_cetz" if arm in ("near","far") else arm):
                raise ValueError("Changed presentation of a visual link")
        if a["note"] and b["note"]:
            if (a["note"]["source"]["sha256"]!=b["note"]["source"]["sha256"]
                    or a["note"]["word_digest"]!=b["note"]["word_digest"] or a["role"]!=b["role"]):
                raise ValueError("Do not change the explanation when testing placement")
        z=_features(a,b,q["kind"])
        distances=[x["geometry"]["center_word_heights"] for x in (a,b)]
        if "far" in arms and distances[arms.index("far")]<=distances[arms.index("near")]:
            raise ValueError("Check measured near and far order")
        out.append({**q,"delta":z,"centers_in_word_heights":distances,
                    "evidence":[digest(a),digest(b)]})
    return out,combos


def _matrix(rows):
    return {m:spectrum([r["delta"][m] for r in rows],terms,include_null_space=True)
            for m,terms in TERMS.items()}


def _training(rows,scale=SCALE):
    return {m:bayes.fit("relative",terms,[(q["delta"][m],q["choice"]) for q in rows
                                         if q["choice"] in RELATIVE],scale)
            for m,terms in TERMS.items()}


def _prior(terms):
    n=len(terms)
    return {"coefficients":[0.]*n+[log(.5)],
            "covariance":[[float(i==j)*(SCALE**2 if i<n else 1.) for j in range(n+1)]
                          for i in range(n+1)]}


def _freeze(pool,train,test,profile=None):
    predictions=_training_rows(pool,train,test,profile) if profile else {m:_prior(t) for m,t in TERMS.items()}
    rows=[]
    for q in test if profile else train:
        probabilities={m:bayes.relative(model,q["delta"][m])["probabilities"]
                       for m,model in predictions.items()}
        rows.append({**q,**probabilities})
    head={"format":PLAN,**META,"status":"frozen","purpose":"holdout" if profile else "training",
          "prefix":"P" if profile else "O","pool_sha256":digest(pool),"reserved_sha256":digest(test),
          "profile_sha256":digest(profile) if profile else None,"selected":rows,
          "prediction":"fitted" if profile else "symmetric_prior","potential":_matrix(rows),
          "prior_sd":SCALE,"terms":{k:list(v) for k,v in TERMS.items()}}
    return {**head,"plan_sha256":digest(head)}


def _training_rows(pool,train,test,profile):
    _validate(profile,PROFILE,"profile_sha256")
    if (profile["pool_sha256"]!=digest(pool) or profile["reserved_sha256"]!=digest(test)
            or profile["plan_sha256"]!=_freeze(pool,train,test)["plan_sha256"]
            or len(profile["observations"])!=len(train)):
        raise ValueError("Training profile does not match the original layout study")
    seen_pending=False
    for row,r in zip(train,profile["observations"],strict=True):
        y=r.get("choice")
        if (set(r)!={"id","choice","qualified"} or r["id"]!=row["id"]
                or y not in (*RELATIVE,"unclear","reject_both","pending")
                or type(r["qualified"]) is not bool or r["qualified"] and y not in ("A","B")
                or seen_pending and y!="pending"):
            raise ValueError("Check the original response order")
        seen_pending|=y=="pending"
    merged=[{**q,**r} for q,r in zip(train,profile["observations"],strict=True)]
    if seen_pending:
        raise ValueError("A stopped training block is diagnostic only. Keep the holdout closed")
    if not any(q["choice"] in RELATIVE for q in merged):
        raise ValueError("No relative observations in the training block")
    models=_training(merged)
    if digest(models)!=digest(profile["models"]):
        raise ValueError("Unreproducible visual calibration")
    return models


def plan(pool,profile=None):
    try:
        return _plan(pool,profile)
    except (KeyError, TypeError, AttributeError, IndexError, OverflowError) as exc:
        raise ValueError("Check the visual measurements and calibration fields") from exc


def _plan(pool,profile):
    if (not isinstance(pool,dict) or set(pool)!={"format","O","P"} or pool["format"]!=POOL
            or profile is not None and not isinstance(profile,dict)):
        raise ValueError("Use a visual pool with one training and one validation block")
    if profile is not None:
        _validate(profile,PROFILE,"profile_sha256")
    seen=set()
    train,first=_block(pool["O"],"O",seen)
    test,last=_block(pool["P"],"P",seen)
    if any(last[k]!=first[k][::-1] for k in first):
        raise ValueError("Counterbalance each contrast in the second block")
    return _freeze(pool,train,test,profile)


def finish(frozen,saved,raw,*,qualified=None,close_after=None,fit=False):
    _validate(saved,PLAN,"plan_sha256")
    if digest(saved)!=digest(frozen):
        raise ValueError("Replay the original measurements and plan")
    responses=_rows(raw)
    if responses.keys()!={q["id"] for q in frozen["selected"]}:
        raise ValueError("Keep all item IDs including unread rows")
    weak=_weaker(qualified,raw,responses)
    rows=[{**q,"choice":responses[q["id"]][0],"qualified":q["id"] in weak,
           "seconds":responses[q["id"]][1]} for q in frozen["selected"]]
    counts=Counter(q["choice"] for q in rows)
    if close_after is not None:
        closed_prefix({"counts":counts,"observed":rows},close_after)
    complete=not counts["pending"] or close_after is not None
    obs=[r for r in rows if r["choice"] in RELATIVE]
    usable=complete and frozen["purpose"]=="training" and bool(obs)
    report={"format":"math-visual-assessment-v1",**META,"status":"assessed" if complete else "incomplete",
            "purpose":frozen["purpose"],"plan_sha256":frozen["plan_sha256"],"answers_sha256":digest(raw),
            "qualified_sha256":digest(qualified) if qualified is not None else None,
            "counts":dict(counts),"n_qualified":len(weak),"closed_after":close_after,
            "observed":rows,"relative_design":_matrix(obs),"n_relative":len(obs),
            "strict_design":_matrix([r for r in obs if r["choice"]!="tie"]),
            "eligible_for_update":usable,"new_training_rows":len(obs) if usable else 0,
            "scores":{m:_score(rows,m) for m in TERMS},
            "warnings":["relative_only","no_gaze_data","small_single_reader_sample",
                        *(["excluded_from_training"] if frozen["purpose"]=="holdout" else [])]}
    if not fit:
        return report
    if not usable:
        raise ValueError("Fit only a completed training block with a relative response")
    obj={"format":PROFILE,**META,"status":"fitted","assessment_sha256":digest(report),
         "observations":[{k:r[k] for k in ("id","choice","qualified")} for r in rows],
         "models":_training(rows),"design":report["relative_design"],
         **{k:frozen[k] for k in ("pool_sha256","reserved_sha256","plan_sha256")}}
    return {**obj,"profile_sha256":digest(obj)}
