"""Resolve static declarations within lexical scopes. Surface collisions and preserve unknowns."""
from __future__ import annotations

from bisect import bisect_right
from collections import Counter, defaultdict

from ..files import digest
from .graph import BRACES, D, MARKS, STRIKES, V
from .syntax import IGNORE

PROJECTS={"smooth-manifolds":"smooth_manifolds","partial-differential-equations":"Partial_Differential_Equations"}


def _key(g,i,used,*,owner=None,receiver=None):
    t=g.t
    if i is None:
        return None
    used.add(i)
    if t.nodes[i].kind=="Label":
        return ("literal",t.atom(i))
    name,args,_=t.call(i)
    if name.endswith(".tag") and len(args)==1:
        owner,receiver,i=i,name[:-4],args[0]
    scope=g.scopes.get(owner,{}).get(receiver)
    label=t.atom(i)
    return (scope,label) if scope and label else None


def _keys(g,i,used,owner,receiver):
    if i is None:
        return [None]
    t=g.t
    items=([j for j in t.nodes[i].children if t.nodes[j].kind not in IGNORE]
           if t.nodes[i].kind=="Array" else [i])
    return [_key(g,j,used,owner=owner,receiver=receiver) for j in items] or [None]


def _scope_link(g,uid,key):
    if key and key[0] in g.nodes and g.nodes[key[0]]["kind"]=="scope":
        g.edge(uid,"uses_scope",key[0],evidence=uid)


def _mark(g,i,name,args,named,eq,used):
    t=g.t
    mark=g.add(V,"mark",t.loc(i),eq,macro=name)
    if "color" in named:
        color=g.add(V,"ink_spec",t.loc(named["color"]),eq)
        g.edge(color,"styles",mark,origin="declared",status="specified")
    key=_key(g,named.get("tag"),used)
    _scope_link(g,mark,key)
    term=g.term(args[0],eq) if args else None
    if term:
        g.edge(mark,"marks",term,origin="declared",status="specified")
    if "tag" in named:
        g.anchors.append((eq,key,mark,term))
    g.counts["marks"]+=1


def _note(g,i,name,args,named,eq,used):
    t=g.t
    direct=name=="annot"
    visual=g.add(V,"callout",t.loc(i),eq,macro=name)
    receiver=name.split(".")[0] if "." in name else None
    keys=_keys(g,args[0] if args else None,used,i,receiver)
    for key in dict.fromkeys(keys):
        _scope_link(g,visual,key)
    label=next((j for j in args[1:] if t.nodes[j].kind=="ContentBlock"),None)
    body=None
    if label is not None:
        body=g.add(D,"annotation",t.loc(label),eq)
        g.edge(visual,"contains",body)
    for opt,k in named.items():
        if opt in ("pos","dx","dy","leader","anchor","offset","color"):
            attr=g.add(V,"placement",t.loc(k),eq,attribute=opt)
            g.edge(attr,"positions",visual,origin="declared",status="specified")
    single=direct and len(keys)==1 and t.nodes[args[0]].kind!="Array" if args else False
    g.notes.append((eq,keys,visual,body,single,direct))
    g.counts["annot" if direct else "other_annotation_calls"]+=1
    if direct and not eq:
        g.counts["annot_outside_equations"]+=1


def _wrapper_candidates(g,used):
    """A positional tag or a wrapper is a clue, not a verified macro expansion."""
    t=g.t
    possible=defaultdict(list)
    wrappers=defaultdict(list)
    for i,name,args,named,eq in g.calls:
        if name not in MARKS or not args:
            continue
        if eq and "tag" not in named:
            for arg in args[1:]:
                if t.call(arg)[0].endswith(".tag"):
                    key=_key(g,arg,used)
                    if key:
                        possible[eq,key].append(g.term(args[0],eq))
        elif not eq and "tag" in named:
            p=t.parents[i]
            while p and t.nodes[p].kind!="Closure":
                p=t.parents[p]
            if p and t.nodes[t.parents[p]].kind=="LetBinding":
                parts=t.nodes[p].children
                if t.nodes[parts[0]].kind!="Ident" or t.nodes[parts[1]].kind!="Params":
                    continue
                params=[k for k in t.nodes[parts[1]].children if t.nodes[k].kind=="Ident"]
                key=_key(g,named["tag"],used)
                if key and len(params)==1 and t.text(params[0])==t.text(args[0]):
                    wrappers[t.text(parts[0])].append((i,key))
    for i,name,args,_,eq in g.calls:
        if not eq or not args or name not in wrappers:
            continue
        for decl,key in wrappers[name]:
            if t.nodes[decl].start<t.nodes[i].start and key[0] in g.scopes[i].values():
                possible[eq,key].append(g.term(args[0],eq))
    return possible


def _bind(g,possible_terms):
    marks=defaultdict(list)
    unique=Counter()
    for eq,key,mark,term in g.anchors:
        if eq and key and term:
            marks[eq,key].append((mark,term))
    for eq,keys,_,_,single,_ in g.notes:
        if eq and keys[0] and single:
            unique[eq,keys[0]]+=1
    totals=Counter()
    linked=set()
    for eq,keys,visual,body,single,direct in g.notes:
        candidates=[marks.get((eq,key),[]) for key in keys]
        if not eq or not all(keys):
            status="unknown"
        elif len(set(keys))<len(keys):
            status="conflict"
        elif any(len(c)>1 for c in candidates):
            status="ambiguous"
        elif not all(candidates):
            status="unlinked"
        else:
            status="specified"
        possible=[m for group in candidates for m,_ in group]
        targets=[term for group in candidates for _,term in group] if status=="specified" else []
        shared=bool(single and unique[eq,keys[0]]>1)
        if shared:
            g.counts["shared_caption_calls"]+=1
        is_pair=bool(single and not shared and targets and g.nodes[eq]["display"] and body)
        inferred=[]
        if status=="unlinked":
            inferred=[node for k in keys for node in possible_terms.get((eq,k),())]
            if inferred:
                g.counts["unlinked_with_candidates"]+=1
                for term in inferred:
                    g.edge(visual,"possible_target",term,origin="inferred",status="candidate",evidence=visual)
        if is_pair:
            totals[eq]+=1
            g.examples.append((eq,body,targets[0]))
        if targets:
            linked.update(possible)
            for term in targets:
                g.edge(visual,"points_to",term,origin="declared",status=status,evidence=visual)
                if body:
                    g.edge(body,"describes",term,origin="declared",status=status,evidence=visual)
            g.op("annotation",visual,targets,[body] if body else [],candidates=targets,marks=possible)
        g.bindings.append({"call":visual,"equation":eq,"caption":body,"arity":len(keys),
                           "origin":"declared","status":status,"marks":possible,"targets":targets,
                           "direct_pair":is_pair,"shared":shared,"inferred_candidates":inferred,
                           "keys":[digest(k) if k else None for k in keys]})
        if direct:
            g.counts["annot_"+status]+=1
            if not single:
                g.counts["annot_grouped"]+=1
    g.counts["unlinked_tagged_marks"]=len(g.anchors)-len(linked)
    g.counts["duplicate_mark_keys"]=sum(len(v)>1 for v in marks.values())
    g.counts["pairs"]=sum(totals.values())
    g.counts["paired_equations"]=len(totals)
    g.counts["multi_pair_equations"]=sum(v>=2 for v in totals.values())


def _references(g,used):
    t=g.t
    ends=sorted((t.nodes[i].end,eq) for i,eq in g.equations.items())
    after=[b for b,_ in ends]

    def record(i,kind,key):
        eq=g.equations.get(g.eq_of[i])
        uid=g.add(D,kind,t.loc(i),eq,origin="declared",status="specified" if key else "unknown")
        _scope_link(g,uid,key)
        g.refs.append({"node":uid,"kind":kind,"key":digest(key) if key else None})
        if kind=="label":
            a=t.nodes[i].start
            pos=bisect_right(after,a)-1
            if pos>=0 and not t.raw[ends[pos][0]:a].strip(b" \r\n\t#"):
                g.edge(uid,"follows_equation",ends[pos][1],origin="syntax",evidence=uid)

    project=g.file["project"]
    for i,name,args,_,_ in g.calls:
        if name=="project-ref":
            target=PROJECTS.get(t.atom(args[0])) if len(args)>=2 else None
            label=t.atom(args[1]) if len(args)>=2 else None
            used.update(args)
            record(i,"reference",(target,label) if target and label else None)
        elif i not in used and name.endswith((".tag",".ref")):
            receiver,verb=name.rsplit(".",1)
            scope=g.scopes[i].get(receiver)
            text=t.atom(args[0]) if len(args)==1 else None
            record(i,"label" if verb=="tag" else "reference",(scope,text) if scope and text else None)
    for i,n in enumerate(t.nodes):
        if i in used:
            continue
        if n.kind=="Label":
            # A label passed as a function argument is not a declaration in markup.
            if t.nodes[t.parents[i]].kind=="Markup":
                record(i,"label",(project,t.atom(i)))
        elif n.kind=="Ref":
            key=t.text(n.children[0])[1:]
            record(i,"reference",(project,key) if key else None)


def resolve_references(links):
    by_key=defaultdict(list)
    for r in links:
        if r["kind"]=="label" and r["key"]:
            by_key[r["key"]].append(r["node"])
    records=[]
    for r in links:
        candidates=by_key.get(r["key"],[])
        label=r["kind"]=="label"
        if not r["key"]:
            status="unknown"
        elif len(candidates)>1:
            status="conflict" if label else "ambiguous"
        elif not candidates:
            status="unlinked"
        else:
            status="specified"
        records.append({**r,"origin":"declared","status":status,"candidates":[] if label else candidates,
                        "target":candidates[0] if not label and status=="specified" else None})
    return records


def annotate(g):
    used=set()
    t=g.t
    for i,name,args,named,eq in g.calls:
        if name in MARKS or "tag" in named and name.startswith("mark"):
            _mark(g,i,name,args,named,eq,used)
        elif name in ("annot","annot-cetz") or name.endswith(".annot"):
            _note(g,i,name,args,named,eq,used)
        elif name in STRIKES|BRACES:
            strike=name in STRIKES
            g.counts["strikes" if strike else "braces"]+=1
            mark=g.add(V,"strike" if strike else "brace",t.loc(i),eq,macro=name)
            if not args:
                g.counts["missing_mark_body"]+=1
                continue
            term=g.term(args[0],eq)
            g.edge(mark,"marks",term,origin="declared",status="specified")
            if strike:
                g.op("cancellation",mark,[term],[],marks=[mark],reason_status="unknown")
            else:
                label=g.add(D,"brace_caption",t.loc(args[1]),eq) if len(args)>1 else None
                if label:
                    g.edge(label,"describes",term,origin="declared",status="specified",evidence=mark)
                    g.edge(mark,"contains",label)
                g.op("group",mark,[term],[label] if label else [],marks=[mark])
        elif name=="footnote":
            note=g.add(D,"footnote",t.loc(i),eq)
            if eq:
                g.edge(eq,"contains",note)
    _bind(g,_wrapper_candidates(g,used))
    _references(g,used)
