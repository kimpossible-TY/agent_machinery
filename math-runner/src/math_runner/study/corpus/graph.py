"""Occurrence graph. Node and edge spans always refer back to the original UTF-8 bytes."""
from __future__ import annotations

from bisect import bisect_right
from collections import Counter, defaultdict
import re

from ..files import digest
from ..measure import measure
from .syntax import CALLS

M,D,V="math","discourse","visual"
TOKEN_KINDS={"MathText","MathIdent","MathShorthand","MathPrimes","Escape","Shorthand"}
EXPRESSIONS={"MathAttach","MathFrac","MathRoot","MathDelimited"}
ENVIRONMENTS={"theorem","definition","lemma","proposition","corollary","example","assumption","proof"}
BRACES={"underbrace","overbrace"}
STRIKES={"cancel","cancelmark"}
MARKS={"mark","markrect","markul","markuw","markub","markhl","markbox","bmark","rmark","pmark"}


class Graph:
    def __init__(self,entry,tree):
        self.t=tree
        self.file=entry
        self.fid=entry["id"]
        self.nodes={}
        self.edges=[]
        self.ops=[]
        self.counts=Counter(files=1)
        self.equations={}
        self.steps=defaultdict(list)
        self.symbols=defaultdict(list)
        self.calls=[]
        self.refs=[]
        self.anchors=[]
        self.notes=[]
        self.bindings=[]
        self.examples=[]
        self.premises=defaultdict(list)
        self.paragraphs=[0]
        self.parents={}
        self.displays=[]
        self.scopes={}
        self.eq_of={}
        self._prepare()

    def _prepare(self):
        t=self.t
        scopes=[]
        # Store scope identity by binder occurrence, never by parameter spelling alone.
        def visit(i,eq,env):
            n=t.nodes[i]
            if n.kind=="Equation":
                self.parents[i]=eq
                eq=i
            if n.kind=="Closure":
                key=t.scope(i)
                if key:
                    ident=f"{self.fid}:scope:{n.start}-{n.end}"
                    scopes.append((i,key))
                    env={**env,key:ident}
                else:
                    # An unknown callback may shadow an outer local scope.
                    params=[j for k in n.children if t.nodes[k].kind=="Params" for j in t.nodes[k].children]
                    if params:
                        env={**env,**{t.text(j):None for j in params if t.nodes[j].kind=="Ident"}}
            if n.kind in CALLS or n.kind in ("Label","Ref","LetBinding","Equation"):
                self.eq_of[i]=eq
                self.scopes[i]=env
            if eq is None:
                if n.kind=="Parbreak":
                    self.paragraphs.append(n.end)
                elif n.kind=="Heading" or n.kind=="Ident" and t.text(i) in ("paragraph-tab","paragraph_tab"):
                    self.paragraphs.append(n.start)
            for child in n.children:
                visit(child,eq,env)
                if env and t.nodes[child].kind=="LetBinding":
                    names={t.text(j) for j in t.nodes[child].children if t.nodes[j].kind=="Ident"}
                    if names.intersection(env):
                        env={**env,**{key:None for key in names.intersection(env)}}
        visit(0,None,{})
        self.paragraphs=sorted({x for x in self.paragraphs if x<len(t.raw)})
        for a,b in zip(self.paragraphs,self.paragraphs[1:]+[len(t.raw)],strict=True):
            self.add(D,"paragraph",t.span(a,b),None)
        for i,key in scopes:
            uid=self.add(D,"scope",t.loc(i),None,binder=key)
            self.edge(self.nodes[uid]["paragraph"],"contains",uid)

    def add(self,layer,kind,loc,eq,*,origin="syntax",status="observed",**attrs):
        ident=f'{self.fid}:{kind}:{loc["start"]}-{loc["end"]}'
        p=self.paragraphs[bisect_right(self.paragraphs,loc["start"])-1]
        pid=f"{self.fid}:p:{p}"
        if kind=="paragraph":
            ident=pid
        if kind=="equation":
            eq=ident
        record={"id":ident,"layer":layer,"kind":kind,"paragraph":pid,"equation":eq,
                "span":loc,"origin":origin,"status":status,**attrs}
        if ident in self.nodes and self.nodes[ident]!=record:
            raise ValueError("Conflicting graph node for the same span and type")
        self.nodes[ident]=record
        return ident

    def edge(self,left,relation,right,*,origin="syntax",status="observed",evidence=None):
        self.edges.append({"from":left,"kind":relation,"to":right,"origin":origin,
                           "status":status,"evidence":evidence or right})

    def op(self,kind,anchor,inputs,outputs,*,origin="declared",status="specified",
           candidates=(),premises=(),marks=(),**meta):
        i=len(self.ops)
        eq=self.nodes[anchor]["equation"]
        self.ops.append({"id":f"{self.fid}:op:{i}","kind":kind,"equation":eq,"evidence":anchor,
                         "inputs":inputs,"outputs":outputs,"candidates":list(candidates),
                         "premises":list(premises),"premise_candidates":list(self.premises.get(eq,())),
                         "marks":list(marks),"origin":origin,
                         "status":status,"mathematical_validity":"unknown","reading_goal":None,**meta})

    def term(self,index,eq):
        return self.range_term(self.t.loc(index),eq)

    def range_term(self,loc,eq):
        term=self.add(M,"term",loc,eq)
        if eq and term not in self._terms:
            self._terms.add(term)
            self.edge(eq,"contains",term)
            for pos,j in self.symbols[eq]:
                n=self.t.nodes[pos]
                if loc["start"]<=n.start and n.end<=loc["end"]:
                    self.edge(term,"contains",j)
        return term

    def build_math(self):
        t=self.t
        self._terms=set()
        def visit(i,eq,container,enclosing,code):
            n=t.nodes[i]
            if n.kind=="Equation":
                parent=eq
                eq=self.add(M,"equation",t.loc(i),None,display=n.display,parent_equation=parent,
                            in_definition=code)
                self.equations[i]=eq
                self.edge(parent or enclosing or self.nodes[eq]["paragraph"],"contains",eq)
                self.counts["display" if n.display else "inline"]+=1
                if parent:
                    self.counts["nested_equations"]+=1
                if code:
                    self.counts["equations_in_definitions"]+=1
                if n.display:
                    self.displays.append(eq)
                container=eq
            elif n.kind in CALLS:
                name,args,named=t.call(i)
                self.calls.append((i,name,args,named,eq))
                if name in ENVIRONMENTS:
                    enclosing=self.add(D if name=="proof" else M,name,t.loc(i),eq)
                    self.edge(self.nodes[enclosing]["paragraph"],"contains",enclosing)
            elif eq and n.kind in EXPRESSIONS:
                part=self.add(M,"expression",t.loc(i),eq,syntax_kind=n.kind)
                self.edge(container,"contains",part)
                container=part
            elif eq and n.kind in TOKEN_KINDS and not n.children and n.end>n.start:
                parent=t.nodes[t.parents[i]]
                if parent.kind=="MathCall" and i==parent.children[0]:
                    return
                label=t.text(i)
                k="symbol" if label[0].isalnum() else "operator"
                sym=self.add(M,k,t.loc(i),eq,syntax_kind=n.kind)
                self.edge(container,"contains",sym)
                self.symbols[eq].append((i,sym))
            elif eq and n.kind=="MathAlignPoint":
                mark=self.add(V,"alignment",t.loc(i),eq)
                self.edge(mark,"positions",eq)
            for child in n.children:
                visit(child,eq,container,enclosing,code or n.kind=="LetBinding")
        visit(0,None,None,None,False)
        for i,eq in self.equations.items():
            parts=[t.text(j) for j,_ in self.symbols[eq]]
            self.nodes[eq]["token_sha256"]=digest(parts) if parts else None
            self.nodes[eq]["occurrences"]=len(parts)
            if self.nodes[eq]["display"]:
                self.rows(i,eq)
        self.counts["math_occurrences"]=sum(map(len,self.symbols.values()))

    def rows(self,i,eq):
        t=self.t
        body=next((t.nodes[k] for k in t.nodes[i].children if t.nodes[k].kind=="Math"),None)
        if not body:
            return
        start=body.start
        stops=[t.nodes[k] for k in body.children if t.nodes[k].kind=="Linebreak"]
        for split in stops+[None]:
            end=body.end if split is None else split.start
            part=t.raw[start:end]
            a=start+len(part)-len(part.lstrip())
            b=start+len(part.rstrip())
            if a<b:
                step=self.add(M,"row",t.span(a,b),eq)
                self.edge(eq,"contains",step)
                if self.steps[eq]:
                    self.edge(self.steps[eq][-1],"precedes",step)
                self.steps[eq].append(step)
            if split is not None:
                start=split.end

    def row_at(self,eq,a):
        for key in self.steps.get(eq,()):
            loc=self.nodes[key]["span"]
            if loc["start"]<=a<loc["end"]:
                return key
        return None

    def discourse(self):
        """Keep the stable v0.6/0.8 measurements intact, including their shallower coverage."""
        old=measure(self.t.raw.decode(), None, structure=True, tree=self.t)
        graph,roles=old["structure"],old["sentence_roles"]
        self.legacy={"graph_sha256":graph["graph_sha256"],"roles_sha256":roles["roles_sha256"]}
        eq_at={n["span"]["start"]:key for key,n in self.nodes.items() if n["kind"]=="equation"}
        known={n["evidence"]["start"] for n in graph["nodes"] if n["kind"]=="equation"}
        self.counts["legacy_equations"]=len(known)
        for i,eq in self.equations.items():
            if self.t.nodes[i].start in known:
                continue
            if self.parents[i] is not None:
                self.counts["legacy_omitted_nested"]+=1
            else:
                p=self.t.parents[i]
                while p and self.t.nodes[p].kind not in ("Heading","Ref","Raw","Label"):
                    p=self.t.parents[p]
                tag=self.t.nodes[p].kind if p else "other"
                self.counts["legacy_omitted_"+tag.lower()]+=1
        legacy_sentences={}
        for r in roles["sentences"]:
            base=graph["nodes"][r["sentence"]]
            other=[s for s in base["candidate_roles"] if s in ("interpretation","motivation")]
            kinds=list(dict.fromkeys(r["roles"]+other))
            s=self.add(D,"sentence",r["evidence"],None,origin="inferred",
                       status="candidate" if kinds else "unknown",candidate_roles=kinds)
            legacy_sentences[r["sentence"]]=s
            self.edge(self.nodes[s]["paragraph"],"contains",s)
            loc=r["evidence"]
            prefix=self.t.raw[loc["start"]:loc["end"]].decode()[:100]
            assumption=None
            if re.match(r"(?i)^(?:suppose|assume|provided that|under the (?:assumption|hypothesis))\b|"
                        r"^.{0,40}(?:라고|이라) 가정",prefix):
                assumption=self.add(M,"assumption_candidate",loc,None,origin="inferred",status="candidate")
                self.edge(s,"may_state",assumption,origin="inferred",status="candidate")
                self.counts["assumption_candidates"]+=1
            for near in r["nearby"]:
                target=eq_at.get(graph["nodes"][near["target"]]["evidence"]["start"])
                if target:
                    self.edge(s,"nearby_"+near["order"],target,origin="inferred",status="candidate")
                    if assumption and near["order"]=="before":
                        self.premises[target].append(assumption)
                        self.edge(target,"possible_premise",assumption,origin="inferred",status="candidate")
        for link in graph["edges"]:
            if link["kind"]=="contains" and link["from"] in legacy_sentences:
                n=graph["nodes"][link["to"]]
                if n["kind"]=="equation" and n["evidence"]["start"] in eq_at:
                    self.edge(legacy_sentences[link["from"]],"contains",eq_at[n["evidence"]["start"]])
        self.counts["sentences"]=len(roles["sentences"])

    def extract(self, syntax=None):
        """Extract from the pinned tree, retaining the syntax argument for existing callers."""
        from .bindings import annotate
        from .operations import detect
        self.build_math()
        self.discourse()
        annotate(self)
        detect(self)
        self.connect_spans()
        return self

    def connect_spans(self):
        """Connect local evidence without treating nearby words as a mathematical proof."""
        inner=defaultdict(list)
        for key in self.equations.values():
            parent=self.nodes[key]["parent_equation"]
            if parent:
                inner[parent].append(key)
        for key,n in self.nodes.items():
            eq=n["equation"]
            if not eq or n["kind"] not in ("footnote","annotation","brace_caption","mark","brace",
                                             "callout","strike","term","alignment"):
                continue
            loc=n["span"]
            row=self.row_at(eq,loc["start"])
            if row and loc["end"]<=self.nodes[row]["span"]["end"]:
                self.edge(row,"contains",key)
            if n["layer"]==D:
                for child in inner[eq]:
                    span=self.nodes[child]["span"]
                    if loc["start"]<=span["start"] and span["end"]<=loc["end"]:
                        self.edge(key,"contains",child)

    def document(self):
        return {"format":"math-occurrence-graph-v1","collection":self.file["collection"],
                "file":self.fid,"source_sha256":self.t.sha,"legacy":self.legacy,
                "nodes":list(self.nodes.values()),"edges":self.edges,"operations":self.ops,
                "bindings":self.bindings,"counts":dict(self.counts)}
