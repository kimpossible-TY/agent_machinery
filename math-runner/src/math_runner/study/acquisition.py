"""Finite-pool selection for the two rare events, with a disjoint random arm."""
from __future__ import annotations

from itertools import combinations
from math import ceil, fsum, log, log1p, sqrt
from random import Random

from . import bayes
from . import discrimination as de
from .event_scores import winner
from .events import META, PLAN, bind_task, check_plan, load_fit
from .files import digest
from .numeric import sigmoid
from .writing import AXES, bundle

POLICIES = ("random","entropy","d_optimal","information","risk")
TARGETS = ("tie","reject_both")


def entropy(p):
    return -fsum(v*log(v) for v in (p,1-p) if v>0)


def acquisition(model,a,b,forecast):
    """Conditional gate uncertainty, freezing the auxiliary anchor fit for acquisition."""
    args = de.projections(model,a,b)
    conditional = forecast["conditional"]
    result = {}
    for target,name in zip(TARGETS,("tie","rejection")):
        mu,var = bayes.linear(model[name],[*args[name],1.])
        weight = model["individual_weight"] if name=="rejection" else 0.
        base = weight*(conditional["joint_individual_exclusion"] or 0.)
        def link(z):
            return (1-weight)*sigmoid(z)+base
        points = [(link(mu+sqrt(var)*z),w) for z,w in bayes.NODES]
        p = fsum(q*w for q,w in points)
        h = entropy(p)
        info = max(0.,h-fsum(w*entropy(q) for q,w in points))
        uncertainty = fsum(w*(q-p)**2 for q,w in points)
        # Expected Brier risk reduction on an independent future replication.
        risk = uncertainty**2/max(1e-15,p*(1-p))
        slope = (1-weight)*sigmoid(mu)*sigmoid(-mu)
        fisher = slope*slope/max(1e-15,link(mu)*(1-link(mu)))
        chance = 1-conditional["rejection"] if target=="tie" else 1.
        result[target] = {
            "probability":forecast["models"]["v05"][target],
            "entropy":chance*h,"information":chance*info,
            "d_optimal":chance*.5*log1p(var*fisher),"risk":chance*risk,
        }
    return result


def candidate(models,topic,left,right,inputs,seconds):
    a,b = inputs[left],inputs[right]
    result = de.forecast(models,a,b)
    return {"topic":topic,"a":left,"b":right,"cost":seconds,
            "models":result["models"],"acquisition":acquisition(models,a,b,result)}


def _pool(data,fit,costs):
    bundle(data)
    raw = data["by_passage"]
    if costs is not None and (not isinstance(costs,dict) or raw.keys()!=costs.keys()
            or any(type(t) not in (float,int) or not .01<=t<=3600 for t in costs.values())):
        raise ValueError("Expected 0.01 to 3600 seconds for every candidate passage hash")
    used = {s[k] for s in fit["selections"]+fit.get("retired",[]) for k in ("a","b")}
    if set(raw).intersection(fit["individual_hashes"]) or any(
            r["rubric"] in fit["individual_rubrics"] for r in raw.values()):
        raise ValueError("Keep individual calibration tasks outside the query pool")
    endpoints = {h:de.endpoint(r) for h,r in raw.items() if h not in used}
    pairs = []
    tasks = fit["tasks"].copy()
    for topic in data["topics"]:
        bind_task(tasks,topic["id"],raw[topic["passages"][0]])
        for a,b in combinations((h for h in topic["passages"] if h in endpoints),2):
            cost = costs[a]+costs[b] if costs else 1.
            pairs.append(candidate(fit["models"],topic["id"],a,b,endpoints,cost))
    return pairs


def rank_key(pair,focus,policy):
    return pair["acquisition"][focus][policy]/pair["cost"]


def _contrast(pair,data):
    # Equate controlled pairs across topics despite their different source lengths.
    return tuple(sorted(tuple(data["by_passage"][pair[side]]["scores"][axis] for axis in AXES[1:])
                        for side in ("a","b")))


def choose(profile,data,*,count=12,controls=None,policy="random",seed=20261223,prefix="G",
           min_gain=0.,seconds=None,costs=None,enrich=False):
    fit = load_fit(profile)
    if controls is None and type(count) is int:
        controls = count//4
    if (type(count) is not int or not 1<=count<=100 or type(controls) is not int
            or not 0<=controls<=count or policy not in POLICIES or type(seed) is not int
            or not isinstance(prefix,str) or not prefix.isascii() or not prefix.isalpha() or len(prefix)>8
            or type(min_gain) not in (float,int) or not 0<=min_gain<=1e6):
        raise ValueError("Invalid query count, control count, policy, prefix, gain or seed")
    if (seconds is None)!=(costs is None) or (seconds is not None and
            (type(seconds) not in (int,float) or not 0<seconds<=1e7)):
        raise ValueError("Supply both a positive time budget and per-passage costs, or neither")
    if policy=="random" and (min_gain or enrich):
        raise ValueError("Enrichment and minimum information require a targeted policy")
    rng = Random(seed)
    remaining = _pool(data,fit,costs)
    initial = len(remaining)
    ids = {row["id"] for row in fit["selections"]+fit.get("retired",[])}
    names = sorted({r["topic"] for r in remaining})
    order = list(names)
    rng.shuffle(order)
    random_slots = set(rng.sample(range(count),controls)) if policy!="random" else set(range(count))
    result,records = [],{}
    contrasts = set()
    used = {k:0 for k in names}
    focus_used = {k:dict.fromkeys(TARGETS,0) for k in names}
    arm_seq = list(TARGETS)
    rng.shuffle(arm_seq)
    active_n = 0
    spent = 0.
    stop = "question_limit"
    for i in range(count):
        if not remaining:
            stop = "pool_exhausted"
            break
        possible = [p for p in remaining if seconds is None or spent+p["cost"]<=seconds+1e-10]
        if not possible:
            stop = "time_budget"
            break
        arm = "random" if i in random_slots else "targeted"
        if arm=="targeted" and min_gain>0:
            qualifying = [p for p in possible if max(rank_key(p,t,"information") for t in TARGETS)>=min_gain]
            if not qualifying:
                stop = "below_minimum_information"
                break
            possible = qualifying
        available = {p["topic"] for p in possible}
        topic = min(available,key=lambda t:(used[t],order.index(t)))
        shortlist = [p for p in possible if p["topic"]==topic]
        before = len(shortlist)
        stratum = "uniform"
        if arm=="random":
            focus = None
            choices = shortlist
        else:
            stratum = "all"
            focus = min(TARGETS,key=lambda t:(focus_used[topic][t],t!=arm_seq[active_n%2]))
            if min_gain>0:
                if not any(rank_key(p,focus,"information")>=min_gain for p in shortlist):
                    focus = next(t for t in TARGETS if t!=focus)
                shortlist = [p for p in shortlist if rank_key(p,focus,"information")>=min_gain]
            if enrich:
                # Test the model's actual decisions where possible. If it never calls
                # this event, probe the upper third of its forecast probabilities.
                predicted = [p for p in shortlist if winner(p["models"]["v05"])==focus]
                shortlist = predicted or sorted(shortlist,key=lambda p:-p["acquisition"][focus]["probability"])[:ceil(len(shortlist)/3)]
                stratum = "predicted" if predicted else "upper_third"
                novel = [p for p in shortlist if _contrast(p,data) not in contrasts]
                if novel:
                    stratum += "_new_contrast"
                    shortlist = novel
            highest = max(rank_key(p,focus,policy) for p in shortlist)
            choices = [p for p in shortlist if rank_key(p,focus,policy)>=highest-1e-13]
            focus_used[topic][focus]+=1
            active_n+=1
        pair = dict(rng.choice(choices))
        if rng.getrandbits(1):
            pair["a"],pair["b"] = pair["b"],pair["a"]
            pair["models"] = {name:{**v,"A":v["B"],"B":v["A"]} for name,v in pair["models"].items()}
        uid = f"{prefix}{i+1:02}"
        if uid in ids:
            raise ValueError("Use a fresh question id prefix")
        pair.update(id=uid,arm=arm,target=focus,stratum=stratum,eligible_in_topic=before,
                    shortlist=len(shortlist),selection_probability=1/len(choices),
                    orientation_probability=.5)
        result.append(pair)
        contrasts.add(_contrast(pair,data))
        spent += pair["cost"]
        used[topic]+=1
        endpoints = {pair["a"],pair["b"]}
        for key in sorted(endpoints):
            records[key] = data["by_passage"][key]
        remaining = [p for p in remaining if p["a"] not in endpoints and p["b"] not in endpoints]
    doc = {"format":PLAN,"status":"planned",**META,"profile_sha256":digest(profile),
           "pool_sha256":digest(data),"policy":policy,"seed":seed,"prefix":prefix,
           "candidate_pairs":initial,"requested":count,"selected_count":len(result),
           "control_slots":[k+1 for k in sorted(random_slots)],"topic_order":order,
           "enrich":enrich,"minimum_information_per_cost":min_gain,"stop_reason":stop,
           "cost_unit":"seconds" if costs else "pair","budget_seconds":seconds,
           "costs_sha256":digest(costs) if costs else None,"spent":spent,
           "probability_scope":"pair_given_remaining_pool_arm_topic_and_target",
           "selected":result,"records":records}
    doc["plan_sha256"] = digest(doc)
    check_plan(doc)
    return doc
