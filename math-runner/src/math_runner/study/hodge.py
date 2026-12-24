"""Weighted edge flows for each topic, with separate reader and model graphs."""
from __future__ import annotations

from collections import defaultdict
from itertools import combinations
from math import ceil, fsum, log, sqrt
from random import Random

from .design import AXES
from .feedback import RELATIVE
from .numeric import dot, sigmoid, solve


def _add(edges, i, j, vote):
    # Standardize orientation once. Stored triples are lower-id wins, higher-id wins, ties.
    if vote not in ("a", "b", "tie"):
        return
    low, high = sorted((i, j))
    outcome = 2 if vote == "tie" else int((i if vote == "a" else j) == high)
    edges.setdefault((low, high), [0, 0, 0])[outcome] += 1


def _basis(vectors):
    """Orthonormalize in whitened edge coordinates, dropping dependent boundaries."""
    q = []
    for row in vectors:
        for v in q:
            coef = dot(row, v)
            row = [a-coef*b for a,b in zip(row, v)]
        norm = sqrt(dot(row,row))
        if norm > 1e-10:
            q.append([x/norm for x in row])
    return q


def _components(n, edges):
    adj = [set() for _ in range(n)]
    for i,j in edges:
        adj[i].add(j)
        adj[j].add(i)
    groups = []
    todo = set(range(n))
    while todo:
        queue = [min(todo)]
        group = []
        while queue:
            i = queue.pop()
            if i in todo:
                todo.remove(i)
                group.append(i)
                queue.extend(adj[i])
        groups.append(sorted(group))
    return groups


def _fit(n, pairs, w, y, groups):
    # Ground one vertex per component, then center. Isolates have no score.
    laplacian = [[0.0]*n for _ in range(n)]
    rhs = [0.0]*n
    for (i,j), weight, value in zip(pairs,w,y):
        laplacian[i][i] += weight
        laplacian[j][j] += weight
        laplacian[i][j] -= weight
        laplacian[j][i] -= weight
        rhs[i] += weight*value
        rhs[j] -= weight*value
    scores = [None]*n
    for group in groups:
        if len(group) < 2:
            continue
        free = group[1:]
        fitted = [0.0]+solve([[laplacian[i][j] for j in free] for i in free],
                             [rhs[i] for i in free])
        offset = fsum(fitted)/len(group)
        for i, value in zip(group,fitted):
            scores[i] = value-offset
    return scores


def _flow(wins, losses, ties):
    return log((2*wins+ties+1)/(2*losses+ties+1))


def _null(edges, pairs, scores, gradient, samples, seed, rho):
    """Plug-in scalar null. Keep observed missingness, tie counts and effective edge sizes."""
    rng = Random(seed)
    template = []
    for i,j in pairs:
        a,b,t = edges[i,j]
        size = a+b
        scale = sqrt(size+t)
        template.append((size, sigmoid(scores[i]-scores[j]),
                         [scale*_flow(k,size-k,t) for k in range(size+1)]))
    ratios = []
    for _ in range(samples):
        y = [levels[sum(rng.random() < p for _ in range(n))] for n,p,levels in template]
        total = dot(y,y)
        if total > 1e-14:
            explained = fsum(dot(row,y)**2 for row in gradient)
            ratios.append(max(0.0, 1-explained/total))
    if not ratios:
        return None
    ratios.sort()
    q95 = ratios[ceil(.95*len(ratios))-1]
    return {"draws": samples, "nonzero_draws": len(ratios), "seed": seed, "q95": q95,
            "tail_fraction": (1+sum(x >= rho-1e-12 for x in ratios))/(1+len(ratios)),
            "above_q95": rho > q95+1e-12}


def decompose(n, edges, samples=499, seed=0):
    """Edges keyed by (i,j) with i<j. Ties each contribute half a win per side."""
    if type(samples) is not int or not 0 <= samples <= 5000:
        raise ValueError("Choose 0 to 5000 null draws")
    if not 1 <= n <= 13 or any(not 0 <= i < j < n or len(v) != 3 or
                               any(type(k) is not int or k < 0 for k in v) or not 0 < sum(v) <= 100
                               for (i,j),v in edges.items()):
        raise ValueError("Invalid comparison graph")
    pairs = sorted(edges)
    groups = _components(n, pairs)
    weights = [sum(edges[e]) for e in pairs]
    roots = [sqrt(w) for w in weights]
    y = [_flow(*edges[e]) for e in pairs]
    white = [v*r for v,r in zip(y,roots)]
    scores = _fit(n,pairs,weights,y,groups)
    grad = _basis([[scale*((vertex==i)-(vertex==j)) for (i,j),scale in zip(pairs,roots)]
                   for vertex in range(n)])
    boundaries, triangles, strict = [], [], []
    index = {pair: k for k,pair in enumerate(pairs)}
    for i,j,k in combinations(range(n),3):
        oriented = ((i,j), (j,k), (i,k))
        if not all(e in index for e in oriented):
            continue
        row = [0.0]*len(pairs)
        signs = []
        for e, sign in zip(oriented, (1,1,-1)):
            h = index[e]
            row[h] = sign/roots[h]
            signs.append(sign*y[h])
        if min(signs) > 0 or max(signs) < 0:
            strict.append([i,j,k])
        boundaries.append(row)
        triangles.append({"vertices": [i,j,k], "circulation": fsum(signs)})
    curl = _basis(boundaries)
    residual = [v-(scores[i]-scores[j]) for (i,j),v in zip(pairs,y)]
    energy = dot(white,white)
    error = fsum(w*r*r for w,r in zip(weights,residual))
    local = min(error, fsum(dot(q,white)**2 for q in curl))
    cycles = len(pairs)-len(grad)
    status = ("no_edges" if not pairs else "acyclic_design" if not cycles
              else "zero_flow" if energy < 1e-14 else "measured")
    rho = error/energy if status == "measured" else None
    null = _null(edges,pairs,scores,grad,samples,seed,rho) if rho is not None and samples else None
    return {
        "status": status, "edges": len(edges), "components": groups,
        "connected": len(groups)==1, "scores_within_components": scores,
        "cycle_dimension": cycles, "triangle_rank": len(curl),
        "harmonic_dimension": cycles-len(curl),
        "energy": {"total": energy, "gradient": max(0.0,energy-error), "curl": local,
                   "harmonic": max(0.0,error-local)},
        "rho": rho, "scalar_null": null, "strict_triangle_cycles": strict,
        "triangles": triangles,
        "edge_flows": [{"pair": [i,j], "votes": edges[i,j], "flow": v, "residual": diff}
                       for (i,j),v,diff in zip(pairs,y,residual)],
    }


def hodge(reports, reader=None, samples=499, seed=20261223):
    topics = []
    for topic, report in enumerate(reports):
        n = len(report["passage_sha256"])
        graphs = {axis: {} for axis in AXES}
        for packet, responses in zip(report["packets"], report["results"]):
            for key, meta in packet["labels"].items():
                # Pair presentations are reversed, repeats are not independent documents.
                if meta.get("repeat") == 0:
                    _add(graphs[meta["axis"]], meta["a"], meta["b"], responses[key]["choice"])
        base = seed ^ int(report["request_sha256"][:12], 16)
        out = {"topic": topic, "axes": {
            axis: decompose(n, graphs[axis], samples, base+i) for i,axis in enumerate(AXES)}}
        if reader is not None:
            edges = {}
            for r in reader["rows"]:
                if r["topic"] == topic and r["choice"] in RELATIVE:
                    _add(edges,r["a"],r["b"],r["choice"].lower())
            out["reader"] = decompose(n,edges,samples,base+len(AXES))
        topics.append(out)
    return {"model_round": 0, "orientations_per_pair": 2, "topics": topics,
            "null": "conditional_on_observed_ties_and_coverage"}
