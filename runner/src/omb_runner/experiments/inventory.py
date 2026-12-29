"""Static inventory of declarations. Never import or run the scanned project."""

import ast
import os
import re
import subprocess
from collections import defaultdict
from pathlib import Path

from ..repo_profile import _validate_profile_dict
from ..utf8_safe import sanitize_utf8_text
from .registry import PROJECT, is_regular_repo_file, read_repo_regular_bytes, repo_path_is_absent

FLAG = re.compile(r"[A-Z][A-Z0-9_]*_SHADOW(?:_[A-Z0-9_]+)?|OMB_REVIEW_CAPTURE|OMB_DECISION_REPORT")
COMMAND = re.compile(r"(?:--)?shadow(?:-[a-z0-9]+)*")
CLASS = re.compile(r"Shadow[A-Z][A-Za-z0-9_]*")
SCOPE = re.compile(r"scope=[a-z][a-z0-9_-]*")
EXCLUDED = {"test", "tests", "validation", "fixtures", "examples", "vendor", ".venv", "__pycache__"}
MAX_SOURCE_BYTES = 2**21


def _tokens(tree):
    """Explicit markers only. Do not treat CSS, comments or lexical shadowing as features."""
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and CLASS.fullmatch(node.name):
            yield node.name
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        name = node.value
        if FLAG.fullmatch(name) or COMMAND.fullmatch(name) or SCOPE.fullmatch(name) or name == "weekly_shadow":
            yield name


def _markers(row):
    for alias in row["entry_points"]:
        marker = alias.removeprefix("decision-ops ").split(" ")[0]
        if (
            FLAG.fullmatch(marker)
            or COMMAND.fullmatch(marker)
            or CLASS.fullmatch(marker)
            or SCOPE.fullmatch(marker)
            or marker == "weekly_shadow"
        ):
            yield marker


def _warning_key(group, name, scope):
    base = group + "." + name
    return base if scope == "both" else base + "@" + scope


def _entry_scope(row):
    for alias in row["entry_points"]:
        if SCOPE.fullmatch(alias):
            return alias.split("=", 1)[1]
    return "both"


def _git(root: Path, *args: str) -> bytes:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return subprocess.run(
        [
            "git",
            "--no-replace-objects",
            "-c",
            "core.fsmonitor=false",
            "-C",
            str(root),
            *args,
        ],
        env=env,
        timeout=20,
        check=True,
        capture_output=True,
    ).stdout


def _require_git_root(root: Path) -> Path:
    resolved = root.resolve(strict=True)
    if not resolved.is_dir():
        raise ValueError("expected repository root directory")
    raw = _git(resolved, "rev-parse", "--show-toplevel").rstrip(b"\r\n")
    if not raw:
        raise ValueError("expected repository root directory")
    toplevel = Path(os.fsdecode(raw)).resolve(strict=True)
    if toplevel != resolved:
        raise ValueError("expected repository root directory")
    return resolved


def _files(root: Path):
    out = _git(root, "ls-files", "-co", "--exclude-standard", "-z", "--", "*.py")
    return sorted({os.fsdecode(p) for p in out.split(b"\0") if p})


def _integrated_sources(root: Path, sources) -> set:
    """Paths in the repository index or history, distinguishing deletion from an unintegrated branch."""
    sources = sorted(sources)
    if not sources:
        return set()
    out = _git(root, "ls-files", "--cached", "-z")
    integrated = {os.fsdecode(p) for p in out.split(b"\0") if p}
    try:
        _git(root, "rev-parse", "--verify", "--quiet", "HEAD")
    except subprocess.CalledProcessError:
        # An initialized repository with no commits yet has no history to consult.
        return integrated
    out = _git(root, "log", "--format=", "--name-only", "-z", "--", *sources)
    integrated.update(os.fsdecode(p) for p in out.split(b"\0") if p)
    return integrated


def _is_regular_repo_file(root: Path, rel: str) -> bool:
    return is_regular_repo_file(root, rel)


def _identity(row):
    return {"project": row["project"], "id": row["id"], "revision": row["revision"]}


def _identity_sort_key(item):
    return item["project"], item["id"], item["revision"]


def warning_names(profile):
    try:
        _validate_profile_dict(profile, Path("<profile>"))
    except (TypeError, ValueError):
        raise ValueError("invalid profile") from None
    warnings = set()
    if profile.get("missing_ledger", "warn") == "warn":
        warnings.add("missing_ledger")
    for group in ("companion_path_rules", "invariant_rules"):
        rules = profile.get(group)
        if rules is None:
            continue
        for rule in rules:
            if rule.get("enforcement", "block") == "warn":
                warnings.add(_warning_key(group, rule["name"], rule.get("scope", "both")))
    return warnings


def inventory(registry, root: Path, *, profile=None, project=None):
    if project is not None and (not isinstance(project, str) or not PROJECT.fullmatch(project)):
        raise ValueError("invalid project")
    current_warnings = None
    if profile is not None:
        if not project:
            raise ValueError("an explicit profile requires --project")
        current_warnings = warning_names(profile)
    root = _require_git_root(root)
    observed_by_file = defaultdict(set)
    versions = {}
    missed = []
    scanned_files = set()
    scanned = 0
    for name in _files(root):
        if set(Path(name).parts) & EXCLUDED or name.startswith("runner/src/omb_runner/experiments/"):
            continue
        display = sanitize_utf8_text(name)
        try:
            raw = read_repo_regular_bytes(root, name, MAX_SOURCE_BYTES)
            tree = ast.parse(raw, filename=name)
        except (OSError, SyntaxError, ValueError, RecursionError):
            if not repo_path_is_absent(root, name):
                missed.append(display)
            continue
        scanned += 1
        scanned_files.add(display)
        for symbol in _tokens(tree):
            observed_by_file[display].add(symbol)
        for stmt in tree.body:
            if (
                isinstance(stmt, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "VERSION" for t in stmt.targets)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            ):
                versions[display] = stmt.value.value

    rows = [
        row
        for row in registry.entries.values()
        if project is None or row["project"] == project
    ]
    relevant_sources = {
        row["source"]
        for row in rows
        if row["origin"] not in ("external", "planned") and row["source"] not in missed
    }
    integrated = _integrated_sources(root, relevant_sources)
    unscanned = set(missed)
    missing, pending, changed = [], [], []
    aliases = set()
    availability = {}
    for row in rows:
        source, origin = row["source"], row["origin"]
        if origin in ("external", "planned"):
            continue
        if source not in availability:
            availability[source] = _is_regular_repo_file(root, source)
        available = availability[source]
        markers = set(_markers(row))
        if available and source in observed_by_file:
            for marker in markers:
                if marker in observed_by_file[source]:
                    aliases.add((source, marker))
        ident = _identity(row)
        if source in unscanned:
            continue
        if not available:
            (missing if origin == "main" or source in integrated else pending).append(ident)
            continue
        if source in scanned_files:
            if markers and not all(marker in observed_by_file[source] for marker in markers):
                missing.append(ident)
            if "version" in row and versions.get(source) != row["version"]:
                changed.append(ident)

    unregistered_by_marker = defaultdict(set)
    for file_path, symbols in observed_by_file.items():
        for marker in symbols:
            if (file_path, marker) not in aliases:
                unregistered_by_marker[marker].add(file_path)

    warnings = None
    if current_warnings is not None:
        declared = set()
        for row in rows:
            if row["category"] != "warn":
                continue
            if row["source"] == "missing_ledger":
                declared.add("missing_ledger")
            else:
                scope = _entry_scope(row)
                if scope == "profile":
                    declared.add(row["source"])
                else:
                    declared.add(row["source"] if scope == "both" else row["source"] + "@" + scope)
        warnings = {
            "project": project,
            "unregistered": sorted(current_warnings - declared),
            "no_longer_warn": sorted(declared - current_warnings),
            "matched": sorted(current_warnings & declared),
        }

    return {
        "project": project,
        "scanned_files": scanned,
        "unscanned": sorted(missed),
        "unregistered": [
            {"marker": marker, "files": sorted(files)}
            for marker, files in sorted(unregistered_by_marker.items())
        ],
        "missing": sorted(missing, key=_identity_sort_key),
        "pending_source": sorted(pending, key=_identity_sort_key),
        "version_changed": sorted(changed, key=_identity_sort_key),
        "profile": warnings,
        "advisory_only": True,
    }
