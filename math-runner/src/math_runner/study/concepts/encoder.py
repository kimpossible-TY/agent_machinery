"""Frozen, self-supervised graph representations and supervised binary concept probes."""
from __future__ import annotations

from collections import Counter
from math import log1p

import numpy as np

from ..corpus.verify import require
from ..learning import network
from ..learning.examples import View
from ..learning.graph import Graph, dice
from .bottleneck import weights
from .evidence import AXES, TASKS

PRETEXT = ("symbol", "subgraph")  # No target link is a pretraining label.
SEEDS = (17, 41, 73)
EPOCHS = 12
L2 = 1.0
MIN_DISPLAYS = 2


def pretrain(records, seeds=SEEDS):
    rows = [r for r in records if r.view.task in PRETEXT]
    require(rows, "No eligible masked symbols or subgraphs in this training partition")
    graph = Graph([r.view for r in rows])
    states = []
    for seed in seeds:
        model = network.initialize(seed)
        losses = network.fit(graph, model, rows, EPOCHS)
        states.append({"seed": seed, "loss": losses, "params": network.dump(model)})
    return {"tasks": dict(Counter(r.view.task for r in rows)), "states": states}


def features(views, pretext):
    """Option-permutation equivariant. Do not pass a Case, a slot, a score, or any source metadata."""
    require(all(type(v) is View and v.task in TASKS for v in views), "Expected blind views only")
    if not views:
        return []
    graph = Graph(views)
    raw = []
    for v in views:
        x = np.array([[float(v.task == "annotation"), log1p(len(v.query)), log1p(len(v.options)),
                       log1p(len(o)), len(set(o))/len(o), dice(v.query, o)] for o in v.options])
        raw.append(np.column_stack((x, x[:, 3:]-x[:, 3:].mean(axis=0))))
    batches = [raw]
    for run in pretext["states"]:
        model = network.load(run["params"], linear=False)
        _, (h, _) = network.forward(graph, model)
        batch = []
        for x, a, b in zip(raw, graph.offsets[:-1], graph.offsets[1:], strict=True):
            embedding = h[graph.outputs[a:b]]
            batch.append(np.column_stack((x, embedding, embedding-embedding.mean(axis=0))))
        batches.append(batch)
    return batches


def _sigmoid(z):
    return np.exp(-np.logaddexp(0., -z))


def _logit(x, y, w):
    """L2-regularized binary logistic regression, including a weak intercept penalty."""
    mean = np.average(x, axis=0, weights=w)
    scale = np.maximum(np.sqrt(np.average((x-mean)**2, axis=0, weights=w)), .05)
    design = np.column_stack((np.ones(len(y)), (x-mean)/scale))
    beta = np.zeros(design.shape[1])
    penalty = np.r_[.1, np.full(len(beta)-1, L2)]
    def objective(t):
        z = design@t
        return w@(np.logaddexp(0., z)-y*z)+.5*((penalty*t)@t)
    for _ in range(60):
        p = _sigmoid(design@beta)
        g = design.T@(w*(p-y)) + penalty*beta
        if np.max(np.abs(g)) < 1.e-8:
            break
        h = design.T@(design*(w*p*(1-p))[:, None])+np.diag(penalty)
        direction = np.linalg.solve(h, g)
        alpha = 1.
        while alpha > 1.e-9 and objective(beta-alpha*direction) > objective(beta)+1.e-12:
            alpha *= .5
        beta -= alpha*direction
    require(np.isfinite(beta).all(), "Invalid concept classifier")
    return {"beta": beta.tolist(), "mean": mean.tolist(), "scale": scale.tolist()}


def fit(cases, batches, mode, *, pooled=True, graph=True):
    """Fit using concept observations only. Cross-task pooling gives each task equal mass."""
    chosen = batches[1:] if graph else batches[:1]
    heads = {}
    for j, axis in enumerate(AXES):
        ids = {}
        for task in TASKS:
            ix = [i for i, c in enumerate(cases) if c.view.task == task and
                  any(r[j] is not None for r in c.labels)]
            if ix:
                ids[task] = ix
        sources = [("shared", list(ids))] if pooled else [(task, [task]) for task in ids]
        heads[axis] = {}
        for name, tasks in sources:
            points, mass, labels = [], [], []
            displays = set()
            support = [set(), set()]
            for task in tasks:
                subset = [cases[i] for i in ids[task]]
                for i, value in zip(ids[task], weights(subset, mode), strict=True):
                    case = cases[i]
                    count = sum(r[j] is not None for r in case.labels)
                    for k, row in enumerate(case.labels):
                        y = row[j]
                        if y is None:
                            continue
                        points.append((i, k))
                        labels.append(y)
                        mass.append(value/count/len(tasks))
                        displays.add(case.origin.equation)
                        support[y].add(case.origin.equation)
            meta = {"cells": len(labels), "displays": len(displays),
                    "class_displays": [len(v) for v in support], "tasks": tasks}
            if any(len(v) < MIN_DISPLAYS for v in support):
                heads[axis][name] = {**meta, "reason": "fewer_than_two_displays_per_class", "probes": []}
                continue
            w, y = np.array(mass)*len(displays), np.array(labels)
            probes = [_logit(np.vstack([batch[i][k] for i, k in points]), y, w) for batch in chosen]
            heads[axis][name] = {**meta, "reason": None, "probes": probes}
    return {"mode": mode, "graph": graph, "pooled": pooled, "heads": heads}


def _prob(x, p):
    beta, mean, scale = (np.asarray(p[k]) for k in ("beta", "mean", "scale"))
    require(np.isfinite(beta).all() and np.isfinite(mean).all() and np.isfinite(scale).all()
            and np.all(scale > 0) and beta.shape == (x.shape[1]+1,) and mean.shape == scale.shape ==
            (x.shape[1],), "Bad concept probe")
    return _sigmoid(beta[0]+((x-mean)/scale)@beta[1:])


def predict(views, batches, encoder):
    """Only thresholded bits cross the bottleneck. Report uncertainty separately."""
    if not views:
        return []
    chosen = batches[1:] if encoder["graph"] else batches[:1]
    result = []
    for i, view in enumerate(views):
        require(type(view) is View, "Expected a blinded task")
        by_axis = {}
        predictions = [[None]*len(AXES) for _ in view.options]
        for j, axis in enumerate(AXES):
            head = encoder["heads"][axis].get("shared" if encoder["pooled"] else view.task)
            if not head or view.task not in head["tasks"] or not head["probes"]:
                by_axis[axis] = {"probabilities": None, "reason": head["reason"] if head and
                                  view.task in head["tasks"] else "no_training_observation_for_task"}
                continue
            p = np.stack([_prob(batch[i], probe) for batch, probe in zip(chosen, head["probes"], strict=True)])
            avg = p.mean(axis=0)
            require(np.isfinite(avg).all(), "Nonfinite concept prediction")
            for r, value in zip(predictions, avg, strict=True):
                r[j] = int(value >= .5)
            by_axis[axis] = {"probabilities": avg.tolist(), "min": p.min(axis=0).tolist(),
                             "max": p.max(axis=0).tolist(), "reason": None}
        result.append({"bits": predictions, "uncertainty": by_axis})
    return result
