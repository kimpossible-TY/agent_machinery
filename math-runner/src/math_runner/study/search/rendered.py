"""Read reviewed v0.9 measurements. Do not infer an ink, caption, or candidate from proximity."""
from __future__ import annotations

from math import hypot, isfinite

from .. import visual_search as visual
from .. import visual_steps as steps
from ..files import digest
from .metrics import PT_EPS, cue_metrics

META = {**visual.META, "preference_estimated": False, "behavior_measured": False,
        "causal_effect_measured": False, "algebra_verified": False, "symbol_shapes_verified": False}


def _distance(a, b):
    pages = abs(a["page"] - b["page"])
    p, q = a["box_pt"], b["box_pt"]
    return {"pages_apart": pages, "edge_gap_pt": None if pages else visual._gap(p, q),
            "center_pt": None if pages else hypot(*(x-y for x, y in zip(visual._center(p), visual._center(q)))),
            "overlap": None if pages else visual._overlap(p, q)}


def _crowding(name, choices, terms):
    target = terms[name]
    height = target["box_pt"][3] - target["box_pt"][1]
    gaps = [(k, _distance(target, terms[k])["edge_gap_pt"]) for k in choices]
    local = [(k, d) for k, d in gaps if d is not None]
    closest = min((d for k, d in local), default=None)
    return {"target": name, "rivals_on_page": len(local), "rivals_other_pages": len(gaps)-len(local),
            "nearest_gap_pt": closest, "target_height_pt": height,
            "nearest_gap_heights": None if closest is None else closest/height,
            "within_one_height": sum(d <= height for k, d in local),
            "nearest": sorted(k for k, d in local if abs(d-closest) <= PT_EPS)}


def _group(g, task, terms, ink_min):
    origins, targets = g["origins"], g["targets"]
    counts, choices = g["ink_pixels"], task["candidates"]
    if (set(counts) != set(choices + origins)
            or any(type(n) is not int or n < 0 for n in counts.values())):
        raise ValueError("Invalid site counts")
    metrics = cue_metrics(choices, origins, targets, [k for k, n in counts.items() if n >= ink_min],
                          [k for k, n in counts.items() if 0 < n < ink_min])
    rivals = [k for k in choices if k not in targets]
    if (g["complete"] != metrics["complete"] or sorted(g["other_sites"]) != sorted(rivals)
            or set(g["ambiguous_sites"]) != set(metrics["retained"])-set(targets)
            or set(g["covered"]) != {k for k in origins+targets if counts[k] >= ink_min}):
        raise ValueError("Stored cue coverage disagrees with ink counts")
    # Distinct tasks. For a cancelling pair, measure between the two sites. A
    # single zero term has no partner distance. Its condition stays separate.
    pairs = [(a, b) for a in origins for b in targets]
    if not origins and len(targets) == 2:
        pairs.append(tuple(targets))
    basis = task["basis"]
    return {"step": task["id"], "kind": task["kind"], "form": g["form"], "ink": g["ink"],
            "origins": origins, "targets": targets, "pool": choices, **metrics,
            "correspondences": [{"from": a, "to": b, **_distance(terms[a], terms[b])} for a, b in pairs],
            "basis": basis, "condition_distances": [
                {"from": basis, "to": b, **_distance(terms[basis], terms[b])} for b in targets
            ] if basis else None,
            "crowding": [_crowding(k, rivals, terms) for k in targets]}


def _operations(data, terms):
    ops = data["operations"]
    if (ops["format"] != "math-operation-ink-v1" or ops["minimum_pixels"] != steps.MIN_PIXELS
            or ops["channel_tolerance"] != steps.TOLERANCE or ops["resolution"] != steps.RESOLUTION
            or not 1 <= len(ops["steps"]) <= 32):
        raise ValueError("Unexpected raster settings")
    groups, description, seen = [], [], set()
    for row in ops["steps"]:
        task = {k: row[k] for k in ("id", "kind", "basis", "candidates")}
        task["groups"] = [{k: g[k] for k in ("origins", "targets", "ink", "form")} for g in row["groups"]]
        steps._validate(task, terms)
        if row["id"] in seen:
            raise ValueError("Repeated task")
        seen.add(row["id"])
        description.append(task)
        groups.extend(_group(g, task, terms, ops["minimum_pixels"]) for g in row["groups"])
    if digest(description) != ops["reviewed_steps_sha256"]:
        raise ValueError("Changed operation or candidate set")
    return groups


def _signature(data):
    def endpoint(site):
        return [site["source"], site["word_digest"], site["equation_sha256"]] if site else None
    return digest([data["source_sha256"], data["lines"], {
        link["id"]: [link["mode"], link["role"], endpoint(link["term"]), endpoint(link["note"])]
        for link in data["links"]
    }, {k: v for k, v in data.get("operations", {}).items() if k != "steps"}])


def _projection(link, links):
    """Does an axis from the label center reach the target? This is not a detected leader."""
    target, note = link["term"], link["note"]
    geo = link["geometry"]
    empty = {"axis": None, "miss_pt": None, "other_sites_along_axis": None,
             "closer_by_edge": None, "edge_ties": None, "closer_by_center": None, "connector_observed": None}
    if target["page"] != note["page"] or geo["overlap"]:
        return empty
    box = target["box_pt"]
    x, y = visual._center(note["box_pt"])
    u, v = visual._center(box)
    vertical = abs(y-v) >= abs(x-u)
    axis = "vertical" if vertical else "horizontal"
    along = (x, v) if vertical else (u, y)
    miss = max(0, box[0]-x, x-box[2]) if vertical else max(0, box[1]-y, y-box[3])
    other_boxes = {tuple(r["term"]["box_pt"]) for r in links
                   if r["term"]["page"] == target["page"] and r["term"]["box_pt"] != box}
    edges = [visual._gap(b, note["box_pt"]) - geo["edge_gap_pt"] for b in other_boxes]
    return {**empty, "axis": axis, "miss_pt": miss,
            "closer_by_edge": sum(d < -PT_EPS for d in edges),
            "edge_ties": sum(abs(d) <= PT_EPS for d in edges),
            "other_sites_along_axis": sum(visual._crosses((x, y), along, b) for b in other_boxes),
            "closer_by_center": sum(hypot(x-a, y-b) < geo["center_pt"]-PT_EPS
                                    for a, b in map(visual._center, other_boxes))}


def _describe(data):
    if (data["format"] != visual.FORMAT or data["status"] != "reviewed_links"
            or data["measurement_sha256"] != digest({k: v for k, v in data.items() if k != "measurement_sha256"})
            or not data["links"]):
        raise ValueError("Use intact reviewed v0.9 measurements")
    terms, notes = {}, []
    for link in data["links"]:
        name, term, note = link["id"], link["term"], link["note"]
        if name in terms:
            raise ValueError("Repeated term")
        terms[name] = term
        for endpoint in (term, note):
            if endpoint is None:
                continue
            p, box = endpoint["page"], endpoint["box_pt"]
            if not (type(p) is int and p > 0 and len(box) == 4
                    and all(type(x) in (float, int) and isfinite(x) for x in box)
                    and 0 <= box[0] < box[2] and 0 <= box[1] < box[3]):
                raise ValueError("Bad measured coordinates")
        if note is not None:
            geo = link["geometry"]
            if any(geo[k] != value for k, value in _distance(term, note).items()):
                raise ValueError("Check the note coordinates")
            notes.append({"id": name, "mode": link["mode"], "role": link["role"], **geo})
    linked = {r["id"]: r for r in data["links"]}
    for row in notes:
        row["projection"] = _projection(linked[row["id"]], data["links"])
        row["legacy_competing_terms"] = row["competing_terms"]
        if row["projection"]["closer_by_edge"] is not None:
            row["competing_terms"] = row["projection"]["closer_by_edge"]
            row["advice"] = [v for v in row["advice"] if v != "check_target_identity"]
            if row["competing_terms"]:
                row["advice"].append("check_target_identity")
    return {"measurement_sha256": data["measurement_sha256"], "pdf_sha256": data["pdf_sha256"],
            "source_sha256": data["source_sha256"], "matched_sha256": _signature(data),
            "origin": "rendered", "comparison_tolerance_pt": PT_EPS, "notes": notes,
            "groups": _operations(data, terms) if "operations" in data else []}


def describe(report):
    try:
        return _describe(report.get("visual_search", report))
    except (KeyError, TypeError, IndexError, AttributeError, OverflowError) as exc:
        raise ValueError("Invalid reviewed visual measurements") from exc


def compare(before, after):
    a, b = describe(before), describe(after)
    if a["matched_sha256"] != b["matched_sha256"]:
        raise ValueError("Keep source, linked terms, explanations and reviewed operation specification fixed")
    if a["groups"]:
        steps.compare(before, after)
    elif not a["notes"]:
        raise ValueError("Provide reviewed candidate groups or explanations")
    diffs = []
    for x, y in zip(a["groups"], b["groups"], strict=True):
        diffs.append({"step": x["step"], "targets": x["targets"],
                      **{k: y[k]-x[k] for k in ("missed", "extra", "remaining", "local_reduction_bits",
                                                 "subset_reduction_bits")}})
    by_id = {r["id"]: r for r in b["notes"]}
    notes = []
    for r in a["notes"]:
        s = by_id[r["id"]]
        notes.append({"id": r["id"], **{
            k: s[k]-r[k] if r[k] is not None and s[k] is not None else None
            for k in ("pages_apart", "edge_gap_pt", "intervening_words", "competing_terms")}})
    return {"format": "math-search-comparison-v1", "status": "compared", **META,
            "prior": "uniform_sites_within_reviewed_task", "coverage_rule": "all_required_ink",
            "matching_scope": "linked_sites_and_rendered_words" if a["groups"] else "linked_sites_only",
            "before": a, "after": b, "delta_after_minus_before": {"groups": diffs, "notes": notes}}
