"""Paired synthetic controls. No reader, prior corpus, or gate is used as ground truth."""
from __future__ import annotations

from collections import Counter
from math import fsum, log
from random import Random
from statistics import fmean, stdev

from ..corpus.verify import require
from ..files import digest
from ..paths import article
from . import local, model, plans

WORLDS = ("matched","reversed_transfer","no_benefit")
TRAIN = 12
TEST = 4


def fixture(i):
    """Single-site algebraic test cases with variable distance and length."""
    k = str(i+1).translate(str.maketrans("0123456789","₀₁₂₃₄₅₆₇₈₉"))
    def block(name,role,req,*items):
        return dict(id=name,label=name,heading=False,role=role,requires=req,items=list(items))
    symbol = "x"+k+"²"
    family = "sim"+str(i)
    blocks = [block("given","identity",[],["p","Set the squared scale for "+family+"."],
                    ["eq","s"+k+" = ~"+symbol+"~"])]
    for n in range(i%4):
        blocks.append(block("aside"+str(n),"interpretation",[],["p","Context "+family+" "+str(n)+"."]))
    blocks.append(block("use","derivation",["given"],["p","Scale "+family+" by a real factor."],
                        ["eq","z"+k+" = b "+symbol],["ref","given","Definition"]))
    book = {"format":article.FORMAT,"id":family,"family":family,"title":"Controlled product "+family,
            "goal":"derive","history":"new_family","blocks":blocks}
    return {"article":book,"seconds":23+((7*i)%16),"partition":"learn" if i<TRAIN else "holdout",
            "sites":[dict(source="use",at=1,target="given",line=1,scalar=True,argument=None,symbol=symbol)]}


def catalogue():
    spec = {"format":local.POOL,"entries":[fixture(i) for i in range(TRAIN+TEST)]}
    local.validate_pool(spec)
    train,held = {},{}
    for e in spec["entries"]:
        attempts,patches = local.generate(e,None,3,"evidence",0)
        require(len(attempts)==3 and len(patches)==4,"Changed synthetic candidates")
        name = e["article"]["family"]
        rows = [model.prepare({**plans.design(e,name+"-"+(p["operation"] if p else "original"),p),"patch":p})
                for p in patches]
        (train if e["partition"]=="learn" else held)[name] = rows
    require(not set(train)&set(held),"Synthetic leakage")
    return train,held,spec["entries"][TRAIN:]


def _truth(items,theta,world):
    joint = {}
    for rows in items.values():
        for r in rows:
            if world=="no_benefit":
                # Length can hurt. No operation has an intrinsic effect.
                raw = model.prepare({**r,"operation":"original"})
                joint[r["id"]] = raw["likelihood"][theta]
            else:
                joint[r["id"]] = r["likelihood"][theta]
    return joint


def _train(rows,seed,theta,method,budget,*,protect=False):
    w = model.PRIOR
    counts,logbook = Counter(),[]
    available = dict(rows)
    remaining = budget
    while available:
        reserve = protect and counts["original"]<model.POLICY["min_controls"]
        draw = model.select(w,available,method,seed*100+len(logbook),remaining,all_scores=False,protect=reserve)
        if draw is None:
            break
        row = next(x for x in available.pop(draw["family"]) if x["id"]==draw["id"])
        # Fixed potential report for this family and presentation across policies.
        rng = Random(digest([seed,row["id"]]))
        index = rng.choices(range(9),row["likelihood"][theta])[0]
        blank = rng.random()
        labels = {name:(model.LABELS[level] if blank>=threshold else None)
                  for name,level,threshold in zip(("mental","visual"),model.OUTCOMES[index],(.08,.16),strict=True)}
        w = model.update(w,row,labels)
        if None not in labels.values():
            counts[row["operation"]]+=1
        remaining -= row["seconds"]
        logbook.append({"id":row["id"],"arm":draw["arm"],"propensity":draw["propensity"],
                        "cost":row["seconds"],"labels":labels,"original_weight":draw["original_weight"]})
    return w,dict(counts),logbook,remaining


def _performance(w,counts,available,full,truth):
    """Compare to the best in the full library, even if the generator missed it."""
    outcomes = {mode:[] for mode in ("guarded","without_support","mean_only")}
    losses = []
    for family,actions in available.items():
        utilities = {}
        for r in full[family]:
            p = truth[r["id"]]
            utilities[r["id"]] = -fsum(q*(i+j)/4 for q,(i,j) in zip(p,model.OUTCOMES,strict=True))
            losses.append(-fsum(q*log(pred) for q,pred in zip(p,model.predictive(w,r),strict=True)))
        original = next(a for a in actions if a["operation"]=="original")
        base = utilities[original["id"]]
        optimum = max(utilities.values())
        choices = {
            "guarded":model.recommend(w,actions,counts)["choice"],
            "without_support":model.recommend(w,actions,counts,simulated=True)["choice"],
            "mean_only":max(actions,key=lambda r:model.mean(w,r["utility"]))["id"]}
        for mode,key in choices.items():
            gain = utilities[key]-base
            patch = next(r for r in actions if r["id"]==key)["patch"]
            outcomes[mode].append({"id":key,"gain":gain,"loss":optimum-utilities[key],
                "kept":key==original["id"],"harmful":gain < -1e-12,
                "witness":{k:patch[k] for k in ("before","after","operation")} if gain < -1e-12 else None})
    result = {"log_loss":fmean(losses)}
    for mode,decisions in outcomes.items():
        harm = [r for r in decisions if r["harmful"]]
        result[mode] = {"kept":sum(r["kept"] for r in decisions),"harm":len(harm),
            "regret":fmean(r["loss"] for r in decisions),"gain":fmean(r["gain"] for r in decisions),
            "worst":min(harm,key=lambda r:r["gain"]) if harm else None}
    return result


def _generate(entries,held,method,limit,seed):
    groups,charged = {},0
    for i,e in enumerate(entries):
        attempts,patches = local.generate(e,None,limit,method,seed+i)
        kinds = {"original",*(p["operation"] for p in patches if p)}
        family = e["article"]["family"]
        groups[family] = [a for a in held[family] if a["operation"] in kinds]
        charged += len(attempts)
    require(charged==limit*len(entries),"Unequal generation attempts")
    return groups,charged


def _pair(values):
    return {"mean":fmean(values),"paired_se":stdev(values)/len(values)**.5 if len(values)>1 else None,
            "wins":sum(v < -1e-12 for v in values),"losses":sum(v>1e-12 for v in values)}


def _aggregate(records,key,methods):
    report = {}
    for method in methods:
        cols = [r[key][method] for r in records]
        base = [r[key]["random"] for r in records]
        row = {"n":TEST*len(cols),"mean_spent":fmean(c["spent"] for c in cols),
               "mean_reads":fmean(c["reads"] for c in cols),
               "attempts_each_trial":cols[0]["attempts"]}
        if "complete" in cols[0]:
            row["short_controls"] = sum(c["complete"].get("original",0)<model.POLICY["min_controls"]
                                        for c in cols)
        for world in WORLDS:
            a,b = [c[world] for c in cols],[c[world] for c in base]
            w = {"log_loss":fmean(c["log_loss"] for c in a),
                 "paired_log_loss":_pair([x["log_loss"]-y["log_loss"] for x,y in zip(a,b,strict=True)])}
            for mode in ("guarded","without_support","mean_only"):
                scored = [c[mode] for c in a]
                worst = [dict(c["worst"],seed=r["seed"]) for c,r in zip(scored,records,strict=True) if c["worst"]]
                w[mode] = {"kept":sum(c["kept"] for c in scored),"harm":sum(c["harm"] for c in scored),
                    "regret":fmean(c["regret"] for c in scored),"gain":fmean(c["gain"] for c in scored),
                    "paired_regret":_pair([x[mode]["regret"]-y[mode]["regret"] for x,y in zip(a,b,strict=True)]),
                    "worst":min(worst,key=lambda r:r["gain"]) if worst else None}
            row[world] = w
        report[method] = row
    return report


def run(seed,trials,budget):
    require(type(seed) is int and 0<=seed<2**31 and type(trials) is int and 1<=trials<=128
            and type(budget) is int and 36<=budget<=7200,"Use 1–128 trials and a budget of 36–7200 seconds")
    train,held,entries = catalogue()
    records = []
    for s in range(seed,seed+trials):
        theta = Random(s).randrange(len(model.PRIOR))
        # Same train responses. Only the independent test environment changes.
        flip = tuple(a if i<2 else -a for i,a in enumerate(model.HYPOTHESES[theta]))
        tests = {world:_truth(held,model.HYPOTHESES.index(flip) if world=="reversed_transfer" else theta,world)
                 for world in WORLDS}
        row = {"seed":s,"hypothesis":theta,"selection":{},"protected":{},"generation_1":{},"generation_2":{}}
        for method in model.METHODS:
            w,counts,logbook,left = _train(train,s,theta,method,budget)
            shared = {"spent":budget-left,"reads":len(logbook)}
            row["selection"][method] = {**shared,"attempts":3*(TRAIN+TEST),"history":logbook,
                "complete":counts,**{mode:_performance(w,counts,held,held,d) for mode,d in tests.items()}}
            if method=="random":
                for k in (1,2):
                    for generator in local.GENERATORS:
                        options,attempts = _generate(entries,held,generator,k,s)
                        row[f"generation_{k}"][generator] = {**shared,"attempts":attempts,
                            **{mode:_performance(w,counts,options,held,d) for mode,d in tests.items()}}
            if method=="random":
                row["protected"][method] = row["selection"][method]
            else:
                w,counts,logbook,left = _train(train,s,theta,method,budget,protect=True)
                row["protected"][method] = {"spent":budget-left,"reads":len(logbook),
                    "attempts":3*(TRAIN+TEST),"history":logbook,"complete":counts,
                    **{mode:_performance(w,counts,held,held,d) for mode,d in tests.items()}}
        records.append(row)
    return plans.seal({"format":"math-active-benchmark-v1","status":"simulation_only","protocol":plans.protocol(),
        "train_topics":TRAIN,"held_topics":TEST,"seed":seed,"trials":trials,"budget_seconds":budget,
        "selection":_aggregate(records,"selection",model.METHODS),
        "protected":_aggregate(records,"protected",model.METHODS),
        "generation":{str(k):_aggregate(records,f"generation_{k}",local.GENERATORS) for k in (1,2)},
        "truth":"synthetic_effort_only","promotion":False,"human_observations":0,
        "generation_posterior":"same_random_training","records":records,**plans.STATUS})
