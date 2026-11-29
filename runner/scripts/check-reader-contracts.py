"""Check reader contract patterns in production Python and JavaScript sources."""
import ast
from collections import defaultdict
from pathlib import Path
import re
import subprocess
import sys


ROOTS = ("tools/flow-reader/", "tools/typst-preview-frontend/src/")
SERVER = Path("tools/flow-reader/flow_reader/server")
HEADER_OWNER = SERVER / "preview_proxy.py"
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
        if all(isinstance(n, ast.Constant) and isinstance(n.value, str) for n in pair):
            if key.value.lower() == "connection" and value.value.lower() in ("keep-alive", "close"):
                return True
    return False


def python_errors(path, source):
    for node in ast.walk(ast.parse(source, filename=str(path))):
        if SERVER in path.parents and path != HEADER_OWNER and connection_header(node):
            yield f"{path}:{node.lineno}: Connection header policy outside {HEADER_OWNER.name}"
        if not isinstance(node, ast.Call):
            continue
        func = ast.unparse(node.func)
        if func == "gzip.compress" and not any(k.arg == "mtime" and ast.unparse(k.value) == "0"
                                                for k in node.keywords):
            yield f"{path}:{node.lineno}: gzip.compress needs mtime=0"
        if func == "inspect.signature" and node.args and isinstance(node.args[0], ast.Attribute):
            if node.args[0].attr == "poll":
                yield f"{path}:{node.lineno}: use the declared poll signature"


def main():
    names = subprocess.check_output(["git", "ls-files", "-co", "--exclude-standard", "-z", "--", *ROOTS])
    weights = defaultdict(list)
    errors = []
    for name in sorted(set(names.decode().split("\0")) - {""}):
        path = Path(name)
        if path.suffix not in {".js", ".mjs", ".ts", ".tsx", ".py"} or {"tests", "test", "vendor", "node_modules"} & set(path.parts):
            continue
        if path.resolve() != Path.cwd() / path:
            sys.exit(f"refusing symlink: {path}")
        if not path.is_file():
            continue
        source = path.read_text()
        if path.suffix == ".py":
            errors.extend(python_errors(path, source))
        elif EMA.search(source):
            weights["0.35/0.65"].append(name)
    for constants, files in weights.items():
        if len(files) > 1:
            errors.append(f"duplicated EMA weights {constants}: " + ", ".join(files))
    if errors:
        sys.exit("\n".join(errors))


if __name__ == "__main__":
    main()
