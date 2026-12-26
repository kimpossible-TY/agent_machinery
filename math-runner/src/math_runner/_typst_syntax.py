"""Pinned Typst syntax-only tree and reader events."""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from pathlib import Path
import re
import sys

from ._storage import decode, digest
from ._subprocess import run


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
        self.stamp,rows=decode(run([sys.executable, "-IB", str(Path(__file__).with_name("_typst_syntax_worker.py")),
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


def events_for(tree):
    source, nodes = tree.raw, tree.nodes
    if nodes[0].errors:
        raise ValueError("Invalid Typst")
    events = []

    def walk(i):
        node = nodes[i]
        kind = node.kind
        if kind in ("Equation", "Text", "Heading", "Parbreak", "Ref", "Label"):
            events.append([kind, node.start, node.end, node.display])
        elif kind == "Ident" and source[node.start:node.end] == b"paragraph_tab" and (
                node.start and source[node.start-1:node.start] == b"#"):
            events.append(["Marker", node.start-1, node.end, None])
        elif kind not in ("LineComment", "BlockComment", "Raw", "Str"):
            for child in node.children:
                walk(child)
    walk(0)
    return events
