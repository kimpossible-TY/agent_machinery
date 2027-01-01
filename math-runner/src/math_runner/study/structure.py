"""Source locations, declared argument relations and fallible wording cues."""
from __future__ import annotations

from bisect import bisect_right
from collections import Counter
import re

from .._reader_preferences import POLICY
from .files import digest
from .relations import BOUND, ROLES, declarations
from .writing_feedback import _AFTER, _BEFORE, _OBJECT, _OPERATIONS, _SCENARIO

FORMAT = "math-passage-structure-v1"
SIGNALS = ("verbal_only", "formula_lag", "restatement", "unpaired_mention",
           "reconstruction", "optional_lead")
RULE = dict(zip(SIGNALS, ("show_calculation", "place_calculation", "place_calculation",
                          "name_object", "check_dependency", "useful_motivation"), strict=True))

_SENTENCE = re.compile(r"[.?!。！？]+(?=\s|$)")
_CUES = {
    "purpose": r"\b(?:in order to|to (?:prove|find|show|compute|isolate|see|recover|compare))\b|위해",
    "calculation": r"\b(?:differentiat\w*|integrat(?:e|ing)|subtract|factor(?:ing)?|split|multiply)\b|미분하|적분하",
    "justification": r"\b(?:since|because|by (?:the |smoothness)|using|commute)\b|이므로|의해",
    "interpretation": r"\b(?:means|corresponds to|represents|interpret)\b|뜻한다|의미한다",
    "motivation": r"\b(?:imagine|picture|why|what|how|which)\b|왜|어떻게",
}
_ROLES = {k:re.compile(v, re.I) for k,v in _CUES.items()}
# Allow "the horizontal derivative of the first component $partial_x v_1$"
# to count as one reference. A candidate symbol is not a semantic match.
_NAMES = re.compile(
    r"\b(?:horizontal|vertical)\s+derivative\s+of\s+the\s+(?:first|second)\s+component\b"
    r"|" + _OBJECT.pattern + r"|\b(?:the|this|that)\s+(?:horizontal|vertical)\b"
    r"(?!\s+(?:derivative|component|coordinate|direction|axis)s?\b)", re.I)


def _overlap(left, right):
    return left and right and left["start"] < right["end"] and right["start"] < left["end"]


def _order(x, y):
    if not x or not y:
        return "unknown"
    if _overlap(x, y):
        return "overlap"
    return "before" if x["end"] <= y["start"] else "after"


def _local(nodes, i, text, match, raw):
    """Return the adjacent inline formula, if unique and in apposition."""
    _,start,end,_ = nodes[i]
    options = []
    if i+1 < len(nodes):
        k,a,b,display = nodes[i+1]
        if (k=="Equation" and not display and not raw[end:a].strip()
                and _AFTER.fullmatch(text[match.end():])):
            options.append((a,b))
    if i:
        k,a,b,display = nodes[i-1]
        if (k=="Equation" and not display and not raw[b:start].strip()
                and _BEFORE.fullmatch(text[:match.start()])):
            options.append((a,b))
    return options[0] if len(options)==1 else None


def signals_from_evidence(record, support, references, prerequisites):
    """No rubric means unobserved step coverage. Word cues alone cannot establish it."""
    n = record["counts"]["required"]
    stats = {key:len(set(indices)) for key,indices in support.items()}
    signals = {k:(stats[k]/n if n else None) for k in SIGNALS[:3]}
    n_missing = sum(s["status"]=="unexpressed" for s in prerequisites)
    n_used = sum(s["status"]!="unobserved_consumer" for s in prerequisites)
    missing_share = record["counts"]["neither"]/n if n else None
    gaps = [x for x in (missing_share,n_missing/n_used if n_used else None) if x is not None]
    signals.update(reconstruction=max(gaps,default=None),
                   unpaired_mention=stats["unpaired_mention"]/max(1,len(references)),
                   optional_lead=float(bool(stats["optional_lead"])))
    return signals


class _Graph:
    def __init__(self, raw, starts, record):
        self.raw, self.starts, self.record = raw, starts, record
        self.nodes, self.edges, self.findings = [], [], []
        self.units, self.positions = [], []
        self.by_start = {}
        self.step_links = []
        self.refs = []
        self.prerequisites = []
        self.signals = {k:[] for k in SIGNALS}

    def span(self, a, b):
        return {"start":a, "end":b, "line":bisect_right(self.starts,a),
                "end_line":bisect_right(self.starts,b-1), "sha256":digest(self.raw[a:b])}

    def add(self, kind, evidence, basis, **extra):
        idx = len(self.nodes)
        if idx >= 12000:
            raise ValueError("Measure a smaller section for a local argument graph")
        if evidence and "end_line" not in evidence:
            evidence = self.span(evidence["start"],evidence["end"])
        self.nodes.append({"kind":kind, "evidence":evidence, "basis":basis, **extra})
        return idx

    def edge(self, src, kind, dst, basis, **extra):
        self.edges.append({"from":src, "kind":kind, "to":dst, "basis":basis, **extra})

    def locate(self, span):
        """Look up a single enclosing sentence by UTF-8 byte offset."""
        if not span:
            return None
        i = bisect_right(self.positions,span["start"])-1
        if i >= 0:
            idx = self.units[i]
            if span["end"] <= self.nodes[idx]["evidence"]["end"]:
                return idx
        return None

    def hint(self, key, node, evidence, basis, *, detail=None):
        self.signals[key].append(node)
        loc = evidence or self.span(*self.record["bytes"])
        self.findings.append({"rule":RULE[key], "signal":key, "node":node,
                              "line":loc["line"], "end_line":bisect_right(self.starts,loc["end"]-1),
                              "bytes":[loc["start"], loc["end"]], "basis":basis, "detail":detail})

    def segment(self, events):
        """Group visible text and inline math, keeping display boundaries and byte positions."""
        parts, openings = [], []
        paragraph = 0
        at_start = True

        def flush():
            nonlocal at_start
            if not parts:
                return
            phrases = [self.raw[a:b].decode() for k,a,b in parts if k=="Text"]
            if any(any(c.isalnum() for c in p) for p in phrases):
                words = " ".join(phrases)
                roles = [key for key,pattern in _ROLES.items() if pattern.search(words)]
                arithmetic = _OPERATIONS.search(words)
                if arithmetic and "calculation" not in roles:
                    roles.append("calculation")
                self.positions.append(parts[0][1])
                idx = self.add("sentence",self.span(parts[0][1],parts[-1][2]),"segmentation",
                               candidate_roles=roles,paragraph=paragraph)
                self.units.append(idx)
                if at_start:
                    openings.append(idx)
                    at_start = False
                for k,a,_ in parts:
                    if k=="Equation":
                        self.edge(idx,"contains",self.by_start[a],"syntax")
                if not self.record["steps"] and arithmetic:
                    self.hint("verbal_only",idx,self.nodes[idx]["evidence"],"wording",
                              detail="arithmetic_cue_only")
            parts.clear()

        for k,a,b,display in events:
            if k in ("Parbreak","Marker","Heading"):
                flush()
                paragraph += 1
                if k=="Heading":
                    at_start = True
            elif k=="Equation":
                if display:
                    flush()
                self.by_start[a] = self.add("equation",self.span(a,b),"syntax",
                                            display=display,paragraph=paragraph)
                if not display:
                    parts.append((k,a,b))
            elif k=="Text":
                text = self.raw[a:b].decode()
                offset = 0
                for match in _SENTENCE.finditer(text):
                    piece = text[offset:match.end()]
                    end = a + len(piece.encode())
                    start = a + len(piece.encode())-len(piece.lstrip().encode())
                    if start < end:
                        parts.append((k,start,end))
                    flush()
                    a,offset = end,match.end()
                if a < b and self.raw[a:b].strip():
                    parts.append((k,a+len(self.raw[a:b])-len(self.raw[a:b].lstrip()),b))
        flush()

        # An unannotated draft gives order but no proof that two units restate one another.
        timeline = sorted((*self.units,*self.by_start.values()),
                          key=lambda i:self.nodes[i]["evidence"]["start"])
        arithmetic = set(self.signals["verbal_only"])
        waiting = []
        for idx in timeline:
            node = self.nodes[idx]
            if node["kind"]=="sentence":
                if (not self.record["steps"] and "calculation" in node["candidate_roles"]
                        and idx in arithmetic):
                    waiting.append(idx)
            elif node["display"]:
                for src in waiting:
                    unit = self.nodes[src]
                    loc = unit["evidence"]
                    if node["paragraph"] == unit["paragraph"] and loc["end"]-loc["start"] >= 60:
                        self.edge(src,"precedes_display",idx,"position",content_relation="unknown")
                        self.hint("formula_lag",src,loc,"wording_and_position",
                                  detail="check_later_display")
                waiting.clear()
        for offset,key in enumerate(openings):
            first = self.nodes[key]
            loc = first["evidence"]
            cues = self.record["scores"]
            annotated = cues["problem_latency"] == cues["physical_intuition"] == 1
            end = openings[offset+1] if offset+1<len(openings) else len(self.nodes)
            if (_SCENARIO.match(self.raw[loc["start"]:loc["end"]].decode())
                    and (annotated or any(self.nodes[j]["kind"]=="sentence"
                                          and self.nodes[j]["paragraph"]>first["paragraph"]
                                          for j in range(key+1,end)))):
                self.hint("optional_lead",key,loc,
                          "context_and_wording" if annotated else "wording_only",
                          detail="test_removing_opening")

    def attach(self, ref, kind):
        if not ref:
            return None
        if kind != "formula":
            idx = self.locate(ref)
            if idx is not None:
                return idx
            # One declared span can cover more than one segmented sentence.
            # Preserve the literal span and connect each overlap separately.
            idx = self.add("fragment",ref,"literal")
            start = max(0,bisect_right(self.positions,ref["start"])-1)
            stop = bisect_right(self.positions,ref["end"]-1)
            for unit in self.units[start:stop]:
                if _overlap(ref,self.nodes[unit]["evidence"]):
                    self.edge(idx,"overlaps",unit,"position")
            return idx
        i = bisect_right(self.equations,ref["start"])-1
        if i >= 0:
            idx = self.by_start[self.equations[i]]
            if ref["end"] <= self.nodes[idx]["evidence"]["end"]:
                return idx
        raise ValueError("Formula evidence must lie inside a selected equation")

    def argument(self, items, links):
        """The rubric establishes evidence coverage. Only declared links assert meaning."""
        self.equations = sorted(self.by_start)
        named = {}
        steps = {s["id"]:s for s in self.record["steps"]}
        for name, step in steps.items():
            anchors = [x for x in (step["verbal"],step["formula"]) if x]
            named[name] = self.add("step",min(anchors,key=lambda x:x["start"],default=None),
                                   "rubric",id=name)
        for name, item in items.items():
            anchor = item["evidence"]
            n = named[name] = self.add(item["kind"],anchor,"declaration",id=name)
            kind = "formula" if item.get("in_formula") else "verbal"
            unit = self.attach(anchor,kind)
            if unit is not None:
                self.edge(n,"located_in",unit,"syntax")

        semantic = {}
        for src, relation, dst in links:
            left, right = named[src],named[dst]
            x,y = (self.nodes[i]["evidence"] for i in (left,right))
            if relation in BOUND:
                y = steps[dst]["formula"]
                if not y:
                    raise ValueError("A restatement or complement needs a displayed or inline step")
                semantic.setdefault(dst,[]).append((x,relation,left))
            position = _order(x,y)
            self.edge(left,relation,right,"declaration",order=position)
            if relation=="requires":
                status = ("unobserved_consumer" if not x else "unexpressed" if not y
                          else {"before":"later","after":"earlier","overlap":"together"}[position])
                self.prerequisites.append({"consumer":left,"required":right,"status":status})
                if status=="unexpressed":
                    self.hint("reconstruction",right,x,"declared_dependency",
                              detail="required_evidence_absent")
            if relation=="refers_to":
                xi,yi = self.locate(x),self.locate(y)
                local = xi is not None and xi==yi and max(y["start"]-x["end"],x["start"]-y["end"])<=24
                self.refs.append({"mention":left, "object":right, "binding":"declared",
                                  "placement":"local" if local else "distant"})
                if not local:
                    self.hint("unpaired_mention",left,x,"declaration",detail="distant_symbol")

        for name, step in steps.items():
            n = named[name]
            f,v = step["formula"],step["verbal"]
            for key,loc in (("formula",f),("verbal",v)):
                if loc:
                    unit = self.attach(loc,key)
                    self.edge(n,key,unit,"rubric",evidence=loc)
            order = _order(v,f)
            explicit = [(rel,j) for x,rel,j in semantic.get(name,[]) if _overlap(x,v)]
            if len({rel for rel,j in explicit}) > 1:
                raise ValueError("Conflicting roles for the same annotated step evidence")
            meaning = explicit[0][0] if explicit else "unknown"
            self.step_links.append({"node":n, "verbal_vs_formula":order,
                                    "content_relation":meaning,
                                    "formula_present":bool(f), "verbal_present":bool(v)})
            if not (f or v):
                if n not in self.signals["reconstruction"]:
                    self.hint("reconstruction",n,None,"rubric",detail="step_not_shown")
            elif v and not f:
                self.hint("verbal_only",n,v,"rubric")
            elif order=="before" and meaning!="complements":
                self.hint("formula_lag",n,v,"rubric_and_position",detail=meaning)
            for loc,rel,j in semantic.get(name,[]):
                if rel=="restates":
                    self.hint("restatement",n,loc,"declaration",detail=_order(loc,f))
                    if _order(loc,f)=="before" and n not in self.signals["formula_lag"]:
                        self.hint("formula_lag",n,loc,"declaration",detail=rel)

    def references(self, events):
        """Adjacent inline formulas are candidates, never inferred mathematical identity."""
        assigned = {r["mention"] for r in self.refs}
        for n,node in enumerate(self.nodes):
            if node["kind"]=="mention" and n not in assigned:
                self.refs.append({"mention":n,"object":None,"binding":"unknown","placement":"unresolved"})
                self.hint("unpaired_mention",n,node["evidence"],"declaration",detail="check_local_symbol")
        covered = [self.nodes[x["mention"]]["evidence"] for x in self.refs]
        for i,(k,a,b,_) in enumerate(events):
            if k!="Text":
                continue
            text = self.raw[a:b].decode()
            pos = 0
            offset = a
            for match in _NAMES.finditer(text):
                start = offset+len(text[pos:match.start()].encode())
                pos = match.end()
                offset = start+len(match.group().encode())
                loc = self.span(start,offset)
                if any(_overlap(loc,x) for x in covered):
                    continue
                n = self.add("mention",loc,"wording")
                sentence = self.locate(loc)
                if sentence is not None:
                    self.edge(n,"located_in",sentence,"syntax")
                adjacent = _local(events,i,text,match,self.raw)
                obj = None
                if adjacent:
                    obj = self.add("object",self.span(*adjacent),"candidate")
                    self.edge(obj,"located_in",self.by_start[adjacent[0]],"syntax")
                    self.edge(n,"candidate_object",obj,"adjacency")
                else:
                    self.hint("unpaired_mention",n,loc,"wording",detail="check_local_symbol")
                self.refs.append({"mention":n, "object":obj, "binding":"unknown",
                                  "placement":"adjacent" if adjacent else "unresolved"})

    def finish(self, spec):
        record = self.record
        n = len(self.step_links)
        signals = signals_from_evidence(record,self.signals,self.refs,self.prerequisites)
        result = {"format":FORMAT, "policy":POLICY, "advisory_only":True,
                  "source_sha256":record["source_sha256"], "lines":record["lines"],
                  "passage_sha256":record["passage_sha256"], "writing_sha256":digest(record),
                  "relations_sha256":digest(spec) if spec is not None else None,
                  "nodes":self.nodes, "edges":self.edges, "steps":self.step_links,
                  "references":self.refs, "prerequisites":self.prerequisites,
                  "signals":signals, "support":self.signals,
                  "coverage":{"rubric_steps":n, "declared_dependencies":len(self.prerequisites),
                              "reviewed_bindings":sum(x["binding"]=="declared" for x in self.refs),
                              "candidate_mentions":len(self.refs),
                              "roles":dict(Counter(x["kind"] for x in self.nodes if x["kind"] in ROLES))},
                  "findings":sorted(self.findings,key=lambda h:h["bytes"])}
        return {**result,"graph_sha256":digest(result)}


def build(raw, events, starts, record, relations=None):
    lo,hi = record["bytes"]
    chosen = [x for x in events if lo<=x[1]<x[2]<=hi]
    items,links = declarations(relations,raw,chosen,starts,record)
    graph = _Graph(raw,starts,record)
    graph.segment(chosen)
    graph.argument(items,links)
    graph.references(chosen)
    return graph.finish(relations)
