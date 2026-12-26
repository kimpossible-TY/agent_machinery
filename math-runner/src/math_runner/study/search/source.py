"""Source-only graph distances. Scope IDs and declared links are evidence, never blind inputs."""
from __future__ import annotations

from bisect import bisect_left
from collections import Counter, defaultdict
from math import fsum, log2

from .metrics import blocked_design, design, distribution, partition_bits


def _start(node):
    return node["span"]["start"]


def _end(node):
    return node["span"]["end"]


def _contains(outer, inner):
    return _start(outer) <= _start(inner) and _end(inner) <= _end(outer)


def _gap(a, b, starts):
    """Number of complete source math tokens between two disjoint node spans."""
    if _start(a) > _start(b):
        a, b = b, a
    if _end(a) > _start(b):
        return None
    return bisect_left(starts, _start(b)) - bisect_left(starts, _end(a))


def _depth(expressions):
    # Nested expression intervals from the same parser tree form a laminar family.
    ends, peak = [], 0
    for expr in sorted(expressions, key=lambda x: (_start(x), -_end(x))):
        while ends and _start(expr) >= ends[-1]:
            ends.pop()
        if ends and _end(expr) > ends[-1]:
            return None
        ends.append(_end(expr))
        peak = max(peak, len(ends))
    return peak


def _display(eq, parts, unit):
    """Identical spelling is counted only within one equation, with no semantic coreference claim."""
    stream = sorted(parts["symbol"]+parts["operator"], key=_start)
    last, repeats = {}, []
    for j, n in enumerate(stream):
        if n["kind"] == "symbol":
            spelling = n["span"]["sha256"]
            if spelling in last:
                i = last[spelling]
                repeats.append({"from": stream[i]["id"], "to": n["id"], "math_tokens_between": j-i-1})
            last[spelling] = j
    return {"equation": eq, "split": unit["split"], "skip": unit["skip"],
            "collection": unit["collection"], "topic": unit["topic"], "masked_queries": unit["example_count"],
            "tokens": len(stream), "rows": len(parts["row"]), "alignment_points": len(parts["alignment"]),
            "nesting": _depth(parts["expression"]), "repeated_symbols": len(repeats),
            "successive_equal_spellings": repeats}


def _pairs(pairs, nodes, styles, parts, display, active):
    targets = list(dict.fromkeys(b["targets"][0] for b in pairs))
    rows = sorted(parts["row"], key=_start)
    locations = {key: next((i for i, row in enumerate(rows) if _contains(row, nodes[key])), None)
                 for key in targets}
    colors = defaultdict(set)
    for binding in pairs:
        for mark in binding["marks"]:
            colors[binding["targets"][0]].add(styles.get(mark))
    codes = {k: next(iter(v)) if len(v) == 1 else None for k, v in colors.items()}
    complete_style = all(codes.get(k) is not None for k in targets)
    starts = sorted(_start(n) for n in parts["symbol"] + parts["operator"])
    for binding in pairs:
        key, note = binding["targets"][0], binding["caption"]
        rivals = [k for k in targets if k != key]
        row = locations[key]
        caption_row = next((i for i, r in enumerate(rows) if _contains(r, nodes[note])), None)
        distances = [_gap(nodes[k], nodes[key], starts) for k in rivals]
        yield {
            "annotation": note, "term": key, "equation": display["equation"], "collection": display["collection"],
            "split": display["split"], "masked_example": note in active, "origin": "declared",
            "candidates": len(targets), "uniform_prior_bits": log2(len(targets)),
            "caption_gap_tokens": _gap(nodes[key], nodes[note], starts),
            "caption_row_delta": None if row is None or caption_row is None else abs(row-caption_row),
            "nearest_rival_gap_tokens": min(distances) if distances and None not in distances else None,
            "overlapping_rivals": distances.count(None),
            "same_row_rivals": None if None in locations.values() else sum(locations[k] == row for k in rivals),
            "explicit_style_count": sum(codes.get(k) is not None for k in targets),
            "same_style_rivals": sum(codes[k] == codes[key] for k in rivals) if complete_style else None,
            "source_style_partition_bits": partition_bits([codes.get(k) for k in targets]),
        }


def _references(records, nodes):
    starts = sorted(_start(n) for n in nodes.values() if n["kind"] in ("symbol", "operator"))
    para = {p["id"]: i for i, p in enumerate(sorted(
        (n for n in nodes.values() if n["kind"] == "paragraph"), key=_start))}
    for ref in records:
        src, dest = ref["node"], ref["target"]
        scope = ("unresolved" if dest is None else "cross_split" if ref["cross_split"]
                 else "same_file" if dest in nodes else "other_file")
        row = {"reference": src, "scope": scope, "status": ref["status"], "math_tokens_between": None,
               "paragraph_transitions": None, "page_delta": None,
               "declared_matches": None if ref["status"] == "unknown" else len(ref["candidates"])}
        if scope == "same_file":
            a, b = nodes[src], nodes[dest]
            row.update(target=dest, math_tokens_between=_gap(a, b, starts),
                       paragraph_transitions=abs(para[a["paragraph"]] - para[b["paragraph"]]))
        yield row


def inspect_graph(graph, units, refs, active):
    nodes = {n["id"]: n for n in graph["nodes"]}
    parts = defaultdict(lambda: defaultdict(list))
    for n in nodes.values():
        if n["equation"] is not None:
            parts[n["equation"]][n["kind"]].append(n)
    styles = {e["to"]: nodes[e["from"]]["span"]["sha256"] for e in graph["edges"]
              if e["kind"] == "styles" and e["status"] == "specified"}
    direct = defaultdict(list)
    for b in graph["bindings"]:
        if b["direct_pair"]:
            direct[b["equation"]].append(b)
    displays, pairs = [], []
    for n in nodes.values():
        if n["kind"] == "equation" and n["display"]:
            eq = n["id"]
            row = _display(eq, parts[eq], units[eq])
            displays.append(row)
            pairs.extend(_pairs(direct[eq], nodes, styles, parts[eq], row, active))
    # A local footnote or caption can be an observed cue. It does not establish
    # that an intermediate step is justified or that one is missing.
    operations = [{"operation": op["id"], "kind": op["kind"], "evidence": op["evidence"],
                   "row": op.get("row"), "equation": op["equation"],
                   "collection": graph["collection"], "premises": len(op["premises"]),
                   "candidate_premises": len(op["premise_candidates"]),
                   "candidate_reasons": len(op.get("reason_candidates", [])),
                   "reason_status": op.get("reason_status"), "output_count": len(op["outputs"]),
                   "mathematical_validity": op["mathematical_validity"]} for op in graph["operations"]]
    return {"displays": displays, "pairs": pairs, "references": list(_references(refs, nodes)),
            "operations": operations}


DISPLAY_AXES = ("tokens", "rows", "alignment_points", "nesting", "repeated_symbols")
QUERY_AXES = ("candidates", "caption_gap_tokens", "nearest_rival_gap_tokens", "same_row_rivals")


def _mean(rows, name):
    values = [r[name] for r in rows]
    return fsum(values)/len(values) if values and None not in values else None


def summarize(records):
    displays, pairs = records["displays"], records["pairs"]
    operations, refs = records["operations"], records["references"]
    queries = defaultdict(list)
    for row in pairs:
        if row["masked_example"] and row["split"] == "train":
            queries[row["equation"]].append(row)
    training = [eq for eq in displays if eq["split"] == "train"]
    per_equation = [{**eq, **{k: _mean(queries[eq["equation"]], k) for k in (*QUERY_AXES, "same_style_rivals")}}
                    for eq in training if eq["equation"] in queries]
    by_material = {}
    for c in sorted({d["collection"] for d in displays}):
        dd = [d for d in displays if d["collection"] == c]
        pp = [p for p in pairs if p["collection"] == c]
        by_material[c] = {"display_inventory": len(dd), "direct_pairs": len(pp),
                          "masked_examples": sum(d["masked_queries"] for d in dd),
                          "same_spelling_gaps": distribution(
                              r["math_tokens_between"] for d in dd for r in d["successive_equal_spellings"]),
                          **{k: distribution(d[k] for d in dd) for k in DISPLAY_AXES}}
    return {
        "collections": by_material,
        "displays": len(displays), "direct_pairs": len(pairs),
        "binding_stats": {k: distribution(p[k] for p in pairs)
                          for k in (*QUERY_AXES, "caption_row_delta", "same_style_rivals",
                                    "explicit_style_count", "source_style_partition_bits")},
        "binding_overlap_count": sum(p["overlapping_rivals"] > 0 for p in pairs),
        "reference_scope": dict(Counter(r["scope"] for r in refs)),
        "reference_status": dict(Counter(r["status"] for r in refs)),
        "reference_paragraph_transitions": distribution(r["paragraph_transitions"] for r in refs),
        "reference_math_tokens_between": distribution(r["math_tokens_between"] for r in refs),
        "operations": dict(Counter(op["kind"] for op in operations)),
        "cancellation_reasons": dict(Counter(op["reason_status"] for op in operations
                                             if op["kind"] == "cancellation")),
        "groups_without_caption": sum(op["output_count"] == 0 for op in operations if op["kind"] == "group"),
        "with_candidate_premise": sum(op["candidate_premises"] > 0 for op in operations),
        "with_verified_math": sum(op["mathematical_validity"] == "verified" for op in operations),
        "training_design": {
            "unit": "one_row_per_display", "fold": "train", "query_aggregation": "within_display_mean",
            "all_displays": design(training, DISPLAY_AXES),
            "masked_displays": blocked_design(per_equation, (*DISPLAY_AXES, *QUERY_AXES), ("equation", "topic")),
            "with_explicit_style": blocked_design(per_equation, (*DISPLAY_AXES, *QUERY_AXES, "same_style_rivals"),
                                                  ("equation", "topic")),
        },
    }
