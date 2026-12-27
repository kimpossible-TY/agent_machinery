"""Compile in an empty tree and compare actual theorem types, axioms and table bytes."""

import argparse
import hashlib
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
SOURCE_FILES = [
    "Specs/Eligibility.lean",
    "Specs/RepairBudget.lean",
    "Model/Eligibility.lean",
    "Model/RepairBudget.lean",
    "Proofs/Eligibility.lean",
    "Proofs/RepairBudget.lean",
]
# SHA-256 values for the reviewed baseline live in the checker itself. A new
# source enters the baseline only through a separate code review that updates
# both the baseline files and this table together.
TRUSTED_HASHES = {
    "Specs/Eligibility.lean": "4046162144726183909c9c8496af788dfa43ffd60df032ac530b767e1d24cfe6",
    "Specs/RepairBudget.lean": "c4b4398e6d9a2a9af3094399590db3b3b4c623f6d3d96326e6b8d26d0b4f3ce4",
    "Model/Eligibility.lean": "b0b576a9e1af79402bd06c844a6d1b076390da69e84718557f9599a2f9c7cb8f",
    "Model/RepairBudget.lean": "0c983b781431489af77aa57cfb91eafaa6a1b8c7dbdb335838ed7785602598e6",
    "Proofs/Eligibility.lean": "fc28d210279a821b9c22abc11af31a4bb72a87ca1c2d39496021c9a335368dc2",
    "Proofs/RepairBudget.lean": "9cc0f48c7571746d80c65be45fa88b1900a7465e25fb6e4daba7092eb0cd04a4",
    "GenerateReview.lean": "4e8f59ee9e556fb9c2bb369c33c3f80dc661306bf09d23b21151d4b8757649c9",
    "review-theorems.json": "eac9a7116afe0174c68722e997d28045ee8b0653a73889afa0a1031ac8f6128a",
    "lean-toolchain": "42779d67b81608af8a12aa4328d2ab47ca201925b3b2bd68369587b5340bb434",
}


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
    # Read each reviewed baseline input once, pin it to the hash table owned
    # by this checker, and require the candidate bytes to match it exactly.
    # Only these verified bytes are compiled below. Anything else arriving
    # through --source is a trust rejection before compilation, never a
    # proof judgement, and Lean source or .olean files are never imported
    # from the candidate tree.
    trusted_bytes = {}
    for rel, digest in TRUSTED_HASHES.items():
        try:
            data = (HERE / rel).read_bytes()
        except OSError as exc:
            raise ValueError(f"trusted baseline missing: {rel}") from exc
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"trusted baseline hash mismatch: {rel}")
        trusted_bytes[rel] = data
    for rel in [*SOURCE_FILES, "GenerateReview.lean"]:
        try:
            candidate = (root / rel).read_bytes()
        except OSError as exc:
            raise ValueError(f"{rel} differs from trusted baseline (missing from candidate source)") from exc
        if candidate != trusted_bytes[rel]:
            raise ValueError(f"{rel} differs from trusted baseline")
    generator = trusted_bytes["GenerateReview.lean"]
    tables = {}
    for file in TABLES:
        try:
            tables[file] = (root / "oracle" / file).read_bytes()
        except OSError as exc:
            raise ValueError(f"reference table missing: oracle/{file}") from exc

    build = tmp / "build"
    build.mkdir()
    modules = []
    for group in ("Specs", "Model", "Proofs"):
        (build / group).mkdir()
        for module in EXPECTED:
            path = Path(group) / f"{module}.lean"
            (build / path).write_bytes(trusted_bytes[path.as_posix()])
            modules.append(path)
    # Proof completeness is never judged by searching source text. The real
    # compiler turns warnings such as an unfinished proof into errors here,
    # and the replayed audit below rechecks the declarations and their axiom
    # dependencies through #print axioms.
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
