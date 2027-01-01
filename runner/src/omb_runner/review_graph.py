"""Static v2 features shared by the historical replay and the offline observer.

Only the supplied snapshot and pre-base history are examined. References are
heuristics for prioritization and provide no verification or dependency proof.
"""
import ast
import os
import re
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from itertools import combinations
from pathlib import PurePosixPath as Path

TAU = 0.25
MAX_BLOB = 400_000
CODE_EXT = {".py", ".rs", ".ts", ".tsx", ".js", ".mjs", ".cjs", ".swift", ".typ", ".go", ".kt", ".sh"}
TEXT_EXT = CODE_EXT | {".md", ".json", ".toml", ".yaml", ".yml", ".css", ".html", ".txt"}
GENERIC = {
    "index", "main", "utils", "util", "types", "mod", "lib", "test", "tests", "common", "config",
    "init", "__init__", "cli", "app", "readme", "spec", "helpers", "constants", "style", "styles",
}
COMMON = {
    "__init__", "main", "run", "setUp", "tearDown", "setUpClass", "tearDownClass", "_pkg", "now",
    "__post_init__", "__enter__", "__exit__", "__repr__", "__str__", "to_dict", "from_dict", "parse_args",
    "build_parser", "close", "write", "read", "get", "load", "save", "dump", "_write", "_read", "helper",
}
# Keep the same package roots and definitions as the frozen experiment.
PACKAGES = {
    "omb_runner": "runner/src/omb_runner/",
    "math_runner": "math-runner/src/math_runner/",
    "model_selector": "model-selector/src/model_selector/",
}
JS_IMPORT = re.compile(
    r"""(?:import|export)\s[^'"]*?from\s*['"](\.{1,2}/[^'"]+)['"]"""
    r"""|(?:require|import)\(\s*['"](\.{1,2}/[^'"]+)['"]\s*\)"""
    r"""|import\s+['"](\.{1,2}/[^'"]+)['"]"""
)
TYP_IMPORT = re.compile(r'#(?:import|include)\s+"([^"]+\.typ)"')
RS_MOD = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+([a-z_][a-z0-9_]*)\s*;", re.MULTILINE)
RS_USE = re.compile(r"\buse\s+((?:crate|super|self|[a-z_][a-z0-9_]*)(?:::[A-Za-z_][A-Za-z0-9_]*)+)")
DEFINITIONS = [
    re.compile(pattern, re.MULTILINE) for pattern in (
        r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:fn|struct|enum|trait|type)\s+([A-Za-z_][A-Za-z0-9_]{3,})",
        r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function\*?|class|interface|type|enum)\s+([A-Za-z_$][\w$]{3,})",
        r"^\s*(?:export\s+)?const\s+([A-Za-z_$][\w$]{3,})\s*=\s*(?:async\s*)?(?:\(|function)",
        r"^\s*(?:public\s+|private\s+|internal\s+|fileprivate\s+|static\s+|final\s+)*(?:func|class|struct|enum|protocol)\s+([A-Za-z_][A-Za-z0-9_]{3,})",
        r"^\s*#let\s+([A-Za-z_][\w-]{3,})\s*\(",
    )
]
TEST_PATH = re.compile(r"(^|/)(?:tests?|__tests__)/|(?:^|/)test_|(?:\.test|\.spec|_test|Tests)\.")
HISTORY_ARGS = ("log", "--no-merges", "--name-only", "-z", "--format=%x00%H", "-n", "400")


def history(data):
    """Decode NUL-delimited Git output, retaining whitespace in file names."""
    for commit in re.split(rb"(?:^|\0)\0[0-9a-f]{40,64}\0", data):
        files = commit.removeprefix(b"\n").split(b"\0")
        if any(files):
            yield [os.fsdecode(p) for p in files if p]


def ext(path):
    return Path(path).suffix.lower()


def category(path):
    if TEST_PATH.search(path):
        return "test"
    if ext(path) in CODE_EXT:
        return "code"
    return "docs" if ext(path) in {".md", ".txt"} else "other"


def _module(path):
    if path.endswith(".py"):
        for name, root in PACKAGES.items():
            if path.startswith(root):
                parts = Path(path[len(root):]).with_suffix("").parts
                return ".".join((name, *(parts[:-1] if parts[-1] == "__init__" else parts)))
    return None


def _python(path, text, modules):
    try:
        parsed = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return set(), set()
    package = _module(path)
    if package and not path.endswith("__init__.py"):
        package = package.rsplit(".", 1)[0]
    refs, names = set(), set()

    def add(name):
        while name:
            if name in modules:
                refs.add(modules[name])
                return
            name = name.rpartition(".")[0]

    for node in ast.walk(parsed):
        if isinstance(node, ast.Import):
            for alias in node.names:
                add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                if not package:
                    continue
                parts = package.split(".")
                base = ".".join(parts[:len(parts) - node.level + 1] + ([base] if base else []))
            for alias in node.names:
                name = f"{base}.{alias.name}"
                add(name if name in modules else base)
        elif (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
              and len(node.name) > 3 and not node.name.startswith("test_") and node.name not in COMMON):
            names.add(node.name)
    return refs, names


def _relative(path, spec, tree):
    parts = []
    for part in (Path(path).parent / spec).parts:
        if part == "..":
            if parts:
                parts.pop()
        elif part != ".":
            parts.append(part)
    target = "/".join(parts)
    for suffix in ("", ".ts", ".tsx", ".js", ".mjs", ".cjs", ".d.ts",
                   "/index.ts", "/index.tsx", "/index.js", "/index.mjs"):
        if target + suffix in tree:
            return target + suffix
    return None


def _rust(path, text, tree, roots, crates):
    parent, stem = str(Path(path).parent), Path(path).stem
    directory = parent if stem in {"mod", "lib", "main"} else f"{parent}/{stem}"
    root = max((r for r in roots if not r or path.startswith(r + "/")), key=len, default=None)
    for name in RS_MOD.findall(text):
        for p in (f"{directory}/{name}.rs", f"{directory}/{name}/mod.rs",
                  f"{parent}/{name}.rs", f"{parent}/{name}/mod.rs"):
            if p in tree:
                yield p
                break
    for target in RS_USE.findall(text):
        prefix, *parts = target.split("::")
        if prefix == "crate" and root is not None:
            base = f"{root}/src" if root else "src"
        elif prefix in ("super", "self"):
            base = str(Path(directory).parent) if prefix == "super" else directory
        elif prefix in crates:
            base = str(Path(crates[prefix]) / "src")
        else:
            continue
        options = []
        for n in range(len(parts), 0, -1):
            start = f"{base}/{'/'.join(parts[:n])}"
            options.extend((start + ".rs", start + "/mod.rs"))
        for p in (*options, f"{base}/lib.rs", f"{base}/main.rs"):
            if p in tree:
                yield p
                break


def _test_name(path):
    name = Path(path).name.lower()
    for pattern in (r"^test_(.+)\.\w+$", r"^(.+)_test\.\w+$", r"^(.+)\.(?:test|spec)\.\w+$", r"^(.+)_tests?\.\w+$"):
        if m := re.match(pattern, name):
            return m[1], True
    return Path(name).stem, False


def build_graph(nodes, tree, sources, commits):
    """Undirected, additive static v2 edges. Apply the cutoff after all features."""
    weights = defaultdict(float)
    imports, copies = set(), set()
    included = set(nodes)
    src = {p: sources.get(p, "") if ext(p) in TEXT_EXT else "" for p in nodes}
    modules = {name: p for p in sorted(tree) if (name := _module(p))}
    roots, crates = set(), {}
    for p in sorted(tree):
        if p.endswith("Cargo.toml"):
            root = p.rpartition("/")[0]
            roots.add(root)
            if m := re.search(r'^\s*name\s*=\s*"([^"]+)"', sources.get(p, ""), re.MULTILINE):
                crates[m[1].replace("-", "_")] = root

    stems, filenames, owners = defaultdict(list), defaultdict(list), defaultdict(set)
    tests = defaultdict(lambda: ([], []))
    groups = defaultdict(list)
    for p in nodes:
        stem = Path(p).stem
        if len(stem) >= 5 and stem.lower() not in GENERIC:
            stems[stem].append(p)
        filenames[Path(p).name].append(p)
        name, is_test = _test_name(p)
        tests[name][int(is_test)].append(p)
        groups[p.split("/", 1)[0]].append(p)
        text, suffix = src[p], ext(p)
        if not text or suffix not in CODE_EXT:
            continue
        refs = set()
        if suffix == ".py":
            refs, names = _python(p, text, modules)
        else:
            names = {n for rx in DEFINITIONS for n in rx.findall(text)
                     if n not in COMMON and not n.startswith("test")}
            if suffix in {".ts", ".tsx", ".js", ".mjs", ".cjs"}:
                refs = {_relative(p, next(filter(bool, match)), tree) for match in JS_IMPORT.findall(text)}
            elif suffix == ".typ":
                refs = {_relative(p, s if s.startswith(".") else "./" + s, tree)
                        for s in TYP_IMPORT.findall(text)}
            elif suffix == ".rs":
                refs = set(_rust(p, text, tree, roots, crates))
        for name in names:
            owners[name].add(p)
        for q in (refs & included) - {p}:
            imports.add(tuple(sorted((p, q))))

    for edge in imports:
        weights[edge] += 1.0
    for stem, files in stems.items():
        if len(files) > 3:
            continue
        rx = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(stem) + r"(?![A-Za-z0-9_])")
        for p in nodes:
            if p not in files and ext(p) != ".md" and rx.search(src[p]):
                for q in files:
                    edge = tuple(sorted((p, q)))
                    if edge not in imports:
                        weights[edge] = 0.5
    for name, files in filenames.items():
        if ext(name) not in CODE_EXT or Path(name).stem.lower() in GENERIC:
            continue
        for a, b in combinations(sorted(files), 2):
            left, right = src[a].splitlines(), src[b].splitlines()
            if left and right and SequenceMatcher(None, left, right, autojunk=False).quick_ratio() >= 0.8:
                weights[a, b] += 3.0
                copies.add((a, b))
    for name, (impl, checks) in tests.items():
        if len(name) >= 4:
            for test in checks:
                for source in impl:
                    weights[tuple(sorted((test, source)))] += 0.5
    shared = Counter()
    for files in owners.values():
        if 2 <= len(files) <= 4:
            shared.update(combinations(sorted(files), 2))
    for edge, count in shared.items():
        if edge not in copies:
            weights[edge] += min(2.0, count * 0.5)
    cochange = defaultdict(float)
    for files in commits:
        changed = set(files)
        if 2 <= len(changed) <= 30:
            for edge in combinations(sorted(changed & included), 2):
                cochange[edge] += 1.0 / (len(changed) - 1)
    for edge, value in cochange.items():
        weights[edge] += min(2.0, value)
    for p in nodes:
        if ext(p) == ".md" and src[p]:
            for q in nodes:
                if ext(q) in CODE_EXT:
                    name, stem = Path(q).name, Path(q).stem
                    if name in src[p] or (len(stem) > 6 and stem.lower() not in GENERIC and f"`{stem}" in src[p]):
                        weights[tuple(sorted((p, q)))] += 0.3
    for group in groups.values():
        if len(group) <= 120:
            for edge in combinations(sorted(group), 2):
                weights[edge] += 0.05
    return {key: value for key, value in sorted(weights.items()) if value >= TAU}
