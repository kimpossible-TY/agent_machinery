"""Check the content index, reverse every span, and audit the masked folds without fitting."""
from __future__ import annotations

from bisect import bisect_right
from collections import Counter,defaultdict
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from ..._publish import json_bytes
from ..._storage import require
from ..files import decode,digest,read
from . import FORMAT, META, build
from .bindings import resolve_references
from .graph import Graph
from .render import THEMES, catalog, views
from .splits import SPLITS, samples
from .syntax import Tree,local_file,manifest


def _span(loc,data,starts):
    a,b=loc["start"],loc["end"]
    require(type(a) is int and type(b) is int and 0<=a<b<=len(data)
            and loc["line"]==bisect_right(starts,a) and loc["end_line"]==bisect_right(starts,b-1)
            and digest(data[a:b])==loc["sha256"],"Invalid source hash or line mapping")
    data[a:b].decode()


def _graph(doc,record,data,counts,displays,answers,ref_ids):
    fid=record["id"]
    require(doc["source_sha256"]==digest(data) and doc["file"]==fid
            and doc["collection"]==record["collection"],"Graph source mismatch")
    starts=[0]+[m.end() for m in re.finditer(b"\n",data)]
    nodes={n["id"]:n for n in doc["nodes"]}
    require(len(nodes)==len(doc["nodes"]),"Duplicate occurrence ID")
    for key,n in nodes.items():
        eq=n["equation"]
        span=n["span"]
        _span(span,data,starts)
        require(key.startswith(fid+":") and nodes[n["paragraph"]]["kind"]=="paragraph"
                and n["layer"] in ("math","discourse","visual"),"Missing source context")
        if eq is not None:
            e=nodes[eq]
            require(e["kind"]=="equation" and e["span"]["start"]<=span["start"] and
                    span["end"]<=e["span"]["end"],"Invalid enclosing equation")
        if n["kind"]=="equation" and n["display"]:
            displays[key]=(fid,n["token_sha256"])
        if n["kind"] in ("label","reference"):
            ref_ids[key]=n["kind"]
        if n["layer"]=="visual":
            require(n["origin"]!="rendered" and not {"page","box_pt"} & set(n),"Invented PDF coordinates")
    for e in doc["edges"]:
        require(all(e[k] in nodes for k in ("from","to","evidence")) and e["origin"] in
                ("declared","syntax","inferred","reviewed","rendered"),"Broken graph edge")
    for op in doc["operations"]:
        require(op["evidence"] in nodes and (op["equation"] is None or op["equation"] in nodes)
                and all(k in nodes for field in ("inputs","outputs","candidates","premises","premise_candidates","marks","reason_candidates")
                        for k in op.get(field,())),"Dangling operation")
        require(op["mathematical_validity"]=="unknown","Unverified mathematics")
    for b in doc["bindings"]:
        require(b["call"] in nodes and all(k in nodes for k in b["targets"]+b["marks"]+b["inferred_candidates"])
                and (not b["targets"] or b["status"]=="specified"),"Unresolved target promoted")
        if b["direct_pair"]:
            require(b["caption"] in nodes and len(b["targets"])==1 and not b["shared"] and
                    b["equation"] in displays,"Invalid supervision")
            answers[b["caption"]]=(b["equation"],b["targets"][0])
    require(doc["counts"]==record["counts"] and record["counts"]["nodes"]==len(nodes) and
            record["counts"]["edges"]==len(doc["edges"]),"Graph inventory mismatch")
    counts.update(nodes=len(nodes),edges=len(doc["edges"]),operations=len(doc["operations"]),files=1)
    return nodes


def _partition(split,displays,answers,load,expected_tasks):
    roles=split["files"]
    groups=defaultdict(set)
    for fid,record in roles.items():
        fold=record["split"]
        require(fold in SPLITS and roles[record["original"]]["split"]==fold
                and (record["collection"]!="pde3" or fold=="test"),"Source variant or held-out topic crossed folds")
        groups["topic",record["topic"]].add(fold)
        groups["lineage",record["group"]].add(fold)
    units={x["equation"]:x for x in split["units"]}
    require(len(units)==len(split["units"]) and units.keys()==displays.keys(),"Missing display assignment")
    for eq,u in units.items():
        fold=u["split"]
        require(displays[eq]==(u["file"],u["signature"]) and u["original"] in units and
                u["views"]==[eq+":"+theme for theme in THEMES],"Unlinked display or theme")
        if u["skip"]:
            require(fold is None and not u["example_count"],"Excluded display in an active split")
            continue
        require(fold==roles[u["file"]]["split"]==u["owner"],"Duplicate ownership mismatch")
        for key in ("signature","duplicate_group","original"):
            groups[key,u[key]].add(fold)
        for origin in u["source_ids"]:
            groups["source",origin].add(fold)
    seen=set()
    observed=Counter()
    choices=defaultdict(set)
    for fold in SPLITS:
        inputs,keys=load(f"masked/{fold}.json"),load(f"keys/{fold}.json")
        require(len(inputs)==len(keys)==split["examples"][fold],"Features and answer counts differ")
        for x,y in zip(inputs,keys,strict=True):
            eq=y["equation"]
            require(units[eq]["split"]==fold and y["annotation"] not in seen,"Duplicate task or fold leak")
            seen.add(y["annotation"])
            observed[eq]+=1
            require(set(x)=={"query","options"} and len(x["options"])==len(y["terms"])>=2
                    and len({tuple(opt) for opt in x["options"]})==len(y["terms"])
                    and all(isinstance(tokens,list) and tokens and all(isinstance(k,str) for k in tokens)
                            for tokens in [x["query"],*x["options"]]),"Unmasked or unusable features")
            j=y["target_slot"]
            require(type(j) is int and 0<=j<len(y["terms"]) and
                    answers[y["annotation"]]==(eq,y["terms"][j]) and
                    set(y["terms"])=={term for source,term in answers.values() if source==eq},
                    "Key does not agree with the declaration")
            require(expected_tasks.get(y["annotation"])==(x,y),
                    "Masked query or options do not match source")
            signature=digest([x["query"],sorted(x["options"])])
            groups["feature",signature].add(fold)
            choices[signature].add(tuple(x["options"][j]))
    require(all(len(v)==1 for v in choices.values()),"Conflicting masked answers")
    withheld=Counter(r["reason"] for u in units.values() for r in u["withheld"])
    require(dict(withheld)==split["withheld"],"Unreconciled excluded tasks")
    require(all(observed[key]==u["example_count"] for key,u in units.items()),"Missing training record")
    require(all(len(folds)==1 for folds in groups.values()),"A repeated example crosses folds")
    return len(seen)


def _replay_kind(index, fresh_dir):
    """Keep byte replay strict, allowing only the runner stamp to change across releases."""
    current=decode(local_file(fresh_dir,"index.json"))
    old,new=index["version"],current["version"]
    if current==index:
        return "byte_identical"
    require(old.keys()==new.keys()=={"code_sha256","extractor","runner"}
            and old["extractor"]==new["extractor"]=="corpus-v1"
            and old["runner"]!=new["runner"] and re.fullmatch("[0-9a-f]{64}",old["code_sha256"]),
            "Independent extraction mismatch")
    # Recompute the prior fingerprint with the prior provenance header. All other
    # artifacts must match byte for byte, including ordered source and parser stamps.
    fresh=decode(local_file(fresh_dir,"manifest.json",128<<20))
    require(fresh["version"]==new,"Inconsistent replay version")
    data=json_bytes({**fresh,"version":old},indent=2)
    artifacts={**current["artifacts"],"manifest.json":digest(data)}
    expected={"format":current["format"],"artifacts":artifacts,"version":old}
    require(index=={**expected,"fingerprint":digest(expected)},"Independent extraction mismatch")
    return "content_identical_version_changed"


def verify(root,syntax,directory,*,lineage=None,renderings=None,replay=False):
    try:
        return _verify(Path(root).resolve(strict=True),syntax,Path(directory),lineage,renderings,replay)
    except (KeyError,TypeError,IndexError,AttributeError) as exc:
        raise ValueError("Malformed corpus artifact") from exc


def _verify(root,syntax,d,lineage,renderings,replay):
    index=decode(local_file(d,"index.json"))
    require(index["format"]==FORMAT and index["fingerprint"]==digest({k:v for k,v in index.items()
             if k!="fingerprint"}),"Broken corpus index")
    hashes=index["artifacts"]
    checked=set()
    def load(name):
        raw=local_file(d,name,128<<20)
        require(digest(raw)==hashes[name],"Artifact changed at "+name)
        checked.add(name)
        return decode(raw)
    saved=load("manifest.json")
    require(saved["version"]==index["version"],"Corpus versions differ")
    fresh=manifest(root,syntax)
    require(saved["indexes"]==fresh["indexes"] and saved["excluded"]==fresh["excluded"]
            and saved["parser"]==fresh["parser"],"The contents, scope or parser changed")
    rendered=read(renderings) if renderings else None
    for name,data in (("lineage",read(lineage) if lineage else None),("renderings",rendered)):
        require(saved[name+"_sha256"]==(digest(data) if data is not None else None),"Restore the bound "+name+" file")
    bindings=catalog(rendered,saved["files"])
    counts=Counter()
    totals=Counter()
    displays,answers,refs,expected_tasks={},{},{},{}
    for f,r in zip(saved["files"],fresh["files"],strict=True):
        require(all(f[k]==v for k,v in r.items()),"Source order or include evidence changed")
        if f["status"]=="unavailable":
            try:
                local_file(root,Path(r["project"])/r["path"])
            except (ValueError,OSError):
                continue
            raise ValueError("Previously missing input is now available")
        data=local_file(root,Path(r["project"])/r["path"])
        require(digest(data)==f["sha256"] and len(data)==f["bytes"],"Source has changed")
        if f["status"]!="processed":
            continue
        fid=f["id"]
        doc=load(f"graphs/{fid}.json")
        nodes=_graph(doc,f,data,counts,displays,answers,refs)
        totals.update(doc["counts"])
        g=Graph(f,Tree(data,syntax)).extract()
        for unit in samples(g,saved["seed"]):
            for sx,sy in unit["tasks"]:
                expected_tasks[sy["annotation"]]=(sx,sy)
        rendered=load(f"views/{fid}.json")
        stub=SimpleNamespace(fid=fid,t=SimpleNamespace(raw=data,sha=f["sha256"]),nodes=nodes,
                             equations={k:k for k,v in nodes.items() if v["kind"]=="equation"})
        require(rendered==views(stub,syntax,bindings,renderings),"Rendered evidence changed")
    quality=load("quality.json")
    require(dict(totals)==quality["totals"] and all(totals[k]==v for k,v in counts.items())
            and totals["pairs"]==len(answers),"Aggregate mismatch")
    split=load("splits.json")
    require(split["seed"]==saved["seed"] and split["examples"]==quality["masked_rows"],"Split summary mismatch")
    resolved=load("references.json")
    require({r["node"]:r["kind"] for r in resolved}==refs,"Missing declaration or reference")
    base=[{k:r[k] for k in ("node","kind","key")} for r in resolved]
    for a,b in zip(resolved,resolve_references(base),strict=True):
        require(all(a[k]==v for k,v in b.items()),"Inconsistent reference resolution")
    n=_partition(split,displays,answers,load,expected_tasks)
    require(checked==set(hashes),"Unknown artifact in corpus index")
    details={}
    if replay:
        with TemporaryDirectory(prefix=".replay-",dir=d.parent) as tmp:
            result=build(root,syntax,Path(tmp)/"second",seed=saved["seed"],
                         lineage=lineage,renderings=renderings)
            details={"replay_kind":_replay_kind(index,Path(tmp)/"second"),
                     "replay_fingerprint":result["fingerprint"]}
    complete=not quality["failures"] and not quality["exclusions"]
    return {"status":"verified" if complete else "verified_partial","fingerprint":index["fingerprint"],
            **META,**details,"replayed":replay,"artifacts":len(checked),"checked_spans":counts["nodes"],
            "displays":len(displays),"pairs":len(answers),"examples":n,"references":len(refs),
            "split_violations":0,"failures":quality["failures"],"exclusions":quality["exclusions"]}
