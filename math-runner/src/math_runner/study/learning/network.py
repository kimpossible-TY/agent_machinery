"""Small two-layer relational GCN, exact full-batch cross-entropy gradients and Adam."""
from __future__ import annotations

from math import sqrt
import numpy as np

from .examples import BIO, RANK, TASKS, weights
from .graph import WIDTH, GROUPS, RELATIONS

HIDDEN = 12
DEPTH = 2
MESSAGE_SCALE = 0.5
RATE = 0.018
DECAY = 0.0002


def initialize(seed, linear=False):
    rng = np.random.default_rng(seed)
    def matrix(m, n):
        return rng.normal(size=(m, n))*sqrt(2/(m+n))
    params = {}
    if not linear:
        params["in"] = matrix(WIDTH, HIDDEN)
        params["bias"] = np.zeros(HIDDEN)
        for layer in range(DEPTH):
            params[f"self{layer}"] = .6*np.eye(HIDDEN)+.5*matrix(HIDDEN, HIDDEN)
            params[f"b{layer}"] = np.zeros(HIDDEN)
            for rel in RELATIONS:
                params[f"{layer}.{rel}"] = matrix(HIDDEN, HIDDEN)
    for task in TASKS:
        size = 1 if task in RANK else 3 if task in BIO else 2
        params[task] = np.zeros((WIDTH, size)) if linear else matrix(HIDDEN, size)
    return params


def load(state, linear):
    shapes = initialize(0, linear)
    if state.keys() != shapes.keys():
        raise ValueError("Wrong checkpoint parameters")
    params = {}
    for k, ref in shapes.items():
        value = np.asarray(state[k], dtype=np.float64)
        if value.shape != ref.shape or not np.isfinite(value).all():
            raise ValueError("Invalid checkpoint value or shape")
        params[k] = value
    return params


def dump(model):
    return {k: v.tolist() for k, v in model.items()}


def _softmax(scores, starts):
    size = np.diff(np.append(starts, len(scores)))
    maximum = np.maximum.reduceat(scores, starts)
    values = np.exp(scores - np.repeat(maximum, size))
    return values/np.repeat(np.add.reduceat(values, starts), size)


def forward(graph, model, omit=()):
    disabled = {rel for k in omit for rel in GROUPS[k]}
    cache = []
    h = graph.x
    if "in" in model:
        h = np.tanh(graph.x@model["in"]+model["bias"])
        for layer in range(DEPTH):
            z = h@model[f"self{layer}"] + model[f"b{layer}"]
            messages = {}
            for rel, adj in graph.relations.items():
                if rel not in disabled:
                    m = adj.aggregate(h)
                    messages[rel] = m
                    z[adj.dst] += MESSAGE_SCALE*(m@model[f"{layer}.{rel}"])
            cache.append((h, messages))
            h = np.tanh(z)
    probs = np.zeros((len(graph.outputs), 3))
    features = h[graph.outputs]
    for task, (ids, starts) in graph.by_task.items():
        scores = features[ids]@model[task]
        if task in RANK:
            probs[ids, 0] = _softmax(scores[:, 0], starts)
        else:
            p = np.exp(scores - scores.max(axis=1, keepdims=True))
            probs[ids, :p.shape[1]] = p/p.sum(axis=1, keepdims=True)
    if not np.isfinite(probs).all():
        raise ValueError("Nonfinite graph output")
    return probs, (h, cache)


def targets(records, balanced=True):
    encoded, scale = [], []
    for row, mass in zip(records, weights(records, balanced), strict=True):
        if row.view.task in RANK:
            n = len(row.view.options)
            observations = np.zeros((n, 3))
            observations[row.answer[0], 0] = 1.
            w = np.full(n, mass)
        else:
            observations = np.eye(3)[list(row.answer)]
            cost = np.ones(len(row.answer))
            if row.view.task in BIO:
                # Split one question's mass between outside and inside, then reserve
                # part of the latter for starts. Short intervals must not disappear.
                labels = np.asarray(row.answer)
                counts = np.bincount(labels, minlength=3)
                masses = np.array([.5, .15, .35]) if counts[2] else np.array([.5, .5, 0.])
                cost = masses[labels]/counts[labels]
            w = mass*cost/cost.sum()
        encoded.append(observations)
        scale.append(w)
    return np.concatenate(encoded), np.concatenate(scale)[:, None]


def loss_grad(graph, model, target, omit=()):
    probs, (h, stack) = forward(graph, model, omit)
    truth, weight = target
    loss = -np.sum(weight*truth*np.log(np.maximum(probs, 1e-300)))
    error = (probs-truth)*weight
    grad = {}
    dh = np.zeros_like(h)
    for task, (ids, _) in graph.by_task.items():
        sites = graph.outputs[ids]
        e = error[ids, :model[task].shape[1]]
        grad[task] = h[sites].T@e
        dh[sites] = e@model[task].T
    if "in" in model:
        for layer in reversed(range(DEPTH)):
            previous, messages = stack[layer]
            dz = dh*(1-h*h)
            identity = f"self{layer}"
            grad[identity] = previous.T@dz
            grad[f"b{layer}"] = dz.sum(axis=0)
            dh = dz@model[identity].T
            for rel, m in messages.items():
                adj = graph.relations[rel]
                part = MESSAGE_SCALE*dz[adj.dst]
                name = f"{layer}.{rel}"
                grad[name] = m.T@part
                adj.backward(part@model[name].T, dh)
            h = previous
        dz = dh*(1-h*h)
        grad["in"] = graph.x.T@dz
        grad["bias"] = dz.sum(axis=0)
    return float(loss), grad


def fit(graph, model, records, epochs, *, balanced=True, omit=()):
    if not records:
        return []
    target = targets(records, balanced)
    first, second, history = {}, {}, []
    for step in range(1, epochs+1):
        loss, grad = loss_grad(graph, model, target, omit)
        if not np.isfinite(loss):
            raise ValueError("Nonfinite loss")
        history.append(loss)
        for k, g in grad.items():
            first[k] = .9*first.get(k, 0.)+.1*g
            second[k] = .999*second.get(k, 0.)+.001*g*g
            update = (first[k]/(1-.9**step))/(np.sqrt(second[k]/(1-.999**step))+1e-8)
            model[k] -= RATE*(update + DECAY*model[k])
    return history
