"""Offline comparisons across evaluator snapshots and explicit trait references."""
from __future__ import annotations

from collections import defaultdict
from math import fsum, isfinite
import re
from statistics import mean

from .design import AXES
from .files import digest
from .metrics import validate


def check_reports(reports, *, full=True):
    if not reports:
        raise ValueError("Supply one or more complete study reports")
    seen = set()
    for r in reports:
        validate(r)
        _protocol(r)
        if full and len(r["passage_sha256"]) != 13:
            raise ValueError("This diagnostic needs complete 13-passage designs")
        if not seen.isdisjoint(r["passage_sha256"]):
            raise ValueError("Duplicate or overlapping passages in the same snapshot")
        seen.update(r["passage_sha256"])
    if len({r["model"] for r in reports}) != 1:
        raise ValueError("Use a single decision model in each snapshot")


def _rounded_choices(report):
    """Take one presentation in each order, plus every single-document probe once."""
    for packet, answers in zip(report["packets"],report["results"]):
        for k in sorted(packet["labels"]):
            label = packet["labels"][k]
            if label.get("repeat", 0) == 0:
                yield label, answers[k]


def _protocol(r):
    meta = r.get("protocol")
    if "protocol" not in r:
        return None
    if (not isinstance(meta, dict) or not isinstance(meta.get("wire_sha256"),str)
            or not re.fullmatch("[a-f0-9]{64}", meta["wire_sha256"])
            or meta.get("binding") != digest([r["request_sha256"], meta["wire_sha256"]])):
        raise ValueError("Invalid model-independent request binding")
    return meta["wire_sha256"]


def drift(current, baseline=None):
    """Pairs must differ only in model or evaluation time, never the supplied tasks."""
    check_reports(current, full=False)
    result = {"current_model": current[0]["model"],
              "current_requests": [r["request_sha256"] for r in current]}
    if not baseline:
        return {**result, "status": "baseline_only", "change": None}
    check_reports(baseline, full=False)
    by_passages = {tuple(r["passage_sha256"]): r for r in baseline}
    if {tuple(r["passage_sha256"]) for r in current} != set(by_passages):
        raise ValueError("Both snapshots must contain exactly the same ordered passage sets")
    changes = defaultdict(list)
    identical_capture = True
    for new in current:
        old = by_passages[tuple(new["passage_sha256"])]
        if (old["seed"],old["repeats"]) != (new["seed"],new["repeats"]):
            raise ValueError("Different seed or number of presentations")
        left, right = _protocol(old), _protocol(new)
        if old["request_sha256"] != new["request_sha256"] and not (left and left == right):
            raise ValueError("Cannot match the prompt and packet order. Rebind legacy data by offline replay")
        if left and right and left != right:
            raise ValueError("Different question wording, criteria or packet order")
        identical_capture &= (old["model"] == new["model"] and old["results"] == new["results"]
                              and old.get("reservation") == new.get("reservation"))
        for (x,a),(y,b) in zip(_rounded_choices(old),_rounded_choices(new),strict=True):
            if x != y:
                raise ValueError("Unmatched orientation or question")
            group = x["axis"] if "axis" in x else f"probe_{x['probe']}"
            tv = .5*fsum(abs(p-b["probabilities"][k]) for k,p in a["probabilities"].items())
            changes[group].append((a["choice"] != b["choice"], tv,
                                   b["confidence"]-a["confidence"]))
    summary = {}
    for group, values in changes.items():
        changed, tv, confidence = zip(*values)
        summary[group] = {"n": len(values), "changed": sum(changed),
                          "change_rate": mean(changed), "mean_total_variation": mean(tv),
                          "mean_confidence_delta": mean(confidence)}
    return {**result, "status": "same_capture" if identical_capture else "compared",
            "baseline_model": baseline[0]["model"], "model_changed": baseline[0]["model"] != current[0]["model"],
            "baseline_requests": [r["request_sha256"] for r in baseline], "change": summary}


def calibration(reports, anchors=None):
    """An explicit task-specific ordinal reference is required for accuracy claims."""
    if anchors is None:
        return {"status": "no_trait_reference", "brier": None, "ece": None}
    if (not isinstance(anchors, dict) or anchors.get("axis") not in AXES
            or not isinstance(anchors.get("source"), str) or not anchors["source"].strip()
            or not isinstance(anchors.get("by_passage"), dict)):
        raise ValueError("Trait reference requires axis, source, by_passage")
    values = anchors["by_passage"]
    if (values.keys() != {s for r in reports for s in r["passage_sha256"]}
            or any(type(x) not in (int, float) or not -1e9 <= x <= 1e9 or not isfinite(x)
                   for x in values.values())):
        raise ValueError("Supply one finite ordinal label per matching passage hash")
    bins = defaultdict(list)
    loss = []
    for r in reports:
        ids = r["passage_sha256"]
        for label, a in _rounded_choices(r):
            if label.get("axis") != anchors["axis"]:
                continue
            left, right = values[ids[label["a"]]], values[ids[label["b"]]]
            truth = "a" if left > right else "b" if left < right else "tie"
            loss.append(fsum((p-int(k == truth))**2 for k,p in a["probabilities"].items()))
            bucket = min(int(5*a["confidence"]),4)
            bins[bucket].append((a["confidence"],int(truth == a["choice"])))
    grouped = []
    for idx, pairs in sorted(bins.items()):
        confidence, correct = zip(*pairs)
        grouped.append({"low": idx/5, "high": (idx+1)/5, "n": len(pairs),
                        "mean_confidence": mean(confidence), "accuracy": mean(correct)})
    return {"status": "compared_with_reference", "axis": anchors["axis"], "source": anchors["source"],
            "reference_sha256": digest(anchors), "n": len(loss), "brier": mean(loss), "bins": grouped,
            "accuracy": fsum(g["n"]*g["accuracy"] for g in grouped)/len(loss),
            "ece": fsum(g["n"]*abs(g["mean_confidence"]-g["accuracy"]) for g in grouped)/len(loss)}
