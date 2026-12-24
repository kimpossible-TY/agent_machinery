"""Inspectable PDF geometry for reviewed term/explanation pairs. No inferred gaze."""
from __future__ import annotations

from collections import Counter
from math import hypot, isfinite
import re
from statistics import median
from unicodedata import normalize

from .._reader_preferences import VISUAL_POLICY
from .files import digest
from .sentence_roles import NAMES

FORMAT = VISUAL_POLICY
MAP = "math-visual-links-v1"
MODES = ("bare", "prose", "mannot_cetz")
META = {"advisory_only": True, "call_count": 0, "gate_changed": False,
        "eye_movements_measured": False, "reading_time_measured": False,
        "source_correspondence_verified": False}


def _center(b):
    return ((b[0]+b[2])/2, (b[1]+b[3])/2)


def _gap(a, b):
    return hypot(max(0, a[0]-b[2], b[0]-a[2]), max(0, a[1]-b[3], b[1]-a[3]))


def _overlap(a, b):
    return min(a[2],b[2])>max(a[0],b[0]) and min(a[3],b[3])>max(a[1],b[1])


def _crosses(start, end, rect):
    """Positive-length segment through the *interior* of a word rectangle."""
    lo,hi=0.,1.
    for i in (0,1):
        x,d=start[i],end[i]-start[i]
        if d==0:
            if not rect[i]<x<rect[i+2]:
                return False
        else:
            a,b=(rect[i]-x)/d,(rect[i+2]-x)/d
            lo,hi=max(lo,min(a,b)),min(hi,max(a,b))
            if lo>=hi:
                return False
    return start!=end


def _union(boxes):
    return [f(b[i] for b in boxes) for i,f in enumerate((min,min,max,max))]


def _text_key(text):
    return "".join(normalize("NFKC",text).split())


def _location(raw, scope, key):
    lo,hi=scope
    if isinstance(key,str) and key.strip():
        frag=key.encode()
        a=raw.find(frag,lo,hi)
        if a<0 or raw.find(frag,a+1,hi)>=0:
            raise ValueError("Use a unique literal or two source byte offsets")
        b=a+len(frag)
    elif isinstance(key,list) and len(key)==2 and all(type(v) is int for v in key):
        a,b=key
    else:
        raise ValueError("Provide a source fragment or [start,end] in UTF-8 bytes")
    if not lo<=a<b<=hi or not raw[a:b].decode().strip():
        raise ValueError("Anchor falls outside the selected source")
    return {"start":a, "end":b, "line":1+raw.count(b"\n",0,a), "end_line":1+raw.count(b"\n",0,b-1),
            "sha256":digest(raw[a:b])}


def find_words(page, text, candidates=None):
    """Exact visible words, with harmless differences in whitespace and ligatures."""
    key=_text_key(text)
    if not key or len(key)>2048:
        raise ValueError("A short visible label is required")
    ids=list(candidates) if candidates is not None else list(range(1,len(page)+1))
    parts=[_text_key(page[j-1][1]) for j in ids]
    hits=[]
    for i,part in enumerate(parts):
        if not part or not key.startswith(part):
            continue
        pos=0
        for k in range(i,min(i+128,len(ids))):
            if not parts[k] or not key.startswith(parts[k],pos):
                break
            pos+=len(parts[k])
            if pos==len(key):
                hits.append(ids[i:k+1])
                break
        if len(hits)>1:
            break
    if len(hits)!=1:
        raise ValueError("Expected unique PDF wording. Check page, spelling or explicit word IDs")
    return hits[0]


def _endpoint(obj, raw, record, doc, is_term):
    if (not isinstance(obj,dict) or set(obj) not in ({"source","page","words"},{"source","page","box"},
                                                    {"source","page","words","rendered_sha256"})
            or is_term and "rendered_sha256" in obj):
        raise ValueError("An endpoint needs a source, page and PDF word IDs or marker bounds")
    p=obj["page"]
    if type(p) is not int or not 1<=p<=len(doc[1]):
        raise ValueError("Page outside PDF")
    loc=_location(raw, record["writing"]["bytes"], obj["source"])
    if is_term:
        found=[n["evidence"] for n in record["structure"]["nodes"] if n["kind"]=="equation"
               and n["evidence"]["start"]<=loc["start"]<loc["end"]<=n["evidence"]["end"]]
        if len(found)!=1:
            raise ValueError("A term must belong to a single selected equation")
    page=doc[1][p-1]
    size=doc[0]["pages"][p-1]
    literal=raw[loc["start"]:loc["end"]].decode()
    if "box" in obj:
        b=obj["box"]
        if (not is_term or not isinstance(b,list) or len(b)!=4
                or not all(type(v) in (int,float) and -1e7<v<1e7 and isfinite(v) for v in b)):
            raise ValueError("Only terms accept finite marker bounds")
        ids=[j for j,(rect,_) in enumerate(page,1) if _overlap(rect,b)]
        basis="reviewed_marker"
    else:
        ids=obj["words"]
        if ids=="auto":
            ids=find_words(page,literal)
        if not (isinstance(ids,list) and 1<=len(ids)<=128
                and all(type(i) is int and 1<=i<=len(page) for i in ids)
                and len(set(ids))==len(ids)):
            raise ValueError("Use distinct one-based PDF word IDs on this page")
        b=_union([page[j-1][0] for j in ids])
        basis="reviewed_words"
    if (not 1<=len(ids)<=128 or not 0<=b[0]<b[2]<=size["width_pt"]
            or not 0<=b[1]<b[3]<=size["height_pt"]):
        raise ValueError("No PDF words at the term or invalid page bounds")
    label="".join(page[j-1][1] for j in ids)
    if "rendered_sha256" in obj:
        if digest(_text_key(label).encode())!=obj["rendered_sha256"]:
            raise ValueError("Changed rendered label")
        basis="reviewed_rendering"
    elif not is_term and _text_key(label)!=_text_key(literal):
        raise ValueError("The PDF explanation words must match the cited source text")
    return {"source":loc, "basis":basis, "page":p, "box_pt":list(b), "word_ids":ids,
            "word_digest":digest([page[j-1][1] for j in ids]),
            "equation_sha256":found[0]["sha256"] if is_term else None}


def _link(item,raw,record,doc):
    if (not isinstance(item,dict) or set(item)!={"id","mode","role","term","note"}
            or not isinstance(item["id"],str) or not re.fullmatch(r"[\w.-]{1,64}",item["id"])
            or item["mode"] not in MODES):
        raise ValueError("A visual link needs an ID, mode, role, term and optional note")
    bare=item["mode"]=="bare"
    if (bare and (item["role"] is not None or item["note"] is not None)
            or not bare and (item["role"] not in (*NAMES,"interpretation","motivation") or item["note"] is None)):
        raise ValueError("Only a bare formula omits its role and note")
    term=_endpoint(item["term"],raw,record,doc,True)
    note=None if bare else _endpoint(item["note"],raw,record,doc,False)
    if note:
        a,b=term["source"],note["source"]
        if (max(a["start"],b["start"])<min(a["end"],b["end"])
                or term["page"]==note["page"] and set(term["word_ids"]) & set(note["word_ids"])):
            raise ValueError("A term and its note need distinct evidence")
    return {"id":item["id"],"mode":item["mode"],"role":item["role"],"term":term,"note":note}


def geometry(link,others,doc):
    """A missing explanation has no search distance. Page changes have no planar distance."""
    term,note=link["term"],link["note"]
    out={"status":"bare","pages_apart":None,"center_pt":None,"edge_gap_pt":None,
         "dx_pt":None,"dy_pt":None,"center_page_widths":None,"center_word_heights":None,
         "intervening_words":None,"competing_terms":None,"overlap":None,"advice":[]}
    if note is None:
        return out
    n=term["page"]
    out["pages_apart"]=abs(note["page"]-n)
    if out["pages_apart"]:
        return {**out,"status":"different_pages","advice":["review_page_turn"]}
    page=doc[1][n-1]
    a,b=term["box_pt"],note["box_pt"]
    u,v=_center(a),_center(b)
    dx,dy=v[0]-u[0],v[1]-u[1]
    d=hypot(dx,dy)
    excluded=set(term["word_ids"]+note["word_ids"])
    crossed=sum(_crosses(u,v,box) for j,(box,_) in enumerate(page,1) if j not in excluded)
    competitors={tuple(other["term"]["box_pt"]) for other in others
                 if other["term"]["page"]==n and other["term"]["box_pt"]!=a
                 and _gap(other["term"]["box_pt"],b)<_gap(a,b)}
    heights=[page[j-1][0][3]-page[j-1][0][1] for j in note["word_ids"]]
    unit=median(heights)
    if unit<=0:
        raise ValueError("Invalid PDF label height")
    overlap=_overlap(a,b)
    return {**out,"status":"same_page","dx_pt":dx,"dy_pt":dy,"center_pt":d,
            "edge_gap_pt":_gap(a,b),"center_page_widths":d/doc[0]["pages"][n-1]["width_pt"],
            "center_word_heights":d/unit,"intervening_words":crossed,"overlap":overlap,
            "competing_terms":len(competitors),
            "advice":[key for flag,key in ((overlap,"inspect_overlap"),(crossed,"check_intervening_text"),
                                           (competitors,"check_target_identity")) if flag]}


def inspect(raw,record,doc,spec=None,*,pdf_bytes=None):
    pdf,pages=doc
    if record["source_sha256"]!=digest(raw) or record["structure"]["source_sha256"]!=digest(raw):
        raise ValueError("Use the source that was measured")
    head={"source_sha256":record["source_sha256"],"lines":record["lines"],"pdf_sha256":pdf["sha256"]}
    result={"format":FORMAT,**META,**head,"map_sha256":digest(spec) if spec is not None else None,
            "status":"unmapped","links":[],"units":"PDF points from top left"}
    if spec is None:
        if sum(len(p) for p in pages)>100000:
            raise ValueError("Use a reviewed link map for a large PDF")
        result["template"]={"format":MAP,**head,"links":[]}
        result["index"]=[{"page":i,"words":[{"id":j,"box_pt":box,"text_sha256":digest(t.encode())}
                                  for j,(box,t) in enumerate(page,1)]} for i,page in enumerate(pages,1)]
    else:
        if (not isinstance(spec,dict) or set(spec)-{"operations"} not in ({"format","links",*head},{"format","links","status",*head})
                or spec.get("status","bound")!="bound"
                or spec.get("format")!=MAP or any(digest(spec[k])!=digest(v) for k,v in head.items())
                or not isinstance(spec.get("links"),list) or not 1<=len(spec["links"])<=256):
            raise ValueError("Bind 1 to 256 visual links to the original PDF, source and lines")
        links=[_link(obj,raw,record,doc) for obj in spec["links"]]
        if len({x["id"] for x in links})!=len(links):
            raise ValueError("Duplicate visual link ID")
        result["status"]="reviewed_links"
        for item in links:
            g=geometry(item,links,doc)
            result["links"].append({**item,"geometry":g})
        if "operations" in spec:
            from . import visual_steps
            result["operations"]=visual_steps.inspect(spec["operations"],links,doc,pdf_bytes)
    measured=result["links"]
    result["counts"]=dict(Counter(item["geometry"]["status"] for item in measured))
    result["advice"]=dict(Counter(a for item in measured for a in item["geometry"]["advice"]))
    return {**result,"measurement_sha256":digest(result)}



def bind(raw,record,doc,selectors,markers,*,pdf_bytes=None):
    """Resolve a small reviewed recipe to a private map. Never run Typst or trust a guessed target."""
    extra={}
    if isinstance(selectors,dict) and set(selectors)=={"links","operations"}:
        extra["operations"]=selectors["operations"]
        selectors=selectors["links"]
    if not isinstance(selectors,list) or not 1<=len(selectors)<=256:
        raise ValueError("Provide 1 to 256 visual link selectors")
    if not isinstance(markers,list) or len(markers)>20000:
        raise ValueError("Expected an array of mannot markers")
    entries={}
    for m in markers:
        if (not isinstance(m,dict) or set(m)!={"tag","page","box"} or
                not isinstance(m["tag"],str) or not m["tag"] or m["tag"] in entries):
            raise ValueError("Export unique mannot tags, pages and boxes from one document")
        entries[m["tag"]]=m

    def resolve(obj,term_page=None):
        is_term=term_page is None
        if isinstance(obj,str) and not is_term:
            obj={"source":obj,"page":term_page,"words":"auto"}
        if not isinstance(obj,dict) or "source" not in obj:
            raise ValueError("Identify a visual source span")
        obj=dict(obj)
        if "marker" in obj:
            mark=obj.pop("marker")
            if (not is_term or not isinstance(mark,str) or mark not in entries or set(obj)!={"source"}):
                raise ValueError("Use one known marker for the term")
            obj.update(page=entries[mark]["page"],box=entries[mark]["box"])
        if "visible" in obj:
            visible=obj.pop("visible")
            if is_term or not isinstance(visible,str) or not visible.strip():
                raise ValueError("Expected the visible wording of a formatted label")
            obj["rendered_sha256"]=digest(_text_key(visible).encode())
            if obj.get("words")=="auto":
                p=obj.get("page")
                if type(p) is not int or not 1<=p<=len(doc[1]):
                    raise ValueError("Use a valid PDF page")
                obj["words"]=find_words(doc[1][p-1],visible)
        elif "rendered_sha256" in obj:
            raise ValueError("Review the rendered label before binding")
        ep=_endpoint(obj,raw,record,doc,is_term)
        obj["source"]=[ep["source"]["start"],ep["source"]["end"]]
        if "words" in obj:
            obj["words"]=ep["word_ids"]
        return obj

    output={"status":"bound","format":MAP,"source_sha256":record["source_sha256"],
            "pdf_sha256":doc[0]["sha256"],"lines":record["lines"],"links":[]}
    for selector in selectors:
        if not isinstance(selector,dict) or set(selector)!={"id","mode","role","term","note"}:
            raise ValueError("Specify the ID, mode, role, term and note")
        term=resolve(selector["term"])
        note=resolve(selector["note"],term["page"]) if selector["note"] is not None else None
        output["links"].append({**selector,"term":term,"note":note})
    output.update(extra)
    inspect(raw,record,doc,output,pdf_bytes=pdf_bytes)
    return output
