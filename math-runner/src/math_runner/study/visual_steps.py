"""Inspect the ink at reviewed mathematical sites. No gaze, algebra or color perception model."""
from __future__ import annotations

from collections import defaultdict
from math import ceil, hypot
import re

from .files import digest
from .._subprocess import run
from .visual_search import FORMAT, META, _center, _overlap

KINDS=("cancel_factors","opposite_terms","zero_term","transpose","distribute","collect","correspond")
FORMS=("strike","color","underline","brace","arrow","box")
RESOLUTION=1800
MIN_PIXELS=3
TOLERANCE=12
ID=re.compile(r"[\w.-]{1,64}")


def _page(data,number):
    ppm=run(["pdftoppm","-f",str(number),"-l",str(number),"-singlefile",
              "-scale-to",str(RESOLUTION),"-"],data,"Cannot rasterize this PDF page",
              limit=(RESOLUTION+1)*(RESOLUTION+1)*3+128)
    header=re.match(rb"P6\s+(\d{1,5})\s+(\d{1,5})\s+255\n",ppm)
    if not header:
        raise ValueError("Expected a binary RGB page from pdftoppm")
    w,h=map(int,header.groups())
    pixels=ppm[header.end():]
    if min(w,h)<1 or max(w,h)>RESOLUTION+1 or len(pixels)!=w*h*3:
        raise ValueError("Invalid RGB raster size")
    return w,h,pixels


def _sample(image,size,rect,inks,budget):
    w,h,pixels=image
    sx,sy=w/size["width_pt"],h/size["height_pt"]
    x,y=int(rect[0]*sx),int(rect[1]*sy)
    r,b=min(w,ceil(rect[2]*sx)),min(h,ceil(rect[3]*sy))
    budget[0]-=(r-x)*(b-y)*len(inks)
    if budget[0]<0:
        raise ValueError("Use a smaller set of term rectangles")
    counts={}
    for ink in inks:
        red,green,blue=bytes.fromhex(ink[1:])
        count=0
        for row in range(y,b):
            for i in range(3*(row*w+x),3*(row*w+r),3):
                if (abs(pixels[i]-red)<=TOLERANCE and abs(pixels[i+1]-green)<=TOLERANCE
                        and abs(pixels[i+2]-blue)<=TOLERANCE):
                    count+=1
        counts[ink]=count
    return counts


def _ids(values,terms,empty=False):
    if (not isinstance(values,list) or len(values)>32 or not (empty or values)
            or not all(isinstance(k,str) and k in terms for k in values)
            or len(set(values))!=len(values)):
        raise ValueError("Use distinct, reviewed term IDs")
    return set(values)


def _validate(step,terms):
    if (not isinstance(step,dict) or set(step)!={"id","kind","basis","candidates","groups"}
            or not isinstance(step["id"],str) or not ID.fullmatch(step["id"])
            or step["kind"] not in KINDS or not isinstance(step["groups"],list)
            or not 1<=len(step["groups"])<=8):
        raise ValueError("Identify a reviewed operation, its candidates and one to eight groups")
    kind=step["kind"]
    candidates=_ids(step["candidates"],terms)
    basis=set() if step["basis"] is None else _ids([step["basis"]],terms)
    used=set()
    seen=set()
    origins=set()
    for g in step["groups"]:
        if (not isinstance(g,dict) or set(g)!={"origins","targets","form","ink"}
                or g["form"] not in FORMS or not isinstance(g["ink"],str)
                or not re.fullmatch(r"#[0-9A-Fa-f]{6}",g["ink"])):
            raise ValueError("Use an RGB ink and a reviewed form for each group")
        start=_ids(g["origins"],terms,empty=True)
        end=_ids(g["targets"],terms)
        if end-candidates or end & seen or start & (origins|candidates):
            raise ValueError("Keep origins distinct and targets inside the candidate set")
        a,b=len(start),len(end)
        if kind in ("zero_term","cancel_factors","opposite_terms"):
            if a or b!=(1 if kind=="zero_term" else 2) or g["form"]!="strike":
                raise ValueError("Mark a single zero contribution or both cancelling sites")
        elif (not a or (kind=="transpose" and (a,b)!=(1,1))
              or (kind=="distribute" and (a!=1 or b<2)) or (kind=="collect" and (a<2 or b!=1))):
            raise ValueError("Check the number of origins and destinations for this operation")
        origins.update(start)
        seen.update(end)
        used.add(g["ink"].lower())
    if basis & (origins|candidates):
        raise ValueError("Cite the premise separately from the affected terms")
    sites=sorted(origins|candidates)
    for i,k in enumerate(sites):
        a=terms[k]
        for j in sites[:i]:
            b=terms[j]
            if (max(a["source"]["start"],b["source"]["start"])<min(a["source"]["end"],b["source"]["end"])
                    or a["page"]==b["page"] and _overlap(a["box_pt"],b["box_pt"])):
                raise ValueError("Overlapping sites cannot isolate the ink. Use distinct term bounds")
    return sites,used


def _distance(a,b):
    if a["page"]!=b["page"]:
        return None
    x,y=_center(a["box_pt"])
    u,v=_center(b["box_pt"])
    return hypot(x-u,y-v)


def _group(g,step,terms,observed):
    ink=g["ink"].lower()
    src,dst=g["origins"],g["targets"]
    sites=src+dst
    pool=step["candidates"]
    counts={k:observed[k][ink] for k in src+pool}
    hit=[k for k in sites if counts[k]>=MIN_PIXELS]
    complete=len(hit)==len(sites)
    # The cue can only exclude a distractor if it is visible at *every* necessary
    # occurrence. Even a weak trace of the ink at a distractor is kept ambiguous.
    others=[k for k in pool if k not in dst]
    left=[k for k in others if not complete or counts[k]>0]
    advice=[]
    if not complete:
        advice.append("partial_cue" if any(counts[k] for k in sites) else "no_direct_ink")
    if complete and left:
        advice.append("shared_ink")
    if any(0<n<MIN_PIXELS for n in counts.values()):
        advice.append("inspect_faint_ink")
    distances=[{"from":a,"to":b,"center_pt":_distance(terms[a],terms[b])} for a in src for b in dst]
    if len({terms[k]["page"] for k in sites})>1:
        advice.append("review_page_turn")
    return {**g,"ink_pixels":counts,"covered":hit,"complete":complete,
            "other_sites":others,"ambiguous_sites":left,"separations":distances,"advice":advice}


def inspect(steps,links,doc,data):
    if not isinstance(steps,list) or not 1<=len(steps)<=32 or not data or digest(data)!=doc[0]["sha256"]:
        raise ValueError("Use the original PDF bytes for 1 to 32 reviewed operations")
    terms={r["id"]:r["term"] for r in links}
    pending=defaultdict(lambda:defaultdict(set))
    ids=set()
    for step in steps:
        sites,inks=_validate(step,terms)
        if step["id"] in ids:
            raise ValueError("Duplicate operation ID")
        ids.add(step["id"])
        for k in sites:
            pending[terms[k]["page"]][k].update(inks)
    if len(pending)>8:
        raise ValueError("Review at most eight pages per ink sample")
    observed={}
    budget=[8_000_000]
    for page,queries in pending.items():
        image=_page(data,page)
        size=doc[0]["pages"][page-1]
        for k,inks in queries.items():
            observed[k]=_sample(image,size,terms[k]["box_pt"],inks,budget)
    rows=[]
    for step in steps:
        basis=step["basis"]
        groups=[_group(g,step,terms,observed) for g in step["groups"]]
        advice=[]
        if not basis and step["kind"] in ("cancel_factors","zero_term"):
            advice.append("check_condition")
        if basis and any(terms[basis]["page"]!=terms[k]["page"] for g in groups for k in g["targets"]):
            advice.append("check_condition_page")
        rows.append({**step,"groups":groups,"advice":advice})
    return {"format":"math-operation-ink-v1","reviewed_steps_sha256":digest(steps),
            "rendered_words_sha256":digest([[word for _,word in page] for page in doc[1]]),
            "resolution":RESOLUTION,"channel_tolerance":TOLERANCE,"minimum_pixels":MIN_PIXELS,
            "symbol_shapes_verified":False,"algebra_verified":False,"candidate_sets_reviewed":True,
            "steps":rows}


def _readout(report):
    if not isinstance(report,dict):
        raise ValueError("Use a saved visual measurement")
    entry=report.get("visual_search",report)
    if (not isinstance(entry,dict) or entry.get("format")!=FORMAT or
            entry.get("measurement_sha256")!=digest({k:v for k,v in entry.items() if k!="measurement_sha256"})
            or entry.get("status")!="reviewed_links" or not isinstance(entry.get("operations"),dict)
            or not entry["operations"].get("rendered_words_sha256")):
        raise ValueError("Use intact measurements with reviewed operations")
    return entry


def compare(before,after):
    """Paired visual control. The same expression, candidate set, ink request and premises."""
    try:
        return _compare(_readout(before),_readout(after))
    except (KeyError,TypeError,IndexError,AttributeError) as exc:
        raise ValueError("Check the paired operation reports") from exc


def _compare(a,b):
    def signature(doc):
        links={r["id"]:(r["term"]["source"],r["term"]["word_digest"],r["mode"],r["role"],
                        r["note"]["word_digest"] if r["note"] else None) for r in doc["links"]}
        config={k:v for k,v in doc["operations"].items() if k!="steps"}
        return digest([doc["source_sha256"],doc["lines"],config,links])
    if signature(a)!=signature(b):
        raise ValueError("Compare the same source, reviewed sites, rendered words and ink specification")
    rows=[]
    for u,v in zip(a["operations"]["steps"],b["operations"]["steps"],strict=True):
        groups=[]
        for x,y in zip(u["groups"],v["groups"],strict=True):
            def summary(g):
                return {"covered":len(g["covered"]),"remaining":len(g["ambiguous_sites"]),
                        "advice":g["advice"],"separation_pt":[r["center_pt"] for r in g["separations"]]}
            p,q=summary(x),summary(y)
            groups.append({"origins":x["origins"],"targets":x["targets"],"others":len(x["other_sites"]),
                           "before":p,"after":q,"fewer_ambiguous_sites":p["remaining"]-q["remaining"]})
        rows.append({"id":u["id"],"kind":u["kind"],"groups":groups,"basis":u["basis"],
                     "before_advice":u["advice"],"after_advice":v["advice"]})
    return {"format":"math-visual-comparison-v1",**META,"status":"compared",
            "before_sha256":a["measurement_sha256"],"after_sha256":b["measurement_sha256"],
            "matched_sha256":signature(a),"metric":"other_reviewed_sites_not_excluded_by_ink",
            "steps":rows,"causal_effect_measured":False}
