"""Compile in an empty tree and compare actual theorem types, axioms and table bytes."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
EXPECTED = {
    "Eligibility": {"eligible_iff", "eligible_implies_legacy", "all_clear"},
    "RepairBudget": {
        "budget_nonincreasing",
        "exhausted_never_repairs",
        "step_conserves",
        "replay_conserves",
        "repairs_bounded",
        "non_repair_preserves",
        "spends_iff",
        "last_check",
        "last_failure",
    },
}
ALLOWED = {"propext", "Classical.choice", "Quot.sound"}
TABLES = {"eligibility.csv": 257, "repair_traces.jsonl": 3124}


def verify_axioms(text, names):
    found = set()
    for line in text.splitlines():
        match = re.fullmatch(
            r"'Review\.(\w+)' (?:does not depend on any axioms|depends on axioms: \[(.*)\])", line
        )
        if not match or match[1] in found:
            raise ValueError(f"unexpected proof output: {line}")
        if match[2] and not set(match[2].split(", ")) <= ALLOWED:
            raise ValueError(f"unapproved axioms: {line}")
        found.add(match[1])
    if found != names:
        raise ValueError("missing or unexpected theorem")


def pinned_version():
    text = (HERE / "lean-toolchain").read_text().strip()
    match = re.fullmatch(r"leanprover/lean4:v(\d+\.\d+\.\d+)", text)
    if not match:
        raise ValueError(f"unrecognized lean-toolchain pin: {text!r}")
    return match.group(1)


def check(root, tmp):
    manifest = json.loads((HERE / "review-theorems.json").read_text())
    if {k: set(v) for k, v in manifest.items()} != EXPECTED:
        raise ValueError("changed theorem set")
    for name in ("review-theorems.json", "lean-toolchain"):
        if (root / name).read_bytes() != (HERE / name).read_bytes():
            raise ValueError(f"{name} differs from trusted baseline")
    expected_version = pinned_version()
    shutil.copyfile(HERE / "lean-toolchain", tmp / "lean-toolchain")
    env = {"PATH": os.environ["PATH"], "HOME": str(Path.home()), "LEAN_PATH": str(tmp)}

    def lean(*args, extra_env=None):
        run_env = env if extra_env is None else {**env, **extra_env}
        p = subprocess.run(
            ["lean", *args], cwd=tmp, env=run_env, capture_output=True, check=False, timeout=120
        )
        if p.returncode:
            raise ValueError((p.stdout + p.stderr).decode(errors="replace")[-3000:])
        return p.stdout

    version = lean("--version").decode()
    if f"version {expected_version}," not in version:
        raise ValueError(f"expected Lean {expected_version}, got {version.strip()}")
    for group in ("Specs", "Model", "Proofs"):
        (tmp / group).mkdir()
        for module in EXPECTED:
            path = Path(group) / f"{module}.lean"
            data = (root / path).read_text()
            if re.search(r"\b(axiom|sorry|admit)\b", data):
                raise ValueError(f"incomplete or assumed proof in {path}")
            (tmp / path).write_text(data)
            lean("-DwarningAsError=true", "-o", str(path.with_suffix(".olean")), str(path))

    lines = [f"import Proofs.{module}" for module in EXPECTED] + ["open Review"]
    for entries in manifest.values():
        for theorem, statement in entries.items():
            lines += [f"example : {statement} := @Review.{theorem}", f"#print axioms Review.{theorem}"]
    (tmp / "Audit.lean").write_text("\n".join(lines) + "\n")
    verify_axioms(lean("-DwarningAsError=true", "Audit.lean").decode(), set().union(*EXPECTED.values()))
    print(f"{sum(map(len, EXPECTED.values()))} theorem contracts and axiom lists checked")

    if (root / "GenerateReview.lean").read_bytes() != (HERE / "GenerateReview.lean").read_bytes():
        raise ValueError("GenerateReview.lean differs from trusted baseline (checker-owned generator)")
    shutil.copyfile(HERE / "GenerateReview.lean", tmp / "GenerateReview.lean")
    for file, count in TABLES.items():
        output = lean(
            "-DwarningAsError=true",
            "GenerateReview.lean",
            extra_env={"REVIEW_ORACLE_TABLE": Path(file).stem},
        )
        if len(output.splitlines()) != count or output != (root / "oracle" / file).read_bytes():
            raise ValueError(f"reference mismatch: {file}")
        print(f"{file} reproduced")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, default=HERE, help="candidate verification directory")
    args = parser.parse_args()
    try:
        with tempfile.TemporaryDirectory() as temp:
            check(args.source.resolve(), Path(temp).resolve())
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        print(f"verification failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
