"""A fixed link-recovery experiment, independent of authorship, preference and reader policy."""
from __future__ import annotations

from collections import Counter
from pathlib import Path

import numpy as np

from ... import __version__
from .._compat import preserved_code
from ..corpus.verify import require
from ..files import digest, read
from ..learning import data, examples, network
from . import assess, bottleneck, encoder
from .evidence import AXES, TASKS, attach, catalogue

META = {"call_count": 0, "gate_changed": False, "advisory_only": True, "automatic_promotion": False,
        "preference_fitted": False, "behavior_measured": False, "manuscript_compiled": False,
        "mathematics_verified": False}
CHECKPOINT = "math-concept-model-v1"


def protocol():
    here = Path(__file__).resolve().parent
    scope = sorted([*here.glob("*.py"), *(here.parent/"learning").glob("*.py"),
                    *(here.parent/"corpus").glob("*.py"), here.parent/"search/masked.py",
                    here.parent/"files.py", here.parent/"numeric.py"])
    code = preserved_code(digest([(str(p.relative_to(here.parent)), digest(read(p))) for p in scope]))
    return {"format": "math-concept-protocol-v1", "code_sha256": code,
            "runner": __version__, "numpy": np.__version__, "concepts": catalogue(),
            "tasks": list(TASKS), "binary_axes": list(AXES), "seeds": list(encoder.SEEDS),
            "pretext": list(encoder.PRETEXT), "epochs": encoder.EPOCHS,
            "prediction_path": "visible_view_to_binary_concepts_to_conditional_logit",
            "selection_order": list(AXES), "minimum_displays_per_class": encoder.MIN_DISPLAYS,
            "hidden": network.HIDDEN, "probe_l2": encoder.L2, "threshold": .5,
            "fit_weight": "sqrt", "weight_arms": list(bottleneck.WEIGHTS),
            "rank_prior_sd": list(bottleneck.PRIORS), "primary": "topic_mean_top1",
            "selection": "training_design_only", "choice_model": "conditional_logit_observed_concepts",
            "active_rule": "independent_after_each_topic_deletion",
            "test_status": "previously_evaluated_pde3", **META}


def _description(pool, counts, cases):
    return {"clean_displays": len(pool.origins), "eligible": len(cases),
            "coverage": {k: v for k, v in counts.items() if k in TASKS},
            "collections": dict(Counter(c.origin.collection for c in cases)),
            "clean_by_collection": dict(Counter(o.collection for o in pool.origins)),
            "task_by_collection": {t: dict(Counter(c.origin.collection for c in cases if c.view.task == t))
                                   for t in TASKS},
            "cases": examples.concentration([c.record for c in cases]),
            "cases_sha256": digest([(c.key, c.view.signature()) for c in cases])}


def _fit(folder, fp, pool, *, primary):
    bank = examples.vocabulary(pool)
    records, coverage = examples.prepare(pool, bank)
    cases = attach(folder, fp, "train", pool, records)
    require(cases and all(o.collection != "pde3" for o in pool.origins), "Check training blocks")
    pretext = encoder.pretrain(records)
    designs, rankers, exposure = {}, {}, {}
    for task in TASKS:
        selected = [c for c in cases if c.view.task == task]
        if not selected:
            continue
        d = bottleneck.design(selected)
        designs[task] = d
        active = d["active"]["names"]
        exposure[task] = bottleneck.concentration(selected)
        rankers[task] = {mode: bottleneck.fit(selected, active, mode) for mode in bottleneck.WEIGHTS}
        for prior in bottleneck.PRIORS:
            if prior != 1.:
                rankers[task]["prior_"+str(prior)] = bottleneck.fit(selected, active, prior=prior)
    features = encoder.features([c.view for c in cases], pretext)
    probes = {mode: encoder.fit(cases, features, mode) for mode in bottleneck.WEIGHTS}
    probes["local"] = encoder.fit(cases, features, "sqrt", pooled=False)
    probes["plain"] = encoder.fit(cases, features, "sqrt", graph=False)
    model = {"format": CHECKPOINT, "corpus": fp, "protocol": protocol(), "pretext": pretext,
             "bank": bank, "reserved": examples.reserve(pool, records),
             "rankers": rankers, "encoders": probes}
    profile = {**_description(pool, coverage, cases), "pretraining": pretext["tasks"],
               "design": designs, "diversity": exposure, "rankers": rankers,
               "coverage_basis": "original_fold" if primary else "after_source_eligibility"}
    if primary:
        profile["observations"] = [{"case": c.key, "input": c.view.signature(), "task": c.view.task,
                                    "topic": c.origin.topic, "equation": c.origin.equation,
                                    "candidate_order": digest(c.view.options), "observed": c.labels,
                                    "evidence": c.evidence} for c in cases]
    return model, profile


def infer(views, model):
    """No source IDs, roles, spans, measurements or link labels are accepted by this step."""
    if not views:
        return {}
    batch = encoder.features(views, model["pretext"])
    return {k: encoder.predict(views, batch, head) for k, head in model["encoders"].items()}


def evaluate(folder, fp, split, pool, model):
    bank = {k: tuple(tuple(v) for v in vs) for k, vs in model["bank"].items()}
    records, counts = examples.prepare(pool, bank, model["reserved"])
    rows = [r for r in records if r.view.task in model["rankers"]]
    # Commit the blind predictions before accessing the source measurements.
    views = [r.view for r in rows]
    guesses = infer(views, model)
    blind = digest([[v.signature(), digest(v.options)] for v in views])
    prediction = digest(guesses)
    attached = attach(folder, fp, split, pool, records)
    by_id = {c.record.evidence: c for c in attached}
    require(len(by_id) == len(attached), "Repeated evidence ID")
    cases = [by_id[r.evidence] for r in rows]
    require(all(c.view == v for c, v in zip(cases, views, strict=True)), "Mismatched post-hoc evidence")
    trace = assess.trace(cases, guesses, model["rankers"])
    return {**_description(pool, counts, attached), "split": split, "scored": len(trace),
            "unsupported": dict(Counter(c.view.task for c in attached if c.view.task not in model["rankers"])),
            "blind_sha256": blind, "prediction_sha256": prediction, "training_updates": 0,
            "results": assess.summarize(trace), "trace": trace, **META}


def fit(folder, fingerprint):
    train = data.fold(folder, fingerprint, "train")
    model, stats = _fit(folder, fingerprint, train, primary=True)
    dev = data.fold(folder, fingerprint, "validation")
    validation = evaluate(folder, fingerprint, "validation", dev, model)
    # The prior experiment had only one display each for three of the four annotation
    # topics. Refit WITHOUT the dominant block, including the pretext representation.
    topics = stats["cases"].get("annotation", {}).get("per_topic", {})
    deletion = {"status": "insufficient_training_topics"}
    if len(topics) > 1:
        topic = min(topics, key=lambda k: (-topics[k], k))
        reduced = train.cut(lambda o: o.topic != topic)
        held = train.cut(lambda o: o.topic == topic)
        bank = examples.vocabulary(reduced)
        if not any(len(options) >= 2 for options in bank.values()):
            deletion = {"status": "insufficient_pretext_after_deletion", "topic": topic}
        else:
            alternate, desc = _fit(folder, fingerprint, reduced, primary=False)
            removed = evaluate(folder, fingerprint, "train", held, alternate)
            same = evaluate(folder, fingerprint, "validation", dev, alternate)
            paired = {}
            for task in TASKS:
                def keys(e):
                    return sorted((r["case"], r["candidate_order"]) for r in e["trace"] if r["task"] == task)
                paired[task] = bool(keys(same)) and keys(same) == keys(validation)
            same.pop("trace")
            removed.pop("trace")
            deletion = {"status": "evaluated", "topic": topic, "training": desc, "removed": removed,
                        "development": same, "matched": paired, "alternate_model_sha256": digest(alternate)}
    eligible, _ = examples.prepare(dev, model["bank"], model["reserved"])
    extra = examples.reserve(dev, eligible)
    model["reserved"] = {k: sorted(set(v) | set(extra[k])) for k, v in model["reserved"].items()}
    return {"checkpoint.json": model, "training.json": stats,
            "validation.json": validation, "deletion.json": deletion}


def evaluate_test(folder, fp, model):
    require(model["format"] == CHECKPOINT and model["corpus"] == fp and model["protocol"] == protocol(),
            "The concept model needs its original inputs and implementation")
    test = data.fold(folder, fp, "test")
    return {**evaluate(folder, fp, "test", test, model), "prospective": False,
            "exposure": "PDE chapter 3 was scored in v0.12"}
