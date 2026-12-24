"""Evaluation of observable next viewport anchors, conditional on a qualifying move.

No inferred intention, gaze, or cognitive labels. Count tables exist only inside the
training side of a held-family fold. Sparse batches do not fit any transition model.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from math import fsum, log
from statistics import fmean

from . import STATUS
from ..corpus.verify import require
from ..files import digest

POLICY = {"min_families":8,"min_transitions":64,"min_train_families":7,"min_train_steps":48,
          "max_weight_per_train_family":32, "duration_cut_ms":[2000,7000],
          "prior_weight":6,"distance_power":2,"forward_weight":3,
          "validation":"leave_one_family_out","target":"next_stable_anchor_given_movement",
          "goal":"declared_document_goal_only","reader_goal":None,
          "metric":"family_macro_negative_log_likelihood_nats","promotion":"never"}
MODELS = ("order","context","duration")
METRICS = ("nll","brier","top1")
FORMAT = "math-natural-evaluation-v1"


def _group(origin,dest,links):
    if dest==origin+1:
        return "adjacent"
    if dest>origin:
        return "forward_skip"
    return "dependency" if dest in links else "other_back"


def _context(graph,step):
    i = step["from"]
    return (graph["document_goal"],graph["nodes"][i]["role"],
            bool(graph["dependencies"][i]),step["previous_direction"])


def _bin(step):
    return sum(step["source_ms"]>=bound for bound in POLICY["duration_cut_ms"])


def _features(graph,step):
    base = _context(graph,step)
    return ((),base,(*base,_bin(step)))


def _train(examples):
    tables = defaultdict(Counter)
    for graph,steps in examples:
        weight = min(1.,POLICY["max_weight_per_train_family"]/len(steps))
        for t in steps:
            i = t["from"]
            category = _group(i,t["to"],graph["dependencies"][i])
            for key in _features(graph,t):
                tables[key][category] += weight
    return tables


def _update(base,groups,counts):
    # Structural zeroes stay zero. Within-group distances keep the same prior.
    mass = Counter()
    for j,v in base.items():
        mass[groups[j]] += v
    alpha = POLICY["prior_weight"]
    norm = alpha+fsum(counts[k] for k in mass)
    return {j:v*(alpha+counts[groups[j]]/mass[groups[j]])/norm for j,v in base.items()}


def predict(tables,graph,step):
    """No destination, destination duration, return flag, response or future geometry."""
    i = step["from"]
    destinations = [j for j in range(len(graph["nodes"])) if j!=i]
    raw = {j:(POLICY["forward_weight"] if j>i else 1)/(1+abs(j-i))**POLICY["distance_power"]
           for j in destinations}
    norm = fsum(raw.values())
    order = {j:v/norm for j,v in raw.items()}
    groups = {j:_group(i,j,graph["dependencies"][i]) for j in destinations}
    root,context,duration = _features(graph,step)
    pooled = _update(order,groups,tables.get(root,Counter()))
    current = _update(pooled,groups,tables.get(context,Counter()))
    timed = _update(current,groups,tables.get(duration,Counter()))
    return {"order":order,"context":current,"duration":timed}


def _metrics(probs,target):
    brier = fsum((p-int(j==target))**2 for j,p in probs.items())
    return {"nll":-log(probs[target]),"brier":brier,"top1":int(max(probs,key=probs.get)==target)}


def _average(values):
    return {m:{k:fmean(row[m][k] for row in values) for k in METRICS} for m in MODELS}


def _validated(family,eligible):
    held_graph,held_steps = eligible[family]
    training = sorted(set(eligible)-{family})
    tables = _train(eligible[g] for g in training)
    rows,points = [],[]
    for t in held_steps:
        distributions = predict(tables,held_graph,t)
        observed = t["to"]
        rows.append({m:_metrics(p,observed) for m,p in distributions.items()})
        points.append({"event":t["start_event"],"from":t["from"],"observed":observed,
                       "prior_direction":t["previous_direction"],"source_ms":t["source_ms"],
                       "duration_bin":_bin(t),"probability":{m:p[observed] for m,p in distributions.items()},
                       "top":{m:max(p,key=p.get) for m,p in distributions.items()}})
    return {"family":family,"train_families":training,
            "train_steps":sum(len(eligible[g][1]) for g in training),
            "held_steps":len(held_steps),"scores":_average(rows),"predictions":points,
            "train_table_sha256":digest(sorted([(repr(k),dict(c)) for k,c in tables.items()]))}


def _contrast(folds,base):
    gains = [r["scores"][base]["nll"]-r["scores"]["duration"]["nll"] for r in folds]
    total = fsum(gains)
    influence = [(total-v)/(len(gains)-1) for v in gains]
    return {"mean_reduction_nats":fmean(gains),"improved_families":sum(v>1e-12 for v in gains),
            "tied_families":sum(abs(v)<=1e-12 for v in gains),
            "range_after_removing_one_score":[min(influence),max(influence)]}


def evaluate(pairs):
    require(0<len(pairs)<=256,"Expected a bounded, nonempty cohort")
    origins = {r["origin"] for _,r in pairs}
    require(len(origins)==1,"Separate synthetic and observed records")
    require(len({r["events_sha256"] for _,r in pairs})==len(pairs),"Repeated receipt")
    require(all(r["plan_sha256"]==p["fingerprint"] and r["article_sha256"]==p["graph"]["content_sha256"]
                for p,r in pairs),"Mismatched reading and article")
    groups = Counter(p["article"]["family"] for p,_ in pairs)
    bodies = Counter(r["article_sha256"] for _,r in pairs)
    paths = Counter(r["trace_sha256"] for _,r in pairs)
    eligible,receipts = {},[]
    for plan,r in pairs:
        family = plan["article"]["family"]
        reasons = list(r["exclusions_from_model"])
        # Symmetric exclusions preclude selecting a preferred version or first response after seeing it.
        if groups[family]!=1:
            reasons.append("multiple_family_exposures")
        if bodies[r["article_sha256"]]!=1:
            reasons.append("repeated_content")
        if paths[r["trace_sha256"]]!=1:
            reasons.append("repeated_trajectory")
        if not reasons:
            eligible[family] = (plan["graph"],r["transitions"])
        receipts.append({"session":r["events_sha256"],"family":family,"exclusions":reasons,
                         "blocks_observed":r["blocks_observed"],"metrics":r["metrics"]})
    steps = [len(t) for _,t in eligible.values()]
    support = {"min_families":len(eligible),"min_transitions":sum(steps),
               "min_train_families":max(0,len(eligible)-1),"min_train_steps":sum(steps)-max(steps,default=0)}
    shortfall = {k:POLICY[k]-n for k,n in support.items() if n<POLICY[k]}
    origin = next(iter(origins))
    report = {"format":FORMAT,"origin":origin,"sessions":len(pairs),"families":len(groups),
              "eligible_families":len(eligible),"support":support,"shortfall":shortfall,
              "policy":POLICY,"receipts":receipts,"no_latent_states":True,**STATUS}
    if shortfall:
        return {**report,"status":"descriptive_only","fitted_folds":0,
                "folds":[],"macro":None,"duration_gain":None}
    folds = [_validated(key,eligible) for key in sorted(eligible)]
    return {**report,"status":"simulation_only" if origin=="rehearsal" else "held_family_evaluation",
            "fitted_folds":len(folds),"folds":folds,"macro":_average([f["scores"] for f in folds]),
            "duration_gain":{base:_contrast(folds,base) for base in ("order","context")}}
