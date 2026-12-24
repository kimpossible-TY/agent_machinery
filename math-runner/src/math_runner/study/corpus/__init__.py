"""Local, versioned source graphs. No model, queue, database or manuscript writes."""
from __future__ import annotations

from collections import Counter,defaultdict
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from ... import __version__
from .._compat import preserved_code
from .._publish import publish_new
from ..files import decode, digest, read
from .bindings import resolve_references
from .graph import Graph
from .render import catalog, views
from .splits import assign, samples, SPLITS
from .syntax import INDEXES, Tree, local_file, manifest

FORMAT="math-source-corpus-v1"
META={"call_count":0,"advisory_only":True,"gate_changed":False,"preference_estimated":False,
      "search_cost_measured":False,"manuscript_compiled":False}
DEFAULT_SEED=20261223
HERE=Path(__file__).resolve().parent
VALIDATION=HERE.parents[3]/"validation"


def register(cmd,name):
    cmd.add_argument("--root",type=Path,required=True,help="Read-only study parent of both projects.")
    cmd.add_argument("--dataset",type=Path,required=True,help="Directory under validation/<experiment>/state/.")
    cmd.add_argument("--renderings",type=Path,help="Optional local source, theme, PDF and map manifest.")
    cmd.add_argument("--lineage",type=Path,help="Optional hash-bound source variant declarations.")
    if name=="corpus-build":
        cmd.add_argument("--seed",type=int,default=DEFAULT_SEED,help="Deterministic topic and option order.")
    else:
        cmd.add_argument("--replay",action="store_true",help="Compare a fresh extraction with every saved hash.")


def _directory(path):
    # Resolve the checkout itself (it may live behind a symlink), never a child in state.
    path=Path(path).absolute()
    if (path.parent.name!="state" or not re.fullmatch(r"[\w.-]+",path.name)
            or not re.fullmatch(r"[\w.-]+",path.parent.parent.name)
            or path.name in (".","..") or path.parent.parent.name in (".","..")
            or path.parents[2].resolve()!=VALIDATION
            or any(p.is_symlink() for p in (path,path.parent,path.parent.parent))):
        raise ValueError("Keep datasets under this checkout's validation/<experiment>/state/<name>")
    return path


def command(args,config):
    if args.output:
        raise ValueError("Use --dataset for corpus data. The command prints only a summary")
    syntax=Path(config.typst_lint_bin).resolve().parent
    path=_directory(args.dataset)
    if args.study_command=="corpus-build":
        return build(args.root,syntax,path,seed=args.seed,lineage=args.lineage,renderings=args.renderings)
    from .verify import verify
    return verify(args.root,syntax,path,lineage=args.lineage,renderings=args.renderings,replay=args.replay)


def _write(directory,filename,obj,hashes):
    data=(json.dumps(obj,ensure_ascii=False,sort_keys=True,separators=(",",":"),
                     allow_nan=False,indent=2 if filename in ("quality.json","manifest.json","index.json") else None)
          +"\n").encode()
    file=directory/filename
    file.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    with os.fdopen(os.open(file,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600),"wb") as stream:
        stream.write(data)
    hashes[filename]=digest(data)


def _version():
    sources=[p for p in HERE.glob("*.py")]+[HERE.parent/k for k in
             ("measure.py","_syntax.py","structure.py","sentence_roles.py","visual_search.py",
              "visual_steps.py","files.py","writing.py","writing_feedback.py","relations.py")]
    return {"runner":__version__,"extractor":"corpus-v1",
            "code_sha256":preserved_code(digest([(p.name,digest(read(p))) for p in sorted(sources)]))}


def _variants(path):
    if not path:
        return []
    spec=decode(read(path))
    if not isinstance(spec,dict) or set(spec)!={"variants"} or not isinstance(spec["variants"],list):
        raise ValueError("Use a list of source-bound variants")
    return spec["variants"]


def _file(root,entry,syntax,stamp):
    try:
        raw=local_file(root,Path(entry["project"])/entry["path"])
    except (OSError,ValueError):
        entry.update(status="unavailable",sha256=None)
        return None
    entry.update(sha256=digest(raw),bytes=len(raw))
    if not raw:
        entry.update(status="empty")
        return None
    try:
        raw.decode()
    except UnicodeDecodeError:
        entry.update(status="invalid_utf8")
        return None
    tree=Tree(raw,syntax)
    if stamp!=tree.stamp:
        raise ValueError("The parser changed during extraction")
    if tree.issues():
        entry.update(status="syntax_error",issues=tree.issues())
        return None
    graph=Graph(entry,tree).extract(syntax)
    entry.update(status="processed")
    return graph


def build(root,syntax,dest,*,seed=DEFAULT_SEED,lineage=None,renderings=None):
    """Create a fresh directory as a unit. A failure never overwrites a prior dataset."""
    root=Path(root).resolve(strict=True)
    dest=Path(dest)
    if dest.exists() or dest.is_symlink():
        raise ValueError("Choose a new dataset directory. Existing evidence is immutable")
    if dest.resolve().is_relative_to(root) or not -(2**63)<=seed<2**63:
        raise ValueError("Keep the dataset outside the study sources and use a signed 64-bit seed")
    dest.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    with TemporaryDirectory(prefix=".extract-",dir=dest.parent) as temp:
        result=_extract(root,syntax,Path(temp),seed,lineage,renderings)
        publish_new(Path(temp),dest,"Another run created the dataset")
    return result


def _extract(root,syntax,d,seed,lineage,renderings):
    spec=manifest(root,syntax)
    config=_version()
    spec.update(format="math-input-manifest-v1",version=config,seed=seed,
                lineage_sha256=digest(read(lineage)) if lineage else None,
                renderings_sha256=digest(read(renderings)) if renderings else None,
                selection="literal_top_level_numeric_siblings_only",
                omitted_by_design=["imports","nested_includes","styles","figures","builds","backups"])
    bindings=catalog(renderings,spec["files"])
    hashes={}
    totals=Counter()
    counts={k:Counter() for k,*_ in INDEXES}
    types={k:Counter() for k in ("layers","node_kinds","edge_kinds","operation_kinds","strike_reason_status")}
    themes=Counter()
    refs,units=[],[]
    for entry in spec["files"]:
        g=_file(root,entry,syntax,spec["parser"])
        if g is None:
            continue
        view=views(g,syntax,bindings,renderings)
        themes.update(r["reason"] or r["status"] for r in view["themes"].values())
        units.extend(samples(g,seed))
        refs.extend(g.refs)
        types["layers"].update(n["layer"] for n in g.nodes.values())
        types["node_kinds"].update(n["kind"] for n in g.nodes.values())
        types["edge_kinds"].update(e["kind"] for e in g.edges)
        types["operation_kinds"].update(op["kind"] for op in g.ops)
        types["strike_reason_status"].update(op["reason_status"] for op in g.ops if op["kind"]=="cancellation")
        g.counts.update(nodes=len(g.nodes),edges=len(g.edges))
        counts[entry["collection"]].update(g.counts)
        totals.update(g.counts)
        fid=entry["id"]
        _write(d,f"graphs/{fid}.json",g.document(),hashes)
        _write(d,f"views/{fid}.json",view,hashes)
        entry["counts"]=dict(g.counts)
    split,inputs,keys=assign(spec["files"],units,seed,_variants(lineage))
    resolved=resolve_references(refs)
    roles=split["files"]
    for r in resolved:
        # Cross-file grounding is evidence only. It never enters a masked feature record.
        r["cross_split"]=bool(r["target"] and
            roles[r["node"].split(":")[0]]["split"]!=roles[r["target"].split(":")[0]]["split"])
    _write(d,"manifest.json",spec,hashes)
    _write(d,"references.json",resolved,hashes)
    _write(d,"splits.json",split,hashes)
    for fold in SPLITS:
        _write(d,f"masked/{fold}.json",inputs[fold],hashes)
        _write(d,f"keys/{fold}.json",keys[fold],hashes)
    failed=Counter(f["status"] for f in spec["files"] if f["status"]!="processed")
    failed.update(x["status"] for x in spec["indexes"] if x["status"]!="indexed")
    summary={"format":"math-corpus-quality-v1",**META,"totals":dict(totals),
             "collections":{k:dict(v) for k,v in counts.items()},"themes":dict(themes),
             "graph_inventory":{k:dict(v) for k,v in types.items()},
             "failures":dict(failed),"exclusions":dict(Counter(x["reason"] for x in spec["excluded"])),
             "references":dict(Counter(x["kind"]+"_"+x["status"] for x in resolved)),
             "cross_split_references":sum(r["cross_split"] for r in resolved),
             "topic_counts":dict(Counter(r["split"] for r in roles.values())),
             "display_counts":dict(Counter(u["split"] for u in units if u["split"])),
             "display_exclusions":split["skips"],"masked_rows":split["examples"],"withheld_rows":split["withheld"],
             "duplicate_clusters":split["duplicates"],"overlapping_clusters":split["cross_split_clusters"],
             "conversion_linked_displays":sum(bool(u["source_ids"]) for u in units)}
    _write(d,"quality.json",summary,hashes)
    index={"format":FORMAT,"version":config,"artifacts":dict(hashes)}
    fingerprint=digest(index)
    _write(d,"index.json",{**index,"fingerprint":fingerprint},hashes)
    return {"status":"partial" if failed or spec["excluded"] else "built",
            "fingerprint":fingerprint,**META,"totals":summary["totals"],
            "failures":summary["failures"],"exclusions":summary["exclusions"],"masked_rows":split["examples"]}
