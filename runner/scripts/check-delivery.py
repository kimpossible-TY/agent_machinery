"""Run the checkout's CI owner binding and check cumulative branch coverage."""
import argparse
import os
from pathlib import Path
import runpy
import subprocess
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default=os.environ.get("OMB_DIFF_BASE", "origin/main"),
                        help="base git ref to compare (default: OMB_DIFF_BASE or origin/main)")
    args = parser.parse_args()
    root = Path.cwd()
    base = subprocess.check_output(["git", "merge-base", args.base, "HEAD"], text=True).strip()
    changed = subprocess.check_output(["git", "diff", "--no-renames", "--name-only", "-z", base, "HEAD"])
    paths = set(os.fsdecode(changed).split("\0")) - {""}
    scripts = root / "scripts"
    sys.path.insert(0, str(scripts))
    binding = runpy.run_path(str(scripts / "stage-native-reader-delivery.py"))["integrated_sources"](root)
    missing = paths.difference(binding["files"])
    if missing:
        sys.exit("unregistered delivery paths: " + ", ".join(sorted(missing)))


if __name__ == "__main__":
    main()
