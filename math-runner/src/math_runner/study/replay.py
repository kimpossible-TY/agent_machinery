"""Two-query, finite-pool replay. Each held-out topic stays sealed until evaluation."""
from __future__ import annotations

from collections import Counter
from itertools import permutations
from math import fsum
from statistics import mean

from . import discrimination as de
from .acquisition import POLICIES, TARGETS, candidate, rank_key
from .event_scores import metrics
from .events import META, history_from_previous, individuals
from .files import digest

SCORES = ("log_loss","brier","tie_brier","reject_brier","top_accuracy","labels_used")


def _options(candidates,focus,policy):
    if policy=="random":
        return list(candidates)
    values = {k:rank_key(v,focus,policy) for k,v in candidates.items()}
    best = max(values.values())
    return [i for i,v in values.items() if v>=best-1e-13]


def _distribution(first,second,policy):
    """Exact mixing over the two focus orders, uniform choices and tied maxima."""
    weights = Counter()
    for x,y in permutations(TARGETS):
        options = _options(first,x,policy)
        for i in options:
            remaining = _options(second[i],y,policy)
            for j in remaining:
                weights[tuple(sorted((i,j)))] += .5/len(options)/len(remaining)
    return weights


def _split(rows,vectors,labels,query_topic,test_topic,scale,individual):
    train = [r for r in rows if r[0] not in (query_topic,test_topic)]
    test = [r for r in rows if r[0]==test_topic]
    # The selector sees endpoints, never the proposed answer or held-out score.
    options = {s["id"]:(s["a"],s["b"]) for s in labels if s["topic"]==query_topic}
    remaining = {i:[j for j,b in options.items() if set(a).isdisjoint(b)] for i,a in options.items()}
    eligible = [i for i in options if remaining[i]]
    if not eligible or not test or not any(r[2]!="reject_both" for r in train):
        raise ValueError("Each split needs relative training data, a test decision and two disjoint queries")
    choices = {r[1]:r for r in rows if r[0]==query_topic}

    def train_on(ids):
        extra = [choices[k] for k in ids if k in choices]  # abstention still costs a query
        return de.fit(train+extra,scale,individual),len(extra)

    def evaluate(model,n_used):
        report = metrics([(r[2],de.forecast(model,r[3],r[4])["models"]["v05"]) for r in test])
        return {"log_loss":report["log_loss"],"brier":report["brier"],"tie_brier":report["tie"]["brier"],
                "reject_brier":report["reject_both"]["brier"],"top_accuracy":report["top_correct"]/len(test),
                "labels_used":n_used}

    def query_scores(model,ids):
        return {k:candidate(model,query_topic,*options[k],vectors,1.) for k in ids}

    initial,_ = train_on(())
    first = query_scores(initial,eligible)
    second = {i:query_scores(train_on((i,))[0],remaining[i]) for i in eligible}
    weights = {name:_distribution(first,second,name) for name in POLICIES}
    # All strategies are now locked. Only now access test outcomes for scoring.
    result = {"no_query":evaluate(initial,0)}
    pairs = {k:evaluate(*train_on(k)) for k in weights["random"]}
    for name,dist in weights.items():
        if abs(fsum(dist.values())-1)>1e-10:
            raise ValueError("Incomplete replay support")
        result[name] = {metric:fsum(p*pairs[k][metric] for k,p in dist.items()) for metric in SCORES}
    return {"query_topic":query_topic,"test_topic":test_topic,"train_n":len(train),"test_n":len(test),
            "eligible_first":len(first),"possible_unordered_paths":len(pairs),"scores":result}


def replay(previous,data,anchor_paths=None):
    labels = history_from_previous(previous,data)
    topics = sorted({s["topic"] for s in labels})
    scale = previous["fit"]["relative"].get("prior_sd")
    if type(scale) not in (int,float) or not .1<=scale<=2:
        raise ValueError("Invalid replay prior scale")
    if not 3<=len(topics)<=6 or max(Counter(s["topic"] for s in labels).values())>16:
        raise ValueError("Exact replay supports 3 to 6 topics with at most 16 observed pairs each")
    vectors = {h:de.endpoint(r) for h,r in data["by_passage"].items()}
    rows = [(s["topic"],s["id"],s["choice"],vectors[s["a"]],vectors[s["b"]])
            for s in labels if s["choice"] in de.OUTCOMES]
    observations,anchor_meta,_ = individuals(anchor_paths,data["by_passage"])
    individual = de.absolute(observations,scale)
    splits = [_split(rows,vectors,labels,q,t,scale,individual) for q,t in permutations(topics,2)]
    summary = {}
    for method in ("no_query",*POLICIES):
        values = [split["scores"] for split in splits]
        summary[method] = {k:mean(score[method][k] for score in values) for k in SCORES}
        for reference in ("no_query","random"):
            summary[method]["lower_log_loss_than_"+reference] = sum(
                score[method]["log_loss"]<score[reference]["log_loss"]-1e-12 for score in values)
    return {"format":"math-reader-replay-v1","status":"replayed",**META,
            "previous_sha256":digest(previous),"traits_sha256":digest(data),"individual":anchor_meta,
            "external_anchors_fixed":individual is not None,"queries":2,"cost_unit":"pair",
            "n_available":len(labels),"n_decided":len(rows),"n_splits":len(splits),
            "method":"ordered_distinct_query_and_test_topics_exact_macro_average",
            "enrich":False,"control_slots":0,"summary":summary,"splits":splits,
            "warnings":["exploratory_replay","overlapping_splits","unobserved_reading_costs"]}
