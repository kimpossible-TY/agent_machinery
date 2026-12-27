"""Compile in an empty tree and compare actual theorem types, axioms and table bytes."""

import argparse
import json
import os
import re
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
    pin = (HERE / "lean-toolchain").read_bytes()
    (tmp / "lean-toolchain").write_bytes(pin)
    env = {"PATH": os.environ["PATH"], "HOME": str(Path.home())}
    executable = "lean"

    def lean(*args, cwd=tmp, source=None, **extra_env):
        p = subprocess.run(
            [executable, *args],
            cwd=cwd, env={**env, **extra_env}, input=source, capture_output=True, timeout=120,
        )
        if p.returncode:
            raise ValueError((p.stdout + p.stderr).decode(errors="replace")[-3000:])
        return p.stdout

    version = lean("--version").decode()
    if f"version {expected_version}," not in version:
        raise ValueError(f"expected Lean {expected_version}, got {version.strip()}")
    # Resolve an elan shim before the build can change files used for toolchain selection.
    prefix = Path(os.fsdecode(lean("--print-prefix").rstrip(b"\r\n")))
    if not prefix.is_absolute():
        raise ValueError(f"expected absolute Lean toolchain prefix, got {prefix}")
    executable = str(prefix / "bin" / "lean")
    generator = (HERE / "GenerateReview.lean").read_bytes()
    if (root / "GenerateReview.lean").read_bytes() != generator:
        raise ValueError("GenerateReview.lean differs from trusted baseline (checker-owned generator)")
    tables = {file: (root / "oracle" / file).read_bytes() for file in TABLES}

    build = tmp / "build"
    build.mkdir()
    modules = []
    for group in ("Specs", "Model", "Proofs"):
        (build / group).mkdir()
        for module in EXPECTED:
            path = Path(group) / f"{module}.lean"
            data = (root / path).read_text()
            if re.search(r"\b(axiom|sorry|admit)\b", data):
                raise ValueError(f"incomplete or assumed proof in {path}")
            (build / path).write_text(data)
            modules.append(path)
    for path in modules:
        lean(
            "-DwarningAsError=true", "-o", str(path.with_suffix(".olean")), str(path),
            cwd=build, LEAN_PATH=str(build),
        )

    lines = ["open Review"]
    for entries in manifest.values():
        for theorem, statement in entries.items():
            lines += [f"example : {statement} := @Review.{theorem}", f"#print axioms Review.{theorem}"]
    # Keep artifacts out of the verifier's import path. One replayed environment
    # produces all evidence, in manifest and TABLES order.
    output = lean(
        "-DwarningAsError=true", "--stdin", source=generator,
        REVIEW_BUILD=str(build), REVIEW_AUDIT="\n".join(lines) + "\n",
    ).splitlines(keepends=True)
    theorem_names = set().union(*EXPECTED.values())
    count = len(theorem_names)
    audit, rows = output[:count], output[count:]
    verify_axioms(b"".join(audit).decode(), theorem_names)
    print(f"{count} theorem contracts and axiom lists checked")

    for file, count in TABLES.items():
        table, rows = rows[:count], rows[count:]
        if len(table) != count or b"".join(table) != tables[file]:
            raise ValueError(f"reference mismatch: {file}")
        print(f"{file} reproduced")
    if rows:
        raise ValueError("unexpected trailing verification output")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, default=HERE, help="candidate verification directory to compile")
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
