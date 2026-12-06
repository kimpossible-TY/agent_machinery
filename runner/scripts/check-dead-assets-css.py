"""Check for unreferenced web assets and dead CSS classes added or modified in the diff."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from reader_paths import changed_files, git_ls_files, verify_repo_path

ASSET_EXTENSIONS = {".svg", ".png", ".jpg", ".jpeg", ".webp", ".woff2", ".ico", ".gif", ".woff"}
ASSET_CORPUS_EXTENSIONS = {".js", ".mjs", ".ts", ".tsx", ".html", ".css", ".py", ".json", ".webmanifest"}
CSS_CORPUS_EXTENSIONS = {".js", ".mjs", ".ts", ".tsx", ".html", ".py"}
EXCLUDED_PARTS = {"tests", "test", "vendor", "node_modules"}
MANIFEST_NAMES = {"assets.json", "home-assets.json"}
GROUP_AT_RULES = {"media", "supports", "container", "layer", "scope", "document", "starting-style"}

CSS_COMMENT_OR_STRING = re.compile(
    r"/\*.*?\*/|\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'",
    re.DOTALL,
)
CSS_ATTR_SELECTOR = re.compile(r"\[[^\]]*\]")
CSS_CLASS_SELECTOR = re.compile(r"(?<!\\)\.(--?[A-Za-z_][A-Za-z0-9_-]*|[A-Za-z_][A-Za-z0-9_-]*)")
DYNAMIC_PREFIX_PATTERNS = (
    re.compile(r"([A-Za-z_][A-Za-z0-9_-]*[-_])\$\{"),
    re.compile(r"([A-Za-z_][A-Za-z0-9_-]*[-_])\{"),
    re.compile(r"['\"]([A-Za-z_][A-Za-z0-9_-]*[-_])['\"]\s*\+"),
)


def _repo_files(*prefixes):
    try:
        return list(git_ls_files(*prefixes))
    except ValueError as exc:
        sys.exit(str(exc))


def _verify_repo_path(path):
    try:
        verify_repo_path(path)
    except ValueError as exc:
        sys.exit(str(exc))


def _manifest_candidate_is_file(candidate):
    path = Path(candidate)
    if path.exists() or path.is_symlink():
        _verify_repo_path(path)
        return path.is_file()

    # A missing final component must not hide an invalid symlink prefix. Validate
    # every symlink prefix (including dangling links), then validate the resolved
    # path so .git/backslash/traversal components still fail closed.
    has_symlink_prefix = False
    current = Path()
    for part in path.parts:
        current = current / part
        if current.is_symlink():
            has_symlink_prefix = True
            _verify_repo_path(current)
    if not has_symlink_prefix:
        _verify_repo_path(path)
        return False
    try:
        resolved = path.resolve(strict=False).relative_to(Path.cwd().resolve())
    except (OSError, RuntimeError, ValueError):
        _verify_repo_path(path)
        return False
    _verify_repo_path(resolved)
    return False


def _strip_preserve_newlines(match):
    return "".join("\n" if ch == "\n" else " " for ch in match.group(0))


def strip_css_comments_and_strings(source):
    return CSS_COMMENT_OR_STRING.sub(_strip_preserve_newlines, source)


def extract_css_classes(source):
    """Return {class_name: first_1based_line} for class selectors in CSS source."""
    cleaned = strip_css_comments_and_strings(source)
    classes = {}
    stack = ["root"]
    buf_start = 0
    paren_depth = 0
    bracket_depth = 0

    for idx, ch in enumerate(cleaned):
        if ch == "(":
            paren_depth += 1
        elif ch == ")" and paren_depth > 0:
            paren_depth -= 1
        elif ch == "[":
            bracket_depth += 1
        elif ch == "]" and bracket_depth > 0:
            bracket_depth -= 1
        elif paren_depth == 0 and bracket_depth == 0:
            if ch == ";":
                buf_start = idx + 1
            elif ch == "{":
                prelude = cleaned[buf_start:idx]
                if stack[-1] == "skip":
                    stack.append("skip")
                else:
                    stripped = prelude.strip()
                    if stripped.startswith("@"):
                        at_match = re.match(r"@([A-Za-z-]+)", stripped)
                        if at_match and at_match.group(1).lower() in GROUP_AT_RULES:
                            stack.append("group")
                        else:
                            stack.append("skip")
                    else:
                        selector_text = CSS_ATTR_SELECTOR.sub(_strip_preserve_newlines, prelude)
                        for match in CSS_CLASS_SELECTOR.finditer(selector_text):
                            name = match.group(1)
                            if name not in classes:
                                line_no = cleaned.count("\n", 0, buf_start + match.start()) + 1
                                classes[name] = line_no
                        stack.append("rule")
                buf_start = idx + 1
            elif ch == "}":
                if len(stack) > 1:
                    stack.pop()
                buf_start = idx + 1

    return classes


def _collect_asset_manifest_entries(data):
    entries = []
    if isinstance(data, str):
        if Path(data).suffix.lower() in ASSET_EXTENSIONS:
            entries.append(data)
    elif isinstance(data, list):
        for item in data:
            entries.extend(_collect_asset_manifest_entries(item))
    elif isinstance(data, dict):
        for value in data.values():
            entries.extend(_collect_asset_manifest_entries(value))
    return entries


def _load_corpora():
    asset_chunks = []
    css_chunks = []
    for path in _repo_files():
        if EXCLUDED_PARTS & set(path.parts):
            continue
        suffix = path.suffix.lower()
        if suffix not in ASSET_CORPUS_EXTENSIONS:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if path.name not in MANIFEST_NAMES:
            asset_chunks.append(text)
        if suffix in CSS_CORPUS_EXTENSIONS:
            css_chunks.append(text)
    asset_corpus = "\n".join(asset_chunks)
    css_corpus = "\n".join(css_chunks)
    dynamic_prefixes = set()
    for pattern in DYNAMIC_PREFIX_PATTERNS:
        dynamic_prefixes.update(pattern.findall(css_corpus))
    return asset_corpus, css_corpus, dynamic_prefixes


def _asset_referenced(filename, asset_corpus):
    pattern = re.compile(r"(?<![A-Za-z0-9_.-])" + re.escape(filename) + r"(?![A-Za-z0-9_-])")
    return bool(pattern.search(asset_corpus))


def _css_class_referenced(class_name, css_corpus, dynamic_prefixes):
    pattern = re.compile(r"(?<![A-Za-z0-9_-])" + re.escape(class_name) + r"(?![A-Za-z0-9_-])")
    if pattern.search(css_corpus):
        return True
    return any(class_name.startswith(prefix) for prefix in dynamic_prefixes)


def _previous_file_text(merge_base, path):
    posix = path.as_posix()
    if not subprocess.check_output(["git", "ls-tree", merge_base, "--", posix]):
        return ""
    return subprocess.check_output(["git", "show", f"{merge_base}:{posix}"], text=True, errors="ignore")


def _normalize_web_root(raw):
    path = Path(raw)
    if path.is_absolute() or ".." in path.parts:
        sys.exit(f"invalid --web-root: {raw}")
    posix = path.as_posix().rstrip("/")
    if not posix or posix == ".":
        sys.exit(f"invalid --web-root: {raw}")
    return Path(posix)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base",
        default=os.environ.get("OMB_DIFF_BASE", "origin/main"),
        help="git base ref for diff mode (default: $OMB_DIFF_BASE or origin/main)",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="scan all assets and CSS classes under --web-root instead of only diff changes",
    )
    parser.add_argument(
        "--web-root",
        default="tools/flow-reader/web",
        help="relative path to web root directory (default: tools/flow-reader/web)",
    )
    args = parser.parse_args()
    web_root = _normalize_web_root(args.web_root)
    web_root_str = web_root.as_posix()

    merge_base = None
    if args.all:
        candidates = _repo_files(web_root_str)
    else:
        try:
            merge_base = subprocess.check_output(
                ["git", "merge-base", args.base, "HEAD"],
                text=True,
                stderr=subprocess.PIPE,
            ).strip()
            candidates = list(changed_files(merge_base, web_root_str))
        except subprocess.CalledProcessError as exc:
            sys.exit(f"failed to resolve diff against {args.base}: {exc}")
        except ValueError as exc:
            sys.exit(str(exc))

    asset_files = []
    manifest_files = []
    css_files = []
    for path in candidates:
        if EXCLUDED_PARTS & set(path.parts):
            continue
        suffix = path.suffix.lower()
        if suffix in ASSET_EXTENSIONS:
            asset_files.append(path)
        elif path.name in MANIFEST_NAMES:
            manifest_files.append(path)
        elif suffix == ".css":
            css_files.append(path)

    if not asset_files and not manifest_files and not css_files:
        return

    asset_corpus, css_corpus, dynamic_prefixes = _load_corpora()
    errors = []

    for asset_path in asset_files:
        if not _asset_referenced(asset_path.name, asset_corpus):
            errors.append(f"{asset_path.as_posix()}: unreferenced web asset")

    for manifest_path in manifest_files:
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"{manifest_path.as_posix()}: invalid {manifest_path.name}: {exc}")
            continue
        for entry in _collect_asset_manifest_entries(data):
            entry_rel = Path(entry.lstrip("/"))
            if ".." in entry_rel.parts:
                errors.append(f"{manifest_path.as_posix()}: invalid asset entry '{entry}'")
                continue
            possible = [manifest_path.parent / entry_rel, web_root / entry_rel, entry_rel]
            found = None
            for candidate in possible:
                if _manifest_candidate_is_file(candidate):
                    found = candidate
                    break
            if found is None:
                errors.append(f"{manifest_path.as_posix()}: missing asset entry '{entry}'")
            elif not _asset_referenced(entry_rel.name, asset_corpus):
                errors.append(f"{manifest_path.as_posix()}: unreferenced asset entry '{entry}'")

    for css_path in css_files:
        current_text = css_path.read_text(encoding="utf-8", errors="ignore")
        current_classes = extract_css_classes(current_text)
        if args.all:
            new_classes = current_classes
        else:
            previous_text = _previous_file_text(merge_base, css_path)
            previous_classes = extract_css_classes(previous_text) if previous_text else {}
            new_classes = {
                name: line_no
                for name, line_no in current_classes.items()
                if name not in previous_classes
            }
        for class_name, line_no in sorted(new_classes.items(), key=lambda item: (item[1], item[0])):
            if not _css_class_referenced(class_name, css_corpus, dynamic_prefixes):
                errors.append(
                    f"{css_path.as_posix()}:{line_no}: dead CSS class '.{class_name}' "
                    f"is not referenced in JS/HTML/Python"
                )

    if errors:
        sys.exit("\n".join(errors))


if __name__ == "__main__":
    main()
