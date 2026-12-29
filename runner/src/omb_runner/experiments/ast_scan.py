"""Bounded static analysis of Python Shadow declarations and version bindings."""

import ast
import re
from collections import defaultdict
from dataclasses import dataclass, field

FLAG = re.compile(r"[A-Z][A-Z0-9_]*_SHADOW(?:_[A-Z0-9_]+)?|OMB_REVIEW_CAPTURE|OMB_DECISION_REPORT")
COMMAND = re.compile(r"(?:--)?shadow(?:-[a-z0-9]+)*")
SUBCOMMAND = re.compile(r"shadow-[a-z0-9]+(?:-[a-z0-9]+)* [a-z][a-z0-9_-]*")
CLASS = re.compile(r"Shadow[A-Z][A-Za-z0-9_]*")
SCOPE = re.compile(r"scope=[a-z][a-z0-9_-]*")
MAX_STATIC_CHARS = 262144
MAX_STATIC_ITEMS = 8192
MAX_STATIC_WORK = 4 * 1024 * 1024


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
    commands: tuple[str, ...]


@dataclass(frozen=True)
class _ShadowSubparsers:
    commands: tuple[str, ...]


@dataclass(frozen=True)
class _ShadowDomainAction:
    commands: tuple[str, ...]


ESCAPING_DECLARATIONS = (_ShadowParser, _ShadowSubparsers, _ShadowDomainAction)


def _binding_key(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _binding_key(node.value)
        if base is not None:
            return ("attr", base, node.attr)
    return None


def _binding_parents(key):
    while isinstance(key, tuple):
        _, key, _ = key
        yield key


def _binding_root(key):
    while isinstance(key, tuple):
        _, key, _ = key
    return key


def _parameters(node):
    args = node.args
    return {
        param.arg
        for param in (*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg)
        if param is not None
    }


def _function_defaults(node):
    yield from node.args.defaults
    yield from (value for value in node.args.kw_defaults if value is not None)


def _class_header(node):
    yield from node.decorator_list
    yield from node.bases
    yield from (keyword.value for keyword in node.keywords)


class _ScopeWrites(ast.NodeVisitor):
    """Collect lexical bindings and write sites, with child bodies visited separately."""

    def __init__(self, parent=None, parameters=(), *, class_body=False):
        self.parent = parent
        self.module = parent.module if parent else self
        self.class_body = class_body
        self.parameters = set(parameters)
        self.names = self.parameters.copy()
        self.globals = set()
        self.nonlocals = set()
        self.external = defaultdict(set)
        self.iteration_attributes = set()
        self.writes = defaultdict(list)
        self.children = []
        self.statement = None

    def collect(self, body):
        for stmt in body:
            self.statement = stmt
            self.visit(stmt)

    def _write(self, key, target=None):
        self.writes[key].append((self.statement, target))
        if isinstance(key, str):
            self.names.add(key)

    def write_owner(self, key):
        root = _binding_root(key)
        if root in self.globals:
            return self.module
        if root not in self.nonlocals and (isinstance(key, str) or root in self.names):
            return self
        scope = self.parent
        while scope is not None:
            if root in scope.globals:
                return self.module
            if root in scope.names and root not in scope.nonlocals:
                return scope
            scope = scope.parent
        return self

    def unstable(self, key):
        return len(self.writes.get(key, ())) + (key in self.parameters) > 1

    def class_local(self, name):
        return (
            self.class_body and name in self.names
            and name not in self.globals and name not in self.nonlocals
        )

    def visit_Name(self, node):
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self._write(node.id, node)

    def visit_Global(self, node):
        self.globals.update(node.names)

    def visit_Nonlocal(self, node):
        self.nonlocals.update(node.names)

    def visit_Attribute(self, node):
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            key = _binding_key(node)
            if key is not None:
                self._write(key, node)
        self.visit(node.value)

    def visit_AnnAssign(self, node):
        if node.value is not None:
            self.visit(node.value)
            self.visit(node.target)
        elif isinstance(node.target, ast.Name):
            self.names.add(node.target.id)
        else:
            # An annotation without a value can still evaluate the target's
            # receiver and index, but it doesn't store to the attribute/item.
            for child in ast.iter_child_nodes(node.target):
                self.visit(child)

    def visit_Import(self, node):
        for alias in node.names:
            self._write(alias.asname or alias.name.split(".", 1)[0])

    visit_ImportFrom = visit_Import

    def visit_FunctionDef(self, node):
        self._write(node.name)
        for expr in node.decorator_list:
            self.visit(expr)
        self.visit_Lambda(node)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Lambda(self, node):
        for expr in _function_defaults(node):
            self.visit(expr)
        self.children.append((node, self.statement))

    def visit_ClassDef(self, node):
        self._write(node.name)
        for expr in _class_header(node):
            self.visit(expr)
        self.children.append((node, self.statement))

    def _visit_iteration_target(self, target):
        if isinstance(target, (ast.Tuple, ast.List)):
            for item in target.elts:
                self._visit_iteration_target(item)
        elif isinstance(target, ast.Starred):
            self._visit_iteration_target(target.value)
        elif not isinstance(target, ast.Name):
            self.visit(target)
            key = _binding_key(target)
            if key is not None:
                self.iteration_attributes.add(key)

    def visit_comprehension(self, node):
        # Iteration variables are local to the comprehension. Walrus writes
        # in the filters or result belong to the containing lexical scope.
        self.visit(node.iter)
        self._visit_iteration_target(node.target)
        for expr in node.ifs:
            self.visit(expr)

    def visit_ExceptHandler(self, node):
        if node.name is not None:
            self._write(node.name)
            self._write(node.name)  # Python deletes the exception binding after the handler.
        self.generic_visit(node)

    def visit_MatchAs(self, node):
        if node.name is not None:
            self._write(node.name)
        self.generic_visit(node)

    visit_MatchStar = visit_MatchAs

    def visit_MatchMapping(self, node):
        if node.rest is not None:
            self._write(node.rest)
        self.generic_visit(node)


def _collect_scopes(tree):
    scopes = {}

    def collect(node, body, parent, parameters=(), module_statement=None):
        scope = scopes[node] = _ScopeWrites(parent, parameters, class_body=isinstance(node, ast.ClassDef))
        scope.collect(body)
        for key in scope.writes:
            owner = scope.write_owner(key)
            if owner is not scope or key in scope.iteration_attributes:
                owner.external[key].add(module_statement)
            if isinstance(key, tuple) and scope.class_local(_binding_root(key)):
                # Before a class local is initialized, a receiver with that
                # name can resolve to the module namespace instead.
                scope.module.external[key].add(module_statement)
        # A class body sees its own namespace. Its children that introduce
        # scopes close over the enclosing function or module instead.
        enclosing = parent if isinstance(node, ast.ClassDef) else scope
        for child, statement in scope.children:
            if isinstance(child, ast.ClassDef):
                collect(child, child.body, enclosing, module_statement=statement if node is tree else module_statement)
            else:
                body = [child.body] if isinstance(child, ast.Lambda) else child.body
                collect(child, body, enclosing, _parameters(child))

    collect(tree, tree.body, None)
    return scopes


def _module_version(tree, scopes=None):
    scope = (scopes if scopes is not None else _collect_scopes(tree))[tree]
    external = scope.external.get("VERSION", ())
    if None in external:
        # A function may write the export after any module-level assignment.
        return None
    writes = [*scope.writes.get("VERSION", ()), *((stmt, None) for stmt in external)]
    if not writes:
        return None
    positions = {stmt: index for index, stmt in enumerate(tree.body)}
    stmt, _ = max(writes, key=lambda write: positions[write[0]])
    if isinstance(stmt, ast.Assign):
        targets = stmt.targets
    elif isinstance(stmt, ast.AnnAssign):
        targets = [stmt.target]
    else:
        return None
    if not all(site in targets for statement, site in writes if statement is stmt):
        return None
    return _string(stmt.value)


@dataclass
class _Bindings:
    scope: _ScopeWrites
    parent: "_Bindings | None" = None
    deferred: bool = False
    values: dict = field(default_factory=dict)
    replaced: dict = field(default_factory=lambda: defaultdict(list))
    escaped_attributes: set = field(default_factory=set)

    def enclosing(self):
        frame = self
        while frame is not None:
            yield frame
            frame = frame.parent


class _ShadowChoices(ast.NodeVisitor):
    """Resolve local argparse declarations and literal constants without running the source."""

    def __init__(self, tree, scopes):
        self.scopes = scopes
        self.module_bindings = _Bindings(scopes[tree])
        self.bindings = self.function_bindings = self.named_bindings = self.module_bindings
        self.functions = []
        self.calls = {}
        self.domains = {}
        self.unresolved = set()
        self.commands = set()
        self.choice_sources = []
        self.invalid_lists = {}
        self.uncertain_reads = 0
        self.work = 0

    def visit_Module(self, node):
        self.generic_visit(node)
        # Definitions can read bindings initialized later. A deferred read can
        # use a stable binding only, since calls aren't interpreted in order.
        for function, enclosing in self.functions:
            self._visit_function_body(function, enclosing)

    def _charge(self, amount):
        self.work += amount
        if self.work > MAX_STATIC_WORK:
            raise ValueError("static evaluation limit exceeded")

    def _mark_unresolved(self, command):
        if command in self.unresolved:
            return
        self.unresolved.add(command)
        self.domains.pop(command, None)
        self._charge(len(self.choice_sources))
        self.choice_sources = [
            (source, owner) for source, owner in self.choice_sources if owner != command
        ]

    def _bind(self, key, value):
        frame = self.bindings
        scope = frame.scope
        if scope.write_owner(key) is not scope:
            # The lexical pass already marks the owner's key as uncertain.
            self._escape_value(value)
            return
        if any(part in scope.external or part in frame.escaped_attributes for part in (key, *_binding_parents(key))):
            self._escape_value(value)
            value = None
        mapping = frame.values
        self._charge(len(mapping))
        # Deferred readers can still have used a parser or mutable choices
        # before this assignment hid the object from the current namespace.
        for existing in [item for item in mapping if item == key or key in _binding_parents(item)]:
            old = mapping.pop(existing)
            if isinstance(old, (*ESCAPING_DECLARATIONS, list)):
                self._charge(1)
                frame.replaced[existing].append(old)
        mapping[key] = value

    def _lookup(self, key, *, escape_attribute=False):
        parents = tuple(_binding_parents(key))
        keys = (key, *parents)
        root = keys[-1]
        deferred = False
        frame = self.bindings
        while frame is not None:
            scope = frame.scope
            if frame is not self.module_bindings and root in scope.globals:
                deferred |= frame.deferred
                frame = self.module_bindings
                continue
            if scope.class_local(root) and root not in frame.values:
                frame = self.module_bindings
                continue
            value = frame.values.get(key)
            if any(part in scope.external or part in frame.escaped_attributes for part in keys):
                self.uncertain_reads += 1
                return None
            if deferred and any(scope.unstable(part) for part in keys):
                self.uncertain_reads += 1
                self._escape_value(value)
                previous = frame.replaced.get(key, ())
                self._charge(len(previous))
                for old in previous:
                    self._escape_value(old)
                return None
            if any(part in frame.values for part in keys):
                if escape_attribute:
                    frame.escaped_attributes.add(key)
                return None if id(value) in self.invalid_lists else value
            deferred |= frame.deferred
            frame = frame.parent
        return None

    def _mutate(self, value):
        if id(value) in self.invalid_lists:
            return
        self.invalid_lists[id(value)] = value
        self._charge(len(value) + len(self.choice_sources))
        for source, command in list(self.choice_sources):
            if source is value:
                self._mark_unresolved(command)

    def _escape_value(self, value):
        if isinstance(value, ESCAPING_DECLARATIONS):
            self._charge(len(value.commands))
            for command in value.commands:
                self._mark_unresolved(command)
        elif isinstance(value, list):
            self._mutate(value)

    def _escape(self, node):
        self._escape_value(self._resolve(node))
        key = _binding_key(node)
        if key is None:
            return
        # An opaque consumer of a holder can access the attributes stored on it.
        for frame in self.bindings.enclosing():
            self._charge(len(frame.values) + len(frame.replaced) + len(frame.scope.writes))
            for descendant in frame.values.keys() | frame.replaced.keys() | frame.scope.writes.keys():
                if key in _binding_parents(descendant):
                    self._escape_value(self._lookup(descendant, escape_attribute=True))

    def _invalidate_container(self, node):
        key = _binding_key(node)
        self._escape(node)
        if key is not None:
            self._bind(key, None)

    def _resolve(self, node):
        self._charge(1)
        if isinstance(node, ast.Name):
            return self._lookup(node.id)
        if isinstance(node, ast.Attribute):
            if not isinstance(node.ctx, ast.Load):
                return None
            key = _binding_key(node)
            return self._lookup(key) if key is not None else None
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            values = []
            for element in node.elts:
                if isinstance(element, ast.Starred):
                    items = self._resolve(element.value)
                    if not isinstance(items, (tuple, list, frozenset)):
                        return None
                    if len(values) + len(items) > MAX_STATIC_ITEMS:
                        raise ValueError("static evaluation limit exceeded")
                    self._charge(len(items))
                    values.extend(items)
                else:
                    item = self._resolve(element)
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
        if isinstance(node, ast.BinOp):
            left = self._resolve(node.left)
            right = self._resolve(node.right)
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
            return self.calls.get(node)
        return _string(node)

    def _assign(self, targets, value):
        for target in targets:
            if isinstance(target, ast.Name):
                self._bind(target.id, value)
            elif isinstance(target, ast.Attribute):
                self.visit(target.value)
                key = _binding_key(target)
                if key is not None:
                    self._bind(key, value)
                else:
                    self._escape_value(value)
            elif isinstance(target, (ast.Tuple, ast.List)):
                self._assign(target.elts, None)
                self._escape_value(value)
            elif isinstance(target, ast.Starred):
                self._assign([target.value], None)
                self._escape_value(value)
            elif isinstance(target, ast.Subscript):
                self.visit(target.value)
                self._visit_and_escape(target.slice)
                self._invalidate_container(target.value)
                self._escape_value(value)

    def _visit_assignment(self, targets, expr):
        self.visit(expr)
        value = self._resolve(expr)
        if value is None:
            self._escape(expr)
        self._assign(targets, value)

    def visit_Assign(self, node):
        self._visit_assignment(node.targets, node.value)

    def visit_AnnAssign(self, node):
        if node.value is not None:
            self._visit_assignment([node.target], node.value)
        elif isinstance(node.target, (ast.Attribute, ast.Subscript)):
            self.visit(node.target)

    def visit_AugAssign(self, node):
        self.visit(node.value)
        self._escape(node.value)
        target = node.target
        if isinstance(target, ast.Subscript):
            self._invalidate_container(target.value)
        elif isinstance(target, ast.Name):
            self._escape(target)
        elif isinstance(target, ast.Attribute):
            self._escape_value(self._lookup(_binding_key(target)))
        self._assign([target], None)

    def visit_Delete(self, node):
        self._assign(node.targets, None)

    def _visit_body(self, body):
        for stmt in body:
            self.visit(stmt)

    def _branches(self, *branches):
        """Visit alternatives from the same bindings and keep only agreeing values."""
        current = self.bindings.values
        initial = current.copy()
        outcomes = []
        for branch in branches:
            self._charge(len(initial) + 1)
            current.clear()
            current.update(initial)
            branch()
            self._charge(len(current))
            outcomes.append(current.copy())
        current.clear()
        first, *others = outcomes
        keys = set().union(*(outcome.keys() for outcome in outcomes))
        self._charge(len(keys) * len(outcomes))
        for key in keys:
            value = first.get(key)
            alternatives = [outcome.get(key) for outcome in others]
            if all(self._same_value(value, other) for other in alternatives):
                current[key] = value
            else:
                for possible in (value, *alternatives):
                    # An ambiguous binding can still reach a known declaration
                    # or mutate the list used by it.
                    self._escape_value(possible)
                current[key] = None

    def _same_value(self, left, right):
        if left is right:
            return True
        if type(left) is type(right) and isinstance(left, (str, tuple, frozenset)):
            self._charge(len(left) + len(right))
            return left == right
        return False

    def _visit_and_escape(self, node):
        self.visit(node)
        self._escape(node)

    def visit_If(self, node):
        self._visit_and_escape(node.test)
        if isinstance(node.test, ast.Constant):
            self._visit_body(node.body if node.test.value else node.orelse)
        else:
            self._branches(lambda: self._visit_body(node.body), lambda: self._visit_body(node.orelse))

    def visit_IfExp(self, node):
        self._visit_and_escape(node.test)
        self._branches(lambda: self._visit_and_escape(node.body), lambda: self._visit_and_escape(node.orelse))

    def visit_BoolOp(self, node):
        first, *remaining = node.values
        self._visit_and_escape(first)
        for expr in remaining:
            self._branches(lambda: None, lambda: self._visit_and_escape(expr))

    def visit_Match(self, node):
        self._visit_and_escape(node.subject)

        def visit_case(case):
            names = _ScopeWrites()
            names.visit(case.pattern)
            for name in names.names:
                self._bind(name, None)
            if case.guard is not None:
                self._visit_and_escape(case.guard)
            self._visit_body(case.body)

        self._branches(lambda: None, *(lambda case=case: visit_case(case) for case in node.cases))

    def visit_Try(self, node):
        def visit_success():
            self._visit_body(node.body)
            self._visit_body(node.orelse)

        def invalidate_writes(body):
            names = _ScopeWrites()
            self._charge(len(body))
            for stmt in body:
                names.visit(stmt)
            for key in names.writes:
                self._escape_value(self._lookup(key))
                self._bind(key, None)

        # A handler or finally block can run after only a prefix of the body.
        def visit_handler(handler):
            invalidate_writes(node.body)
            self.visit(handler)

        outcomes = [visit_success, *(lambda h=h: visit_handler(h) for h in node.handlers)]
        if node.finalbody:
            outcomes.append(lambda: invalidate_writes(node.body + node.orelse))
        self._branches(*outcomes)
        self._visit_body(node.finalbody)

    visit_TryStar = visit_Try

    def visit_For(self, node):
        self._visit_and_escape(node.iter)

        def iteration():
            self._assign([node.target], None)
            self._visit_body(node.body)

        self._visit_loop(iteration, node.orelse)

    visit_AsyncFor = visit_For

    def visit_While(self, node):
        def iteration():
            self._visit_and_escape(node.test)
            self._visit_body(node.body)

        self._visit_loop(iteration, node.orelse)

    def _visit_loop(self, iteration, orelse):
        # Declarations in the body can see values written by earlier iterations.
        # Revisit from the joined entry state so those values become uncertain.
        self._branches(lambda: None, iteration)
        self._branches(lambda: None, iteration)
        if orelse:
            self._branches(lambda: None, lambda: self._visit_body(orelse))

    def visit_With(self, node):
        for item in node.items:
            self._visit_and_escape(item.context_expr)
            if item.optional_vars is not None:
                self._assign([item.optional_vars], None)
        for stmt in node.body:
            self.visit(stmt)

    visit_AsyncWith = visit_With

    def visit_NamedExpr(self, node):
        self.visit(node.value)
        value = self._resolve(node.value)
        outer, self.bindings = self.bindings, self.named_bindings
        if outer is not self.bindings:
            # A comprehension may assign into its enclosing scope zero or more
            # times. It cannot establish a definite value there.
            self._escape_value(value)
            self._escape_value(self._lookup(node.target.id))
            value = None
        self._assign([node.target], value)
        self.bindings = outer

    def visit_ExceptHandler(self, node):
        if node.type is not None:
            self.visit(node.type)
        if node.name is not None:
            self._bind(node.name, None)
        for stmt in node.body:
            self.visit(stmt)
        if node.name is not None:
            self._bind(node.name, None)

    def visit_Import(self, node):
        for alias in node.names:
            self._bind(alias.asname or alias.name.split(".", 1)[0], None)

    visit_ImportFrom = visit_Import

    def visit_FunctionDef(self, node):
        for expr in node.decorator_list:
            self.visit(expr)
        self._visit_function_header(node)
        self._bind(node.name, None)
        self.functions.append((node, self.function_bindings))

    visit_AsyncFunctionDef = visit_FunctionDef

    def _visit_function_header(self, node):
        for expr in _function_defaults(node):
            self._visit_and_escape(expr)

    def _visit_function_body(self, node, enclosing):
        body = [node.body] if isinstance(node, ast.Lambda) else node.body
        scope = self.scopes[node]
        names = scope.names - scope.globals - scope.nonlocals
        frame = _Bindings(scope, enclosing, deferred=True, values=dict.fromkeys(names))
        previous = self.bindings, self.function_bindings, self.named_bindings
        self.bindings = self.function_bindings = self.named_bindings = frame
        self._visit_body(body)
        if isinstance(node, ast.Lambda):
            self._escape(node.body)
        # Attribute writes through parameters persist beyond this invocation.
        # A separate method can consume them without a visible parser argument.
        for key, value in frame.values.items():
            if isinstance(key, tuple) and _binding_root(key) in scope.parameters:
                self._escape_value(value)
        self.bindings, self.function_bindings, self.named_bindings = previous

    def visit_Lambda(self, node):
        self._visit_function_header(node)
        self.functions.append((node, self.function_bindings))

    def visit_ClassDef(self, node):
        for expr in _class_header(node):
            self._visit_and_escape(expr)
        outer, named = self.bindings, self.named_bindings
        # A class namespace is visible in its own body, while methods close over
        # the nearest enclosing function or the module.
        self.bindings = self.named_bindings = _Bindings(self.scopes[node], self.function_bindings)
        self._visit_body(node.body)
        for value in self.bindings.values.values():
            self._escape_value(value)
        self.bindings, self.named_bindings = outer, named
        self._bind(node.name, None)

    def _visit_comprehension(self, node, results):
        first, *others = node.generators
        self._visit_and_escape(first.iter)

        def evaluate():
            previous = self.bindings, self.function_bindings
            self.bindings = self.function_bindings = _Bindings(
                _ScopeWrites(self.function_bindings.scope), self.function_bindings
            )
            # All iteration variables are local, including those not yet assigned.
            for generator in node.generators:
                self._assign([generator.target], None)
            for test in first.ifs:
                self._visit_and_escape(test)
            for generator in others:
                self._visit_and_escape(generator.iter)
                for test in generator.ifs:
                    self._visit_and_escape(test)
            for expr in results:
                self._visit_and_escape(expr)
            self.bindings, self.function_bindings = previous

        self._branches(lambda: None, evaluate)

    def visit_ListComp(self, node):
        self._visit_comprehension(node, (node.elt,))

    visit_SetComp = visit_GeneratorExp = visit_ListComp

    def visit_DictComp(self, node):
        self._visit_comprehension(node, (node.key, node.value))

    def _record_values(self, command, values):
        if command in self.unresolved:
            return
        if isinstance(values, (tuple, list, frozenset)):
            self._charge(len(values) * (len(command) + 1) + sum(map(len, values)))
            if isinstance(values, list):
                self.choice_sources.append((values, command))
            markers = (f"{command} {value}" for value in values)
            self.domains.setdefault(command, set()).update(
                marker for marker in markers if SUBCOMMAND.fullmatch(marker)
            )
        else:
            self._mark_unresolved(command)

    def visit_Expr(self, node):
        self.visit(node.value)
        resolved = self._resolve(node.value)
        if isinstance(resolved, _ShadowSubparsers):
            self._escape_value(resolved)

    def visit_Return(self, node):
        if node.value is not None:
            self._visit_and_escape(node.value)

    visit_Yield = visit_YieldFrom = visit_Return

    def generic_visit(self, node):
        super().generic_visit(node)
        if isinstance(node, ast.expr):
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.expr):
                    self._escape(child)

    def visit_Attribute(self, node):
        self.visit(node.value)
        # Access to a parser member other than the declarations handled in
        # visit_Call may expose a method or the parser's internal action state.
        self._escape_value(self._resolve(node.value))

    def visit_Subscript(self, node):
        self.visit(node.value)
        self._visit_and_escape(node.slice)
        if not isinstance(self._resolve(node.value), list):
            self._escape(node.value)

    def visit_List(self, node):
        for element in node.elts:
            if isinstance(element, ast.Starred):
                self.visit(element.value)
                # A known string collection is copied by unpacking.
                if not isinstance(self._resolve(element.value), (list, tuple, frozenset)):
                    self._escape(element.value)
            else:
                self._visit_and_escape(element)

    visit_Tuple = visit_Set = visit_List

    def visit_BinOp(self, node):
        self.visit(node.left)
        self.visit(node.right)
        if self._resolve(node) is None:
            self._escape(node.left)
            self._escape(node.right)

    def visit_Call(self, node):
        # The positional domain or subparsers extend the command identity.
        # Other choices are options or data.
        choices_node = None
        result = None
        attribute_call = isinstance(node.func, ast.Attribute)
        callee = node.func.value if attribute_call else node.func
        self.visit(callee)
        receiver = self._resolve(callee) if attribute_call else None
        for arg in (*node.args, *(kw.value for kw in node.keywords)):
            self.visit(arg)
        if attribute_call:
            method = node.func.attr
            if method == "add_parser":
                result, choices_node = self._register_parser(node, receiver)
                if not isinstance(receiver, _ShadowSubparsers):
                    self._escape(node.func.value)
            elif isinstance(receiver, _ShadowParser) and method == "add_argument":
                name = self._resolve(node.args[0]) if node.args else None
                if name == "domain":
                    choices_node = _keyword(node, "choices")
                    values = self._resolve(choices_node)
                    for command in receiver.commands:
                        self._record_values(command, values)
                    result = _ShadowDomainAction(receiver.commands)
                elif node.args and not isinstance(name, str):
                    self._escape_value(receiver)
            elif isinstance(receiver, _ShadowParser) and method == "add_subparsers":
                for command in receiver.commands:
                    if command not in self.unresolved:
                        self.domains.setdefault(command, set())
                result = _ShadowSubparsers(receiver.commands)
            elif not (isinstance(receiver, _ShadowParser) and method == "set_defaults"):
                self._escape(node.func.value)
        elif isinstance(node.func, ast.Name) and node.func.id == "command" and self._lookup("command") is None:
            result, choices_node = self._register_parser(node, None)
        else:
            self._escape(node.func)
        if result is None:
            self.calls.pop(node, None)
        else:
            self.calls[node] = result
        for arg in (*node.args, *(kw.value for kw in node.keywords)):
            if arg is not choices_node or not isinstance(self._resolve(arg), list):
                self._escape(arg)

    def _register_parser(self, node, receiver):
        # Detect a name lost through scope invalidation without treating every
        # unrelated dynamic parser name as a potential Shadow declaration.
        previous_reads = self.uncertain_reads
        name = self._resolve(node.args[0] if node.args else _keyword(node, "name"))
        name_uncertain = previous_reads != self.uncertain_reads
        aliases_node = _keyword(node, "aliases")
        aliases = self._resolve(aliases_node) if aliases_node is not None else ()
        known_aliases = isinstance(aliases, (tuple, list, frozenset))
        names = (name, *aliases) if known_aliases else (name,)
        self._charge(sum(len(item) + 1 for item in names if isinstance(item, str)))
        aliases_uncertain = not known_aliases or any(kw.arg is None for kw in node.keywords)
        if isinstance(receiver, _ShadowSubparsers):
            if not isinstance(name, str) or aliases_uncertain:
                self._escape_value(receiver)
            else:
                for command in receiver.commands:
                    self._record_values(command, (name,))
                    if aliases_node is not None:
                        self._record_values(command, aliases)
            return None, aliases_node

        commands = tuple(dict.fromkeys(
            item for item in names
            if isinstance(item, str) and item.startswith("shadow") and COMMAND.fullmatch(item)
        ))
        if name_uncertain or aliases_uncertain:
            # An unknown alias may hide a Shadow command of its own.
            for command in commands or ("",):
                self._mark_unresolved(command)
        self.commands.update(commands)
        return (_ShadowParser(commands) if commands else None), aliases_node


def _string(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _keyword(call, name):
    return next((keyword.value for keyword in call.keywords if keyword.arg == name), None)


def _scan_ast(tree, scopes=None):
    """Explicit markers only. Do not treat CSS, comments or lexical shadowing as features."""
    symbols = set()
    scopes = scopes if scopes is not None else _collect_scopes(tree)
    choices = _ShadowChoices(tree, scopes)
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
