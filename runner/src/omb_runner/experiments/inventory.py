"""Static inventory of declarations. Never import or run the scanned project."""

import ast
import os
import re
import stat
import subprocess
from collections import defaultdict
from pathlib import Path

from ..repo_profile import _validate_profile_dict
from .registry import PROJECT, label, read_repo_regular_bytes

FLAG = re.compile(r"[A-Z][A-Z0-9_]*_SHADOW(?:_[A-Z0-9_]+)?|OMB_REVIEW_CAPTURE|OMB_DECISION_REPORT")
COMMAND = re.compile(r"(?:--)?shadow(?:-[a-z0-9]+)*")
CLASS = re.compile(r"Shadow[A-Z][A-Za-z0-9_]*")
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


def _is_regular_repo_file(root: Path, rel: str) -> bool:
    rel_path = Path(rel)
    parts = rel_path.parts
    if not parts or rel_path.is_absolute() or ".." in parts:
        return False
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        dir_fd = os.open(root, dir_flags)
        try:
            for part in parts[:-1]:
                next_fd = os.open(part, dir_flags, dir_fd=dir_fd)
                os.close(dir_fd)
                dir_fd = next_fd
            st = os.stat(parts[-1], dir_fd=dir_fd, follow_symlinks=False)
            return stat.S_ISREG(st.st_mode)
        finally:
            os.close(dir_fd)
    except OSError:
        return False


def _identity(row):
    return {"project": row["project"], "id": row["id"], "revision": row["revision"]}


def _identity_sort_key(item):
    return item["project"], item["id"], item["revision"]


def warning_names(profile):
    _validate_profile_dict(profile, Path("<profile>"))
    warnings = set()
    if profile.get("missing_ledger", "warn") == "warn":
        warnings.add("missing_ledger")
    for group in ("companion_path_rules", "invariant_rules"):
        rules = profile.get(group)
        if rules is None:
            continue
        seen = set()
        for rule in rules:
            name = rule.get("name")
            if not label(name) or name in seen:
                raise ValueError("invalid or duplicate profile rule")
            seen.add(name)
            if rule.get("enforcement", "block") == "warn":
                warnings.add(group + "." + name)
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
    observed = set()
    observed_by_file = defaultdict(set)
    aliases = set()
    versions = {}
    missed = []
    scanned = 0
    for name in _files(root):
        if set(Path(name).parts) & EXCLUDED or name.startswith("runner/src/omb_runner/experiments/"):
            continue
        try:
            raw = read_repo_regular_bytes(root, name, MAX_SOURCE_BYTES)
            tree = ast.parse(raw, filename=name)
        except (OSError, SyntaxError, ValueError, RecursionError):
            missed.append(name)
            continue
        scanned += 1
        for symbol in _tokens(tree):
            observed.add((name, symbol))
            observed_by_file[name].add(symbol)
        for stmt in tree.body:
            if (
                isinstance(stmt, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "VERSION" for t in stmt.targets)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            ):
                versions[name] = stmt.value.value

    missing, pending, changed = [], [], []
    availability = {}
    for row in registry.entries.values():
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
        if project is not None and row["project"] != project:
            continue
        ident = _identity(row)
        if not available:
            (missing if origin == "main" else pending).append(ident)
        elif markers and not all((source, marker) in observed for marker in markers):
            missing.append(ident)
        if source in versions and "version" in row and versions[source] != row["version"]:
            changed.append(ident)

    unregistered_by_marker = defaultdict(set)
    for file_path, marker in observed - aliases:
        unregistered_by_marker[marker].add(file_path)

    warnings = None
    if current_warnings is not None:
        declared = {
            row["source"]
            for row in registry.entries.values()
            if row["project"] == project and row["category"] == "warn"
        }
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
