"""Bounded variants of one reviewed equation. No original file is ever edited."""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
import re
from random import Random
from unicodedata import normalize

from ..corpus.verify import require
from ..files import digest
from ..paths import article

KINDS = ("bridge","recall","cue")
GENERATORS = ("evidence","fixed","random")
# A product of real scalar values at one point. No division, sums, operators or
# symbolic simplification. Primes, integer powers and subscripts are part of an atom.
ATOM = r"[A-Za-zα-ωΑ-Ω][₀-₉ₐ-ₜᵢⱼ]*[′″‴]?[⁰¹²³⁴⁵⁶⁷⁸⁹]*"
POOL = "math-local-pool-v1"


def _product(text,argument):
    text = text.strip()
    sign = -1 if text.startswith(("−","-")) else 1
    if sign<0:
        text = text[1:].strip()
    terms = text.split()
    require(1<=len(terms)<=8,"unsupported_product")
    clean = []
    for atom in terms:
        if argument is not None and atom.endswith("("+argument+")"):
            atom = atom[:-3]
        require(re.fullmatch(ATOM,atom) is not None,"unsupported_scalar")
        clean.append(atom)
    return sign,clean


def _signed(sign,atoms):
    return ("−" if sign<0 else "")+" ".join(atoms)


def bridge(fact,current,argument=None):
    """If L=R and the written conclusion is C=qR, expose C=qL=qR.
    The user must separately verify that scalar multiplication is appropriate.
    """
    require(argument is None or (isinstance(argument,str) and re.fullmatch("[a-z]",argument)),
            "bad_argument")
    require(all(part.count("~")%2==0 for eq in (fact,current) for part in eq.split("=")),
            "unbalanced_anchor")
    source = fact.replace("~","")
    require(source.count("=")==1 and current.count("=")==1,"need_single_equality")
    left,right = source.split("=")
    before,result = current.split("=")
    require(before.strip() and all(x not in before for x in "≠≡<>≤≥≈⇒↔"),"unbalanced_anchor")
    ls,l = _product(left,argument)
    rs,r = _product(right,argument)
    cs,c = _product(result.replace("~",""),argument)
    require(Counter(r)<=Counter(c),"factor_not_present")
    # Remove occurrences exactly once, retaining the order of the surplus factors.
    q = c.copy()
    for t in r:
        q.remove(t)
    sign = cs*rs
    # Prefer the same factor order when R occurs as a contiguous product.
    index = next((i for i in range(len(c)-len(r)+1) if c[i:i+len(r)]==r),None)
    middle = _signed(sign*ls,q+l if index is None else c[:index]+l+c[index+len(r):])
    require(middle!=before.replace("~","").strip() and Counter(l)!=Counter(r),"redundant_bridge")
    require(len(middle)<=55 and len(current)+len(middle)<=140,"bridge_too_long")
    # Independently check the reconstituted sides and the sign of the substitution.
    ms,m = _product(middle,None)
    require(Counter(m)==Counter(l)+Counter(q) and Counter(c)==Counter(r)+Counter(q)
            and ms*ls==cs*rs,"bridge_mismatch")
    return before.rstrip()+" = "+middle+" = "+result.lstrip(),{
        "rule":"multiply_both_sides","domain":"commutative_scalar","common_argument":argument,
        "factor":_signed(sign,q) if q else ("−1" if sign<0 else "1"),
        "premise":source,"middle":middle,"unchanged_conclusion":current}


def _focus(raw,fact,symbol):
    require(isinstance(symbol,str) and re.fullmatch(ATOM,symbol),"no_atomic_cue")
    require(len(symbol)>1,"trivial_cue")
    # Never highlight an arbitrary substring of a longer variable.
    def occurrences(expr):
        return [m for m in re.finditer(r"(?<!\w)"+re.escape(symbol)+r"(?![\w′″‴])",expr)]
    require(len(occurrences(fact.replace("~","")))==1,"ambiguous_premise_symbol")
    require("~"+symbol+"~" in fact,"missing_premise_cue")
    hits = occurrences(raw.replace("~",""))
    require(len(hits)==1,"ambiguous_target_symbol")
    require("~" not in raw,"existing_emphasis")
    m = hits[0]
    return raw[:m.start()]+"~"+symbol+"~"+raw[m.end():]


def _index(n,size):
    return type(n) is int and 0<=n<size


def _block_key(b):
    return digest("".join("".join(normalize("NFC",x[1]).split()).replace("~","").replace("$","")
                          for x in b["items"] if x[0] in ("p","eq","tail")))


def validate(entry):
    require(isinstance(entry,dict) and set(entry)=={"article","partition","sites","seconds"}
            and entry["partition"] in ("diagnostic","learn","holdout")
            and type(entry["seconds"]) is int and 5<=entry["seconds"]<=3600,"Invalid local entry")
    book = entry["article"]
    graph = article.graph(book)
    if entry["partition"]!="diagnostic":
        require(book["history"]=="new_family","Earlier or unknown exposure is diagnostic only")
    blocks = book["blocks"]
    where = {b["id"]:i for i,b in enumerate(blocks)}
    require(type(entry["sites"]) is list and 1<=len(entry["sites"])<=24,"Use 1–24 permitted sites")
    unique = set()
    for site in entry["sites"]:
        require(isinstance(site,dict) and set(site)=={"source","at","target","line","scalar","argument","symbol"}
                and site["source"] in where and site["target"] in where and type(site["scalar"]) is bool,
                "Specify the exact source and prerequisite equation")
        i,k = where[site["source"]],where[site["target"]]
        a,b = site["at"],site["line"]
        key = (i,a,k,b)
        require(k in graph["dependencies"][i] and _index(a,len(blocks[i]["items"])) and
                _index(b,len(blocks[k]["items"])) and key not in unique,"Unbound or repeated editing site")
        unique.add(key)
        for index,j in ((i,a),(k,b)):
            items = blocks[index]["items"]
            require(items[j][0]=="eq" and (index==i or j+1==len(items) or items[j+1][0]!="tail"),
                    "Do not fragment a multi-line equation")
        require(site["argument"] is None or (site["scalar"] and isinstance(site["argument"],str)
                and re.fullmatch("[a-z]",site["argument"])),"Undeclared common argument")
        require(site["symbol"] is None or (isinstance(site["symbol"],str) and
                re.fullmatch(ATOM,site["symbol"])),"Invalid cue")
    return graph


def validate_pool(spec):
    require(isinstance(spec,dict) and set(spec)=={"format","entries"} and spec["format"]==POOL and
            type(spec["entries"]) is list and 1<=len(spec["entries"])<=48,"Invalid local reading pool")
    keys = set()
    for entry in spec["entries"]:
        graph = validate(entry)
        doc = entry["article"]
        # One original per topic family. All variants inherit its partition.
        identities = {"family:"+doc["family"].casefold(),"doc:"+doc["id"].casefold(),
                      "body:"+graph["content_sha256"]}
        if book_title := "".join(normalize("NFC",doc["title"]).casefold().split()):
            identities.add("title:"+book_title)
        identities.update("block:"+_block_key(b) for b in doc["blocks"]
                          if sum(len(x[1]) for x in b["items"] if x[0]=="p")>=40)
        require(not keys & identities,"A family, document or substantive block is repeated across the pool")
        keys.update(identities)


def _evidence(site,graph,report):
    mapping = {node["id"]:node["index"] for node in graph["nodes"]}
    i,k = mapping[site["source"]],mapping[site["target"]]
    edge = next(e for e in graph["source_edges"] if e["from"]==i and e["to"]==k)
    result = {**edge,"opens":None,"returns":None,"joint":None,"opportunities":None,"event_ids":[],
              "receipt":None,"interpretation":"priority_only"}
    if report is not None:
        q = next(e for e in report["edge_exposures"] if e["from"]==i and e["to"]==k)
        result.update(receipt=report["events_sha256"],opens=q["explicit_opens"],
                      returns=q["returns"],joint=q["joint_windows"],opportunities=q["source_windows"],
                      event_ids=[r["event"] for r in report["references"] if (r["from"],r["to"])==(i,k)])
    return result


def _priority(ev):
    return (min(2,ev["opens"] or 0), min(2,ev["returns"] or 0),
            int(bool(ev["opportunities"]) and ev["joint"]==0),ev["between"])


def proposal(book,site,evidence,operation):
    i,k = evidence["from"],evidence["to"]
    a,b = site["at"],site["line"]
    unit = book["blocks"][i]["items"]
    require(operation=="recall" or a+1==len(unit) or unit[a+1][0]!="tail","multi_line_equation")
    anchor = unit[a][1]
    fact = book["blocks"][k]["items"][b][1]
    require(fact.replace("~","").strip()!=anchor.replace("~","").strip(),"already_present")
    before = [["eq",anchor]]
    if operation=="bridge":
        require(site["scalar"],"scalar_review_needed")
        inserted,proof = bridge(fact,anchor,site["argument"])
        after = [["eq",inserted]]
    elif operation=="recall":
        require(len(fact)<=100 and len(book["blocks"][i]["items"])<16,"recall_too_long")
        known = [x[1].replace("~","") for x in book["blocks"][i]["items"] if x[0] in ("eq","tail")]
        require(fact.replace("~","") not in known,"duplicate_recall")
        after = [["eq",fact],*before]
        proof = {"rule":"verbatim_copy","premise":fact}
    else:
        require(operation=="cue","Unknown operation")
        after = [["eq",_focus(anchor,fact,site["symbol"])]]
        proof = {"rule":"unchanged_characters","matched":site["symbol"]}
    require(after!=before,"no_change")
    return {"operation":operation,"site":site,"evidence":evidence,"before":before,"after":after,
            "block_sha256":digest(book["blocks"][i]),"premise_sha256":digest(book["blocks"][k]),
            "proof":proof}


def apply(book,patch):
    """Reconstruct a fresh presentation in memory. The source graph and authority stay fixed."""
    out = deepcopy(book)
    if patch is None:
        return out
    site = patch["site"]
    graph = validate({"article":book,"partition":"diagnostic","sites":[site],"seconds":5})
    evidence = _evidence(site,graph,None)
    require(all(patch["evidence"][k]==evidence[k] for k in ("from","to","between","recall_link")),
            "Changed dependency")
    expected = proposal(book,site,patch["evidence"],patch["operation"])
    require(digest(expected)==digest(patch),"Changed witness or replacement")
    i = evidence["from"]
    a = site["at"]
    out["blocks"][i]["items"][a:a+1] = deepcopy(patch["after"])
    inverse = deepcopy(out)
    inverse["blocks"][i]["items"][a:a+len(patch["after"])] = patch["before"]
    require(inverse==book and {j for j,b in enumerate(book["blocks"]) if b!=out["blocks"][j]}=={i},
            "Local edit escaped its permitted site")
    return out


def generate(entry,report,limit,method,seed):
    graph = validate(entry)
    book = entry["article"]
    require(method in GENERATORS and type(limit) is int and 0<=limit<=32,"Bad generation budget")
    if report is not None:
        require(entry["partition"]=="diagnostic" and graph["content_sha256"]==report["article_sha256"]
                and [n["block_sha256"] for n in graph["nodes"]]==[b["source_sha256"] for b in report["blocks"]],
                "Behavior evidence does not match the diagnostic original")
    sites = [(s,_evidence(s,graph,report)) for s in entry["sites"]]
    if method=="evidence":
        sites.sort(key=lambda pair:_priority(pair[1]),reverse=True)
    # Schedule locations and operator names before building any replacement.
    def permitted(s,op):
        return op=="recall" or (op=="bridge" and s["scalar"]) or (op=="cue" and s["symbol"] is not None)
    order = [(s,ev,op) for op in ("recall","bridge","cue") for s,ev in sites if permitted(s,op)]
    if method=="evidence":
        order = [(s,ev,op) for s,ev in sites for op in KINDS if permitted(s,op)]
    elif method=="random":
        Random(seed).shuffle(order)
    attempts,patches,seen = [],[None],set()
    for site,ev,kind in order[:limit]:
        row = {"site":site,"operation":kind,"evidence":ev,"charged":1}
        try:
            patch = proposal(book,site,ev,kind)
            rendered = apply(book,patch)
            key = digest(rendered)
            require(key not in seen,"duplicate_result")
        except ValueError as exc:
            row.update(status="skipped",reason=str(exc))
        else:
            seen.add(key)
            row.update(status="generated",patch_sha256=digest(patch))
            patches.append(patch)
        attempts.append(row)
    return attempts,patches
