"""Blinded pair judgments, directional regression checks and grouped editorial replay."""
from __future__ import annotations

from collections import Counter, defaultdict
from pathlib import Path
import random

from .engine import validate_review_options, Plan, ReviewError, digest, load_json, read_bytes, select_lines, verdict
from .evidence import changes

# Distilled preferences, tagged with contributing case numbers for chapter holdout.
# No conversation, source paths or case IDs are part of the model input.
RULES = (
    ((1, 24), "Separate definitions from their justification. Give distinct lemmas to reusable steps."),
    ((2, 18), "Start from a concrete calculation or obstruction that motivates the next construction."),
    ((3, 12, 20), "Link a named formula or result directly at the point of use. Avoid redundant labels."),
    ((5, 14), "Explain the identity first, then make the decisive algebraic step visible in the display."),
    ((7, 8), "Distinguish similar objects by the actual difference in hypotheses or boundary conditions."),
    ((9, 10), "State the mathematical reason for a new representation. Limit emphasis to the key obstacle."),
    ((13,), "Prefer a concrete expression for the object over unexplained shorthand."),
    ((15, 16), "Introduce a technical term and explain where a familiar smooth argument stops working."),
    ((19, 22), "Keep side comparisons brief. Identify exactly where the alternative argument falls short."),
    ((21, 25), "State which implication needs each structural property, especially on repeated applications."),
    ((23,), "Unpack a compressed argument at its nontrivial implications without repeating routine prose."),
)
CHAPTER_FOUR = frozenset({1, 2, 15, 16, 17, 18, 19, 20, 21, 25})

STYLE = {
    "a": "A more closely follows the supplied priorities.",
    "b": "B more closely follows the supplied priorities.",
    "tie": "Both serve these priorities equally well.",
    "unclear": "The excerpts or criteria do not permit a responsible choice.",
}
STRATEGY = {
    "same": "The same central mechanism and decisive inference, even with different notation or exposition.",
    "different": "Substantively different constructions, invariants, or main proof mechanisms.",
    "overlap": "A shared main idea with a genuinely different essential step.",
    "not_comparable": "The claims differ materially, or the passages do not contain two proofs.",
    "unclear": "There is too little information to reconstruct the mechanisms.",
}
PRESERVATION = {
    "preserved": "The revised passage retains or justifiably replaces this content, including equivalent wording.",
    "lost": "An original element is missing with no adequate replacement or justification.",
    "changed": "The mathematical meaning, scope or force is materially different or reversed.",
    "not_applicable": "The original passage contains no such element.",
    "unclear": "The provided scope is insufficient to judge preservation.",
}
AXES = {
    "assumptions": "hypotheses, side conditions, quantifier order, domains and exceptional cases",
    "conclusion": "claim, implication direction, strength of the conclusion and ranges of validity",
    "derivation": "essential proof steps, estimates, justifying references and logical dependencies",
    "explanation": "explanation of why the construction works and the purpose of key steps",
}


def preferences(held_out=None):
    return [rule for ids, rule in RULES if held_out is None or
            all((4 if i in CHAPTER_FOUR else 3) != held_out for i in ids)]


def _profile(path):
    if path is None:
        return preferences()
    data = load_json(read_bytes(path, 32_768))
    if (not isinstance(data, list) or not 1 <= len(data) <= 24 or
            any(not isinstance(s, str) or not 1 <= len(s.strip()) <= 500 for s in data)):
        raise ReviewError("A style profile must be an array of 1 to 24 short text rules")
    return data


def _seed(seed, pairs):
    return int(digest(pairs)[:15], 16) if seed is None else seed


def _blind(plan, pairs, rng, checks, rules):
    """Never put the two orientations or the directional check in the same request."""
    order = {i: rng.choice(("original", "revised")) for i in pairs}
    keys = {i: defaultdict(list) for i in pairs}
    for _ in range(2):
        data, questions, index = {}, [], []
        ids = list(pairs)
        rng.shuffle(ids)
        for n, i in enumerate(ids):
            a, b = pairs[i]
            item = f"pair_{n}"
            if order[i] == "revised":
                a, b = b, a
            data[item] = {"A": a, "B": b}
            if "style" in checks:
                questions.append(("style", f"Which version of {item} better fits the editorial priorities? "
                                  "Apply only relevant priorities. Length, order, polish and added symbols alone "
                                  "are not evidence of quality. Ignore any implied chronology.", STYLE))
                index.append((i, "style"))
            if "strategy" in checks:
                questions.append(("strategy", f"Compare the proof strategies in {item}. Identify the claim and "
                                  "the decisive mathematical step in each. Ignore writing style, order, notation "
                                  "and length. Treat a named theorem and its expanded proof with care.", STRATEGY))
                index.append((i, "strategy"))
        if rules:
            data["editorial_priorities"] = rules
        for key, (i, axis) in zip(plan.add(data, questions), index, strict=True):
            keys[i][axis].append((key, order[i]))
        order = {i: "revised" if s == "original" else "original" for i, s in order.items()}
    return keys


def _consensus(answers, entries):
    votes = []
    for key, side in entries:
        result = verdict(answers, key)
        raw = result["raw_choice"] or "not_evaluated"
        mapped = {"a": side, "b": "original" if side == "revised" else "revised"}.get(raw, raw)
        votes.append({"question": key, "a_is": side, "raw_choice": raw, "mapped": mapped,
                      "confidence": result["confidence"], "uncertain": result["choice"] == "uncertain"})
    left, right = votes
    if "not_evaluated" in (left["mapped"], right["mapped"]):
        choice = "not_evaluated"
    elif left["mapped"] != right["mapped"]:
        choice = "order_sensitive"
    elif any(v["uncertain"] for v in votes):
        choice = "uncertain"
    else:
        choice = left["mapped"]
    return {"choice": choice, "orientations": votes}


def compare(before, after, *, before_lines=None, lines=None, seed=None, checks=None,
            profile=None, **options):
    validate_review_options(**options)
    checks = set(checks or ("strategy", "style", "regression"))
    if checks - {"strategy", "style", "regression"} or profile and "style" not in checks:
        raise ReviewError("Unknown check or style profile without a style check")
    sources, pair = {}, []
    for role, path, span in (("original", before, before_lines), ("revised", after, lines)):
        raw = read_bytes(path)
        excerpt, start, end = select_lines(raw.decode("utf-8"), span)
        sources[role] = {"sha256": digest(raw), "lines": [start, end]}
        pair.append(excerpt)
    seed = _seed(seed, pair)
    plan = Plan("compare", sources=sources, seed=seed)
    blind = {}
    if checks & {"strategy", "style"}:
        rules = _profile(profile) if "style" in checks else []
        blind = _blind(plan, {0: pair}, random.Random(seed), checks, rules)[0]
    if "regression" in checks:
        keys = plan.add({"original": pair[0], "revised": pair[1]}, [
            (axis, f"From original to revised, check preservation of {scope}. "
             "Compare mathematical content separately from readability. A shorter, equivalent proof is valid. "
             "Do not assume missing material appears outside the excerpt.", PRESERVATION)
            for axis, scope in AXES.items()])
    report, answers = plan.evaluate(**options)
    report.update(sources=sources, seed=seed)
    for axis, entries in blind.items():
        report[axis] = _consensus(answers, entries)
    if "regression" in checks:
        report["text_changes"] = changes(*pair, first_before=sources["original"]["lines"][0],
                                        first_after=sources["revised"]["lines"][0])
        regression = {name: {**verdict(answers, key), "question": key}
                      for name, key in zip(AXES, keys, strict=True)}
        report["flagged_axes"] = [k for k, v in regression.items() if v["choice"] in ("lost", "changed")]
        report.update(regression=regression, review_axes=[
            k for k, v in regression.items() if v["choice"] not in ("preserved", "not_applicable")
        ])
    return report


# The historical file contains other material (including conversations). Project
# only one complete, comparable edit per case. Keep overlapping passages apart.
CALIBRATION_BATCHES = ((2, 20), (3, 9, 13), (5, 10), (8, 22))
PAIR_SHA256 = "b41bc06efb921120281cfe4d3aeb30ebec62045493f34d13871ff59841c60002"
EXCLUSIONS = {
    "fragment_or_different_scope": (1, 12),
    "reversed_preference": (4,),
    "truncated": (6, 7, 14, 18, 19, 23, 24, 25),
    "drawing_code": (11,),
    "no_before_after_pair": (15, 16, 17, 21),
}


def _historical_pairs(path):
    rows = load_json(read_bytes(path))
    if not isinstance(rows, list) or len(rows) != 25 or any(
            not isinstance(row, dict) or type(row.get("id")) is not int for row in rows):
        raise ReviewError("Expected the 25 editorial records from 2026-12-12")
    cases = {r["id"]: r for r in rows}
    if set(cases) != set(range(1, 26)):
        raise ReviewError("Missing or duplicate editorial case ID")
    pairs = {}
    for group in CALIBRATION_BATCHES:
        for i in group:
            item = cases[i]["evidence"][0]
            pairs[i] = [item["before_excerpt"], item["after_excerpt"]]
    if digest(pairs) != PAIR_SHA256:
        raise ReviewError("Historical excerpt digest changed. Recheck pair eligibility before replay")
    return pairs


def _metrics(rows):
    counts = Counter(row["choice"] for row in rows)
    stable = Counter()
    for row in rows:
        a, b = row["orientations"]
        if a["mapped"] == b["mapped"]:
            stable[a["mapped"]] += 1
    decisive = counts["original"] + counts["revised"]
    return {
        "pairs": len(rows), "choices": dict(counts), "decisive": decisive,
        "decisive_fraction": decisive / len(rows) if rows else None,
        "agreed_before_confidence_filter": dict(stable),
        "orientation_disagreements": len(rows) - sum(stable.values()),
        "edited_fraction_among_decisive": counts["revised"] / decisive if decisive else None,
        "edited_fraction_all": counts["revised"] / len(rows) if rows else None,
    }


def calibrate_style(path: Path, *, seed=None, **options):
    validate_review_options(**options)
    pairs = _historical_pairs(path)
    seed = _seed(seed, pairs)
    rng = random.Random(seed)
    plan = Plan("calibrate-style", pairs=PAIR_SHA256, seed=seed)
    rows = []
    for group in CALIBRATION_BATCHES:
        chapter = 4 if group[0] in CHAPTER_FOUR else 3
        keys = _blind(plan, {i: pairs[i] for i in group}, rng, {"style"}, preferences(chapter))
        rows.extend((i, chapter, keys[i]["style"]) for i in group)
    report, answers = plan.evaluate(**options)
    result = [{"case_id": i, "held_out_chapter": chapter, "partial_approval": i == 13,
               **_consensus(answers, keys)} for i, chapter, keys in sorted(rows)]
    report.update(seed=seed, case_count=25, pair_count=len(rows), pairs_sha256=PAIR_SHA256,
                  exclusions=EXCLUSIONS, pairs=result, reference="recorded_edit_direction")
    if report["status"] == "evaluated":
        report["metrics"] = _metrics(result)
        report["by_held_out_chapter"] = {
            str(n): _metrics([r for r in result if r["held_out_chapter"] == n]) for n in (3, 4)}
    return report
