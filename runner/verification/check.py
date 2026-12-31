"""Check LOG-01 from clean sources with a preinstalled Lean, never the runner's DB."""
import argparse
from itertools import product
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
PIN = "4.24.0"
THEOREMS = ("RequiredLog.accepts_iff", "RequiredLog.normal", "RequiredLog.missing")
KINDS = ("passed", "failed", "unverified", "rejected", "absent", "invalidJson", "noResult", "badResult")


def audit_source(manifest):
    if set(manifest) != set(THEOREMS):
        raise ValueError("missing or unexpected LOG-01 theorem")
    lines = ["import Proofs.RequiredLog"]
    for name in THEOREMS:
        statement = manifest[name]
        if not isinstance(statement, str) or len(statement.splitlines()) != 1:
            raise ValueError(f"invalid statement for {name}")
        lines.append(f"example : {statement} := @{name}")
        lines.append(f"#print axioms {name}")
    return "\n".join(lines) + "\n"


def audit_axioms(output):
    # The three finite LOG-01 proofs need no axioms, including the standard ones.
    expected = [f"'{name}' does not depend on any axioms" for name in THEOREMS]
    if output.splitlines() != expected:
        raise ValueError(f"unexpected theorem dependencies:\n{output}")


def check_table(data):
    header, *rows = data.decode("ascii").splitlines()
    if header != "cmd_ok,timed_out,tool_ok,report,accept":
        raise ValueError("invalid LOG-01 header")
    bits = ("false", "true")
    keys = set(product(bits, bits, bits, KINDS))
    for row in rows:
        *key, result = row.split(",")
        if tuple(key) not in keys or result not in bits:
            raise ValueError("unexpected or duplicate LOG-01 vector")
        keys.remove(tuple(key))
    if keys:
        raise ValueError("missing LOG-01 vectors")


def verify(work):
    if (ROOT / "lean-toolchain").read_text().strip() != f"leanprover/lean4:v{PIN}":
        raise ValueError("changed Lean pin")
    env = dict(os.environ, LEAN_PATH=str(work))
    env.pop("LEAN_SRC_PATH", None)

    def lean(*args):
        return subprocess.run(["lean", *args], cwd=work, env=env, stdout=subprocess.PIPE,
                              check=True, timeout=120).stdout

    version = lean("--version").decode()
    if not re.match(r"Lean \(version " + re.escape(PIN) + r"[,)]", version):
        raise ValueError(f"expected Lean {PIN}, got {version.strip()}")
    options = ("-DwarningAsError=true",)
    for name in ("Specs", "Model", "Proofs"):
        path = Path(name) / "RequiredLog.lean"
        (work / name).mkdir()
        shutil.copyfile(ROOT / path, work / path)
        lean(*options, "-o", path.with_suffix(".olean"), path)
    manifest = json.loads((ROOT / "theorems.json").read_text(encoding="utf-8"))
    (work / "Audit.lean").write_text(audit_source(manifest), encoding="utf-8")
    audit_axioms(lean(*options, "Audit.lean").decode())
    shutil.copyfile(ROOT / "Generate.lean", work / "Generate.lean")
    fresh = lean(*options, "--run", "Generate.lean")
    check_table(fresh)
    if fresh != (ROOT / "oracle/required_log.csv").read_bytes():
        raise ValueError("committed table differs from the Lean generator")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", required=True, choices=("log",))
    parser.parse_args()
    try:
        with tempfile.TemporaryDirectory() as directory:
            verify(Path(directory).resolve())
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        if isinstance(exc, subprocess.CalledProcessError) and exc.stdout:
            print(exc.stdout.decode(errors="replace"), file=sys.stderr)
        print(f"LOG-01 unverified: {exc}", file=sys.stderr)
        return 1
    print(f"LOG-01: Lean {PIN}, 3 theorem types, no axioms, 64 distinct vectors reproduced")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
