"""Turn a verified training split into a frozen checkpoint. Evaluation never calls train()."""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict
from pathlib import Path

import numpy as np

from ... import __version__
from .._compat import preserved_code
from ..files import digest, read
from . import examples, network, scores, trainer
from .graph import GROUPS, WIDTH
from .data import SEED, MAX_DISPLAY, fold
from .examples import concentration, prepare, reserve, vocabulary

META = {"call_count": 0, "gate_changed": False, "advisory_only": True, "automatic_promotion": False,
        "preference_fitted": False, "reading_time_measured": False, "manuscript_compiled": False}


def protocol():
    folder = Path(__file__).resolve().parent
    code = sorted(folder.glob("*.py")) + [folder.parent/"search/masked.py", folder.parent/"files.py"]
    return {"format": "math-graph-protocol-v1", "runner": __version__, "numpy": np.__version__,
            "code_sha256": preserved_code(digest([(p.name, digest(read(p))) for p in code])),
            "seeds": list(trainer.SEEDS), "arms": list(trainer.ARMS), "fold_arms": list(trainer.REDUCED),
            "hidden": network.HIDDEN, "layers": network.DEPTH, "input_width": WIDTH,
            "message_scale": network.MESSAGE_SCALE, "relations": {k: list(v) for k, v in GROUPS.items()},
            "bank": examples.BANK_SIZE, "max_tokens": MAX_DISPLAY, "mask_seed": SEED,
            "pretrain_epochs": trainer.PRETRAIN_EPOCHS, "restore_epochs": trainer.RESTORE_EPOCHS,
            "rate": network.RATE, "decay": network.DECAY,
            "sampling": "task_topic_display_query", "primary": "topic_mean",
            "controls": {"unbalanced": "task_query", "equal_displays": "task_display_query"},
            "order_invariant": True, "deployment": False, "uncertainty": "seed_and_leave_topic_out",
            "parameters": {k: sum(v.size for v in network.initialize(0, k == "linear").values())
                           for k in ("rgcn", "linear")},
            "ensemble": "mean_probabilities", "pretext": list(examples.PRETEXT),
            "downstream": list(examples.RESTORE), "test_collection": "pde3",
            "test_selection": False, "selection": "retain_simple_no_deployment", **META}


def describe(pool, records, coverage):
    return {"clean_displays": len(pool.origins), "eligible": len(records), "coverage": coverage,
            "support": concentration(records), "used_collections": dict(Counter(r.origin.collection for r in records))}


def evaluate(records, model):
    views = [r.view for r in records]
    predicted = trainer.predict(views, model)
    table, trace = scores.summarize(records, predicted)
    return {"scores": table, "trace": trace, "prediction_sha256": digest(predicted),
            "blind_sha256": digest([asdict(view) for view in views]),
            "matched_items": {t: digest([(r.evidence, r.view.signature()) for r in records if r.view.task == t])
                              for t in sorted({v.task for v in views})},
            "unsupported": sorted({v.task for v in views} - set(model["tasks"]))}


def _evaluate_pool(pool, frozen):
    bank = {k: tuple(tuple(x) for x in v) for k, v in frozen["bank"].items()}
    rows, counts = prepare(pool, bank, frozen["reserved"])
    return {**describe(pool, rows, counts), **evaluate(rows, frozen["model"])}


def _reduce(pool, selection, validation=None):
    testing, learning = pool.cut(selection), pool.cut(lambda o: not selection(o))
    if not learning.origins or not testing.origins:
        return {"status": "insufficient_blocks"}
    # Refit even the symbol/shape vocabulary and pretraining in every block deletion.
    bank = vocabulary(learning)
    records, coverage = prepare(learning, bank)
    if not records:
        return {"status": "no_training_examples"}
    model = trainer.train(records, arms=trainer.REDUCED)
    frozen = {"reserved": reserve(learning, records), "bank": bank, "model": model}
    result = _evaluate_pool(testing, frozen)
    result.pop("trace")
    outcome = {"status": "evaluated", "fold": "train", "coverage_scope": "after_initial_eligibility",
               "fit": describe(learning, records, coverage), "held_block": result,
               "model_sha256": digest(model), "vocabulary_sha256": digest(bank)}
    if validation is not None:
        dev = _evaluate_pool(validation, frozen)
        dev.pop("trace")
        outcome["same_validation"] = dev
    return outcome


def diagnostics(train, validation, rows):
    support = Counter(x.origin.topic for x in rows if x.view.task == "annotation")
    result = {"by_chapter": {}, "dominant": None}
    for chapter in sorted({o.collection for o in train.origins}):
        result["by_chapter"][chapter] = _reduce(train, lambda origin: origin.collection == chapter)
    if support:
        key = min(support, key=lambda t: (-support[t], t))
        result["dominant"] = {"topic": key, "questions": support[key],
                              **_reduce(train, lambda o: o.topic == key, validation)}
    return result


def fit(directory, fingerprint):
    training = fold(directory, fingerprint, "train")
    if any(o.collection == "pde3" for o in training.origins):
        raise ValueError("Test collection reached training")
    bank = vocabulary(training)
    rows, counts = prepare(training, bank)
    if not rows:
        raise ValueError("The corpus has no training examples")
    model = trainer.train(rows)
    # All candidate models have already been fitted. No validation label selects a parameter.
    locked = {"format": "math-graph-model-v1", "corpus": fingerprint,
              "protocol": protocol(), "bank": bank, "reserved": reserve(training, rows), "model": model}
    dev = fold(directory, fingerprint, "validation")
    reviewed = _evaluate_pool(dev, locked)
    challenges = diagnostics(training, dev, rows)
    dominant = challenges["dominant"]
    if dominant and "same_validation" in dominant:
        same = dominant["same_validation"]["matched_items"]
        dominant["identical_validation_tasks"] = sorted(
            t for t, stamp in reviewed["matched_items"].items() if same.get(t) == stamp)
    # Reserve any additional development examples, including identical masked questions.
    eligible, _ = prepare(dev, bank, locked["reserved"])
    extra = reserve(dev, eligible)
    locked["reserved"] = {k: sorted(set(v) | set(extra[k])) for k, v in locked["reserved"].items()}
    return {"checkpoint.json": locked, "training.json": describe(training, rows, counts),
            "validation.json": reviewed, "blocks.json": challenges}


def evaluate_test(directory, fingerprint, locked):
    if (locked["format"] != "math-graph-model-v1" or locked["corpus"] != fingerprint or
            locked["protocol"] != protocol()):
        raise ValueError("Use the frozen model with its original code, environment and corpus")
    held = fold(directory, fingerprint, "test")
    return _evaluate_pool(held, locked)


def compact(run):
    result = {}
    for task, report in run["scores"].items():
        key = report["primary"]
        result[task] = {"metric": key, "eligible": run["coverage"][task]["eligible"],
                        "topics": report["models"]["rule"]["topics"],
                        "topic_mean": {k: v["topic_mean"][key] for k, v in report["models"].items()
                                       if k in ("rule", "rgcn", "linear", "unbalanced", "equal_displays")}}
    return result
