"""Opt-in research commands. NumPy never enters the ordinary writer or hard gate."""
from __future__ import annotations

from pathlib import Path

from .. import corpus
from ..corpus.syntax import local_file
from ..._storage import require
from ..files import decode, digest
from ..._publish import json_bytes, publish_bytes

COMMANDS = {
    "preference-fit":"Fit hierarchical and pooled preference models on independent training/calibration topics.",
    "preference-predict":"Freeze five-way predictions for new, unlabeled tasks.",
    "preference-score":"Score a frozen prediction file once against a bound answer sheet without learning.",
}


def register(cmd,name):
    cmd.add_argument("--run",required=True,type=Path,help="Private model JSON under validation/NAME/state/.")
    if name != "preference-fit":
        cmd.add_argument("--expect-run-sha256",required=True)
    else:
        cmd.add_argument("--replay",action="store_true",help="Require two byte-identical fits before saving.")
    if name == "preference-score":
        cmd.add_argument("--predictions",type=Path,required=True)
        cmd.add_argument("--expect-prediction-sha256",required=True)
        cmd.add_argument("--answers",type=Path,required=True)
    else:
        cmd.add_argument("--input",type=Path,required=True,help="Local bundle of bound structural measurements.")


def load(path):
    path=corpus._directory(path)
    return decode(local_file(path.parent,path.name,128<<20))


def bound(path,kind,expected):
    obj=load(path)
    require(obj["format"]==kind and obj["fingerprint"]==expected==
            digest({k:v for k,v in obj.items() if k!="fingerprint"}), "Unexpected format or fingerprint")
    return obj


def _publish_score(dest,record,data):
    """Commit one complete score per prediction, independent of the requested output name."""
    # Stage the requested copy first. If publishing it fails after the exclusive
    # commit, the same private result is still available beside the frozen model.
    if dest==record:
        publish_bytes(record,data)
    else:
        publish_bytes(dest,data,before_publish=lambda:publish_bytes(record,data))


def _command(args):
    from . import procedure, scoring
    name=args.study_command
    fitting=name=="preference-fit"
    require(fitting!=bool(args.output),"Use --run alone for fitting and --output for prediction or scoring")
    dest=corpus._directory(args.run if fitting else args.output)
    require(not dest.exists() and not dest.is_symlink(),"Existing file, use a fresh local filename")
    version=procedure.protocol()
    record=None
    if fitting:
        bundle=load(args.input)
        result=procedure.train(bundle)
        if args.replay:
            require(json_bytes(result)==json_bytes(procedure.train(bundle)),"Independent model replay differed")
        summary={"status":"frozen","counts":result["counts"], "calibration":result["calibration_counts"],
                 "independent_replay":args.replay,"test_scored":False,
                 "diagnostics":{k:{n:v[n] for n in ("adequate","ess_min","split_rhat_max","energy_errors_over_100")}
                                for k,v in result["diagnostics"].items()}}
    else:
        run=args.expect_run_sha256
        model=bound(args.run, procedure.MODEL,run)
        require(model["protocol"]==version,"Use the original preference implementation and dependencies")
        if name=="preference-predict":
            result=procedure.predict(load(args.input),model)
            summary={"status":"predicted","n":len(result["trace"]),"observed":0}
        else:
            require(name=="preference-score","Expected preference-score")
            p=bound(args.predictions,procedure.PREDICTION,args.expect_prediction_sha256)
            require(p["run_sha256"]==run and p["observed"]==0,"Predictions from a different model")
            record=corpus._directory(args.run).with_name(f".preference-score-{p['fingerprint']}.json")
            require(not record.exists() and not record.is_symlink(),
                    f"Predictions already scored. See {record.name} in the model directory")
            result=procedure.assess(p,load(args.answers))
            summary={"status":"scored", "answered":result["scored"], "retired":len(result["retired"]),
                     "scores":scoring.compact(result["assessment"])}
        result["run_sha256"]=run
        summary.update(run_sha256=run,training_updates=0)
    require(version==procedure.protocol(), "Study code changed while running")
    sig=digest(result)
    dest.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    data=json_bytes({**result,"fingerprint":sig})
    if record is None:
        publish_bytes(dest,data)
    else:
        _publish_score(dest,record,data)
    if fitting:
        summary["run_sha256"]=sig
    return {**summary,"fingerprint":sig,**procedure.POLICY}


def command(args):
    try:
        return _command(args)
    except ImportError as exc:
        if exc.name=="numpy":
            raise ValueError("The optional hierarchical model requires NumPy") from exc
        raise
    except (KeyError, TypeError, AttributeError, IndexError, OverflowError) as exc:
        raise ValueError("Invalid preference data") from exc
