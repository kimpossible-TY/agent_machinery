"""Task-specific, explicit relations with evidence. Never infer a theorem from character counts."""
from __future__ import annotations

from collections import Counter
import re
import unicodedata

from ..corpus.verify import require
from ..files import digest

FORMAT = "math-explicit-relations-v1"
KINDS = ("equality", "equivalence", "representation", "applies", "justifies", "purpose", "implies")
UNDIRECTED = {"equality","equivalence"}


def identifier(x):
    return isinstance(x,str) and re.fullmatch(r"[A-Za-z][0-9a-zA-Z_-]{0,59}",x) is not None


def line(x):
    return (isinstance(x,str) and 0 < len(x) <= 500 and x==x.strip() and
            all(unicodedata.category(c) not in ("Cf","Cc","Cs","Zl","Zp") for c in x))


def row(text,*claims,mode="math",unreviewed=False):
    """Small constructor for a literal that the fixture author has explicitly checked."""
    annotations = [{"id":k,"quote":text} if isinstance(k,str) else
                   {"id":k[0],"quote":k[1]} for k in claims]
    require(not (unreviewed and annotations),"Unknown line cannot have reviewed claims")
    return {"text":text,"kind":mode,"source_sha256":digest(text.encode()),
            "claims":None if unreviewed else annotations}


def _registry(data):
    require(isinstance(data,dict) and set(data)=={"format","id","task","facts","goals","given","a","b"}
            and data["format"]==FORMAT and identifier(data["id"]) and line(data["task"]),
            "Expected one task and two evidence-bound presentations")
    facts=data["facts"]
    require(isinstance(facts,dict) and 0<len(facts)<=128, "Declare the local fact vocabulary")
    seen=set()
    for key,triple in facts.items():
        require(identifier(key) and isinstance(triple,list) and len(triple)==3 and triple[0] in KINDS
                and all(line(s) for s in triple[1:]), "Fact must name a relation and two objects")
        kind,src,dst=triple
        a,b=(unicodedata.normalize("NFC",v) for v in (src,dst))
        if kind in UNDIRECTED:
            a,b=sorted((a,b))
        require((kind,a,b) not in seen and a!=b, "Reuse one ID for a fact and its symmetric spelling")
        seen.add((kind,a,b))
    for part in ("goals","given"):
        values=data[part]
        require(isinstance(values,list) and all(identifier(s) and s in facts for s in values)
                and len(values)==len(set(values)), "Duplicate or unrecognized task relation")
    require(data["goals"] and set(data["goals"]).isdisjoint(data["given"]),
            "Choose unresolved goals, separate from prior knowledge")
    return facts


def _observe(rows,facts,goals,given):
    require(isinstance(rows,list) and 0 < len(rows) <= 64, "Expected 1 to 64 formula or prose lines")
    count=Counter()
    anchors=[]
    missing=[]
    chars={"math":0, "prose":0}
    for i,item in enumerate(rows):
        require(isinstance(item,dict) and set(item)=={"kind","text","source_sha256","claims"}
                and item["kind"] in chars and line(item["text"]), "Invalid source line")
        t=item["text"]
        sig=digest(t.encode())
        require(sig==item["source_sha256"], "Line changed since the evidence was declared")
        chars[item["kind"]]+=len("".join(t.split()))
        claims=item["claims"]
        if claims is None:
            missing.append(i)
            continue
        require(isinstance(claims,list) and len(claims)<=128,"Expected reviewed spans or null")
        spans=set()
        for c in claims:
            require(isinstance(c,dict) and set(c)=={"id","quote"} and identifier(c["id"])
                    and c["id"] in facts and line(c["quote"]),"Unknown claim or malformed evidence")
            k,quote=c["id"],c["quote"]
            a=t.find(quote)
            require(a!=-1 and t.rfind(quote)==a and (k,a) not in spans,
                    "Bind one unambiguous literal per occurrence")
            spans.add((k,a))
            count[k]+=1
            start=len(t[:a].encode())
            anchors.append({"id":k,"relation":facts[k][0],"line":i,"source":sig,
                            "start_byte":start,"end_byte":start+len(quote.encode()),
                            "witness_sha256":digest(quote.encode())})
    channels={kind:sorted({r["id"] for r in anchors if rows[r["line"]]["kind"]==kind})
              for kind in chars}
    known=set(count)-given
    lower=known & goals
    upper=goals if missing else lower
    bounds=[len(z)/len(goals) for z in (lower,upper)]
    return {"source_sha256":digest(rows),"chars":chars,"share":chars["math"]/sum(chars.values()),
            "unreviewed":missing,"reviewed_occurrences":anchors,"explicit":sorted(count),"by_channel":channels,
            "beyond_given":sorted(known),"repeated_in_text":sum(v-1 for v in count.values()),
            "given_repeated":sorted(given & set(count)), "covered":sorted(lower),
            "coverage":bounds[0] if bounds[0]==bounds[1] else None,"coverage_bounds":bounds}


def compare(data):
    """B minus A. Each relation counts once, even when supplied by several equations."""
    facts=_registry(data)
    goals,given=set(data["goals"]),set(data["given"])
    a,b=[_observe(data[k],facts,goals,given) for k in ("a","b")]
    declarations={}
    for item in data["a"]+data["b"]:
        if item["claims"] is None:
            continue
        key=(item["kind"],item["source_sha256"])
        labels={r["id"] for r in item["claims"]}
        require(declarations.setdefault(key,labels)==labels, "Different reviews of the same literal")
    before,after=map(lambda q:set(q["beyond_given"]),(a,b))
    lo=b["coverage_bounds"][0]-a["coverage_bounds"][1]
    hi=b["coverage_bounds"][1]-a["coverage_bounds"][0]
    added=None if a["unreviewed"] else sorted(after-before)
    lost=None if b["unreviewed"] else sorted(before-after)
    # Seeing an existing idea as an equation can help without adding a relation to the document.
    new_math=set(b["by_channel"]["math"])-set(a["by_channel"]["math"])
    complete=not (a["unreviewed"] or b["unreviewed"])
    details={"added_confirmed":added,"removed_confirmed":lost,
             "first_as_formula":sorted(new_math) if complete else None,
             "from_prose_to_formula":sorted(new_math & set(a["by_channel"]["prose"])) if complete else None,
             "new_goal_links_in_math":sorted((new_math & goals)-before) if complete else None,
             "net_goal_coverage":lo if lo==hi else None,"net_goal_bounds":[lo,hi],
             "new_goal_links":None if added is None else sorted(goals & set(added)),
             "lost_goal_links":None if lost is None else sorted(goals & set(lost)),
             "math_chars_delta":b["chars"]["math"]-a["chars"]["math"],
             "share_delta":b["share"]-a["share"]}
    return {"id":data["id"],"source_sha256":digest(data),"goals":sorted(goals),
            "task":data["task"],"facts":data["facts"],
            "given":sorted(given),"a":a,"b":b,"change":details,
            "complete_review":complete,
            "basis":"declared_links_and_literal_spans", "truth_verified":False,
            "logical_independence_verified":False,"behavior_observed":False,"preference_inferred":False}
