"""Three distinct writing traits. Semantic evidence is explicit and bound to Typst nodes."""
from __future__ import annotations

from bisect import bisect_right
from collections import Counter
import re

from .files import digest

SPLIT = ("symbolic_density", "derivation_explicitness", "verbal_redundancy")
CONTEXT = ("problem_latency", "physical_intuition")
AXES = SPLIT + CONTEXT
RECORD = "math-writing-traits-v1"
BUNDLE = "math-writing-bundle-v1"


def sha(value):
    return isinstance(value, str) and bool(re.fullmatch("[0-9a-f]{64}", value))


def label(value):
    return isinstance(value, str) and value.strip() == value and 0 < len(value) <= 120


def fraction(x):
    return type(x) in (int, float) and 0 <= x <= 1


def _anchor(raw, nodes, starts, kind, fragment):
    if fragment is None:
        return None
    if not isinstance(fragment, str) or not fragment.strip() or len(fragment) > 4096:
        raise ValueError("Use a nonempty evidence fragment or null")
    needle = fragment.encode()
    hits = []
    for k, a, b in nodes:
        if k != kind:
            continue
        pos = raw.find(needle, a, b)
        if pos != -1:
            if hits or raw.find(needle, pos+1, b) != -1:
                raise ValueError(f"Ambiguous {kind} evidence. Use a longer literal")
            hits.append(pos)
    if not hits:
        raise ValueError(f"No matching {kind} evidence inside the selected range")
    start = hits[0]
    return {"start": start, "end": start+len(needle), "line": bisect_right(starts,start),
            "sha256": digest(needle)}


def _scores(math_chars, prose_chars, steps):
    total = math_chars+prose_chars
    counts = Counter((s["formula"] is not None, s["verbal"] is not None) for s in steps)
    n = len(steps)
    return {
        "symbolic_density": round(math_chars/total, 6) if total else None,
        "derivation_explicitness": (counts[1,0]+counts[1,1])/n if n else None,
        "verbal_redundancy": (counts[0,1]+counts[1,1])/n if n else None,
    }, {
        "required": n, "formula_only": counts[1,0], "verbal_only": counts[0,1],
        "both": counts[1,1], "neither": counts[0,0],
    }


def annotate(raw, events, starts, measurement, rubric=None):
    """Keep evidence positions and hashes. Do not echo the source or free-text notes."""
    lo,hi = measurement["lines"]
    start = starts[lo-1]
    stop = starts[hi] if hi < len(starts) else len(raw)
    totals = measurement["totals"]
    math_chars, prose_chars = totals["math_chars"], totals["prose_chars"]
    steps, context, name = [], {}, None
    if rubric is not None:
        if (not isinstance(rubric,dict) or rubric.get("source_sha256") != measurement["source_sha256"]
                or digest(rubric.get("lines")) != digest([lo,hi]) or not label(rubric.get("rubric"))
                or not isinstance(rubric.get("steps"),list) or not 1 <= len(rubric["steps"]) <= 128):
            raise ValueError("Step rubric must match file hash and line range and list 1 to 128 steps")
        name = rubric["rubric"]
        context = rubric.get("context",{})
        if (not isinstance(context,dict) or not context.keys() <= set(CONTEXT)
                or not all(fraction(v) for v in context.values())):
            raise ValueError("Context uses problem_latency and physical_intuition in [0,1]")
        nodes = [(k,a,b) for k,a,b,_ in events if start <= a < b <= stop and k in ("Equation","Text")]
        for s in rubric["steps"]:
            if not isinstance(s,dict) or s.keys() != {"id","formula","verbal"} or not label(s["id"]):
                raise ValueError("Each step needs id, formula and verbal. Use null for absent evidence")
            steps.append({"id":s["id"],
                          "formula":_anchor(raw,nodes,starts,"Equation",s["formula"]),
                          "verbal":_anchor(raw,nodes,starts,"Text",s["verbal"])})
    scores, counts = _scores(math_chars,prose_chars,steps)
    record = {
        "format": RECORD, "source_sha256": measurement["source_sha256"],
        "passage_sha256": digest(raw[start:stop]), "lines": [lo,hi],
        "bytes": [start,stop], "math_chars": math_chars, "prose_chars": prose_chars,
        "scores": {**scores,**{k:context.get(k) for k in CONTEXT}},
        "rubric": name, "steps": steps, "counts": counts,
        "status": "annotated" if steps else "needs_step_rubric",
    }
    if steps:
        validate_record(record, complete=False)
    else:
        record["step_template"] = {"source_sha256":measurement["source_sha256"],
                                   "lines":[lo,hi], "rubric":"", "steps":[], "context":{}}
    return record


def validate_record(record, *, complete=True):
    """Recompute scores from evidence flags before fitting or applying a profile."""
    if (not isinstance(record,dict) or record.get("format") != RECORD
            or record.get("status") != "annotated" or not label(record.get("rubric"))
            or not all(sha(record.get(k)) for k in ("source_sha256","passage_sha256"))
            or not isinstance(record.get("steps"),list) or not 1 <= len(record["steps"]) <= 128):
        raise ValueError("Use an annotated writing measurement with a source and passage hash")
    for key, minimum in (("lines",1),("bytes",0)):
        v = record.get(key)
        if (not isinstance(v,list) or len(v)!=2 or any(type(i) is not int for i in v)
                or not minimum <= v[0] <= v[1] <= 1 << 20):
            raise ValueError("Invalid measurement range")
    start, stop = record["bytes"]
    lo, hi = record["lines"]
    m, p = record.get("math_chars"), record.get("prose_chars")
    if (any(type(v) is not int or v<0 for v in (m,p)) or not 0 < m+p <= stop-start):
        raise ValueError("Invalid Typst character counts")
    ids, spans = set(), []
    for step in record["steps"]:
        if (not isinstance(step,dict) or step.keys() != {"id","formula","verbal"}
                or not label(step["id"]) or step["id"] in ids):
            raise ValueError("Use unique derivation step ids")
        ids.add(step["id"])
        for key in ("formula","verbal"):
            e = step[key]
            if e is None:
                continue
            if (not isinstance(e,dict) or not sha(e.get("sha256"))
                    or any(type(e.get(k)) is not int for k in ("line","start","end"))
                    or not lo <= e["line"] <= hi or not start <= e["start"] < e["end"] <= stop):
                raise ValueError("Evidence outside the annotated selection")
            spans.append((e["start"],e["end"]))
    spans.sort()
    if any(a[1] > b[0] for a,b in zip(spans,spans[1:])):
        raise ValueError("One evidence span cannot count for multiple steps")
    expected, counts = _scores(m,p,record["steps"])
    scores = record.get("scores")
    if (not isinstance(scores,dict) or scores.keys() != set(AXES)
            or any(not fraction(scores[k]) or scores[k] != v for k,v in expected.items())
            or digest(record.get("counts")) != digest(counts)
            or any(not fraction(scores[k]) and (complete or scores[k] is not None) for k in CONTEXT)):
        raise ValueError("Check recomputed writing scores and both context coordinates")
    return tuple(scores[k] for k in AXES)


def evidence_groups(record):
    """Describe observed operations independently of any reader preference fit."""
    groups = {"formula_only":[], "verbal_only":[], "both":[], "neither":[]}
    for step in record["steps"]:
        kind = (("both" if step["verbal"] else "formula_only") if step["formula"] else
                ("verbal_only" if step["verbal"] else "neither"))
        groups[kind].append(step["id"])
    return groups


def bundle(data):
    """Resolve local topic keys without requiring any model decisions."""
    if (not isinstance(data,dict) or data.get("format")!=BUNDLE
            or data.get("axes")!=list(AXES) or not isinstance(data.get("topics"),list)
            or not 1 <= len(data["topics"]) <= 100 or not isinstance(data.get("by_passage"),dict)):
        raise ValueError("Expected a writing bundle with five ordered axes and 1 to 100 topics")
    seen, names, groups = set(), set(), set()
    for topic in data["topics"]:
        if (not isinstance(topic,dict) or not label(topic.get("id")) or topic["id"] in names
                or not isinstance(topic.get("passages"),list) or len(topic["passages"])!=13):
            raise ValueError("Use unique topic ids with 13 passages each")
        rubric = None
        names.add(topic["id"])
        for h in topic["passages"]:
            if not sha(h) or h in seen or h not in data["by_passage"]:
                raise ValueError("Missing or repeated passage in the writing bundle")
            seen.add(h)
            r = data["by_passage"][h]
            validate_record(r)
            sig = r["rubric"], [s["id"] for s in r["steps"]]
            if r["passage_sha256"] != h or (rubric is not None and sig != rubric):
                raise ValueError("Passage key or within-topic derivation rubric mismatch")
            rubric = sig
        if rubric[0] in groups:
            raise ValueError("Keep variants of one derivation rubric together in one topic")
        groups.add(rubric[0])
    if seen != data["by_passage"].keys():
        raise ValueError("Unassigned passage measurements")
    return data
