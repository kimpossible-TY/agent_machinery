"""Rebuild a reader's pair survey and score frozen prospective batches before any refit."""
from __future__ import annotations

from collections import Counter
import csv
import io
from math import sqrt, fsum

from . import discrimination as de
from . import event_scores
from .feedback import CHOICES, _rows
from .files import decode, digest, read
from .preference import _load_fit
from .writing import AXES, bundle, fraction, label, sha, validate_record

PLAN = "math-reader-batch-v1"
META = {"advisory_only":True,"gate_changed":False,"call_count":0}


def _moments(model,kind,terms,intercept_only):
    if not isinstance(model,dict) or model.get("family")!=kind:
        raise ValueError("Expected reader event model")
    last = "log_tie_weight" if kind=="relative" else "intercept"
    if model.get("terms")!=[*terms,last] and not (intercept_only and model.get("terms")==[last]):
        raise ValueError("Unexpected event feature order")
    n = len(model["terms"])
    cov,b = model.get("covariance"),model.get("coefficients")
    if (not isinstance(cov,list) or len(cov)!=n or
            any(not isinstance(row,list) or len(row)!=n or
                any(type(x) not in (int,float) or not -1e4<=x<=1e4 for x in row)
                for row in [*cov,b])):
        raise ValueError("Invalid event model parameters")
    lower = [[0.]*n for _ in cov]
    for i in range(n):
        for j in range(i+1):
            x = cov[i][j]-fsum(lower[i][k]*lower[j][k] for k in range(j))
            if cov[i][j]!=cov[j][i] or (i==j and x<=0):
                raise ValueError("Invalid event covariance")
            lower[i][j] = sqrt(x) if i==j else x/lower[j][j]


def load_fit(profile):
    if (not isinstance(profile,dict) or profile.get("format")!=de.FORMAT
            or not isinstance(profile.get("fit"),dict) or profile.get("fit_sha256")!=digest(profile["fit"])
            or not isinstance(profile.get("warnings"),list)
            or any(not isinstance(value,str) for value in profile["warnings"])):
        raise ValueError("Use an intact event profile")
    fit = profile["fit"]
    m = fit.get("models")
    if (not isinstance(m,dict) or not fraction(m.get("bandwidth")) or m["bandwidth"]<=0
            or not fraction(m.get("individual_weight")) or "individual" not in m
            or not isinstance(fit.get("history"),dict) or not isinstance(fit.get("selections"),list)
            or not isinstance(fit.get("individual_hashes"),list) or not isinstance(fit.get("individual_rubrics"),list)
            or not all(sha(h) for h in fit["individual_hashes"])
            or not all(label(r) for r in fit["individual_rubrics"])
            or not isinstance(fit.get("tasks"),dict)):
        raise ValueError("Incomplete event profile")
    _moments(m.get("direction"),"relative",AXES,False)
    _moments(m.get("old_rejection"),"rejection",AXES,True)
    _moments(m.get("rejection"),"rejection",de.COMMON,True)
    _moments(m.get("tie"),"indifference",de.GAPS,True)
    for gate in (m["rejection"],m["tie"]):
        if (type(gate.get("n")) is not int or type(gate.get("positives")) is not int
                or not 0<=gate["positives"]<=gate["n"] or not gate["n"]):
            raise ValueError("Invalid event counts")
        single = gate["positives"] in (0,gate["n"])
        if (single!=(gate["terms"]==["intercept"]) or
                gate.get("mode")!=("single_class_intercept_only" if single else "feature_model")):
            raise ValueError("Inconsistent event fit")
    if m["individual"] is not None:
        _moments(m["individual"],"adoption",AXES,False)
        n = m["individual"].get("n")
        if type(n) is not int or not 2<=n<=len(fit["individual_hashes"]) or m["individual_weight"]!=n/(n+6):
            raise ValueError("Invalid individual calibration")
    elif m["individual_weight"]!=0:
        raise ValueError("Missing individual calibration")
    if any(not isinstance(s,dict) or not label(s.get("id")) or not label(s.get("topic"))
           or not sha(s.get("a")) or not sha(s.get("b")) or s["a"]==s["b"] or s["topic"] not in fit["tasks"]
           or not isinstance(s.get("choice"),str) or s["choice"] not in CHOICES
           for s in fit["selections"]):
        raise ValueError("Malformed reader history")
    expected = {digest([s["a"],s["b"]]):{"id":s["id"],"choice":s["choice"]} for s in fit["selections"]}
    if (fit["history"]!=expected or len(expected)!=len(fit["selections"])
            or len({s["id"] for s in fit["selections"]})!=len(expected)):
        raise ValueError("Inconsistent reader history")
    for topic,entry in fit["tasks"].items():
        if (not label(topic) or not isinstance(entry, list) or len(entry)<2 or not all(map(label,entry))):
            raise ValueError("Malformed task metadata")
    retired = fit.get("retired",[])
    if (not isinstance(retired,list) or any(not isinstance(s,dict) or not label(s.get("id"))
            or not label(s.get("topic")) or not sha(s.get("a")) or not sha(s.get("b"))
            or s["a"]==s["b"] or "choice" in s for s in retired)):
        raise ValueError("Invalid retired items")
    if len({q["id"] for q in fit["selections"]+retired})!=len(expected)+len(retired):
        raise ValueError("Repeated retired question")
    return fit


def bind_task(tasks,topic,record):
    signature = [record["rubric"],*[step["id"] for step in record["steps"]]]
    if (tasks.setdefault(topic,signature)!=signature or
            any(t!=topic and sig[0]==signature[0] for t,sig in tasks.items())):
        raise ValueError("Keep one derivation rubric and its steps in exactly one topic")


def history_from_previous(previous,data):
    old = _load_fit(previous)
    if not isinstance(previous.get("source"),dict) or previous["source"].get("traits_sha256")!=digest(data):
        raise ValueError("Use exactly the original v0.4 measurement bundle")
    bundle(data)
    selections = {}
    for t in data["topics"]:
        for a in t["passages"]:
            for b in t["passages"]:
                if a==b:
                    continue
                k = digest([a,b])
                if k in old["observed_pairs"]:
                    observed = old["observed_pairs"][k]
                    if (not isinstance(observed,dict) or not label(observed.get("id"))
                            or not isinstance(observed.get("choice"),str) or observed["choice"] not in CHOICES
                            or digest([b,a]) in selections):
                        raise ValueError("Bad or repeated reader choice")
                    selections[k] = {"topic":t["id"],"a":a,"b":b,
                                     "id":observed["id"],"choice":observed["choice"]}
    if selections.keys()!=old["observed_pairs"].keys():
        raise ValueError("Cannot recover every observed pair")
    result = [selections[k] for k in old["observed_pairs"]]
    if len({r["id"] for r in result})!=len(result):
        raise ValueError("Nonunique reader id")
    return result


def individuals(files,records,*,project=de.endpoint):
    if not files:
        return [],{},[]
    spec = decode(read(files[0]))
    raw = read(files[1])
    if not isinstance(spec,list) or not spec:
        raise ValueError("Need annotated individual passages")
    keys,seen = {},set()
    excluded = {v["rubric"] for v in records.values()}
    for item in spec:
        if not isinstance(item,dict) or not label(item.get("id")) or item["id"] in keys:
            raise ValueError("Invalid individual item id")
        entry = item.get("writing")
        validate_record(entry)
        k = entry["passage_sha256"]
        if k in seen or k in records or entry["rubric"] in excluded:
            raise ValueError("Keep individual anchors separate from paired tasks")
        keys[item["id"]] = entry
        seen.add(k)
    try:
        rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"),newline=""),strict=True))
    except csv.Error as exc:
        raise ValueError("Malformed individual answers") from exc
    if not rows or rows[0]!=["id","choice"] or any(len(row)!=2 for row in rows[1:]):
        raise ValueError("Individual CSV header is id,choice")
    aliases = {"yes":"yes","no":"no","unclear":"unclear","채택":"yes",
               "제외":"no","판단 보류":"unclear","":"pending"}
    found,counts,obs = set(),Counter(),[]
    for uid,choice in rows[1:]:
        choice = aliases.get(choice.strip())
        if uid not in keys or uid in found or not choice:
            raise ValueError("Individual choice must be yes, no, unclear or blank with a unique id")
        found.add(uid)
        counts[choice]+=1
        if choice in ("yes","no"):
            obs.append((project(keys[uid]),int(choice=="yes")))
    if found!=keys.keys():
        raise ValueError("Incomplete individual key")
    return obs,{"key_sha256":digest(spec),"csv_sha256":digest(raw),"counts":dict(counts),
                "rubrics":sorted({e["rubric"] for e in keys.values()})},sorted(seen)


def fit_profile(selections,records,scale,anchors,source):
    distinct = {k:de.endpoint(r) for k,r in records.items()}
    tasks = {}
    for q in selections:
        for side in ("a","b"):
            bind_task(tasks,q["topic"],records[q[side]])
    rows = [(q["topic"],q["id"],q["choice"],distinct[q["a"]],distinct[q["b"]])
            for q in selections if q["choice"] in de.OUTCOMES]
    obs,meta,hashes = anchors
    individual = de.absolute(obs,scale)
    models = de.fit(rows,scale,individual)
    validation = event_scores.validate(rows,scale,individual)
    history = {digest([q["a"],q["b"]]):{"id":q["id"],"choice":q["choice"]} for q in selections}
    fit = {"models":models,"history":history,"selections":selections,"tasks":tasks,
           "individual_hashes":hashes,"individual_rubrics":meta.get("rubrics",[])}
    warnings = ["exploratory_design_after_pilot","conditional_on_decision",
                "individual_exclusion_is_a_proxy_for_joint_rejection"]
    if not individual:
        warnings.append("no_two_class_individual_calibration")
    for key in ("rejection","tie"):
        if any(f.get(key+"_mode")=="single_class_intercept_only" for f in validation["folds"]):
            warnings.append(key+"_single_class_in_a_training_fold")
    if validation["status"]!="complete":
        warnings.append("incomplete_validation")
    return {"format":de.FORMAT,"status":"fitted",**META,"source":source,"individual":meta,
            "fit":fit,"fit_sha256":digest(fit),"validation":validation,"warnings":warnings,
            "counts":dict(Counter(x["choice"] for x in selections)),"n_scored":len(rows)}


def check_plan(doc):
    if (not isinstance(doc,dict) or doc.get("format")!=PLAN or not sha(doc.get("profile_sha256"))
            or not sha(doc.get("pool_sha256")) or not isinstance(doc.get("selected"),list)
            or not isinstance(doc.get("records"),dict)
            or doc.get("plan_sha256")!=digest({k:v for k,v in doc.items() if k!="plan_sha256"})):
        raise ValueError("Changed or invalid prospective plan")
    if (type(doc.get("selected_count")) is not int or type(doc.get("requested")) is not int
            or not 0<=doc["selected_count"]<=doc["requested"]<=100
            or doc["selected_count"]!=len(doc["selected"])):
        raise ValueError("Wrong number of comparisons")
    controls = doc.get("control_slots")
    if (not isinstance(controls,list) or any(type(i) is not int or not 1<=i<=doc["requested"] for i in controls)
            or len(set(controls))!=len(controls) or not label(doc.get("prefix"))):
        raise ValueError("Invalid control allocation")
    keys,seen,tasks = set(),set(),{}
    for i,q in enumerate(doc["selected"],1):
        if (not isinstance(q,dict) or not label(q.get("id")) or q["id"] in keys or not label(q.get("topic"))
                or q["id"]!=f'{doc["prefix"]}{i:02}'
                or not sha(q.get("a")) or not sha(q.get("b")) or q["a"]==q["b"]
                or not isinstance(q.get("models"),dict) or set(q["models"])!=set(de.MODELS)
                or q.get("arm")!=("random" if i in controls else "targeted") or "target" not in q
                or (q["target"] is not None if q["arm"]=="random" else q["target"] not in ("tie","reject_both"))
                or q.get("orientation_probability")!=.5
                or type(q.get("cost")) not in (float,int) or not 0<q["cost"]<=7200.
                or not fraction(q.get("selection_probability")) or not q["selection_probability"]):
            raise ValueError("Invalid prospective comparison")
        keys.add(q["id"])
        for k in (q["a"],q["b"]):
            if k in seen or k not in doc["records"]:
                raise ValueError("Repeated or missing prospective passage")
            seen.add(k)
            rec = doc["records"][k]
            validate_record(rec)
            bind_task(tasks,q["topic"],rec)
            if rec["passage_sha256"]!=k:
                raise ValueError("Mismatched prospective text")
        for probs in q["models"].values():
            event_scores.validate_probs(probs)
    if seen!=doc["records"].keys():
        raise ValueError("Unexpected prospective evidence")
    spent = fsum(q["cost"] for q in doc["selected"])
    if (type(doc.get("spent")) not in (int,float) or not abs(doc["spent"]-spent)<1e-8
            or doc.get("cost_unit") not in ("pair","seconds")):
        raise ValueError("Invalid recorded query cost")
    if doc["cost_unit"]=="seconds":
        if (type(doc.get("budget_seconds")) not in (int,float) or not spent<=doc["budget_seconds"]+1e-8
                or not sha(doc.get("costs_sha256"))):
            raise ValueError("Inconsistent time budget")
    elif any(q["cost"]!=1 for q in doc["selected"]):
        raise ValueError("Expected a unit cost per pair")
    return keys


def assess(plan,raw):
    keys = check_plan(plan)
    answers = _rows(raw)
    if answers.keys()!=keys:
        raise ValueError("Match each id in the prospective plan exactly once")
    scores,observed = [],[]
    for r in plan["selected"]:
        y,secs = answers[r["id"]]
        observed.append({"id":r["id"],"choice":y,"seconds":secs})
        if y in de.OUTCOMES:
            scores.append({"id":r["id"],"models":r["models"],"choice":y,"arm":r["arm"]})
    times = [q["seconds"] for q in observed if q["seconds"] is not None and q["choice"]!="pending"]
    try:
        total = fsum(times) if times else None
    except OverflowError as exc:
        raise ValueError("Total reading time out of range") from exc
    duration = {"recorded":len(times),"complete":bool(observed) and len(times)==len(observed),
                "recorded_seconds":total}
    return {"format":"math-reader-assessment-v1","status":"assessed",**META,
            "plan_sha256":plan["plan_sha256"],"answers_sha256":digest(raw),
            "duration":duration,
            "counts":dict(Counter(x["choice"] for x in observed)),"observed":observed,
            "n_scored":len(scores),"scores":event_scores.compare(scores),
            "by_arm":{arm:event_scores.compare([r for r in scores if r["arm"]==arm])
                      for arm in sorted({q["arm"] for q in plan["selected"]})}}


def closed_prefix(assessment,last_id=None):
    """Retire unanswered suffixes only at an explicitly named, contiguous stop."""
    items = assessment["observed"]
    n = len(items)-assessment["counts"].get("pending",0)
    if n==len(items) and last_id is None:
        return n
    if (not 0<n<len(items) or items[n-1]["id"]!=last_id or
            any((r["choice"]=="pending")!=(i>=n) for i,r in enumerate(items))):
        raise ValueError("Complete this batch or name its final answered ID with --close-after")
    return n


def refine(previous,data,anchor_paths=None,rounds=(),individual_after=0,close_after=()):
    base = history_from_previous(previous,data)
    scale = previous["fit"]["relative"].get("prior_sd")
    if type(scale) not in (int,float) or not .1<=scale<=2:
        raise ValueError("Invalid prior scale")
    records = data["by_passage"].copy()
    if (type(individual_after) is not int or not 0<=individual_after<=len(rounds)
            or individual_after and not anchor_paths):
        raise ValueError("Specify when individual calibration first became available")
    anchors = individuals(None if individual_after else anchor_paths,records)
    source = {"profile_sha256":digest(previous),"traits_sha256":digest(data),"rounds":[]}
    current = fit_profile(base,records,scale,anchors,source)
    stops,retired = set(close_after),[]
    if len(stops)!=len(close_after) or not all(label(item) for item in stops):
        raise ValueError("Use unique closure IDs")
    for number,(plan_file,csv_file) in enumerate(rounds,1):
        plan = decode(read(plan_file))
        assessment = assess(plan,read(csv_file))
        if not plan["selected"] or plan["profile_sha256"]!=digest(current):
            raise ValueError("Supply the original profile and frozen rounds in order")
        last = next((q["id"] for q in plan["selected"] if q["id"] in stops),None)
        answered = closed_prefix(assessment,last)
        ids = {q["id"] for q in base+retired}
        seen = {q[k] for q in base+retired for k in ("a","b")}
        if (seen.intersection(plan["records"]) or any(q["id"] in ids for q in plan["selected"])
                or set(current["fit"]["individual_hashes"]).intersection(plan["records"])
                or any(r["rubric"] in current["fit"]["individual_rubrics"] for r in plan["records"].values())):
            raise ValueError("Repeated endpoint, question id, or individual task")
        for q,answer in zip(plan["selected"],assessment["observed"],strict=True):
            a,b = (de.endpoint(plan["records"][q[k]]) for k in ("a","b"))
            predicted = de.forecast(current["fit"]["models"],a,b)["models"]
            if any(abs(predicted[m][k]-q["models"][m][k])>1e-12 for m in de.MODELS for k in de.OUTCOMES):
                raise ValueError("Frozen predictions do not match the preceding fit")
            item = {k:q[k] for k in ("topic","id","a","b")}
            if answer["choice"]=="pending":
                retired.append(item)
            else:
                base.append({**item,"choice":answer["choice"]})
        records.update(plan["records"])
        if number==individual_after:
            anchors = individuals(anchor_paths,records)
        summary = {k:assessment[k] for k in ("plan_sha256","answers_sha256","counts","scores")}
        if last:
            stops.remove(last)
            summary.update(closed_after=last,n_answered=answered,n_retired=len(plan["selected"])-answered)
        source["rounds"].append(summary)
        current = fit_profile(base,records,scale,anchors,source)
        if retired:
            current["fit"]["retired"] = retired.copy()
            current["fit_sha256"] = digest(current["fit"])
            current["warnings"].append("reader_stopped_early")
    if stops:
        raise ValueError("Unknown or repeated batch closure ID")
    return current
