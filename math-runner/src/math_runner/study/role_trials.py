"""Two fixed blocks of matched contrasts. No raw text or reader reasons in a plan."""
from __future__ import annotations

from collections import Counter
from math import fsum,log
from statistics import mean

from . import bayes, events, structure_model as sm, structure_profile as sp, role_model as rm
from .design_results import _weaker
from .feedback import RELATIVE, _rows
from .files import digest
from .event_scores import winner
from .measure import measure
from .numeric import spectrum
from .sentence_roles import NAMES
from .writing import label

POOL="math-reader-role-contrasts-v1"
PLAN="math-reader-role-plan-v1"


def display(q):
    return "$ "+q["equation"]+" $"


def body(q,side):
    mark=q[side]
    eq=display(q)
    words=mark["text"]
    if words is None:
        return eq
    return "\n".join((words,eq) if q["position"]=="before" else (eq,words))


def measurement(q,side,syntax):
    variant=q[side]
    name,word=variant["role"],variant["text"]
    text=q["stem"]+"\n\n"+body(q,side)
    end=len(text.splitlines())
    head={"source_sha256":digest(text.encode()),"lines":[3,end]}
    step={"id":"main","formula":display(q),"verbal":word if name=="narration" else None}
    spec={**head,"steps":[step],"rubric":q["topic"],"context":{"problem_latency":0.,"physical_intuition":0.}}
    rel={**head,"items":[],"links":[]}
    if word:
        rel["items"].append({"id":"comment","kind":name,"formula":None,"verbal":word})
        rel["links"].append(["comment","restates" if name=="narration" else "complements","main"])
    m=measure(text,syntax,f"3:{end}",steps=spec,relations=rel)
    return {k:m[k] for k in ("writing","structure","sentence_roles")}


def _check_pool(pool,base):
    if not isinstance(pool,dict) or set(pool)!={"training","holdout"}:
        raise ValueError("Provide separate training and holdout blocks")
    seen=set()
    pairs={}
    tasks=set(base["prior"]["tasks"])|set(base["prior"]["individual_rubrics"])
    tasks.update(s["topic"] for s in base["prior"].get("retired",[]))
    for group in ("training","holdout"):
        data=pool[group]
        if (not isinstance(data,dict) or set(data)!={"format","pairs"} or data["format"]!=POOL
                or not isinstance(data["pairs"],list) or len(data["pairs"])!=6):
            raise ValueError("Each block must contain all six contrasts exactly once")
        orientations={}
        for q in data["pairs"]:
            if (not isinstance(q,dict) or set(q)!={"a","b","topic","equation","stem","position"}
                    or not label(q["topic"]) or q["topic"] in tasks or q["position"] not in ("before","after")
                    or any(not isinstance(q[k],str) or not q[k].strip() or len(q[k])>1024
                           or len(q[k].splitlines())!=1 or q[k].strip()!=q[k] for k in ("stem","equation"))):
                raise ValueError("Use unique topics, single-line stems and single-line equations")
            tasks.add(q["topic"])
            for side in ("a","b"):
                mark=q[side]
                if (not isinstance(mark,dict) or set(mark)!={"role","text"} or mark["role"] not in rm.ARMS
                        or (mark["text"] is not None if mark["role"]=="bare" else
                            not isinstance(mark["text"],str) or not mark["text"].strip()
                            or len(mark["text"].splitlines())!=1 or len(mark["text"])>512)):
                    raise ValueError("Each side is a bare equation or one role with a sentence")
            a,b=q["a"]["role"],q["b"]["role"]
            pair=frozenset((a,b))
            if pair in orientations or a==b:
                raise ValueError("Repeat each distinct role pairing only in the other block")
            for field in ("equation","stem"):
                key=(field,"".join(q[field].split()))
                if key in seen:
                    raise ValueError("Reserve disjoint stems and equations")
                seen.add(key)
            orientations[pair]=(a,b,q["position"])
            if group=="holdout":
                u,v,s=pairs[pair]
                if (a,b)!=(v,u) or q["position"]==s:
                    raise ValueError("Counterbalance position and side in the second block")
        if group=="training":
            pairs=orientations
        if any(not 1<=sum(o[j]==k for o in orientations.values())<=2 for j in (0,1) for k in rm.ARMS):
            raise ValueError("Each role needs both A and B placements in a block")
        if sum(o[2]=="before" for o in orientations.values())!=3:
            raise ValueError("Balance before and after the display")


def _projection(probs):
    total=fsum(probs[k] for k in RELATIVE)
    if total<=0:
        raise ValueError("No relative probability")
    return {k:probs[k]/total for k in RELATIVE}


def _geometry(rows):
    return spectrum(rows,NAMES,include_null_space=True)


def plan(previous,pool,syntax,calibration=None):
    """Precommit to both blocks. Freeze all baseline predictions before the first answer."""
    base,models=sp.load_fit(previous)
    _check_pool(pool,base)
    f=rm.load_fit(calibration) if calibration is not None else None
    if f and (f["base_sha256"]!=digest(previous) or f["pool_sha256"]!=digest(pool)):
        raise ValueError("Use the original profile and the original reserved stimuli")
    seen=set(base["graphs"])
    seen.update(x[k] for x in base["prior"].get("retired",[]) for k in ("a","b"))
    bundles={}
    for batch,prefix in (("training","M"),("holdout","N")):
        selected=[]
        for i,q in enumerate(pool[batch]["pairs"],1):
            left,right=(measurement(q,k,syntax) for k in ("a","b"))
            a,b,z=rm.match(left,right)
            for side,p in (("a",a),("b",b)):
                if p["arm"]!=q[side]["role"] or p["passage"] in seen:
                    raise ValueError("Retired, repeated or incorrectly labeled role stimulus")
                seen.add(p["passage"])
            old=sm.forecast(models,sm.point(left),sm.point(right))["models"]["v06"]
            selected.append({"id":f"{prefix}{i:02}","a":a["passage"],"b":b["passage"],
                             "left":a["arm"],"right":b["arm"],"position":q["position"],
                             "equation":a["equation"],"context":a["context"],
                             "evidence":[a["roles_sha256"],b["roles_sha256"]],"delta":z,
                             "v07":_projection(old),"original_four_way":old})
        bundles[batch]=selected
    original=_freeze(previous,pool,bundles,None)
    if not f:
        return original
    if f["plan_sha256"]!=original["plan_sha256"]:
        raise ValueError("The original training plan has changed")
    return _freeze(previous,pool,bundles,calibration)


def _freeze(previous,pool,bundles,calibration):
    f=calibration["fit"] if calibration is not None else None
    group="holdout" if f else "training"
    key="N" if f else "M"
    selected=[dict(q) for q in bundles[group]]
    reserved=[q["equation"] for q in bundles["holdout"]]
    if f:
        for i,r in enumerate(f["observations"]):
            if any(r.get(k)!=bundles["training"][i][k] for k in ("id","a","b","left","right","equation")):
                raise ValueError("Calibration does not match the original training arms")
        if (f["reserved"]!=reserved or f["precommitted_sha256"]!=digest(selected)
                or any(x["equation"] in reserved for x in f["observations"])):
            raise ValueError("The held-out equations or their original forecasts changed")
        for q in selected:
            q["v08"]=rm.distribution(f["direction"],q["delta"])
    else:
        # Symmetric prior predictive baseline, not learned preferences.
        prior={"coefficients":[0.,0.,0.,log(.5)],"covariance":[
               [.75**2 if i==j and i<3 else 1. if i==j else 0. for j in range(4)] for i in range(4)]}
        for q in selected:
            q["v08"]=rm.distribution(prior,q["delta"])
    obj={"format":PLAN,**events.META,"status":"frozen","purpose":group,"prefix":key,
         "base_sha256":digest(previous),"pool_sha256":digest(pool),
         "calibration_sha256":digest(calibration) if f else None,
         "reserved":reserved,"precommitted_sha256":f["precommitted_sha256"] if f else digest(bundles["holdout"]),
         "terms":list(NAMES),"selected":selected,"potential":_geometry([q["delta"] for q in selected]),
         "prediction":"fitted" if f else "symmetric_prior",
         "warnings":["relative_only","controlled_sentences_only","no_individual_adoption_inference"]}
    return {**obj,"plan_sha256":digest(obj)}



def _score(rows,name):
    usable=[r for r in rows if r["choice"] in RELATIVE]
    strict=[r for r in usable if r["choice"] in ("A","B")]
    result={"n":len(usable),"strict_n":len(strict),"log_loss":None,"brier":None,
            "strict_log_loss":None,"strict_correct":0,"strict_undecided":0,
            "top_correct":0,"top_undecided":0}
    if usable:
        result["log_loss"]=mean(-log(max(r[name][r["choice"]],1e-15)) for r in usable)
        result["brier"]=mean(fsum((r[name][k]-int(k==r["choice"]))**2 for k in RELATIVE)
                             for r in usable)
        result["top_correct"]=sum(winner(r[name])==r["choice"] for r in usable)
        result["top_undecided"]=sum(winner(r[name])=="undecided" for r in usable)
    if strict:
        result["strict_log_loss"]=mean(-log(max(r[name][r["choice"]]/(r[name]["A"]+r[name]["B"]),1e-15))
                                       for r in strict)
        guesses=[winner({k:r[name][k] for k in ("A","B")}) for r in strict]
        result["strict_correct"]=sum(g==r["choice"] for g,r in zip(guesses,strict,strict=True))
        result["strict_undecided"]=guesses.count("undecided")
    return result


def finish(frozen,plan_doc,raw,*,qualified=None,close_after=None,fit=False):
    """The CLI regenerates frozen from both blocks, the stated reference, and the prior fit."""
    if (not isinstance(plan_doc,dict) or plan_doc.get("format")!=PLAN
            or plan_doc.get("plan_sha256")!=digest({k:v for k,v in plan_doc.items() if k!="plan_sha256"})
            or digest(plan_doc)!=digest(frozen)):
        raise ValueError("Use the unchanged plan, reference profile and full stimulus bank")
    answers=_rows(raw)
    if answers.keys()!={q["id"] for q in frozen["selected"]}:
        raise ValueError("Match all six question IDs, retaining unread suffixes as blanks")
    weak=_weaker(qualified,raw,answers)
    records=[]
    counts=Counter()
    for q in frozen["selected"]:
        y,secs=answers[q["id"]]
        counts[y]+=1
        records.append({**q,"choice":y,"seconds":secs,"qualified":q["id"] in weak})
    pending=counts.get("pending",0)
    if close_after is not None:
        events.closed_prefix({"observed":records,"counts":counts},close_after)
    complete=not pending or close_after is not None
    observations=[(r["delta"],r["choice"]) for r in records if r["choice"] in RELATIVE]
    design=_geometry([z for z,_ in observations])
    eligible=complete and frozen["purpose"]=="training" and bool(observations)
    warnings=["conditional_on_relative","short_controlled_examples","small_single_reader_sample"]
    if design["rank"]<len(NAMES):
        warnings.append("incomplete_role_span")
    if frozen["purpose"]=="holdout":
        warnings.append("excluded_from_training")
    report={"format":"math-reader-role-assessment-v1",**events.META,
            "status":"assessed" if complete else "incomplete","purpose":frozen["purpose"],
            "plan_sha256":frozen["plan_sha256"],"answers_sha256":digest(raw),
            "qualified_sha256":digest(qualified) if qualified is not None else None,
            "closed_after":close_after,"observed":records,"n_qualified":len(weak),
            "counts":dict(counts),"eligible_for_update":eligible,
            "n_relative":len(observations),"new_training_rows":len(observations) if eligible else 0,
            "relative_design":design,"strict_design":_geometry([z for z,y in observations if y!="tie"]),
            "prediction":frozen["prediction"],"scores":{k:_score(records,k) for k in ("v07","v08")},
            "warnings":warnings}
    if not fit:
        return report
    if not eligible:
        raise ValueError("Fit only a completed training block containing relative choices")
    keys=("id","a","b","left","right","equation","choice","qualified")
    data={k:frozen[k] for k in ("base_sha256","pool_sha256","precommitted_sha256","plan_sha256","reserved")}
    data.update(answers_sha256=digest(raw),assessment_sha256=digest(report),
                direction=bayes.fit("relative",NAMES,observations,.75),design=design,
                observations=[{k:r[k] for k in keys} for r in records if r["choice"]!="pending"],
                retired=[r["id"] for r in records if r["choice"]=="pending"])
    result={"format":rm.FORMAT,**events.META,"status":"fitted","fit":data,"fit_sha256":digest(data),
            "terms":list(NAMES),"n_relative":len(observations),"rank":design["rank"],
            "assessment_sha256":digest(report),"warnings":warnings}
    rm.load_fit(result)
    return result
