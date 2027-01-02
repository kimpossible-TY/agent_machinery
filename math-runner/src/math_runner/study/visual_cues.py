"""Narrow source-only suggestions. Never infer algebraic validity or rendered marks."""
from __future__ import annotations

from bisect import bisect_left
from collections import Counter
import re

from .._reader_preferences import GUIDANCE

# Only unambiguous short syntactic shapes. No interpretation of a user's macros.
_PRODUCT = re.compile(r"([A-Za-z])\(([A-Za-z])([+-])([A-Za-z])\)=\1\2\3\1\4")
_MOVE = re.compile(r"([A-Za-z])([+-])([A-Za-z])=([A-Za-z])(?:<=>|==>|⇔|⇒)\1=\4([+-])\3")
_FACTOR = re.compile(r"\(\(([a-zA-Z][+-]\d{1,5})\)\([^()]{1,24}\)\)/\(\1\)=")
_NARRATION = (
    (r"\b(?:common factors? cancel(?:s|led)?|cancel(?:ling)? the common factor|"
     r"endpoint conditions remove this term|boundary term (?:vanishes|is zero))\b|"
     r"공통인수.{0,8}약분|경계항.{0,10}사라", "mark_cancellation","elimination"),
    (r"\b(?:move (?:this|the) term (?:to|across)|distribute (?:the|this) factor|"
     r"collect (?:the )?like terms)\b|이항하|분배법칙|동류항", "trace_terms","correspondence"),
)
_MARK = re.compile(r"(?<![\w.])(?:math\.)?(?:cancel(?:mark)?|[rbp]?mark(?:ul)?|"
                   r"underbrace|overbrace|underbracket|overbracket|underline|overline)\s*\(")


def _shape(expr):
    if any(x in expr for x in ('#','"','//','/*','`','\\')) or _MARK.search(expr):
        return None
    s="".join(expr[1:-1].split()).rstrip(".")
    if _FACTOR.search(s):
        return "mark_cancellation","possible_common_factor"
    if _PRODUCT.fullmatch(s):
        return "trace_terms","possible_distribution"
    move=_MOVE.fullmatch(s)
    if move and move[2]!=move[5]:
        return "trace_terms","possible_transposition"
    if ("=" in s and len(s)>=36 and s.count("+")+s.count("-")>=5 and
            len([k for k,v in Counter(re.findall(r"\b[A-Za-z]_\d+\b",expr)).items() if v>=2])>=2):
        return "trace_terms","repeated_indexed_objects"
    return None


def suggest(raw,events,graph,roles):
    nodes=graph["nodes"]
    words=[(a,b) for kind,a,b,_ in events if kind=="Text"]
    lines={}
    for row in roles["sentences"]:
        refs=[near["target"] for near in row["nearby"] if nodes[near["target"]].get("display")]
        if len(refs)!=1:
            continue
        e=row["evidence"]
        i=bisect_left(words,(e["start"],))
        if i and words[i-1][1]>e["start"]:
            i-=1
        parts=[]
        while i<len(words) and words[i][0]<e["end"]:
            a,b=words[i]
            parts.append(raw[max(a,e["start"]):min(b,e["end"])].decode())
            i+=1
        prose=" ".join(parts)
        for pat,rule,key in _NARRATION:
            if re.search(pat,prose,re.I):
                lines[refs[0]]=(rule,key)
                break
    out=[]
    for i,node in enumerate(nodes):
        if node["kind"]!="equation" or not node["display"]:
            continue
        loc=node["evidence"]
        a,b=loc["start"],loc["end"]
        expr=raw[a:b].decode()
        if len(expr)>4096 or _MARK.search(expr) or "#" in expr:
            continue
        cue=_shape(expr) or lines.get(i)
        if cue:
            rule,signal=cue
            out.append({"rule":rule,"signal":signal,"node":i,"basis":"source_candidate",
                        "line":loc["line"],"end_line":loc["end_line"],"bytes":[a,b],
                        "detail":"check_if_a_direct_cue_reduces_search"})
    counts=dict(Counter(x["rule"] for x in out))
    return {"format":"math-visual-cues-v1","source_sha256":graph["source_sha256"],
            "advisory_only":True,"call_count":0,"gate_changed":False,"rendered":False,
            "counts":counts,"guidance":{k:GUIDANCE[k] for k in counts},
            "findings":out[:100],"truncated":len(out)>100}
