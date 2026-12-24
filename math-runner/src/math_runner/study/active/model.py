"""Finite-hypothesis ordinal effort model. No gaze, adoption labels or causal interpretation."""
from __future__ import annotations

from itertools import product
from math import exp, fsum, log, log1p, sqrt
from random import Random

from ..corpus.verify import require
from ..files import digest
from ..paths.events import LEVELS

LABELS = ("low","some","high")
OUTCOMES = tuple(product(range(3),repeat=2))
METHODS = ("random","entropy","d_optimal","information","risk")
HYPOTHESES = tuple(product((-1.,1.),repeat=5))
PRIOR = (1./len(HYPOTHESES),)*len(HYPOTHESES)
POLICY = {"explore":.2,"original_reserve":.3,"uncertainty_penalty":1.,"min_gain":.025,
          "min_topics":8,"min_controls":2,"min_variant":2,"cutpoints":[-.8,.8],
          "parameters":["mental_intercept","visual_intercept","bridge","recall","cue"],
          "production_default":"random","scale":"mean_ordinal_effort","promotion":False}


def _logistic(t):
    return 1/(1+exp(-t))


def ordinal(t):
    low = _logistic(POLICY["cutpoints"][0]-t)
    high = _logistic(t-POLICY["cutpoints"][1])
    p = (low,1-low-high,high)
    a,b = -low*(1-low),high*(1-high)
    fisher = sum(v*v/q for q,v in zip(p,(a,-a-b,b),strict=True))
    return p,fisher


def _eta(row,w):
    m,v,h,r,c = w
    k = row["operation"]
    d = row["distance"]
    length = row["extra"]
    base = row["load"]
    # These coefficients specify an experimental design prior. Only the signs
    # and two baseline offsets vary. Reports identify this restricted family.
    a = -.55+.9*m+.55*base+.40*length
    b = -.55+.9*v+.65*base+.55*length
    if k=="bridge":
        a+=h*(.8+.45*d)
        b+=h*(.3+.50*d)
    elif k=="recall":
        a+=r*(.25+.40*d)
        b+=r*(.55+.75*d)
    elif k=="cue":
        a+=c*.18
        b+=c*(.42+.55*d)
    return a,b


def prepare(row):
    require(row["operation"] in ("original","bridge","recall","cue") and
            all(type(row[k]) in (int,float) and 0<=row[k]<=1 for k in ("distance","load","extra"))
            and type(row["seconds"]) is int and 1<=row["seconds"]<=7200,"Invalid design covariates")
    eta,pmf,fish,values = [],[],[],[]
    for w in HYPOTHESES:
        m,v = _eta(row,w)
        a,fa = ordinal(m)
        b,fb = ordinal(v)
        eta.append((m,v))
        fish.append((fa,fb))
        pmf.append(tuple(a[i]*b[j] for i,j in OUTCOMES))
        values.append(-.25*(a[1]+2*a[2]+b[1]+2*b[2]))
    return {**row,"eta":eta,"fisher":fish,"likelihood":pmf,"utility":values}


def mean(w,values):
    return fsum(x*y for x,y in zip(w,values,strict=True))


def predictive(w,row):
    return [mean(w,q) for q in zip(*row["likelihood"],strict=True)]


def update(w,row,labels):
    """Marginalize each unreported axis. Abstention never becomes an easy read."""
    require(set(labels)==set(LEVELS) and all(t in (*LABELS,None) for t in labels.values()),
            "Unknown effort response")
    mask = [i for i,z in enumerate(OUTCOMES) if all(
        labels[name] is None or LABELS[level]==labels[name] for name,level in zip(LEVELS,z,strict=True))]
    if len(mask)==len(OUTCOMES):
        return w
    a = [weight*fsum(q[i] for i in mask) for weight,q in zip(w,row["likelihood"],strict=True)]
    z = fsum(a)
    require(z>0,"No posterior mass")
    return tuple(v/z for v in a)


def entropy(probabilities):
    return -fsum(p*log(p) for p in probabilities if p>0.)


def information(w,row):
    dist = predictive(w,row)
    return max(0.,entropy(dist)-mean(w,[entropy(p) for p in row["likelihood"]]))


def d_optimal(w,row):
    """Local log-determinant design with two observable ordinal predictors."""
    x,y = zip(*row["eta"],strict=True)
    a,b = zip(*row["fisher"],strict=True)
    u,v = mean(w,x),mean(w,y)
    xx = mean(w,[(r-u)**2 for r in x])
    yy = mean(w,[(r-v)**2 for r in y])
    xy = mean(w,[(r-u)*(s-v) for r,s in zip(x,y,strict=True)])
    p,q = mean(w,a),mean(w,b)
    return .5*log1p(p*xx+q*yy+p*q*max(0.,xx*yy-xy**2))


def choice_risk(w,row,decisions):
    """Expected reduction in Bayes decision regret on other eligible families.

    Use joint weights w(theta)*P(Y|theta,x), so no division by tiny predictive
    probabilities is necessary. A held-out family is never in decisions.
    """
    gains = []
    for family,actions in decisions.items():
        if family==row["family"] or len(actions)<2:
            continue
        base = max(mean(w,a["utility"]) for a in actions)
        future = []
        for action in actions:
            vector = [v*u for v,u in zip(w,action["utility"],strict=True)]
            future.append([mean(vector,p) for p in zip(*row["likelihood"],strict=True)])
        after = fsum(map(max,zip(*future,strict=True)))
        gains.append(max(0.,after-base))
    return fsum(gains)/len(gains) if gains else 0.


def criteria(w,row,decisions,methods=METHODS):
    out = {}
    for method in methods:
        if method=="random":
            score = 1.
        elif method=="entropy":
            score = entropy(predictive(w,row))
        elif method=="d_optimal":
            score = d_optimal(w,row)
        elif method=="information":
            score = information(w,row)
        elif method=="risk":
            score = choice_risk(w,row,decisions)
        else:
            raise ValueError("Unknown policy")
        out[method] = {"value":score,"per_second":score/row["seconds"] if method!="random" else None}
    return out


def select(w,groups,method,seed,seconds,*,all_scores=True,protect=False):
    """Control draw is uniform over available families, then within family."""
    require(method in METHODS and type(seed) is int and type(seconds) is int and seconds>=0,"Bad policy or budget")
    eligible = {k:[r for r in items if r["seconds"]<=seconds] for k,items in sorted(groups.items())}
    eligible = {k:sorted(v,key=lambda r:r["id"]) for k,v in eligible.items() if v}
    options = [r for rows in eligible.values() for r in rows]
    require(len(set(r["id"] for r in options))==len(options) and
            all(r["family"]==k for k,rows in eligible.items() for r in rows),"Mixed family or repeated action")
    if not options:
        return None
    scores = {r["id"]:criteria(w,r,groups,METHODS if all_scores else (method,)) for r in options}
    random_mass = {r["id"]:1/len(eligible)/len(eligible[r["family"]]) for r in options}
    if method=="random":
        best = []
    else:
        values = {key:d[method]["per_second"] for key,d in scores.items()}
        v = max(values.values())
        best = [key for key,q in values.items() if abs(q-v)<=1e-14] if v>1e-14 else []
    rate = POLICY["explore"] if best else 1.
    controls = [r["id"] for r in options if r["operation"]=="original"]
    reserve = POLICY["original_reserve"] if protect and best and controls else 0.
    weights = {key:rate*p+((1-rate-reserve)/len(best) if key in best else 0.)
               +(reserve/len(controls) if key in controls else 0.) for key,p in random_mass.items()}
    rng = Random(seed)
    coin = rng.random()
    if coin<rate:
        arm = "uniform"
        group = rng.choice(list(eligible))
        selected = rng.choice(eligible[group])["id"]
    elif coin<rate+reserve:
        arm = "original_control"
        selected = rng.choice(controls)
    else:
        arm = "targeted"
        selected = rng.choice(best)
    action = next(r for r in options if r["id"]==selected)
    return {"id":selected,"family":action["family"],"seconds":action["seconds"],
            "policy":method,"seed":seed,"arm":arm,"original_weight":reserve,
            "propensity":weights[selected],"probabilities":weights,"scores":scores,
            "eligible_count":len(options),"best":best,"uniform_weight":rate,
            "predicted_joint":predictive(w,action),"prior_sha256":digest(w)}


def delta(w,alternative,original,beta):
    """Paired utility difference under the *same* hypothesis, preserving covariance."""
    require(type(beta) in (int,float) and 0<=beta<=10,"Invalid penalty")
    d = [a-o for a,o in zip(alternative["utility"],original["utility"],strict=True)]
    mu = mean(w,d)
    sd = sqrt(max(0.,mean(w,[(v-mu)**2 for v in d])))
    return {"mean":mu,"sd":sd,"lower":mu-beta*sd}


def recommend(w,actions,counts,*,simulated=False):
    """An exploratory design can display an alternative without endorsing it."""
    originals = [a for a in actions if a["operation"]=="original"]
    if len(originals)!=1:
        return {"status":"manual_review","reason":"unverified_original","choice":None,"comparisons":[]}
    original = originals[0]
    compare = []
    for row in actions:
        kind = row["operation"]
        gain = delta(w,row,original,POLICY["uncertainty_penalty"])
        ready = (counts.get("original",0)>=POLICY["min_controls"] and
                 counts.get(kind,0)>=POLICY["min_variant"] and sum(counts.values())>=POLICY["min_topics"])
        compare.append({"id":row["id"],"operation":kind,**gain,
                        "supported":bool(simulated or ready)})
    improvements = [m for m in compare if m["supported"] and m["lower"]>POLICY["min_gain"]]
    if not improvements:
        return {"status":"keep_original","choice":original["id"],"comparisons":compare,
                "reason":"insufficient_evidence" if not any(m["supported"] for m in compare if m["operation"]!="original")
                         else "uncertain_or_small_gain"}
    top = max(improvements,key=lambda m:m["lower"])
    return {"status":"review_candidate","choice":top["id"],"comparisons":compare,
            "reason":"positive_paired_margin"}
