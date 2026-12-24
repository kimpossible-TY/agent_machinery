"""Freeze candidate sets, local before/after witnesses and the actual reader bytes."""
from __future__ import annotations

from copy import deepcopy
from math import ceil
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import re

from .._compat import active_protocol
from .._publish import publish_new
from .. import corpus, paths
from ..corpus.syntax import local_file
from ..corpus.verify import require
from ..files import decode, digest, read
from ..learning import _bytes, _write
from ..paths import article, events
from . import local, model

HERE = Path(__file__).resolve().parent
PLAN = "math-active-plan-v1"
STATUS = {"call_count":0,"advisory_only":True,"automatic_promotion":False,
          "source_edited":False,"authoring_changed":False,"gate_changed":False,
          "required_questions":0,"implicit_labels":False,"gaze_observed":False}


def protocol():
    files = sorted([*HERE.glob("*.py"),*paths.HERE.glob("*.py"),paths.HERE/"reader.html",
                    HERE.parent/"behavior/collector.py",HERE.parent/"files.py"])
    members = [(str(p.relative_to(HERE.parent)),digest(read(p))) for p in files]
    return {**active_protocol(members),
            "policy":model.POLICY,"unit":"one_presentation_per_family","behavior":"diagnostic_priority_only",
            "outcomes":"direct_optional_effort","budget":"seconds_and_attempts_per_family"}


def seal(body):
    require("fingerprint" not in body,"Object already sealed")
    return dict(body,fingerprint=digest(body))


def pin(root,path):
    p = corpus._directory(path)
    require(p.parent.resolve()==root.parent.resolve(),"Use sibling files in this study")
    return p.name


def sibling(root,name):
    require(type(name) is str and Path(name).name==name and name not in ("",".",".."),"Invalid local member")
    return corpus._directory(root.parent/name)


def publish(dest,files):
    dest = corpus._directory(dest)
    require(not dest.exists(),"Already exists")
    dest.parent.mkdir(parents=True,mode=0o700,exist_ok=True)
    with TemporaryDirectory(dir=dest.parent,prefix=".active-") as tmp:
        stage = Path(tmp)
        for name,data in files.items():
            require(Path(name).name==name and name not in (".","..",""),"Invalid artifact")
            _write(stage/name,data)
        require(not dest.exists() and not dest.is_symlink(),"Destination changed")
        publish_new(stage,dest,"Destination changed")


def evidence(path):
    """Replay the original sealed v0.16 sessions. Never trust editable score reports."""
    if path is None:
        return None,{}
    path = corpus._directory(path)
    spec = paths._load(path)
    require(set(spec)=={"format","sessions"} and spec["format"]==paths.MANIFEST
            and type(spec["sessions"]) is list and 1<=len(spec["sessions"])<=48,"Invalid evidence batch")
    reports = {}
    for item in spec["sessions"]:
        require(set(item)=={"run","plan_sha256","events","events_sha256"},"Use pinned v0.16 sessions")
        plan,_ = paths.restore(sibling(path,item["run"]),item["plan_sha256"])
        result = paths._record(plan,sibling(path,item["events"]),False)
        key = digest(plan["article"])
        require(key not in reports and result["events_sha256"]==item["events_sha256"],
                "Changed or duplicated evidence")
        reports[key] = result
    return {"study":path.parent.parent.name,"batch":path.name,"sha256":digest(spec)},reports


def _batch(ref):
    if ref is None:
        return None
    for n in ("study","batch"):
        require(type(ref[n]) is str and Path(ref[n]).name==ref[n] and ref[n] not in ("",".",".."),
                "Invalid evidence path")
    return corpus._directory(corpus.VALIDATION/ref["study"]/"state"/ref["batch"])


def _graph(book,original):
    # Figure input is locked to the original article by article.graph. Only the
    # already checked local text replacement may vary, never the illustration.
    graph = deepcopy(original)
    for node,b in zip(graph["nodes"],book["blocks"],strict=True):
        node["equation_lines"] = [i for i,line in enumerate(b["items"]) if line[0] in ("eq","tail")]
        node["block_sha256"] = digest(b)
    graph["original_content_sha256"] = original["content_sha256"]
    graph["content_sha256"] = digest([local._block_key(b) for b in book["blocks"]])
    return graph


def page(entry,card,context):
    base = entry["article"]
    book = local.apply(base,card["patch"])
    graph = _graph(book,article.graph(base))
    plan = seal({"format":"math-active-reader-v1","context":context,"action":card["id"],
                 "graph":graph,"article":book,"limits":dict(events.LIMITS)})
    settings = {"fingerprint":plan["fingerprint"],"format":events.FORMAT,
                "limits":plan["limits"],"dependencies":graph["dependencies"]}
    data = json.dumps(settings,ensure_ascii=True,separators=(",",":")).replace("<","\\u003c")
    template = local_file(paths.HERE,"reader.html").decode()
    require(all(template.count(t)==1 for t in ("/*PLAN*/","<!--NOTE-->")),"Broken reader")
    # In already escaped display math only. Preserve every other element verbatim.
    markup = re.sub(r'<div class="math line (?:eq|tail)">.*?</div>',
                    lambda m:re.sub(r"_\{([^{}<>]+)\}",r"<sub>\1</sub>",m[0]),article.render(book))
    template,markup = paths._display(template,markup)
    if card["operation"]=="recall":
        target = card["patch"]["evidence"]["from"]
        head,tag,rest = markup.partition(f'<section data-block="{target}">')
        block,close,tail = rest.partition("</section>")
        # The new equation is the first copy of this exact fact in this block.
        # Do not make the reminder an extra source formula in a later popover.
        start = '<div class="math line eq">'
        reference = card["patch"]["after"][0][1]
        matches = list(re.finditer(r'<div class="math line (?:eq|tail)">.*?</div>',block))
        idx = graph["nodes"][target]["equation_lines"].index(card["patch"]["site"]["at"])
        m = matches[idx]
        require(tag and close and m[0].startswith(start) and reference,"Missing local reminder")
        marked = m[0].replace(start,'<div class="math line eq reminder" aria-description="앞 식">',1)
        markup = head+tag+block[:m.start()]+marked+block[m.end():]+close+tail
        template = template.replace("parts[to].querySelectorAll('.line')","parts[to].querySelectorAll('.line:not(.reminder)')")
    template = template.replace("</style>", """
.math sub{font-size:.73em;line-height:0}
.math .accent{background:var(--soft);border-radius:.2em;box-shadow:0 0 0 .07em var(--soft)}
.reminder{color:var(--muted);font-size:.98em;margin-block:.45em .25em}
.reminder::before{content:"앞 식";font:500 .8rem system-ui,sans-serif;margin-right:.78em;color:var(--muted)}
</style>""",1)
    template = template.replace("평소처럼 편하게 읽어 줘.",
        "표현을 조금씩 다듬은 글 중 한 편이야. 평소처럼 편하게 읽어 줘.")
    template = template.replace("시선이나 터치 좌표는 수집하지 않아.",
        "시선이나 터치 좌표는 수집하지 않아. 끝에서 직접 표시한 수고만 이 실험의 글 선택에 반영해.")
    html = template.replace("/*PLAN*/",data).replace("<!--NOTE-->",markup).encode()
    require(len(html)<=2<<20,"Oversized presentation")
    return plan,html


def design(entry,key,patch):
    """Pre-observation proxies. They are not times or eye movements measured from the reader."""
    book = entry["article"]
    n = sum(len(t[1]) for b in book["blocks"] for t in b["items"] if t[0] in ("p","eq","tail"))
    sites = [patch["site"]] if patch else entry["sites"]
    index = {b["id"]:i for i,b in enumerate(book["blocks"])}
    between = max(index[s["source"]]-index[s["target"]]-1 for s in sites)
    extra = 0
    if patch:
        size = lambda items: sum(len(t[1].replace("~","")) for t in items)
        extra = max(0,size(patch["after"])-size(patch["before"]))
    return {"id":key,"family":book["family"],"operation":patch["operation"] if patch else "original",
            "load":min(1.,n/900),"extra":min(1.,extra/60),"distance":min(1.,between/3),
            "added_characters":extra,"seconds":entry["seconds"]+ceil(extra/8)}


def build(spec,batch=None,*,generator="evidence",limit=3,seed=17):
    from . import proofs
    local.validate_pool(spec)
    require(type(seed) is int and 0<=seed<2**31,"Choose a 31-bit seed")
    ref,reports = evidence(batch)
    config = {"format":PLAN,"protocol":protocol(),"spec":spec,"evidence":ref,
              "generator":generator,"limit":limit,"seed":seed,**STATUS}
    context = digest(config)
    docs,files = [],{}
    used = set()
    for i,entry in enumerate(spec["entries"]):
        base = entry["article"]
        key = digest(base)
        report = reports.get(key)
        if report:
            used.add(key)
        attempts,variants = local.generate(entry,report,limit,generator,seed+i)
        cards = []
        for j,variant in enumerate(variants):
            name = f"d{i+1:02d}v{j:02d}"
            card = {**design(entry,name,variant),"patch":variant}
            presentation,html = page(entry,card,context)
            typ = proofs.excerpt(entry,card)
            card.update(reader_pin=presentation["fingerprint"],html_sha256=digest(html),typ_sha256=digest(typ))
            files[name+".html"],files[name+".typ"] = html,typ
            cards.append(card)
        docs.append({"source_sha256":key,"partition":entry["partition"],"family":base["family"],
                     "attempts":attempts,"charged":len(attempts),"cards":cards,
                     "events_sha256":report["events_sha256"] if report else None})
        require(sum(map(len,files.values()))<=64<<20,"Split this pool into smaller studies")
    require(used==set(reports),"Every supplied earlier reading must match its exact diagnostic article")
    plan = seal({**config,"context":context,"documents":docs})
    files["plan.json"] = _bytes(plan)
    require(len(files["plan.json"])<=12<<20,"Plan too large")
    return plan,files


def restore(run,expected):
    run = corpus._directory(run)
    p = decode(local_file(run,"plan.json",12<<20))
    require(p["format"]==PLAN and p["fingerprint"]==expected and p["protocol"]==protocol(),
            "Stale or incorrect run pin")
    plan,files = build(p["spec"],_batch(p["evidence"]),generator=p["generator"],limit=p["limit"],seed=p["seed"])
    require(all(local_file(run,k,len(v))==v for k,v in files.items()),"Changed plan, source or variant")
    return plan


def cards(plan):
    for d,entry in zip(plan["documents"],plan["spec"]["entries"],strict=True):
        for card in d["cards"]:
            yield entry,card


def reader(plan,key):
    entry,card = next((a,c) for a,c in cards(plan) if c["id"]==key)
    view,html = page(entry,card,plan["context"])
    require(view["fingerprint"]==card["reader_pin"] and digest(html)==card["html_sha256"],"Reader changed")
    return view,html
