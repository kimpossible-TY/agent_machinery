"""Lint changed GitHub workflow jobs using Ruby's standard YAML parser."""
import argparse
import json
import re
import subprocess
import sys

from reader_paths import changed_files


def guarded(expr):
    # Recognize the positive comparison as a required top-level conjunct.
    # Unsupported expressions require a simpler, auditable job guard.
    expr = str(expr).strip().removeprefix("${{").removesuffix("}}").strip()
    atoms = re.sub(r"'(?:''|[^'])*'", " STRING ", expr).lower()
    tokens = re.findall(r"&&|\|\||==|[\w.]+|[^\s]", atoms)

    def required(parts):
        depth = 0
        splits = {"&&": [], "||": []}
        for index, token in enumerate(parts):
            if token == "(":
                depth += 1
            elif token == ")":
                depth -= 1
            elif depth == 0 and token in splits:
                splits[token].append(index)
            if depth < 0:
                return False
        if depth:
            return False
        for operator, combine in (("||", all), ("&&", any)):
            if splits[operator]:
                bounds = [-1, *splits[operator], len(parts)]
                return combine(required(parts[a+1:b]) for a, b in zip(bounds, bounds[1:]))
        if parts[:1] == ["("] and parts[-1:] == [")"]:
            return required(parts[1:-1])
        refs = ["github.event.pull_request.head.repo.full_name", "==", "github.repository"]
        return parts == refs or parts == refs[::-1]

    return required(tokens)


def lint(path):
    # Psych (system Ruby) handles block scalars, quotes and YAML anchors.
    ruby = "require 'yaml'; require 'json'; puts JSON.generate(Psych.safe_load(STDIN.read, aliases: true))"
    doc = json.loads(subprocess.check_output(["ruby", "-e", ruby], input=path.read_bytes()))
    for name, job in doc["jobs"].items():
        runs = job.get("runs-on", [])
        labels = json.dumps(runs).lower()
        if ("self-hosted" in labels or "${{" in labels or isinstance(runs, dict) and "group" in runs):
            if not guarded(job.get("if", "")):
                yield f"{path}:{name}: self-hosted or dynamic runner needs a job-level same-repository PR guard"
        steps = job.get("steps", [])
        rust = any(re.search(r"\b(cargo|rustc|rustup)\b", str(step.get("run", ""))) or
                   re.search(r"rust-toolchain|actions-rs/|rust-cache|setup-rust", str(step.get("uses", "")), re.I)
                   for step in steps)
        env = {**(doc.get("env") or {}), **(job.get("env") or {})}
        if rust and not str(env.get("RUSTC_WRAPPER") or "").strip():
            yield f"{path}:{name}: Rust job needs RUSTC_WRAPPER"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="origin/main")
    args = parser.parse_args()
    errors = [error for path in changed_files(args.base, ".github/workflows")
              if path.suffix.lower() in {".yaml", ".yml"} for error in lint(path)]
    if errors:
        sys.exit("\n".join(errors))


if __name__ == "__main__":
    main()
