"""Prospective and held-topic scores. Neither class weights nor answer lookups change predictions."""
from __future__ import annotations

from collections import Counter
from math import fsum, log
from statistics import mean

from .discrimination import MODELS, OUTCOMES, fit, forecast
from .writing import fraction


def validate_probs(p):
    if (not isinstance(p,dict) or p.keys()!=set(OUTCOMES)
            or not all(fraction(x) for x in p.values()) or abs(fsum(p.values())-1)>1e-9):
        raise ValueError("Expected a normalized four-way distribution")


def winner(p):
    best = [k for k,v in p.items() if v>=max(p.values())-1e-12]
    return best[0] if len(best)==1 else "undecided"


def _ratio(a,b):
    return a/b if b else None


def _binary(trials,kind):
    actual = [y==kind for y,p in trials]
    guessed = [winner(p)==kind for y,p in trials]
    scores = [p[kind] for y,p in trials]
    tp = sum(x and y for x,y in zip(actual,guessed))
    pos,pred = sum(actual),sum(guessed)
    negatives = len(actual)-pos
    # Pairwise concordance, giving half credit to tied scores.
    wins = 0.
    below = 0
    for score,(yes,no) in sorted(_groups(zip(scores,actual)).items()):
        wins += yes*(below+no/2)
        below += no
    return {"observed":pos,"predicted":pred,"true_positive":tp,"false_positive":pred-tp,
            "false_negative":pos-tp,"true_negative":negatives-(pred-tp),
            "precision":_ratio(tp,pred),"recall":_ratio(tp,pos),"f1":_ratio(2*tp,pos+pred),
            "average_probability":mean(scores),"auroc":_ratio(wins,pos*negatives),
            "brier":mean((v-y)**2 for v,y in zip(scores,actual)),
            "log_loss":-mean(log(max(v if y else 1-v,1e-15)) for v,y in zip(scores,actual))}


def _groups(pairs):
    result = {}
    for score,truth in pairs:
        result.setdefault(score,[0,0])[int(not truth)] += 1
    return result


def metrics(trials):
    if not trials:
        return {"n":0,"log_loss":None,"brier":None}
    table = {k:dict.fromkeys((*OUTCOMES,"undecided"),0) for k in OUTCOMES}
    strict = []
    relative = []
    for y,p in trials:
        validate_probs(p)
        if y not in OUTCOMES:
            raise ValueError("Score decisions only")
        table[y][winner(p)]+=1
        if y in ("A","B"):
            diff = p[y]-p["B" if y=="A" else "A"]
            strict.append(.5 if abs(diff)<=1e-12 else int(diff>0))
        if y!="reject_both":
            relative.append(-log(max(p[y]/max(1-p["reject_both"],1e-15),1e-15)))
    return {"n":len(trials),"log_loss":-mean(log(max(p[y],1e-15)) for y,p in trials),
            "brier":mean(fsum((v-int(k==y))**2 for k,v in p.items()) for y,p in trials),
            "top_correct":sum(table[k][k] for k in OUTCOMES),"confusion":table,
            "strict_n":len(strict),"strict_direction_accuracy":mean(strict) if strict else None,
            "relative_n":len(relative),"relative_log_loss":mean(relative) if relative else None,
            **{k:_binary(trials,k) for k in ("tie","reject_both")}}


def compare(records):
    return {name:metrics([(r["choice"],r["models"][name]) for r in records]) for name in MODELS}


def validate(rows,scale,individual):
    topics = sorted({r[0] for r in rows})
    all_rows,folds = [],[]
    for name in topics:
        train = [r for r in rows if r[0]!=name]
        test = [r for r in rows if r[0]==name]
        fold = {"held_out":name,"train_topics":sorted({t for t,*_ in train}),
                "train_n":len(train),"test_n":len(test),"training_counts":dict(Counter(r[2] for r in train))}
        folds.append(fold)
        if not any(r[2]!="reject_both" for r in train):
            fold.update(status="insufficient_training")
            continue
        model = fit(train,scale,individual)
        records = [{"id":uid,"choice":y,**forecast(model,a,b)} for _,uid,y,a,b in test]
        fold.update(status="scored",scores=compare(records),records=records,
                    tie_mode=model["tie"]["mode"],rejection_mode=model["rejection"]["mode"])
        all_rows.extend(records)
    return {"method":"leave_one_topic_out", "external_anchors_fixed":individual is not None,
            "status":"complete" if len(rows)==len(all_rows) else "partial" if all_rows else "insufficient_topics",
            "scores":compare(all_rows),"folds":folds}
