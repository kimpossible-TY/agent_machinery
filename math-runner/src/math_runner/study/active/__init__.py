"""Opt-in local reading designs. Never install rules or edit a manuscript."""
from __future__ import annotations

from pathlib import Path

from .. import corpus, paths
from ..._storage import require
from ..files import digest
from ..._publish import json_bytes, publish_bytes
from . import local, model, plans, proofs, trials

COMMANDS = {
    "active-plan":"Generate bounded, reversible local alternatives with the original kept.",
    "active-proof":"Compile light and dark Typst excerpts and create a blank review form.",
    "active-select":"Draw one safe, fresh article within a reading budget and log propensities.",
    "active-collect":"Serve a pinned, optional, task-free article and receive one explicit save.",
    "active-observe":"Replay the choice and update only directly reported effort within this study.",
    "active-benchmark":"Compare five sampling and three generation policies in paired synthetic worlds.",
}


def register(cmd,name):
    if name in ("active-plan","active-proof","active-select"):
        cmd.add_argument("--run",type=Path,required=True)
        if name!="active-plan":
            cmd.add_argument("--expect-run-sha256",required=True)
    if name=="active-plan":
        cmd.add_argument("--input",type=Path,required=True,help="Structured article pool under validation/NAME/state/")
        cmd.add_argument("--evidence",type=Path,help="Sealed earlier natural batch, diagnostic only.")
        cmd.add_argument("--generator",choices=local.GENERATORS,default="evidence")
        cmd.add_argument("--generation-budget",type=int,default=3,help="Attempt cap for each family.")
        cmd.add_argument("--seed",type=int,default=17)
        cmd.add_argument("--replay",action="store_true")
    if name=="active-select":
        cmd.add_argument("--review",type=Path,required=True)
        cmd.add_argument("--policy",choices=model.METHODS,help="Default random. Continue with the previous policy.")
        cmd.add_argument("--budget-seconds",type=int,help="Overall expected active reading time, initially 180.")
        cmd.add_argument("--seed",type=int)
        cmd.add_argument("--protect-controls",action="store_true",default=None,
                         help="Reserve 30 percentage points until two originals are fully rated.")
        cmd.add_argument("--previous",type=Path)
        cmd.add_argument("--expect-update-sha256")
    if name in ("active-collect","active-observe","active-select"):
        cmd.add_argument("--rehearsal",action="store_true",help="Keep synthetic responses separate.")
    if name in ("active-collect","active-observe"):
        cmd.add_argument("--step",type=Path,required=True)
        cmd.add_argument("--expect-step-sha256",required=True)
    if name=="active-collect":
        cmd.add_argument("--seconds",type=int,default=1800,help="Link expiry, never a reading timer.")
        cmd.add_argument("--tailnet-iphone",action="store_true")
    if name=="active-observe":
        cmd.add_argument("--events",type=Path,required=True)
    if name=="active-benchmark":
        cmd.add_argument("--seed",type=int,default=1700)
        cmd.add_argument("--trials",type=int,default=32)
        cmd.add_argument("--budget-seconds",type=int,default=360)


def _command(args):
    name = args.study_command
    build = name=="active-plan"
    require(build!=bool(args.output),"Use --run to create a plan, otherwise choose a new --output")
    dest = corpus._directory(args.run if build else args.output)
    require(not dest.exists(),"Choose a fresh destination")
    if build:
        spec = paths._load(args.input,4<<20)
        options = dict(generator=args.generator,limit=args.generation_budget,seed=args.seed)
        plan,files = plans.build(spec,args.evidence,**options)
        if args.replay:
            p,f = plans.build(spec,args.evidence,**options)
            require(json_bytes(p)==json_bytes(plan) and f==files,"Generation replay differs")
        plans.publish(dest,files)
        return {"status":"frozen","run_sha256":plan["fingerprint"],"replayed":args.replay,
                "families":len(plan["documents"]),"cards":sum(1 for _ in plans.cards(plan)),
                "attempts":sum(d["charged"] for d in plan["documents"])}
    if name=="active-proof":
        run = corpus._directory(args.run)
        plans.pin(dest,run)
        info = proofs.compile_all(run,plans.restore(run,args.expect_run_sha256),dest)
        failed = sum(any(v["result"]!="compiled" for v in r["themes"].values()) for r in info["cards"].values())
        return {"status":"review_required","cards":len(info["cards"]),"failed_cards":failed,
                "proof_sha256":info["fingerprint"]}
    if name=="active-benchmark":
        from . import benchmark
        data = benchmark.run(args.seed,args.trials,args.budget_seconds)
        out = {"trials":args.trials,"simulated":True,"default":model.POLICY["production_default"]}
    elif name=="active-select":
        plans.pin(dest,args.run)
        data = trials.select(args.run,args.expect_run_sha256,args.review,
                "rehearsal" if args.rehearsal else "reader",args.policy,args.budget_seconds,
                args.seed,args.previous,args.expect_update_sha256,args.protect_controls)
        out = {"step_sha256":data["fingerprint"],"round":data["round"],"origin":data["settings"]["origin"],
               "eligible":data["draw"]["eligible_count"] if data["draw"] else 0}
    else:
        plans.pin(dest,args.step)
        ctx,step = trials.replay(args.step,args.expect_step_sha256,trials.STEP,
                                 "rehearsal" if args.rehearsal else "reader")
        if name=="active-collect":
            from ..behavior.collector import collect
            from ..paths.events import check_session
            view,html = trials.session(ctx[1],step)
            return collect(view,html,dest,args.seconds,args.rehearsal,args.tailnet_iphone,
                           check_session=check_session)
        require(name=="active-observe","Unknown active command")
        data = trials.observe(ctx,step,args.events)
        out = {"update_sha256":data["fingerprint"],"complete_topics":data["complete_topics"],
               "origin":data["settings"]["origin"],"remaining_seconds":data["remaining_seconds"],
               "axes_used":data["state"]["history"][-1]["axes_used"]}
    raw = json_bytes(data)
    require(len(raw)<=64<<20,"Study output too large")
    dest.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    publish_bytes(dest,raw)
    return {"status":data["status"],"sha256":digest(raw),**out}


def command(args):
    try:
        return {**_command(args),**plans.STATUS}
    except (KeyError,TypeError,IndexError,AttributeError,UnicodeError,RecursionError,
            StopIteration,OverflowError,ZeroDivisionError) as exc:
        raise ValueError("Malformed active study or incomplete evidence") from exc
