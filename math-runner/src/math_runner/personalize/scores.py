"""An opt-in sensitivity calculation from replayable first readings."""
from __future__ import annotations

from collections import Counter
from pathlib import Path
import re

from ..study import corpus
from ..study.active import local, model, trials
from ..study.corpus.verify import require
from ..study.files import digest


def transport(observations, family):
    """Replay each complete ledger from scratch. Never load arbitrary weights.

    These are new, exploratory estimates at this editing site. No update is
    written back to a study, a gate, a worker, or a shared reader profile.
    """
    require(isinstance(observations, list) and len(observations) <= 12, "Too many study ledgers")
    pins, examples, seen = [], [], set()
    w, counts, totals = model.PRIOR, Counter(), Counter()
    partial = excluded = 0
    for path, pin in observations:
        path = corpus._directory(Path(path)).resolve()
        ctx, data = trials.replay(path, pin, trials.UPDATE, "reader")
        _, plan, review = ctx
        groups = trials.groups(plan, review)
        entries = {e["article"]["family"]: e for e in plan["spec"]["entries"]}
        pins.append([str(path), pin])
        for row in data["state"]["history"]:
            key = row["family"]
            require(key.casefold() != family.casefold(), "Use a fresh topic outside the evidence")
            require(row["events_sha256"] not in seen, "Overlapping or repeated observations")
            seen.add(row["events_sha256"])
            examples.append(entries[key])
            if not row["axes_used"]:
                excluded += 1
                continue
            card, = [c for c in groups[key] if c["id"] == row["action"]]
            w = model.update(w, card, row["effort"])
            if row["axes_used"] == 2:
                counts[card["operation"]] += 1
                totals[card["operation"]] += sum(model.LABELS.index(x) for x in row["effort"].values())
            else:
                partial += 1
    if examples:
        local.validate_pool({"format": local.POOL, "entries": examples})
    return w, {"observations": pins, "support": dict(counts), "complete": sum(counts.values()),
               "burden_quarters": dict(totals), "partial": partial, "excluded": excluded,
               "posterior_sha256": digest(w),
               "outcome": "optional_effort", "transfer": "exploratory_html_to_typst",
               "policy": model.POLICY, "implicit_labels": False, "reader_identified": False}


def designs(raw, spec, proofs):
    """PDF text extraction measures length. Intervening paragraphs remain a source proxy."""
    from .render import distinct
    lines = raw.decode().split("\n")[spec["premise"]:spec["at"] - 1]
    window = "\n".join(line.rstrip() for line in lines
                       if not line.lstrip().startswith("//") and line.strip() != "#paragraph_tab").strip()
    between = len(re.split(r"\n[ \t]*\n+", window)) if window else 0
    counts = {key: pair["light"]["visual"]["extracted_characters"]
              for key, pair in proofs.items() if distinct(pair)}
    result = {}
    for op in proofs:
        if op not in counts or "original" not in counts:
            result[op] = None
            continue
        extra = max(0, counts[op] - counts["original"])
        result[op] = {"id": op, "family": spec["family"], "operation": op,
                      "load": min(1., counts["original"] / 900), "distance": min(1., between / 3),
                      "extra": min(1., extra / 60), "added_characters": extra,
                      "extracted_characters": counts[op], "length_basis": "pdf_text_without_whitespace",
                      "intervening_paragraphs": between, "distance_basis": "source_paragraph_proxy"}
    return result


def evaluate(w, evidence, designs, gates):
    # The study adapter also serves a scheduler. Its time input is unused for utility.
    actions = [model.prepare(dict(row, seconds=1)) for key, row in designs.items()
               if row is not None and gates[key]["ok"]]
    verdict = model.recommend(w, actions, evidence["support"])
    base = next((a for a in actions if a["id"] == "original"), None)
    # The frozen model has positive and negative signs but no exact zero.
    # A floor response in every arm can otherwise suggest a spurious gain.
    # The empirical direction can veto a suggestion. It never supplies a gain.
    counts = evidence["support"]
    totals = evidence["burden_quarters"]
    eligible = []
    verdict["model_only_choice"] = verdict["choice"]
    for row in verdict["comparisons"]:
        alt = next(a for a in actions if a["id"] == row["id"])
        row["prior"] = model.delta(model.PRIOR, alt, base, model.POLICY["uncertainty_penalty"])
        kind = row["operation"]
        gap = None
        if kind != "original" and row["supported"]:
            n, m = counts["original"], counts[kind]
            gap = (totals["original"] * m - totals[kind] * n) / (4 * n * m)
            if gap > 0 and row["lower"] > model.POLICY["min_gain"]:
                eligible.append(row)
        row["reported_gap"] = gap
    if verdict["status"] == "review_candidate":
        if eligible:
            verdict["choice"] = max(eligible, key=lambda r: r["lower"])["id"]
        else:
            verdict.update(status="keep_original", choice="original", reason="no_observed_advantage")
    return verdict
