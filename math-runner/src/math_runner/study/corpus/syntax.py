"""Pinned syntax tree and a static, ordered manifest. No Typst imports or evaluation."""
from __future__ import annotations

from pathlib import Path
import re

from ..._storage import local_file
from ..files import decode, digest
from ..._typst_syntax import CALLS, IGNORE, Tree

INDEXES=(
    ("smooth","smooth_manifolds","chapters/contents.typ","pages_conversion"),
    ("pde1","Partial_Differential_Equations","chapter 1/chapter 1.typ","typst_notes"),
    ("pde2","Partial_Differential_Equations","chapter 2/chapter 2.typ","typst_notes"),
    ("pde3","Partial_Differential_Equations","chapter 3/chapter_3.typ","typst_notes"),
)
def manifest(root,syntax):
    root=Path(root).resolve(strict=True)
    indexes,files,skips=[],[],[]
    seen=set()
    stamp=None
    for group,project,index,origin in INDEXES:
        record={"collection":group,"project":project,"path":index,"origin":origin}
        indexes.append(record)
        try:
            raw=local_file(root,Path(project)/index)
        except (OSError,ValueError):
            record.update(status="unavailable",sha256=None)
            continue
        record["sha256"]=digest(raw)
        if not raw:
            record["status"]="empty"
            continue
        try:
            tree=Tree(raw,syntax)
        except UnicodeDecodeError:
            record["status"]="invalid_utf8"
            continue
        if stamp and tree.stamp!=stamp:
            raise ValueError("Parser changed while indexing")
        stamp=tree.stamp
        record.update(sha256=tree.sha,status="indexed")
        if tree.issues():
            record.update(status="syntax_error",issues=tree.issues())
            continue
        order=0
        for i,node in enumerate(tree.nodes):
            if node.kind!="ModuleInclude":
                continue
            order+=1
            entry={"collection":group,"project":project,"origin":origin,
                   "order":order,"index":index,"include":tree.loc(i)}
            args=[j for j in node.children if tree.nodes[j].kind not in IGNORE|{"Include"}]
            leaf=tree.atom(args[0]) if len(args)==1 else None
            if tree.parents[i]!=0:
                skips.append({**entry,"reason":"non_toplevel_include"})
                continue
            # Only chapter bodies alongside the four indexes. Never discover files by globbing.
            if not leaf or not re.fullmatch(r"[0-9][\w .-]*\.typ",leaf) or re.search(
                    r"(?:^|[-. ])(?:bak|backup|copy|old|converted)(?:[-. ]|$)",leaf,re.I):
                skips.append({**entry,"reason":"not_a_literal_chapter_body"})
                continue
            rel=(Path(index).parent/leaf).as_posix()
            fid="f"+digest([project,rel])[:16]
            entry.update(id=fid,path=rel,topic=group+"/"+Path(rel).stem)
            if fid in seen:
                skips.append({**entry,"reason":"repeated_include"})
                continue
            seen.add(fid)
            files.append(entry)
        record["includes"]=order
        if not order:
            record["status"]="empty_index"
    return {"indexes":indexes,"parser":stamp,"files":files,"excluded":skips}
