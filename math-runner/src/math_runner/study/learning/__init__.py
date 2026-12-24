"""Optional local learning commands, loaded separately from ordinary writing and gates."""
from __future__ import annotations

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from .. import corpus
from .._publish import publish_new
from ..corpus.syntax import local_file
from ..corpus.verify import require, verify
from ..files import decode, digest

COMMANDS = {
    "graph-fit": "Fit and freeze balanced R-GCNs, baselines and training-only topic deletions.",
    "graph-test": "Score previously frozen models on the reserved chapter, without fitting.",
}
FORMAT = "math-graph-run-v1"
FILES = {"checkpoint.json", "training.json", "validation.json", "blocks.json"}


def register(cmd, name):
    cmd.add_argument("--root", type=Path, required=True, help="Read-only root for corpus identity checks.")
    cmd.add_argument("--dataset", type=Path, required=True, help="Verified v0.10 corpus directory.")
    cmd.add_argument("--run", type=Path, required=True, help="Private run under validation/<experiment>/state/.")
    cmd.add_argument("--renderings", type=Path)
    cmd.add_argument("--lineage", type=Path)
    if name == "graph-fit":
        cmd.add_argument("--replay", action="store_true", help="Refit independently and compare all outputs.")
    else:
        cmd.add_argument("--expect-run-sha256", required=True, help="Require this frozen training fingerprint.")


def _bytes(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))+"\n").encode()


def _write(path, data):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600), "wb") as file:
        file.write(data)


def _commit(dest, reports, fingerprint, protocol):
    require(set(reports) == FILES, "Missing study file")
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(dir=dest.parent, prefix=".learning-") as scratch:
        files = {}
        for name, item in reports.items():
            raw = _bytes(item)
            _write(Path(scratch)/name, raw)
            files[name] = digest(raw)
        index = {"format": FORMAT, "artifacts": files, "corpus": fingerprint, "protocol": protocol}
        stamp = digest(index)
        _write(Path(scratch)/"index.json", _bytes({**index, "fingerprint": stamp}))
        require(not dest.exists() and not dest.is_symlink(), "Choose a fresh graph run")
        publish_new(Path(scratch), dest, "Choose a fresh graph run")
    return stamp


def _restore(folder, fingerprint, protocol, expected):
    index = decode(local_file(folder, "index.json"))
    require(index["format"] == FORMAT and index["corpus"] == fingerprint and index["protocol"] == protocol
            and set(index["artifacts"]) == FILES and index["fingerprint"] == digest(
                {k: v for k, v in index.items() if k != "fingerprint"}), "Frozen graph run mismatch")
    require(index["fingerprint"] == expected, "Unexpected graph run fingerprint")
    frozen = None
    for name, sha in index["artifacts"].items():
        data = local_file(folder, name, 128 << 20)
        require(digest(data) == sha, "Frozen evidence changed at "+name)
        if name == "checkpoint.json":
            frozen = decode(data)
    return index["fingerprint"], frozen


def command(args, config):
    try:
        from . import study
    except ImportError as exc:
        if exc.name == "numpy":
            raise ValueError("The optional graph study needs a Python environment with NumPy") from exc
        raise
    try:
        dest = corpus._directory(args.run)
        dataset = corpus._directory(args.dataset)
        training = args.study_command == "graph-fit"
        require(training != bool(args.output), "Use --run for fitting and add --output only to score a frozen run")
        output = None if training else corpus._directory(args.output)
        target = dest if training else output
        require(not target.exists() and not target.is_symlink(), "Use a new output. Earlier evidence is immutable")
        syntax = Path(config.typst_lint_bin).resolve().parent
        checked = verify(args.root, syntax, dataset, renderings=args.renderings, lineage=args.lineage)
        require(checked["status"] == "verified", "Resolve incomplete corpus inputs before fitting or testing")
        fp, plan = checked["fingerprint"], study.protocol()
        if training:
            reports = study.fit(dataset, fp)
            if args.replay:
                again = study.fit(dataset, fp)
                require(all(_bytes(v) == _bytes(again[k]) for k, v in reports.items()),
                        "Independent training runs differ")
            require(plan == study.protocol() == reports["checkpoint.json"]["protocol"],
                    "Study code changed while fitting")
            stamp = _commit(dest, reports, fp, plan)
            return {"status": "frozen", "run_sha256": stamp, "corpus": fp, **study.META,
                    "independent_replay": args.replay, "test_scored": False,
                    "fit_questions": reports["training.json"]["eligible"],
                    "validation": study.compact(reports["validation.json"])}
        stamp, model = _restore(dest, fp, plan, args.expect_run_sha256)
        result = study.evaluate_test(dataset, fp, model)
        report = {"format": "math-graph-test-v1", "run_sha256": stamp, "corpus": fp,
                  "training_updates": 0, **study.META, **result}
        fp_out = digest(report)
        _write(output, _bytes({**report, "fingerprint": fp_out}))
        return {"status": "evaluated", "fingerprint": fp_out, "run_sha256": stamp, **study.META,
                "training_updates": 0, "test": study.compact(result)}
    except (KeyError, TypeError, IndexError, AttributeError, OverflowError) as exc:
        raise ValueError("Invalid graph data or checkpoint") from exc
