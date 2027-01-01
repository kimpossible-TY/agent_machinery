"""Matched baselines, tie-aware scoring and topic-clustered descriptive uncertainty."""
from __future__ import annotations

from collections import Counter, defaultdict
from math import fsum

from ..search.masked import evaluate
from .examples import BIO, RANK
from .graph import SIGNS, STOPS, changes_sign, dice

PRIMARY = {"cancel": "token_f1", "brace": "token_f1",
           "color": "exact", "distribute": "exact", "transpose": "exact"}


def spans(tags):
    """Return maximal BIO intervals. An orphan I opens a span."""
    intervals = []
    start = None
    for i, tag in enumerate((*tags, 0)):
        if start is not None and tag != 2:
            intervals.append((start, i))
            start = None
        if tag and start is None:
            start = i
    return tuple(intervals)


def _range_rule(view):
    labels = [0]*len(view.query)
    if view.task == "brace" and view.expressions:
        a, b = max(view.expressions, key=lambda span: span[1]-span[0])
    else:
        # One operand, delimited by a row boundary or an additive or equality operator.
        pieces = []
        start = 0
        for i, token in enumerate(view.query):
            if i and view.rows[i] != view.rows[i-1]:
                if start < i:
                    pieces.append((start, i))
                start = i
            if token in STOPS:
                if start < i:
                    pieces.append((start, i))
                start = i+1
        if start < len(labels):
            pieces.append((start, len(labels)))
        if not pieces:
            return tuple(labels)
        repeated = Counter(view.query)
        a, b = max(pieces, key=lambda p: (
            sum(repeated[t]-1 for t in view.query[p[0]:p[1]])/(p[1]-p[0])
            if view.task == "cancel" else p[1]-p[0]))
    labels[a:b] = [1]+[2]*(b-a-1)
    return tuple(labels)


def rules(record):
    v = record.view
    if v.task in RANK:
        out = {"uniform": (0.,)*len(v.options)}
        similarity = tuple(dice(v.query, x) for x in v.options)
        if v.task == "reference":
            out["rule"] = dict(record.controls)["previous_display"]
            out["overlap"] = similarity
        elif v.task == "annotation":
            out["rule"] = similarity
            out.update(record.controls)
        else:
            # The train-only vocabulary is ordered by count. The network cannot access slot numbers.
            out["rule"] = tuple(-i for i in range(len(v.options)))
            out["overlap"] = similarity
        return out
    if v.task in BIO:
        return {"whole": (1,)+(2,)*(len(v.query)-1), "rule": _range_rule(v)}
    if v.task == "transpose":
        matches = [changes_sign(v.query, x) for x in v.options]
    else:
        key = set(v.query)-set(SIGNS)
        matches = [int(bool(key.intersection(x))) for x in v.options]
    return {"all": (1,)*len(v.options), "none": (0,)*len(v.options), "rule": tuple(matches)}


def _precision_recall(a, b):
    common = len(a & b)
    return {"precision": common/len(b) if b else float(not a),
            "recall": common/len(a) if a else float(not b),
            "f1": 2*common/(len(a)+len(b)) if a or b else 1.}


def score(record, prediction):
    v, answer = record.view, record.answer
    if v.task in RANK:
        if len(prediction) != len(v.options):
            raise ValueError("Inconsistent candidate set")
        return evaluate([round(float(z), 12) for z in prediction], answer[0])
    if len(answer) != len(prediction):
        raise ValueError("Inconsistent output length")
    truth = {i for i, x in enumerate(answer) if x}
    guess = {i for i, x in enumerate(prediction) if x}
    if v.task in BIO:
        expected = set(spans(answer))
        measured = set(spans(prediction))
        return {"exact": int(expected == measured),
                **{"token_"+k: v for k, v in _precision_recall(truth, guess).items()},
                **{"span_"+k: v for k, v in _precision_recall(expected, measured).items()}}
    return {"exact": int(truth == guess), **_precision_recall(truth, guess),
            "positive_exact": int(truth == guess) if truth else None}


def _average(values):
    items = [x for x in values if x is not None]
    return fsum(items)/len(items) if items else None


def _macro(rows):
    return {k: _average(row[k] for row in rows) for k in rows[0]}


def group(rows):
    by_equation = defaultdict(list)
    for origin, values in rows:
        by_equation[origin.topic, origin.equation].append(values)
    by_topic = defaultdict(list)
    for (topic, _), choices in by_equation.items():
        by_topic[topic].append(_macro(choices))
    means = {k: _macro(v) for k, v in sorted(by_topic.items())}
    return {"queries": len(rows), "displays": len(by_equation), "topics": len(means),
            "query_mean": _macro([v for _, v in rows]),
            "display_mean": _macro([_macro(v) for v in by_equation.values()]),
            "topic_mean": _macro(list(means.values())), "per_topic": means}


def _difference(model, base, metric):
    deltas = []
    for key, row in model["per_topic"].items():
        if key in base["per_topic"] and row[metric] is not None and base["per_topic"][key][metric] is not None:
            deltas.append(row[metric]-base["per_topic"][key][metric])
    loo = [(fsum(deltas)-v)/(len(deltas)-1) for v in deltas] if len(deltas) >= 2 else []
    return {"metric": metric, "paired_topics": len(deltas), "difference": _average(deltas),
            "wins": sum(v > 1e-12 for v in deltas), "losses": sum(v < -1e-12 for v in deltas),
            "min_without_topic": min(loo, default=None), "max_without_topic": max(loo, default=None)}


def _sites(task, values):
    """Use only local offsets in the masked problem. Keep all first-place ties."""
    if task in RANK:
        rounded = [round(float(s), 12) for s in values]
        best = max(rounded)
        return [i for i, s in enumerate(rounded) if s == best]
    if task in BIO:
        return [list(pair) for pair in spans(values)]
    return [i for i, v in enumerate(values) if v]


def summarize(records, predictions):
    """Predictions are already fixed. Supervision and source-order controls enter only here."""
    if any(len(v) != len(records) for v in predictions.values()):
        raise ValueError("Incomplete predictions")
    results, trace = defaultdict(lambda: defaultdict(list)), []
    for i, row in enumerate(records):
        task = row.view.task
        given = rules(row)
        given.update({name: values[i] for name, values in predictions.items() if values[i] is not None})
        metrics = {name: score(row, guess) for name, guess in given.items()}
        for name, values in metrics.items():
            results[task][name].append((row.origin, values))
        trace.append({"task": task, "evidence": row.evidence, "equation": row.origin.equation,
                      "collection": row.origin.collection, "topic": row.origin.topic,
                      "input": row.view.signature(), "metrics": metrics,
                      "size": len(row.view.query) if task in BIO else len(row.view.options),
                      "target": list(row.answer) if task in RANK else _sites(task, row.answer),
                      "predicted": {k: _sites(task, v) for k, v in given.items()
                                    if k in ("rule", "linear", "rgcn", "unbalanced", "equal_displays")},
                      "nonempty": any(row.answer) if task not in RANK else None})
    table = {}
    for task, arms in sorted(results.items()):
        columns = {name: group(rows) for name, rows in sorted(arms.items())}
        primary = PRIMARY.get(task, "top1")
        chapters = {o.collection for o, _ in arms["rule"]}
        by_chapter = {}
        for chapter in sorted(chapters):
            by_chapter[chapter] = {}
            for arm, rows in sorted(arms.items()):
                part = [(o, values) for o, values in rows if o.collection == chapter]
                if part:
                    record = group(part)
                    by_chapter[chapter][arm] = {k: record[k] for k in ("queries", "topics", "topic_mean")}
        differences = {}
        if "rgcn" in columns:
            for other in ("rule", "linear", "unbalanced", "equal_displays", "no_pretrain", "no_edges",
                          "no_math", "no_discourse", "no_visual"):
                if other in columns:
                    differences[other] = _difference(columns["rgcn"], columns[other], primary)
        runs = [v["topic_mean"][primary] for name, v in columns.items() if name.startswith("seed_")]
        table[task] = {"primary": primary, "models": columns, "chapter": by_chapter,
                       "rgcn_minus": differences,
                       "seed_range": [min(runs), max(runs)] if runs else None,
                       "nonempty": sum(r["nonempty"] is True for r in trace if r["task"] == task)
                       if task not in RANK else None}
    return table, trace
