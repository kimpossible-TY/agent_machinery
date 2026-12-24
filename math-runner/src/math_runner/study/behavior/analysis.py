"""Pre-specified descriptive contrasts, exact blocked reference distributions and burden."""
from __future__ import annotations

from collections import Counter, defaultdict
from itertools import permutations, product
from math import comb, exp, log
from statistics import mean, median

from ..files import digest
from ..search.metrics import distribution
from .design import CUES, FORMS, PHASES, STATUS
from .observations import decode_session

FORMAT="math-reading-assessment-v1"


def _stratum(r):
    return (r["pointer"],*r["environment"].values())


def _performance(rows):
    active=[r for r in rows if r.get("correct") is not None]
    timed=[r for r in active if r["time_eligible"]]
    valid=[r for r in timed if r["correct"]]
    return {"exposed":len(rows),"answered":len(active),"deferred":sum(bool(r.get("deferred")) for r in rows),
            "correct":sum(r["correct"] for r in active),"errors":sum(not r["correct"] for r in active),
            "accuracy":mean(int(r["correct"]) for r in active) if active else None,
            "timed_correct":len(valid),"response_ms":distribution(r["ms"] for r in timed),
            "correct_ms":distribution(r["ms"] for r in valid),
            "correct_first_ms":distribution(r["first_ms"] for r in valid),
            "omitted":sum(len(r.get("omitted",())) for r in active),
            "extra":sum(len(r.get("extra",())) for r in active),
            "repeated_selections":sum(r["repeated_selections"] for r in active),
            "baseline_difference_ms":distribution(r.get("above_baseline_ms") for r in valid)}


def _group(rows):
    groups=defaultdict(list)
    for r in rows:
        groups[_stratum(r)].append(r)
    return groups


def _directions(strict):
    """Directional hypotheses for the same strict choices. Equal length gives no prediction."""
    def tally(predict):
        calls=[(r["selected_relation"], predict(r["relation_length_delta"])) for r in strict]
        scored=[a==b for a,b in calls if b is not None]
        return {"matches":sum(scored),"compared":len(scored),"no_direction":len(calls)-len(scored)}

    return {"goal":tally(lambda _: True),
            "longer":tally(lambda d: d>0 if d else None),
            "shorter":tally(lambda d: d<0 if d else None),
            "goal_when_longer":tally(lambda d: True if d>0 else None),
            "goal_when_equal":tally(lambda d: True if d==0 else None),
            "goal_when_shorter":tally(lambda d: True if d<0 else None)}


def _preferences(rows):
    answers=[r for r in rows if "choice" in r]
    strict=[r for r in answers if not r["qualified"] and r["selected_relation"] is not None]
    weak=[r for r in answers if r["qualified"]]
    n=len(strict)
    wins=sum(r["selected_relation"] for r in strict)
    # Illustrative independent, exchangeable Bernoulli comparison given a strict direction.
    conditional=None if not n else {
        "prior":"Beta(1,1)","wins":wins,"n":n,"posterior_mean":(wins+1)/(n+2),
        "probability_above_half":sum(comb(n+1,i) for i in range(wins+1))/2**(n+1)}
    return {"exposed":len(rows),"answered":len(answers),
            "ordinary":dict(Counter(r["choice"] for r in answers if not r["qualified"])),
            "qualified":dict(Counter(r["choice"] for r in weak)),
            "qualified_relation":sum(r["selected_relation"] for r in weak),
            "strict":n,"chosen_relation":wins,"conditional_on_strict":conditional,
            "direction_checks":_directions(strict),
            "eligible_ms":distribution(r["ms"] for r in answers if r["time_eligible"])}


def _contrast(rows,phase,left,right):
    """One assignment per arm per block. No imputation for missing or contaminated responses."""
    arms=CUES if phase=="search" else FORMS
    blocks=("product","move") if phase=="search" else ("transfer","reason")
    groups={b:{r["arm"]:r for r in rows if r["block"]==b} for b in blocks}
    result={"phase":phase,"first":left,"second":right}
    for measure in ("accuracy","log_response_ms","log_correct_ms"):
        differences={}
        candidates=[]
        for b,group in groups.items():
            def value(arm):
                r=group.get(arm)
                if not r or r.get("correct") is None:
                    return None
                if measure=="accuracy":
                    return float(r["correct"])
                if r["time_eligible"] and (measure=="log_response_ms" or r["correct"]):
                    return log(r["ms"])
                return None

            x,y=value(left),value(right)
            if x is None or y is None or (measure!="accuracy" and
                                          _stratum(group[left])!=_stratum(group[right])):
                continue
            differences[b]=x-y
            values=[value(k) for k in arms]
            if None not in values and (measure=="accuracy" or len(_group(group.values()))==1):
                candidates.append(values)
        delta=mean(differences.values()) if differences else None
        reference=None
        # Re-randomize all slots under a sharp null only for complete blocks, never conditioned on success.
        if len(candidates)==len(blocks) and measure!="log_correct_ms":
            ref=[mean(vals[0]-vals[1] for vals in assignment)
                 for assignment in product(*(permutations(g) for g in candidates))]
            reference={"assignments":len(ref),
                       "two_sided":sum(abs(d)>=abs(delta)-1.e-12 for d in ref)/len(ref)}
        result[measure]={"blocks":differences,"difference":delta,"reference":reference}
        if measure!="accuracy":
            result[measure]["time_ratio"]=exp(delta) if delta is not None else None
    return result


def score(plan,session):
    rows,unseen=decode_session(plan,session)
    groups={key:[r for r in rows if r["phase"]==key] for key in PHASES}
    base={}
    for key,items in _group(groups["calibration"]).items():
        values=[r["ms"] for r in items if r.get("correct") and r["time_eligible"]]
        if len(values)>=2:
            base[key]=median(values)
    for r in groups["search"]:
        m=base.get(_stratum(r))
        r["baseline_reference_ms"]=m
        r["above_baseline_ms"]=r["ms"]-m if m is not None and r["time_eligible"] else None
    prefs=groups["preference"]
    trial={q["id"]:q for q in plan["trials"]}
    device=[]
    for (pointer,*_),items in _group(rows).items():
        device.append({"pointer":pointer,"display":items[0]["environment"],"exposed":len(items),
                       "time_eligible":sum(r["time_eligible"] for r in items),
                       **{stage:_performance([r for r in items if r["phase"]==stage])
                          for stage in ("calibration","search","reason")}})
    origin=session["origin"]
    return {"format":FORMAT,"plan_sha256":plan["fingerprint"],"answers_sha256":digest(session),
            "origin":origin,"reader_reported":origin=="reader","end":session["end"],
            "exposed":len(rows),"unseen":unseen,"status":dict(Counter(r["status"] for r in rows)),
            "device":{k:session[k] for k in ("device","theme","seen","zoom")},
            "device_strata":device, "effort_out_of_five":session["effort"],
            "burden":{"exposure_ms":sum(r["ms"] for r in rows),
                      "eligible_ms":sum(r["ms"] for r in rows if r["time_eligible"]),
                      "selection_count":sum(r["action_count"] for r in rows),
                      "excludes_breaks":True,"includes_skipped_exposures":True},
            "time_exclusions":dict(Counter(k for r in rows for k in r["time_exclusions"])),
            "calibration":_performance(groups["calibration"]),
            "search":{k:_performance([r for r in groups["search"] if r["arm"]==k]) for k in CUES},
            "reason":{k:_performance([r for r in groups["reason"] if r["arm"]==k]) for k in FORMS},
            "preference":{"all":_preferences(prefs),
                          "without_related":_preferences([r for r in prefs if not r.get("related_earlier")]),
                          **{k:_preferences([r for r in prefs if r["block"]==k]) for k in ("short","repeat")}},
            "contrasts":[_contrast(groups[stage],stage,x,y) for stage,x,y in plan["contrasts"]],
            "trace":[{**r,"evidence":trial[r["id"]]["evidence"]} for r in rows],
            "limitations":["one_session","small_blocks","timing_is_not_gaze","baseline_includes_detection",
                           "length_and_information_can_covary","no_automatic_update"],**STATUS}
