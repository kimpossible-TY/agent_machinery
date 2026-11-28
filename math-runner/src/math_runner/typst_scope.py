"""Pure-Python Typst subsection (`S00`, `S01..S0k`) and enclosing theorem/proof scope resolver."""
from __future__ import annotations

import bisect
from dataclasses import dataclass
from pathlib import Path
import re

THEOREM_MACROS = frozenset({"definition", "proposition", "lemma", "theorem", "note"})
TRANSPARENT_WRAPPERS = frozenset({"local-tag-scope", "block"})
HEADING_RE = re.compile(r"^(={2,3})[ \t]+(.+?)[ \t]*$")
IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")


@dataclass(frozen=True)
class SubsectionSpan:
    subsection_id: str
    title: str
    heading_level: int
    line_start: int
    line_end: int


@dataclass(frozen=True)
class EnclosingBlockSpan:
    block_type: str
    title: str | None
    statement_line_start: int
    statement_line_end: int
    proof_line_start: int | None
    proof_line_end: int | None

    @property
    def line_start(self) -> int:
        return self.statement_line_start

    @property
    def line_end(self) -> int:
        return self.proof_line_end if self.proof_line_end is not None else self.statement_line_end


@dataclass(frozen=True)
class ResolvedScope:
    mode: str  # "lines" | "subsection" | "section"
    subsection_ids: list[str]
    lines: tuple[int, int] | None
    document_stage: bool
    all_subsections: list[SubsectionSpan]

    def to_dict(self) -> dict:
        return {
            "mode": self.mode,
            "subsection_ids": list(self.subsection_ids),
            "lines": [self.lines[0], self.lines[1]] if self.lines is not None else None,
            "document_stage": self.document_stage,
        }


class _LineIndex:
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


def parse_line_range(raw: str | None) -> tuple[int, int] | None:
    """Parse `START:END` (or `START-END` / single `LINE`) into 1-indexed `(start, end)`."""
    if raw is None:
        return None
    cleaned = raw.strip()
    sep = ":" if ":" in cleaned else ("-" if "-" in cleaned else None)
    try:
        if sep is None:
            val = int(cleaned)
            start, end = val, val
        else:
            left, right = cleaned.split(sep, 1)
            start, end = int(left.strip()), int(right.strip())
    except ValueError as exc:
        raise ValueError(
            f"Invalid --lines specification {raw!r}: expected START:END (e.g. 171:184)"
        ) from exc
    if start < 1 or end < start:
        raise ValueError(f"Invalid --lines range {raw!r}: expected 1 <= START <= END")
    return (start, end)


def infer_repo_root(target_file: Path, explicit_repo_root: str | Path | None = None) -> Path:
    """Resolve Typst project root (preferring explicit path, then ancestor with `main.typ`, then `.git`)."""
    if explicit_repo_root is not None:
        root = Path(explicit_repo_root).resolve()
        if not root.is_dir():
            raise ValueError(f"--repo-root is not a directory: {explicit_repo_root}")
        return root

    resolved_target = target_file.resolve()
    search_start = resolved_target.parent if resolved_target.exists() else target_file.parent.resolve()
    for candidate in (search_start, *search_start.parents):
        if (candidate / "main.typ").is_file():
            return candidate
    for candidate in (search_start, *search_start.parents):
        if (candidate / ".git").exists():
            return candidate
    return search_start


def _skip_line_comment(text: str, pos: int) -> int:
    nl = text.find("\n", pos + 2)
    return len(text) if nl == -1 else nl


def _skip_block_comment(text: str, pos: int) -> int:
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


def _skip_string(text: str, pos: int) -> int:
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


def _skip_raw_block(text: str, pos: int) -> int:
    n = len(text)
    ticks = 0
    while pos + ticks < n and text[pos + ticks] == "`":
        ticks += 1
    end_marker = "`" * ticks
    idx = text.find(end_marker, pos + ticks)
    return n if idx == -1 else idx + ticks


def _skip_math(text: str, pos: int, limit: int) -> int:
    i = pos + 1
    while i < limit:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if text[i : i + 2] == "//":
            i = _skip_line_comment(text, i)
            continue
        if text[i : i + 2] == "/*":
            i = _skip_block_comment(text, i)
            continue
        if ch == '"':
            i = _skip_string(text, i)
            continue
        if ch == "$":
            return i
        i += 1
    return limit - 1


def _find_matching_delim(
    text: str,
    open_pos: int,
    open_ch: str,
    close_ch: str,
    *,
    mode: str,
    limit: int,
) -> int:
    depth = 1
    i = open_pos + 1
    while i < limit and depth > 0:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if text[i : i + 2] == "//":
            i = _skip_line_comment(text, i)
            continue
        if text[i : i + 2] == "/*":
            i = _skip_block_comment(text, i)
            continue
        if ch == '"':
            i = _skip_string(text, i)
            continue
        if ch == "`":
            i = _skip_raw_block(text, i)
            continue
        if mode == "content" and ch == "$":
            i = _skip_math(text, i, limit) + 1
            continue
        if mode == "code" and open_ch != "[" and ch == "[":
            i = _find_matching_delim(text, i, "[", "]", mode="content", limit=limit) + 1
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return limit - 1


def _skip_ws_and_comments(text: str, pos: int, limit: int) -> int:
    i = pos
    while i < limit:
        ch = text[i]
        if ch.isspace():
            i += 1
        elif text[i : i + 2] == "//":
            i = _skip_line_comment(text, i)
        elif text[i : i + 2] == "/*":
            i = _skip_block_comment(text, i)
        else:
            break
    return i


def _extract_title_arg(text: str, p_start: int, p_end: int) -> str | None:
    snippet = text[p_start + 1 : p_end]
    m = re.search(r'\btitle\s*:\s*"([^"]*)"', snippet)
    if m:
        return m.group(1).strip()
    m2 = re.search(r"\btitle\s*:\s*\[([^\]]*)\]", snippet)
    if m2:
        return m2.group(1).strip()
    return None


def _parse_macro(text: str, hash_pos: int, limit: int):
    """Parse `#name(args)[body]` or `#name[body]` starting at `hash_pos`."""
    m = IDENT_RE.match(text, hash_pos + 1, limit)
    if not m:
        return None
    name = m.group(0)
    pos = m.end()
    paren_span: tuple[int, int] | None = None
    content_span: tuple[int, int] | None = None
    if pos < limit and text[pos] == "(":
        close_p = _find_matching_delim(text, pos, "(", ")", mode="code", limit=limit)
        paren_span = (pos, close_p)
        pos = close_p + 1
    ws_pos = pos
    while ws_pos < limit and text[ws_pos] in (" ", "\t"):
        ws_pos += 1
    if ws_pos < limit and text[ws_pos] == "[":
        close_b = _find_matching_delim(text, ws_pos, "[", "]", mode="content", limit=limit)
        content_span = (ws_pos, close_b)
        pos = close_b + 1
    return name, paren_span, content_span, pos


def _extract_lambda_bracket_body(text: str, p_start: int, p_end: int) -> tuple[int, int] | None:
    arrow = text.find("=>", p_start + 1, p_end)
    if arrow == -1:
        return None
    i = _skip_ws_and_comments(text, arrow + 2, p_end)
    if i < p_end and text[i] == "[":
        close_b = _find_matching_delim(text, i, "[", "]", mode="content", limit=p_end)
        return (i, close_b)
    return None


def extract_structure(text: str) -> tuple[list[SubsectionSpan], list[EnclosingBlockSpan]]:
    """Extract `S00`/`S01..S0k` subsection spans and theorem/proof blocks matching `math-agent-linter`."""
    li = _LineIndex(text)
    headings: list[tuple[int, int, int, str]] = []  # (level, offset, line, title)
    blocks: list[EnclosingBlockSpan] = []

    def walk(start: int, end: int, *, collect_headings: bool = True) -> None:
        i = start
        at_line_start = start == 0 or text[start - 1] == "\n"
        while i < end:
            if at_line_start and collect_headings:
                ws = i
                while ws < end and text[ws] in (" ", "\t"):
                    ws += 1
                if ws < end and text[ws] == "=":
                    nl = text.find("\n", ws, end)
                    line_end_off = end if nl == -1 else nl
                    raw_line = text[ws:line_end_off]
                    # Strip trailing line comment
                    c_idx = raw_line.find("//")
                    if c_idx != -1:
                        raw_line = raw_line[:c_idx]
                    hm = HEADING_RE.match(raw_line.strip())
                    if hm:
                        lvl = len(hm.group(1))
                        headings.append((lvl, ws, li.offset_to_line(ws), hm.group(2).strip()))
                        i = line_end_off + 1 if nl != -1 else end
                        at_line_start = True
                        continue

            ch = text[i]
            if ch == "\n":
                at_line_start = True
                i += 1
                continue
            if ch not in (" ", "\t"):
                at_line_start = False

            if ch == "\\":
                i += 2
                continue
            if text[i : i + 2] == "//":
                i = _skip_line_comment(text, i)
                continue
            if text[i : i + 2] == "/*":
                i = _skip_block_comment(text, i)
                continue
            if ch == '"':
                i = _skip_string(text, i)
                continue
            if ch == "`":
                i = _skip_raw_block(text, i)
                continue
            if ch == "$":
                i = _skip_math(text, i, end) + 1
                continue
            if ch == "#":
                parsed = _parse_macro(text, i, end)
                if parsed is not None:
                    name, paren_span, content_span, after_pos = parsed
                    if name in TRANSPARENT_WRAPPERS:
                        body = None
                        if name == "local-tag-scope" and paren_span is not None:
                            body = _extract_lambda_bracket_body(text, paren_span[0], paren_span[1])
                        elif content_span is not None:
                            body = content_span
                        if body is not None:
                            walk(body[0] + 1, body[1], collect_headings=collect_headings)
                            i = after_pos
                            continue
                    if name in THEOREM_MACROS and content_span is not None:
                        stmt_ls = li.offset_to_line(i)
                        stmt_le = li.offset_to_line(max(after_pos - 1, i))
                        title = _extract_title_arg(text, paren_span[0], paren_span[1]) if paren_span else None
                        # Check trailing <label> or #(s.tag)("...") on same/next token before #proof
                        scan = _skip_ws_and_comments(text, after_pos, end)
                        if scan < end and text[scan] == "<":
                            gt = text.find(">", scan + 1, min(end, scan + 120))
                            if gt != -1:
                                after_pos = gt + 1
                                stmt_le = li.offset_to_line(gt)
                                scan = _skip_ws_and_comments(text, after_pos, end)
                        proof_ls = None
                        proof_le = None
                        if scan < end and text[scan] == "#":
                            p_macro = _parse_macro(text, scan, end)
                            if p_macro is not None and p_macro[0] == "proof" and p_macro[2] is not None:
                                p_after = p_macro[3]
                                proof_ls = li.offset_to_line(scan)
                                proof_le = li.offset_to_line(max(p_after - 1, scan))
                                after_pos = p_after
                        blocks.append(
                            EnclosingBlockSpan(
                                block_type=name,
                                title=title,
                                statement_line_start=stmt_ls,
                                statement_line_end=stmt_le,
                                proof_line_start=proof_ls,
                                proof_line_end=proof_le,
                            )
                        )
                        i = after_pos
                        continue
                    if name == "proof" and content_span is not None:
                        p_ls = li.offset_to_line(i)
                        p_le = li.offset_to_line(max(after_pos - 1, i))
                        blocks.append(
                            EnclosingBlockSpan(
                                block_type="proof",
                                title=None,
                                statement_line_start=p_ls,
                                statement_line_end=p_le,
                                proof_line_start=p_ls,
                                proof_line_end=p_le,
                            )
                        )
                        i = after_pos
                        continue
                    i = after_pos
                    continue
            if ch == "[":
                close_b = _find_matching_delim(text, i, "[", "]", mode="content", limit=end)
                i = close_b + 1
                continue
            if ch == "(":
                close_p = _find_matching_delim(text, i, "(", ")", mode="code", limit=end)
                i = close_p + 1
                continue
            i += 1

    walk(0, len(text), collect_headings=True)

    sorted_h = sorted(headings, key=lambda h: h[1])
    h2 = [h for h in sorted_h if h[0] == 2]
    h3 = [h for h in sorted_h if h[0] == 3]

    subsections: list[SubsectionSpan] = []
    first_h3_line = h3[0][2] if h3 else li.num_lines + 1
    s00_start_line = h2[0][2] if h2 else 1
    s00_title = h2[0][3] if h2 else ""

    if s00_start_line < first_h3_line:
        s00_end_line = first_h3_line - 1
        while s00_end_line > s00_start_line:
            ls = li.line_to_start_offset(s00_end_line)
            le = li.line_to_end_offset(s00_end_line)
            if text[ls:le].strip():
                break
            s00_end_line -= 1
        s00_end_off = li.line_to_end_offset(s00_end_line)
        s00_body = (
            text[li.line_to_end_offset(s00_start_line) : s00_end_off]
            if h2
            else text[li.line_to_start_offset(s00_start_line) : s00_end_off]
        )
        # Exclude pure import/let/set preamble before == if h2 not present
        meaningful_lines = [
            ln
            for ln in s00_body.splitlines()
            if ln.strip() and not ln.strip().startswith(("#import", "#include", "#set", "#show", "#let", "//"))
        ]
        if not h3 or meaningful_lines:
            subsections.append(
                SubsectionSpan(
                    subsection_id="S00",
                    title=s00_title,
                    heading_level=2,
                    line_start=s00_start_line,
                    line_end=s00_end_line,
                )
            )

    for idx, (_, _, h_line, title) in enumerate(h3, start=1):
        sid = f"S{idx:02d}"
        next_line = h3[idx][2] - 1 if idx < len(h3) else li.num_lines
        end_line = next_line
        while end_line > h_line:
            ls = li.line_to_start_offset(end_line)
            le = li.line_to_end_offset(end_line)
            if text[ls:le].strip():
                break
            end_line -= 1
        subsections.append(
            SubsectionSpan(
                subsection_id=sid,
                title=title,
                heading_level=3,
                line_start=h_line,
                line_end=end_line,
            )
        )

    if not subsections:
        subsections.append(
            SubsectionSpan(
                subsection_id="S00",
                title="",
                heading_level=2,
                line_start=1,
                line_end=max(1, li.num_lines),
            )
        )

    return subsections, blocks


def resolve_scope(
    target_file: Path,
    *,
    lines_arg: str | None = None,
    subsection_id: str | None = None,
    section_flag: bool = False,
    document_flag: bool = False,
    allow_missing_for_authoring: bool = False,
) -> ResolvedScope:
    """Validate and resolve `--lines`, `--subsection`, or `--section` against `target_file`."""
    line_range = parse_line_range(lines_arg)
    if section_flag and (line_range is not None or subsection_id is not None):
        raise ValueError("--section cannot be combined with --lines or --subsection")

    if not target_file.is_file():
        if not allow_missing_for_authoring:
            raise ValueError(f"Target Typst file not found: {target_file}")
        mode = "lines" if line_range else ("subsection" if subsection_id else "section")
        sids = [subsection_id] if subsection_id else (["S01"] if mode != "section" else [])
        return ResolvedScope(
            mode=mode,
            subsection_ids=sids,
            lines=line_range,
            document_stage=(mode == "section" or document_flag),
            all_subsections=[],
        )

    text = target_file.read_text(encoding="utf-8")
    all_subs, _ = extract_structure(text)
    subs_by_id = {s.subsection_id: s for s in all_subs}
    total_lines = max(1, len(text.splitlines()))

    if line_range is not None:
        if line_range[0] > total_lines:
            raise ValueError(
                f"--lines {line_range[0]}:{line_range[1]} starts beyond end of file ({total_lines} lines)"
            )
        if subsection_id is not None:
            if subsection_id not in subs_by_id:
                avail = ", ".join(s.subsection_id for s in all_subs)
                raise ValueError(f"Subsection {subsection_id!r} not found in {target_file}. Available: {avail}")
            resolved_sids = [subsection_id]
        else:
            overlapping = [
                s.subsection_id
                for s in all_subs
                if s.line_start <= line_range[1] and line_range[0] <= s.line_end
            ]
            if overlapping:
                resolved_sids = overlapping
            else:
                after = [s.subsection_id for s in all_subs if s.line_start >= line_range[0]]
                if after:
                    resolved_sids = [after[0]]
                else:
                    h3_subs = [s.subsection_id for s in all_subs if s.subsection_id != "S00"]
                    resolved_sids = [h3_subs[-1] if h3_subs else all_subs[-1].subsection_id]
        return ResolvedScope(
            mode="lines",
            subsection_ids=resolved_sids,
            lines=line_range,
            document_stage=bool(document_flag),
            all_subsections=all_subs,
        )

    if subsection_id is not None:
        if subsection_id not in subs_by_id:
            avail = ", ".join(s.subsection_id for s in all_subs)
            raise ValueError(f"Subsection {subsection_id!r} not found in {target_file}. Available: {avail}")
        return ResolvedScope(
            mode="subsection",
            subsection_ids=[subsection_id],
            lines=None,
            document_stage=bool(document_flag),
            all_subsections=all_subs,
        )

    # Default: --section (sequential S01..S0k, falling back to S00 if no === subsections exist)
    h3_ids = [s.subsection_id for s in all_subs if s.subsection_id != "S00"]
    ordered_ids = h3_ids if h3_ids else [s.subsection_id for s in all_subs]
    return ResolvedScope(
        mode="section",
        subsection_ids=ordered_ids,
        lines=None,
        document_stage=True,
        all_subsections=all_subs,
    )


def build_numbered_excerpt(text: str, start_line: int, end_line: int) -> str:
    lines = text.splitlines()
    lo = max(1, start_line)
    hi = min(len(lines), end_line)
    if lo > hi:
        return ""
    return "\n".join(f"L{ln:04d}: {lines[ln - 1]}" for ln in range(lo, hi + 1))


def extract_enclosing_context_snippet(
    text: str,
    line_start: int,
    line_end: int,
    *,
    subsection_id: str | None = None,
) -> dict:
    """Extract compact, context-isolated surrounding theorem/proof/subsection context for a repair window."""
    subsections, blocks = extract_structure(text)
    lines = text.splitlines()
    total = max(1, len(lines))

    sub_span = None
    if subsection_id:
        sub_span = next((s for s in subsections if s.subsection_id == subsection_id), None)
    if sub_span is None:
        sub_span = next(
            (s for s in subsections if s.line_start <= line_end and line_start <= s.line_end),
            None,
        )

    enclosing_block = next(
        (b for b in blocks if b.line_start <= line_end and line_start <= b.line_end),
        None,
    )

    pad_before = max(1, line_start - 8)
    pad_after = min(total, line_end + 6)
    stmt_excerpt = None
    if enclosing_block is not None and enclosing_block.statement_line_end < pad_before:
        stmt_excerpt = build_numbered_excerpt(
            text,
            enclosing_block.statement_line_start,
            min(enclosing_block.statement_line_end, enclosing_block.statement_line_start + 35),
        )

    return {
        "subsection_id": sub_span.subsection_id if sub_span else subsection_id,
        "subsection_title": sub_span.title if sub_span else None,
        "subsection_range": [sub_span.line_start, sub_span.line_end] if sub_span else None,
        "enclosing_block_type": enclosing_block.block_type if enclosing_block else None,
        "enclosing_block_title": enclosing_block.title if enclosing_block else None,
        "enclosing_statement_excerpt": stmt_excerpt,
        "window_range": [pad_before, pad_after],
        "window_excerpt": build_numbered_excerpt(text, pad_before, pad_after),
    }
