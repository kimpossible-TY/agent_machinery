"""Post-prediction scoring and paired comparisons. No training, tuning or raw feature access."""
from __future__ import annotations

from collections import Counter, defaultdict
from math import fsum, log, log2

from ..corpus.verify import require
from ..files import digest
from ..learning.graph import dice
from ..search.masked import evaluate as rank
from . import bottleneck
from .evidence import AXES, LEXICAL, TASKS


def mean(values):
    observed = [x for x in values if x is not None]
    return fsum(observed)/len(observed) if observed else None


def average(rows):
    return {k: mean(r[k] for r in rows) for k in rows[0]} if rows else {}


def aggregate(observations):
    """Per-candidate metrics are first averaged inside a question, then display, then topic."""
    if not observations:
        return {"questions": 0, "topics": 0, "displays": 0, "question": {}, "display": {},
                "topic": {}, "per_topic": {}}
    displays = defaultdict(list)
    for row, metrics in observations:
        displays[row["topic"], row["equation"]].append(metrics)
    topics = defaultdict(list)
    for (name, _), values in displays.items():
        topics[name].append(average(values))
    macro = {t: average(rows) for t, rows in sorted(topics.items())}
    return {"questions": len(observations), "displays": len(displays), "topics": len(macro),
            "question": average([v for _, v in observations]),
            "display": average([average(v) for v in displays.values()]),
            "topic": average(list(macro.values())), "per_topic": macro}


def comparison(model, baseline, key="top1"):
    a, b = model["per_topic"], baseline["per_topic"]
    require(a.keys() == b.keys() and model["questions"] == baseline["questions"], "Unpaired results")
    d = {k: v[key]-b[k][key] for k, v in a.items()}
    loo = [mean(v for k, v in d.items() if k != drop) for drop in d] if len(d) >= 2 else []
    return {"difference": mean(d.values()), "wins": sum(v > 1.e-12 for v in d.values()),
            "losses": sum(v < -1.e-12 for v in d.values()), "topics": len(d),
            "without_one_topic": [min(loo), max(loo)] if loo else None}


def score(probs, y, probabilistic=True):
    metrics = rank([round(p, 12) for p in probs], y)
    if probabilistic:
        require(all(0 <= v <= 1 for v in probs) and abs(fsum(probs)-1) <= 1.e-10, "Invalid distribution")
        metrics.update(nll=-log(max(probs[y], 1.e-300)), brier=fsum((p-(i == y))**2 for i, p in enumerate(probs)),
                       confidence=max(probs))
    return metrics


def _concept_metrics(value, p, lo, hi):
    return {"error": int((p >= .5) != bool(value)), "brier": (p-value)**2,
            "log_loss": -log(max(p if value else 1-p, 1.e-300)),
            "entropy_bits": -fsum(t*log2(t) for t in (p, 1-p) if t > 0),
            "seed_width": hi-lo, "threshold_crossed": int(lo < .5 <= hi),
            "mean_probability": p, "prevalence": value}


def _concept_summary(rows, j):
    axis = AXES[j]
    observations = []
    reasons, confusion = Counter(), Counter()
    measured = cells = 0
    for row in rows:
        u = row["concept_uncertainty"][axis]
        local = []
        for k, labels in enumerate(row["observed"]):
            y = labels[j]
            if y is None:
                reasons[row["evidence"]["candidates"][k]["missing"][axis]] += 1
                continue
            measured += 1
            if u["probabilities"] is None:
                reasons[u["reason"]] += 1
                continue
            p = u["probabilities"][k]
            confusion[f"true{y}_pred{int(p >= .5)}"] += 1
            local.append(_concept_metrics(y, p, u["min"][k], u["max"][k]))
            cells += 1
        if local:
            observations.append((row, average(local)))
    out = aggregate(observations)
    positives = confusion["true1_pred1"]+confusion["true1_pred0"]
    negatives = confusion["true0_pred1"]+confusion["true0_pred0"]
    sensitivity = confusion["true1_pred1"]/positives if positives else None
    specificity = confusion["true0_pred0"]/negatives if negatives else None
    balanced = (sensitivity+specificity)/2 if negatives and positives else None
    out.update(measured=measured, evaluated=cells, missing=dict(reasons), confusion=dict(confusion),
               candidate_sensitivity=sensitivity, candidate_specificity=specificity,
               candidate_balanced_accuracy=balanced)
    return out


def corrected(bits, observed, axes):
    """Plug in available measurements only. These do not depend on the target slot."""
    return [[truth if key in axes and truth is not None else predicted
             for key, truth, predicted in zip(AXES, t, p, strict=True)]
            for t, p in zip(observed, bits, strict=True)]


def trace(cases, guesses, rankers):
    """All blinded predictions have already been made. Add measurements and outcomes here."""
    results = []
    require(all(len(preds) == len(cases) for preds in guesses.values()), "Missing predictions")
    for i, case in enumerate(cases):
        task, view = case.view.task, case.view
        heads = rankers[task]
        main = heads["sqrt"]
        controls = dict(case.record.controls)
        n = len(view.options)
        outputs = {"uniform": [1/n]*n, "overlap": [dice(view.query, o) for o in view.options],
                   "nearest": list(controls["source_nearest" if task == "annotation" else "previous_display"])}
        for name, ranker in heads.items():
            guess = guesses.get(name, guesses["sqrt"])[i]
            outputs[name] = bottleneck.predict(guess["bits"], ranker)["probabilities"]
        for name in ("local", "plain"):
            outputs[name] = bottleneck.predict(guesses[name][i]["bits"], main)["probabilities"]
        g = guesses["sqrt"][i]
        bits, observed = g["bits"], case.labels
        for name, axes in [("measured", AXES), ("use_visible", LEXICAL),
                           ("source_position", ("C9", "C12"))] + [
                ("correct_"+k, (k,)) for k in AXES]:
            outputs[name] = bottleneck.predict(corrected(bits, observed, axes), main)["probabilities"]
        # A reproducible control that only needs visible tokens. No source-order information.
        visible = [[v if axis in LEXICAL else None
                    for axis, v in zip(AXES, row, strict=True)] for row in observed]
        outputs["lexical"] = bottleneck.predict(visible, main)["probabilities"]
        explanation = bottleneck.predict(bits, main)
        target = case.record.answer[0]
        metrics = {name: score(p, target, name not in ("overlap", "nearest")) for name, p in outputs.items()}
        results.append({"case": case.key, "task": task, "collection": case.origin.collection,
                        "topic": case.origin.topic, "equation": case.origin.equation,
                        "input": view.signature(), "candidate_order": digest(view.options),
                        "observed": observed, "evidence": case.evidence,
                        "concepts": bits, "concept_uncertainty": g["uncertainty"],
                        "ranker": main, "contributions": explanation["contributions"],
                        "estimates": {k: v for k, v in outputs.items() if k not in ("overlap", "nearest")},
                        "controls": {k: outputs[k] for k in ("overlap", "nearest")},
                        "target": target, "scores": metrics})
    return results


def _changes(rows, k):
    changed, improved, worsened = 0, 0, 0
    for r in rows:
        if any(abs(x-y) > 1.e-12 for x, y in zip(r["estimates"]["sqrt"], r["estimates"][k], strict=True)):
            changed += 1
        a, b = r["scores"][k]["top1"], r["scores"]["sqrt"]["top1"]
        improved += a > b+1.e-12
        worsened += a < b-1.e-12
    return {"probability_changed": changed, "top1_improved": improved, "top1_worsened": worsened}


def summarize(rows):
    grouped = {}
    for task in TASKS:
        subset = [r for r in rows if r["task"] == task]
        if not subset:
            continue
        concepts = {axis: _concept_summary(subset, i) for i, axis in enumerate(AXES)}
        scores = {key: aggregate([(r, r["scores"][key]) for r in subset]) for key in subset[0]["scores"]}
        changes = {}
        for k, v in scores.items():
            if k == "sqrt":
                continue
            changes[k] = comparison(v, scores["sqrt"])
            if k in subset[0]["estimates"]:
                changes[k].update(_changes(subset, k))
                changes[k]["nll_difference"] = v["topic"]["nll"]-scores["sqrt"]["topic"]["nll"]
        axes = [k for k in AXES if k in subset[0]["ranker"]["coefficients"]]
        resolution = {name: bottleneck.resolution([r[name] for r in subset], axes)
                      for name in ("concepts", "observed")}
        grouped[task] = {"scores": scores, "concepts": concepts, "alternative_minus_sqrt": changes,
                         "resolution": resolution,
                         "candidates": sum(len(r["observed"]) for r in subset)}
    return grouped


def compact(results):
    return {t: {"questions": v["scores"]["sqrt"]["questions"], "topics": v["scores"]["sqrt"]["topics"],
                "topic_top1": {k: s["topic"]["top1"] for k, s in v["scores"].items()
                               if k in ("sqrt", "overlap", "nearest", "measured", "lexical", "local", "plain")}}
            for t, v in results.items()}
