"""Retrospective structural alternatives. One reader, independent adoption labels only."""
from __future__ import annotations

from math import isclose, hypot

from . import bayes, discrimination as de, event_scores, events
from .files import digest
from .numeric import spectrum, dot
from .preference import _diff, _relative
from .._reader_preferences import POLICY
from .structure import FORMAT as GRAPH, RULE, SIGNALS, signals_from_evidence
from .writing import AXES, fraction

MODELS = ("v04", "pair_only", "v05", "same_defect", "passage_first", "v06")
ADOPTION = (*AXES, "peak_burden")
TIE = (*de.GAPS, "structural_difference")
REJECTION = ("same_defect", "passage_first")
DESIGN = (*AXES,*SIGNALS)


def support(rows):
    """Find unidentifiable directions before interpreting a regularized estimate."""
    diffs = [_diff(a,b,DESIGN) for _,_,y,a,b in rows if y!="reject_both"]
    analysis = spectrum(diffs,DESIGN,include_null_space=True)
    return {**analysis,"terms":list(DESIGN),
            "changed":{k:sum(bool(x[i]) for x in diffs) for i,k in enumerate(DESIGN)},
            "changed_alone":{k:sum(bool(x[i]) and sum(map(bool,x))==1 for x in diffs)
                             for i,k in enumerate(DESIGN)}}


def diagnose(design,a,b,p):
    """A contrast is estimable only if it is orthogonal to every null direction."""
    vector = _diff(a,b,DESIGN)
    residual = hypot(*(dot(vector,axis) for axis in design["null_space"]))
    outside = residual > 1e-9*max(1.,hypot(*vector))
    left = [k for k in SIGNALS if a[k]<b[k]]
    right = [k for k in SIGNALS if a[k]>b[k]]
    fewer = "A" if left and not right else "B" if right and not left else None
    opposite = (fewer=="A" and p<.5-1e-12) or (fewer=="B" and p>.5+1e-12)
    return {"rank":design["rank"], "columns":design["columns"], "rows":design["rows"],
            "outside_direction_span":outside,"null_projection_norm":residual,
            "side_with_no_larger_cues":fewer,"direction_opposes_cues":opposite,
            "isolated_changes":{k:design["changed_alone"][k] for k in (*left,*right)}}


def point(entry):
    if not isinstance(entry,dict):
        raise ValueError("Supply a structured measurement")
    record, graph = entry.get("writing"),entry.get("structure")
    x = de.endpoint(record)
    if (not isinstance(graph,dict) or graph.get("format") != GRAPH or graph.get("policy")!=POLICY
            or graph.get("graph_sha256") != digest({k:v for k,v in graph.items() if k!="graph_sha256"})
            or graph.get("writing_sha256") != digest(record)
            or any(graph.get(k)!=record[k] for k in ("passage_sha256","source_sha256","lines"))
            or not isinstance(graph.get("signals"),dict) or set(graph["signals"])!=set(SIGNALS)
            or any(not fraction(z) for z in graph["signals"].values())
            or not isinstance(graph.get("support"),dict) or set(graph["support"])!=set(SIGNALS)
            or not isinstance(graph.get("coverage"),dict)
            or any(not isinstance(graph.get(key),list) or not all(isinstance(v,dict) for v in graph[key])
                   for key in ("nodes","edges","references","prerequisites","findings","steps"))
            or len(graph["nodes"])>12000):
        raise ValueError("Supply an intact graph bound to the same writing measurement")
    n = record["counts"]["required"]
    def index(i):
        return type(i) is int and 0<=i<len(graph["nodes"])
    if (len(graph["steps"])!=n or graph["coverage"].get("rubric_steps")!=n
            or any(not index(e.get("from")) or not index(e.get("to"))
                   for e in graph["edges"])
            or any(not index(p.get("required")) or not index(p.get("consumer"))
                   or p.get("status") not in ("earlier","later","together","unobserved_consumer","unexpressed")
                   for p in graph["prerequisites"])
            or any(not index(r.get("mention")) or (r.get("object") is not None and not index(r["object"]))
                   for r in graph["references"])):
        raise ValueError("Check step coverage and structural endpoints")
    recorded = {k:set() for k in SIGNALS}
    for item in graph["findings"]:
        key = item.get("signal")
        if key not in SIGNALS or item.get("rule")!=RULE[key] or not index(item.get("node")):
            raise ValueError("Invalid finding in passage structure")
        recorded[key].add(item["node"])
    for name in SIGNALS:
        refs = graph["support"][name]
        if (not isinstance(refs,list) or not all(map(index,refs)) or set(refs)!=recorded[name]
                or bool(refs) != bool(graph["signals"][name])
                or (name in SIGNALS[:3] and len(set(refs))/n != graph["signals"][name])):
            raise ValueError("Mismatched structural evidence")
    recomputed = signals_from_evidence(record,graph["support"],graph["references"],graph["prerequisites"])
    if (graph["signals"] != recomputed
            or graph["signals"]["verbal_only"] != record["counts"]["verbal_only"]/n):
        raise ValueError("Structural signals conflict with rubric coverage")
    x.update(graph["signals"])
    x["peak_burden"] = max(x[k] for k in SIGNALS)
    x["passage"] = record["passage_sha256"]
    x["graph"] = graph["graph_sha256"]
    return x


def contrast(a,b):
    """Segment order and A/B orientation are different things."""
    shared = {k:min(a[k],b[k]) for k in SIGNALS}
    peaks = {side:max(x[k] for k in SIGNALS) for side,x in (("A",a),("B",b))}
    return {"shared_by_signal":shared, "same_defect":max(shared.values()), "peaks":peaks,
            "passage_first":min(peaks.values()),
            "structural_difference":max(abs(a[k]-b[k]) for k in SIGNALS)}


def _features(a,b,model):
    gaps,shared = de.contrasts(a,b,model["bandwidth"])
    c = contrast(a,b)
    return {"tie":[*gaps,c["structural_difference"]],
            **{k:[*shared,2*c[k]-1] for k in REJECTION}}


def _individual(x):
    return [x[k] for k in ADOPTION]


def fit(rows, scale, observations):
    """Hold priors and individual calibration fixed between the two aggregation rules."""
    base = de.fit(rows,scale,de.absolute(observations,scale))
    params = {name:[] for name in (*REJECTION,"tie")}
    names = []
    for _,_,y,a,b in rows:
        features = _features(a,b,base)
        for k in REJECTION:
            params[k].append((features[k],int(y=="reject_both")))
        if y!="reject_both":
            params["tie"].append((features["tie"],int(y=="tie")))
    # No slope or prior variance on a direction contrast never seen in this training split.
    for k in SIGNALS:
        if any(y!="reject_both" and a[k]!=b[k] for _,_,y,a,b in rows):
            names.append(k)
    adoption = (bayes.fit("adoption",ADOPTION,[(_individual(x),y) for x,y in observations],scale)
                if base["individual"] is not None else None)
    return {"base":base, "individual":adoption,
            "direction":_relative(rows,(*AXES,*names),scale),
            "tie":de._event("indifference",TIE,params["tie"],scale),
            **{k:de._event("rejection",(*de.COMMON,k),params[k],scale) for k in REJECTION}}


def _component(model,values):
    args = de._arguments(model,values)
    return {**bayes.binary(model,args), "logit_contributions":de.contributions(model,args)}


def forecast(model,a,b):
    baseline = de.forecast(model["base"],a,b)
    predictions = baseline["models"].copy()
    old = baseline["conditional"]
    features = _features(a,b,model["base"])
    components = {k:_component(model[k],features[k]) for k in (*REJECTION,"tie")}
    d = model["direction"]
    delta = _diff(a,b,d["terms"][:-1])
    p = bayes.relative(d,delta)["probabilities"]
    if p["A"]+p["B"] <= 0:
        raise ValueError("Invalid direction fit")
    direction = p["A"]/(p["A"]+p["B"])
    w = model["base"]["individual_weight"]
    adoption = model["individual"]
    solo = joint = None
    if adoption:
        solo = {name:_component(adoption,_individual(x)) for name,x in (("A",a),("B",b))}
        joint = de.joint_exclusion(adoption,_individual(a),_individual(b))
    for key in REJECTION:
        pair = components[key]["probability"]
        q = pair + w*(joint-pair) if joint is not None else pair
        components[key]["mixed_rejection"] = q
        predictions[key] = de.compose(old["A_given_direction"],old["tie_given_relative"],q)
    rejection = components["passage_first"]["mixed_rejection"]
    tie = components["tie"]["probability"]
    predictions["v06"] = de.compose(direction,tie,rejection)
    for probs in predictions.values():
        event_scores.validate_probs(probs)
    return {"models":predictions, "contrast":contrast(a,b),
            "individual_adoption":solo, "individual_weight":w, "joint_exclusion":joint,
            "conditional":{"A_given_direction":direction,"tie_given_relative":tie,"rejection":rejection},
            "components":components,
            "direction_contributions":{key:x*b for key,x,b in
                                       zip(d["terms"][:-1],delta,d["coefficients"][:-1],strict=True)}}


def compare(trials):
    return {name:event_scores.metrics([(t["choice"],t["models"][name]) for t in trials])
            for name in MODELS}


def evaluate(train,test,scale,individual):
    """The scored choices enter only after forecast(). Qualifiers never enter features."""
    model = fit(train,scale,individual)
    result = []
    for topic,uid,y,a,b in test:
        p = forecast(model,a,b)
        swap = forecast(model,b,a)
        for key in MODELS:
            if any(not isclose(value,swap["models"][key][{"A":"B","B":"A"}.get(k,k)],
                               abs_tol=1e-11,rel_tol=0.)
                   for k,value in p["models"][key].items()):
                raise ValueError("Order changed a structural forecast")
        result.append({"id":uid,"topic":topic,"choice":y,"models":p["models"],
                       "contrast":p["contrast"],"individual_adoption":p["individual_adoption"],
                       "passage_sha256":[a["passage"],b["passage"]]})
    return result


def validate(rows, scale, individual):
    folds, scored = [],[]
    for topic in sorted({t for t,*_ in rows}):
        train = [r for r in rows if r[0]!=topic]
        test = [r for r in rows if r[0]==topic]
        split = {"held_out":topic,"training_topics":sorted({t for t,*_ in train}),
                 "n_train":len(train),"n_test":len(test)}
        folds.append(split)
        if not any(r[2]!="reject_both" for r in train):
            split["status"] = "insufficient_training"
            continue
        records = evaluate(train,test,scale,individual)
        split.update(status="scored",records=records,scores=compare(records))
        scored.extend(records)
    return {"method":"leave_one_topic_out","retrospective":True,
            "status":"complete" if len(scored)==len(rows) else "incomplete",
            "anchors_fixed":bool(individual),"folds":folds,"scores":compare(scored)}


def check_models(models):
    if not isinstance(models,dict) or not isinstance(models.get("base"),dict):
        raise ValueError("Expected structural models")
    names = models.get("direction",{})
    if not isinstance(names,dict) or not isinstance(names.get("terms"),list):
        raise ValueError("Expected structural direction model")
    terms = [k for k in SIGNALS if k in names["terms"]]
    events._moments(names,"relative",(*AXES,*terms),False)
    events._moments(models.get("tie"),"indifference",TIE,True)
    for name in REJECTION:
        events._moments(models.get(name),"rejection",(*de.COMMON,name),True)
    if "individual" not in models or (models["individual"] is None)!=(models["base"]["individual"] is None):
        raise ValueError("Incorrect individual calibration")
    if models["individual"] is not None:
        events._moments(models["individual"],"adoption",ADOPTION,False)
        if models["individual"].get("n") != models["base"]["individual"]["n"]:
            raise ValueError("Anchor count changed")
