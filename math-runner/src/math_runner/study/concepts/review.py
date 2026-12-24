"""Small blind probes and replayable concept interventions, without training or manuscript edits."""
from __future__ import annotations

import re

from ..corpus.verify import require
from ..files import digest
from ..learning.examples import View, word
from . import assess, bottleneck, study
from .evidence import AXES, LEXICAL, TASKS, lexical

PROBE = "math-concept-probe-v1"
TEST = "math-concept-test-v1"
EDIT = "math-concept-edit-v1"


def _tokens(seq):
    require(isinstance(seq, list) and 0 < len(seq) <= 128 and
            all(isinstance(t, str) and 0 < len(t) <= 80 and t.strip() == t for t in seq),
            "Choose a nonempty array of visible tokens")
    return tuple(map(word, seq))


def probe(bundle, model):
    require(set(bundle) == {"questions"} and isinstance(bundle["questions"], list)
            and 0 < len(bundle["questions"]) <= 64, "Supply 1 to 64 new unlabeled questions")
    ids, views = [], []
    for item in bundle["questions"]:
        require(set(item) == {"id", "task", "query", "options"} and item["task"] in TASKS and
                item["task"] in model["rankers"], "Expected visible text and candidates only")
        key = item["id"]
        require(isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", key) and key not in ids,
                "Use distinct short question identifiers")
        require(isinstance(item["options"], list) and 2 <= len(item["options"]) <= 12, "Use 2–12 options")
        view = View(item["task"], _tokens(item["query"]), tuple(map(_tokens, item["options"])))
        require(len(set(view.options)) == len(view.options), "Repeated candidate")
        ids.append(key)
        views.append(view)
    batch = study.infer(views, model)["sqrt"]
    rows = []
    for key, view, result in zip(ids, views, batch, strict=True):
        ranker = model["rankers"][view.task]["sqrt"]
        pred = bottleneck.predict(result["bits"], ranker)
        tokens = lexical(view)
        observed = [[int(bool(matches[k])) if k in matches else None for k in AXES] for matches in tokens]
        use_visible = assess.corrected(result["bits"], observed, LEXICAL)
        rows.append({"case": key, "task": view.task, "input": view.signature(),
                     "candidate_order": digest(view.options), "evidence": {"method": "supplied_tokens_only",
                     "matches": tokens, "missing_source": ["C9", "C12", "C21"]},
                     "observed": observed, "concepts": result["bits"], "concept_uncertainty": result["uncertainty"],
                     "ranker": ranker, "contributions": pred["contributions"],
                     "estimates": {"sqrt": pred["probabilities"],
                                   "use_visible": bottleneck.predict(use_visible, ranker)["probabilities"],
                                   "lexical": bottleneck.predict(observed, ranker)["probabilities"]},
                     "repeated_input": view.signature() in model["reserved"]["questions"]})
    return {"trace": rows, "input_sha256": digest(bundle), "split": "unlabeled", "scored": 0}


def edit(report, model, key, axis, values=None, *, note=None, reviewed=False):
    """The case and candidate order are bound to the frozen report. No access to target keys."""
    require(axis in AXES, "Choose a supported concept")
    matches = [r for r in report["trace"] if r["case"] == key]
    require(len(matches) == 1, "Unknown or nonunique question identifier")
    row = matches[0]
    ranker = model["rankers"][row["task"]]["sqrt"]
    require(row["ranker"] == ranker, "Changed score model")
    j = AXES.index(axis)
    bits = row["concepts"]
    require(len(row["observed"]) == len(bits), "Invalid observation count")
    observed = [r[j] for r in row["observed"]]
    if values is None:
        require(not reviewed, "Use explicit values for a reviewed correction")
        edits = {i: v for i, v in enumerate(observed) if v is not None}
        require(edits, "No measured values for this intervention")
        basis = "recorded_measurement"
    else:
        parts = values.split(",")
        require(len(parts) == len(bits) and all(v in ("0", "1", "-") for v in parts),
                "Give one 0, 1 or - per option in its original order")
        edits = {i: int(v) for i, v in enumerate(parts) if v != "-"}
        require(edits, "Select a candidate to intervene on")
        basis = "reported_review" if reviewed else "counterfactual"
    require(note is None or isinstance(note, str) and 0 < len(note.strip()) <= 512, "Invalid review note")
    require(not reviewed or note, "A reviewed intervention needs a short evidence note")
    change = bottleneck.change(bits, ranker, axis, edits)
    require(change["before"]["probabilities"] == row["estimates"]["sqrt"], "Prediction does not reproduce")
    return {"case": key, "task": row["task"], "input": row["input"], "candidate_order": row["candidate_order"],
            "basis": basis, "note": note, "original": bits, "measured_column": observed,
            "changed_cells": sum(bits[i][j] != v for i, v in edits.items()),
            "source_evidence": row["evidence"], **change}
