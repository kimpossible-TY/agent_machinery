"""Compare identical presentations and matched reversals, never inferred preferences."""
from __future__ import annotations

from collections import Counter, defaultdict
from itertools import combinations
import math
import re

from .design import AXES, PAIR_OPTIONS, PROBE_OPTIONS, design, schedule
from .files import digest


def _check(test):
    if not test:
        raise ValueError("Invalid or incomplete study report")


def validate(report):
    """Validate every row, including repeats, label mapping and distributions."""
    _check(isinstance(report, dict) and report.get("format") == "math-study-v1")
    keys = ("format", "model", "seed", "repeats", "passage_sha256", "packets")
    _check(all(k in report for k in keys))
    _check(digest({k: report[k] for k in keys}) == report.get("request_sha256"))
    _check(report.get("status") in ("evaluated", "replayed"))
    _check(isinstance(report["model"], str) and report["model"])
    _check(type(report["seed"]) is int and type(report["repeats"]) is int)
    texts = report["passage_sha256"]
    _check(isinstance(texts, list) and len(texts) in (2, 13))
    _check(all(isinstance(t, str) and re.fullmatch("[a-f0-9]{64}", t) for t in texts))
    planned = schedule(texts, seed=report["seed"], repeats=report["repeats"])
    results, packets = report.get("results"), report["packets"]
    _check(isinstance(results, list) and isinstance(packets, list))
    _check(len(planned) == len(packets) == len(results) == report.get("request_count"))
    _check(sum(len(p[2]) for p in planned) == report.get("question_count"))
    _check(type(report.get("call_count")) is int and 0 <= report["call_count"] <= len(planned))
    for packet, answers, (_, _, expected) in zip(packets, results, planned):
        _check(isinstance(packet, dict) and isinstance(answers, dict))
        _check(isinstance(packet.get("request_sha256"), str)
               and re.fullmatch("[a-f0-9]{64}", packet["request_sha256"]))
        labels = packet.get("labels")
        _check(isinstance(labels, dict) and answers.keys() == labels.keys())
        _check(len(labels) == len(expected))
        for key, label in zip(sorted(labels), expected):
            # JSON booleans and integral floats compare equal to Python int
            # indices but can change or break downstream passage lookup.
            _check(labels[key] == label and all(
                type(labels[key][field]) is type(value) for field, value in label.items()))
            a = answers[key]
            _check(isinstance(a, dict))
            p, conf, choice = a.get("probabilities"), a.get("confidence"), a.get("choice")
            options = PAIR_OPTIONS if "edge" in label else PROBE_OPTIONS
            _check(isinstance(p, dict) and p.keys() == options.keys())
            _check(isinstance(choice, str) and choice in options)
            _check(all(type(v) in (int, float) and 0 <= v <= 1 for v in (*p.values(), conf)))
            _check(abs(math.fsum(p.values())-1) <= .01 and p[choice] == max(p.values())
                   and abs(p[choice]-conf) <= .001)


def _rate(hits, total):
    return {"count": hits, "n": total, "rate": round(hits/total, 6) if total else None}


def _agreement(pairs):
    # Fixed units: left/right are reoriented to the canonical edge, including abstentions.
    n = len(pairs)
    left, right = Counter(x for x, _ in pairs), Counter(y for _, y in pairs)
    chance = sum(left[v]*right[v] for v in left)
    hits = sum(x == y for x, y in pairs)
    return {**_rate(hits, n), "kappa": round((hits*n-chance)/(n*n-chance), 6)
            if n*n > chance else None}


def reliability(reports, threshold=.8):
    if not 0 <= threshold <= 1:
        raise ValueError("Threshold must be between zero and one")
    for report in reports:
        validate(report)
    if len({r["request_sha256"] for r in reports}) != len(reports):
        raise ValueError("Duplicate study reports")
    if len({r["model"] for r in reports}) != 1:
        raise ValueError("Analyze each decision model separately")
    plan = design()
    points = plan["points"]
    by_axis, probes = defaultdict(dict), defaultdict(Counter)
    for number, r in enumerate(reports):
        for packet, answers in zip(r["packets"], r["results"]):
            for key, label in packet["labels"].items():
                choice = answers[key]["choice"]
                if "probe" in label:
                    probes[label["probe"]][choice] += 1
                    continue
                a = label["a"]
                if len(r["passage_sha256"]) == 2:
                    left, right = 0, 1
                else:
                    left, right = plan["pairs"][label["edge"]]
                mapped = ("left" if label[choice] == left else "right") if choice in ("a", "b") else choice
                by_axis[label["axis"]][number, left, right, label["repeat"], a == left] = (
                    mapped, choice, answers[key]["confidence"])
    result = {}
    for index, axis in enumerate(AXES):
        votes = by_axis[axis]
        repeat, flipped = defaultdict(list), []
        by_distance = defaultdict(list)
        by_edge = defaultdict(list)
        stable = opposite = comparable = intended = direction_n = high = 0
        for (number, i, j, run, forward), (mapped, raw, conf) in votes.items():
            repeat[number, i, j, forward].append(mapped)
            if len(reports[number]["passage_sha256"]) == 13:
                delta = points[i][index] - points[j][index]
                expected = "left" if delta > 0 else "right" if delta < 0 else "tie"
                if run == 0:
                    by_distance[abs(delta)].append(mapped == expected)
                if delta:
                    direction_n += 1
                    intended += mapped == expected
            if forward:
                other, _, other_conf = votes[number, i, j, run, False]
                flipped.append((mapped, other))
                by_edge[number, i, j].append(mapped == other)
                stable += mapped == other and mapped != "unclear"
                high += mapped == other and mapped != "unclear" and min(conf, other_conf) >= threshold
                if {mapped, other} <= {"left", "right"}:
                    comparable += 1
                    opposite += mapped != other
        same = [pair for group in repeat.values() for pair in combinations(group, 2)]
        raw_counts = Counter(row[1] for row in votes.values())
        result[axis] = {
            "raw_choices": dict(raw_counts), "identical_input": _agreement(same),
            "reversed_order": _agreement(flipped),
            "all_reversals_match_per_pair": _rate(sum(all(x) for x in by_edge.values()), len(by_edge)),
            "opposite_winners": _rate(opposite, comparable),
            "stable_including_ties": _rate(stable, len(flipped)),
            "stable_above_threshold": _rate(high, len(flipped)),
            "abstention": _rate(raw_counts["unclear"], len(votes)),
            "nominal_direction_match": _rate(intended, direction_n),
            "first_round_match_by_level_gap": {
                str(d): _rate(sum(values), len(values)) for d, values in sorted(by_distance.items())},
        }
    return {"status": "analyzed", "model": reports[0]["model"], "reports": len(reports),
            "threshold": threshold, "axes": result, "probes": dict(sorted(probes.items())),
            "request_sha256": [r["request_sha256"] for r in reports], "call_count": 0,
            "decision_sources": [r.get("decision_source", "unknown") for r in reports],
            "independent_reader_labels": 0, "advisory_only": True}
