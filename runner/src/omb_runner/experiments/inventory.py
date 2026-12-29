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
SUBCOMMAND = re.compile(r"shadow-[a-z0-9]+(?:-[a-z0-9]+)* [a-z][a-z0-9_-]*")
CLASS = re.compile(r"Shadow[A-Z][A-Za-z0-9_]*")
SCOPE = re.compile(r"scope=[a-z][a-z0-9_-]*")
EXCLUDED = {"test", "tests", "validation", "fixtures", "examples", "vendor", ".venv", "__pycache__"}
MAX_SOURCE_BYTES = 2**21


def _docstring_nodes(tree):
    nodes = set()
    for parent in ast.walk(tree):
        if (
            isinstance(parent, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and parent.body
            and isinstance(parent.body[0], ast.Expr)
            and isinstance(parent.body[0].value, ast.Constant)
            and isinstance(parent.body[0].value.value, str)
        ):
            nodes.add(parent.body[0].value)
    return nodes


def _choice_values(node):
    if not isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return None
    values = []
    for element in node.elts:
        if not (isinstance(element, ast.Constant) and isinstance(element.value, str)):
            return None
        values.append(element.value)
    return values


def _is_choices_target(node):
    if isinstance(node, ast.Name):
        name = node.id.casefold()
    elif isinstance(node, ast.Attribute):
        name = node.attr.casefold()
    else:
        return False
    return name == "choices" or name.endswith("_choices")


def _choice_declarations(tree):
    constants = defaultdict(list)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            values = _choice_values(node.value)
            if values is not None:
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        constants[target.id].append(((node.lineno, node.col_offset), values))

    def resolve(node, position):
        values = _choice_values(node)
        if values is not None:
            return values
        if isinstance(node, ast.Name):
            preceding = [
                item for item in constants.get(node.id, []) if item[0] <= position
            ]
            if preceding:
                return max(preceding, key=lambda item: item[0])[1]
        return None

    declarations = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            if any(_is_choices_target(target) for target in node.targets):
                values = resolve(node.value, (node.lineno, node.col_offset))
                if values is not None:
                    declarations.append((node.lineno, node.col_offset, values))
        elif isinstance(node, ast.AnnAssign):
            if _is_choices_target(node.target) and node.value is not None:
                values = resolve(node.value, (node.lineno, node.col_offset))
                if values is not None:
                    declarations.append((node.lineno, node.col_offset, values))
        elif isinstance(node, ast.Call):
            for keyword in node.keywords:
                if keyword.arg == "choices":
                    position = (keyword.value.lineno, keyword.value.col_offset)
                    values = resolve(keyword.value, position)
                    if values is not None:
                        declarations.append((position[0], position[1], values))
    return declarations


def _scan_ast(tree):
    """Explicit markers only. Do not treat CSS, comments or lexical shadowing as features."""
    symbols = set()
    docstrings = _docstring_nodes(tree)
    commands = []
    explicit_subcommands = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and CLASS.fullmatch(node.name):
            symbols.add(node.name)
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        if node in docstrings:
            continue
        name = node.value
        sub = name.removeprefix("decision-ops ")
        if FLAG.fullmatch(name) or COMMAND.fullmatch(name) or SCOPE.fullmatch(name) or name == "weekly_shadow":
            symbols.add(name)
        if COMMAND.fullmatch(sub):
            commands.append((node.lineno, node.col_offset, sub))
        elif SUBCOMMAND.fullmatch(sub):
            explicit_subcommands.add(sub)
    ordered_commands = sorted(set(commands))
    choice_commands = set()
    for line, col, values in _choice_declarations(tree):
        preceding = [command for command in ordered_commands if (command[0], command[1]) <= (line, col)]
        if preceding:
            command = preceding[-1][2]
        else:
            distinct = {item[2] for item in ordered_commands}
            command = next(iter(distinct)) if len(distinct) == 1 else None
        if command is None:
            continue
        choice_commands.add(command)
        for value in values:
            candidate = f"{command} {value}"
            if SUBCOMMAND.fullmatch(candidate):
                symbols.add(candidate)
    for subcommand in explicit_subcommands:
        if subcommand.split(" ", 1)[0] not in choice_commands:
            symbols.add(subcommand)
    return symbols


def _markers(row):
    for alias in row["entry_points"]:
        parts = alias.removeprefix("decision-ops ").split(" ")
        if len(parts) >= 2:
            candidate = f"{parts[0]} {parts[1]}"
            if SUBCOMMAND.fullmatch(candidate):
                yield candidate
                continue
        marker = parts[0]
        if (
            FLAG.fullmatch(marker)
            or COMMAND.fullmatch(marker)
            or CLASS.fullmatch(marker)
            or SCOPE.fullmatch(marker)
            or marker == "weekly_shadow"
        ):
            yield marker


def _marker_present(marker: str, symbols: set[str]) -> bool:
    return marker in symbols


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
        *sources,
    )
    integrated.update(os.fsdecode(p) for p in out.split(b"\0") if p)
    return integrated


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
    for name in _files(root):
        if set(Path(name).parts) & EXCLUDED or name.startswith("runner/src/omb_runner/experiments/"):
            continue
        try:
            raw = read_repo_regular_bytes(root, name, MAX_SOURCE_BYTES)
            tree = ast.parse(raw, filename=name)
        except (OSError, SyntaxError, ValueError, RecursionError):
            if not repo_path_is_absent(root, name):
                missed.append(name)
            continue
        scanned += 1
        scanned_files.add(name)
        symbols = _scan_ast(tree)
        observed_by_file[name].update(symbols)
        for stmt in tree.body:
            if (
                isinstance(stmt, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "VERSION" for t in stmt.targets)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            ):
                versions[name] = stmt.value.value

    rows = [
        row
        for row in registry.entries.values()
        if project is None or row["project"] == project
    ]
    unscanned = set(missed)
    availability = {}
    absent_non_main_sources = set()
    for row in rows:
        source, origin = row["source"], row["origin"]
        if origin in ("external", "planned") or source in unscanned:
            continue
        if source not in availability:
            availability[source] = is_regular_repo_file(root, source)
        if not availability[source] and origin != "main":
            absent_non_main_sources.add(source)
    integrated = _integrated_sources(root, absent_non_main_sources)
    missing, pending, changed = [], [], []
    aliases = set()
    for row in rows:
        source, origin = row["source"], row["origin"]
        if origin in ("external", "planned"):
            continue
        if source in unscanned:
            continue
        available = availability[source]
        ident = _identity(row)
        if not available:
            (missing if origin == "main" or source in integrated else pending).append(ident)
            continue
        if source not in scanned_files:
            if source.endswith(".py"):
                unscanned.add(source)
            continue
        markers = set(_markers(row))
        symbols = observed_by_file[source]
        for marker in markers:
            if _marker_present(marker, symbols):
                aliases.add((source, marker))
                if " " in marker:
                    aliases.add((source, marker.split(" ", 1)[0]))
        if markers and not all(_marker_present(marker, symbols) for marker in markers):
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
        "unscanned": sorted(sanitize_utf8_text(path) for path in unscanned),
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
