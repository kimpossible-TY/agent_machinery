"""Deterministic brace/bracket/math-dollar aware Typst structural block parser."""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass
from typing import Any

from math_agent_linter.models import BlockSpan, ResolvedReference

THEOREM_MACROS = frozenset({"definition", "proposition", "lemma", "theorem", "note"})
VISUAL_MACROS = frozenset(
    {"mannot-scope", "local-scope-annotations", "flowbox", "figure"}
)
TRANSPARENT_WRAPPERS = frozenset({"local-tag-scope", "block"})
MANNOT_MARKERS = (
    "mark(",
    "bmark(",
    "rmark(",
    "pmark(",
    "markub(",
    "cancelmark(",
    "#annot(",
)

_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
_DOTTED_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*(?:\.[A-Za-z_][A-Za-z0-9_-]*)*")
_HEADING_RE = re.compile(r"^(={2,3})[ \t]+(.+?)[ \t]*$")
_LOCAL_TAG_RE = re.compile(
    r'^[ \t]*#\(\s*[A-Za-z_][A-Za-z0-9_]*\.tag\s*\)\(\s*"([^"]+)"\s*\)'
)
_ANGLE_LABEL_RE = re.compile(r"^[ \t]*<([A-Za-z][A-Za-z0-9_:-]*)>")
_WORD_RE = re.compile(r"[^\W\d_]{2,}")
_BOILERPLATE_LINE_RE = re.compile(
    r"^\s*(?:#(?:import|include|set|show|let|v|h|parbreak|pagebreak|colbreak)\b|//|/\*|\*/|\]\s*\)?,?\s*$|\)\s*$)"
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z#$\\(])")


class LineIndex:
    """Fast 1-indexed line lookup from character offsets."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.line_starts: list[int] = [0]
        pos = 0
        while True:
            idx = text.find("\n", pos)
            if idx == -1:
                break
            self.line_starts.append(idx + 1)
            pos = idx + 1
        self.num_lines = len(self.line_starts)

    def offset_to_line(self, offset: int) -> int:
        if offset <= 0:
            return 1
        if offset >= len(self.text):
            return self.num_lines
        return bisect.bisect_right(self.line_starts, offset)

    def line_to_start_offset(self, line: int) -> int:
        clamped = max(1, min(line, self.num_lines))
        return self.line_starts[clamped - 1]

    def line_to_end_offset(self, line: int) -> int:
        clamped = max(1, min(line, self.num_lines))
        if clamped < self.num_lines:
            return self.line_starts[clamped] - 1
        return len(self.text)


def skip_line_comment(text: str, pos: int) -> int:
    """Given text[pos:pos+2] == '//', return offset of '\\n' or len(text)."""
    nl = text.find("\n", pos + 2)
    return len(text) if nl == -1 else nl


def skip_block_comment(text: str, pos: int) -> int:
    """Given text[pos:pos+2] == '/*', return offset immediately after matching '*/'."""
    n = len(text)
    depth = 1
    i = pos + 2
    while i < n and depth > 0:
        if text[i : i + 2] == "/*":
            depth += 1
            i += 2
        elif text[i : i + 2] == "*/":
            depth -= 1
            i += 2
        else:
            i += 1
    return i


def skip_string(text: str, pos: int) -> int:
    """Given text[pos] == '\"', return offset immediately after closing '\"'."""
    n = len(text)
    i = pos + 1
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == '"':
            return i + 1
        i += 1
    return n


def skip_raw_text(text: str, pos: int) -> int:
    """Given text[pos] == '`', return offset immediately after closing backtick(s)."""
    n = len(text)
    k = 0
    while pos + k < n and text[pos + k] == "`":
        k += 1
    if k == 0:
        return pos + 1
    # Two backticks `` with nothing inside is an empty raw element in Typst
    if k == 2:
        return pos + 2
    i = pos + k
    while i < n:
        if text[i] == "`":
            run = 0
            while i + run < n and text[i + run] == "`":
                run += 1
            if (k == 1 and run == 1) or (k >= 3 and run >= k):
                return i + run
            i += run
        else:
            i += 1
    return n


def skip_ws_and_comments(text: str, pos: int, end: int | None = None) -> int:
    """Advance past whitespace and Typst comments."""
    limit = len(text) if end is None else end
    i = pos
    while i < limit:
        ch = text[i]
        if ch.isspace():
            i += 1
        elif text[i : i + 2] == "//":
            i = skip_line_comment(text, i)
        elif text[i : i + 2] == "/*":
            i = skip_block_comment(text, i)
        else:
            break
    return i


def find_matching_math(text: str, open_pos: int, end: int | None = None) -> int:
    """Given text[open_pos] == '$', return index of matching closing '$'."""
    limit = len(text) if end is None else end
    i = open_pos + 1
    while i < limit:
        ch = text[i]
        if ch == "$":
            return i
        if ch == "\\":
            if i + 1 < limit and text[i + 1] != "\n":
                i += 2
            else:
                i += 1
            continue
        if ch == '"':
            i = skip_string(text, i)
            continue
        if text[i : i + 2] == "//":
            i = skip_line_comment(text, i)
            continue
        if text[i : i + 2] == "/*":
            i = skip_block_comment(text, i)
            continue
        if ch == "#":
            i = _skip_embedded_code_in_math(text, i, limit)
            continue
        i += 1
    return limit - 1


def _skip_embedded_code_in_math(text: str, hash_pos: int, limit: int) -> int:
    """Consume an embedded '#...' code call inside math mode (e.g. #annot(...)[...])."""
    i = hash_pos + 1
    if i >= limit:
        return limit
    if text[i] == "(":
        close_p = find_matching_delim(text, i, "(", ")", mode="code", end=limit)
        i = close_p + 1
    elif text[i] == "{":
        close_b = find_matching_delim(text, i, "{", "}", mode="code", end=limit)
        return close_b + 1
    else:
        m = _DOTTED_IDENT_RE.match(text, i)
        if not m:
            return i
        i = m.end()

    # Consume immediately chained call arguments (...) and content blocks [...]
    while i < limit:
        if text[i] == "(":
            close_p = find_matching_delim(text, i, "(", ")", mode="code", end=limit)
            i = close_p + 1
        elif text[i] == "[":
            close_c = find_matching_delim(text, i, "[", "]", mode="content", end=limit)
            i = close_c + 1
        else:
            break
    return i


def find_matching_delim(
    text: str,
    open_pos: int,
    open_ch: str,
    close_ch: str,
    mode: str = "content",
    end: int | None = None,
) -> int:
    """Find matching close delimiter starting at open_pos, respecting Typst nesting."""
    limit = len(text) if end is None else end
    i = open_pos + 1
    while i < limit:
        ch = text[i]
        if text[i : i + 2] == "//":
            i = skip_line_comment(text, i)
            continue
        if text[i : i + 2] == "/*":
            i = skip_block_comment(text, i)
            continue
        if ch == "`":
            i = skip_raw_text(text, i)
            continue
        if ch == "$":
            close_m = find_matching_math(text, i, end=limit)
            i = close_m + 1
            continue

        if mode == "code":
            if ch == '"':
                i = skip_string(text, i)
                continue
            if ch == close_ch:
                return i
            if ch == "(":
                i = find_matching_delim(text, i, "(", ")", mode="code", end=limit) + 1
                continue
            if ch == "{":
                i = find_matching_delim(text, i, "{", "}", mode="code", end=limit) + 1
                continue
            if ch == "[":
                i = (
                    find_matching_delim(text, i, "[", "]", mode="content", end=limit)
                    + 1
                )
                continue
            i += 1
        else:
            # content mode
            if ch == "\\":
                if i + 1 < limit and text[i + 1] != "\n":
                    i += 2
                else:
                    i += 1
                continue
            if ch == close_ch:
                return i
            if ch == "[":
                i = (
                    find_matching_delim(text, i, "[", "]", mode="content", end=limit)
                    + 1
                )
                continue
            if ch == "#":
                i = _skip_code_head_in_content(text, i, limit)
                continue
            i += 1
    return limit - 1


def _skip_code_head_in_content(text: str, hash_pos: int, limit: int) -> int:
    """Advance past a '#...' code expression's code-mode parens/braces in content mode."""
    i = hash_pos + 1
    if i >= limit:
        return limit
    if text[i] == "(":
        close_p = find_matching_delim(text, i, "(", ")", mode="code", end=limit)
        i = close_p + 1
    elif text[i] == "{":
        close_b = find_matching_delim(text, i, "{", "}", mode="code", end=limit)
        return close_b + 1
    else:
        m = _DOTTED_IDENT_RE.match(text, i)
        if not m:
            return i
        i = m.end()

    # Consume immediately adjacent (...) argument lists in code mode so strings inside
    # them (like title: "[foo]") never break content-mode bracket matching.
    while i < limit and text[i] == "(":
        close_p = find_matching_delim(text, i, "(", ")", mode="code", end=limit)
        i = close_p + 1
    return i


@dataclass
class _MacroCall:
    name: str
    start: int
    end: int  # exclusive
    paren_args: tuple[int, int] | None  # (open_pos, close_pos) inclusive
    content_body: tuple[int, int] | None  # (open_pos, close_pos) inclusive
    tag: str | None = None
    tag_end: int | None = None  # exclusive end including trailing tag/label


def parse_macro_call(text: str, hash_pos: int, limit: int) -> _MacroCall | None:
    """Parse '#name(...)[...]' starting at hash_pos."""
    m = _IDENT_RE.match(text, hash_pos + 1)
    if not m:
        return None
    name = m.group(0)
    i = m.end()
    paren_args: tuple[int, int] | None = None
    content_body: tuple[int, int] | None = None

    if i < limit and text[i] == "(":
        close_p = find_matching_delim(text, i, "(", ")", mode="code", end=limit)
        paren_args = (i, close_p)
        i = close_p + 1

    # Check for trailing content block [...] (may follow immediately or after spaces)
    j = i
    while j < limit and text[j] in " \t":
        j += 1
    if j < limit and text[j] == "[":
        close_c = find_matching_delim(text, j, "[", "]", mode="content", end=limit)
        content_body = (j, close_c)
        i = close_c + 1

    tag, tag_end = _match_trailing_tag(text, i, limit)
    return _MacroCall(
        name=name,
        start=hash_pos,
        end=i,
        paren_args=paren_args,
        content_body=content_body,
        tag=tag,
        tag_end=tag_end if tag is not None else i,
    )


def _match_trailing_tag(
    text: str, pos: int, limit: int
) -> tuple[str | None, int]:
    """Match an optional trailing '#(s.tag)(\"...\")' or '<label>' on the same line."""
    line_end = text.find("\n", pos, limit)
    if line_end == -1:
        line_end = limit
    slice_str = text[pos:line_end]
    m_local = _LOCAL_TAG_RE.match(slice_str)
    if m_local:
        return m_local.group(1), pos + m_local.end()
    m_angle = _ANGLE_LABEL_RE.match(slice_str)
    if m_angle:
        return m_angle.group(1), pos + m_angle.end()
    return None, pos


def _extract_lambda_body_from_parens(
    text: str, paren_open: int, paren_close: int
) -> tuple[int, int] | None:
    """Inside '(s => [ ... ], ...)' or '(s => ([ ... ]), ...)' find the primary '[ ... ]' body bounds."""
    i = paren_open + 1
    while i < paren_close:
        ch = text[i]
        if text[i : i + 2] == "//":
            i = skip_line_comment(text, i)
            continue
        if text[i : i + 2] == "/*":
            i = skip_block_comment(text, i)
            continue
        if ch == '"':
            i = skip_string(text, i)
            continue
        if ch == "[":
            close_c = find_matching_delim(
                text, i, "[", "]", mode="content", end=paren_close
            )
            return (i, close_c)
        if ch == "(":
            close_p = find_matching_delim(
                text, i, "(", ")", mode="code", end=paren_close
            )
            # Handle `s => ([ ... ])` parenthesized content body
            nested = _extract_lambda_body_from_parens(text, i, close_p)
            if nested is not None:
                return nested
            i = close_p + 1
            continue
        if ch == "{":
            i = find_matching_delim(text, i, "{", "}", mode="code", end=paren_close) + 1
            continue
        i += 1
    return None


def _extract_named_arg(text: str, paren_open: int, paren_close: int, arg_name: str) -> str | None:
    """Extract a named argument value (string or content block) from '(...)'."""
    inner = text[paren_open + 1 : paren_close]
    # Scan top-level inside parens for `arg_name:`
    i = 0
    n = len(inner)
    pat = re.compile(rf"\b{re.escape(arg_name)}\s*:")
    while i < n:
        ch = inner[i]
        if inner[i : i + 2] == "//":
            i = skip_line_comment(inner, i)
            continue
        if inner[i : i + 2] == "/*":
            i = skip_block_comment(inner, i)
            continue
        if ch == '"':
            i = skip_string(inner, i)
            continue
        if ch == "[":
            i = find_matching_delim(inner, i, "[", "]", mode="content") + 1
            continue
        if ch == "(":
            i = find_matching_delim(inner, i, "(", ")", mode="code") + 1
            continue
        if ch == "{":
            i = find_matching_delim(inner, i, "{", "}", mode="code") + 1
            continue
        m = pat.match(inner, i)
        if m:
            val_pos = skip_ws_and_comments(inner, m.end())
            if val_pos < n and inner[val_pos] == '"':
                end_q = skip_string(inner, val_pos)
                return inner[val_pos + 1 : end_q - 1].strip()
            if val_pos < n and inner[val_pos] == "[":
                end_b = find_matching_delim(inner, val_pos, "[", "]", mode="content")
                return inner[val_pos + 1 : end_b].strip()
            return None
        i += 1
    return None


def _is_display_math(text: str, start: int, end: int) -> bool:
    """Determine if '$...$' at [start, end] is a display math block."""
    inner = text[start + 1 : end]
    if not inner.strip():
        return False
    if "\n" in inner:
        return True
    # Single-line Typst display math: space right after '$' and right before '$',
    # AND standalone on its own line (aside from indentation and optional tag).
    if not (inner[0].isspace() and inner[-1].isspace()):
        return False
    line_start = text.rfind("\n", 0, start) + 1
    before = text[line_start:start]
    if before.strip():
        return False
    line_end = text.find("\n", end + 1)
    if line_end == -1:
        line_end = len(text)
    after = text[end + 1 : line_end].strip()
    if not after:
        return True
    if _LOCAL_TAG_RE.match(after) or _ANGLE_LABEL_RE.match(after):
        return True
    return False


@dataclass
class _RawBlock:
    kind: str
    start: int
    end: int  # exclusive
    line_start: int
    line_end: int
    text: str
    metadata: dict[str, Any]


def _clean_sentence_text(raw: str) -> str:
    """Normalize whitespace and unwrap lightweight formatting macros for context snippets."""
    s = re.sub(r"#(?:paragraph_tab|paragraph-tab)\b", "", raw)
    s = re.sub(r"#(?:highlighted|highlight)\s*(?:\([^)]*\))?\[", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _take_last_sentences(raw: str, max_sentences: int = 2) -> str:
    cleaned = _clean_sentence_text(raw)
    if not cleaned:
        return ""
    parts = [p.strip() for p in _SENTENCE_SPLIT_RE.split(cleaned) if p.strip()]
    if not parts:
        return cleaned
    return " ".join(parts[-max_sentences:])


def _take_first_sentences(raw: str, max_sentences: int = 2) -> str:
    cleaned = _clean_sentence_text(raw)
    if not cleaned:
        return ""
    parts = [p.strip() for p in _SENTENCE_SPLIT_RE.split(cleaned) if p.strip()]
    if not parts:
        return cleaned
    return " ".join(parts[:max_sentences])


def _is_structural_line_start(line: str) -> bool:
    stripped = line.lstrip()
    if not stripped:
        return True
    if stripped.startswith(
        (
            "==",
            "#paragraph_tab",
            "#paragraph-tab",
            "#definition",
            "#proposition",
            "#lemma",
            "#theorem",
            "#note",
            "#proof",
            "#figure",
            "#flowbox",
            "#mannot-scope",
            "#local-scope-annotations",
            "#block",
            "#parbreak",
            "#v(",
            "$",
            "]",
            ")",
        )
    ):
        return True
    return False


def _extract_eq_context(
    text: str,
    line_index: LineIndex,
    eq_start: int,
    eq_end_incl: int,
    container_start: int,
    container_end: int,
    wrapper_start: int | None = None,
    wrapper_end: int | None = None,
) -> tuple[str, str, int]:
    """Extract (prev_sentence, next_sentence, effective_line_end) for a display equation."""
    math_line_start = line_index.offset_to_line(eq_start)
    math_line_end = line_index.offset_to_line(eq_end_incl)

    # Preceding context: look back within container until blank line or structural marker
    prev_lines: list[str] = []
    cur_line = math_line_start - 1
    min_line = line_index.offset_to_line(container_start)
    while cur_line >= min_line and len(prev_lines) < 6:
        ls = line_index.line_to_start_offset(cur_line)
        le = line_index.line_to_end_offset(cur_line)
        raw_ln = text[max(ls, container_start) : min(le, eq_start)]
        s = raw_ln.strip()
        if not s:
            break
        if s.startswith(("#paragraph_tab", "#paragraph-tab")):
            break
        if s in ("$", "]", ")[") or _is_structural_line_start(s):
            if not prev_lines and s.startswith(
                ("#block", "#local-scope-annotations", "#mannot-scope", "#let", "#set", "#v(")
            ):
                cur_line -= 1
                continue
            break
        prev_lines.append(s)
        cur_line -= 1

    # If nested inside a visual/block wrapper with no preceding prose inside it,
    # peek immediately before wrapper_start.
    if not prev_lines and wrapper_start is not None:
        peek_line = line_index.offset_to_line(wrapper_start) - 1
        while peek_line >= 1 and len(prev_lines) < 4:
            ls = line_index.line_to_start_offset(peek_line)
            le = line_index.line_to_end_offset(peek_line)
            s = text[ls:le].strip()
            if not s or _is_structural_line_start(s):
                break
            prev_lines.append(s)
            peek_line -= 1

    prev_lines.reverse()
    prev_sentence = _take_last_sentences(" ".join(prev_lines), max_sentences=2)

    # Following context: check immediately after closing '$' (and optional wrapper end)
    after_pos = eq_end_incl + 1
    _, after_tag_pos = _match_trailing_tag(text, after_pos, container_end)
    next_lines: list[str] = []
    effective_line_end = math_line_end

    # First check same container immediately after math_line_end
    max_line = line_index.offset_to_line(max(container_end - 1, eq_end_incl))
    scan_line = math_line_end + 1
    while scan_line <= max_line and len(next_lines) < 4:
        ls = line_index.line_to_start_offset(scan_line)
        le = line_index.line_to_end_offset(scan_line)
        raw_ln = text[max(ls, after_tag_pos) : min(le, container_end)]
        s = raw_ln.strip()
        if not s or _is_structural_line_start(s):
            break
        next_lines.append(s)
        effective_line_end = scan_line
        if len(_SENTENCE_SPLIT_RE.split(s)) >= 2 or s.endswith((".", "!", "?")):
            break
        scan_line += 1

    # If the display math sat inside a #block/#local-scope-annotations/#mannot-scope wrapper
    # and no prose followed inside the wrapper, peek immediately after the wrapper for metadata
    # (without stretching line_end across closing wrapper brackets).
    if not next_lines and wrapper_end is not None:
        w_line = line_index.offset_to_line(max(wrapper_end - 1, eq_end_incl))
        peek_line = w_line + 1
        while peek_line <= line_index.num_lines and len(next_lines) < 3:
            ls = line_index.line_to_start_offset(peek_line)
            le = line_index.line_to_end_offset(peek_line)
            s = text[ls:le].strip()
            if not s or _is_structural_line_start(s):
                break
            next_lines.append(s)
            if s.endswith((".", "!", "?")):
                break
            peek_line += 1

    next_sentence = _take_first_sentences(" ".join(next_lines), max_sentences=2)
    return prev_sentence, next_sentence, effective_line_end


def _strip_display_math_from_snippet(snippet: str) -> str:
    """Remove display math blocks and comments from a text slice to measure pure prose."""
    out: list[str] = []
    i = 0
    n = len(snippet)
    while i < n:
        if snippet[i : i + 2] == "//":
            i = skip_line_comment(snippet, i)
            continue
        if snippet[i : i + 2] == "/*":
            i = skip_block_comment(snippet, i)
            continue
        if snippet[i] == "$":
            close_m = find_matching_math(snippet, i)
            if _is_display_math(snippet, i, close_m):
                out.append(" ")
                i = close_m + 1
                continue
            out.append(snippet[i : close_m + 1])
            i = close_m + 1
            continue
        out.append(snippet[i])
        i += 1
    return "".join(out)


def _strip_inline_math_and_macros(text: str) -> str:
    """Strip math, raw code, and macro code heads to count actual prose words."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i : i + 2] == "//":
            i = skip_line_comment(text, i)
            continue
        if text[i : i + 2] == "/*":
            i = skip_block_comment(text, i)
            continue
        if text[i] == "`":
            i = skip_raw_text(text, i)
            out.append(" ")
            continue
        if text[i] == "$":
            close_m = find_matching_math(text, i)
            out.append(" ")
            i = close_m + 1
            continue
        if text[i] == "#":
            next_i = _skip_code_head_in_content(text, i, n)
            out.append(" ")
            i = max(next_i, i + 1)
            continue
        out.append(text[i])
        i += 1
    cleaned = "".join(out)
    cleaned = re.sub(r"<[A-Za-z][A-Za-z0-9_:-]*>", " ", cleaned)
    cleaned = re.sub(r"@[A-Za-z][A-Za-z0-9_:-]*", " ", cleaned)
    return cleaned


def _count_prose_words(text: str) -> int:
    prose = _strip_inline_math_and_macros(text)
    return len(_WORD_RE.findall(prose))


class _TypstExtractor:
    """Walks Typst content regions to collect S, B, E, P, V structural blocks."""

    def __init__(self, text: str, *, include_offsets: bool = False) -> None:
        self.text = text
        self.include_offsets = include_offsets
        self.n = len(text)
        self.li = LineIndex(text)
        self.headings: list[tuple[int, int, int, str]] = []  # (level, start, line, title)
        self.raw_b: list[_RawBlock] = []
        self.raw_e: list[_RawBlock] = []
        self.raw_p: list[_RawBlock] = []
        self.raw_v: list[_RawBlock] = []

    def run(self) -> list[BlockSpan]:
        self._walk_content(
            0,
            self.n,
            in_proof=False,
            in_theorem=False,
            in_visual=False,
            in_mannot=False,
            in_footnote=False,
            collect_headings=True,
            collect_paragraphs=True,
            wrapper_start=None,
            wrapper_end=None,
        )
        return self._assemble_blocks()

    def _walk_content(
        self,
        start: int,
        end: int,
        *,
        in_proof: bool,
        in_theorem: bool,
        in_visual: bool,
        in_mannot: bool,
        in_footnote: bool,
        collect_headings: bool,
        collect_paragraphs: bool,
        wrapper_start: int | None,
        wrapper_end: int | None,
    ) -> None:
        text = self.text
        # Track paragraph accumulator boundaries inside this content region
        para_start: int | None = None
        para_end: int | None = None
        saw_paragraph_tab = False

        def flush_paragraph(*, reset_tab: bool = False) -> None:
            nonlocal para_start, para_end, saw_paragraph_tab
            if not collect_paragraphs or para_start is None or para_end is None:
                para_start = None
                para_end = None
                if reset_tab:
                    saw_paragraph_tab = False
                return
            self._emit_paragraph_if_valid(
                para_start,
                para_end,
                in_proof=in_proof,
                in_statement=in_theorem,
                after_paragraph_tab=saw_paragraph_tab,
            )
            para_start = None
            para_end = None
            saw_paragraph_tab = False

        i = start
        while i < end:
            # Skip comments
            if text[i : i + 2] == "//":
                i = skip_line_comment(text, i)
                continue
            if text[i : i + 2] == "/*":
                i = skip_block_comment(text, i)
                continue

            at_line_start = i == start or text[i - 1] == "\n"

            # Blank line check (outside math): ends current paragraph
            if at_line_start and collect_paragraphs:
                line_end = text.find("\n", i, end)
                if line_end == -1:
                    line_end = end
                line_str = text[i:line_end]
                if not line_str.strip():
                    flush_paragraph()
                    i = line_end + 1 if line_end < end else end
                    continue

                # Heading check (== or ===)
                if collect_headings:
                    hm = _HEADING_RE.match(line_str)
                    if hm:
                        flush_paragraph()
                        level = len(hm.group(1))
                        title = re.sub(r"\s*<[A-Za-z][A-Za-z0-9_:-]*>\s*$", "", hm.group(2)).strip()
                        self.headings.append(
                            (level, i, self.li.offset_to_line(i), title)
                        )
                        i = line_end + 1 if line_end < end else end
                        continue

                # Boilerplate directives (#import, #let, #set, #show, #v, #parbreak)
                if _BOILERPLATE_LINE_RE.match(line_str):
                    stripped = line_str.lstrip()
                    if stripped.startswith(("#import", "#include", "#set", "#show", "#let", "#parbreak", "#pagebreak", "#colbreak", "#v(", "#h(")):
                        flush_paragraph()
                        # Handle multi-line #let / #set blocks properly if they contain { or ( or [
                        if stripped.startswith(("#let", "#set", "#show", "#import")):
                            i = self._skip_directive(i, end)
                        else:
                            i = line_end + 1 if line_end < end else end
                        continue

            ch = text[i]

            # Escape sequence
            if ch == "\\":
                if para_start is None and collect_paragraphs:
                    para_start = i
                i += 2 if (i + 1 < end and text[i + 1] != "\n") else 1
                para_end = i
                continue

            # Raw backtick text
            if ch == "`":
                if para_start is None and collect_paragraphs:
                    para_start = i
                i = min(skip_raw_text(text, i), end)
                if collect_paragraphs:
                    para_end = i
                continue

            # Math block
            if ch == "$":
                close_m = find_matching_math(text, i, end=end)
                is_disp = _is_display_math(text, i, close_m)
                if is_disp and not in_footnote:
                    tag, tag_end = _match_trailing_tag(text, close_m + 1, end)
                    eq_text = text[i:tag_end]
                    math_ls = self.li.offset_to_line(i)
                    math_le = self.li.offset_to_line(close_m)
                    prev_s, next_s, eff_le = _extract_eq_context(
                        text,
                        self.li,
                        i,
                        close_m,
                        start,
                        end,
                        wrapper_start=wrapper_start,
                        wrapper_end=wrapper_end,
                    )
                    has_mannot = in_mannot or any(m in eq_text for m in MANNOT_MARKERS)
                    self.raw_e.append(
                        _RawBlock(
                            kind="E",
                            start=i,
                            end=tag_end,
                            line_start=math_ls,
                            line_end=eff_le,
                            text=eq_text,
                            metadata={
                                "prev_sentence": prev_s,
                                "next_sentence": next_s,
                                "has_mannot": has_mannot,
                                "math_line_start": math_ls,
                                "math_line_end": math_le,
                                "tag": tag,
                                "in_proof": in_proof,
                                "in_visual": in_visual,
                            },
                        )
                    )
                    if collect_paragraphs and para_start is not None:
                        para_end = tag_end
                    i = tag_end
                    continue
                else:
                    if collect_paragraphs and para_start is None:
                        para_start = i
                    i = close_m + 1
                    if collect_paragraphs:
                        para_end = i
                    continue

            # Macro / Code expression starting with '#'
            if ch == "#":
                # Check paragraph_tab / paragraph-tab
                pm = re.match(r"#(?:paragraph_tab|paragraph-tab)\b", text[i:end])
                if pm:
                    flush_paragraph()
                    saw_paragraph_tab = True
                    i += pm.end()
                    continue

                # Check macro call
                call = parse_macro_call(text, i, end)
                if call is not None:
                    # 1. Transparent wrappers: #local-tag-scope(s => [...]) and #block(...)[...]
                    if call.name in TRANSPARENT_WRAPPERS:
                        body: tuple[int, int] | None = None
                        if call.name == "local-tag-scope" and call.paren_args is not None:
                            body = _extract_lambda_body_from_parens(
                                text, call.paren_args[0], call.paren_args[1]
                            )
                        elif call.content_body is not None:
                            body = call.content_body
                        if body is not None:
                            flush_paragraph()
                            w_start = (
                                wrapper_start
                                if (in_visual and wrapper_start is not None)
                                else (call.start if call.name == "block" else None)
                            )
                            w_end = (
                                wrapper_end
                                if (in_visual and wrapper_end is not None)
                                else ((call.tag_end or call.end) if call.name == "block" else None)
                            )
                            self._walk_content(
                                body[0] + 1,
                                body[1],
                                in_proof=in_proof,
                                in_theorem=in_theorem,
                                in_visual=in_visual,
                                in_mannot=in_mannot,
                                in_footnote=in_footnote,
                                collect_headings=collect_headings,
                                collect_paragraphs=collect_paragraphs,
                                wrapper_start=w_start,
                                wrapper_end=w_end,
                            )
                            i = call.tag_end or call.end
                            continue

                    # 2. Visual blocks: #mannot-scope, #local-scope-annotations, #flowbox, #figure
                    if call.name in VISUAL_MACROS:
                        flush_paragraph()
                        v_end = call.tag_end or call.end
                        v_text = text[call.start : v_end]
                        inner_body: tuple[int, int] | None = None
                        if call.name in ("mannot-scope", "local-scope-annotations") and call.paren_args:
                            inner_body = _extract_lambda_body_from_parens(
                                text, call.paren_args[0], call.paren_args[1]
                            )
                        elif call.name == "flowbox" and call.content_body:
                            inner_body = call.content_body

                        # If #local-scope-annotations wraps a whole section/document
                        # (contains === headings or theorem/mannot-scope blocks), treat it
                        # as a transparent tag scope like #local-tag-scope.
                        if (
                            call.name == "local-scope-annotations"
                            and inner_body is not None
                            and re.search(
                                r"(?m)^===\s+|#(?:definition|proposition|lemma|theorem|mannot-scope)\b",
                                text[inner_body[0] + 1 : inner_body[1]],
                            )
                        ):
                            self._walk_content(
                                inner_body[0] + 1,
                                inner_body[1],
                                in_proof=in_proof,
                                in_theorem=in_theorem,
                                in_visual=in_visual,
                                in_mannot=in_mannot,
                                in_footnote=in_footnote,
                                collect_headings=collect_headings,
                                collect_paragraphs=collect_paragraphs,
                                wrapper_start=None,
                                wrapper_end=None,
                            )
                            i = v_end
                            continue

                        caption: str | None = None
                        v_name: str | None = None
                        if call.paren_args is not None:
                            if call.name == "figure":
                                caption = _extract_named_arg(
                                    text, call.paren_args[0], call.paren_args[1], "caption"
                                )
                            else:
                                v_name = _extract_named_arg(
                                    text, call.paren_args[0], call.paren_args[1], "name"
                                )
                        has_annot = any(m in v_text for m in MANNOT_MARKERS)
                        self.raw_v.append(
                            _RawBlock(
                                kind="V",
                                start=call.start,
                                end=v_end,
                                line_start=self.li.offset_to_line(call.start),
                                line_end=self.li.offset_to_line(max(v_end - 1, call.start)),
                                text=v_text,
                                metadata={
                                    "visual_kind": call.name,
                                    "caption": caption,
                                    "has_annot": has_annot,
                                    "tag": call.tag,
                                    "name": v_name,
                                },
                            )
                        )
                        # Recurse inside mannot-scope / local-scope-annotations / flowbox
                        # to extract display equations inside them (not as standalone paragraphs)
                        if inner_body is not None:
                            self._walk_content(
                                inner_body[0] + 1,
                                inner_body[1],
                                in_proof=in_proof,
                                in_theorem=in_theorem,
                                in_visual=True,
                                in_mannot=in_mannot
                                or call.name in ("mannot-scope", "local-scope-annotations"),
                                in_footnote=in_footnote,
                                collect_headings=False,
                                collect_paragraphs=False,
                                wrapper_start=call.start,
                                wrapper_end=v_end,
                            )
                        i = v_end
                        continue

                    # 3. Theorem-like blocks: #definition, #proposition, #lemma, #theorem, #note
                    if call.name in THEOREM_MACROS and call.content_body is not None:
                        flush_paragraph()
                        stmt_end = call.tag_end or call.end
                        stmt_ls = self.li.offset_to_line(call.start)
                        stmt_le = self.li.offset_to_line(max(stmt_end - 1, call.start))
                        title = (
                            _extract_named_arg(
                                text, call.paren_args[0], call.paren_args[1], "title"
                            )
                            if call.paren_args
                            else None
                        )
                        # Check for immediately following #proof[...]
                        after_ws = skip_ws_and_comments(text, stmt_end, end)
                        proof_call: _MacroCall | None = None
                        if after_ws < end and text[after_ws] == "#":
                            cand = parse_macro_call(text, after_ws, end)
                            if (
                                cand is not None
                                and cand.name == "proof"
                                and cand.content_body is not None
                            ):
                                proof_call = cand

                        b_end = (
                            (proof_call.tag_end or proof_call.end)
                            if proof_call is not None
                            else stmt_end
                        )
                        b_meta: dict[str, Any] = {
                            "block_type": call.name,
                            "title": title,
                            "has_proof": proof_call is not None,
                            "statement_line_start": stmt_ls,
                            "statement_line_end": stmt_le,
                            "tag": call.tag,
                        }
                        if proof_call is not None:
                            p_end = proof_call.tag_end or proof_call.end
                            b_meta["proof_line_start"] = self.li.offset_to_line(
                                proof_call.start
                            )
                            b_meta["proof_line_end"] = self.li.offset_to_line(
                                max(p_end - 1, proof_call.start)
                            )

                        self.raw_b.append(
                            _RawBlock(
                                kind="B",
                                start=call.start,
                                end=b_end,
                                line_start=stmt_ls,
                                line_end=self.li.offset_to_line(max(b_end - 1, call.start)),
                                text=text[call.start : b_end],
                                metadata=b_meta,
                            )
                        )
                        # Walk inside statement body to extract display equations, statement prose [P], & visual blocks
                        self._walk_content(
                            call.content_body[0] + 1,
                            call.content_body[1],
                            in_proof=False,
                            in_theorem=True,
                            in_visual=in_visual,
                            in_mannot=in_mannot,
                            in_footnote=in_footnote,
                            collect_headings=False,
                            collect_paragraphs=True,
                            wrapper_start=None,
                            wrapper_end=stmt_end,
                        )
                        # Walk inside paired #proof[...] body to extract [E], [P], [V]
                        if proof_call is not None and proof_call.content_body is not None:
                            self._walk_content(
                                proof_call.content_body[0] + 1,
                                proof_call.content_body[1],
                                in_proof=True,
                                in_theorem=False,
                                in_visual=in_visual,
                                in_mannot=in_mannot,
                                in_footnote=in_footnote,
                                collect_headings=False,
                                collect_paragraphs=True,
                                wrapper_start=None,
                                wrapper_end=b_end,
                            )
                        i = b_end
                        continue

                    # 4. Standalone #proof[...] (not immediately after a theorem-like block)
                    if call.name == "proof" and call.content_body is not None:
                        flush_paragraph()
                        p_end = call.tag_end or call.end
                        p_ls = self.li.offset_to_line(call.start)
                        p_le = self.li.offset_to_line(max(p_end - 1, call.start))
                        self.raw_b.append(
                            _RawBlock(
                                kind="B",
                                start=call.start,
                                end=p_end,
                                line_start=p_ls,
                                line_end=p_le,
                                text=text[call.start : p_end],
                                metadata={
                                    "block_type": "proof",
                                    "title": None,
                                    "has_proof": True,
                                    "proof_line_start": p_ls,
                                    "proof_line_end": p_le,
                                    "tag": call.tag,
                                },
                            )
                        )
                        self._walk_content(
                            call.content_body[0] + 1,
                            call.content_body[1],
                            in_proof=True,
                            in_theorem=False,
                            in_visual=in_visual,
                            in_mannot=in_mannot,
                            in_footnote=in_footnote,
                            collect_headings=False,
                            collect_paragraphs=True,
                            wrapper_start=None,
                            wrapper_end=p_end,
                        )
                        i = p_end
                        continue

                    # 5. Footnotes: keep inside paragraph text, but do NOT extract nested equations
                    if call.name == "footnote" and call.content_body is not None:
                        if collect_paragraphs and para_start is None:
                            para_start = i
                        i = call.content_body[1] + 1
                        if collect_paragraphs:
                            para_end = i
                        continue

                    # 6. Inline/callout macros (#highlighted[...], #highlight[...], #emphasis[...], #link(...)[...], etc.)
                    if collect_paragraphs and para_start is None:
                        para_start = i
                    i = call.end
                    if collect_paragraphs:
                        para_end = i
                    continue

                # Non-ident '#' expression like #(s.ref)("...") or #{...}
                next_i = _skip_code_head_in_content(text, i, end)
                if collect_paragraphs and para_start is None:
                    para_start = i
                i = max(next_i, i + 1)
                if collect_paragraphs:
                    para_end = i
                continue

            # Regular character
            if not ch.isspace() and collect_paragraphs:
                if para_start is None:
                    para_start = i
                para_end = i + 1
            i += 1

        flush_paragraph()

    def _skip_directive(self, start: int, end: int) -> int:
        """Skip a top-level directive line (#import, #let, #set, #show), handling multi-line delimiters."""
        text = self.text
        i = start
        while i < end:
            ch = text[i]
            if ch == "\n":
                return i + 1
            if text[i : i + 2] == "//":
                i = skip_line_comment(text, i)
                continue
            if text[i : i + 2] == "/*":
                i = skip_block_comment(text, i)
                continue
            if ch == '"':
                i = skip_string(text, i)
                continue
            if ch == "(":
                i = find_matching_delim(text, i, "(", ")", mode="code", end=end) + 1
                continue
            if ch == "{":
                i = find_matching_delim(text, i, "{", "}", mode="code", end=end) + 1
                continue
            if ch == "[":
                i = find_matching_delim(text, i, "[", "]", mode="content", end=end) + 1
                continue
            if ch == "$":
                i = find_matching_math(text, i, end=end) + 1
                continue
            i += 1
        return end

    def _emit_paragraph_if_valid(
        self,
        start: int,
        end: int,
        *,
        in_proof: bool,
        in_statement: bool = False,
        after_paragraph_tab: bool = False,
    ) -> None:
        raw = self.text[start:end]
        # Trim leading/trailing whitespace while preserving exact offsets
        ltrim = len(raw) - len(raw.lstrip())
        rtrim = len(raw) - len(raw.rstrip())
        s_off = start + ltrim
        e_off = end - rtrim
        if s_off >= e_off:
            return
        trimmed = self.text[s_off:e_off]
        # Exclude pure display-math chunks or tag/punctuation residue while keeping
        # any real >=1-word prose transition (e.g. "Consequently,", "Hence we obtain").
        prose_only = _strip_display_math_from_snippet(trimmed)
        word_count = _count_prose_words(prose_only)
        if word_count < 1:
            return
        self.raw_p.append(
            _RawBlock(
                kind="P",
                start=s_off,
                end=e_off,
                line_start=self.li.offset_to_line(s_off),
                line_end=self.li.offset_to_line(max(e_off - 1, s_off)),
                text=trimmed,
                metadata={
                    "in_proof": in_proof,
                    "in_statement": in_statement,
                    "after_paragraph_tab": after_paragraph_tab,
                    "word_count": word_count,
                },
            )
        )

    def _is_direct_equation_attachment(
        self, para_line_end: int, eq_line_start: int
    ) -> bool:
        """Return True iff `eq_line_start` immediately follows `para_line_end` with only
        transparent/annotation wrapper openers (no blank line, heading, or #figure/#flowbox).
        """
        if eq_line_start <= para_line_end + 1:
            return True
        for ln in range(para_line_end + 1, eq_line_start):
            ls = self.li.line_to_start_offset(ln)
            le = self.li.line_to_end_offset(ln)
            s = self.text[ls:le].strip()
            if not s:
                return False
            if s.startswith(
                (
                    "#figure",
                    "#flowbox",
                    "==",
                    "#paragraph_tab",
                    "#paragraph-tab",
                )
            ):
                return False
            if s.startswith(
                (
                    "//",
                    "/*",
                    "*",
                    "*/",
                    "#block",
                    "#local-scope-annotations",
                    "#mannot-scope",
                    "#set",
                    "#show",
                    "#let",
                    "#v(",
                    "{",
                    "[",
                    "(",
                )
            ):
                continue
            return False
        return True

    def _assemble_blocks(self) -> list[BlockSpan]:
        # 1. Build Subsection blocks [S00], [S01]..[Snn]
        s_blocks: list[BlockSpan] = []
        sub_ranges: list[tuple[str, int, int]] = []  # (sid, line_start, line_end)

        sorted_headings = sorted(self.headings, key=lambda h: h[1])
        h2_headings = [h for h in sorted_headings if h[0] == 2]
        h3_headings = [h for h in sorted_headings if h[0] == 3]

        first_h3_line = h3_headings[0][2] if h3_headings else self.li.num_lines + 1
        s00_start_line = h2_headings[0][2] if h2_headings else 1
        s00_title = h2_headings[0][3] if h2_headings else ""

        # Check whether there is meaningful content before first ===
        if s00_start_line < first_h3_line:
            s00_end_line = first_h3_line - 1
            # Trim trailing blank lines from S00
            while s00_end_line > s00_start_line:
                ls = self.li.line_to_start_offset(s00_end_line)
                le = self.li.line_to_end_offset(s00_end_line)
                if self.text[ls:le].strip():
                    break
                s00_end_line -= 1
            s00_start_off = self.li.line_to_start_offset(s00_start_line)
            s00_end_off = self.li.line_to_end_offset(s00_end_line)
            s00_text = self.text[s00_start_off:s00_end_off]
            # Check body after the `== Title` line so a bare title with no intro text
            # before `===` doesn't emit an empty S00 block.
            s00_body = (
                self.text[self.li.line_to_end_offset(s00_start_line) : s00_end_off]
                if h2_headings
                else s00_text
            )
            has_s00_body = bool(s00_body.strip())
            if not h3_headings or has_s00_body:
                s_blocks.append(
                    BlockSpan(
                        block_id="S00",
                        kind="S",
                        subsection_id="S00",
                        line_start=s00_start_line,
                        line_end=s00_end_line,
                        text=s00_text,
                        metadata={"title": s00_title, "heading_level": 2},
                    )
                )
                sub_ranges.append(("S00", s00_start_line, s00_end_line))

        for idx, (_, _, h_line, title) in enumerate(h3_headings, start=1):
            sid = f"S{idx:02d}"
            next_line = (
                h3_headings[idx][2] - 1
                if idx < len(h3_headings)
                else self.li.num_lines
            )
            # Trim trailing blank/closing-scope lines
            end_line = next_line
            while end_line > h_line:
                ls = self.li.line_to_start_offset(end_line)
                le = self.li.line_to_end_offset(end_line)
                if self.text[ls:le].strip():
                    break
                end_line -= 1
            s_off = self.li.line_to_start_offset(h_line)
            e_off = self.li.line_to_end_offset(end_line)
            s_blocks.append(
                BlockSpan(
                    block_id=sid,
                    kind="S",
                    subsection_id=sid,
                    line_start=h_line,
                    line_end=end_line,
                    text=self.text[s_off:e_off],
                    metadata={"title": title, "heading_level": 3},
                )
            )
            sub_ranges.append((sid, h_line, end_line))

        if not s_blocks:
            s_blocks.append(
                BlockSpan(
                    block_id="S00",
                    kind="S",
                    subsection_id="S00",
                    line_start=1,
                    line_end=self.li.num_lines,
                    text=self.text,
                    metadata={"title": "", "heading_level": 2},
                )
            )
            sub_ranges.append(("S00", 1, self.li.num_lines))

        def find_subsection(line_num: int) -> str:
            for sid, ls, le in sub_ranges:
                if ls <= line_num <= le:
                    return sid
            # If before first recorded subsection (e.g. preamble), map to first
            for sid, ls, _ in reversed(sub_ranges):
                if line_num >= ls:
                    return sid
            return sub_ranges[0][0]

        blocks: list[BlockSpan] = list(s_blocks)
        spans: dict[str, _RawBlock] = {}

        def assign_ids(raw_list: list[_RawBlock], prefix: str) -> None:
            sorted_raw = sorted(raw_list, key=lambda b: (b.start, b.end))
            for idx, rb in enumerate(sorted_raw, start=1):
                bid = f"{prefix}{idx:02d}"
                spans[bid] = rb
                sid = find_subsection(rb.line_start)
                blocks.append(
                    BlockSpan(
                        block_id=bid,
                        kind=rb.kind,  # type: ignore[arg-type]
                        subsection_id=sid,
                        line_start=rb.line_start,
                        line_end=rb.line_end,
                        text=rb.text,
                        metadata=({**rb.metadata, "start_offset": rb.start, "end_offset": rb.end}
                                  if self.include_offsets else rb.metadata),
                    )
                )

        assign_ids(self.raw_b, "B")
        assign_ids(self.raw_e, "E")
        assign_ids(self.raw_p, "P")
        assign_ids(self.raw_v, "V")

        def contains(parent: BlockSpan, child: BlockSpan) -> bool:
            outer, inner = spans[parent.block_id], spans[child.block_id]
            return outer.start <= inner.start and inner.end <= outer.end

        # Several macros can start and end on one line. Use the original
        # character spans even when the caller does not request offsets.
        containers = sorted(
            (b for b in blocks if b.kind == "B"),
            key=lambda b: spans[b.block_id].end - spans[b.block_id].start,
        )
        owner = {
            child.block_id: next((b.block_id for b in containers if contains(b, child)), None)
            for child in blocks if child.kind in ("P", "E")
        }

        # Initialize default structural linkage & transition metadata on all [P] blocks.
        for blk in blocks:
            if blk.kind == "P":
                blk.metadata.setdefault("equation_ids", [])
                blk.metadata.setdefault("after_theorem_or_proof", False)

        # Link statement-internal [P] and [E] spans to their enclosing theorem/definition [B] block
        # while keeping in_proof=False so reader-check still isolates #proof[...] paragraphs.
        stmt_b_blocks = sorted(
            (
                b
                for b in blocks
                if b.kind == "B" and b.metadata.get("block_type") != "proof"
            ),
            key=lambda b: -(
                int(b.metadata.get("statement_line_end", b.line_end))
                - int(b.metadata.get("statement_line_start", b.line_start))
            ),
        )
        stmt_p_blocks = [
            b
            for b in blocks
            if b.kind == "P"
            and b.metadata.get("in_statement") is True
            and not b.metadata.get("in_proof")
        ]
        stmt_e_blocks = [
            b
            for b in blocks
            if b.kind == "E" and not b.metadata.get("in_proof")
        ]
        for b in stmt_b_blocks:
            owned_stmt_p = sorted(
                (p for p in stmt_p_blocks if owner[p.block_id] == b.block_id),
                key=lambda p: spans[p.block_id].start,
            )
            b.metadata["statement_paragraph_ids"] = [p.block_id for p in owned_stmt_p]
            for p in owned_stmt_p:
                p.metadata["parent_block_id"] = b.block_id
            owned_stmt_e = sorted(
                (e for e in stmt_e_blocks if owner[e.block_id] == b.block_id),
                key=lambda e: spans[e.block_id].start,
            )
            for e in owned_stmt_e:
                e.metadata["parent_block_id"] = b.block_id
                e.metadata["in_statement"] = True
                for p in owned_stmt_p:
                    if contains(p, e):
                        e.metadata["parent_paragraph_id"] = p.block_id
                        if e.block_id not in p.metadata["equation_ids"]:
                            p.metadata["equation_ids"].append(e.block_id)
                        break

        # Link proof-internal [P] and [E] spans to their enclosing [B] proof block
        # so Sequential Reader mode evaluates all proof paragraphs and their equations.
        b_blocks = [b for b in blocks if b.kind == "B" and b.metadata.get("has_proof")]
        p_blocks = [b for b in blocks if b.kind == "P" and b.metadata.get("in_proof")]
        e_blocks = [b for b in blocks if b.kind == "E" and b.metadata.get("in_proof")]

        for b in b_blocks:
            owned_p = sorted(
                (p for p in p_blocks if owner[p.block_id] == b.block_id),
                key=lambda p: spans[p.block_id].start,
            )
            owned_e = sorted(
                (e for e in e_blocks if owner[e.block_id] == b.block_id),
                key=lambda e: spans[e.block_id].start,
            )
            b.metadata["proof_paragraph_ids"] = [p.block_id for p in owned_p]
            total_p = len(owned_p)
            for idx, p in enumerate(owned_p, start=1):
                p.metadata["parent_block_id"] = b.block_id
                p.metadata["proof_paragraph_index"] = idx
                p.metadata["proof_paragraph_count"] = total_p
                p.metadata["equation_ids"] = []
            for e in owned_e:
                e.metadata["parent_block_id"] = b.block_id
                matched_p = None
                for p in owned_p:
                    if contains(p, e):
                        matched_p = p
                        break
                if matched_p is None and owned_p:
                    preceding = [p for p in owned_p if spans[p.block_id].end <= spans[e.block_id].start]
                    matched_p = preceding[-1] if preceding else owned_p[0]
                if matched_p is not None:
                    e.metadata["parent_paragraph_id"] = matched_p.block_id
                    matched_p.metadata["equation_ids"].append(e.block_id)

        # Link non-proof, non-statement display equations [E] to their enclosing or
        # directly attached top-level prose [P] paragraph within the same subsection.
        top_p_by_sub: dict[str, list[BlockSpan]] = {}
        top_e_by_sub: dict[str, list[BlockSpan]] = {}
        b_by_sub: dict[str, list[BlockSpan]] = {}
        for blk in blocks:
            if (
                blk.kind == "P"
                and not blk.metadata.get("in_proof")
                and not blk.metadata.get("in_statement")
            ):
                top_p_by_sub.setdefault(blk.subsection_id, []).append(blk)
            elif (
                blk.kind == "E"
                and not blk.metadata.get("in_proof")
                and not blk.metadata.get("in_statement")
            ):
                top_e_by_sub.setdefault(blk.subsection_id, []).append(blk)
            elif blk.kind == "B":
                b_by_sub.setdefault(blk.subsection_id, []).append(blk)

        for sid, sub_es in top_e_by_sub.items():
            sub_ps = sorted(
                top_p_by_sub.get(sid, []), key=lambda p: (p.line_start, p.line_end)
            )
            if not sub_ps:
                continue
            sub_bs = b_by_sub.get(sid, [])
            for e in sorted(sub_es, key=lambda blk: (blk.line_start, blk.line_end)):
                matched_p = None
                for p in sub_ps:
                    if p.line_start <= e.line_start <= p.line_end:
                        matched_p = p
                        break
                if matched_p is None:
                    preceding = [p for p in sub_ps if p.line_end < e.line_start]
                    if preceding:
                        cand_p = preceding[-1]
                        has_intervening_b = any(
                            cand_p.line_end < b.line_start < e.line_start
                            or cand_p.line_end < b.line_end < e.line_start
                            for b in sub_bs
                        )
                        if not has_intervening_b and self._is_direct_equation_attachment(
                            cand_p.line_end, e.line_start
                        ):
                            matched_p = cand_p
                if matched_p is not None:
                    e.metadata["parent_paragraph_id"] = matched_p.block_id
                    if e.block_id not in matched_p.metadata["equation_ids"]:
                        matched_p.metadata["equation_ids"].append(e.block_id)

        # Track top-level block sequence within each subsection to mark the first
        # top-level prose [P] paragraph immediately after a closed [B] block.
        for s_blk in s_blocks:
            sid = s_blk.subsection_id
            sub_b_all = b_by_sub.get(sid, [])
            top_b = [
                b
                for b in sub_b_all
                if not any(
                    other is not b and contains(other, b)
                    for other in sub_b_all
                )
            ]
            top_p = top_p_by_sub.get(sid, [])
            seq = sorted(
                top_b + top_p,
                key=lambda blk: spans[blk.block_id].start,
            )
            pending_b: BlockSpan | None = None
            for item in seq:
                if item.kind == "B":
                    pending_b = item
                elif item.kind == "P" and pending_b is not None:
                    item.metadata["after_theorem_or_proof"] = True
                    item.metadata["preceding_block_id"] = pending_b.block_id
                    item.metadata["preceding_block_type"] = pending_b.metadata.get(
                        "block_type"
                    )
                    pending_b = None

        # Sort blocks deterministically by (line_start, kind priority, line_end)
        kind_order = {"S": 0, "B": 1, "V": 2, "P": 3, "E": 4, "R": 5}
        blocks.sort(key=lambda b: (b.line_start, kind_order.get(b.kind, 9), b.line_end))
        return blocks


def extract_blocks(text: str, *, include_offsets: bool = False) -> list[BlockSpan]:
    """Extract all structural blocks ([S], [B], [E], [P], [V]) from Typst source."""
    return _TypstExtractor(text, include_offsets=include_offsets).run()


def build_tagged_text(
    text: str,
    blocks: list[BlockSpan],
    references: list[ResolvedReference] | None = None,
    glossary_summary: str = "",
    line_range: tuple[int, int] | None = None,
) -> str:
    """Insert inline [S..]/[B..]/[E..]/[P..]/[V..]/[R..] markers for gemini-decision-2.

    If `line_range` is provided (1-indexed inclusive), only that slice of `text` is
    rendered into the tagged body (used for `section-check`).
    """
    lines = text.splitlines()
    start_line = line_range[0] if line_range is not None else 1
    end_line = line_range[1] if line_range is not None else len(lines)
    start_line = max(1, start_line)
    end_line = min(len(lines), end_line)

    # Group block-start tags by 1-indexed line number
    kind_order = {"S": 0, "B": 1, "V": 2, "P": 3, "E": 4}
    line_prefix_tags: dict[int, list[str]] = {}
    for blk in blocks:
        if blk.line_start < start_line or blk.line_start > end_line:
            continue
        line_prefix_tags.setdefault(blk.line_start, []).append(blk.block_id)

    for ln, tag_ids in line_prefix_tags.items():
        tag_ids.sort(key=lambda bid: (kind_order.get(bid[0], 9), bid))

    # Group references by line number for inline annotation
    refs = references or []
    refs_by_line: dict[int, list[ResolvedReference]] = {}
    for ref in refs:
        if ref.line_start < start_line or ref.line_start > end_line:
            continue
        refs_by_line.setdefault(ref.line_start, []).append(ref)

    out_lines: list[str] = []
    if glossary_summary.strip():
        out_lines.append("=== PRIOR SUBSECTIONS GLOSSARY ===")
        out_lines.append(glossary_summary.strip())
        out_lines.append("")
        out_lines.append("=== TARGET SECTION (TAGGED) ===")

    for ln_no in range(start_line, end_line + 1):
        raw_line = lines[ln_no - 1]
        # Annotate references inline on this line
        if ln_no in refs_by_line:
            annotated_line = raw_line
            # Replace each occurrence once in order of appearance
            search_from = 0
            for ref in refs_by_line[ln_no]:
                idx = annotated_line.find(ref.ref_syntax, search_from)
                if idx != -1:
                    marker = f"[{ref.block_id}] {ref.ref_syntax}"
                    annotated_line = (
                        annotated_line[:idx]
                        + marker
                        + annotated_line[idx + len(ref.ref_syntax) :]
                    )
                    search_from = idx + len(marker)
            raw_line = annotated_line

        prefix_ids = line_prefix_tags.get(ln_no)
        if prefix_ids:
            markers = " ".join(f"[{bid}]" for bid in prefix_ids)
            out_lines.append(f"{markers} {raw_line}")
        else:
            out_lines.append(raw_line)

    if refs:
        out_lines.append("")
        out_lines.append("=== RESOLVED REFERENCE TARGETS ===")
        for ref in refs:
            excerpt = (
                ref.target_excerpt.strip()
                if ref.target_excerpt
                else "(unresolved target)"
            )
            excerpt_one = re.sub(r"\s+", " ", excerpt)
            out_lines.append(
                f"[Target_{ref.block_id}] ({ref.ref_syntax} -> {ref.target_key}): {excerpt_one}"
            )

    return "\n".join(out_lines)


def extract_glossary_summary(prior_text: str, *, multilingual: bool = False) -> str:
    """Summarize defined terms, named results, and symbol definitions from prior subsections."""
    if not prior_text.strip():
        return ""

    prior_blocks = extract_blocks(prior_text)
    term_pattern = (r"[^\W\d_][\w ,/’'()-]{0,48}" if multilingual else r"[A-Za-z][A-Za-z0-9 ,/'()-]{1,48}")
    named_blocks: list[str] = []
    defined_terms: list[str] = []
    symbol_defs: list[str] = []
    seen_terms: set[str] = set()
    seen_syms: set[str] = set()

    for blk in prior_blocks:
        if blk.kind == "B":
            btype = blk.metadata.get("block_type", "block")
            title = blk.metadata.get("title")
            tag = blk.metadata.get("tag")
            if title:
                label_part = f" ({tag})" if tag else ""
                named_blocks.append(f"- {btype}: {title}{label_part}")
            elif multilingual and tag:
                named_blocks.append(f"- {btype}: ({tag})")
            # Bold *term* inside definition bodies
            if btype == "definition":
                for m in re.finditer(rf"\*({term_pattern})\*", blk.text):
                    term = m.group(1).strip()
                    key = term.lower()
                    if key not in seen_terms:
                        seen_terms.add(key)
                        defined_terms.append(term)

    # Bold defined terms introduced in prose ("call ... *term*", "is the *term*", etc.)
    for m in re.finditer(
        rf"\b(?:call|called|termed|named|yields the|is an|is a|the)\s+\*({term_pattern})\*",
        prior_text,
        re.IGNORECASE,
    ):
        term = m.group(1).strip()
        key = term.lower()
        if key not in seen_terms:
            seen_terms.add(key)
            defined_terms.append(term)

    # Symbol definitions using ':=' in math
    for m in re.finditer(r"([A-Za-z\\][A-Za-z0-9_(),'^.\s]{0,36}?)\s*:=\s*([^\n$,;]{1,64})", prior_text):
        lhs = re.sub(r"\s+", " ", m.group(1)).strip()
        rhs = re.sub(r"\s+", " ", m.group(2)).strip().rstrip(".")
        if not lhs or len(lhs) > 40:
            continue
        if lhs not in seen_syms:
            seen_syms.add(lhs)
            symbol_defs.append(f"{lhs} := {rhs}")

    sections: list[str] = []
    if named_blocks:
        sections.append("Named definitions/results:\n" + "\n".join(named_blocks[:20]))
    if defined_terms:
        sections.append("Defined terms: " + ", ".join(defined_terms[:25]))
    if symbol_defs:
        sections.append("Defined symbols:\n" + "\n".join(f"- {s}" for s in symbol_defs[:25]))

    return "\n".join(sections)
