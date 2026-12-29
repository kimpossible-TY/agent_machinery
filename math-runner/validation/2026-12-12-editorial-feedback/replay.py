"""Replay one stored reader-check input in an isolated directory."""
import argparse
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile


def _load_archive_module():
    path = Path(__file__).resolve().parent.parent / "_replay_archive.py"
    spec = importlib.util.spec_from_file_location("math_runner_replay_archive", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


archive = _load_archive_module()


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("case")
    parser.add_argument("variant")
    parser.add_argument("--data", required=True, type=Path)
    parser.add_argument("--live", action="store_true", help="Invoke the actual reader-check (may incur charges)")
    parser.add_argument("--repo-root", required=True, type=Path)
    args = parser.parse_args()
    try:
        inputs = archive.load_json(args.data, "inputs.json")
        if args.case not in inputs:
            parser.error(f"Choose one of {list(inputs)}")
        case = inputs[args.case]
        subsection = case["subsection"]
        if not isinstance(subsection, str) or not subsection.strip():
            raise archive.ArchiveError(
                "Invalid archive: subsection must be a non-empty string")
        if args.variant not in case["variants"]:
            parser.error(f"Choose one of {list(case['variants'])}")
        runs = archive.load_json(args.data, "runs.json")
        records = [run for run in runs
                   if run["case"] == args.case and run["variant"] == args.variant]
        if not records:
            parser.error("No archived run for this case and variant")
        original = archive.load_gz_text(args.data, case["file"])
        candidate = archive.variant_candidate(original, case, args.variant)
        digest = archive.sha256_text(candidate)
        ranges = set()
        for record in records:
            if record["input_sha256"] != digest:
                parser.error("Input hash mismatch")
            ranges.add(archive.validate_line_range(record["range"]))
        if len(ranges) != 1:
            parser.error("Archived runs disagree on the line range")
        (first, last), = ranges
        repo_root = archive.resolved_root(args.repo_root) if args.live else None
    except archive.ArchiveError as error:
        parser.error(str(error))
    except (KeyError, TypeError, ValueError) as error:
        parser.error(f"Invalid archive: {error}")
    if not args.live:
        print(json.dumps({"input_sha256": digest, "api_calls": 0}))
        return 0
    with tempfile.TemporaryDirectory() as work:
        source = Path(work) / case["file"]
        source.write_text(candidate, encoding="utf-8")
        return subprocess.run([
            archive.linter_bin(), "reader-check", str(source),
            "--subsection", subsection, "--lines", f"{first}:{last}",
            "--all-proof-paragraphs", "--no-cache", "--json",
            "--repo-root", str(repo_root),
        ], timeout=240).returncode


if __name__ == "__main__":
    raise SystemExit(main())
