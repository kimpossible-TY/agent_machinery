"""Bounded, duration-coded viewport records. A visible region is never a fixation."""
from __future__ import annotations

from collections import Counter, defaultdict
from statistics import median

from . import STATUS
from ..corpus.verify import require
from ..files import digest

FORMAT = "math-natural-intervals-v1"
ASSESSMENT = "math-natural-assessment-v1"
LIMITS = {"settle_ms":180, "min_still_ms":400, "min_overlap_pct":50, "movement_pct":25,
          "idle_ms":45000, "gap_ms":1250, "max_intervals":3000, "max_layouts":24,
          "max_ms":7200000}
BREAKS = ("away","gap","scale","reflow","suspended","outside")
LABELS = ("low","some","high",None)
LEVELS = ("mental","visual")


def integer(x,lo,hi):
    return type(x) is int and lo<=x<=hi


def _layout(g,n):
    require(type(g) is dict and set(g)=={"width","height","boxes","overflow"} and
            integer(g["width"],100,50000) and integer(g["height"],100,1000000)
            and type(g["boxes"]) is list and len(g["boxes"])==n
            and type(g["overflow"]) is list and all(integer(i,0,n-1) for i in g["overflow"])
            and g["overflow"]==sorted(set(g["overflow"])), "Invalid document geometry")
    stop = 0
    for pair in g["boxes"]:
        require(type(pair) is list and len(pair)==2 and integer(pair[0],stop,g["height"]-1)
                and integer(pair[1],pair[0]+1,g["height"]),"Overlapping or inverted blocks")
        stop = pair[1]


def validate(plan,record):
    require(type(record) is dict and set(record)=={
        "format","origin","plan_sha256","theme","prior","finish","elapsed_ms",
        "layouts","intervals","effort"} and record["format"]==FORMAT and
        record["plan_sha256"]==plan["fingerprint"] and record["origin"] in ("reader","rehearsal")
        and record["theme"] in ("light","dark") and record["prior"] in ("new_tab","seen","unknown")
        and record["finish"] in ("toolbar","footer","limit") and integer(record["elapsed_ms"],1,LIMITS["max_ms"]),
        "Expected an explicit natural reading record for this exact article")
    effort = record["effort"]
    require(type(effort) is dict and set(effort)==set(LEVELS)
            and all(t in LABELS for t in effort.values()),"Effort can only be supplied directly or left blank")
    sizes,rows = record["layouts"],record["intervals"]
    count = len(plan["graph"]["nodes"])
    require(type(sizes) is list and len(sizes)<=LIMITS["max_layouts"] and type(rows) is list
            and 0<len(rows)<=LIMITS["max_intervals"], "Incomplete or excessive interval data")
    for size in sizes:
        _layout(size,count)
    total = 0
    previous = active_link = None
    for v in rows:
        require(type(v) is list and 2<=len(v)<=5 and type(v[0]) is str
                and integer(v[1],1,LIMITS["max_ms"]), "Expected positive integer interval durations")
        kind,ms,*data = v
        total += ms
        if kind=="view":
            require(len(data)==3 and integer(data[0],0,len(sizes)-1),"Unknown layout")
            extent = sizes[data[0]]["height"]
            require(integer(data[1],0,extent-1) and integer(data[2],1,50000)
                    and data[1]+data[2]<=extent, "Viewport outside document")
        elif kind in ("reference","panel"):
            require(len(data)==2 and all(integer(i,0,count-1) for i in data)
                    and data[1] in plan["graph"]["links"][data[0]],"Unbound formula recall")
            if kind=="panel":
                require(active_link==data,"Unbound panel continuation")
            else:
                active_link = data
        else:
            require(not data and kind in (*BREAKS,"move"), "Unrecognized trace data")
        if kind in ("view","move","outside","suspended"):
            active_link = None
        require(previous!=(kind,data),"Merge adjacent identical intervals")
        previous = (kind,data)
    require(total==record["elapsed_ms"], "Intervals do not conserve elapsed time")


def _areas(boxes,y,h,pct):
    visible = []
    for i,(a,b) in enumerate(boxes):
        overlap = max(0,min(y+h,b)-max(y,a))
        if 100*overlap>=pct*min(h,b-a):
            visible.append(i)
    # Nearest block to the geometric center among substantially displayed blocks.
    def distance(i):
        a,b = boxes[i]
        mid = 2*y+h
        return max(2*a-mid,mid-2*b,0),abs(a+b-mid),i
    return visible,min(visible,key=distance,default=None)


def _process(plan,record,limits):
    graph = plan["graph"]
    nodes = graph["nodes"]
    n = len(nodes)
    per_block = [{"id":r["id"],"source_sha256":r["block_sha256"],"visible_ms":0,
                  "entries":0,"reentries":0,"returns_with_link":0} for r in nodes]
    events = record["intervals"]
    layouts = record["layouts"]
    totals = Counter()
    windows,transitions,references,motion = [],[],[],[]
    last = None
    previous_direction = "start"
    seen,onscreen,ever = set(),set(),set()
    interrupted = True
    episode = -1
    for ix,(kind,duration,*args) in enumerate(events):
        if kind=="reference":
            source,target = args
            references.append({"event":ix,"from":source,"to":target,"open_ms":duration})
        elif kind=="panel":
            references[-1]["open_ms"] += duration
        if kind!="view":
            totals[kind] += duration
            if kind!="move" or duration>=limits["idle_ms"]:
                interrupted = True
            continue
        index,y,h = args
        g = layouts[index]
        if last and index!=last["layout"]:
            interrupted = True
        if duration<limits["min_still_ms"]:
            totals["fleeting"] += duration
            continue
        visible,center = _areas(g["boxes"],y,h,limits["min_overlap_pct"])
        if not visible or any(i in g["overflow"] for i in visible):
            totals["out_of_text" if not visible else "clipped"] += duration
            interrupted = True
            continue
        usable = min(duration,limits["idle_ms"])
        totals["settled"] += usable
        totals["uncertain_tail"] += duration-usable
        if interrupted or (last and index!=last["layout"]):
            last = None
            previous_direction = "start"
            onscreen,seen = set(),set()
            episode += 1
        new_entries = set(visible)-onscreen
        returned = new_entries & seen
        for i in visible:
            bucket = per_block[i]
            bucket["visible_ms"] += usable
            bucket["entries"] += int(i in new_entries)
            bucket["reentries"] += int(i in returned)
        ever.update(visible)
        seen.update(visible)
        onscreen = set(visible)
        window = {"event":ix,"episode":episode,"layout":index,"visible":visible,"anchor":center,
                  "reappeared":sorted(returned),"top":y,"height":h,"ms":usable}
        windows.append(window)
        if last is not None:
            delta = y-last["top"]
            avg_h = (h+last["height"])/2
            # Suppress oscillation at a boundary. Small increments can accumulate.
            if abs(delta)*100>=limits["movement_pct"]*avg_h:
                direction = "forward" if delta>0 else "back"
                src = last["anchor"]
                move = {"start_event":last["event"],"end_event":ix,"delta_css":delta,
                        "viewports":abs(delta)/avg_h,"direction":direction}
                motion.append(move)
                if (center-src)*delta>0:
                    linked = center in graph["dependencies"][src]
                    if linked and center in returned:
                        per_block[center]["returns_with_link"] += 1
                    transitions.append({**move,"episode":episode,"from":src,"to":center,
                        "source_ms":last["hold"],"previous_direction":previous_direction,
                        "dependency":linked,"reentry":center in returned})
                    previous_direction = direction
                last = {**window,"hold":usable}
            elif center==last["anchor"]:
                last["hold"] += usable
        else:
            last = {**window,"hold":usable}
        interrupted = duration>usable
    require(sum(totals.values())==record["elapsed_ms"],"Timing ledger error")
    backwards = [m for m in motion if m["direction"]=="back"]
    pairs = [t for t in transitions if t["dependency"] and t["reentry"]]
    return {"blocks_observed":len(ever),"not_observed":[r["id"] for i,r in enumerate(nodes) if i not in ever],
            "episodes":episode+1,"blocks":per_block,"ledger_ms":dict(totals),
            "windows":windows,"movements":motion,"transitions":transitions,"references":references,
            "metrics":{"settled_ms":totals["settled"],"upward_moves":len(backwards),
                "upward_viewports":sum(m["viewports"] for m in backwards) if motion else None,
                "forward_viewports":sum(m["viewports"] for m in motion if m["direction"]=="forward") if motion else None,
                "reentries":sum(v["reentries"] for v in per_block),
                "dependency_returns":len(pairs),"reference_opens":len(references),
                "moving_ms":totals["move"],"panel_ms":totals["reference"]+totals["panel"],
                "adjacent_anchor_transitions":len(transitions),
                "typical_window_ms":median(w["ms"] for w in windows) if windows else None}}


def check_session(plan,record):
    validate(plan,record)
    return _process(plan,record,LIMITS)["blocks_observed"]


def assess(plan,record):
    validate(plan,record)
    result = _process(plan,record,LIMITS)
    sensitivity = {}
    for label,changes in (("shorter_stops",{"min_still_ms":250}),("longer_stops",{"min_still_ms":800}),
                          ("smaller_moves",{"movement_pct":15}),("larger_moves",{"movement_pct":40}),
                          ("shorter_cap",{"idle_ms":20000}),("longer_cap",{"idle_ms":90000})):
        alt = _process(plan,record,{**LIMITS,**changes})
        sensitivity[label] = {"overrides":changes,"blocks_observed":alt["blocks_observed"],**alt["metrics"]}
    exclusions = []
    if plan["graph"]["exposure_history"]!="new_family":
        exclusions.append("familiar_or_unknown_family")
    if record["prior"]!="new_tab":
        exclusions.append("earlier_or_uncertain_exposure")
    if record["finish"]=="toolbar":
        exclusions.append("early_stop")
    if record["finish"]=="limit":
        exclusions.append("truncated_capture")
    if any(g["overflow"] for g in record["layouts"]):
        exclusions.append("overflow")
    if not result["transitions"]:
        exclusions.append("no_transition")
    return {"format":ASSESSMENT,"plan_sha256":plan["fingerprint"],"events_sha256":digest(record),
            "article_sha256":plan["graph"]["content_sha256"],"origin":record["origin"],
            "prior":record["prior"],"theme":record["theme"],"finish":record["finish"],
            "history":plan["graph"]["exposure_history"],
            "elapsed_ms":record["elapsed_ms"],"effort":dict(record["effort"]),
            "effort_source":"optional_reader_labels" if record["origin"]=="reader" else "rehearsal_only",
            "exclusions_from_model":exclusions, "sensitivity":sensitivity,
            "trace_sha256":digest([record[k] for k in ("layouts","intervals")]),
            "edge_exposures":_exposures(plan,record,result),
            "reader_goal":None,"interpretation":"viewport_only","standalone_model":"not_fitted",
            **result,**STATUS}


def _exposures(plan,record,result):
    """Declared block relationships, page geometry and voluntary lookups stay distinct."""
    windows = result["windows"]
    boxes = [g["boxes"] for g in record["layouts"]]
    windows_by_node = defaultdict(set)
    for j,w in enumerate(windows):
        for i in w["visible"]:
            windows_by_node[i].add(j)
    opened = Counter((o["from"],o["to"]) for o in result["references"])
    returned = Counter((t["from"],t["to"]) for t in result["transitions"] if t["reentry"])
    output = []
    for edge in plan["graph"]["source_edges"]:
        i,k = edge["from"],edge["to"]
        shown = windows_by_node[i]
        both = shown & windows_by_node[k]
        gaps = []
        heights = Counter()
        for j in shown:
            w = windows[j]
            heights[w["layout"]] = max(heights[w["layout"]],w["height"])
        for layout in sorted(heights):
            px = boxes[layout][i][0]-boxes[layout][k][1]
            gaps.append({"layout":layout,"gap_css":px,"gap_in_tallest_view":px/heights[layout]})
        output.append({**edge, "source_windows":len(shown),"joint_windows":len(both),
                       "joint_ms":sum(windows[j]["ms"] for j in both) if shown else None,
                       "page_gaps":gaps,"returns":returned[i,k],
                       "explicit_opens":opened[i,k] if edge["recall_link"] else None})
    return output
