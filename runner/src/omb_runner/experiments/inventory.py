"""Static inventory of declarations. Never import or run the scanned project."""

import ast
import os
import re
import subprocess
from collections import defaultdict
from pathlib import Path

from .registry import label

FLAG = re.compile(r"[A-Z][A-Z0-9_]*_SHADOW(?:_[A-Z0-9_]+)?|OMB_REVIEW_CAPTURE|OMB_DECISION_REPORT")
COMMAND = re.compile(r"(?:--)?shadow(?:-[a-z0-9]+)*")
CLASS = re.compile(r"Shadow[A-Z][A-Za-z0-9_]*")
EXCLUDED = {"test", "tests", "validation", "fixtures", "examples", "vendor", ".venv", "__pycache__"}


def _tokens(tree):
    """Explicit markers only. Do not treat CSS, comments or lexical shadowing as features."""
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and CLASS.fullmatch(node.name):
            yield node.name
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        name = node.value
        if FLAG.fullmatch(name) or COMMAND.fullmatch(name) or name == "weekly_shadow":
            yield name


def _markers(row):
    for alias in row["entry_points"]:
        marker = alias.removeprefix("decision-ops ").split(" ")[0]
        if (
            FLAG.fullmatch(marker)
            or COMMAND.fullmatch(marker)
            or CLASS.fullmatch(marker)
            or marker == "weekly_shadow"
        ):
            yield marker


def _files(root):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    out = subprocess.run(
        [
            "git",
            "--no-replace-objects",
            "-c",
            "core.fsmonitor=false",
            "-C",
            str(root),
            "ls-files",
            "-co",
            "--exclude-standard",
            "-z",
            "--",
            "*.py",
        ],
        env=env,
        timeout=20,
        check=True,
        capture_output=True,
    ).stdout
    return sorted({os.fsdecode(p) for p in out.split(b"\0") if p})


def warning_names(profile):
    if not isinstance(profile, dict):
        raise TypeError("expected a profile object")
    warnings = set()
    if profile.get("missing_ledger") == "warn":
        warnings.add("missing_ledger")
    for group in ("companion_path_rules", "invariant_rules"):
        rules = profile.get(group, [])
        if not isinstance(rules, list):
            raise TypeError("invalid profile rule list")
        seen = set()
        for rule in rules:
            if not isinstance(rule, dict) or not label(rule.get("name")) or rule["name"] in seen:
                raise ValueError("invalid or duplicate profile rule")
            seen.add(rule["name"])
            if rule.get("enforcement") == "warn":
                warnings.add(group + "." + rule["name"])
    return warnings


def inventory(registry, root: Path, *, profile=None, project=None):
    root = root.resolve(strict=True)
    observed = defaultdict(set)
    aliases = defaultdict(set)
    versions = {}
    missed = []
    scanned = 0
    for name in _files(root):
        path = root / name
        if set(Path(name).parts) & EXCLUDED or name.startswith("runner/src/omb_runner/experiments/"):
            continue
        try:
            if path.resolve(strict=True) != path or not path.is_file() or path.stat().st_size > 2**21:
                missed.append(name)
                continue
            tree = ast.parse(path.read_bytes(), filename=name)
        except (OSError, SyntaxError, ValueError, RecursionError):
            missed.append(name)
            continue
        scanned += 1
        for symbol in _tokens(tree):
            observed[name.split("/")[0], symbol].add(name)
        for stmt in tree.body:
            if (
                isinstance(stmt, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "VERSION" for t in stmt.targets)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            ):
                versions[name] = stmt.value.value

    missing, pending, changed = [], [], []
    for row in registry.entries.values():
        source, origin = row["source"], row["origin"]
        if origin in ("external", "planned"):
            continue
        component = source.split("/")[0]
        markers = set(_markers(row))
        for marker in markers:
            aliases[component, marker].add(row["id"])
        available = (root / source).is_file() and (root / source).resolve() == root / source
        if not available:
            (missing if origin == "main" else pending).append(row["id"])
        elif markers and not all((component, marker) in observed for marker in markers):
            missing.append(row["id"])
        if source in versions and "version" in row and versions[source] != row["version"]:
            changed.append(row["id"])

    warnings = None
    if profile is not None:
        if not project:
            raise ValueError("an explicit profile requires --project")
        current = warning_names(profile)
        declared = {
            row["source"]
            for row in registry.entries.values()
            if row["project"] == project and row["category"] == "warn"
        }
        warnings = {
            "project": project,
            "unregistered": sorted(current - declared),
            "no_longer_warn": sorted(declared - current),
            "matched": sorted(current & declared),
        }

    return {
        "scanned_files": scanned,
        "unscanned": sorted(missed),
        "unregistered": [
            {"marker": k[1], "files": sorted(observed[k])} for k in sorted(observed.keys() - aliases.keys())
        ],
        "missing": sorted(missing),
        "pending_source": sorted(pending),
        "version_changed": sorted(changed),
        "profile": warnings,
        "advisory_only": True,
    }
