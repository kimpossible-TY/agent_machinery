"""Replay one stored reader-check input in an isolated directory."""
import argparse
import gzip
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case")
    parser.add_argument("variant")
    parser.add_argument("--data", required=True, type=Path)
    parser.add_argument("--live", action="store_true", help="Invoke the actual reader-check (may incur charges)")
    parser.add_argument("--repo-root", required=True, type=Path)
    args = parser.parse_args()
    folder = args.data.resolve()
    inputs = json.loads((folder / "inputs.json").read_text())
    if args.case not in inputs:
        parser.error(f"Choose one of {list(inputs)}")
    case = inputs[args.case]
    if args.variant not in case["variants"]:
        parser.error(f"Choose one of {list(case['variants'])}")
    record = next(
        run for run in json.loads((folder / "runs.json").read_text())
        if run["case"] == args.case and run["variant"] == args.variant
    )
    if Path(case["file"]).name != case["file"] or not case["file"].endswith(".typ"):
        parser.error("Expected a Typst file name")
    original = gzip.decompress((folder / (case["file"] + ".gz")).read_bytes()).decode()
    if original.count(case["old"]) != 1:
        parser.error("Expected a unique source passage")
    candidate = original.replace(case["old"], case["variants"][args.variant])
    if hashlib.sha256(candidate.encode()).hexdigest() != record["input_sha256"]:
        parser.error("Input hash mismatch")
    if not args.live:
        print(json.dumps({"input_sha256": record["input_sha256"], "api_calls": 0}))
        return 0
    first, last = record["range"]
    with tempfile.TemporaryDirectory() as work:
        source = Path(work) / case["file"]
        source.write_text(candidate, encoding="utf-8")
        return subprocess.run([
            "math-agent-linter", "reader-check", str(source),
            "--subsection", case["subsection"], "--lines", f"{first}:{last}",
            "--all-proof-paragraphs", "--no-cache", "--json",
            "--repo-root", str(args.repo_root.resolve()),
        ]).returncode


if __name__ == "__main__":
    raise SystemExit(main())
