"""Compile in an empty tree and compare actual theorem types, axioms and table bytes."""

import argparse
import hashlib
import json
import os
import re
import stat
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
TABLE_LIMITS = {"eligibility.csv": 64 * 1024, "repair_traces.jsonl": 1024 * 1024}
MODULES = [
    "Specs/Eligibility",
    "Specs/RepairBudget",
    "Model/Eligibility",
    "Model/RepairBudget",
    "Proofs/Eligibility",
    "Proofs/RepairBudget",
]
SOURCE_FILES = [f"{module}.lean" for module in MODULES]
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
    "GenerateReview.lean": "758fdd4b22273bb1307f15c5f9d163e9119bf45863989de2e16b6f39762d79e9",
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


def baseline_files():
    files = [
        *(f"{module}.lean" for module in MODULES),
        "GenerateReview.lean",
        "review-theorems.json",
        "lean-toolchain",
    ]
    if len(files) != len(TRUSTED_HASHES) or set(files) != set(TRUSTED_HASHES):
        raise ValueError("baseline file inventory mismatch")
    return files


def load_trusted_bytes():
    trusted_bytes = {}
    for rel in baseline_files():
        try:
            data = (HERE / rel).read_bytes()
        except OSError as exc:
            raise ValueError(f"trusted baseline missing: {rel}") from exc
        if hashlib.sha256(data).hexdigest() != TRUSTED_HASHES[rel]:
            raise ValueError(f"trusted baseline hash mismatch: {rel}")
        trusted_bytes[rel] = data
    return trusted_bytes


def pinned_version(data):
    text = data.decode("utf-8").strip()
    match = re.fullmatch(r"leanprover/lean4:v(\d+\.\d+\.\d+)", text)
    if not match:
        raise ValueError(f"unrecognized lean-toolchain pin: {text!r}")
    return match.group(1)


def read_candidate_file(root, rel, limit, *, missing, too_large):
    """Read one bounded regular file strictly inside the candidate root."""
    path = root / rel
    parts = Path(rel).parts
    if not parts or Path(rel).is_absolute() or ".." in parts:
        raise ValueError(f"invalid candidate path: {rel}")
    current = root
    for index, part in enumerate(parts):
        current = current / part
        try:
            info = os.lstat(current)
        except OSError as exc:
            raise ValueError(missing) from exc
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"{rel} is not a regular file inside candidate root")
        if index < len(parts) - 1:
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError(f"{rel} is not a regular file inside candidate root")
        elif not stat.S_ISREG(info.st_mode):
            raise ValueError(f"{rel} is not a regular file inside candidate root")
        elif info.st_size > limit:
            raise ValueError(too_large)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ValueError(f"{rel} could not be opened as a regular file") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"{rel} is not a regular file inside candidate root")
        if info.st_size > limit:
            raise ValueError(too_large)
        chunks = []
        remaining = limit + 1
        while remaining:
            chunk = os.read(fd, min(remaining, 65536))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
    finally:
        os.close(fd)
    if len(data) > limit:
        raise ValueError(too_large)
    return data


def check(root, tmp):
    root = Path(root).resolve()
    tmp = Path(tmp)
    if set(TABLE_LIMITS) != set(TABLES):
        raise ValueError("table inventory mismatch")
    # Read each reviewed baseline input once from the checker's own tree,
    # verify it against the checker-owned hash table, and reuse those exact
    # verified bytes below for manifest parsing, toolchain selection,
    # candidate comparison and compilation.
    trusted_bytes = load_trusted_bytes()
    manifest = json.loads(trusted_bytes["review-theorems.json"])
    if {k: set(v) for k, v in manifest.items()} != EXPECTED:
        raise ValueError("changed theorem set")
    expected_version = pinned_version(trusted_bytes["lean-toolchain"])
    for rel in baseline_files():
        trusted = trusted_bytes[rel]
        candidate = read_candidate_file(
            root,
            rel,
            len(trusted),
            missing=f"{rel} differs from trusted baseline (missing from candidate source)",
            too_large=f"{rel} differs from trusted baseline (size limit)",
        )
        if candidate != trusted:
            raise ValueError(f"{rel} differs from trusted baseline")
    generator = trusted_bytes["GenerateReview.lean"]
    tables = {}
    for file, limit in TABLE_LIMITS.items():
        rel = f"oracle/{file}"
        tables[file] = read_candidate_file(
            root,
            rel,
            limit,
            missing=f"reference table missing: {rel}",
            too_large=f"reference table size limit exceeded: {rel}",
        )
    (tmp / "lean-toolchain").write_bytes(trusted_bytes["lean-toolchain"])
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

    build = tmp / "build"
    build.mkdir()
    modules = []
    for module in MODULES:
        path = Path(f"{module}.lean")
        (build / path).parent.mkdir(parents=True, exist_ok=True)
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
        REVIEW_MODULES=",".join(MODULES),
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
