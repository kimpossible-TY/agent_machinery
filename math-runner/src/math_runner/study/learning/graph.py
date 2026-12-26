"""Build disjoint typed graphs from blind views. No original labels or node IDs are accepted."""
from __future__ import annotations

from collections import Counter, defaultdict
from functools import lru_cache
from math import log1p

import numpy as np

from .examples import BIO, MASK, TASKS, View, word

GROUPS = {
    "math": ("previous", "next", "component", "repeat"),
    "discourse": ("context",),
    "visual": ("layout",),
}
RELATIONS = sum(GROUPS.values(), ())
SIGNS = tuple(map(word, ("+", "-", "−")))
STOPS = set(map(word, ("=", "+", "-", "−", ",")))
PUNCT = STOPS | set(map(word, ("_", "^", ".", "(", ")", "/", ":", "*", "[", "]")))
WIDTH = len(TASKS)+24


def dice(a, b):
    return 2*sum((Counter(a) & Counter(b)).values())/(len(a)+len(b))


def changes_sign(a, b):
    return int(bool(a and b and a[0] in SIGNS and b[0] in SIGNS and
                    (a[0] == SIGNS[0]) != (b[0] == SIGNS[0]) and a[1:] == b[1:]))


@lru_cache(maxsize=4096)
def spelling(token):
    if token is None or token == MASK:
        return (0.,)*8
    # Tokens are hashes of a single whitelisted spelling, never hashes of an occurrence.
    value = int(token[:4], 16)
    return tuple(0.35 if value & (1 << i) else -0.35 for i in range(8))


def _features(task, role, token=None, *, position=0., repeat=1, length=1, similarity=0.,
              change=0, prior=False, after=False):
    return (*[float(task == label) for label in TASKS],
            float(role == "query"), float(role == "candidate"), float(role == "leaf"),
            float(role == "layout"), float(role == "expression"), float(token == MASK),
            float(token in PUNCT), float(token in SIGNS), float(prior), float(after),
            position, log1p(repeat)/3, log1p(length)/4, similarity, float(change), 1.,
            *spelling(token))


class Builder:
    def __init__(self):
        self.x = []
        self.edges = {k: [] for k in RELATIONS}
        self.outputs = []
        self.offsets = [0]
        self.tasks = []

    def node(self, *args, **kwargs):
        self.x.append(_features(*args, **kwargs))
        return len(self.x)-1

    def add(self, v):
        if type(v) is not View:
            raise ValueError("The encoder accepts only blind views")
        task = v.task
        self.tasks.append(task)
        context = "context" if task in ("reference", "annotation") else "component"
        edges = self.edges
        def sequence(tokens, parent=None, channel="component"):
            ids = []
            previous = {}
            counts = Counter(tokens)
            for i, token in enumerate(tokens):
                k = self.node(task, "leaf", token, position=i/max(1, len(tokens)-1),
                              repeat=counts[token], length=len(tokens),
                              prior=i == 0 or tokens[i-1] in STOPS,
                              after=i == len(tokens)-1 or tokens[i+1] in STOPS)
                if parent is not None:
                    edges[channel].append((k, parent))
                if i:
                    edges["previous"].append((ids[-1], k))
                    edges["next"].append((k, ids[-1]))
                if token in previous:
                    edges["repeat"].extend(((previous[token], k), (k, previous[token])))
                previous[token] = k
                ids.append(k)
            return ids

        if task in BIO:
            ids = sequence(v.query)
            self.outputs.extend(ids)
            # Syntax ranges come from the stripped expression tree, never authored mark ranges.
            for a, b in v.expressions:
                expr = self.node(task, "expression", length=b-a)
                for i in ids[a:b]:
                    edges["component"].extend(((i, expr), (expr, i)))
            locations = defaultdict(list)
            aligned = any(v.align)
            for i, row, col in zip(ids, v.rows, v.align, strict=True):
                locations["row", row].append(i)
                if aligned:
                    locations["alignment", col].append(i)
            for members in locations.values():
                box = self.node(task, "layout", length=len(members))
                for i in members:
                    edges["layout"].extend(((i, box), (box, i)))
        else:
            root = self.node(task, "query", length=len(v.query))
            mentioned = defaultdict(list)
            for k, token in zip(sequence(v.query, root, context), v.query, strict=True):
                mentioned[token].append(k)
            for option in v.options:
                # Options are isolated siblings. There is no option-index feature or successor edge.
                key = self.node(task, "candidate", option[0], length=len(option),
                                similarity=dice(v.query, option), change=changes_sign(v.query, option))
                self.outputs.append(key)
                edges[context].append((root, key))
                sequence(option, key)
                for token in sorted(set(option) & mentioned.keys()):
                    for match in mentioned[token]:
                        edges["repeat"].append((match, key))
        self.offsets.append(len(self.outputs))


class Relation:
    """Compact row-normalized adjacency. The adjoint reuses the original destination degrees."""

    def __init__(self, pairs):
        src, dst = np.asarray(sorted(pairs, key=lambda p: p[1]), dtype=np.int32).T
        self.src = src
        self.dst, self.starts, counts = np.unique(dst, return_index=True, return_counts=True)
        self.scale = 1.0/counts[:, None]
        reverse = np.argsort(src, kind="stable")
        self.origins, self.back = np.unique(src[reverse], return_index=True)
        self.ordered = np.repeat(np.arange(len(counts)), counts)[reverse]

    def aggregate(self, x):
        return np.add.reduceat(x[self.src], self.starts, axis=0)*self.scale

    def backward(self, gradients, contribution):
        contribution[self.origins] += np.add.reduceat((gradients*self.scale)[self.ordered], self.back, axis=0)


class Graph:
    def __init__(self, views):
        builder = Builder()
        for view in views:
            builder.add(view)
        self.x = np.asarray(builder.x, dtype=np.float64).reshape(-1, WIDTH)
        self.tasks = tuple(builder.tasks)
        self.outputs = np.asarray(builder.outputs, dtype=np.int32)
        self.offsets = np.asarray(builder.offsets, dtype=np.int32)
        self.by_task = {}
        for task in TASKS:
            ranges = [(int(a), int(b)) for i, (a, b) in enumerate(zip(self.offsets, self.offsets[1:]))
                      if self.tasks[i] == task]
            if ranges:
                ids = np.concatenate([np.arange(a, b) for a, b in ranges])
                self.by_task[task] = (ids, np.cumsum([0]+[b-a for a, b in ranges])[:-1])
        self.relations = {k: Relation(pairs) for k, pairs in builder.edges.items() if pairs}
        self.sizes = {"nodes": len(self.x), "readouts": len(self.outputs), "questions": len(self.tasks),
                      "relations": {key: len(items) for key, items in builder.edges.items()}}
