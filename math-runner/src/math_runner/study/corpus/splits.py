"""Group the source before assigning views. Only tag-free tasks leave the evidence graph."""
from __future__ import annotations

from bisect import bisect_left
from collections import Counter, defaultdict
import random
import re

from ..files import digest
from .syntax import IGNORE

SPLITS=("train","validation","test")


class Components:
    def __init__(self,ids):
        self.parent={key:key for key in ids}
        self.seen={}

    def root(self,key):
        while self.parent[key]!=key:
            self.parent[key]=self.parent[self.parent[key]]
            key=self.parent[key]
        return key

    def join(self,left,right):
        a,b=self.root(left),self.root(right)
        self.parent[max(a,b)]=min(a,b)

    def shared(self,tag,key):
        self.join(self.seen.setdefault(tag,key),key)

    def members(self):
        result=defaultdict(list)
        for x in self.parent:
            result[self.root(x)].append(x)
        return list(result.values())


def _metadata(g):
    """Only adjacent static source-equation metadata attaches a Pages origin."""
    t=g.t
    equations=sorted((g.nodes[eq]["span"]["start"],eq) for eq in g.displays)
    result=defaultdict(list)
    for i,name,args,_,_ in g.calls:
        if name!="metadata" or len(args)!=1 or t.nodes[args[0]].kind!="Dict":
            continue
        named={}
        for k in t.nodes[args[0]].children:
            if t.nodes[k].kind=="Named":
                parts=[j for j in t.nodes[k].children if t.nodes[j].kind not in IGNORE]
                if len(parts)==2:
                    named[t.text(parts[0])]=parts[1]
        if t.atom(named.get("kind"))!="source-equation" or "ids" not in named:
            continue
        end=t.nodes[i].end
        pos=bisect_left(equations,(end,))
        if pos==len(equations) or t.raw[end:equations[pos][0]].strip():
            g.counts["unattached_source_metadata"]+=1
            continue
        eq=equations[pos][1]
        for j in t.nodes[named["ids"]].children:
            text=t.atom(j)
            if text:
                result[eq].append(digest([g.file["project"],text]))
    return result


def _visible(g,key,blocked):
    """White-list visible token classes. Exclude all attributes, code, labels and references."""
    t=g.t
    loc=g.nodes[key]["span"]
    out=[]
    def walk(i):
        n=t.nodes[i]
        if n.end<=loc["start"] or n.start>=loc["end"]:
            return
        if n.kind in ("Named","Str","Label","Ref","FuncCall","LetBinding","Raw","LineComment","BlockComment"):
            if n.start<loc["start"] or n.end>loc["end"]:
                for j in n.children:
                    walk(j)
            return
        if n.kind=="MathCall":
            for j in n.children[1:]:
                walk(j)
            return
        if n.kind in ("Text","MathText","MathIdent","MathShorthand","Hat","Underscore","Slash","MathPrimes"):
            if n.start>=loc["start"] and n.end<=loc["end"]:
                out.extend(re.findall(r"\w+|[^\s\w]",t.text(i)))
            return
        for j in n.children:
            walk(j)
    walk(0)
    # Removing each word of a multiword tag also removes legitimate distinctions
    # in captions. Suppress only complete copies, including overlapping matches.
    normalized=[v.casefold() for v in out]
    hidden=set()
    for pattern in blocked:
        for i,token in enumerate(normalized):
            if token==pattern[0] and tuple(normalized[i:i+len(pattern)])==pattern:
                hidden.update(range(i,i+len(pattern)))
    return [token for i,token in enumerate(out) if i not in hidden]


def samples(g,seed):
    """Build position-free examples. Candidate IDs and labels live only in a separate answer key."""
    sources=_metadata(g)
    by_eq=defaultdict(list)
    for eq,caption,term in g.examples:
        by_eq[eq].append((caption,term))
    blocked=defaultdict(set)
    for i,name,args,named,eq in g.calls:
        if eq in by_eq and (name.endswith(".tag") or name=="annot" or "tag" in named):
            for j in [*args[:1],named.get("tag")]:
                word=g.t.atom(j)
                if word:
                    pattern=tuple(re.findall(r"\w+|[^\s\w]",word.casefold()))
                    if pattern:
                        blocked[eq].add(pattern)
    items=[]
    for eq in g.displays:
        rec=g.nodes[eq]
        raw=g.t.raw[rec["span"]["start"]:rec["span"]["end"]]
        decorative=bool(re.fullmatch(rb"\$\s*arrow\.[a-z]+\s*\$",raw))
        unit={"equation":eq,"file":g.fid,"original":eq,"topic":g.file["topic"],
              "collection":g.file["collection"],"source_ids":sources[eq],"signature":rec["token_sha256"],
              "views":[eq+":light",eq+":dark"],"skip":None,"tasks":[]}
        if decorative:
            unit["skip"]="layout_arrow"
        elif not rec["token_sha256"]:
            unit["skip"]="no_math_tokens"
        elif rec["in_definition"]:
            unit["skip"]="definition_body"
        items.append(unit)
        if not by_eq[eq]:
            continue
        terms=list(dict.fromkeys(term for _,term in by_eq[eq]))
        visible={k:_visible(g,k,blocked[eq]) for k in terms}
        for caption,term in by_eq[eq]:
            ask=_visible(g,caption,blocked[eq])
            if len(terms)<2:
                g.counts["single_candidate_pairs"]+=1
                continue
            if not ask or not all(visible.values()) or len({tuple(v) for v in visible.values()})!=len(terms):
                g.counts["masked_unusable_pairs"]+=1
                continue
            order=terms.copy()
            # The shuffle must not encode source offsets, tag lengths or the answer.
            random.Random(digest([seed,ask,list(visible.values())])).shuffle(order)
            x={"query":ask,"options":[visible[k] for k in order]}
            y={"equation":eq,"annotation":caption,"terms":order,"target_slot":order.index(term)}
            unit["tasks"].append((x,y))
    return items


def assign(files,units,seed,variants=()):
    """Chapter 3 is reserved before inspecting any labels. Collision control only removes data."""
    by_id={r["id"]:r for r in files if r["status"]=="processed"}
    by_path={r["project"]+"/"+r["path"]:r for r in by_id.values()}
    grouped=Components(by_id)
    original={}
    for item in variants:
        if (not isinstance(item,dict) or set(item)!={"variant","original","variant_sha256","original_sha256"}
                or not all(isinstance(v,str) for v in item.values())):
            raise ValueError("Bind each original and variant to a processed path and digest")
        a,b=(by_path.get(item[s]) for s in ("variant","original"))
        if (not a or not b or a["id"] in original or a["sha256"]!=item["variant_sha256"]
                or b["sha256"]!=item["original_sha256"]):
            raise ValueError("Unknown, repeated or stale variant")
        original[a["id"]]=b["id"]
        grouped.join(a["id"],b["id"])
    for key in original:
        cursor=key
        seen=set()
        while cursor in original:
            if cursor in seen:
                raise ValueError("Cyclic variant lineage")
            seen.add(cursor)
            cursor=original[cursor]
    for fid,r in by_id.items():
        grouped.shared(("source",r["sha256"]),fid)
        grouped.shared(("topic",r["topic"]),fid)
    roles={}
    for ids in grouped.members():
        group=digest(sorted(ids))
        holdout=any(by_id[x]["collection"]=="pde3" for x in ids)
        valid=int(digest([seed,group])[:8],16)%5==0
        fold="test" if holdout else "validation" if valid else "train"
        for fid in ids:
            roles[fid]={"split":fold,"group":group,"original":original.get(fid,fid),
                        "topic":by_id[fid]["topic"],"collection":by_id[fid]["collection"]}
    equivalence=Components([u["equation"] for u in units])
    for u in units:
        eq=u["equation"]
        if u["signature"]:
            equivalence.shared(("display",u["signature"]),eq)
        for key in u["source_ids"]:
            equivalence.shared(("source_id",key),eq)
        for x,_ in u["tasks"]:
            equivalence.shared(("masked",digest([x["query"],sorted(x["options"])])),eq)
    by_eq={u["equation"]:u for u in units}
    cross=0
    duplicates=0
    for ids in equivalence.members():
        folds={roles[by_eq[k]["file"]]["split"] for k in ids}
        owner=max(folds,key=SPLITS.index)
        group=digest(sorted(ids))
        duplicates+=int(len(ids)>1)
        cross+=int(len(folds)>1)
        for k in ids:
            u=by_eq[k]
            if roles[u["file"]]["split"]!=owner and not u["skip"]:
                u["skip"]="cross_split_duplicate"
            u.update(duplicate_group=group,owner=owner,split=None if u["skip"] else owner)
    def question(x):
        return digest([x["query"],sorted(x["options"])])
    choices=defaultdict(set)
    for u in units:
        if u["split"]:
            for x,y in u["tasks"]:
                choices[question(x)].add(tuple(x["options"][y["target_slot"]]))
    inputs={s:[] for s in SPLITS}
    keys={s:[] for s in SPLITS}
    withheld=Counter()
    for u in units:
        pairs=u.pop("tasks")
        u["example_count"]=0
        u["withheld"]=[]
        for x,y in pairs:
            reason=u["skip"] or ("conflicting_masked_answers" if len(choices[question(x)])>1 else None)
            if reason:
                withheld[reason]+=1
                u["withheld"].append({"annotation":y["annotation"],"reason":reason})
                continue
            inputs[u["split"]].append(x)
            keys[u["split"]].append(y)
            u["example_count"]+=1
    split={"format":"math-corpus-splits-v1","seed":seed,"files":roles,"units":units,
           "rule":"reserve_pde3_then_hash_topics_mod_5_zero_for_validation",
           "duplicates":duplicates,"cross_split_clusters":cross,"withheld":dict(withheld),
           "skips":dict(Counter(u["skip"] for u in units if u["skip"])),
           "examples":{k:len(v) for k,v in inputs.items()}}
    return split,inputs,keys
