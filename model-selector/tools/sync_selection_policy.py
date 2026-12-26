"""Refresh the standalone runner copies from Model Selector, or check with --check."""
import argparse
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    source = (root / "model-selector/src/model_selector/selection_policy.py").read_bytes()
    stale = False
    for package in ("runner/src/omb_runner", "math-runner/src/math_runner"):
        path = root / package / "selection_policy.py"
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            raise ValueError(f"invalid destination: {path}")
        if not path.exists() or path.read_bytes() != source:
            print(path.relative_to(root))
            if args.check:
                stale = True
            else:
                path.write_bytes(source)
    return int(stale)


if __name__ == "__main__":
    raise SystemExit(main())
