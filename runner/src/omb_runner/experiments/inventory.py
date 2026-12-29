"""Static inventory of declarations. Never import or run the scanned project."""

import ast
import os
import subprocess
from collections import defaultdict
from pathlib import Path

from ..repo_profile import _validate_profile_dict
from ..utf8_safe import sanitize_utf8_text
from .ast_scan import SCOPE, _collect_scopes, _marker, _module_version, _scan_ast
from .registry import PROJECT, is_planned, read_repo_regular_bytes, repo_path_is_absent, repo_path_state

EXCLUDED = {"test", "tests", "validation", "fixtures", "examples", "vendor", ".venv", "__pycache__"}
MAX_SOURCE_BYTES = 2**21


def _markers(row):
    for alias in row["entry_points"]:
        marker = _marker(alias, entry_point=True)
        if marker is not None:
            yield marker


def _warning_label(identity):
    group, name, scope = identity
    if group is None:
        return name
    escaped = name.replace("%", "%25").replace("@", "%40")
    base = f"{group}.{escaped}"
    return base if scope == "both" else f"{base}@{scope}"


def _entry_scope(row):
    for alias in row["entry_points"]:
        if SCOPE.fullmatch(alias):
            return alias.split("=", 1)[1]
    return "both"


def _git(root: Path, *args: str) -> bytes:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_OPTIONAL_LOCKS="0",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_NO_LAZY_FETCH="1",
        GIT_ALLOW_PROTOCOL="",
        GIT_TERMINAL_PROMPT="0",
    )
    return subprocess.run(
        [
            "git",
            "--no-replace-objects",
            "--no-pager",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "log.showSignature=false",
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


def _inventory_paths(root: Path):
    out = _git(root, "ls-files", "--cached", "-t", "-z")
    indexed, sparse = set(), set()
    for item in out.split(b"\0"):
        if not item:
            continue
        path = os.fsdecode(item[2:])
        indexed.add(path)
        if item.startswith(b"S "):
            sparse.add(path)
    out = _git(root, "ls-files", "--others", "--exclude-standard", "-z", "--", "*.py")
    untracked = {os.fsdecode(p) for p in out.split(b"\0") if p}
    python_paths = {path for path in indexed if path.endswith(".py")}
    return sorted(python_paths | untracked), sparse, indexed


def _integrated_sources(root: Path, sources: set[str], indexed: set[str]) -> tuple[set[str], set[str]]:
    """Return paths proven integrated and paths with insufficient history."""
    if not sources:
        return set(), set()
    integrated = sources & indexed
    remaining = sources - integrated
    if not remaining:
        return integrated, set()
    try:
        _git(root, "rev-parse", "--verify", "--quiet", "HEAD")
    except subprocess.CalledProcessError:
        # An initialized repository with no commits yet has no history to consult.
        return integrated, set()
    out = _git(
        root,
        "log",
        "--no-show-signature",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "--no-color",
        "--no-notes",
        "--no-decorate",
        "--format=",
        "--name-only",
        "-z",
        "--",
        *sorted(remaining),
    )
    integrated.update(os.fsdecode(p) for p in out.split(b"\0") if p)
    unknown = sources - integrated
    if unknown and _git(root, "rev-parse", "--is-shallow-repository").strip() == b"true":
        return integrated, unknown
    return integrated, set()


def _identity(row):
    return {"project": row["project"], "id": row["id"], "revision": row["revision"]}


def _identity_sort_key(item):
    return item["project"], item["id"], item["revision"]


def _warning_identities(profile):
    try:
        _validate_profile_dict(profile, Path("<profile>"))
    except (TypeError, ValueError):
        raise ValueError("invalid profile") from None
    warnings = set()
    if profile.get("missing_ledger", "warn") == "warn":
        warnings.add((None, "missing_ledger", "profile"))
    for group in ("companion_path_rules", "invariant_rules"):
        rules = profile.get(group)
        if rules is None:
            continue
        for rule in rules:
            if rule.get("enforcement", "block") == "warn":
                warnings.add((group, rule["name"], rule.get("scope", "both")))
    return warnings


def warning_names(profile):
    return {_warning_label(identity) for identity in _warning_identities(profile)}


def inventory(registry, root: Path, *, profile=None, project=None):
    if project is not None and (not isinstance(project, str) or not PROJECT.fullmatch(project)):
        raise ValueError("invalid project")
    current_warnings = None
    if profile is not None:
        if not project:
            raise ValueError("an explicit profile requires --project")
        current_warnings = _warning_identities(profile)
    root = _require_git_root(root)
    observed_by_file = defaultdict(set)
    versions = {}
    missed = []
    scanned_files = set()
    scanned = 0
    files, sparse, indexed = _inventory_paths(root)
    for name in files:
        if set(Path(name).parts) & EXCLUDED or name.startswith("runner/src/omb_runner/experiments/"):
            continue
        try:
            raw = read_repo_regular_bytes(root, name, MAX_SOURCE_BYTES)
            tree = ast.parse(raw, filename=name)
            scopes = _collect_scopes(tree)
            symbols, unresolved = _scan_ast(tree, scopes)
            version = _module_version(tree, scopes)
        except (OSError, SyntaxError, ValueError, RecursionError):
            if name in sparse or not repo_path_is_absent(root, name):
                missed.append(name)
            continue
        scanned += 1
        scanned_files.add(name)
        observed_by_file[name].update(symbols)
        if unresolved:
            missed.append(name)
        if version is not None:
            versions[name] = version

    rows = [
        row
        for row in registry.entries.values()
        if project is None or row["project"] == project
    ]
    local_rows = [row for row in rows if row["origin"] != "external" and not is_planned(row)]
    paths = {
        path for row in local_rows
        for path in (row["source"], *row.get("marker_sources", []), *row.get("marker_references", []))
    }
    unscanned = set(missed)
    states = {path: repo_path_state(root, path) for path in paths - unscanned}
    availability = {path: state == "regular" for path, state in states.items()}
    unscanned.update(
        path for path, state in states.items()
        if state == "unverified"
        or (state == "absent" and path in sparse)
        or (state == "regular" and path.endswith(".py") and path not in scanned_files)
    )
    absent_non_main_sources = {
        row["source"] for row in local_rows
        if row["origin"] != "main" and states.get(row["source"]) == "absent" and row["source"] not in unscanned
    }
    integrated, unknown = _integrated_sources(root, absent_non_main_sources, indexed)
    missing, pending, changed = [], [], []
    aliases = set()
    for row in local_rows:
        source, origin = row["source"], row["origin"]
        marker_sources = set(row.get("marker_sources", [source]))
        marker_paths = marker_sources.union(row.get("marker_references", []))
        markers = set(_markers(row))
        matched = set()
        for path in marker_paths:
            if path in scanned_files and availability.get(path, True):
                observed = markers & observed_by_file[path]
                if path in marker_sources:
                    matched.update(observed)
                for marker in observed:
                    aliases.add((path, marker))
                    if " " in marker:
                        aliases.add((path, marker.split(" ", 1)[0]))
        if source in unscanned:
            continue
        ident = _identity(row)
        if not availability[source]:
            if origin == "main" or source in integrated:
                missing.append(ident)
            elif source not in unknown:
                pending.append(ident)
            continue
        if (
            (source in scanned_files or "marker_sources" in row)
            and markers - matched
            and unscanned.isdisjoint(marker_sources)
        ):
            missing.append(ident)
        if source in scanned_files and "version" in row and versions.get(source) != row["version"]:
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
                declared.add((None, "missing_ledger", "profile"))
            else:
                scope = _entry_scope(row)
                if scope == "profile":
                    declared.add((None, row["source"], scope))
                else:
                    group, separator, name = row["source"].partition(".")
                    if not separator:
                        group, name = None, row["source"]
                    declared.add((group, name, scope))
        warnings = {
            "project": project,
            "unregistered": sorted(_warning_label(item) for item in current_warnings - declared),
            "no_longer_warn": sorted(_warning_label(item) for item in declared - current_warnings),
            "matched": sorted(_warning_label(item) for item in current_warnings & declared),
        }

    return {
        "project": project,
        "scanned_files": scanned,
        "unscanned": sorted(sanitize_utf8_text(path) for path in unscanned | unknown),
        "unregistered": [
            {"marker": marker, "files": sorted(sanitize_utf8_text(path) for path in files)}
            for marker, files in sorted(unregistered_by_marker.items())
        ],
        "missing": sorted(missing, key=_identity_sort_key),
        "pending_source": sorted(pending, key=_identity_sort_key),
        "version_changed": sorted(changed, key=_identity_sort_key),
        "profile": warnings,
        "advisory_only": True,
    }
