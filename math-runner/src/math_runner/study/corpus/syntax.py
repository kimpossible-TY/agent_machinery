"""Pinned syntax tree and a static, ordered manifest. No Typst imports or evaluation."""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from pathlib import Path
import re
import sys

from ..files import decode, digest, read
from ..measure import _run

INDEXES=(
    ("smooth","smooth_manifolds","chapters/contents.typ","pages_conversion"),
    ("pde1","Partial_Differential_Equations","chapter 1/chapter 1.typ","typst_notes"),
    ("pde2","Partial_Differential_Equations","chapter 2/chapter 2.typ","typst_notes"),
    ("pde3","Partial_Differential_Equations","chapter 3/chapter_3.typ","typst_notes"),
)
IGNORE={"Space","LineComment","BlockComment","Hash","Comma","LeftParen","RightParen","Colon"}
CALLS={"FuncCall","MathCall"}
SCOPES={"local-scope-annotations","mannot-scope","local-tag-scope"}


@dataclass(slots=True)
class Node:
    kind:str
    start:int
    end:int
    children:list
    display:bool|None
    errors:bool


class Tree:
    def __init__(self,raw,syntax):
        if not raw or len(raw)>1<<20:
            raise ValueError("Expected a nonempty Typst file of at most 1 MiB")
        raw.decode()
        self.raw=raw
        self.sha=digest(raw)
        self.lines=[0]+[m.end() for m in re.finditer(b"\n",raw)]
        self.stamp,rows=decode(_run([sys.executable,"-IB",str(Path(__file__).with_name("_tree.py")),
                                     str(syntax)],raw,"Check the pinned Typst syntax adapter"))
        self.nodes=[Node(*row) for row in rows]
        self.parents=[None]*len(self.nodes)
        for i,n in enumerate(self.nodes):
            for j in n.children:
                self.parents[j]=i

    def span(self,a,b):
        if not 0<=a<=b<=len(self.raw):
            raise ValueError("Invalid source span")
        return {"start":a,"end":b,"line":bisect_right(self.lines,a),
                "end_line":bisect_right(self.lines,max(a,b-1)),"sha256":digest(self.raw[a:b])}

    def loc(self,i):
        n=self.nodes[i]
        return self.span(n.start,n.end)

    def text(self,i):
        n=self.nodes[i]
        return self.raw[n.start:n.end].decode()

    def issues(self):
        if not self.nodes[0].errors:
            return []
        return [self.loc(i) for i,n in enumerate(self.nodes) if n.kind=="Error"] or [self.loc(0)]

    def atom(self,i):
        """One literal, never a computed string or the body of a call."""
        if i is None:
            return None
        kind=self.nodes[i].kind
        if kind=="Label":
            return self.text(i)[1:-1]
        if kind=="Str":
            text=self.text(i)[1:-1]
            if text and "\\" not in text and "\n" not in text:
                return text
        return None

    def call(self,i):
        n=self.nodes[i]
        if n.kind not in CALLS:
            return "",[],{}
        name=re.sub(r"\s+","",self.text(n.children[0])).strip("()")
        args,named=[],{}
        for k in self.nodes[n.children[-1]].children:
            child=self.nodes[k]
            if child.kind in IGNORE:
                continue
            if child.kind=="Named":
                parts=[j for j in child.children if self.nodes[j].kind not in IGNORE]
                if len(parts)==2:
                    named[self.text(parts[0])]=parts[1]
                continue
            args.append(k)
        return name,args,named

    def scope(self,i):
        """Recognized callback parameters are lexical bindings. Equal names may shadow."""
        if self.nodes[i].kind!="Closure":
            return None
        parent=self.parents[self.parents[i]]
        if parent is None or self.call(parent)[0] not in SCOPES:
            return None
        param=self.nodes[i].children[0]
        return next((self.text(j) for j in self.nodes[param].children if self.nodes[j].kind=="Ident"),None)


def local_file(root,relative,limit=1<<20):
    path=Path(relative)
    if path.is_absolute() or not path.parts or ".." in path.parts:
        raise ValueError("Expected a project-relative path")
    current=root
    for part in path.parts:
        current=current/part
        if current.is_symlink():
            raise ValueError("No symlinked inputs in a corpus")
    return read(current,limit)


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
