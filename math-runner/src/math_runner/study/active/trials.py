"""Replayable one-article decisions. No server state is needed between rounds."""
from __future__ import annotations

from collections import Counter
from math import ceil

from .. import corpus, paths
from ..._storage import require
from ..files import digest
from ..._publish import json_bytes
from ..paths import events
from . import model, plans, proofs

STEP = "math-active-step-v1"
UPDATE = "math-active-update-v1"


def context(run,run_pin,review_path):
    run = corpus._directory(run)
    plan = plans.restore(run,run_pin)
    review = proofs.verify(run,plan,review_path)
    return run,plan,review


def groups(plan,review):
    ok = review["gates"]
    return {d["family"]:[model.prepare(c) for c in d["cards"] if ok[c["id"]]["ok"]]
            for d in plan["documents"] if d["partition"]=="learn" and ok[d["cards"][0]["id"]]["ok"]}


def advice(plan,review,w,counts):
    out = {}
    for d in plan["documents"]:
        family = d["family"]
        if d["partition"]=="holdout":
            out[family] = {"status":"withheld","choice":None}
            continue
        safe = [model.prepare(c) for c in d["cards"] if review["gates"][c["id"]]["ok"]]
        recommendation = model.recommend(w,safe,counts)
        # Even a strong prediction is for review, never an accepted change.
        key = recommendation["choice"]
        patch = next((c["patch"] for c in safe if c["id"]==key),None)
        out[family] = {**recommendation,"scope":d["partition"],"change":patch,
                       "alternative_ids":[c["id"] for c in safe if c["patch"]]}
    return out


def _settings(ctx,origin,policy,seconds,seed,protect):
    run,plan,review = ctx
    require(origin in ("reader","rehearsal") and policy in model.METHODS and type(protect) is bool
            and type(seconds) is int and 1<=seconds<=86400 and type(seed) is int and 0<=seed<2**31,
            "Choose a policy, a 31-bit seed and a positive budget of at most one day")
    return {"run":run.name,"plan":plan["fingerprint"],"review":review["name"],
            "review_sha256":review["sha256"],"origin":origin,"policy":policy,
            "budget_seconds":seconds,"seed":seed,"protect_controls":protect}


def _state():
    return {"posterior":model.PRIOR,"history":[],"charged":0,"support":{},"partial":0}


def decide(ctx,settings,state):
    _,plan,review = ctx
    w = state["posterior"]
    seen = {r["family"] for r in state["history"]}
    remaining = max(0,settings["budget_seconds"]-state["charged"])
    options = {k:v for k,v in groups(plan,review).items() if k not in seen}
    protect = settings["protect_controls"] and state["support"].get("original",0)<model.POLICY["min_controls"]
    draw = model.select(w,options,settings["policy"],settings["seed"]+len(seen),remaining,protect=protect)
    return plans.seal({"format":STEP,"settings":settings,"state":state,"available_seconds":remaining,
                       "round":1+len(seen),"draw":draw,"gates":review["gates"],
                       "recommendations":advice(plan,review,w,state["support"]),
                       "status":"selected" if draw else "no_unseen_affordable_family",**plans.STATUS})


def session(plan,step):
    require(step["draw"] is not None,"No further eligible presentation")
    view,html = plans.reader(plan,step["draw"]["id"])
    # Bind the receipt to the exact policy, budget, gates, order and prior.
    old = view["fingerprint"]
    new = digest([old,step["fingerprint"]])
    require(html.count(old.encode())==1,"Cannot bind receipt")
    return {**view,"fingerprint":new},html.replace(old.encode(),new.encode())


def _next(ctx,step,path):
    run,plan,review = ctx
    name = plans.pin(run,path)
    view,_ = session(plan,step)
    assessment = paths._record(view,path,step["settings"]["origin"]=="rehearsal")
    draw = step["draw"]
    family = draw["family"]
    variant = next(c for c in groups(plan,review)[family] if c["id"]==draw["id"])
    entry = next(e for e in plan["spec"]["entries"] if e["article"]["family"]==family)
    targets = [variant["patch"]["site"]] if variant["patch"] else entry["sites"]
    missing = set(assessment["not_observed"])
    legacy = plans.is_legacy(plan)
    if legacy:
        require(plans.restore(run,plan["fingerprint"])==plan,"Unrecognized legacy plan")
        exclusions = list(assessment["exclusions_from_model"])
    else:
        # Movement-prediction exclusions are budgeted for transition learning only.
        # A complete direct effort response remains usable even without a transition.
        exclusions = [
            reason for reason in assessment["exclusions_from_model"]
            if reason != "no_transition"
        ]
    if any(s["source"] in missing or s["target"] in missing for s in targets):
        exclusions.append("unseen_prerequisite_or_target_block")
    labels = assessment["effort"]
    axes = sum(v is not None for v in labels.values())
    if not axes:
        exclusions.append("no_direct_effort")
    state = step["state"]
    w = state["posterior"]
    counts = Counter(state["support"])
    if not exclusions:
        w = model.update(w,variant,labels)
        if axes==2:
            counts[variant["operation"]] += 1
    active = sum(assessment["ledger_ms"].get(k,0) for k in (
        "settled","move","fleeting","panel","reference","clipped","out_of_text"))
    cost = max(draw["seconds"],ceil(active/1000))
    summary = {"step":step["fingerprint"],"events":name,"events_sha256":assessment["events_sha256"],
               "family":family,"action":draw["id"],"operation":variant["operation"],
               "propensity":draw["propensity"],"arm":draw["arm"],"effort":labels,
               "active_proxy_ms":active,"reserved_seconds":draw["seconds"],"charged_seconds":cost,
               "exclusions":exclusions,"axes_used":0 if exclusions else axes}
    return {"posterior":w,"history":[*state["history"],summary],"support":dict(counts),
            "partial":state["partial"]+int(not exclusions and axes==1),
            "charged":state["charged"]+cost},assessment


def observe(ctx,step,path):
    _,plan,review = ctx
    state,assessment = _next(ctx,step,path)
    support = state["support"]
    return plans.seal({"format":UPDATE,"settings":step["settings"],"state":state,
        "assessment":assessment,"complete_topics":sum(support.values()),
        "remaining_seconds":max(0,step["settings"]["budget_seconds"]-state["charged"]),
        "overshoot_seconds":max(0,state["charged"]-step["settings"]["budget_seconds"]),
        "recommendations":advice(plan,review,state["posterior"],support),
        "status":"updated" if state["history"][-1]["axes_used"] else "descriptive_only",
        "posterior_scope":"local_study_only",**plans.STATUS})


def replay(path,expected,kind,origin):
    path = corpus._directory(path)
    obj = paths._load(path,12<<20)
    require(obj["format"]==kind and obj["fingerprint"]==expected,"Changed decision or receipt pin")
    cfg = obj["settings"]
    ctx = context(plans.sibling(path,cfg["run"]),cfg["plan"],plans.sibling(path,cfg["review"]))
    settings = _settings(ctx,origin,cfg["policy"],cfg["budget_seconds"],cfg["seed"],cfg["protect_controls"])
    require(json_bytes(settings)==json_bytes(cfg),"Different policy, review or observation origin")
    log = obj["state"]["history"]
    require(type(log) is list and len(log)<=48 and (kind==STEP or log),"Bad decision history")
    state = _state()
    for i,record in enumerate(log):
        action = decide(ctx,settings,state)
        require(action["fingerprint"]==record["step"],"Broken previous decision")
        events_path = plans.sibling(path,record["events"])
        if kind==UPDATE and i+1==len(log):
            fresh = observe(ctx,action,events_path)
            state = fresh["state"]
        else:
            state,_ = _next(ctx,action,events_path)
        require(json_bytes(record)==json_bytes(state["history"][-1]),"Changed observation")
    if kind==STEP:
        fresh = decide(ctx,settings,state)
    require(json_bytes(fresh)==json_bytes(obj),"Step does not replay")
    return ctx,fresh


def select(run,run_pin,review_path,origin,policy,seconds,seed,previous,previous_pin,protect=None):
    require(bool(previous)==bool(previous_pin),"Supply both the previous update and its pin")
    if previous is not None:
        plans.pin(corpus._directory(run),previous)
        ctx,update = replay(previous,previous_pin,UPDATE,origin)
        cfg = update["settings"]
        require(plans.pin(ctx[0],run)==cfg["run"] and run_pin==cfg["plan"]
                and plans.pin(ctx[0],review_path)==cfg["review"]
                and all(v is None or v==cfg[k] for k,v in (
                    ("policy",policy),("budget_seconds",seconds),("seed",seed),("protect_controls",protect))),
                "Do not change settings, reviews or the run within a study")
        return decide(ctx,cfg,update["state"])
    ctx = context(run,run_pin,review_path)
    cfg = _settings(ctx,origin,model.POLICY["production_default"] if policy is None else policy,
                    180 if seconds is None else seconds,17 if seed is None else seed,bool(protect))
    return decide(ctx,cfg,_state())
