"""Direct concept resolution at the CLI boundary. Keep the blinded v0.13 benchmark intact."""
from __future__ import annotations

from pathlib import Path

from . import concepts, corpus
from .corpus.syntax import local_file
from .._storage import require
from .corpus.verify import verify
from .files import decode, digest
from .._publish import json_bytes, publish_bytes

PROBE = "math-resolved-probe-v1"
TEST = "math-resolved-test-v1"
EDIT = "math-resolved-edit-v1"
LEGACY = "451a53c8b9e386f549af17538017b202c9d38a72b289305056c52ee9a3b94da4"


def restore(run, expected):
    """Accept a v0.13 checkpoint only when its entire frozen benchmark is still byte-identical."""
    from .concepts import study
    run = corpus._directory(run)
    index = decode(local_file(run,"index.json"))
    if index["protocol"]["runner"] != "0.13.0":
        return concepts.restore(run,expected)
    plan = {**study.protocol(), "runner":"0.13.0"}
    require(plan["code_sha256"] == LEGACY and index["protocol"]==plan and
            index["format"]==concepts.FORMAT and set(index["artifacts"])==concepts.FILES and
            expected==index["fingerprint"]==digest({k:v for k,v in index.items() if k!="fingerprint"}),
            "Unsupported historical concept checkpoint")
    files = {}
    for name, sha in index["artifacts"].items():
        raw = local_file(run,name,128<<20)
        require(digest(raw)==sha, "Modified historical concept file")
        files[name]=decode(raw)
    model=files["checkpoint.json"]
    require(model["corpus"]==index["corpus"] and model["format"]==study.CHECKPOINT and
            model["protocol"]==plan, "Incompatible frozen model")
    return files


def resolve(observed, ranker, *, fallback=None):
    """Only a token-only request may estimate unavailable positions. Never impute unknown styles."""
    from .concepts import bottleneck
    from .concepts.evidence import AXES, LEXICAL
    bits, methods = [], []
    for i, values in enumerate(observed):
        row, labels = [], []
        for j,(k,v) in enumerate(zip(AXES,values,strict=True)):
            if k in LEXICAL:
                require(v is not None, "A visible concept must be measured")
            if v is not None:
                method = "visible_tokens" if k in LEXICAL else "source_span"
            elif fallback is not None and k in ("C9","C12") and fallback["bits"][i][j] is not None:
                v = fallback["bits"][i][j]
                method = "estimated"
            else:
                method = "unknown"
            row.append(v)
            labels.append(method)
        bits.append(row)
        methods.append(labels)
    pred = bottleneck.predict(bits,ranker)
    uncertainty = {}
    for j,k in enumerate(AXES):
        if any(row[j]=="estimated" for row in methods):
            uncertainty[k]=fallback["uncertainty"][k]
        else:
            reason = "direct_measurement" if all(r[j] is not None for r in bits) else "missing_evidence"
            uncertainty[k]={"probabilities":None, "reason":reason}
    return {"concepts":bits, "concept_methods":methods, "concept_uncertainty":uncertainty,
            "ranker":ranker, "contributions":pred["contributions"],
            "probabilities":pred["probabilities"], "estimates":{"sqrt":pred["probabilities"]}}


def probe(bundle, model):
    from .concepts import review
    head = model["encoders"]["sqrt"]
    # Do not even evaluate a learned classifier for a directly observable feature.
    masked = {**head, "heads":{k:v if k in ("C9","C12") else {} for k,v in head["heads"].items()}}
    base = review.probe(bundle, {**model, "encoders":{"sqrt":masked}})
    for row in base["trace"]:
        values = resolve(row["observed"],row["ranker"],fallback={
            "bits":row["concepts"], "uncertainty":row["concept_uncertainty"]})
        require(values["probabilities"]==row["estimates"]["use_visible"],"Visible concept mismatch")
        values["estimates"].update({k:row["estimates"][k] for k in ("use_visible","lexical")})
        row.update(values)
    return {**base,"primary":"visible_then_estimated_position"}


def evaluate(dataset, fp, model):
    """With source access the entire inference path skips the neural network."""
    from .concepts import assess, study
    from .concepts.evidence import TASKS, attach
    from .learning import data, examples
    pool = data.fold(dataset,fp,"test")
    bank = {k:tuple(map(tuple,v)) for k,v in model["bank"].items()}
    records,counts = examples.prepare(pool,bank,model["reserved"])
    cases = attach(dataset,fp,"test",pool,records)
    rows = []
    missing = {}
    for c in cases:
        task=c.view.task
        if task not in model["rankers"]:
            missing[task]=missing.get(task,0)+1
            continue
        pred=resolve(c.labels,model["rankers"][task]["sqrt"])
        rows.append({"case":c.key, "task":task,"topic":c.origin.topic,"equation":c.origin.equation,
                     "input":c.view.signature(),"candidate_order":digest(c.view.options),
                     "observed":c.labels, "evidence":c.evidence, **pred})
    prediction_sha = digest([(r["case"],r["probabilities"]) for r in rows])
    targets = {c.key:c.record.answer[0] for c in cases}
    results = {}
    for r in rows:
        r["target"]=targets[r["case"]]
        r["scores"] = assess.score(r["probabilities"],r["target"])
    for t in TASKS:
        values = [(r,r["scores"]) for r in rows if r["task"]==t]
        if values:
            results[t]=assess.aggregate(values)
    return {**study._description(pool, counts, cases), "split":"test","primary":"source",
            "prospective":False, "masked_evaluation":False, "scored":len(rows),"unsupported":missing,
            "prediction_sha256":prediction_sha,"results":results,"trace":rows}


def _run(args,config):
    from .concepts import study, review
    name = args.study_command
    if name=="concept-fit":
        out=concepts.command(args,config)
        return {**out, "benchmark":"blinded_ablation", "primary":"source",
                "validation_source_top1":{k:v["topic_top1"]["measured"] for k,v in out["validation"].items()}}
    require(args.output,"Use a fresh local output file")
    dest=corpus._directory(args.output)
    require(not dest.exists() and not dest.is_symlink(),"Existing result")
    files=restore(args.run,args.expect_run_sha256)
    model=files["checkpoint.json"]
    if name=="concept-test":
        folder=corpus._directory(args.dataset)
        info=verify(args.root,Path(config.typst_lint_bin).resolve().parent,folder,
                    lineage=args.lineage,renderings=args.renderings)
        require(info["status"]=="verified" and info["fingerprint"]==model["corpus"],"Wrong source corpus")
        result=evaluate(folder,info["fingerprint"],model)
        kind=TEST
        summary={"status":"evaluated", "primary":"source","prospective":False,
                 "topic_top1":{t:a["topic"]["top1"] for t,a in result["results"].items()}}
    elif name=="concept-probe":
        result=probe(concepts._input(args.input),model)
        kind=PROBE
        summary={"status":"predicted", "primary":result["primary"], "queries":len(result["trace"])}
    else:
        require(name=="concept-edit" and bool(args.report)==bool(args.expect_report_sha256),
                "Bind report and fingerprint together")
        if args.report:
            report=concepts._input(args.report)
            source=report["fingerprint"]
            require(report["format"] in (TEST, PROBE, review.TEST, review.PROBE) and
                    report["run_sha256"]==args.expect_run_sha256 and report["corpus"]==model["corpus"] and
                    source==args.expect_report_sha256==digest({k:v for k,v in report.items() if k!="fingerprint"}),
                    "Unexpected report or run")
            basis=report.get("primary","original_blind_report")
        else:
            report=files["validation.json"]
            source=digest(json_bytes(report))
            basis="source"
            report={"trace":[{**r,**resolve(r["observed"],r["ranker"])} for r in report["trace"]]}
        change=review.edit(report,model,args.case,args.concept,args.values,
                           note=args.note,reviewed=args.reviewed)
        kind=EDIT
        result={"report_sha256":source,"starting_point":basis,**change}
        summary={"status":"replayed","starting_point":basis, "changed_cells":change["changed_cells"],
                 "active":change["active"],"basis":change["basis"]}
    record={"format":kind,"run_sha256":args.expect_run_sha256,"corpus":model["corpus"],
            "resolution_sha256":digest(local_file(Path(__file__).parent,"direct.py")),
            **result,**study.META,"training_updates":0}
    fingerprint=digest(record)
    dest.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    publish_bytes(dest,json_bytes({**record,"fingerprint":fingerprint}))
    return {**summary, "run_sha256":args.expect_run_sha256,"fingerprint":fingerprint,
            **study.META,"training_updates":0}


def command(args,config):
    try:
        return _run(args,config)
    except ImportError as exc:
        if exc.name=="numpy":
            raise ValueError("NumPy is required for the experimental study") from exc
        raise
    except (KeyError,TypeError,IndexError,AttributeError,OverflowError) as exc:
        raise ValueError("Invalid concept study data") from exc
