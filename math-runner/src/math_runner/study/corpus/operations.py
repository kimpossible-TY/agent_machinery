"""Small shape recognizers over individual occurrences. No symbolic equivalence claims."""
from __future__ import annotations

from collections import defaultdict
import re

from ..visual_steps import KINDS


def _variable(token):
    return len(token)==1 and token.isalpha()


def _signed(g,eq,indexes):
    first,last=(g.t.nodes[k] for k in indexes)
    return g.range_term(g.t.span(first.start,last.end),eq)


def _transition(g,eq):
    items=g.symbols[eq]
    if not 9<=len(items)<=13:
        return
    nodes=[g.t.nodes[i] for i,_ in items]
    loc=g.nodes[eq]["span"]
    raw=g.t.raw[loc["start"]+1:loc["end"]-1]
    # Skipped code, functions, comments and sub/superscripts invalidate a flat match.
    if b"".join(raw.split())!=b"".join(g.t.raw[n.start:n.end] for n in nodes):
        return
    tokens=[g.t.text(i) for i,_ in items]
    if tokens[-1]==".":
        tokens.pop()
    t=tokens
    kind=None
    if (len(t)==11 and t[1] in ("+","-") and t[3]=="=" and t[5] in ("<=>","==>","⇔","⇒")
            and t[7]=="=" and t[9]==("+" if t[1]=="-" else "-")
            and all(_variable(t[i]) for i in (0,2,4)) and [t[0],t[4],t[2]]==[t[6],t[8],t[10]]):
        kind="transpose"
        origin=_signed(g,eq,(items[1][0],items[2][0]))
        dest=_signed(g,eq,(items[9][0],items[10][0]))
        src,dst,others=[origin],[dest],[items[6][1],items[8][1]]
    elif len(t)==12 and t[6]=="=":
        # a ( b + c ) = a b + a c
        a,b,c=t[0],t[2],t[4]
        if (all(map(_variable,(a,b,c))) and t[3] in ("+","-") and
                t==[a,"(",b,t[3],c,")","=",a,b,t[3],a,c]):
            kind="distribute"
            src,dst,others=[items[0][1]],[items[k][1] for k in (7,10)],[items[k][1] for k in (8,11)]
    elif len(t)==12 and t[5]=="=":
        a,b,c=t[0],t[1],t[4]
        if (all(map(_variable,(a,b,c))) and t[2] in ("+","-") and
                t==[a,b,t[2],a,c,"=",a,"(",b,t[2],c,")"]):
            kind="collect"
            src,dst,others=[items[k][1] for k in (0,3)],[items[6][1]],[items[k][1] for k in (8,10)]
    if kind in KINDS:
        g.op(kind,eq,src,dst,origin="inferred",status="candidate",candidates=dst+others)
        for i in src:
            for j in dst:
                g.edge(i,"possible_correspondence",j,origin="inferred",status="candidate",evidence=eq)


def _pair_strikes(g,eq,marks):
    """Only literal, equal operands in a simple fraction or an explicit difference."""
    if len(marks)!=2:
        return
    a,b=marks
    t=g.t
    first,second=(g.nodes[x["evidence"]]["span"] for x in marks)
    if first["end"]>second["start"]:
        return
    def compact(left,right):
        return b"".join(t.raw[left:right].split())
    def operand(op):
        span=g.nodes[op["inputs"][0]]["span"]
        core=compact(span["start"],span["end"])
        return core[1:-1] if core.startswith(b"(") and core.endswith(b")") else core
    value=operand(a)
    if value!=operand(b) or not re.fullmatch(rb"[A-Za-z](?:[+-][0-9]+)?",value):
        return
    w=g.nodes[eq]["span"]
    prior=compact(w["start"]+1,first["start"])
    between=compact(first["end"],second["start"])
    rest=compact(second["end"],w["end"]-1).rstrip(b".")
    if between==b"-" and not prior and rest==b"=0":
        kind="opposite_terms"
    elif between==b"/" and (not prior or prior.endswith(b"=")) and rest.startswith(b"="):
        kind="cancel_factors"
    else:
        return
    terms=[x["inputs"][0] for x in marks]
    g.op(kind,eq,terms,[],origin="inferred",status="candidate",candidates=terms,
         marks=[x["evidence"] for x in marks],requires_nonzero=kind=="cancel_factors")
    g.edge(terms[0],"possible_cancellation_partner",terms[1],origin="inferred",status="candidate",evidence=eq)


def detect(g):
    rows=defaultdict(list)
    marked=defaultdict(list)
    for key,n in g.nodes.items():
        if n["kind"]=="footnote" and n["equation"]:
            row=g.row_at(n["equation"],n["span"]["start"])
            if row:
                rows[row].append(key)
    for op in g.ops:
        if op["kind"]!="cancellation":
            continue
        marked[op["equation"]].append(op)
        mark=g.nodes[op["evidence"]]
        step=g.row_at(op["equation"],mark["span"]["start"])
        notes=[k for k in rows.get(step,()) if g.nodes[k]["span"]["start"]>=mark["span"]["end"]]
        op["row"]=step
        op["reason_candidates"]=notes
        if notes:
            op["reason_status"]="candidate" if len(notes)==1 else "ambiguous"
            for k in notes:
                g.edge(k,"possible_reason",op["inputs"][0],origin="inferred",
                       status=op["reason_status"],evidence=step)
    for eq in g.displays:
        _transition(g,eq)
        _pair_strikes(g,eq,marked.get(eq,()))
    g.counts["operations"]=len(g.ops)
