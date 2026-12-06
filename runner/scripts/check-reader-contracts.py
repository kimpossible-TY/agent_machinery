"""Check reader contract patterns in production Python and JavaScript sources."""
import ast
from collections import defaultdict
from pathlib import Path
import re
import sys

from reader_paths import git_ls_files


ROOTS = ("tools/flow-reader/", "tools/typst-preview-frontend/src/", "tools/reader-common/")
SERVER = Path("tools/flow-reader/flow_reader/server")
FRAMING_OWNERS = {
    "preview_proxy.py": {(), ("PreviewProxy", "reply"), ("PreviewProxy", "http")},
    "http.py": {("send_transport_headers",), ("handler_for", "Handler", "event_headers")},
    "routing.py": {("redirect",), ("handler_for_legacy", "Handler", "reply")},
}
EMA = re.compile(r"(?<![\w.])0?\.35\s*\*\s*[\w.]+\s*\+\s*0?\.65\s*\*\s*[\w.]+\b")


def connection_header(node):
    pairs = []
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "send_header":
        pairs = [node.args]
    elif isinstance(node, (ast.Tuple, ast.List)):
        pairs = [node.elts]
    elif isinstance(node, ast.Dict):
        pairs = zip(node.keys, node.values)
    for pair in pairs:
        if len(pair) != 2:
            continue
        key, value = pair
        if isinstance(key, ast.Constant) and isinstance(key.value, str) and key.value.lower() == "connection":
            yield value.value.lower() if isinstance(value, ast.Constant) and isinstance(value.value, str) else None


def scoped_nodes(node, scope=()):
    """Associate each AST node with its enclosing function/class names."""
    yield node, scope
    for field, value in ast.iter_fields(node):
        child_scope = scope
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and field == "body":
            child_scope += (node.name,)
        children = value if isinstance(value, list) else [value]
        for child in children:
            if isinstance(child, ast.AST):
                yield from scoped_nodes(child, child_scope)


def python_errors(path, source):
    for node, scope in scoped_nodes(ast.parse(source, filename=str(path))):
        if SERVER in path.parents:
            owners = FRAMING_OWNERS.get(path.name, set()) if path.parent == SERVER else set()
            for value in connection_header(node):
                if value == "keep-alive" or scope not in owners:
                    yield f"{path}:{node.lineno}: Connection header policy outside designated framing owners"
        if not isinstance(node, ast.Call):
            continue
        func = ast.unparse(node.func)
        if func == "gzip.compress" and not any(k.arg == "mtime" and ast.unparse(k.value) == "0"
                                                for k in node.keywords):
            yield f"{path}:{node.lineno}: gzip.compress needs mtime=0"
        if func == "inspect.signature" and node.args and isinstance(node.args[0], ast.Attribute):
            if node.args[0].attr == "poll":
                yield f"{path}:{node.lineno}: use the declared poll signature"


def runtime_scope(path):
    name = path.as_posix()
    for prefix, scope in (
        ("tools/reader-common/", "reader-common"),
        ("tools/flow-reader/web/", "flow-reader-web"),
        ("tools/flow-reader/terminal/", "flow-reader-terminal"),
        ("tools/typst-preview-frontend/src/", "typst-preview-frontend"),
    ):
        if name.startswith(prefix):
            return scope
    return "flow-reader-root"


def main():
    weights = defaultdict(list)
    errors = []
    try:
        paths = list(git_ls_files(*ROOTS))
    except ValueError as exc:
        sys.exit(str(exc))
    for path in paths:
        if path.suffix not in {".js", ".mjs", ".ts", ".tsx", ".py"} or {"tests", "test", "vendor", "node_modules"} & set(path.parts):
            continue
        source = path.read_text()
        if path.suffix == ".py":
            errors.extend(python_errors(path, source))
        matches = len(EMA.findall(source))
        if matches:
            weights[runtime_scope(path)].extend([str(path)] * matches)
    duplicates = set()
    for files in weights.values():
        if len(files) > 1:
            duplicates.update(files)
    if weights.get("reader-common") and len(weights) > 1:
        duplicates.update(path for files in weights.values() for path in files)
    if weights.get("flow-reader-root"):
        for scope in ("flow-reader-web", "flow-reader-terminal"):
            if weights.get(scope):
                duplicates.update(weights["flow-reader-root"] + weights[scope])
    if duplicates:
        errors.append("duplicated EMA weights 0.35/0.65: " + ", ".join(sorted(duplicates)))
    if errors:
        sys.exit("\n".join(errors))


if __name__ == "__main__":
    main()
