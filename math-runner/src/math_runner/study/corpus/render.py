"""Optional local v0.9 source/PDF bindings. A source macro never implies measured geometry."""
from __future__ import annotations

from pathlib import Path

from ..files import decode, digest, read
from ..measure import measure, pdf_document
from ..visual_search import inspect
from ..writing import sha
from .syntax import local_file

THEMES=("light","dark")


def catalog(path,files):
    if not path:
        return {}
    spec=decode(read(path))
    if (not isinstance(spec,dict) or set(spec)!={"format","items"} or
            spec["format"]!="math-corpus-renderings-v1" or not isinstance(spec["items"],list)):
        raise ValueError("Expected a corpus render manifest")
    known={item["project"]+"/"+item["path"]:item["id"] for item in files}
    records={}
    for entry in spec["items"]:
        if (not isinstance(entry,dict) or
                set(entry)!={"source","theme","source_sha256","pdf","pdf_sha256","map","map_sha256"} or
                not all(isinstance(s,str) and s for s in entry.values())
                or entry["source"] not in known or entry["theme"] not in THEMES
                or not all(sha(entry[k+"_sha256"]) for k in ("source","pdf","map"))):
            raise ValueError("Bind a known source, theme, PDF and v0.9 map to their hashes")
        key=known[entry["source"]],entry["theme"]
        if key in records:
            raise ValueError("Duplicate theme for this file")
        records[key]=entry
    return records


def _missing(theme,reason):
    return {"theme":theme,"origin":"unknown","status":"unmapped","reason":reason,
            "page":None,"box_pt":None,"pdf_sha256":None,"regions":[]}


def _view(g,syntax,folder,theme,item):
    if not item:
        return _missing(theme,"no_pdf")
    if item["source_sha256"]!=g.t.sha:
        return _missing(theme,"stale_source")
    try:
        data=local_file(folder,item["pdf"],64<<20)
        mapping=local_file(folder,item["map"],8<<20)
    except (OSError,ValueError):
        return _missing(theme,"unavailable_artifact")
    if digest(data)!=item["pdf_sha256"]:
        return _missing(theme,"stale_pdf")
    if digest(mapping)!=item["map_sha256"]:
        return _missing(theme,"stale_map")
    try:
        spec=decode(mapping)
        if not isinstance(spec,dict):
            raise ValueError("No reviewed links")
        if spec.get("source_sha256")!=g.t.sha or spec.get("pdf_sha256")!=digest(data):
            return _missing(theme,"stale_binding")
        scope=spec.get("lines")
        if not isinstance(scope,list) or len(scope)!=2 or not all(type(i) is int for i in scope):
            raise ValueError("Invalid source scope")
        record=measure(g.t.raw.decode(),syntax,f"{scope[0]}:{scope[1]}",structure=True)
        measured=inspect(g.t.raw,record,pdf_document(data),spec,pdf_bytes=data)
    except (OSError,ValueError):
        return _missing(theme,"unusable_mapping")
    regions=[]
    for link in measured["links"]:
        for side in ("term","note"):
            pos=link[side]
            if not pos:
                continue
            loc=pos["source"]
            matches=[q for q in g.equations.values() if
                     g.nodes[q]["span"]["start"]<=loc["start"] and loc["end"]<=g.nodes[q]["span"]["end"]]
            parent=min(matches,key=lambda q:g.nodes[q]["span"]["end"]-g.nodes[q]["span"]["start"],default=None)
            regions.append({"id":g.fid+":"+theme+":"+link["id"]+":"+side,"kind":"region",
                            "layer":"visual","origin":"rendered","status":"measured","side":side,
                            "equation":parent,"span":loc,"theme":theme,"page":pos["page"],
                            "box_pt":pos["box_pt"],"method":pos["basis"],"pdf_sha256":measured["pdf_sha256"],
                            "mapping_status":"reviewer_supplied"})
    return {"theme":theme,"origin":"rendered","status":"measured","reason":None,
            "pdf_sha256":measured["pdf_sha256"],"map_sha256":measured["map_sha256"],
            "regions":regions,"v09":measured}


def views(g,syntax,entries,path):
    folder=Path(path).parent if path else None
    results={theme:_view(g,syntax,folder,theme,entries.get((g.fid,theme))) for theme in THEMES}
    for theme,view in results.items():
        by_eq={}
        for region in view["regions"]:
            by_eq.setdefault(region["equation"],[]).append(region["id"])
        view["displays"]=[]
        for eq in g.equations.values():
            if not g.nodes[eq]["display"]:
                continue
            selected=by_eq.get(eq,[])
            view["displays"].append({"id":eq+":"+theme,"equation":eq,"regions":selected,
                                     "status":"linked_regions" if selected else "unmapped",
                                     "reason":None if selected else view["reason"] or "no_region_for_equation"})
    hashes=[v["pdf_sha256"] for v in results.values()]
    same=bool(hashes[0] and hashes[0]==hashes[1])
    return {"file":g.fid,"source_sha256":g.t.sha,"origin":"pdf_bindings",
            "themes":results,"theme_declared_only":True,"same_pdf_both_themes":same,
            "source_correspondence_verified":False,"eye_movements_measured":False}
