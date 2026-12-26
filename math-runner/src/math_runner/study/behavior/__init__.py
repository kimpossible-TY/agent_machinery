"""Opt-in v0.15 reader study. No dependencies, background collection or live scoring during reading."""
from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory

from ... import __version__
from .. import corpus
from .._compat import preserved_code
from .._publish import publish_new
from ..corpus.syntax import local_file
from ..._storage import require
from ..files import decode, digest, read
from ..._publish import json_bytes, publish_bytes, write

from ..receipt_transport import reader_transport

COMMANDS={
    "relation-compare":"Compare reviewed, evidence-bound goal relations between two presentations.",
    "behavior-plan":"Freeze target-finding, reason and preference trials and a standalone HTML reader.",
    "behavior-collect":"Open a one-shot receiver on loopback or, by request, for the owner's Tailnet iPhone.",
    "behavior-score":"Replay an exposure prefix and separate search, reasoning and preference outcomes.",
}
PLAN="math-reading-plan-v1"
HERE=Path(__file__).resolve().parent


def register(cmd,name):
    if name=="relation-compare":
        cmd.add_argument("--input",type=Path,required=True)
        return
    cmd.add_argument("--run",type=Path,required=True,help="New or frozen private study directory.")
    if name=="behavior-plan":
        cmd.add_argument("--seed",type=int,default=15031)
        cmd.add_argument("--form",type=int,default=0,help="One counterbalanced form from 0 to 11.")
        cmd.add_argument("--replay",action="store_true")
    else:
        cmd.add_argument("--expect-run-sha256",required=True)
        cmd.add_argument("--rehearsal",action="store_true",help="Use synthetic QA responses only.")
        if name=="behavior-collect":
            cmd.add_argument("--seconds",type=int,default=900,help="Expires after at most one hour.")
            cmd.add_argument("--tailnet-iphone",action="store_true",
                             help="Accept only the same owner's single online Tailnet iPhone over Tailscale.")
        else:
            cmd.add_argument("--answers",type=Path,required=True)


# v0.16 shares the transport with the article reader. Verify the exact previous
# protocol and the still-unchanged task, analysis and UI modules before replay.
# The issued plan pins TASK_015; CORE_015 tracks the unchanged analysis modules
# (the current metrics.py differs from the original issue only in its final blank line).
TASK_015 = "e57d8b02abf0a03814ced54eb87e7950f9f0d4ffcb6ac46edbe666f07e7c1848"
CORE_015 = "6f69cef929baa38e7e325df4f3e123dd3cc4132cd21b96e4111a642ea6b54a2a"


def _code(ignore=()):
    files=sorted([*HERE.glob("*.py"),HERE/"reader.html",HERE.parent/"search/metrics.py",
                  HERE.parent/"numeric.py",HERE.parent/"files.py",HERE.parent/"receipt_transport.py"])
    members = [(str(p.relative_to(HERE.parent)), digest(read(p))) for p in files if p.name not in ignore]
    return preserved_code(digest(members))


def protocol():
    return {"runner":__version__,"code":_code(),
            "format":PLAN,"scope":"one_reader","theme":"one_per_session","network":"loopback_or_tailnet_iphone"}


def reader_page(plan, *, legacy=False):
    from .observations import FORMAT
    clean={"fingerprint":plan["fingerprint"],"response":FORMAT,
           "max_events":plan["limits"]["max_events"],
           "trials":[{k:r[k] for k in ("id","phase","view")} for r in plan["trials"]]}
    # Neither the answer key, assignment labels nor counterfactual variants reach the browser.
    js=json.dumps(clean,ensure_ascii=True,allow_nan=False,separators=(",",":")).replace("<","\\u003c")
    template=local_file(HERE,"reader.html").decode()
    require(template.count("/*READER*/")==1,"Reader template changed")
    return reader_transport(template, "receipt", legacy=legacy).replace("/*READER*/",js).encode()


def materialize(seed,form,*,previous=False):
    from .design import make
    version=protocol()
    if previous:
        require(_code(("__init__.py","collector.py"))==CORE_015, "v0.15 analysis code changed")
        version.update(runner="0.15.0",code=TASK_015)
    desc={"format":PLAN,"protocol":version,**make(seed,form)}
    plan={**desc,"fingerprint":digest(desc)}
    return plan,reader_page(plan)


def restore(folder,expected):
    folder=corpus._directory(folder)
    plan=decode(local_file(folder,"plan.json",8<<20))
    require(plan["fingerprint"]==expected,"Wrong plan or reader build")
    is_v015 = plan["protocol"]["runner"] == "0.15.0"
    new,reader=materialize(plan["seed"],plan["form"],previous=is_v015)
    saved = local_file(folder, "reader.html")
    require(new["fingerprint"]==expected and json_bytes(new)==json_bytes(plan)
            and (saved == reader or (is_v015 and saved == reader_page(plan, legacy=True))),
            "Modified tasks, order, scores or reader")
    return plan,reader


def load(path):
    p=corpus._directory(path)
    return decode(local_file(p.parent,p.name,4<<20))


def _command(args):
    from . import analysis, design, relations
    name=args.study_command
    building=name=="behavior-plan"
    require(building!=bool(args.output),"Use --run alone to plan, otherwise provide a fresh --output")
    dest=corpus._directory(args.run if building else args.output)
    require(not dest.exists() and not dest.is_symlink(),"Choose a fresh study path")
    if building:
        plan,reader=materialize(args.seed,args.form)
        if args.replay:
            again,html=materialize(args.seed,args.form)
            require(json_bytes(again)==json_bytes(plan) and html==reader,"Planning replay differs")
        dest.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
        with TemporaryDirectory(dir=dest.parent,prefix=".reader-") as temp:
            scratch=Path(temp)
            write(scratch/"plan.json",json_bytes(plan))
            write(scratch/"reader.html",reader)
            require(plan["protocol"]==protocol() and not dest.exists(),"Plan changed during publication")
            publish_new(scratch,dest,"Plan changed during publication")
        return {"status":"frozen","run_sha256":plan["fingerprint"],"reader_sha256":digest(reader),
                "counts":plan["counts"],"independent_replay":args.replay,**design.STATUS}
    if name=="relation-compare":
        report={"format":"math-goal-difference-v1",**relations.compare(load(args.input)),**design.STATUS}
        summary={"status":"compared","complete_review":report["complete_review"],
                 "net_goal_bounds":report["change"]["net_goal_bounds"]}
    else:
        plan,reader=restore(args.run,args.expect_run_sha256)
        if name=="behavior-collect":
            from .collector import collect
            return {**collect(plan,reader,dest,args.seconds,args.rehearsal,args.tailnet_iphone),**design.STATUS}
        require(name=="behavior-score","Unexpected behavior command")
        report=analysis.score(plan,load(args.answers))
        require((report["origin"]=="rehearsal")==args.rehearsal, "Keep test data separate from reader data")
        summary={"status":"scored","origin":report["origin"],"exposed":report["exposed"],
                 "unseen":len(report["unseen"]),"plan_sha256":plan["fingerprint"],
                 "time_excluded_rows":sum(not r["time_eligible"] for r in report["trace"])}
    sig=digest(report)
    dest.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    publish_bytes(dest,json_bytes({**report,"fingerprint":sig}))
    return {**summary,"fingerprint":sig,**design.STATUS}


def command(args):
    try:
        return _command(args)
    except (KeyError,TypeError,AttributeError,IndexError,OverflowError,RecursionError) as exc:
        raise ValueError("Malformed study record") from exc
