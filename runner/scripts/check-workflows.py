"""Lint changed GitHub workflow jobs using Ruby's standard YAML parser."""
import argparse
import json
import os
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
        fork = "github.event.pull_request.head.repo.fork"
        return parts in (refs, refs[::-1], [fork, "==", "false"], ["false", "==", fork], ["!", fork])

    return required(tokens)


def self_hosted(job):
    def has_label(value):
        if isinstance(value, list):
            return any(has_label(item) for item in value)
        if isinstance(value, dict):
            return bool(value.get("group")) or has_label(value.get("labels"))
        if not isinstance(value, str):
            return False
        return value.lower() == "self-hosted"

    runs = job.get("runs-on")
    if has_label(runs):
        return True
    matrix = (job.get("strategy") or {}).get("matrix") or {}
    if isinstance(matrix, dict):
        for axis in re.findall(r"matrix\.([\w-]+)", json.dumps(runs)):
            if has_label(matrix.get(axis)) or any(has_label(row.get(axis)) for row in matrix.get("include", [])):
                return True
    return False


def lint(path):
    # Psych (system Ruby) handles block scalars, quotes and YAML anchors.
    ruby = "require 'yaml'; require 'json'; puts JSON.generate(Psych.safe_load(STDIN.read, aliases: true))"
    doc = json.loads(subprocess.check_output(["ruby", "-e", ruby], input=path.read_bytes()))
    # Psych decodes the unquoted YAML 1.1 key 'on' as boolean true;
    # JSON then stringifies the key. Quoted 'on' is preserved.
    triggers = doc.get("on", doc.get("true", []))
    events = [triggers] if isinstance(triggers, str) else triggers
    pr_workflow = bool({"pull_request", "pull_request_target"}.intersection(events))
    for name, job in doc["jobs"].items():
        if pr_workflow and self_hosted(job) and not guarded(job.get("if", "")):
            yield f"{path}:{name}: self-hosted runner needs a job-level same-repository PR guard"
        steps = job.get("steps", [])
        env = {**(doc.get("env") or {}), **(job.get("env") or {})}
        uses_sccache = any(key.startswith("SCCACHE_") for key in env)
        for step in steps:
            if ("sccache" in step.get("uses", "").lower()
                    or any(key.startswith("SCCACHE_") for key in step.get("env", {}))
                    or re.search(r"(?im)^\s*(?!#).*?\b(?:install|add)\b[^\n]*\bsccache\b", step.get("run", ""))):
                uses_sccache = True
        if uses_sccache and not str(env.get("RUSTC_WRAPPER") or "").strip():
            yield f"{path}:{name}: Rust job needs RUSTC_WRAPPER"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default=os.environ.get("OMB_DIFF_BASE", "origin/main"),
                        help="base git ref to compare (default: OMB_DIFF_BASE or origin/main)")
    args = parser.parse_args()
    errors = [error for path in changed_files(args.base, ".github/workflows")
              if path.suffix.lower() in {".yaml", ".yml"} for error in lint(path)]
    if errors:
        sys.exit("\n".join(errors))


if __name__ == "__main__":
    main()
