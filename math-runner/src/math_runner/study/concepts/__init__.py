"""Private, CPU-only concept studies. No NumPy import for gate, writing or normal CLI use."""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

from .. import corpus
from ..corpus.syntax import local_file
from ..corpus.verify import require, verify
from ..files import decode, digest
from ..learning import _bytes, _write

COMMANDS = {
    "concept-fit": "Fit and independently replay a source-backed concept bottleneck.",
    "concept-test": "Evaluate a fixed bottleneck on the previously examined PDE 3 split.",
    "concept-probe": "Predict new masked candidate problems from visible tokens only.",
    "concept-edit": "Replay a measured or hypothetical change to one named concept.",
}
FORMAT = "math-concept-run-v1"
FILES = {"checkpoint.json", "training.json", "validation.json", "deletion.json"}


def register(cmd, name):
    cmd.add_argument("--run", type=Path, required=True, help="Run directory under validation/NAME/state/.")
    if name in ("concept-fit", "concept-test"):
        cmd.add_argument("--root", type=Path, required=True, help="Read-only study root.")
        cmd.add_argument("--dataset", type=Path, required=True, help="Original verified source corpus.")
        cmd.add_argument("--lineage", type=Path)
        cmd.add_argument("--renderings", type=Path)
    if name == "concept-fit":
        cmd.add_argument("--replay", action="store_true", help="Fit twice and require byte-identical outputs.")
    else:
        cmd.add_argument("--expect-run-sha256", required=True)
    if name == "concept-probe":
        cmd.add_argument("--input", type=Path, required=True, help="Local blinded questions JSON.")
    if name == "concept-edit":
        cmd.add_argument("--report", type=Path, help="Probe or test JSON. Omit for frozen validation.")
        cmd.add_argument("--expect-report-sha256")
        cmd.add_argument("--case", required=True, help="Question identifier from the private report.")
        cmd.add_argument("--concept", required=True, help="One of C4, C9, C10, C12, C15 or C21.")
        group = cmd.add_mutually_exclusive_group(required=True)
        group.add_argument("--observed", action="store_true", help="Substitute only available observations.")
        group.add_argument("--values", help="Comma-separated 0, 1 or - (unchanged), in original option order.")
        cmd.add_argument("--reviewed", action="store_true", help="Mark explicit values as a reported review.")
        cmd.add_argument("--note", help="Short local evidence note, required for --reviewed.")


def _commit(path, reports, fp, plan):
    require(set(reports) == FILES, "Incomplete concept run")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent, prefix=".concepts-") as temp:
        hashes = {}
        for name, item in reports.items():
            raw = _bytes(item)
            _write(Path(temp)/name, raw)
            hashes[name] = digest(raw)
        base = {"format": FORMAT, "artifacts": hashes, "corpus": fp, "protocol": plan}
        stamp = digest(base)
        _write(Path(temp)/"index.json", _bytes({**base, "fingerprint": stamp}))
        require(not path.exists() and not path.is_symlink(), "Choose a new run")
        Path(temp).rename(path)
    return stamp


def restore(path, expected):
    from . import study

    path = corpus._directory(path)
    index = decode(local_file(path, "index.json"))
    require(index["format"] == FORMAT and index["protocol"] == study.protocol() and
            set(index["artifacts"]) == FILES and expected == index["fingerprint"] ==
            digest({k: v for k, v in index.items() if k != "fingerprint"}), "Stale or unexpected concept run")
    content = {}
    for name, stamp in index["artifacts"].items():
        raw = local_file(path, name, 128 << 20)
        require(digest(raw) == stamp, "Modified concept artifact "+name)
        content[name] = decode(raw)
    model = content["checkpoint.json"]
    require(model["corpus"] == index["corpus"] and model["protocol"] == index["protocol"] and
            model["format"] == study.CHECKPOINT, "Incompatible concept checkpoint")
    return content


def _input(path):
    source = corpus._directory(path)
    return decode(local_file(source.parent, source.name, 128 << 20))


def _run(args, config):
    from . import assess, review, study

    name = args.study_command
    run = corpus._directory(args.run)
    training = name == "concept-fit"
    require(training != bool(args.output), "Only fitting uses --run alone. Other commands require --output")
    dest = run if training else corpus._directory(args.output)
    require(not dest.exists() and not dest.is_symlink(), "Existing evidence cannot be overwritten")
    if name in ("concept-fit", "concept-test"):
        dataset = corpus._directory(args.dataset)
        syntax = Path(config.typst_lint_bin).resolve().parent
        check = verify(args.root, syntax, dataset, lineage=args.lineage, renderings=args.renderings)
        require(check["status"] == "verified", "The source corpus is incomplete")
        fp = check["fingerprint"]
    if training:
        plan = study.protocol()
        files = study.fit(dataset, fp)
        if args.replay:
            again = study.fit(dataset, fp)
            require(all(_bytes(v) == _bytes(again[k]) for k, v in files.items()), "Concept replay differed")
        require(plan == files["checkpoint.json"]["protocol"] == study.protocol(), "Changed code during fitting")
        stamp = _commit(run, files, fp, plan)
        profile = files["training.json"]
        return {"status": "frozen", "run_sha256": stamp, "corpus": fp, "test_scored": False,
                "independent_replay": args.replay, "training": profile["eligible"],
                "active": {t: d["active"]["names"] for t, d in profile["design"].items()},
                "validation": assess.compact(files["validation.json"]["results"]), **study.META}

    stamp = args.expect_run_sha256
    files = restore(run, stamp)
    model = files["checkpoint.json"]
    if name == "concept-test":
        result = study.evaluate_test(dataset, fp, model)
        kind = review.TEST
        summary = {"status": "evaluated", "prospective": False, "test": assess.compact(result["results"])}
    elif name == "concept-probe":
        result = review.probe(_input(args.input), model)
        kind = review.PROBE
        summary = {"status": "predicted", "queries": len(result["trace"])}
    else:
        require(bool(args.report) == bool(args.expect_report_sha256), "Supply both report and fingerprint")
        if args.report:
            report = _input(args.report)
            source = report["fingerprint"]
            require(report["format"] in (review.TEST, review.PROBE) and report["run_sha256"] == stamp
                    and report["corpus"] == model["corpus"] and source == args.expect_report_sha256 ==
                    digest({k: v for k, v in report.items() if k != "fingerprint"}), "Mismatched report")
        else:
            report = files["validation.json"]
            source = digest(_bytes(report))
        changes = review.edit(report, model, args.case, args.concept, args.values,
                              note=args.note, reviewed=args.reviewed)
        result = {"report_sha256": source, **changes}
        kind = review.EDIT
        summary = {"status": "replayed", "changed_cells": changes["changed_cells"],
                   "active": changes["active"], "basis": changes["basis"]}
    require(not {"format", "run_sha256", "corpus", "fingerprint"}.intersection(result),
            "Reserved report field would overwrite provenance")
    record = {"format": kind, "run_sha256": stamp, "corpus": model["corpus"], **result,
              **study.META, "training_updates": 0}
    fingerprint = digest(record)
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _write(dest, _bytes({**record, "fingerprint": fingerprint}))
    return {**summary, "run_sha256": stamp, "fingerprint": fingerprint, "training_updates": 0, **study.META}


def command(args, config):
    try:
        return _run(args, config)
    except ImportError as exc:
        if exc.name == "numpy":
            raise ValueError("The optional concept study requires NumPy") from exc
        raise
    except (KeyError, TypeError, IndexError, AttributeError, OverflowError) as exc:
        raise ValueError("Invalid concept study data") from exc
