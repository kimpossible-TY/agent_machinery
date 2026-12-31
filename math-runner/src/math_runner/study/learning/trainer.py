"""Fixed experiment. No evaluation targets, selection, early stopping or hyperparameter search."""
from __future__ import annotations

from collections import Counter
import numpy as np

from . import network
from .examples import BIO, PRETEXT, RANK, RESTORE
from .graph import Graph, GROUPS

SEEDS = (17, 41, 73)
PRETRAIN_EPOCHS = 12
RESTORE_EPOCHS = 28
ARMS = ("rgcn", "unbalanced", "equal_displays", "no_pretrain", "linear", "no_edges",
        "no_math", "no_discourse", "no_visual")
REDUCED = ("rgcn", "unbalanced", "linear")


def omitted(arm):
    if arm == "no_edges":
        return tuple(GROUPS)
    return tuple(k for k in GROUPS if arm == "no_"+k)


def _batch(rows):
    return Graph([r.view for r in rows])


def _phase(graph, rows, params, arm, count):
    weight = "display" if arm == "equal_displays" else arm != "unbalanced"
    history = network.fit(graph, params, rows, count, balanced=weight, omit=omitted(arm))
    return {"parameters": network.dump(params), "loss": history}


def train(records, *, restore=RESTORE, arms=ARMS, seeds=SEEDS,
          pre_epochs=PRETRAIN_EPOCHS, epochs=RESTORE_EPOCHS):
    before = [r for r in records if r.view.task in PRETEXT]
    after = [r for r in records if r.view.task in restore]
    pre, post = _batch(before), _batch(after)
    data = {"tasks": dict(Counter(r.view.task for r in records)), "arms": {},
            "batches": {"pretext": pre.sizes, "restore": post.sizes}}
    for arm in arms:
        runs = []
        if not before and arm == "no_pretrain":
            continue
        for seed in seeds[:1] if arm == "linear" else seeds:
            model = network.initialize(seed, linear=arm == "linear")
            row = {"seed": seed}
            if before and arm != "no_pretrain":
                row["pretext"] = _phase(pre, before, model, arm, pre_epochs)
            if after:
                row["restore"] = _phase(post, after, model, arm, epochs)
            runs.append(row)
        data["arms"][arm] = runs
    return data


def _decode(graph, p):
    predictions = []
    for task, a, b in zip(graph.tasks, graph.offsets[:-1], graph.offsets[1:], strict=True):
        if task in RANK:
            pred = tuple(float(x) for x in p[a:b, 0])
        elif task in BIO:
            # Decode membership first, then the start/continuation conditional on membership.
            pred = tuple(0 if outside >= start+inside else (1 if start >= inside else 2)
                         for outside, start, inside in p[a:b])
        else:
            pred = tuple(int(x) for x in np.argmax(p[a:b, :2], axis=1))
        predictions.append(pred)
    return predictions


def predict(views, checkpoint):
    """Inference is a function of blind views and a frozen checkpoint only."""
    out = {}
    for label in ("pretext", "restore"):
        ids = [i for i, view in enumerate(views) if (view.task in PRETEXT) == (label == "pretext")
               and checkpoint["tasks"].get(view.task)]
        if not ids:
            continue
        graph = Graph([views[i] for i in ids])
        def put(name, probs):
            slots = out.setdefault(name, [None]*len(views))
            for i, item in zip(ids, _decode(graph, probs), strict=True):
                slots[i] = item
        for arm, runs in checkpoint["arms"].items():
            if arm not in ARMS or not runs:
                raise ValueError("Unknown graph arm")
            if label not in runs[0]:
                continue
            all_probs = []
            for run in runs:
                model = network.load(run[label]["parameters"], arm == "linear")
                probs, _ = network.forward(graph, model, omitted(arm))
                all_probs.append(probs)
                if arm == "rgcn":
                    put("seed_"+str(run["seed"]), probs)
            put(arm, np.mean(all_probs, axis=0))
    return out
