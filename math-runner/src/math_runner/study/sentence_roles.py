"""An evidence layer over a stable v0.6 graph. Never infer a reviewed label from wording."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
import re

from ..reader_policy import ROLE_POLICY
from .files import digest
from .writing_feedback import _OPERATIONS

NAMES = ("purpose","justification","narration")
_POLICY = {
    "purpose":"preserve_goal_if_useful",
    "justification":"keep_reason_at_transition",
    "narration":"check_for_spoken_formula",
}
_PURPOSE = re.compile(
    r"\b(?:in order to|our aim is to|the goal is to|so (?:as )?to|to (?:find|compute|show|"
    r"prove|derive|isolate|remove|cancel|identify|eliminate|compare|recover|make|test|obtain|"
    r"rewrite|use|determine|estimate|separate|evaluate|avoid|reduce)|separates? the|"
    r"makes? (?:the |a )?[^.!?]{1,42} visible|turns? the .{1,40} into|"
    r"removes? (?:the (?:indeterminate|common|unknown)|every|all)|"
    r"exposes? (?:a|the)|tests? (?:the )?variation|allows? us to|so that we (?:can|may)|"
    r"the point of (?:this|the)|the aim (?:here )?is)\b"
    r"|기\s*위(?:해|하여)|목적은|고자\s|하려면|도록\s*(?:치환|정리|변형)", re.I)
_METHOD = re.compile(
    r"^\s*(?:differentiate|divide|integrate|multiply|substitute|factor|subtract)\b"
    r"[^.!?\n]{1,70}\b(?:and|then)\s+(?:multiply|substitute|differentiate|integrate|divide|factor)\b",
    re.I)
_REASON = re.compile(
    r"\b(?:since|because|by (?:the )?(?:chain rule|product rule|divergence theorem|fundamental theorem|dominated convergence|"
    r"symmetry|linearity|orthogonality|periodicity|definition|assumption|hypothesis|"
    r"continuity|compactness|integration by parts)|(?:first|last|second|third) equality (?:uses|follows)|"
    r"by parts|due to|hence by|vanishes? (?:by|at)|(?:is|are) odd on|"
    r"compact support|cyclic invariance|dominated convergence|harmonicity|periodicity|"
    r"the (?:product|chain) rule|complex conjugation|by assumption|integrates? to zero|"
    r"(?:symmetry|linearity|orthogonality|continuity|theorem) (?:gives|allows|implies|permits|yields)|"
    r"(?:follows?|holds?) (?:from|by)|(?:terms?|contributions?|squares?) cancel|"
    r"by (?:uniqueness|compact support|smoothness|commutativity|differentiation|periodicity))\b"
    r"|(?:때문에|이므로|으므로|이어서|에\s*의해|에\s*따라|정리에\s*의하여|대칭성으로|사라진다|소거된다)",re.I)
_READOUT = re.compile(
    r"\b(?:square root of [^.!?]{1,50}\b(?:plus|minus|squared)|"
    r"(?:sum|difference|product|derivative|integral|quotient|average) (?:of [^.!?]{1,48} )?"
    r"(?:is|equals|gives) [^.!?]{1,60}\b(?:plus|minus|times|divided by|multiplied by|of zero)|"
    r"(?:squares|cubes) of [^.!?]{1,55}\b(?:add up to|add to|sum to)\b|"
    r"dividing (?:the )?(?:sum|difference|product) of [^.!?]{1,68}\bby\b[^.!?]{1,35}\bgives|"
    r"(?:is|equals|gives|leaves) (?:the )?(?:difference|sum|product) (?:of|between) "
    r"[^.!?]{1,52}\b(?:divided|multiplied|times)|"
    r"(?:plus|minus|times) [^.!?]{1,40}\b(?:plus|minus|times|divided by|squared)|"
    r"(?:is|equals) (?:one (?:third|quarter|half)|two thirds) of (?:the|this)|"
    r"(?:multiply|multiplies|multiplied) [^.!?]{1,40}\bby (?:minus |the )?(?:the )?(?:square|cube) of|"
    r"(?:sum|product|square) of [^.!?]{1,66}\b(?:minus|plus) (?:the )?(?:sum|product|square) of|"
    r"(?:add(?:ing)?|subtract(?:ing)?|divid(?:e|ing)|half the product of) [^.!?]{1,72}"
    r"\b(?:gives|leaves|yields) (?:zero|one|two|three|four|five|six|seven|eight|nine|ten|"
    r"fifteen|the [^.!?]{1,20}\b(?:plus|minus)|\d+))\b"
    r"|(?:제곱의 합|더한 (?:값|뒤)|뺀 (?:값|뒤)|곱한 (?:값|뒤))[^.!?\n]{0,24}"
    r"(?:곱하|나누|나눈|제곱근|빼면|더하면|제곱을)",re.I)


def candidates(words):
    """An imperative may give a route. Its mathematical purpose still needs review."""
    possible = []
    if _PURPOSE.search(words) or _METHOD.search(words):
        possible.append("purpose")
    if _REASON.search(words):
        possible.append("justification")
    if _READOUT.search(words) or _OPERATIONS.search(words):
        possible.append("narration")
    return possible


def _visible(raw,events,sentences):
    """Only visible Typst Text contributes words. Do not match strings, comments or equations."""
    texts = [(a,b) for k,a,b,_ in events if k=="Text"]
    ends = [b for a,b in texts]
    for i,loc in sentences:
        fragments=[]
        j=bisect_right(ends,loc["start"])
        while j<len(texts) and texts[j][0]<loc["end"]:
            a,b=texts[j]
            fragments.append(raw[max(a,loc["start"]):min(b,loc["end"])].decode())
            j+=1
        yield i,loc," ".join(fragments)


def _declarations(graph):
    where,units,forms = {},defaultdict(list),{}
    claims=defaultdict(list)
    for edge in graph["edges"]:
        kind,a,b=edge["kind"],edge["from"],edge["to"]
        if kind=="located_in":
            where[a]=b
        elif kind=="overlaps":
            units[a].append(b)
        elif kind=="formula":
            forms[a]=b
    nodes=graph["nodes"]
    for edge in graph["edges"]:
        if edge["kind"] not in ("complements","restates"):
            continue
        src,dst=edge["from"],edge["to"]
        role=nodes[src]["kind"]
        if role not in NAMES:
            continue
        target=where[src]
        for u in units.get(target,[target]):
            claims[u].append({"role":role,"step":nodes[dst]["id"],"target":forms[dst],
                              "order":edge["order"],"node":src,"relation":edge["kind"],
                              "compatible":(role=="narration")==(edge["kind"]=="restates")})
    return claims


def _neighbors(g):
    """Position alone never certifies that an equation is the one discussed."""
    nodes=g["nodes"]
    eq=[(n["evidence"]["start"],i) for i,n in enumerate(nodes) if n["kind"]=="equation"]
    eq.sort()
    for i,n in enumerate(nodes):
        if n["kind"]!="sentence":
            continue
        loc=n["evidence"]
        j=bisect_left(eq,(loc["start"],-1))
        k=bisect_left(eq,(loc["end"],-1))
        nearby=[]
        for _,index in eq[max(0,j-1):k+1]:
            x=nodes[index]
            if x["paragraph"]!=n["paragraph"]:
                continue
            e=x["evidence"]
            if e["end"]<=loc["start"]:
                if loc["line"]-e["end_line"]>1:
                    continue
                order="after"
            elif e["start"]>=loc["end"]:
                if e["line"]-loc["end_line"]>1:
                    continue
                order="before"
            else:
                order="overlap"
            nearby.append({"target":index,"order":order})
        yield i,nearby


def describe(raw,events,graph,scope):
    """Explicit relations outrank cues. Different clauses may have different functions."""
    sentences=[(i,n["evidence"]) for i,n in enumerate(graph["nodes"]) if n["kind"]=="sentence"]
    claims,near=_declarations(graph),dict(_neighbors(graph))
    rows=[]
    for i,loc,words in _visible(raw,events,sentences):
        possible=candidates(words)
        declared=claims.get(i,[])
        known={c["role"] for c in declared if c["compatible"]}
        contested=any(not c["compatible"] for c in declared)
        basis=("conflict" if contested else "declared" if declared
               else "wording" if possible else "unknown")
        # Never assert that an old, generic "calculation" was arithmetic read aloud.
        roles=[] if contested else [r for r in NAMES if r in known] if declared else possible
        rows.append({"sentence":i,"evidence":loc,"basis":basis,"roles":roles,
                     "candidates":possible,"reviewed_links":declared,"nearby":near[i],
                     "guidance":[_POLICY[r] for r in roles]})
    lo,hi=scope
    doc={"format":ROLE_POLICY,"graph_sha256":graph["graph_sha256"],"source_sha256":graph["source_sha256"],
         "context_sha256":digest([digest(raw[:lo]),digest(raw[hi:])]),
         "passage_sha256":graph["passage_sha256"],"advisory_only":True,"gate_changed":False,
         "call_count":0,"sentences":rows,"counts":counts(rows)}
    return {**doc,"roles_sha256":digest(doc)}


def counts(rows):
    return {"sentences":len(rows),"by_basis":dict(Counter(r["basis"] for r in rows)),
            "mixed":sum(len(r["roles"])>1 for r in rows),
            **{k:dict(Counter(t for r in rows if r["basis"]==k for t in r["roles"]))
               for k in ("declared","wording")}}


def findings(graph,roles):
    """Filter placement hints, retaining dependency, reference and calculation evidence."""
    rows=roles["sentences"]
    ends=[r["evidence"]["end"] for r in rows]
    out=[]
    for hint in graph["findings"]:
        a,b=hint["bytes"]
        pos=bisect_right(ends,a)
        if hint["signal"] in ("formula_lag","restatement") and pos<len(rows):
            s=rows[pos]
            loc=s["evidence"]
            if loc["start"]<=a and b<=loc["end"]:
                if (s["basis"]=="conflict" or ("narration" not in s["roles"] and
                        (s["roles"] or hint.get("detail")=="unknown"))):
                    continue
        out.append(hint)
    covered=set()
    for x in out:
        if x["rule"] in ("show_calculation","place_calculation"):
            a,b=x["bytes"]
            i=bisect_right(ends,a)
            while i<len(rows) and rows[i]["evidence"]["start"]<b:
                covered.add(rows[i]["sentence"])
                i+=1
    for r in rows:
        if "narration" not in r["roles"]:
            continue
        loc=r["evidence"]
        if r["sentence"] in covered:
            continue
        eq=bool(r["reviewed_links"] or r["nearby"])
        rule="place_calculation" if eq else "show_calculation"
        out.append({"rule":rule,"signal":"narration","node":r["sentence"],"basis":r["basis"],
                    "line":loc["line"],"end_line":loc["end_line"],"bytes":[loc["start"],loc["end"]],
                    "detail":"preserve_other_clauses" if len(r["roles"])>1 else "check_spoken_arithmetic"})
    # An earlier readout may trigger both the lag and repetition measures.
    # Keep both pieces of evidence in the graph but show one editing hint.
    unique={}
    for h in out:
        unique.setdefault((h["rule"],*h["bytes"]),h)
    return sorted(unique.values(),key=lambda h:h["bytes"])
