"""Static inventory of declarations. Never import or run the scanned project."""

import ast
import os
import re
import subprocess
from collections import ChainMap, defaultdict
from dataclasses import dataclass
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


def _marker(value, *, entry_point=False):
    value = value.removeprefix("decision-ops ")
    if entry_point:
        first, _, rest = value.partition(" ")
        subcommand = f"{first} {rest.partition(' ')[0]}"
        value = subcommand if SUBCOMMAND.fullmatch(subcommand) else first
    if (
        FLAG.fullmatch(value)
        or COMMAND.fullmatch(value)
        or SUBCOMMAND.fullmatch(value)
        or SCOPE.fullmatch(value)
        or value == "weekly_shadow"
        or (entry_point and CLASS.fullmatch(value))
    ):
        return value
    return None


@dataclass(frozen=True)
class _ShadowParser:
    command: str


class _ShadowChoices(ast.NodeVisitor):
    """Resolve local argparse declarations and literal constants without running the source."""

    def __init__(self):
        self.bindings = ChainMap()
        self.function_bindings = self.bindings
        self.functions = []
        self.domains = defaultdict(set)

    def visit_Module(self, node):
        self.generic_visit(node)
        # Function bodies can read globals assigned after their definitions.
        # Visiting a body can queue nested functions with the same late binding rule.
        for function, enclosing in self.functions:
            self._visit_function_body(function, enclosing)

    def _resolve(self, node):
        if isinstance(node, ast.Name):
            return self.bindings.get(node.id)
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            values = [_string(element) for element in node.elts]
            if None not in values:
                return tuple(values)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_parser"
        ):
            name = node.args[0] if node.args else _keyword(node, "name")
            command = self._resolve(name)
            if isinstance(command, str) and command.startswith("shadow-") and COMMAND.fullmatch(command):
                return _ShadowParser(command)
        return _string(node)

    def _assign(self, targets, value):
        for target in targets:
            if isinstance(target, ast.Name):
                self.bindings[target.id] = value
            elif isinstance(target, (ast.Tuple, ast.List)):
                self._assign(target.elts, None)
            elif isinstance(target, ast.Starred):
                self._assign([target.value], None)

    def visit_Assign(self, node):
        self.visit(node.value)
        self._assign(node.targets, self._resolve(node.value))

    def visit_AnnAssign(self, node):
        if node.value is not None:
            self.visit(node.value)
            self._assign([node.target], self._resolve(node.value))

    def visit_AugAssign(self, node):
        self.visit(node.value)
        self._assign([node.target], None)

    def visit_Delete(self, node):
        self._assign(node.targets, None)

    def visit_FunctionDef(self, node):
        self.functions.append((node, self.function_bindings))

    visit_AsyncFunctionDef = visit_FunctionDef

    def _visit_function_body(self, node, enclosing):
        args = node.args
        params = args.posonlyargs + args.args + args.kwonlyargs
        outer = self.bindings
        self.bindings = enclosing.new_child({param.arg: None for param in params})
        self.function_bindings = self.bindings
        for param in (args.vararg, args.kwarg):
            if param is not None:
                self.bindings[param.arg] = None
        for stmt in node.body:
            self.visit(stmt)
        self.bindings = self.function_bindings = outer

    def visit_ClassDef(self, node):
        outer = self.bindings
        # A class namespace is visible in its own body, while methods close over
        # the nearest enclosing function or the module.
        self.bindings = self.function_bindings.new_child()
        for stmt in node.body:
            self.visit(stmt)
        self.bindings = outer

    def visit_Call(self, node):
        # The positional domain extends the command identity. Other choices are options or data.
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_argument"
            and node.args
            and _string(node.args[0]) == "domain"
        ):
            parser = self._resolve(node.func.value)
            if isinstance(parser, _ShadowParser):
                values = self._resolve(_keyword(node, "choices"))
                if isinstance(values, tuple):
                    markers = (f"{parser.command} {value}" for value in values)
                    self.domains[parser.command].update(
                        marker for marker in markers if SUBCOMMAND.fullmatch(marker)
                    )
        self.generic_visit(node)


def _string(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _keyword(call, name):
    return next((keyword.value for keyword in call.keywords if keyword.arg == name), None)


def _scan_ast(tree):
    """Explicit markers only. Do not treat CSS, comments or lexical shadowing as features."""
    symbols = set()
    choices = _ShadowChoices()
    choices.visit(tree)
    docstrings = _docstring_nodes(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and CLASS.fullmatch(node.name):
            symbols.add(node.name)
        value = _string(node)
        if value is None or node in docstrings:
            continue
        marker = _marker(value)
        if marker is not None and not (
            SUBCOMMAND.fullmatch(marker) and marker.split(" ", 1)[0] in choices.domains
        ):
            symbols.add(marker)
    for markers in choices.domains.values():
        symbols.update(markers)
    return symbols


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


def _files(root: Path):
    out = _git(root, "ls-files", "-co", "--exclude-standard", "-z", "--", "*.py")
    return sorted({os.fsdecode(p) for p in out.split(b"\0") if p})


def _integrated_sources(root: Path, sources: set[str]) -> tuple[set[str], set[str]]:
    """Return paths proven integrated and paths with insufficient history."""
    if not sources:
        return set(), set()
    out = _git(root, "ls-files", "--cached", "-z")
    indexed = {os.fsdecode(p) for p in out.split(b"\0") if p}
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
    for name in _files(root):
        if set(Path(name).parts) & EXCLUDED or name.startswith("runner/src/omb_runner/experiments/"):
            continue
        try:
            raw = read_repo_regular_bytes(root, name, MAX_SOURCE_BYTES)
            tree = ast.parse(raw, filename=name)
            symbols = _scan_ast(tree)
        except (OSError, SyntaxError, ValueError, RecursionError):
            if not repo_path_is_absent(root, name):
                missed.append(name)
            continue
        scanned += 1
        scanned_files.add(name)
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
    local_rows = [row for row in rows if row["origin"] not in ("external", "planned")]
    paths = {
        path for row in local_rows
        for path in (row["source"], *row.get("marker_sources", []), *row.get("marker_references", []))
    }
    unscanned = set(missed)
    availability = {path: is_regular_repo_file(root, path) for path in paths - unscanned}
    unscanned.update(
        path for path, available in availability.items()
        if available and path.endswith(".py") and path not in scanned_files
    )
    absent_non_main_sources = {
        row["source"] for row in local_rows
        if row["origin"] != "main" and availability.get(row["source"]) is False
    }
    integrated, unknown = _integrated_sources(root, absent_non_main_sources)
    missing, pending, changed = [], [], []
    aliases = set()
    for row in local_rows:
        source, origin = row["source"], row["origin"]
        marker_sources = set(row.get("marker_sources", [source]))
        marker_paths = marker_sources.union(row.get("marker_references", []))
        markers = set(_markers(row))
        matched = set()
        for path in marker_paths:
            if path in scanned_files and availability[path]:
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
