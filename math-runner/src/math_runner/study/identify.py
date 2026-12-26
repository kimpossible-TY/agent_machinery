"""Structural identifiability of a quadratic pairwise model."""
from __future__ import annotations

import math

from .design import AXES, design, features
from .feedback import RELATIVE
from .numeric import spectrum

NAMES = (*AXES, *(f"{a}^2" for a in AXES),
         *(f"{AXES[i]}*{AXES[j]}" for i,j in ((0,1), (0,2), (1,2))))


def _summary(points, edges):
    grouped = []
    for pts, pairs in zip(points, edges, strict=True):
        fs = [features(x) for x in pts]
        grouped.append([[a-b for a,b in zip(fs[i],fs[j])] for i,j in pairs])
    pooled = spectrum([row for rows in grouped for row in rows], NAMES)
    pooled["rank_by_topic"] = [spectrum(rows, NAMES)["rank"] for rows in grouped]
    return pooled


def _design(points, reader):
    plan = design()
    result = {"designed_edges": _summary(points, [plan["pairs"]]*len(points))}
    if reader is not None:
        for name, levels in (("reader_including_ties", RELATIVE), ("reader_strict", ("A","B"))):
            edges = [[] for _ in points]
            for r in reader["rows"]:
                if r["choice"] in levels:
                    edges[r["topic"]].append((r["a"],r["b"]))
            result[name] = _summary(points, edges)
    return result


def identify(reports, reader=None, coordinates=None):
    plan = design()
    nominal = _design([plan["points"]]*len(reports), reader)
    result = {"feature_order": NAMES, "nominal": nominal, "measured": None,
              "adoption_threshold_identified": False}
    if coordinates is None:
        return result
    # Coordinates are external observations bound to each individual passage,
    # never assumed equal to the settings used to generate that passage.
    if (not isinstance(coordinates, dict) or coordinates.get("axes") != list(AXES)
            or not isinstance(coordinates.get("source"), str) or not coordinates["source"].strip()
            or not isinstance(coordinates.get("by_passage"), dict)):
        raise ValueError("Coordinates require source, axes in design order and by_passage")
    by_id = coordinates["by_passage"]
    expected = {sha for r in reports for sha in r["passage_sha256"]}
    if by_id.keys() != expected or any(
        not isinstance(v, list) or len(v) != 3 or
        any(type(x) not in (int, float) or not -1 <= x <= 1 or not math.isfinite(x) for x in v)
        for v in by_id.values()
    ):
        raise ValueError("Supply exactly three finite [-1,1] coordinates per passage hash")
    points = [[by_id[k] for k in r["passage_sha256"]] for r in reports]
    result["measured"] = {"source": coordinates["source"], **_design(points, reader)}
    return result
