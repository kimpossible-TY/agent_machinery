"""A within-reader blocked pilot. Shuffle assignment, tasks and locations on independent streams."""
from __future__ import annotations

from collections import Counter
from random import Random

from ..corpus.verify import require
from ..files import digest
from ..search.metrics import cue_metrics, design
from . import bank, relations

CUES = ("none","precise","partial","all")
FORMS = ("short","repeat","link")
PHASES = ("calibration","search","reason","preference")
STATUS = {"call_count":0, "training_updates":0, "gate_changed":False,
          "authoring_changed":False, "advisory_only":True, "gaze_measured":False}
SEED = 15031
# Freeze as a protocol. No time cutoffs are selected from answers.
LIMITS = {"large_frame_gap_ms":250, "min_ms":150, "max_ms":120000, "max_events":64}
COMPARISONS = [
    ("search","precise","none"), ("search","precise","partial"), ("search","precise","all"),
    ("reason","link","repeat"), ("reason","link","short"), ("reason","repeat","short"),
]


def _rng(seed, purpose):
    return Random(int(digest([seed,purpose]),16))


def _shuffle(values,rng):
    result = list(values)
    rng.shuffle(result)
    return result


def _visual(cells, targets, condition):
    require(len(cells)==8 and len(set(cells))==8 and len(set(targets))==2
            and sorted(targets)==targets and condition in CUES, "Unexpected visual design")
    universe=list(range(len(cells)))
    highlighted={"precise":targets, "none":[], "partial":targets[:1], "all":universe}[condition]
    # The prompt specifies the origin identically in every arm. Vary only the output cue.
    score=cue_metrics(universe,[],targets,highlighted)
    return highlighted,score


def _find(block,i,seed):
    rng=_rng(seed,f"targets/{block}/{i}")
    if block=="product":
        a,b=("abcd","efgh","jkmn","pqrs")[i],("xy","uv","st","wx")[i]
        target=a[rng.randrange(4)]
        terms=_shuffle([x+y for x in a for y in b],rng)
        stem="("+" + ".join(a)+")("+" + ".join(b)+")"
        prompt=f"전개했을 때 {target}에서 나온 두 항을 고르세요."
        answer=[k for k,t in enumerate(terms) if t[0]==target]
        goal="분배"
    else:
        symbols=("abcefgjk","mpqstuvw","bdfhkmnr","acgijpry")[i]
        signs=_shuffle(["+","−"]*2,rng)
        start=[s+x for s,x in zip(signs,symbols[:4],strict=True)]
        right=[s+x for s,x in zip(["+","−"]*2,symbols[4:],strict=True)]
        moved=[("+" if term[0]=="−" else "−")+term[1:] for term in start]
        wanted=sorted(rng.sample(range(4),2))
        terms=_shuffle(moved+right,rng)
        stem="X "+" ".join(start)+" = "+right[0][1:]+" "+" ".join(right[1:])
        prompt=f"{start[wanted[0]]}, {start[wanted[1]]} 두 항을 우변으로 이항하면 무엇이 될까요?"
        answer=sorted(terms.index(moved[k]) for k in wanted)
        goal="이항"
    # Place each target slot once in each search block, independently from cue assignment.
    rng=_rng(seed,"layout/"+block)
    first=_shuffle(range(8),_rng(seed,"layout/product"))
    for _ in range(1000):
        slots=_shuffle(range(8),rng)
        if block=="product" or not ({frozenset(first[j:j+2]) for j in range(0,8,2)} &
                                     {frozenset(slots[j:j+2]) for j in range(0,8,2)}):
            break
    else:
        raise ValueError("Cannot separate position blocks")
    positions=sorted(slots[2*i:2*i+2])
    correct=iter(terms[j] for j in answer)
    other=iter(t for j,t in enumerate(terms) if j not in answer)
    cells=[next(correct) if j in positions else next(other) for j in range(8)]
    return {"stem":stem,"ask":prompt,"opts":cells,"topic":goal},positions


def _menu(seed,case,i):
    pos=_shuffle(range(3),_rng(seed,"answer/"+case["family"]))[i]
    order=_shuffle([1,2],_rng(seed,"options/"+case["id"]))
    order.insert(pos,0)
    return [case["options"][j] for j in order], pos


def _explain(case,arm):
    return [row["text"] for row in case["arms"][arm]]


def _choice(case,order):
    view={"stem":case["stem"],"arms":[_explain(case,k) for k in order]}
    contrast=relations.compare(bank.contrast(case,*order))
    sign=contrast["change"]["net_goal_coverage"]
    require(sign in (-1,1) and contrast["complete_review"],"Expected a reviewed goal contrast")
    return view,contrast


def _design_matrix(examples):
    data=[]
    for ex in examples:
        for condition in FORMS:
            q=relations.compare(bank.contrast(ex,"short",condition))
            data.append({"added_line":int(condition!="short"),
                         "chars":q["change"]["math_chars_delta"],
                         "goal_link":q["change"]["net_goal_coverage"]})
    return design(data,["added_line","chars","goal_link"])


def make(seed=SEED,form=0):
    """Rotate into unexposed counterfactual forms without assigning a repeat to this reader."""
    require(type(seed) is int and 0<=seed<2**32 and type(form) is int and 0<=form<12,
            "Expected unsigned 32-bit seed and form 0..11")
    trials=[]
    def add(phase,block,topic,condition,view,key,**evidence):
        trials.append({"phase":phase,"block":block,"topic":topic,"arm":condition,"view":view,
                       "key":key,"evidence":evidence})

    practice=set()
    for i in range(3):
        rng=_rng(seed,"motor"+str(i))
        targets=sorted(rng.sample(range(8),2))
        if tuple(targets) in practice:
            from itertools import combinations
            unused=[p for p in combinations(range(8),2) if p not in practice]
            targets=list(rng.choice(unused))
        practice.add(tuple(targets))
        add("calibration","motor","warmup"+str(i),"target",
            {"stem":"●   ●","ask":"●가 있는 두 칸을 고르세요.",
             "opts":["●" if k in targets else "○" for k in range(8)],"marked":[]},targets)
    for block in ("product","move"):
        assignment=_shuffle(CUES,_rng(seed,block))
        for i in range(4):
            view,key=_find(block,i,seed)
            cond=assignment[(i+form)%4]
            mark,score=_visual(view["opts"],key,cond)
            add("search",block,block+str(i),cond,{**view,"marked":mark},key,cue=score)
    catalog=bank.catalogue()
    for block in ("transfer","reason"):
        assignment=_shuffle(FORMS,_rng(seed,block))
        for i,case in enumerate(c for c in catalog if c["family"]==block):
            label=assignment[(i+form)%3]
            options,key=_menu(seed,case,i)
            audit=relations.compare(bank.contrast(case,"short",label))
            add("reason",block,case["id"],label,{"stem":case["stem"],"lines":_explain(case,label),
                "ask":case["task"],"opts":options},[key],relations=audit)
    for i,case in enumerate(c for c in catalog if c["family"]=="choice"):
        baseline="repeat" if i in (0,2) else "short"
        order=[baseline,"link"]
        if (form+i//2)%2:
            order.reverse()
        view,audit=_choice(case,order)
        add("preference",baseline,case["id"],"paired",view,None,relations=audit,
            link_side="AB"[order.index("link")],comparison=order,
            related_earlier=case["id"]=="Level")

    ordered=[]
    for phase in PHASES:
        items=[x for x in trials if x["phase"]==phase]
        if phase in ("search","reason"):
            blocks=list(dict.fromkeys(x["block"] for x in items))
            groups=[_shuffle([x for x in items if x["block"]==b],_rng(seed,"order/"+b)) for b in blocks]
            # Alternate operations so no arm always comes earlier by construction.
            items=[v for pair in zip(*groups,strict=True) for v in pair]
        elif phase=="preference":
            items=_shuffle(items,_rng(seed,"choice order"))
        for i,x in enumerate(items,1):
            x["id"]="V15"+phase[0].upper()+f"{i:02}"
            x["view_sha256"]=digest(x["view"])
            x["selected_probability"]={"calibration":1.,"search":.25,"reason":1/3,"preference":1.}[phase]
            ordered.append(x)
    require(len({x["topic"] for x in ordered})==len(ordered)
            and len({x["view_sha256"] for x in ordered})==len(ordered),"Repeated task or exposure")
    require(all(x["evidence"]["relations"]["complete_review"] for x in ordered
                if x["phase"] in ("reason","preference")), "Unreviewed arm")
    counts=dict(Counter(t["phase"] for t in ordered))
    require(counts=={"calibration":3,"search":8,"reason":6,"preference":4},"Missing study block")
    return {"seed":seed,"form":form,"limits":LIMITS,"counts":counts,"trials":ordered,
            "contrasts":[list(c) for c in COMPARISONS],
            "matrix_all_forms":_design_matrix(catalog), "ordering":"permuted_within_block_fixed_before_view",
            "bank_sha256":digest(catalog),"within_reader_repeat":False,**STATUS}
