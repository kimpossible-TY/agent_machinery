"""Reader preferences on measured features. Keep ranking, joint refusal and adoption separate."""
from __future__ import annotations

from collections import Counter
from itertools import combinations
from math import fsum, log
from statistics import StatisticsError, correlation, mean

from . import bayes
from .diagnostics import check_reports
from .feedback import RELATIVE
from .files import digest
from .irt import documents
from .numeric import spectrum
from .writing import AXES, CONTEXT, SPLIT, bundle, evidence_groups, validate_record

FORMAT = "math-reader-profile-v1"
PRIMARY = "split_linear"
ANSWERS = (*RELATIVE,"reject_both")
CURVES = tuple(f"{k}^2" for k in AXES)
CROSSES = tuple(f"{a}*{b}" for a,b in combinations(SPLIT,2))
VARIANTS = {
    "constant": (),
    "presentation": ("A_first",),
    "length": ("log_length",),
    "context": CONTEXT,
    "density_only": SPLIT[:1],
    "density_context": (SPLIT[0],*CONTEXT),
    "steps_context": (SPLIT[1],*CONTEXT),
    "verbal_context": (SPLIT[2],*CONTEXT),
    PRIMARY: AXES,
    "quadratic": (*AXES,*CURVES),
    "interactions": (*AXES,*CURVES,*CROSSES),
}


def _features(record):
    values = validate_record(record)
    x = {k:2*v-1 for k,v in zip(AXES,values)}
    x.update({f"{k}^2":x[k]**2 for k in AXES})
    x.update({f"{a}*{b}":x[a]*x[b] for a,b in combinations(SPLIT,2)})
    x["log_length"] = log(record["math_chars"]+record["prose_chars"])
    return x


def _probe_baseline(reports, data, vectors):
    if not reports:
        return False
    check_reports(reports)
    if {tuple(r["passage_sha256"]) for r in reports} != {tuple(t["passages"]) for t in data["topics"]}:
        raise ValueError("Decision baseline must match the exact ordered passages of every topic")
    for _,_,key,row in documents(reports):
        known = [x for x in row if x is not None]
        if not known:
            return False
        vectors[key]["probe_fraction"] = 2*mean(known)-1
    return True


def _pairs(data, reader, vectors):
    result = []
    for row in reader["rows"]:
        if row["choice"] not in ANSWERS:
            continue
        t = data["topics"][row["topic"]]
        left,right = (vectors[t["passages"][row[k]]] for k in ("a","b"))
        result.append((t["id"],row["id"],row["choice"],left,right))
    return result


def _adoptions(data, labels, vectors):
    if labels is None:
        return []
    if (not isinstance(labels,dict) or not labels.keys() <= vectors.keys()
            or any(v not in ("yes","no","unclear") for v in labels.values())):
        raise ValueError("Individual adoption labels map known passage hashes to yes, no or unclear")
    return [(t["id"],[vectors[h][k] for k in AXES],int(labels[h]=="yes"))
            for t in data["topics"] for h in t["passages"] if labels.get(h) in ("yes","no")]


def _diff(a,b,names):
    return [1.0 if k=="A_first" else a[k]-b[k] for k in names]


def _midpoint(a,b,names):
    return [(a[k]+b[k])/2 for k in names]


def _relative(rows,names,scale):
    obs = [(_diff(a,b,names),choice) for _,_,choice,a,b in rows if choice in RELATIVE]
    return bayes.fit("relative",names,obs,scale) if obs else None


def _binary(family,obs,scale,*,constant=False):
    if not obs:
        return None
    one_class = len({v for _,v in obs})==1
    if one_class and family == "adoption":
        return None
    sparse = constant or one_class
    design = [([],v) for _,v in obs] if sparse else obs
    model = bayes.fit(family,() if sparse else AXES,design,scale)
    model["positives"] = sum(v for _,v in obs)
    model["mode"] = ("single_class_intercept_only" if one_class else
                     "intercept_only" if constant else "feature_model")
    return model


def _rejections(rows,scale,constant=False):
    return _binary("rejection",[(_midpoint(a,b,AXES),int(choice=="reject_both"))
                                for _,_,choice,a,b in rows],scale,constant=constant)


def _refusal(model,a,b):
    return bayes.binary(model,_midpoint(a,b,model["terms"][:-1]))


def _joint(rel,p):
    return {**{k:(1-p)*v for k,v in rel.items()}, "reject_both":p}


def _summary(trials, *, binary=False):
    """Every scored outcome is held out. The multiclass Brier uses the sum across categories."""
    if not trials:
        return {"n":0,"log_loss":None,"brier":None}
    losses, brier, strict, ties = [],[],[],[]
    for y,probs in trials:
        losses.append(-log(max(1e-15,probs[y])))
        brier.append(fsum((p-int(k==y))**2 for k,p in probs.items()))
        if binary:
            brier[-1] /= 2
        if y in ("A","B"):
            delta = probs[y]-probs["B" if y=="A" else "A"]
            strict.append(.5 if abs(delta)<1e-12 else float(delta>0))
        if "tie" in probs:
            ties.append((probs["tie"]-int(y=="tie"))**2)
    result = {"n":len(trials),"log_loss":mean(losses),"brier":mean(brier)}
    if not binary:
        result.update(strict_n=len(strict),strict_direction_accuracy=mean(strict) if strict else None,
                      strict_correct=strict.count(1.),strict_equal_probabilities=strict.count(.5),
                      tie_brier=mean(ties) if ties else None)
        for kind in ("tie","reject_both"):
            if kind in trials[0][1]:
                actual = [p for y,p in trials if y==kind]
                result[kind+"_observed"] = len(actual)
                result[kind+"_top_correct"] = sum(p[kind]>max(v for k,v in p.items() if k!=kind)
                                                 for p in actual)
    else:
        result.update(positives=sum(y for y,_ in trials),mean_probability=mean(p[1] for _,p in trials))
    return result


def _binary_trial(y,p):
    return y,{0:1-p,1:p}


def _validate(rows,adoptions,variants,scale):
    """Refit from scratch after removing a topic, including all of its repeated passages."""
    names = sorted({r[0] for r in rows} | {r[0] for r in adoptions})
    totals = {k:[] for k in variants}
    rejected,constant,joint,selected,folds = [],[],[],[],[]
    for topic in names:
        train = [r for r in rows if r[0]!=topic]
        test = [r for r in rows if r[0]==topic]
        adopted = _binary("adoption",[(x,y) for t,x,y in adoptions if t!=topic],scale)
        valid_adoption = [(x,y) for t,x,y in adoptions if t==topic]
        held_adoption = ([_binary_trial(y,bayes.binary(adopted,x)["probability"])
                          for x,y in valid_adoption] if adopted else [])
        selected.extend(held_adoption)
        info = {"held_out":topic, "train_topics":sorted({r[0] for r in train}),
                "test_pairs":len(test), "train_pairs":len(train),
                "test_adoption_labels":len(valid_adoption), "adoption":_summary(held_adoption,binary=True)}
        folds.append(info)
        if not test or not train or not any(r[2] in RELATIVE for r in train):
            info["status"] = "insufficient_pairs"
            continue
        info["status"] = "scored"
        reject = _rejections(train,scale)
        base = _rejections(train,scale,constant=True)
        info["rejection_train_positives"] = reject["positives"]
        info["rejection_mode"] = reject["mode"]
        predictions = {}
        for variant,terms in variants.items():
            fit = _relative(train,terms,scale)
            if variant==PRIMARY:
                info["relative_training_summary"] = fit["summary"]
            trials = []
            for _,uid,y,a,b in test:
                if y=="reject_both" and variant!=PRIMARY:
                    continue
                p = bayes.relative(fit,_diff(a,b,terms))["probabilities"]
                if variant==PRIMARY:
                    predictions[uid] = p
                if y in RELATIVE:
                    trials.append((y,p))
            totals[variant].extend(trials)
            info.setdefault("relative",{})[variant] = _summary(trials)
        rr,cc,jj = [],[],[]
        outcomes = []
        for _,uid,y,a,b in test:
            p = _refusal(reject,a,b)["probability"]
            p0 = _refusal(base,a,b)["probability"]
            rr.append(_binary_trial(int(y=="reject_both"),p))
            cc.append(_binary_trial(int(y=="reject_both"),p0))
            combined = _joint(predictions[uid],p)
            jj.append((y,combined))
            outcomes.append({"id":uid,"choice":y,"relative":predictions[uid],"conditional_on_decision":combined})
        rejected.extend(rr)
        constant.extend(cc)
        joint.extend(jj)
        info.update(rejection=_summary(rr,binary=True),four_way=_summary(jj),predictions=outcomes)
    relative = {k:_summary(v) for k,v in totals.items()}
    for k,stats in relative.items():
        scores = [fold["relative"][k]["log_loss"] for fold in folds
                  if "relative" in fold and fold["relative"][k]["n"]]
        stats["mean_topic_log_loss"] = mean(scores) if scores else None
    return {
        "method":"leave_one_topic_out", "exploratory":True,
        "status":"complete" if len(joint)==len(rows) else "partial" if joint else "insufficient_topics",
        "relative":relative, "rejection":_summary(rejected,binary=True),
        "rejection_intercept_only":_summary(constant,binary=True),
        "four_way":_summary(joint), "individual_adoption":_summary(selected,binary=True),
        "folds":folds,
    }


def _geometry(rows):
    out = {}
    for name,levels in (("with_ties",RELATIVE),("strict",("A","B"))):
        pairs = [(a,b) for _,_,y,a,b in rows if y in levels]
        out[name] = spectrum([_diff(a,b,AXES) for a,b in pairs],AXES)
        out[name]["split_only"] = spectrum([_diff(a,b,SPLIT) for a,b in pairs],SPLIT)
    out["alternative_models"] = {
        k:spectrum([_diff(a,b,VARIANTS[k]) for _,_,y,a,b in rows if y in RELATIVE],VARIANTS[k])
        for k in ("quadratic","interactions")}
    out["contrasts"] = {}
    for k in AXES:
        votes,isolated = Counter(),Counter()
        for _,_,y,a,b in rows:
            if a[k]==b[k]:
                continue
            outcome = y
            if y in ("A","B"):
                outcome = "higher" if (a[k]>b[k])==(y=="A") else "lower"
            votes[outcome] += 1
            if all(a[j]==b[j] for j in AXES if j!=k):
                isolated[outcome] += 1
        out["contrasts"][k] = {"any_difference":dict(votes),"only_measured_difference":dict(isolated)}
    return out


def _support(data,reader):
    """Count each distinct text once. The same proof may occur in multiple contexts."""
    keys = {data["topics"][r["topic"]]["passages"][r[k]]
            for r in reader["rows"] if r["choice"] in RELATIVE for k in ("a","b")}
    records = [data["by_passage"][h] for h in sorted(keys)]
    counts = Counter()
    for r in records:
        counts.update(r["counts"])
    correlations = {}
    for a,b in combinations(SPLIT,2):
        try:
            value = correlation([r["scores"][a] for r in records],[r["scores"][b] for r in records])
        except StatisticsError:
            value = None
        correlations[f"{a}*{b}"] = value
    return {"distinct_relative_passages":len(keys),"step_counts":dict(counts),
            "trait_correlations":correlations}


def _optima(model,bounds):
    """Require supported signs at both ends of observed support, not merely a concave MAP."""
    result = {}
    for i,k in enumerate(AXES):
        slopes = []
        for x in bounds[k]:
            direction = [0.]*len(model["terms"])
            direction[i],direction[i+len(AXES)] = 1.,2*(2*x-1)
            mu,var = bayes.linear(model,direction)
            slopes.append(bayes.positive(mu,var**.5))
        b,c = model["coefficients"][i],model["coefficients"][i+len(AXES)]
        supported = slopes[0] >= .975 and slopes[1] <= .025 and c<0
        result[k] = {"observed_range":bounds[k],"p_slope_positive_at_ends":slopes,
                     "interior_map":.5-b/(4*c) if supported else None}
    return result


def _history(data,reader):
    # Preserve known pair judgments apart from model predictions. Never fit on
    # notes, answer positions, or this lookup during held-topic validation.
    known = {}
    for row in reader["rows"]:
        if row["choice"]=="pending":
            continue
        t = data["topics"][row["topic"]]
        left,right = (t["passages"][row[k]] for k in ("a","b"))
        known[digest([left,right])] = {"id":row["id"], "choice":row["choice"]}
    return known


def _step_sensitivity(data,reader,vectors,scale):
    """Omit one criterion across all variants of a topic and refit the linear model."""
    used = {r["topic"] for r in reader["rows"] if r["choice"] in RELATIVE}
    scope = [t for i,t in enumerate(data["topics"]) if i in used]
    specs = data["by_passage"]
    total = sum(len(specs[t["passages"][0]]["steps"]) for t in scope)
    if total>128:
        return {"status":"over_128_criteria","refits":0}
    variants = []
    for topic in scope:
        steps = specs[topic["passages"][0]]["steps"]
        if len(steps)<2:
            continue
        for i,item in enumerate(steps):
            perturbed = vectors.copy()
            for h in topic["passages"]:
                r = specs[h]
                perturbed[h] = vectors[h].copy()
                for k,evidence in zip(SPLIT[1:],("formula","verbal")):
                    n = sum(step[evidence] is not None for j,step in enumerate(r["steps"]) if j!=i)
                    perturbed[h][k] = 2*n/(len(steps)-1)-1
            fit = _relative(_pairs(data,reader,perturbed),AXES,scale)
            variants.append({"topic":topic["id"],"step":item["id"],
                             "map":{k:fit["summary"][k]["map"] for k in AXES}})
    ranges = {}
    for key in AXES:
        values = [v["map"][key] for v in variants]
        if values:
            ranges[key] = [min(values),max(values)]
    return {"status":"measured" if variants else "no_removable_steps",
            "refits":len(variants),"map_ranges":ranges,"omissions":variants}


def profile(data, reader, *, decisions=None, adoptions=None, scale=.75):
    bundle(data)
    if type(scale) not in (int,float) or not .1 <= scale <= 2:
        raise ValueError("Use a prior standard deviation in [0.1,2]")
    vectors = {h:_features(v) for h,v in data["by_passage"].items()}
    variants = dict(VARIANTS)
    if _probe_baseline(decisions,data,vectors):
        variants["probe_context"] = ("probe_fraction",*CONTEXT)
    rows = _pairs(data,reader,vectors)
    labels = _adoptions(data,adoptions,vectors)
    if not any(r[2] in RELATIVE for r in rows):
        raise ValueError("Need at least one relative reader observation")
    inputs = [x for _,_,y,a,b in rows if y in RELATIVE for x in (a,b)]
    bounds = {k:[(min(x[k] for x in inputs)+1)/2,(max(x[k] for x in inputs)+1)/2] for k in AXES}
    primary = _relative(rows,AXES,scale)
    curves = _relative(rows,variants["quadratic"],scale)
    support = _support(data,reader)
    refusal = _rejections(rows,scale)
    adopted = _binary("adoption",[(x,y) for _,x,y in labels],scale)
    fitted = {"axes":list(AXES),"relative":primary,"rejection":refusal,
              "adoption":adopted,"bounds":bounds,"support":support,
              "observed_pairs":_history(data,reader)}
    geometry = _geometry(rows)
    validation = _validate(rows,labels,variants,scale)
    sensitivity = []
    for sd in sorted({max(.1,scale/2),scale,min(2,2*scale)}):
        chosen = primary if sd==scale else _relative(rows,AXES,sd)
        sensitivity.append({"prior_sd":sd,"summary":chosen["summary"]})
    warnings = ["exploratory_post_pilot_rubric","shared_passages","conditional_on_step_annotations"]
    if support["step_counts"]["both"]==0:
        warnings.append("no_duplicate_formula_and_verbal_steps_in_relative_data")
    if any(not any(s["only_measured_difference"].get(k,0) for k in ("higher","lower"))
           for s in geometry["contrasts"].values()):
        warnings.append("some_axes_lack_isolated_contrasts")
    if not geometry["with_ties"]["full_rank"]:
        warnings.append("rank_deficient_linear_features")
    if any(f.get("rejection_mode")=="single_class_intercept_only" for f in validation["folds"]):
        warnings.append("rejection_missing_one_class_in_training_fold")
    if (validation["rejection"]["n"] and validation["rejection"]["log_loss"] >=
            validation["rejection_intercept_only"]["log_loss"]):
        warnings.append("rejection_did_not_beat_intercept")
    metrics = validation["relative"][PRIMARY]
    if metrics.get("tie_observed",0) and not metrics.get("tie_top_correct"):
        warnings.append("no_held_out_tie_top_predictions")
    if not any(y in ("A","B") for _,_,y,_,_ in rows):
        warnings.append("no_strict_directions_observed")
    if not adopted:
        warnings.append("no_individual_adoption_boundary")
    if validation["status"]!="complete":
        warnings.append("incomplete_topic_validation")
    return {
        "format":FORMAT, "status":"fitted","advisory_only":True,"gate_changed":False,"call_count":0,
        "method":"laplace_davidson_and_separate_logistic_rejection",
        "primary":PRIMARY, "fit":fitted,"fit_sha256":digest(fitted),
        "source":{"traits_sha256":digest(data),"forms":reader["forms"],
                  "effective_responses_sha256":digest(reader["rows"]),
                  "decisions_sha256":[digest(r) for r in decisions or []],
                  "adoptions_sha256":digest(adoptions) if adoptions is not None else None},
        "counts":reader["counts"],"strict_comparisons":reader["strict_comparisons"],
        "relative_observations":reader["relative_observations"],
        "rejected_passage_count":reader["rejected_passage_count"],
        "adoption_labels":len(labels),"adoption_status":"fitted" if adopted else
            "single_class" if labels else "no_explicit_labels",
        "geometry":geometry,"validation":validation,"warnings":warnings,
        "prior_sensitivity":sensitivity,"step_sensitivity":_step_sensitivity(data,reader,vectors,scale),
        "quadratic_diagnostic":{"summary":curves["summary"],"optima":_optima(curves,bounds)},
    }


def _load_fit(report):
    if (not isinstance(report,dict) or report.get("format")!=FORMAT
            or not isinstance(report.get("fit"),dict)
            or report.get("fit_sha256")!=digest(report["fit"])):
        raise ValueError("Expected an intact v0.4 reader profile")
    fitted = report["fit"]
    bounds = fitted.get("bounds")
    if (fitted.get("axes")!=list(AXES) or not isinstance(bounds,dict)
            or set(bounds)!=set(AXES) or "adoption" not in fitted
            or not isinstance(fitted.get("observed_pairs"),dict)):
        raise ValueError("Incompatible reader profile")
    for v in bounds.values():
        if (not isinstance(v,list) or len(v)!=2 or any(type(q) not in (int,float) for q in v)
                or not 0<=v[0]<=v[1]<=1):
            raise ValueError("Invalid profile range")
    for name in ("relative","rejection","adoption"):
        m = fitted.get(name)
        if m is None and name=="adoption":
            continue
        if not isinstance(m,dict) or m.get("family")!=name:
            raise ValueError("Invalid profile family")
        expected = [*AXES,bayes.INTERCEPTS[name][0]]
        if m.get("terms")!=expected and not (name=="rejection" and m.get("terms")==["intercept"]):
            raise ValueError("Invalid profile terms")
        n = len(m["terms"])
        c, w = m.get("covariance"), m.get("coefficients")
        if (not isinstance(c,list) or len(c)!=n or
                any(not isinstance(r,list) or len(r)!=n or
                    any(type(x) not in (int,float) or not -1e4<=x<=1e4 for x in r)
                    for r in [*c,w]) or any(c[i][i]<=0 for i in range(n))):
            raise ValueError("Invalid profile moments")
        factor = [[0.]*n for _ in c]
        for i in range(n):
            for j in range(i+1):
                value = c[i][j]-fsum(factor[i][k]*factor[j][k] for k in range(j))
                if c[i][j]!=c[j][i] or (i==j and value<=0):
                    raise ValueError("Profile covariance must be symmetric positive definite")
                factor[i][j] = value**.5 if i==j else value/factor[j][j]
    return fitted


def predict(report,left,right):
    model = _load_fit(report)
    a,b = _features(left),_features(right)
    if (left["rubric"]!=right["rubric"]
            or [r["id"] for r in left["steps"]] != [r["id"] for r in right["steps"]]):
        raise ValueError("Compare the same mathematical task and the same required steps")
    if left["passage_sha256"]==right["passage_sha256"]:
        raise ValueError("Choose two distinct passages")
    delta = _diff(a,b,AXES)
    pair = bayes.relative(model["relative"],delta)
    neither = _refusal(model["rejection"],a,b)
    terms = model["relative"]["coefficients"]
    adoption = model["adoption"]
    outside = [k for k,(lo,hi) in model["bounds"].items()
               if any(x[k]<2*lo-1-1e-10 or x[k]>2*hi-1+1e-10 for x in (a,b))]
    hashes = [left["passage_sha256"],right["passage_sha256"]]
    known = model["observed_pairs"]
    actual = known.get(digest(hashes))
    if actual is None and digest(hashes[::-1]) in known:
        reverse = known[digest(hashes[::-1])]
        if not isinstance(reverse,dict) or not isinstance(reverse.get("choice"),str):
            raise ValueError("Invalid saved reader choice")
        y = reverse["choice"]
        actual = {**reverse, "choice":{"A":"B","B":"A"}.get(y,y)}
    if actual is not None and (not isinstance(actual,dict) or actual.get("choice") not in (*ANSWERS,"unclear")
                               or not isinstance(actual.get("id"),str)):
        raise ValueError("Invalid saved reader choice")
    warnings = report.get("warnings",[])
    if not isinstance(warnings,list) or not all(isinstance(w,str) for w in warnings):
        raise ValueError("Invalid profile warnings")
    if "no_duplicate_formula_and_verbal_steps_in_relative_data" in warnings and (
            left["counts"]["both"] or right["counts"]["both"]):
        warnings = [*warnings,"unobserved_restatement_pattern"]
    return {
        "format":"math-reader-prediction-v1","status":"predicted",
        "profile_sha256":digest(report),"call_count":0,"gate_changed":False,"advisory_only":True,
        "passage_sha256":hashes,"observed_pair":actual,
        "step_evidence":{"A":evidence_groups(left),"B":evidence_groups(right)},
        "relative":pair,"joint_rejection":neither,
        "conditional_on_decision":_joint(pair["probabilities"],neither["probability"]),
        "individual_adoption":{key:bayes.binary(adoption,[x[k] for k in AXES])
                               for key,x in (("A",a),("B",b))} if adoption else None,
        "utility_contributions":{k:d*w for k,d,w in zip(AXES,delta,terms)},
        "outside_training_ranges":outside,"abstention_probability":None,
        "warnings":warnings,
    }
