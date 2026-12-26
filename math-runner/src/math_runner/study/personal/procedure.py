"""Fit, calibrate, freeze, then predict and separately score a single-reader study."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import numpy as np

from ... import __version__
from .._compat import preserved_code
from ..._storage import require
from ..files import digest, read
from . import forecast, posterior, records, scoring

MODEL = "math-personal-model-v1"
PREDICTION = "math-personal-prediction-v1"
SCORES = "math-personal-assessment-v1"
POLICY = {"advisory_only":True, "gate_changed":False, "automatic_promotion":False,
          "authoring_policy_changed":False, "behavior_measured":False, "call_count":0}


def protocol():
    here = Path(__file__).resolve().parent
    modules = [*here.glob("*.py"), *(here.parent/(x+".py") for x in (
        "writing","structure","structure_model","role_model","sentence_roles","discrimination",
        "preference","bayes","numeric","events","event_scores","files","direct"))]
    code = digest([(str(p.relative_to(here.parent)),digest(read(p))) for p in sorted(modules)])
    return {"version":__version__, "code":preserved_code(code), "numpy":np.__version__, "contexts":list(records.CONTEXTS),
            "terms":list(records.RELATIVE),"individual_terms":list(records.ADOPTION),
            "outcomes":list(records.OUTCOMES), "seed":posterior.SEED, "chains":posterior.CHAINS,
            "draws":posterior.DRAWS, "warmup":posterior.WARMUP, "global_sd":posterior.GLOBAL_SCALE,
            "context_scale_bound":posterior.RANDOM_BOUND, "calibration_sd":forecast.CAL_SD,
            "primary":"family_macro_five_way_log_loss", **POLICY}


def blind(rows):
    return [replace(r,choice=None,weak=False,instrument="five") for r in rows]


def fit(rows, calibration, *, seed=posterior.SEED):
    require(not (records.union(rows) & records.union(calibration)), "Leaked calibration family")
    estimates, diagnostics, calibration_fits, stats = {}, {}, {}, {}
    for name in forecast.METHODS:
        hierarchical = name==forecast.MODEL
        samples, info = posterior.sample(rows,hierarchical,seed=seed)
        require(info["adequate"], "Sampler diagnostics failed. Inspect the unpromoted experiment")
        estimates[name] = samples.tolist()
        diagnostics[name] = info
        stats[name] = forecast.coefficients(samples,hierarchical)
        raw = posterior.Likelihood(blind(calibration),hierarchical).distribution(samples)[0].mean(0)
        calibration_fits[name] = forecast.calibrate(raw,calibration)
    return {"samples":estimates, "diagnostics":diagnostics, "parameters":stats, "design":records.design(rows),
            "benchmark":forecast.benchmarks(rows), "calibration":calibration_fits}


def train(bundle):
    rows, cal = records.read_bundle(bundle, train=True)
    fitted = fit(rows,cal)
    # All training/calibration memberships stay local. Scoring cannot refit the frozen model.
    uncertain = sum(r.outcome()=="unclear" for r in rows)
    caution = ["one_reader", "limited_families", "posterior_intervals_before_temperature",
               "no_behavior_inference", "acceptance_is_not_a_pair_vote"]
    if not uncertain:
        caution.append("no_isolated_defer_event_in_training")
    if not any(not r.b for r in rows):
        caution.append("no_individual_decisions")
    return {"format":MODEL, "protocol":protocol(), "training_sha256":digest(bundle),
            "reserved":sorted(records.union(rows+cal)), "counts":records.counts(rows),
            "calibration_counts":records.counts(cal), "warnings":caution, **fitted, **POLICY}


def predict(bundle, model):
    rows, _ = records.read_bundle(bundle, train=False, reserved=model["reserved"])
    return {"format":PREDICTION, "input_sha256":digest(bundle), "trace":forecast.predict(rows,model),
            "observed":0, "training_updates":0, "warnings":model["warnings"], **POLICY}


def assess(predictions,answers):
    rows, pending = scoring.match(predictions["trace"],answers,predictions["fingerprint"])
    return {"format":SCORES, "prediction_sha256":predictions["fingerprint"], "answers_sha256":digest(answers),
            "training_updates":0, "scored":len(rows), "retired":pending,
            "closed_after":answers.get("closed_after"), "observations":rows,
            "assessment":scoring.summarize(rows), **POLICY}
