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
from .registry import PROJECT, read_repo_regular_bytes, repo_path_is_absent, repo_path_state

FLAG = re.compile(r"[A-Z][A-Z0-9_]*_SHADOW(?:_[A-Z0-9_]+)?|OMB_REVIEW_CAPTURE|OMB_DECISION_REPORT")
COMMAND = re.compile(r"(?:--)?shadow(?:-[a-z0-9]+)*")
SUBCOMMAND = re.compile(r"shadow-[a-z0-9]+(?:-[a-z0-9]+)* [a-z][a-z0-9_-]*")
CLASS = re.compile(r"Shadow[A-Z][A-Za-z0-9_]*")
SCOPE = re.compile(r"scope=[a-z][a-z0-9_-]*")
EXCLUDED = {"test", "tests", "validation", "fixtures", "examples", "vendor", ".venv", "__pycache__"}
MAX_SOURCE_BYTES = 2**21
MAX_STATIC_CHARS = 262144
MAX_STATIC_ITEMS = 8192
MAX_STATIC_WORK = 4 * 1024 * 1024
MUTATING_LIST_METHODS = frozenset(
    {
        "append",
        "extend",
        "insert",
        "remove",
        "pop",
        "clear",
        "sort",
        "reverse",
        "__setitem__",
        "__delitem__",
        "__iadd__",
        "__imul__",
    }
)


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


@dataclass(frozen=True)
class _ShadowSubparsers:
    command: str


@dataclass(frozen=True)
class _ShadowSubcommandParser:
    command: str


def _targets_name(target, name: str) -> bool:
    if isinstance(target, ast.Name):
        return target.id == name
    if isinstance(target, (ast.Tuple, ast.List)):
        return any(_targets_name(elt, name) for elt in target.elts)
    if isinstance(target, ast.Starred):
        return _targets_name(target.value, name)
    return False


def _mutates_module_name(node, name: str) -> bool:
    if isinstance(
        node,
        (
            ast.FunctionDef,
            ast.AsyncFunctionDef,
            ast.ClassDef,
            ast.Lambda,
            ast.ListComp,
            ast.SetComp,
            ast.DictComp,
            ast.GeneratorExp,
        ),
    ):
        return False
    if isinstance(node, ast.Assign):
        if any(_targets_name(target, name) for target in node.targets):
            return True
    elif isinstance(node, ast.AnnAssign):
        if node.value is not None and _targets_name(node.target, name):
            return True
    elif isinstance(node, ast.AugAssign):
        if _targets_name(node.target, name):
            return True
    elif isinstance(node, ast.Delete):
        if any(_targets_name(target, name) for target in node.targets):
            return True
    elif isinstance(node, (ast.For, ast.AsyncFor)):
        if _targets_name(node.target, name):
            return True
    elif isinstance(node, (ast.With, ast.AsyncWith)):
        if any(item.optional_vars is not None and _targets_name(item.optional_vars, name) for item in node.items):
            return True
    elif isinstance(node, (ast.Import, ast.ImportFrom)):
        if any((alias.asname or alias.name.split(".", 1)[0]) == name for alias in node.names):
            return True
    elif isinstance(node, ast.NamedExpr):
        if node.target.id == name:
            return True
    elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
        if node.name == name:
            return True
    elif isinstance(node, ast.MatchMapping):
        if node.rest == name:
            return True
    return any(_mutates_module_name(child, name) for child in ast.iter_child_nodes(node))


def _module_version(tree):
    version = None
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            if any(_targets_name(target, "VERSION") for target in stmt.targets):
                direct = (
                    any(isinstance(target, ast.Name) and target.id == "VERSION" for target in stmt.targets)
                    and not any(
                        not isinstance(target, ast.Name) and _targets_name(target, "VERSION")
                        for target in stmt.targets
                    )
                )
                version = _string(stmt.value) if direct else None
            elif _mutates_module_name(stmt.value, "VERSION"):
                version = None
        elif isinstance(stmt, ast.AnnAssign):
            if stmt.value is not None:
                if _targets_name(stmt.target, "VERSION"):
                    version = _string(stmt.value) if isinstance(stmt.target, ast.Name) else None
                elif _mutates_module_name(stmt.value, "VERSION"):
                    version = None
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if stmt.name == "VERSION":
                version = None
        elif _mutates_module_name(stmt, "VERSION"):
            version = None
    return version


def _binding_key(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _binding_key(node.value)
        if base is not None:
            return ("attr", base, node.attr)
    return None


def _key_is_descendant(key, base):
    if not isinstance(key, tuple):
        return False
    current = key
    while isinstance(current, tuple) and len(current) == 3 and current[0] == "attr":
        current = current[1]
        if current == base:
            return True
    return False


class _ShadowChoices(ast.NodeVisitor):
    """Resolve local argparse declarations and literal constants without running the source."""

    def __init__(self):
        self.bindings = ChainMap()
        self.function_bindings = self.bindings
        self.functions = []
        self.domains = {}
        self.unresolved = set()
        self.commands = set()
        self.choice_sources = []
        self.work = 0

    def visit_Module(self, node):
        self.generic_visit(node)
        # Function bodies can read globals assigned after their definitions.
        # Visiting a body can queue nested functions with the same late binding rule.
        for function, enclosing in self.functions:
            self._visit_function_body(function, enclosing)

    def _charge(self, amount):
        self.work += amount
        if self.work > MAX_STATIC_WORK:
            raise ValueError("static evaluation limit exceeded")

    def _mark_unresolved(self, command):
        self.unresolved.add(command)
        self.domains.pop(command, None)
        self.choice_sources = [
            (source, owner) for source, owner in self.choice_sources if owner != command
        ]

    def _drop_descendants(self, key):
        for mapping in self.bindings.maps:
            for existing in [item for item in mapping if _key_is_descendant(item, key)]:
                del mapping[existing]

    def _bind(self, key, value):
        self._drop_descendants(key)
        self.bindings[key] = value

    def _invalidate_identity(self, value):
        for mapping in self.bindings.maps:
            for key, bound in list(mapping.items()):
                if bound is value:
                    mapping[key] = None

    def _mutate(self, value):
        if isinstance(value, list):
            for source, command in list(self.choice_sources):
                if source is value:
                    self._mark_unresolved(command)
            self.choice_sources = [
                (source, command) for source, command in self.choice_sources if source is not value
            ]
            self._invalidate_identity(value)

    def _invalidate_key(self, key):
        if key is None:
            return
        for mapping in self.bindings.maps:
            if key in mapping:
                mapping[key] = None
                break

    def _invalidate_container(self, node):
        key = _binding_key(node)
        value = self.bindings.get(key) if key is not None else None
        if isinstance(value, list):
            self._mutate(value)
        elif key is not None:
            self._invalidate_key(key)

    def _resolve(self, node):
        if isinstance(node, ast.Name):
            return self.bindings.get(node.id)
        if isinstance(node, ast.Attribute):
            if not isinstance(node.ctx, ast.Load):
                return None
            key = _binding_key(node)
            return self.bindings.get(key) if key is not None else None
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            values = []
            for element in node.elts:
                if isinstance(element, ast.Starred):
                    items = self._resolve(element.value)
                    if isinstance(items, _ShadowSubparsers):
                        self._mark_unresolved(items.command)
                        return None
                    if not isinstance(items, (tuple, list, frozenset)):
                        return None
                    if len(values) + len(items) > MAX_STATIC_ITEMS:
                        raise ValueError("static evaluation limit exceeded")
                    self._charge(len(items))
                    values.extend(items)
                else:
                    item = self._resolve(element)
                    if isinstance(item, _ShadowSubparsers):
                        self._mark_unresolved(item.command)
                        return None
                    if not isinstance(item, str):
                        return None
                    if len(values) + 1 > MAX_STATIC_ITEMS:
                        raise ValueError("static evaluation limit exceeded")
                    self._charge(1)
                    values.append(item)
            if isinstance(node, ast.List):
                return values
            if isinstance(node, ast.Set):
                return frozenset(values)
            return tuple(values)
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                for part in (key, value):
                    if part is not None:
                        resolved = self._resolve(part)
                        if isinstance(resolved, _ShadowSubparsers):
                            self._mark_unresolved(resolved.command)
                            return None
            return None
        if isinstance(node, ast.BinOp):
            left = self._resolve(node.left)
            right = self._resolve(node.right)
            for value in (left, right):
                if isinstance(value, _ShadowSubparsers):
                    self._mark_unresolved(value.command)
                    return None
            if isinstance(node.op, ast.Add) and (
                (isinstance(left, tuple) and isinstance(right, tuple))
                or (isinstance(left, list) and isinstance(right, list))
                or (isinstance(left, str) and isinstance(right, str))
            ):
                if isinstance(left, str):
                    size = len(left) + len(right)
                    if size > MAX_STATIC_CHARS:
                        raise ValueError("static evaluation limit exceeded")
                    self._charge(size)
                    return left + right
                size = len(left) + len(right)
                if size > MAX_STATIC_ITEMS:
                    raise ValueError("static evaluation limit exceeded")
                self._charge(size)
                return left + right
            if isinstance(node.op, ast.BitOr) and isinstance(left, frozenset) and isinstance(right, frozenset):
                size = len(left) + len(right)
                if size > MAX_STATIC_ITEMS:
                    raise ValueError("static evaluation limit exceeded")
                self._charge(size)
                return left | right
            return None
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute):
                if node.func.attr == "add_parser":
                    target = self._resolve(node.func.value)
                    name = self._resolve(node.args[0] if node.args else _keyword(node, "name"))
                    if isinstance(target, _ShadowSubparsers):
                        if isinstance(name, str):
                            return _ShadowSubcommandParser(f"{target.command} {name}")
                        return None
                    if isinstance(name, str) and name.startswith("shadow-") and COMMAND.fullmatch(name):
                        self.commands.add(name)
                        return _ShadowParser(name)
                    return None
                if node.func.attr == "add_subparsers":
                    target = self._resolve(node.func.value)
                    if isinstance(target, _ShadowParser):
                        return _ShadowSubparsers(target.command)
                    return None
            elif (
                isinstance(node.func, ast.Name)
                and node.func.id == "command"
                and self.bindings.get("command") is None
            ):
                name = self._resolve(node.args[0] if node.args else _keyword(node, "name"))
                if isinstance(name, str) and name.startswith("shadow-") and COMMAND.fullmatch(name):
                    self.commands.add(name)
                    return _ShadowParser(name)
        return _string(node)

    def _assign(self, targets, value):
        for target in targets:
            if isinstance(target, ast.Name):
                self._bind(target.id, value)
            elif isinstance(target, ast.Attribute):
                key = _binding_key(target)
                if key is not None:
                    self._bind(key, value)
                elif isinstance(value, _ShadowSubparsers):
                    self._mark_unresolved(value.command)
            elif isinstance(target, (ast.Tuple, ast.List)):
                self._assign(target.elts, None)
                if isinstance(value, _ShadowSubparsers):
                    self._mark_unresolved(value.command)
            elif isinstance(target, ast.Starred):
                self._assign([target.value], None)
                if isinstance(value, _ShadowSubparsers):
                    self._mark_unresolved(value.command)
            elif isinstance(target, ast.Subscript):
                self._invalidate_container(target.value)
                if isinstance(value, _ShadowSubparsers):
                    self._mark_unresolved(value.command)

    def visit_Assign(self, node):
        self.visit(node.value)
        self._assign(node.targets, self._resolve(node.value))

    def visit_AnnAssign(self, node):
        if node.value is not None:
            self.visit(node.value)
            self._assign([node.target], self._resolve(node.value))

    def visit_AugAssign(self, node):
        self.visit(node.value)
        target = node.target
        if isinstance(target, ast.Subscript):
            self._invalidate_container(target.value)
        elif isinstance(target, ast.Name):
            old = self.bindings.get(target.id)
            if isinstance(old, list):
                self._mutate(old)
        elif isinstance(target, ast.Attribute):
            key = _binding_key(target)
            old = self.bindings.get(key) if key is not None else None
            if isinstance(old, list):
                self._mutate(old)
        self._assign([target], None)

    def _delete_target(self, target):
        if isinstance(target, ast.Name):
            self._bind(target.id, None)
        elif isinstance(target, ast.Attribute):
            key = _binding_key(target)
            if key is not None:
                self._bind(key, None)
        elif isinstance(target, ast.Subscript):
            self._invalidate_container(target.value)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for element in target.elts:
                self._delete_target(element)
        elif isinstance(target, ast.Starred):
            self._delete_target(target.value)

    def visit_Delete(self, node):
        for target in node.targets:
            self._delete_target(target)

    def visit_For(self, node):
        self.visit(node.iter)
        self._assign([node.target], None)
        for stmt in node.body:
            self.visit(stmt)
        for stmt in node.orelse:
            self.visit(stmt)

    visit_AsyncFor = visit_For

    def visit_With(self, node):
        for item in node.items:
            self.visit(item.context_expr)
            if item.optional_vars is not None:
                self._assign([item.optional_vars], None)
        for stmt in node.body:
            self.visit(stmt)

    visit_AsyncWith = visit_With

    def visit_NamedExpr(self, node):
        self.visit(node.value)
        self._assign([node.target], self._resolve(node.value))

    def visit_ExceptHandler(self, node):
        if node.type is not None:
            self.visit(node.type)
        if node.name is not None:
            self._bind(node.name, None)
        for stmt in node.body:
            self.visit(stmt)

    def visit_Import(self, node):
        for alias in node.names:
            self._bind(alias.asname or alias.name.split(".", 1)[0], None)

    visit_ImportFrom = visit_Import

    def visit_FunctionDef(self, node):
        for decorator in node.decorator_list:
            self.visit(decorator)
            self._resolve(decorator)
        self._bind(node.name, None)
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
        self._bind(node.name, None)

    def _add_command_marker(self, command, marker):
        if command not in self.unresolved:
            self.domains.setdefault(command, set()).add(marker)

    def _record_values(self, command, values):
        if command in self.unresolved:
            return
        if isinstance(values, (tuple, list, frozenset)):
            if isinstance(values, list):
                self.choice_sources.append((values, command))
            markers = (f"{command} {value}" for value in values)
            self.domains.setdefault(command, set()).update(
                marker for marker in markers if SUBCOMMAND.fullmatch(marker)
            )
        else:
            self._mark_unresolved(command)

    def visit_Expr(self, node):
        resolved = self._resolve(node.value)
        if isinstance(resolved, _ShadowSubparsers):
            self._mark_unresolved(resolved.command)
        self.generic_visit(node)

    def visit_Return(self, node):
        if node.value is not None:
            resolved = self._resolve(node.value)
            if isinstance(resolved, _ShadowSubparsers):
                self._mark_unresolved(resolved.command)
        self.generic_visit(node)

    def visit_Call(self, node):
        # The positional domain or subparsers extend the command identity.
        # Other choices are options or data.
        if isinstance(node.func, ast.Attribute):
            receiver = self._resolve(node.func.value)
            if isinstance(receiver, list) and node.func.attr in MUTATING_LIST_METHODS:
                self._mutate(receiver)
            if (
                node.func.attr == "add_argument"
                and node.args
                and self._resolve(node.args[0]) == "domain"
            ):
                parser = self._resolve(node.func.value)
                if isinstance(parser, _ShadowParser):
                    choices_node = _keyword(node, "choices")
                    values = self._resolve(choices_node) if choices_node is not None else None
                    self._record_values(parser.command, values)
            elif node.func.attr == "add_subparsers":
                parser = self._resolve(node.func.value)
                if isinstance(parser, _ShadowParser) and parser.command not in self.unresolved:
                    self.domains.setdefault(parser.command, set())
            elif node.func.attr == "add_parser":
                subparsers = self._resolve(node.func.value)
                if isinstance(subparsers, _ShadowSubparsers):
                    if subparsers.command not in self.unresolved:
                        self.domains.setdefault(subparsers.command, set())
                    name_node = node.args[0] if node.args else _keyword(node, "name")
                    name = self._resolve(name_node)
                    if isinstance(name, str):
                        marker = f"{subparsers.command} {name}"
                        if SUBCOMMAND.fullmatch(marker):
                            self._add_command_marker(subparsers.command, marker)
                    else:
                        self._mark_unresolved(subparsers.command)
                    aliases_node = _keyword(node, "aliases")
                    if aliases_node is not None:
                        self._record_values(subparsers.command, self._resolve(aliases_node))
        for arg in (*node.args, *(kw.value for kw in node.keywords)):
            resolved = self._resolve(arg)
            if isinstance(resolved, _ShadowSubparsers):
                self._mark_unresolved(resolved.command)
        self._resolve(node)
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
    declared_commands = choices.domains.keys() | choices.unresolved
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and CLASS.fullmatch(node.name):
            symbols.add(node.name)
        value = _string(node)
        if value is None or node in docstrings:
            continue
        marker = _marker(value)
        if marker is not None and not (
            marker in choices.unresolved
            or (SUBCOMMAND.fullmatch(marker) and marker.split(" ", 1)[0] in declared_commands)
        ):
            symbols.add(marker)
    for command, markers in choices.domains.items():
        if command not in choices.unresolved:
            symbols.update(markers)
    symbols.update(command for command in choices.commands if command not in choices.unresolved)
    return symbols, choices.unresolved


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
            symbols, unresolved = _scan_ast(tree)
        except (OSError, SyntaxError, ValueError, RecursionError):
            if not repo_path_is_absent(root, name):
                missed.append(name)
            continue
        scanned += 1
        scanned_files.add(name)
        observed_by_file[name].update(symbols)
        if unresolved:
            missed.append(name)
        version = _module_version(tree)
        if version is not None:
            versions[name] = version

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
    states = {path: repo_path_state(root, path) for path in paths - unscanned}
    availability = {path: state == "regular" for path, state in states.items()}
    unscanned.update(
        path for path, state in states.items()
        if state == "unverified" or (state == "regular" and path.endswith(".py") and path not in scanned_files)
    )
    absent_non_main_sources = {
        row["source"] for row in local_rows
        if row["origin"] != "main" and states.get(row["source"]) == "absent"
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
