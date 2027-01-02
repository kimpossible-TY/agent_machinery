"""Reference extraction and local/cross-project target resolution for Typst notes."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from math_agent_linter.models import BlockSpan, ResolvedReference
from math_agent_linter.parser.blocks import (
    LineIndex,
    find_matching_delim,
    find_matching_math,
    parse_macro_call,
    skip_block_comment,
    skip_line_comment,
    skip_raw_text,
    skip_string,
)

_SKIP_DIRS = frozenset(
    {".git", ".venv", "venv", "build", "node_modules", ".agents", ".opencode", "__pycache__"}
)

_LOCAL_REF_RE = re.compile(
    r'#?\(\s*([A-Za-z_][A-Za-z0-9_]*)\.ref\s*\)\(\s*"([^"]+)"\s*\)'
)
# Matches typst-linter `core.project-ref-arguments`: strictly two positional args
# (`"project-key"` and `<global-label>`, never a string second argument).
_PROJECT_REF_RE = re.compile(
    r'#project-ref\(\s*"([^"]+)"\s*,\s*<([A-Za-z][A-Za-z0-9_:-]*)>\s*,?\s*\)'
)
_AT_REF_RE = re.compile(r"@([A-Za-z][A-Za-z0-9_:-]*)")
_NATIVE_REF_RE = re.compile(r"#ref\(\s*<([A-Za-z][A-Za-z0-9_:-]*)>\s*(?=[,)])")
_LOCAL_TAG_DEF_RE = re.compile(
    r'#?\(\s*([A-Za-z_][A-Za-z0-9_]*)\.tag\s*\)\(\s*"([^"]+)"\s*\)'
)
_LOCAL_SCOPE_RE = re.compile(
    r"#local-tag-scope\(\s*\(?\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)?\s*=>"
)
_ANGLE_LABEL_DEF_RE = re.compile(r"<([A-Za-z][A-Za-z0-9_:-]*)>")
_BIB_ENTRY_RE = re.compile(
    r"@([A-Za-z]+)\s*\{\s*([A-Za-z0-9_:-]+)\s*,([\s\S]*?)\n\}",
    re.MULTILINE,
)

_MAX_EXCERPT_CHARS = 550


def infer_repo_root(target_path: str | Path) -> Path:
    """Infer the Typst project root from a target file path."""
    p = Path(target_path).resolve()
    start_dir = p if p.is_dir() else p.parent
    cur = start_dir
    for _ in range(5):
        if (
            (cur / "main.typ").exists()
            or (cur / ".git").exists()
            or (cur / "Styles").is_dir()
        ):
            return cur
        if cur.parent == cur:
            break
        cur = cur.parent
    return start_dir


_ENCLOSING_BLOCK_RE = re.compile(
    r"#(?:definition|proposition|lemma|theorem|corollary|note|remark|figure|flowbox|mannot-scope|local-scope-annotations|block)\b"
)


def _truncate_excerpt(
    snippet: str,
    max_chars: int = _MAX_EXCERPT_CHARS,
    *,
    anchor: str = "head_and_tail",
) -> str:
    cleaned = re.sub(r"\n{3,}", "\n\n", snippet.strip())
    if len(cleaned) <= max_chars:
        return cleaned
    if max_chars <= 8:
        return cleaned[:max_chars]
    if anchor == "head":
        return cleaned[: max_chars - 3].rstrip() + "..."
    if anchor == "tail":
        tail = cleaned[-(max_chars - 3) :].lstrip()
        ws = re.search(r"\s", tail[:24])
        if ws and len(tail) - ws.end() >= max_chars // 2:
            tail = tail[ws.end() :].lstrip()
        return "..." + tail
    # Default "head_and_tail": preserve both opening header/LHS and concluding formula + label
    head_budget = max(1, int((max_chars - 5) * 0.45))
    tail_budget = max(1, max_chars - 5 - head_budget)
    head_part = cleaned[:head_budget].rstrip()
    tail_part = cleaned[-tail_budget:].lstrip()
    return f"{head_part} ... {tail_part}"


def _prepend_truncated_context(
    prev_ctx: str,
    core_snippet: str,
    max_chars: int = _MAX_EXCERPT_CHARS,
) -> str:
    """Keep `core_snippet` intact at the tail while prepending as much `prev_ctx` as fits."""
    core_cleaned = re.sub(r"\n{3,}", "\n\n", core_snippet.strip())
    if len(core_cleaned) >= max_chars:
        return _truncate_excerpt(core_cleaned, max_chars=max_chars, anchor="head_and_tail")
    prev_cleaned = re.sub(r"\n{3,}", "\n\n", prev_ctx.strip())
    if not prev_cleaned:
        return core_cleaned
    combined = f"{prev_cleaned}\n{core_cleaned}"
    if len(combined) <= max_chars:
        return combined
    avail = max_chars - len(core_cleaned) - 1  # -1 for '\n'
    if avail <= 12:
        return core_cleaned
    tail_ctx = _truncate_excerpt(prev_cleaned, max_chars=avail, anchor="tail")
    return f"{tail_ctx}\n{core_cleaned}"


def _find_matching_open_dollar(
    text: str,
    window_start: int,
    close_dollar: int,
) -> int | None:
    """Scan `[window_start, close_dollar)` outside comments/strings/raw to find the `$` closing at `close_dollar`."""
    i = window_start
    while i < close_dollar:
        if text[i : i + 2] == "//":
            i = skip_line_comment(text, i)
            continue
        if text[i : i + 2] == "/*":
            i = skip_block_comment(text, i)
            continue
        if text[i] == "`":
            i = skip_raw_text(text, i)
            continue
        if text[i] == '"':
            i = skip_string(text, i)
            continue
        if text[i] == "\\":
            i += 2 if (i + 1 < close_dollar and text[i + 1] != "\n") else 1
            continue
        if text[i] == "$":
            end_m = find_matching_math(text, i, end=close_dollar + 1)
            if end_m == close_dollar:
                return i
            i = max(end_m + 1, i + 1)
            continue
        i += 1
    return None


def _find_enclosing_macro_start(
    text: str,
    window_start: int,
    close_delim_end: int,
) -> int | None:
    """Find the outermost `#theorem`/`#definition`/`#figure`/`#mannot-scope` call ending at `close_delim_end`."""
    i = window_start
    while i < close_delim_end:
        if text[i : i + 2] == "//":
            i = skip_line_comment(text, i)
            continue
        if text[i : i + 2] == "/*":
            i = skip_block_comment(text, i)
            continue
        if text[i] == "`":
            i = skip_raw_text(text, i)
            continue
        if text[i] == '"':
            i = skip_string(text, i)
            continue
        if text[i] == "$":
            i = find_matching_math(text, i, end=close_delim_end) + 1
            continue
        if text[i] == "#" and _ENCLOSING_BLOCK_RE.match(text, i):
            call = parse_macro_call(text, i, close_delim_end + 1)
            if call is not None and call.end == close_delim_end:
                return call.start
        i += 1
    return None


def _extract_snippet_around_offset(
    text: str,
    li: LineIndex,
    offset: int,
    label_end: int | None = None,
) -> str:
    """Extract a mathematical snippet anchored on the labeled construct so formulas are never cut off."""
    target_line = li.offset_to_line(offset)
    ls = li.line_to_start_offset(target_line)
    prefix = text[ls:offset].strip()
    eff_label_end = max(label_end or offset, li.line_to_end_offset(target_line))

    # Case 1: heading label (`== Title <label>` or `=== Title <label>`)
    if prefix.startswith("=="):
        end_line = min(li.num_lines, target_line + 4)
        s_off = li.line_to_start_offset(target_line)
        e_off = li.line_to_end_offset(end_line)
        return _truncate_excerpt(text[s_off:e_off], anchor="head")

    # Determine effective prefix line when `<label>` or `#(s.tag)` sits alone on the next line
    delim_search_end = offset
    delim_prefix = prefix
    if not delim_prefix and target_line > 1:
        prev_ls = li.line_to_start_offset(target_line - 1)
        prev_le = li.line_to_end_offset(target_line - 1)
        prev_str = text[prev_ls:prev_le].rstrip()
        if prev_str.endswith(("$", "]", ")")):
            delim_prefix = prev_str.strip()
            delim_search_end = prev_ls + len(prev_str)

    # Case 2: display equation immediately preceding label (`$ ... $ <label>`)
    if delim_prefix.endswith("$"):
        lookback_start = max(1, target_line - 45)
        window_start_off = li.line_to_start_offset(lookback_start)
        close_dollar = text.rfind("$", window_start_off, delim_search_end)
        if close_dollar != -1:
            open_dollar = _find_matching_open_dollar(text, window_start_off, close_dollar)
            if open_dollar is not None:
                eq_start_line = li.offset_to_line(open_dollar)
                eq_start_off = li.line_to_start_offset(eq_start_line)
                core_eq = text[eq_start_off:eff_label_end]
                ctx_start_line = max(1, eq_start_line - 3)
                ctx_lines: list[str] = []
                for ln in range(eq_start_line - 1, ctx_start_line - 1, -1):
                    ln_s = text[li.line_to_start_offset(ln) : li.line_to_end_offset(ln)].strip()
                    if not ln_s or ln_s.startswith(("==", "#proof")):
                        break
                    ctx_lines.append(ln_s)
                ctx_lines.reverse()
                prev_ctx = "\n".join(ctx_lines)
                return _prepend_truncated_context(prev_ctx, core_eq)

    # Case 3: closing ']' or ')' of a theorem/definition/figure/mannot block before label
    if delim_prefix.endswith("]") or delim_prefix.endswith(")"):
        lookback_start = max(1, target_line - 90)
        window_start_off = li.line_to_start_offset(lookback_start)
        trimmed_before = text[window_start_off:delim_search_end].rstrip()
        close_delim_end = window_start_off + len(trimmed_before)
        macro_start = _find_enclosing_macro_start(text, window_start_off, close_delim_end)
        if macro_start is not None:
            return _truncate_excerpt(
                text[macro_start:eff_label_end],
                anchor="head_and_tail",
            )
        # Fallback if macro spans even further back: search nearest theorem/figure header
        macro_matches = list(
            _ENCLOSING_BLOCK_RE.finditer(text[window_start_off:delim_search_end])
        )
        if macro_matches:
            m_start = window_start_off + macro_matches[-1].start()
            return _truncate_excerpt(
                text[m_start:eff_label_end],
                anchor="head_and_tail",
            )

    # Fallback: center/tail-anchor around target_line so the labeled line is always retained
    s_line = max(1, target_line - 4)
    e_line = min(li.num_lines, target_line + 1)
    core_line = text[ls : li.line_to_end_offset(e_line)]
    prev_ctx = text[li.line_to_start_offset(s_line) : ls]
    return _prepend_truncated_context(prev_ctx, core_line)


def _scan_label_definitions(
    text: str,
    *,
    scopes: list[tuple[str, int, int]] | None = None,
) -> list[tuple[str, int, int, str]]:
    """Scan Typst text for `#(s.tag)(\"...\")` and `<label>` definitions.

    Skips line comments (`//`), block comments (`/* ... */`), raw backtick code
    blocks (`` `...` `` / ```` ```...``` ````), string literals, `#import`/`#include`
    lines, inline mannot `tag: #(m.tag)(...)`, and `#project-ref`/`#link`/`#ref` usages.
    Returns `(kind, start, end, label_name)`.
    """
    n = len(text)
    defs: list[tuple[str, int, int, str]] = []
    math_end = -1
    i = 0

    while i < n:
        if text[i : i + 2] == "//":
            i = skip_line_comment(text, i)
            continue
        if text[i : i + 2] == "/*":
            i = skip_block_comment(text, i)
            continue
        if text[i] == "`":
            i = skip_raw_text(text, i)
            continue

        at_line_start = i == 0 or text[i - 1] == "\n"
        if at_line_start:
            stripped_pos = i
            while stripped_pos < n and text[stripped_pos] in " \t":
                stripped_pos += 1
            if text[stripped_pos : stripped_pos + 7] in ("#import", "#includ"):
                nl = text.find("\n", i)
                i = n if nl == -1 else nl + 1
                continue

        ch = text[i]
        if ch == '"':
            i = skip_string(text, i)
            continue
        if ch == "\\":
            i += 2 if (i + 1 < n and text[i + 1] != "\n") else 1
            continue

        if ch == "$" and i > math_end:
            # The middle of $a<b>c$ is a comparison. Keep scanning for
            # explicit tag calls and accept real labels after the equation.
            close = find_matching_math(text, i)
            if close > i and text[close] == "$":
                math_end = close

        if ch == "#":
            if scopes is not None and (scope := _LOCAL_SCOPE_RE.match(text, i)):
                close = find_matching_delim(text, i + len("#local-tag-scope"), "(", ")", mode="code")
                scopes.append((scope.group(1), scope.end(), close))
            ref = _NATIVE_REF_RE.match(text, i) or _PROJECT_REF_RE.match(text, i)
            if ref:
                i = ref.end()
                continue

        if ch in ("#", "("):
            m_tag = _LOCAL_TAG_DEF_RE.match(text, i)
            if m_tag:
                before_ctx = text[max(0, m_tag.start() - 16) : m_tag.start()]
                if not re.search(r"tag\s*:\s*$", before_ctx):
                    defs.append(("local_tag", m_tag.start(), m_tag.end(), m_tag.group(2)))
                i = m_tag.end()
                continue

        if ch == "<" and i > math_end:
            m_lbl = _ANGLE_LABEL_DEF_RE.match(text, i)
            if m_lbl:
                before_ctx = text[max(0, m_lbl.start() - 60) : m_lbl.start()]
                if not re.search(r"#?(?:project-ref|link|ref)\([^)\n]*$", before_ctx):
                    defs.append(("angle_label", m_lbl.start(), m_lbl.end(), m_lbl.group(1)))
                i = m_lbl.end()
                continue

        i += 1

    return defs


@dataclass
class _FileTargets:
    labels: dict[str, str] = field(default_factory=dict)
    scopes: list[tuple[str, int, int]] = field(default_factory=list)
    tags: dict[tuple[str, int, str], str | None] = field(default_factory=dict)

    def tag_key(self, variable: str, offset: int, tag: str) -> tuple[str, int, str]:
        # A nested lambda shadows only its own variable. Bare snippets can
        # still refer to tags on the same variable outside a wrapper.
        for name, start, end in reversed(self.scopes):
            if name == variable and start <= offset < end:
                return variable, start, tag
        return variable, -1, tag


def _index_single_typst_file(
    text: str, blocks: list[BlockSpan] | None = None
) -> _FileTargets:
    """Keep lexical tags separate from file-wide angle labels."""
    index = _FileTargets()
    definitions = _scan_label_definitions(text, scopes=index.scopes)
    targets = index.labels
    li = LineIndex(text)
    # A name can occur in different lambdas and also as a global label.
    # Join a parsed block to the exact definition ending its statement.
    tag_names = {name for kind, _, _, name in definitions if kind == "local_tag"}
    endings: dict[tuple[str, int], list[int]] = {}
    excerpts: dict[int, str] = {}
    for _, _, end, name in definitions:
        if name in tag_names:
            endings.setdefault((name, li.offset_to_line(end - 1)), []).append(end)

    # First index tagged blocks directly (gives highest-quality full statement/equation excerpts)
    if blocks:
        # Prefer B > V > E > S when a tag appears on multiple overlapping blocks
        priority = {"B": 0, "V": 1, "E": 2, "S": 3, "P": 4}
        ordered = sorted(blocks, key=lambda b: priority.get(b.kind, 9))
        for blk in ordered:
            tag = blk.metadata.get("tag")
            if tag in tag_names:
                statement = blk.text
                if blk.kind == "B" and blk.metadata.get("has_proof"):
                    call = parse_macro_call(statement, 0, len(statement))
                    if call is None or call.tag != tag or call.tag_end is None:
                        continue
                    statement = statement[:call.tag_end]
                line = int(blk.metadata.get("statement_line_end", blk.line_end))
                for end in endings.get((tag, line), ()):
                    if end not in excerpts and text.endswith(statement, 0, end):
                        excerpts[end] = _truncate_excerpt(statement, anchor="head_and_tail")
            elif tag and tag not in targets:
                if blk.kind == "B" and "statement_line_end" in blk.metadata:
                    stmt_ls = int(blk.metadata.get("statement_line_start", blk.line_start))
                    stmt_le = int(blk.metadata.get("statement_line_end", blk.line_end))
                    s_off = li.line_to_start_offset(stmt_ls)
                    e_off = li.line_to_end_offset(stmt_le)
                    targets[tag] = _truncate_excerpt(
                        text[s_off:e_off], anchor="head_and_tail"
                    )
                elif blk.kind == "S":
                    targets[tag] = _truncate_excerpt(blk.text, anchor="head")
                else:
                    targets[tag] = _truncate_excerpt(blk.text, anchor="head_and_tail")

    # Index remaining `#(var.tag)("...")` and `<label>` definitions (ignoring comments/raw/strings)
    for kind, start_off, end_off, name in definitions:
        if kind == "local_tag":
            match = _LOCAL_TAG_DEF_RE.match(text, start_off)
            assert match is not None
            key = index.tag_key(match.group(1), start_off, name)
            # A duplicate in the same binding is ambiguous.
            if key in index.tags:
                index.tags[key] = None
            else:
                index.tags[key] = excerpts.get(end_off) or _extract_snippet_around_offset(
                    text, li, start_off, label_end=end_off
                )
            continue
        if name in targets:
            continue
        targets[name] = excerpts.get(end_off) or _extract_snippet_around_offset(
            text, li, start_off, label_end=end_off
        )

    return index


def _index_bib_file(bib_text: str) -> dict[str, str]:
    """Extract concise summaries for BibTeX entries (`@book{Key, ...}`)."""
    entries: dict[str, str] = {}
    for m in _BIB_ENTRY_RE.finditer(bib_text):
        entry_type = m.group(1).lower()
        key = m.group(2).strip()
        body = m.group(3)
        title_m = re.search(r'title\s*=\s*[{"]([^}"]+)[}"]', body, re.IGNORECASE)
        author_m = re.search(r'author\s*=\s*[{"]([^}"]+)[}"]', body, re.IGNORECASE)
        year_m = re.search(r'year\s*=\s*[{"]?(\d{4})[}"]?', body, re.IGNORECASE)
        parts = [f"Bibliography ({entry_type}) @{key}:"]
        if author_m:
            parts.append(author_m.group(1).strip())
        if title_m:
            parts.append(f'"{title_m.group(1).strip()}"')
        if year_m:
            parts.append(f"({year_m.group(1)})")
        entries[key] = " ".join(parts)
    return entries


def _iter_typst_files(root: Path) -> list[Path]:
    """Recursively list .typ files under root while skipping virtualenvs/build dirs."""
    result: list[Path] = []
    if not root.exists():
        return result

    def _walk(directory: Path) -> None:
        try:
            entries = sorted(directory.iterdir())
        except OSError:
            return
        for entry in entries:
            if entry.is_dir():
                if entry.name in _SKIP_DIRS or entry.name.startswith("."):
                    continue
                _walk(entry)
            elif entry.is_file() and entry.suffix == ".typ":
                result.append(entry)

    _walk(root)
    return result


@lru_cache(maxsize=1024)
def _index_repo_typ_file_cached(
    file_path_str: str,
    mtime_ns: int,
    size: int,
) -> tuple[tuple[str, str], ...]:
    _ = (mtime_ns, size)
    typ_file = Path(file_path_str)
    try:
        content = typ_file.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ()
    if "<" not in content:
        return ()
    li = LineIndex(content)
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for kind, start_off, end_off, label in _scan_label_definitions(content):
        if kind != "angle_label" or label in seen:
            continue
        seen.add(label)
        excerpt = _extract_snippet_around_offset(
            content, li, start_off, label_end=end_off
        )
        pairs.append((label, excerpt))
    return tuple(pairs)


@lru_cache(maxsize=128)
def _index_repo_bib_file_cached(
    file_path_str: str,
    mtime_ns: int,
    size: int,
) -> tuple[tuple[str, str], ...]:
    _ = (mtime_ns, size)
    try:
        bib_text = Path(file_path_str).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ()
    return tuple(_index_bib_file(bib_text).items())


def _compute_repo_signature(
    root: Path,
    exclude_file: Path | None = None,
) -> tuple[tuple[str, str, int, int], ...]:
    """Build `(kind, rel_path, mtime_ns, size)` tuple for cache-safe repo indexing."""
    if not root.exists():
        return ()
    excluded = Path(exclude_file).resolve() if exclude_file is not None else None
    sig: list[tuple[str, str, int, int]] = []
    for typ_file in _iter_typst_files(root):
        try:
            if excluded is not None and typ_file.resolve() == excluded:
                continue
            st = typ_file.stat()
        except OSError:
            continue
        sig.append(("typ", str(typ_file.relative_to(root)), st.st_mtime_ns, st.st_size))
    for bib_file in sorted(root.glob("*.bib")):
        try:
            st = bib_file.stat()
        except OSError:
            continue
        sig.append(("bib", str(bib_file.relative_to(root)), st.st_mtime_ns, st.st_size))
    return tuple(sig)


@lru_cache(maxsize=32)
def _cached_repo_index(
    repo_root_str: str,
    repo_sig: tuple[tuple[str, str, int, int], ...] | None = None,
) -> dict[str, str]:
    root = Path(repo_root_str)
    index: dict[str, str] = {}
    if not root.exists():
        return index

    entries = repo_sig if repo_sig is not None else _compute_repo_signature(root)
    for kind, rel_str, mtime_ns, size in entries:
        full_path_str = str(root / rel_str)
        if kind == "typ":
            for label, excerpt in _index_repo_typ_file_cached(
                full_path_str, mtime_ns, size
            ):
                if label not in index:
                    index[label] = f"[{rel_str}] {excerpt}"
        elif kind == "bib":
            for key, summary in _index_repo_bib_file_cached(
                full_path_str, mtime_ns, size
            ):
                index.setdefault(key, summary)

    return index


def index_repo_targets(repo_root: Path, *, exclude_file: Path | None = None) -> dict[str, str]:
    """Return mtime/size-validated mapping of label -> excerpt across all .typ/.bib files in repo_root."""
    resolved = repo_root.resolve()
    excluded = Path(exclude_file).resolve() if exclude_file is not None else None
    sig = _compute_repo_signature(resolved, excluded)
    return dict(_cached_repo_index(str(resolved), sig))


def _normalize_project_slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


@lru_cache(maxsize=1)
def _load_project_catalog_titles() -> dict[str, str]:
    """Load `project_key -> title` from `@local/project-references:0.1.0/projects.json` when present."""
    candidates = (
        Path.home()
        / "Library/Application Support/typst/packages/local/project-references/0.1.0/projects.json",
        Path.home()
        / ".local/share/typst/packages/local/project-references/0.1.0/projects.json",
        Path(__file__).resolve().parents[4]
        / "typst-linter/local/project-references/0.1.0/projects.json",
    )
    for path in candidates:
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        projects = data.get("projects")
        if isinstance(projects, dict):
            return {
                str(key): str(val["title"])
                for key, val in projects.items()
                if isinstance(val, dict) and isinstance(val.get("title"), str)
            }
    return {}


def _resolve_sibling_project_dir(repo_root: Path, project_slug: str) -> Path | None:
    """Resolve `#project-ref("pde", ...)` or `#project-ref("complex-analysis", ...)` to sibling dir."""
    candidate_norms = {_normalize_project_slug(project_slug)}
    catalog_title = _load_project_catalog_titles().get(project_slug)
    if catalog_title:
        candidate_norms.add(_normalize_project_slug(catalog_title))
    parent = repo_root.resolve().parent
    if not parent.exists():
        return None
    try:
        for child in parent.iterdir():
            if child.is_dir() and _normalize_project_slug(child.name) in candidate_norms:
                return child
    except OSError:
        return None
    return None


def _extract_usage_context(text: str, li: LineIndex, start: int, end: int) -> str:
    """Return the sentence/line context surrounding a reference usage."""
    ln = li.offset_to_line(start)
    ls = li.line_to_start_offset(ln)
    le = li.line_to_end_offset(ln)
    line_text = text[ls:le].strip()
    if len(line_text) <= 320:
        return line_text
    rel_start = start - ls
    win_start = max(0, rel_start - 140)
    win_end = min(len(line_text), rel_start + (end - start) + 160)
    snippet = line_text[win_start:win_end].strip()
    if win_start > 0:
        snippet = "..." + snippet
    if win_end < len(line_text):
        snippet = snippet + "..."
    return snippet


def _scan_reference_occurrences(
    text: str,
    *,
    include_native: bool = False,
    named_terms: re.Pattern[str] | None = None,
) -> list[tuple[int, int, str, str, str | None]]:
    """Scan Typst text for references, skipping comments, strings, and #import lines.

    Returns list of `(start, end, ref_syntax, target_key, project_slug)`.
    """
    n = len(text)
    found: list[tuple[int, int, str, str, str | None]] = []
    i = 0

    while i < n:
        # Comments
        if text[i : i + 2] == "//":
            i = skip_line_comment(text, i)
            continue
        if text[i : i + 2] == "/*":
            i = skip_block_comment(text, i)
            continue
        if text[i] == "`":
            i = skip_raw_text(text, i)
            continue

        at_line_start = i == 0 or text[i - 1] == "\n"
        if at_line_start:
            # Skip `#import "..."` and `#include "..."` lines completely
            stripped_pos = i
            while stripped_pos < n and text[stripped_pos] in " \t":
                stripped_pos += 1
            if text[stripped_pos : stripped_pos + 7] in ("#import", "#includ"):
                nl = text.find("\n", i)
                i = n if nl == -1 else nl + 1
                continue

        ch = text[i]

        # String literal: skip (so "@preview/mannot" or email in URLs aren't matched)
        if ch == '"':
            i = skip_string(text, i)
            continue

        # Escape
        if ch == "\\":
            i += 2 if (i + 1 < n and text[i + 1] != "\n") else 1
            continue

        # 1. #project-ref("project", <label>)
        if text[i : i + 13] == "#project-ref(":
            m_proj = _PROJECT_REF_RE.match(text, i)
            if m_proj:
                project_slug = m_proj.group(1)
                label = m_proj.group(2)
                found.append(
                    (
                        m_proj.start(),
                        m_proj.end(),
                        m_proj.group(0),
                        label,
                        project_slug,
                    )
                )
                i = m_proj.end()
                continue

        # Opt in for manuscript reviews without changing the gate's reference set.
        if include_native and ch == "#":
            native = _NATIVE_REF_RE.match(text, i)
            if native:
                found.append((i, native.end(), native.group(), native.group(1), None))
                i = native.end()
                continue

        # 2. #(s.ref)("local-name") or (sk.ref)("local-name")
        if ch in ("#", "("):
            m_loc = _LOCAL_REF_RE.match(text, i)
            if m_loc:
                found.append(
                    (
                        m_loc.start(),
                        m_loc.end(),
                        m_loc.group(0),
                        m_loc.group(2),
                        None,
                    )
                )
                i = m_loc.end()
                continue

        # 3. @label_name (not preceded by word char, '.', '/', or '@' to avoid emails/URLs)
        if ch == "@":
            prev_ch = text[i - 1] if i > 0 else " "
            if not (prev_ch.isalnum() or prev_ch in ("_", ".", "/", "@")):
                m_at = _AT_REF_RE.match(text, i)
                if m_at:
                    # Exclude Typst package namespace prefixes like @preview/ or @local/
                    after_end = m_at.end()
                    if after_end < n and text[after_end] == "/":
                        i = after_end + 1
                        continue
                    found.append(
                        (
                            m_at.start(),
                            m_at.end(),
                            m_at.group(0),
                            m_at.group(1),
                            None,
                        )
                    )
                    i = m_at.end()
                    continue

        # A review may also flag unlinked names for manual inspection.
        if named_terms is not None:
            term = named_terms.match(text, i)
            if term and term.end() > i:
                found.append((i, term.end(), term.group(), term.group(), None))
                i = term.end()
                continue

        # Skip `#link("https://...")` URL string safely (handled by `"` check above),
        # while still descending into `#footnote[...]` and `#annot(...)[...]` and math `$...$`
        # so references inside footnotes/equations are captured!
        i += 1

    return found


def extract_and_resolve_references(
    text: str,
    blocks: list[BlockSpan],
    target_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    *,
    exclude_file: Path | None = None,
) -> list[ResolvedReference]:
    """Extract all [R01]..[Rnn] references and resolve their target excerpts."""
    li = LineIndex(text)

    # Subsection lookup from S blocks
    sub_ranges: list[tuple[str, int, int]] = [
        (b.subsection_id, b.line_start, b.line_end)
        for b in blocks
        if b.kind == "S"
    ]

    def find_subsection(line_num: int) -> str:
        for sid, ls, le in sub_ranges:
            if ls <= line_num <= le:
                return sid
        for sid, ls, _ in reversed(sub_ranges):
            if line_num >= ls:
                return sid
        return sub_ranges[0][0] if sub_ranges else "S00"

    # Build local target index
    local_targets = _index_single_typst_file(text, blocks=blocks)

    # Determine repo_root for cross-file resolution
    resolved_root: Path | None = None
    if repo_root is not None:
        resolved_root = Path(repo_root).resolve()
    elif target_path is not None and str(target_path) != "<memory>":
        resolved_root = infer_repo_root(target_path)

    repo_targets: dict[str, str] = (
        index_repo_targets(resolved_root, exclude_file=exclude_file) if resolved_root is not None else {}
    )
    sibling_cache: dict[str, dict[str, str]] = {}

    raw_refs = _scan_reference_occurrences(text)
    results: list[ResolvedReference] = []

    for idx, (start, end, ref_syntax, target_key, project_slug) in enumerate(
        raw_refs, start=1
    ):
        line_start = li.offset_to_line(start)
        line_end = li.offset_to_line(max(end - 1, start))
        sid = find_subsection(line_start)
        context_text = _extract_usage_context(text, li, start, end)

        excerpt: str | None = None
        if project_slug is not None:
            # A missing project or label cannot borrow a same-named local theorem.
            if resolved_root is not None:
                if project_slug not in sibling_cache:
                    sib_dir = _resolve_sibling_project_dir(resolved_root, project_slug)
                    if sib_dir is not None and sib_dir.resolve() == resolved_root:
                        sibling_cache[project_slug] = {**repo_targets, **local_targets.labels}
                    else:
                        sibling_cache[project_slug] = (
                            index_repo_targets(sib_dir, exclude_file=exclude_file) if sib_dir is not None else {}
                        )
                excerpt = sibling_cache[project_slug].get(target_key)
            full_target_key = f"{project_slug}:{target_key}"
        elif local := _LOCAL_REF_RE.fullmatch(ref_syntax):
            excerpt = local_targets.tags.get(local_targets.tag_key(local.group(1), start, target_key))
            full_target_key = target_key
        else:
            excerpt = local_targets.labels.get(target_key) or repo_targets.get(target_key)
            full_target_key = target_key

        results.append(
            ResolvedReference(
                block_id=f"R{idx:02d}",
                subsection_id=sid,
                line_start=line_start,
                line_end=line_end,
                ref_syntax=ref_syntax,
                target_key=full_target_key,
                target_excerpt=excerpt,
                context_text=context_text,
            )
        )

    return results
