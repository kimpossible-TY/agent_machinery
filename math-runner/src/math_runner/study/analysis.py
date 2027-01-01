"""Opt-in local diagnostics. No transport, authoring or database access."""
from __future__ import annotations

from pathlib import Path

from .diagnostics import calibration, check_reports, drift
from .feedback import combine, feedback
from .files import decode, read
from .hodge import hodge
from .identify import identify
from .irt import rasch
from .metrics import reliability

COMMANDS = {
    "visual-plan": "Freeze matched PDF presentations and relative predictions for one block.",
    "visual-assess": "Score a frozen visual plan on the same PDF measurements.",
    "visual-fit": "Fit presentation and distance models on the training block only.",
    "role-plan": "Freeze two matched blocks of equation and sentence comparisons.",
    "role-assess": "Replay and score a fixed block of sentence-role contrasts.",
    "role-fit": "Calibrate a relative model from the training block only.",
    "design-audit": "Project candidates onto unobserved directions and freeze a comparison design.",
    "design-assess": "Verify a frozen plan and score responses without training on them.",
    "design-update": "Verify a completed training plan and create a new reader profile.",
    "structure-fit": "Fit an offline structural model to an unchanged v0.5 profile.",
    "refine": "Fit separate tie and joint rejection models from an existing reader profile.",
    "next": "Freeze a new disjoint batch of blinded pair predictions.",
    "assess": "Score a frozen batch before using its answers for training.",
    "replay": "Compare five query policies with a two-pair budget on old topics.",
    "profile": "Fit one reader's local preferences and hold out whole topics.",
    "predict": "Compare two annotated passages under a saved local reader profile.",
    "feedback": "Validate five-way reader selections against the blinded passage key.",
    "irt": "Fit the conditional one-parameter Rasch model for symbolic dependence.",
    "hodge": "Decompose pairwise flows and run the conditional scalar-null experiment.",
    "identifiability": "Check singular values of the design and supplied passage coordinates.",
    "drift": "Compare matched offline evaluator snapshots.",
    "calibrate": "Combine offline diagnostics for one or more complete topic designs.",
}


def register(cmd, name):
    if name in ("role-plan","role-assess","role-fit","visual-plan","visual-assess","visual-fit"):
        if name.startswith("role-"):
            cmd.add_argument("profile",type=Path,help="Frozen structural reference profile.")
        cmd.add_argument("--pool",type=Path,required=True,help="Matched training and reserved role blocks.")
        if not name.endswith("-fit"):
            cmd.add_argument("--calibration",type=Path,help="Use a training profile to evaluate the reserved block.")
        if not name.endswith("-plan"):
            cmd.add_argument("--plan",type=Path,required=True,help="Original frozen role plan.")
            cmd.add_argument("--answers",type=Path,required=True)
            cmd.add_argument("--qualified",type=Path)
            cmd.add_argument("--close-after",metavar="ID")
        return
    if name in ("design-assess","design-update"):
        cmd.add_argument("plan",type=Path,help="Frozen design-audit output.")
        cmd.add_argument("--profile",type=Path,required=True,help="Profile used before this batch.")
        cmd.add_argument("--corpus",type=Path,required=True,help="Original structured corpus.")
        cmd.add_argument("--pool",type=Path,required=True,help="Original candidate pool.")
        cmd.add_argument("--answers",type=Path,required=True,help="Reader CSV with id,choice,reason,seconds.")
        cmd.add_argument("--qualified",type=Path,help="Answer-bound, weaker relative selections.")
        cmd.add_argument("--close-after",metavar="ID",help="Last answered ID before an unread suffix.")
        if name=="design-update":
            cmd.add_argument("--individual",type=Path,nargs=2,metavar=("KEY","CSV"),
                             help="Same independent calibration as in the preceding fit.")
        return
    if name=="design-audit":
        from .design_audit import MODES
        cmd.add_argument("profile",type=Path)
        cmd.add_argument("--corpus",type=Path,required=True)
        cmd.add_argument("--pool",type=Path,required=True,help="Pairs of structured measurements.")
        cmd.add_argument("--count",type=int)
        cmd.add_argument("--seed",type=int,default=20261223)
        cmd.add_argument("--prefix",default="I")
        cmd.add_argument("--purpose",choices=MODES,default="training")
        cmd.add_argument("--balance-order",action="store_true",
                         help="Counterbalance the higher side of repeated contrasts in this batch.")
        return
    if name == "structure-fit":
        cmd.add_argument("previous",type=Path,help="Saved v0.5 event profile.")
        cmd.add_argument("--corpus",type=Path,required=True,help="Source-bound structured measurements.")
        cmd.add_argument("--individual",type=Path,nargs=2,metavar=("KEY","CSV"),
                         help="Same independent individual labels as before.")
        cmd.add_argument("--qualified",type=Path,action="append",default=[],
                         help="Answer-bound weaker A/B choices, for reporting only.")
        return
    if name in ("refine","replay"):
        cmd.add_argument("previous", type=Path, help="Original v0.4 reader profile.")
        cmd.add_argument("--traits", type=Path, required=True, help="Same writing bundle as the original profile.")
        cmd.add_argument("--individual", type=Path, nargs=2, metavar=("KEY","CSV"),
                         help="Independent individual passages and yes/no/unclear answers.")
        if name == "replay":
            return
        cmd.add_argument("--individual-after", type=int, default=0,
                         help="Use individual judgments only after this many frozen batches.")
        cmd.add_argument("--round", dest="rounds", type=Path, nargs=2, action="append", default=[],
                         metavar=("PLAN","CSV"), help="Completed frozen batches in chronological order.")
        cmd.add_argument("--close-after", action="append", default=[], metavar="ID",
                         help="Reader ended this batch at ID. Require a complete prefix and a blank suffix.")
        return
    if name == "next":
        from .acquisition import POLICIES
        cmd.add_argument("profile", type=Path)
        cmd.add_argument("--pool", type=Path, required=True, help="Writing bundle of candidates.")
        cmd.add_argument("--count", type=int, default=12)
        cmd.add_argument("--controls", type=int, help="Random slots for a targeted policy (default count // 4).")
        cmd.add_argument("--policy", choices=POLICIES, default="random")
        cmd.add_argument("--seed", type=int, default=20261223)
        cmd.add_argument("--prefix", default="G", help="New question id prefix, e.g. G then H.")
        cmd.add_argument("--enrich", action="store_true", help="Prefer top-class events, falling back to the upper probability third.")
        cmd.add_argument("--min-gain", type=float, default=0., help="Minimum expected nats per pair or second.")
        cmd.add_argument("--seconds", type=float, help="Total cost budget. Requires --costs.")
        cmd.add_argument("--costs", type=Path, help="JSON mapping each candidate hash to expected seconds.")
        return
    if name == "assess":
        cmd.add_argument("plan", type=Path)
        cmd.add_argument("--answers", type=Path, required=True, help="Same four-column CSV as study feedback.")
        return
    if name == "predict":
        cmd.add_argument("profile",type=Path)
        cmd.add_argument("left",help="A measurement file, or passage SHA-256 with --traits.")
        cmd.add_argument("right",help="B measurement file, or passage SHA-256 with --traits.")
        cmd.add_argument("--traits",type=Path,help="Resolve both passage hashes in a writing bundle.")
        return
    if name == "profile":
        cmd.add_argument("--traits",type=Path,required=True,help="Measured five-axis writing bundle.")
        cmd.add_argument("--decisions",type=Path,nargs="+",help="Optional matched v0.2 model-probe baseline.")
        cmd.add_argument("--adoptions",type=Path,help="Optional explicit yes/no labels by passage hash.")
        cmd.add_argument("--prior-sd",type=float,default=.75,help="Gaussian slope prior SD (0.1 to 2).")
    else:
        cmd.add_argument("reports", nargs="+", type=Path, help="Saved decision JSON, one per topic.")
    if name in ("feedback", "hodge", "identifiability", "calibrate", "profile"):
        cmd.add_argument("--reader-key", type=Path, required=name in ("feedback","profile"))
        cmd.add_argument("--answers", type=Path, required=name in ("feedback","profile"),
                         help="Local CSV with id,choice,reason,seconds. Blank means unanswered.")
        cmd.add_argument("--clarifications", type=Path, help="Explicit legacy abstention corrections.")
        cmd.add_argument("--extra-reader", type=Path, nargs=2, action="append", metavar=("KEY","CSV"),
                         help="Add a follow-up form with distinct ids and pairs for the same reader.")
    if name in ("hodge","calibrate"):
        cmd.add_argument("--samples", type=int, default=499, help="Null draws per graph (0 to 5000).")
        cmd.add_argument("--seed", type=int, default=20261223)
    if name in ("identifiability", "calibrate"):
        cmd.add_argument("--coordinates", type=Path, help="Measured, hash-bound coordinates in [-1,1].")
    if name in ("drift", "calibrate"):
        cmd.add_argument("--baseline", type=Path, nargs="+", help="Previous matched decision JSON files.")
    if name == "calibrate":
        cmd.add_argument("--anchors", type=Path, help="Independent ordinal reference for one trait.")
        cmd.add_argument("--threshold", type=float, default=.8, help="Two-way confidence threshold.")


def _load(path):
    return decode(read(path)) if path else None


# Saved plans and profiles include the measured passages plus derived data
# and indentation. Keep raw source pools and other study inputs at 8 MiB.
DESIGN_FILE_LIMIT = 32 << 20


def _design_file(path):
    return decode(read(path, DESIGN_FILE_LIMIT))


def _reader(args, reports):
    key, answers = getattr(args, "reader_key", None), getattr(args, "answers", None)
    if not key and not answers and not getattr(args,"clarifications",None) and not getattr(args,"extra_reader",None):
        return None
    if not key or not answers:
        raise ValueError("Supply both --reader-key and --answers")
    forms = [feedback(reports, key, answers, args.clarifications)]
    for more_key, more_answers in args.extra_reader or ():
        forms.append(feedback(reports, more_key, more_answers))
    return combine(forms)


def analyze(args,config=None):
    mode = args.study_command
    if mode in ("visual-plan","visual-assess","visual-fit"):
        from . import visual_trials
        frozen=visual_trials.plan(_load(args.pool),_load(getattr(args,"calibration",None)))
        if mode=="visual-plan":
            return frozen
        return visual_trials.finish(frozen,_load(args.plan),read(args.answers),qualified=_load(args.qualified),
                                    close_after=args.close_after,fit=mode=="visual-fit")
    if mode in ("role-plan","role-assess","role-fit"):
        from . import role_trials
        frozen=role_trials.plan(_design_file(args.profile),_load(args.pool),Path(config.typst_lint_bin).resolve().parent,
                                _load(getattr(args,"calibration",None)))
        if mode=="role-plan":
            return frozen
        return role_trials.finish(frozen,_load(args.plan),read(args.answers),qualified=_load(args.qualified),
                                  close_after=args.close_after,fit=mode=="role-fit")
    if mode in ("design-assess","design-update"):
        from .design_results import assess, update
        inputs = dict(profile=_design_file(args.profile),corpus=_load(args.corpus),pool=_load(args.pool),
                      plan=_design_file(args.plan),raw=read(args.answers),qualified=_load(args.qualified),
                      close_after=args.close_after)
        if mode=="design-assess":
            return assess(**inputs)
        return update(**inputs,individual=args.individual)
    if mode == "design-audit":
        from .design_audit import audit
        return audit(_design_file(args.profile),_load(args.corpus),_load(args.pool),count=args.count,
                     seed=args.seed,prefix=args.prefix,purpose=args.purpose,balance_order=args.balance_order)
    if mode == "structure-fit":
        from .structure_profile import profile
        return profile(_load(args.previous),_load(args.corpus),args.individual,args.qualified)
    if mode == "replay":
        from .replay import replay
        return replay(_load(args.previous), _load(args.traits), args.individual)
    if mode == "refine":
        from .events import refine
        return refine(_load(args.previous), _load(args.traits), args.individual, args.rounds,
                      args.individual_after,args.close_after)
    if mode == "next":
        from .acquisition import choose
        return choose(_load(args.profile), _load(args.pool), count=args.count, controls=args.controls,
                      policy=args.policy, seed=args.seed, prefix=args.prefix, enrich=args.enrich,
                      min_gain=args.min_gain, seconds=args.seconds, costs=_load(args.costs))
    if mode == "assess":
        from .events import assess
        return assess(_load(args.plan), read(args.answers))
    if mode in ("profile","predict"):
        from .preference import predict, profile
        from .writing import bundle
        saved = _design_file(args.profile) if mode=="predict" else None
        if mode=="predict":
            from . import structure_profile, role_model
            if isinstance(saved,dict) and saved.get("format") in (structure_profile.FORMAT,role_model.FORMAT):
                if args.traits:
                    entries = structure_profile.passages(_load(args.traits))
                    if args.left not in entries or args.right not in entries:
                        raise ValueError("Unknown structured passage hash")
                    left,right = entries[args.left],entries[args.right]
                else:
                    left,right = _load(Path(args.left)),_load(Path(args.right))
                model=role_model if saved["format"]==role_model.FORMAT else structure_profile
                return model.predict(saved,left,right)
        data = bundle(_load(args.traits)) if args.traits else None
        if mode=="profile":
            keys = [{"passage_sha256":t["passages"]} for t in data["topics"]]
            labels = _load(args.adoptions)
            if args.adoptions and not isinstance(labels,dict):
                raise ValueError("Expected a mapping of individual adoption labels")
            return profile(data,_reader(args,keys),scale=args.prior_sd,adoptions=labels,
                           decisions=[_load(p) for p in args.decisions or []])
        def resolve(key):
            if data is not None:
                if key not in data["by_passage"]:
                    raise ValueError("Unknown passage hash in the writing bundle")
                return data["by_passage"][key]
            item = _load(Path(key))
            if not isinstance(item,dict):
                raise ValueError("Use measurement JSON with step annotations")
            return item.get("writing",item)
        from . import discrimination
        if isinstance(saved, dict) and saved.get("format") == discrimination.FORMAT:
            predict = discrimination.predict
        return predict(saved,resolve(args.left),resolve(args.right))
    all_checks = mode == "calibrate"
    reports = [_load(path) for path in args.reports]
    check_reports(reports, full=mode not in ("drift","hodge"))
    result = {
        "format": "math-study-analysis-v1", "analysis": mode, "status": "analyzed",
        "model": reports[0]["model"], "request_sha256": [r["request_sha256"] for r in reports],
        "call_count": 0, "advisory_only": True, "gate_changed": False,
        "decision_sources": [r.get("decision_source","unknown") for r in reports],
    }
    reader = _reader(args, reports)
    if reader is not None:
        result["feedback"] = reader
    if all_checks:
        result["reliability"] = reliability(reports,args.threshold)
        result["calibration"] = calibration(reports,_load(args.anchors))
    if all_checks or mode == "drift":
        result["drift"] = drift(reports, [_load(path) for path in args.baseline or []])
    if all_checks or mode == "identifiability":
        result["identifiability"] = identify(reports,reader,_load(args.coordinates))
    if all_checks or mode == "irt":
        result["irt"] = rasch(reports)
    if all_checks or mode == "hodge":
        result["hodge"] = hodge(reports, reader, args.samples, args.seed)
    return result
