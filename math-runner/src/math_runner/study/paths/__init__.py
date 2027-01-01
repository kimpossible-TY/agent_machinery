"""Voluntary continuous reading. No quiz, response key, gate modification or implicit collection."""
from __future__ import annotations

import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from ... import __version__
from .. import corpus
from .._compat import preserved_code
from .._publish import publish_new
from ..corpus.syntax import local_file
from ..._storage import require
from ..files import decode, digest, read
from ..receipt_transport import reader_transport
from ..._publish import json_bytes, publish_bytes, write

HERE = Path(__file__).resolve().parent
PLAN = "math-natural-plan-v1"
MANIFEST = "math-natural-batch-v1"

COMMANDS = {
    "path-plan": "Freeze an uninterrupted, task-free reading page and its document graph.",
    "path-collect": "Accept one consented viewport record locally or from your own Tailnet iPhone.",
    "path-score": "Check a natural reading record and summarize exposure, returns and optional effort.",
    "path-evaluate": "Compare held-out next-region models only if independent evidence is sufficient.",
}
STATUS = {"call_count":0, "gate_changed":False, "authoring_changed":False, "training_updates":0,
          "advisory_only":True, "gaze_observed":False, "cognitive_state_inferred":False,
          "required_questions":0, "automatic_promotion":False}


def register(cmd,name):
    if name=="path-evaluate":
        cmd.add_argument("--input",type=Path,required=True,help="Pinned list of reading sessions.")
    else:
        cmd.add_argument("--run",type=Path,required=True,help="Private study directory under validation/NAME/state/.")
    if name=="path-plan":
        cmd.add_argument("--input",type=Path,help="Local structured article. Defaults to the supplied note.")
        cmd.add_argument("--replay",action="store_true")
        return
    cmd.add_argument("--rehearsal",action="store_true",help="Use only simulated records for QA.")
    if name!="path-evaluate":
        cmd.add_argument("--expect-run-sha256",required=True)
    if name=="path-score":
        cmd.add_argument("--events",type=Path,required=True)
    if name=="path-collect":
        cmd.add_argument("--seconds",type=int,default=1800)
        cmd.add_argument("--tailnet-iphone",action="store_true")


# First v0.16 pilot pages are immutable. Only the page builder in this file
# changed after the pilot froze. Pin every other member independently as well.
PILOT_CODE = "ea00cc5437954c1692d5150495a0e8255fb6aec83d7629dcd09312b271c64e42"
PILOT_CORE = "af88e50fa8ceae119812b1f04d1d1f260851a4ad3545b9b1dd87cdd8ed1b7a92"
DEADLINE_CORE = "45f2a1b5c0ae2a8cc35aec9fb0b115fb82d2696ba93101b403535ea57d002f4c"
BALANCED_CODE = "f6069bf6f540e7321239f75594db2054319818ee54b510433cf60705572f76f7"


def reader_template(*,archived=False):
    template=local_file(HERE,"reader.html").decode()
    if archived:
        # Rebuild the issued bytes, including the original tab classification.
        check="    if(!prior&&performance.getEntriesByType('navigation')[0]?.type!=='navigate')return 'unknown';\n"
        require(template.count(check)==1,"Changed reader navigation policy")
        template=template.replace(check,"")
    return template


def protocol(*,pilot=False,previous=False):
    files = sorted([*HERE.glob("*.py"),HERE/"reader.html",HERE.parent/"behavior/collector.py",
                    HERE.parent/"files.py",HERE.parent/"receipt_transport.py"])
    members = [(str(p.relative_to(HERE.parent)),digest(read(p))) for p in files]
    scope = {"mode":"natural_reading", "network":"one_explicit_receipt","identification":"no_personal_id"}
    if pilot or previous:
        historical=[(name,digest(reader_template(archived=True).encode()) if name=="paths/reader.html" else sha)
                    for name,sha in members if name!="paths/__init__.py"]
        require(preserved_code(digest(historical)) in (PILOT_CORE,DEADLINE_CORE),
                "Pilot scoring, display template or collection code changed")
        if pilot:
            return {"runner":"0.16.0","code":PILOT_CODE,**scope}
        return {"runner":"0.16.0","code":BALANCED_CODE,"layout":"balanced_math_v2",**scope}
    return {"runner":__version__,"code":digest(members),"layout":"balanced_math_v2",**scope}


def _display(template,markup):
    # Keep the operator with the next term. Allow a long line to break at
    # the other spaces before falling back to a horizontally scrollable token.
    def group(m):
        line = m[2].replace("　⇒　","　⇒&nbsp;").replace(" = "," =&nbsp;")
        return m[1]+line+m[3]
    markup = re.sub(r'(<div class="math line (?:eq|tail)">)(.*?)(</div>)',group,markup)
    css = ".line{white-space:normal;overflow-wrap:normal;text-wrap:balance}\n"
    return template.replace("</style>",css+"</style>",1),markup


def materialize(source=None,*,pilot=False,previous=False):
    from . import article, events, sequence
    book = article.example() if source is None else source
    graph = article.graph(book)
    body = {"format":PLAN, "protocol":protocol(pilot=pilot,previous=previous), "article":book, "graph":graph,
            "limits":dict(events.LIMITS), "evaluation":dict(sequence.POLICY), **STATUS}
    plan = dict(body,fingerprint=digest(body))
    settings = {"fingerprint":plan["fingerprint"],"format":events.FORMAT,
                "limits":plan["limits"], "dependencies":graph["dependencies"]}
    data = json.dumps(settings,ensure_ascii=True,separators=(",",":")).replace("<","\\u003c")
    template = reader_transport(reader_template(archived=pilot or previous), "payload")
    require(all(template.count(t)==1 for t in ("/*PLAN*/","<!--NOTE-->")), "Broken template")
    markup = article.render(book)
    if not pilot:
        template,markup = _display(template,markup)
    html = template.replace("/*PLAN*/",data).replace("<!--NOTE-->",markup).encode()
    require(len(html)<=2<<20, "Article too large")
    return plan,html


def restore(run,pin):
    run = corpus._directory(run)
    plan = decode(local_file(run,"plan.json",4<<20))
    pilot = plan["protocol"]["code"]==PILOT_CODE
    previous = plan["protocol"]["code"]==BALANCED_CODE
    require(plan["format"]==PLAN and plan["fingerprint"]==pin
            and plan["protocol"]==protocol(pilot=pilot,previous=previous),
            "Incorrect or stale reader pin")
    expected,html = materialize(plan["article"],pilot=pilot,previous=previous)
    require(json_bytes(plan)==json_bytes(expected) and local_file(run,"reader.html",2<<20)==html,
            "Changed article, graph, policy or display")
    return plan,html


def _load(path,limit=1<<20):
    path = corpus._directory(path)
    return decode(local_file(path.parent,path.name,limit))


def _publish(plan,html,target):
    target.parent.mkdir(parents=True,mode=0o700,exist_ok=True)
    with TemporaryDirectory(dir=target.parent,prefix=".article-") as tmp:
        stage = Path(tmp)
        write(stage/"plan.json",json_bytes(plan))
        write(stage/"reader.html",html)
        pilot = plan["protocol"]["code"]==PILOT_CODE
        require(not target.exists() and not target.is_symlink() and plan["protocol"]==protocol(pilot=pilot),
                "Destination or code changed")
        publish_new(stage,target,"Destination or code changed")


def _record(plan,path,simulation):
    from . import events
    session = _load(path,262144)
    require(session["origin"]==("rehearsal" if simulation else "reader"),"Wrong session origin")
    return events.assess(plan,session)


def _dataset(path,simulation):
    from . import sequence
    spec = _load(path)
    require(set(spec)=={"format","sessions"} and spec["format"]==MANIFEST
            and type(spec["sessions"]) is list and 0<len(spec["sessions"])<=256,"Invalid path batch")
    results = []
    for row in spec["sessions"]:
        require(set(row)=={"run","events","plan_sha256","events_sha256"} and
                all(isinstance(s,str) and s for s in row.values()) and
                all(Path(row[k]).name==row[k] and row[k] not in (".","..") for k in ("run","events")),
                "Use pinned sibling paths in the same study")
        plan,_ = restore(path.parent/row["run"],row["plan_sha256"])
        report = _record(plan,path.parent/row["events"],simulation)
        require(report["events_sha256"]==row["events_sha256"],"Session changed")
        results.append((plan,report))
    return {**sequence.evaluate(results),"manifest_sha256":digest(spec)}


def _command(args):
    from . import events
    name = args.study_command
    building = name=="path-plan"
    require(building!=bool(args.output),"Use --run alone to plan, otherwise choose a fresh --output")
    dest = corpus._directory(args.run if building else args.output)
    require(not dest.exists() and not dest.is_symlink(),"Choose a fresh local destination")
    if building:
        source = _load(args.input) if args.input else None
        if args.input:
            require(source is not None,"Article cannot be null")
        plan,html = materialize(source)
        if args.replay:
            p,h = materialize(source)
            require(json_bytes(p)==json_bytes(plan) and h==html,"Reader reproduction differs")
        _publish(plan,html,dest)
        return {"status":"frozen","run_sha256":plan["fingerprint"],"reader_sha256":digest(html),
                "blocks":len(plan["article"]["blocks"]),"replayed":args.replay,**STATUS}
    if name=="path-evaluate":
        report = _dataset(args.input,args.rehearsal)
        summary = {"status":report["status"],"sessions":report["sessions"],"families":report["families"],
                   "fitted_folds":report["fitted_folds"]}
    else:
        plan,html = restore(args.run,args.expect_run_sha256)
        if name=="path-collect":
            from ..behavior.collector import collect
            return {**collect(plan,html,dest,args.seconds,args.rehearsal,args.tailnet_iphone,
                              check_session=events.check_session),**STATUS}
        require(name=="path-score","Unexpected path command")
        report = _record(plan,args.events,args.rehearsal)
        summary = {"status":"assessed","blocks_observed":report["blocks_observed"],
                   "transitions":len(report["transitions"]),"model":"descriptive_only"}
    sig = digest(report)
    dest.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    publish_bytes(dest,json_bytes({**report,"fingerprint":sig}))
    return {**summary,"origin":report["origin"],"fingerprint":sig,**STATUS}


def command(args):
    try:
        return _command(args)
    except (KeyError,TypeError,AttributeError,IndexError,OverflowError,RecursionError,UnicodeError) as exc:
        raise ValueError("Malformed natural reading data") from exc
