"""Reader-specific editing advice, independent of fitted probabilities and all gates."""
from __future__ import annotations

from bisect import bisect_right
from collections import Counter
import re

# English notes and their common Korean counterparts. A noun alone is not a
# finding when an inline equation is in apposition to it.
_OBJECT = re.compile(
    r"\b(?:the|this|that)\s+(?:shift|translation|displacement)\b"
    r"(?!\s+(?:operator|theorem|invariance|property|symmetry)\b)"
    r"|\b(?:horizontal|vertical)\s+(?:derivative|component|coordinate|direction|axis)s?\b"
    r"|\b(?:first|second)\s+(?:coordinate|component)\b"
    r"|(?:평행\s*)?이동량|(?:수평|수직)\s*(?:편미분|미분|성분|방향|좌표)"
    r"|(?:첫|두)\s*번째\s*성분",re.I)
_BEFORE = re.compile(r"[\s,]*(?:(?:is|denotes|represents|is called|is termed)\s+|은\s*|는\s*)?"
                     r"(?:(?:the|a|an)\s+)?",re.I)
_AFTER = re.compile(r"\s*(?:(?:by|of|is|denoted by|namely|with respect to)\s*|[,(]\s*|인\s*)?",re.I)
# These deliberately narrow patterns describe strings of operations, not
# explanations of a goal, a domain assumption, or a choice of method.
_OPERATIONS = re.compile(
    r"\b(?:times|multiplied by)\b[^.!?\n]{1,68}\b(?:plus|minus|times|squared)\b"
    r"|\b(?:equal to|equals|is)\s+(?:minus\s+)?(?:half|twice|the negative)\s+(?:of\s+)?the\b"
    r"|\b(?:the\s+)?(?:left|right)\s+endpoint\s+(?:sets|fixes|makes)\b"
    r"|\b(?:subtract|add)\s+the\s+(?:shift|displacement)\s+(?:from|to)\b"
    r"|\b(?:the\s+)?mixed derivative in the reverse order\b"
    r"|(?:곱한|곱하고|제곱한)\s*[^.!?\n]{0,38}(?:더하|뺀|더한|빼면|곱한)",re.I)
_SCENARIO = re.compile(r"^(?:imagine|picture|consider a (?:rod|particle|spring|sensor))\b",re.I)

GUIDE = {
    "verbal_calculation":"식으로 전개할 수 있는 계산은 등식으로 보이고, 문장에는 그 계산을 택한 이유를 남긴다.",
    "formula_late":"계산을 먼저 문장으로 읽어 주고 뒤에서 식을 반복하는지 확인한다. 필요한 이유를 해당 식에 바로 붙인다.",
    "missing_derivation":"가정과 결론을 잇는 중간식이나 적용한 결과를 한 곳에서 확인할 수 있게 한다.",
    "unnamed_object":"표현이 가리키는 기호를 바로 붙이거나 그 기호를 직접 쓴다.",
    "optional_lead":"도입을 지워도 수학적 가정과 문제가 온전히 남는다면 문제부터 시작한다.",
}


def step_checks(record):
    """Uses only the existing hash-bound step annotations. Counts stay untouched."""
    steps = record["steps"]
    if steps and record["counts"]["neither"]==len(steps):
        yield "missing_derivation",None,None
    for step in steps:
        formula,words = step["formula"],step["verbal"]
        if not words:
            continue
        if not formula:
            yield "verbal_calculation",step["id"],words
        elif words["end"]<=formula["start"]:
            yield "formula_late",step["id"],words


def _paired(nodes,index,text,match,raw):
    start,end = nodes[index][1:3]
    if index+1<len(nodes):
        following,a,_,display = nodes[index+1]
        if (following=="Equation" and not display and not raw[end:a].strip()
                and _AFTER.fullmatch(text[match.end():])):
            return True
    if index>0:
        previous,_,b,display = nodes[index-1]
        if (previous=="Equation" and not display and not raw[b:start].strip()
                and _BEFORE.fullmatch(text[:match.start()])):
            return True
    return False


def advice(raw,events,starts,record):
    lo,hi = record["bytes"]
    nodes = [q for q in events if lo<=q[1]<q[2]<=hi]
    findings = []
    counts = Counter()

    def add(rule,start,end,kind,step=None):
        counts[rule]+=1
        if len(findings)<100:
            findings.append({"rule":rule,"line":bisect_right(starts,start),"bytes":[start,end],
                             "evidence":kind,"step":step})

    for rule,step,ref in step_checks(record):
        start,end = (ref["start"],ref["end"]) if ref else (lo,hi)
        if rule=="formula_late":
            from .sentence_roles import candidates
            tags=candidates(raw[start:end].decode())
            if tags and "narration" not in tags:
                continue
        add(rule,start,end,"step_rubric",step)

    for index,(kind,start,stop,_) in enumerate(nodes):
        if kind!="Text":
            continue
        text = raw[start:stop].decode()
        for rule,pattern in (("unnamed_object",_OBJECT),("verbal_calculation",_OPERATIONS)):
            if rule=="verbal_calculation" and record["steps"]:
                continue  # the reviewed step rubric takes precedence over lexical hints
            for match in pattern.finditer(text):
                if rule=="unnamed_object" and _paired(nodes,index,text,match,raw):
                    continue
                a = start+len(text[:match.start()].encode())
                add(rule,a,a+len(match.group().encode()),"wording")
                break  # one hint per rule and text node
    # Restrict this hint to an annotated preface. No general penalty for physics.
    scores = record["scores"]
    if scores["problem_latency"]==scores["physical_intuition"]==1:
        first = next((q for q in nodes if q[0] in ("Equation","Text")),None)
        if first and first[0]=="Text" and _SCENARIO.match(raw[first[1]:first[2]].decode()):
            add("optional_lead",first[1],first[2],"context_and_wording")
    return {"format":"math-reader-advice-v1","advisory_only":True,"affects_predictions":False,
            "counts":dict(counts),"guidance":{k:GUIDE[k] for k in counts},
            "findings":sorted(findings,key=lambda x:x["bytes"]),"truncated":sum(counts.values())>len(findings)}
