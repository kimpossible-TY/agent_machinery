"""Verify a frozen design, score reader feedback, then (only on request) extend the fit."""
from __future__ import annotations

from collections import Counter

from . import design_audit as da, discrimination as de, events
from . import structure_model as sm, structure_profile as sp
from .feedback import RELATIVE, _rows
from .files import digest


def replay(plan,profile,corpus,pool):
    """A self-consistent file hash alone cannot authenticate a modified forecast."""
    if (not isinstance(plan,dict) or plan.get("format")!=da.PLAN
            or plan.get("plan_sha256")!=digest({k:v for k,v in plan.items() if k!="plan_sha256"})
            or type(plan.get("selected_count")) is not int):
        raise ValueError("Use an intact frozen design")
    original = da.audit(profile,corpus,pool,count=plan["selected_count"],prefix=plan.get("prefix"),
                        seed=plan.get("seed"),purpose=plan.get("purpose"),
                        balance_order=plan.get("balance_order",False))
    if original["plan_sha256"]!=plan["plan_sha256"]:
        raise ValueError("Cannot reproduce the design from this profile, corpus and pool")


def _weaker(qualified,raw,answers):
    if qualified is None:
        return {}
    if (not isinstance(qualified,dict) or qualified.get("answers_sha256")!=digest(raw)
            or not isinstance(qualified.get("qualified"),dict)
            or any(k not in answers or side not in ("A","B") or answers[k][0]!=side
                   for k,side in qualified["qualified"].items())):
        raise ValueError("Bind each weaker relative choice to the CSV and its selected side")
    return qualified["qualified"]


def _agreement(records,profile):
    earlier = {s["id"]:s["choice"] for s in profile["fit"]["prior"]["selections"]}
    usable = []
    for r in records:
        ref = earlier[r["source_id"]]
        aligned = {"A":"B","B":"A"}.get(r["choice"],r["choice"])
        if ref in de.OUTCOMES and aligned in de.OUTCOMES:
            usable.append((ref,aligned))
    return {"comparable":len(usable),"matched":sum(a==b for a,b in usable),
            "strict_both":sum(a in ("A","B") and b in ("A","B") for a,b in usable),
            "opposed":sum({a,b}=={"A","B"} for a,b in usable)}


def assess(plan,raw,*,profile,corpus,pool,qualified=None,close_after=None):
    """Identification here is for the reader's relative design, before regularization."""
    replay(plan,profile,corpus,pool)
    answers = _rows(raw)
    if answers.keys()!={q["id"] for q in plan["selected"]}:
        raise ValueError("Answer each planned id once, leaving any unread suffix blank")
    weak = _weaker(qualified,raw,answers)
    matrix = list(plan["training_matrix"])
    before = after = plan["before"]
    train = plan["purpose"]=="training"
    observed,trials = [],[]
    for q in plan["selected"]:
        y,secs = answers[q["id"]]
        prev = after["rank"]
        if y in de.OUTCOMES:
            trials.append({"models":q["models"],"choice":y})
        included = train and y in RELATIVE
        if included:
            matrix.append(q["delta"])
            after = da.geometry(matrix)
        observed.append({"id":q["id"],"source_id":q["source_id"],"choice":y,"seconds":secs,
                         "qualified":q["id"] in weak,"direction_row":included,
                         "rank_gain":after["rank"]-prev,"rank_after":after["rank"]})
    counts = dict(Counter(r["choice"] for r in observed))
    pending = counts.get("pending",0)
    if close_after is not None:
        events.closed_prefix({"observed":observed,"counts":counts},close_after)
    complete = not pending or close_after is not None
    warnings = ["conditional_on_decision","rank_is_not_precision"]
    if not train:
        warnings.append("excluded_from_training")
    if plan["purpose"]=="retest":
        warnings.append("previously_observed_reversed_pair")
    return {"format":"math-reader-design-assessment-v1",**events.META,
            "status":"assessed" if complete else "incomplete","purpose":plan["purpose"],
            "eligible_for_update":train and complete,"plan_sha256":plan["plan_sha256"],
            "profile_sha256":digest(profile),"answers_sha256":digest(raw),
            "qualified_sha256":digest(qualified) if qualified is not None else None,
            "closed_after":close_after,"retired_count":pending if close_after else 0,
            "observed":observed,"counts":counts,"n_qualified":len(weak),"n_scored":len(trials),
            "n_relative":sum(r["choice"] in RELATIVE for r in observed),
            "new_design_rows":after["rows"]-before["rows"],"rank_gain":after["rank"]-before["rank"],
            "before":before,"after":after,"potential_rank":plan["if_all_relative"]["rank"],
            "scores":sm.compare(trials),"warnings":warnings,
            "agreement":_agreement(observed,profile) if plan["purpose"]=="retest" else None}


def _anchors(fit,models,records,rows,individual):
    prior = fit["prior"]
    paired = {h:r["writing"] for h,r in records.items() if h not in prior["individual_hashes"]}
    anchors = events.individuals(individual,paired)
    if anchors[2]!=prior["individual_hashes"] or anchors[1].get("rubrics",[])!=prior["individual_rubrics"]:
        raise ValueError("Use the original individual calibration")
    def resolve(record):
        entry = records[record["passage_sha256"]]
        if digest(record)!=digest(entry["writing"]):
            raise ValueError("Individual evidence changed")
        return sm.point(entry)
    obs,_,_ = events.individuals(individual,paired,project=resolve)
    scale = models["direction"]["prior_sd"]
    if digest(sm.fit(rows,scale,obs))!=digest(models):
        raise ValueError("Original labels and evidence must reproduce every previous model")
    return paired,anchors,scale


def update(profile,corpus,pool,plan,raw,*,individual=None,qualified=None,close_after=None):
    """Never mix retests or held-out responses into the training history."""
    report = assess(plan,raw,profile=profile,corpus=corpus,pool=pool,
                    qualified=qualified,close_after=close_after)
    if not report["eligible_for_update"]:
        raise ValueError("Update only a completed training design or explicitly close its unread suffix")
    fit,models,records,rows = da.restore(profile,corpus)
    paired,anchors,scale = _anchors(fit,models,records,rows,individual)
    prior = fit["prior"]
    selections = list(prior["selections"])
    retired = list(prior.get("retired",[]))
    extra = dict(fit.get(da.ADDED,{}))
    weak = dict(fit["qualified"])
    for q,r in zip(plan["selected"],report["observed"],strict=True):
        pair = {k:q[k] for k in ("id","topic","a","b")}
        if r["choice"]=="pending":
            retired.append(pair)
            continue
        selections.append({**pair,"choice":r["choice"]})
        if r["qualified"]:
            weak[q["id"]] = r["choice"]
        for h in (q["a"],q["b"]):
            extra[h] = records[h] = plan["records"][h]
            paired[h] = records[h]["writing"]
    stamp = {k:report[k] for k in ("purpose","plan_sha256","answers_sha256","qualified_sha256",
                                   "closed_after","counts","rank_gain","new_design_rows")}
    stamp.update(previous_sha256=digest(profile),assessment_sha256=digest(report),prefix=plan["prefix"])
    base = events.fit_profile(selections,paired,scale,anchors,{"rounds":[stamp]})
    base["fit"]["retired"] = retired
    base["fit_sha256"] = digest(base["fit"])
    new = sp.profile(base,{"format":sp.CORPUS,"by_passage":records},individual)
    new["fit"].update(qualified=weak,design_rounds=[*fit.get("design_rounds",[]),stamp],
                      additional_measurements=extra)
    new.update(previous_sha256=digest(profile),fit_sha256=digest(new["fit"]),n_qualified=len(weak),
               assessment_sha256=digest(report),rank_gain=report["rank_gain"],
               design_rank=report["after"]["rank"],new_design_rows=report["new_design_rows"])
    new["warnings"] = [v for v in new["warnings"] if v!="no_new_reader_validation"]
    new["warnings"] += ["targeted_training_design","cross_validation_is_retrospective","rank_is_not_precision"]
    if retired:
        new["warnings"].append("reader_stopped_early")
    _,_,_,refit_rows = da.restore(new,corpus)
    if da.geometry(da.matrix_of(refit_rows))!=report["after"]:
        raise ValueError("Actual design and refitted design disagree")
    return new
