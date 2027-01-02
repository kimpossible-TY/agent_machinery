"""Pure-Python project lexicon loader and 0-API deterministic register checker."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from math_agent_linter.models import BlockSpan, DefectItem


@dataclass(frozen=True)
class AvoidTermRule:
    """A prose phrase or register shorthand to avoid, paired with canonical alternatives."""

    pattern: str
    prefer: tuple[str, ...] = ()
    reason: str = ""
    case_sensitive: bool = False
    word_boundary: bool = True


@dataclass(frozen=True)
class RequireIntroRule:
    """A technical term permitted in prose only after explicit introduction or grounding."""

    term: str
    intro_markers: tuple[str, ...] = ()
    prefer: tuple[str, ...] = ()
    reason: str = ""
    case_sensitive: bool = False


@dataclass(frozen=True)
class PreferredTermEntry:
    """A canonical term entry documented in the project lexicon."""

    canonical: str
    avoid_aliases: tuple[str, ...] = ()
    note: str = ""


@dataclass(frozen=True)
class ProjectLexicon:
    """Parsed project terminology & register rules loaded from `lexicon.yaml`."""

    source_path: str
    avoid_terms: tuple[AvoidTermRule, ...] = ()
    require_introduction: tuple[RequireIntroRule, ...] = ()
    preferred_terms: tuple[PreferredTermEntry, ...] = ()
    domain_notes: tuple[str, ...] = ()


def _strip_yaml_comment(line: str) -> str:
    """Strip `#` comments outside single/double quotes."""
    in_single = False
    in_double = False
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if in_double:
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                in_double = False
        elif in_single:
            if ch == "'" and i + 1 < n and line[i + 1] == "'":
                i += 2
                continue
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == "#" and (i == 0 or line[i - 1].isspace()):
                return line[:i]
        i += 1
    return line


def _split_key_value(text: str, lineno: int) -> tuple[str, str]:
    """Split `key: value` outside quotes; raises ValueError if no unquoted `:` separator."""
    in_single = False
    in_double = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_double:
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                in_double = False
        elif in_single:
            if ch == "'" and i + 1 < n and text[i + 1] == "'":
                i += 2
                continue
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == ":" and (i + 1 == n or text[i + 1].isspace()):
                key = _parse_scalar(text[:i].strip(), lineno)
                if not isinstance(key, str) or not key:
                    raise ValueError(f"Invalid YAML mapping key at line {lineno}")
                val = text[i + 1 :].strip()
                return key, val
        i += 1
    raise ValueError(f"Invalid YAML mapping entry (expected 'key: value') at line {lineno}")


def _has_mapping_colon(text: str) -> bool:
    in_single = False
    in_double = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_double:
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                in_double = False
        elif in_single:
            if ch == "'" and i + 1 < n and text[i + 1] == "'":
                i += 2
                continue
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == ":" and (i + 1 == n or text[i + 1].isspace()):
                return True
        i += 1
    return False


def _parse_inline_list(raw: str, lineno: int) -> list[Any]:
    inner = raw[1:-1].strip()
    if not inner:
        return []
    items: list[Any] = []
    cur: list[str] = []
    in_single = False
    in_double = False
    bracket_depth = 0
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if in_double:
            cur.append(ch)
            if ch == "\\" and i + 1 < n:
                cur.append(inner[i + 1])
                i += 2
                continue
            if ch == '"':
                in_double = False
        elif in_single:
            cur.append(ch)
            if ch == "'" and i + 1 < n and inner[i + 1] == "'":
                cur.append("'")
                i += 2
                continue
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
                cur.append(ch)
            elif ch == "'":
                in_single = True
                cur.append(ch)
            elif ch == "[":
                bracket_depth += 1
                cur.append(ch)
            elif ch == "]":
                bracket_depth = max(0, bracket_depth - 1)
                cur.append(ch)
            elif ch == "," and bracket_depth == 0:
                tok = "".join(cur).strip()
                if not tok:
                    raise ValueError(f"Empty item in inline YAML list at line {lineno}")
                items.append(_parse_scalar(tok, lineno))
                cur = []
                i += 1
                continue
            else:
                cur.append(ch)
        i += 1
    if in_single or in_double or bracket_depth != 0:
        raise ValueError(f"Unterminated inline YAML list at line {lineno}")
    tail = "".join(cur).strip()
    if tail:
        items.append(_parse_scalar(tail, lineno))
    return items


def _parse_scalar(raw: str, lineno: int) -> Any:
    s = raw.strip()
    if not s:
        return ""
    if s.startswith("[") and s.endswith("]"):
        return _parse_inline_list(s, lineno)
    if s.startswith("[") or s.startswith("{"):
        try:
            return json.loads(s)
        except ValueError as exc:
            raise ValueError(f"Invalid inline YAML/JSON value at line {lineno}: {s!r}") from exc
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            return json.loads(s)
        except ValueError:
            return s[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1].replace("''", "'")
    if s[0] in ('"', "'"):
        raise ValueError(f"Unterminated quoted string at line {lineno}: {s!r}")
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "~"):
        return None
    return s


def parse_simple_yaml(text: str) -> dict[str, Any]:
    """Parse a clean YAML 1.2 / JSON subset into a Python dict using stdlib only."""
    stripped = text.lstrip()
    if not stripped:
        return {}
    if stripped.startswith("{"):
        try:
            obj = json.loads(text)
        except ValueError as exc:
            raise ValueError(f"Invalid JSON lexicon: {exc}") from exc
        if not isinstance(obj, dict):
            raise ValueError("Lexicon root must be a YAML/JSON mapping")
        return obj

    tokens: list[tuple[int, int, str]] = []
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        if "\t" in raw_line[: len(raw_line) - len(raw_line.lstrip(" \t"))]:
            raise ValueError(f"Tabs are not permitted in YAML indentation at line {lineno}")
        cleaned = _strip_yaml_comment(raw_line).rstrip()
        if not cleaned.strip():
            continue
        if cleaned.strip() in ("---", "..."):
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        tokens.append((lineno, indent, cleaned.strip()))

    if not tokens:
        return {}

    def _parse_block(idx: int, expected_indent: int) -> tuple[Any, int]:
        lineno, indent, content = tokens[idx]
        if content.startswith("- ") or content == "-":
            return _parse_list(idx, indent)
        return _parse_dict(idx, indent)

    def _parse_dict(idx: int, dict_indent: int) -> tuple[dict[str, Any], int]:
        out: dict[str, Any] = {}
        n = len(tokens)
        while idx < n:
            lineno, indent, content = tokens[idx]
            if indent < dict_indent:
                break
            if indent > dict_indent:
                raise ValueError(f"Unexpected YAML indentation at line {lineno}")
            if content.startswith("- ") or content == "-":
                break
            key, val_raw = _split_key_value(content, lineno)
            idx += 1
            if val_raw:
                out[key] = _parse_scalar(val_raw, lineno)
            else:
                if idx < n and (
                    tokens[idx][1] > dict_indent
                    or (tokens[idx][1] == dict_indent and (tokens[idx][2].startswith("- ") or tokens[idx][2] == "-"))
                ):
                    child, idx = _parse_block(idx, tokens[idx][1])
                    out[key] = child
                else:
                    out[key] = None
        return out, idx

    def _parse_list(idx: int, list_indent: int) -> tuple[list[Any], int]:
        out: list[Any] = []
        n = len(tokens)
        while idx < n:
            lineno, indent, content = tokens[idx]
            if indent < list_indent:
                break
            if indent > list_indent:
                raise ValueError(f"Unexpected YAML list indentation at line {lineno}")
            if not (content.startswith("- ") or content == "-"):
                break
            after_dash = content[2:].strip() if content.startswith("- ") else ""
            idx += 1
            if not after_dash:
                if idx < n and tokens[idx][1] > list_indent:
                    child, idx = _parse_block(idx, tokens[idx][1])
                    out.append(child)
                else:
                    out.append(None)
                continue
            if _has_mapping_colon(after_dash):
                item_dict: dict[str, Any] = {}
                k, v_raw = _split_key_value(after_dash, lineno)
                # Key starts 2 columns after '-' (at list_indent + 2)
                if v_raw:
                    item_dict[k] = _parse_scalar(v_raw, lineno)
                else:
                    if idx < n and tokens[idx][1] > list_indent + 2:
                        child, idx = _parse_block(idx, tokens[idx][1])
                        item_dict[k] = child
                    else:
                        item_dict[k] = None
                if idx < n and tokens[idx][1] > list_indent:
                    extra_indent = tokens[idx][1]
                    extra_dict, idx = _parse_dict(idx, extra_indent)
                    item_dict.update(extra_dict)
                out.append(item_dict)
            else:
                out.append(_parse_scalar(after_dash, lineno))
        return out, idx

    root_val, next_idx = _parse_block(0, tokens[0][1])
    if next_idx != len(tokens):
        bad_line = tokens[next_idx][0]
        raise ValueError(f"Trailing unparsed YAML content at line {bad_line}")
    if not isinstance(root_val, dict):
        raise ValueError("Lexicon root must be a YAML mapping")
    return root_val


def _as_str_tuple(val: Any) -> tuple[str, ...]:
    if val is None:
        return ()
    if isinstance(val, str):
        s = val.strip()
        return (s,) if s else ()
    if isinstance(val, (list, tuple)):
        return tuple(str(x).strip() for x in val if str(x).strip())
    raise ValueError(f"Expected string or list of strings, got {type(val).__name__}")


def load_project_lexicon(path: str | Path) -> ProjectLexicon:
    """Load and validate a `lexicon.yaml` file into a `ProjectLexicon`."""
    p = Path(path)
    raw = parse_simple_yaml(p.read_text(encoding="utf-8"))

    avoid_rules: list[AvoidTermRule] = []
    for entry in raw.get("avoid_terms") or []:
        if isinstance(entry, str):
            if entry.strip():
                avoid_rules.append(AvoidTermRule(pattern=entry.strip()))
        elif isinstance(entry, dict):
            pat = str(entry.get("pattern") or "").strip()
            if not pat:
                raise ValueError(f"avoid_terms entry missing 'pattern' in {p}")
            avoid_rules.append(
                AvoidTermRule(
                    pattern=pat,
                    prefer=_as_str_tuple(entry.get("prefer")),
                    reason=str(entry.get("reason") or "").strip(),
                    case_sensitive=bool(entry.get("case_sensitive", False)),
                    word_boundary=bool(entry.get("word_boundary", True)),
                )
            )
        else:
            raise ValueError(f"Invalid avoid_terms entry in {p}: {entry!r}")

    intro_rules: list[RequireIntroRule] = []
    for entry in raw.get("require_introduction") or []:
        if isinstance(entry, str):
            if entry.strip():
                intro_rules.append(RequireIntroRule(term=entry.strip()))
        elif isinstance(entry, dict):
            term = str(entry.get("term") or entry.get("pattern") or "").strip()
            if not term:
                raise ValueError(f"require_introduction entry missing 'term' in {p}")
            intro_rules.append(
                RequireIntroRule(
                    term=term,
                    intro_markers=_as_str_tuple(entry.get("intro_markers")),
                    prefer=_as_str_tuple(entry.get("prefer")),
                    reason=str(entry.get("reason") or "").strip(),
                    case_sensitive=bool(entry.get("case_sensitive", False)),
                )
            )
        else:
            raise ValueError(f"Invalid require_introduction entry in {p}: {entry!r}")

    pref_entries: list[PreferredTermEntry] = []
    for entry in raw.get("preferred_terms") or []:
        if isinstance(entry, str):
            if entry.strip():
                pref_entries.append(PreferredTermEntry(canonical=entry.strip()))
        elif isinstance(entry, dict):
            canonical = str(entry.get("canonical") or entry.get("term") or "").strip()
            if not canonical:
                raise ValueError(f"preferred_terms entry missing 'canonical' in {p}")
            pref_entries.append(
                PreferredTermEntry(
                    canonical=canonical,
                    avoid_aliases=_as_str_tuple(entry.get("avoid_aliases")),
                    note=str(entry.get("note") or "").strip(),
                )
            )
        else:
            raise ValueError(f"Invalid preferred_terms entry in {p}: {entry!r}")

    notes = _as_str_tuple(raw.get("domain_notes"))

    return ProjectLexicon(
        source_path=str(p),
        avoid_terms=tuple(avoid_rules),
        require_introduction=tuple(intro_rules),
        preferred_terms=tuple(pref_entries),
        domain_notes=notes,
    )


def discover_lexicon_path(
    target_path: str | Path | None = None,
    *,
    repo_root: str | Path | None = None,
    explicit_lexicon: str | Path | None = None,
) -> Path | None:
    """Resolve explicit `--lexicon` or auto-discover `<repo_root>/rules/lexicon.yaml`."""
    if explicit_lexicon is not None:
        p = Path(explicit_lexicon).resolve()
        if not p.is_file():
            raise ValueError(f"Lexicon file not found: {explicit_lexicon}")
        return p

    if repo_root is not None:
        cand = Path(repo_root) / "rules" / "lexicon.yaml"
        if cand.is_file():
            return cand.resolve()

    if target_path is not None and str(target_path) != "<memory>":
        tp = Path(target_path).resolve()
        start = tp if tp.is_dir() else tp.parent
        candidates = [start, *list(start.parents)[:3]]
        # Prefer a parent directory that also looks like a book root (`main.typ`).
        for cand_dir in candidates:
            lex = cand_dir / "rules" / "lexicon.yaml"
            if lex.is_file() and (cand_dir / "main.typ").is_file():
                return lex.resolve()
        for cand_dir in candidates:
            lex = cand_dir / "rules" / "lexicon.yaml"
            if lex.is_file():
                return lex.resolve()

    return None


def _blank_span(buf: list[str], start: int, end: int) -> None:
    for idx in range(start, min(end, len(buf))):
        if buf[idx] != "\n":
            buf[idx] = " "


def _find_balanced_paren(text: str, open_pos: int) -> int:
    depth = 0
    i = open_pos
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == '"':
            i += 1
            while i < n and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
            i += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return n - 1


def blank_non_prose_spans(text: str, *, keep_references: bool = False) -> str:
    """Replace math `$...$`, comments, raw blocks, imports, labels, and ref-calls with spaces.

    Preserves exact character indices and all newline boundaries so 1-indexed line
    numbers remain identical to `text`. An introduction marker can be a real
    reference, so that pass retains references while still removing comments.
    """
    from math_agent_linter.parser.blocks import skip_block_comment, skip_raw_text

    buf = list(text)
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if text.startswith("//", i) and not (i > 0 and text[i - 1] == ":"):
            nl = text.find("\n", i)
            stop = n if nl == -1 else nl
            _blank_span(buf, i, stop)
            i = stop
            continue
        if text.startswith("/*", i):
            stop = skip_block_comment(text, i)
            _blank_span(buf, i, stop)
            i = stop
            continue
        if ch == "`":
            stop = skip_raw_text(text, i)
            _blank_span(buf, i, stop)
            i = stop
            continue
        if ch == "$":
            j = i + 1
            while j < n:
                cj = text[j]
                if cj == "\\":
                    j += 2
                    continue
                if cj == '"':
                    k = j + 1
                    while k < n and text[k] != '"':
                        k += 2 if text[k] == "\\" else 1
                    j = k + 1
                    continue
                if text.startswith("//", j):
                    nl = text.find("\n", j)
                    j = n if nl == -1 else nl
                    continue
                if text.startswith("/*", j):
                    j = skip_block_comment(text, j)
                    continue
                if cj == "$":
                    j += 1
                    break
                j += 1
            _blank_span(buf, i, j)
            i = j
            continue
        if text.startswith("#import", i) or text.startswith("#include", i):
            if i == 0 or text[i - 1] == "\n" or text[i - 1].isspace():
                nl = text.find("\n", i)
                stop = n if nl == -1 else nl
                _blank_span(buf, i, stop)
                i = stop
                continue
        if (not keep_references and text.startswith("#(s.ref)", i)) or text.startswith("#(s.tag)", i):
            after = i + 8
            while after < n and text[after] in " \t":
                after += 1
            if after < n and text[after] == "(":
                close_p = _find_balanced_paren(text, after)
                _blank_span(buf, i, close_p + 1)
                i = close_p + 1
                continue
        if not keep_references and text.startswith("#project-ref", i):
            after = i + len("#project-ref")
            while after < n and text[after] in " \t":
                after += 1
            if after < n and text[after] == "(":
                close_p = _find_balanced_paren(text, after)
                _blank_span(buf, i, close_p + 1)
                i = close_p + 1
                continue
        i += 1

    prose = "".join(buf)
    if keep_references:
        return prose
    prose = re.sub(r"@[A-Za-z0-9_.:-]+", lambda m: " " * len(m.group(0)), prose)
    prose = re.sub(r"<[A-Za-z0-9_.:-]+>", lambda m: " " * len(m.group(0)), prose)
    return prose


def _compile_phrase_regex(
    phrase: str,
    *,
    case_sensitive: bool,
    word_boundary: bool,
    allow_plural: bool = False,
) -> re.Pattern[str]:
    parts = [re.escape(p) for p in phrase.split()]
    body = r"\s+".join(parts) if parts else re.escape(phrase)
    if allow_plural:
        body = f"{body}s?"
    if word_boundary:
        body = rf"\b{body}\b"
    flags = 0 if case_sensitive else re.IGNORECASE
    return re.compile(body, flags)


def _locate_block_for_line(
    line_no: int,
    blocks: Sequence[BlockSpan] | None,
) -> tuple[str, str, int, int]:
    if not blocks:
        return ("S00", f"L{line_no:04d}", line_no, line_no)
    p_or_b = [
        b
        for b in blocks
        if b.kind in ("P", "B") and b.line_start <= line_no <= b.line_end
    ]
    if p_or_b:
        best = min(
            p_or_b,
            key=lambda b: (
                0 if b.kind == "P" else 1,
                b.line_end - b.line_start,
                b.line_start,
            ),
        )
        return (best.subsection_id, best.block_id, line_no, line_no)
    s_hits = [
        b
        for b in blocks
        if b.kind == "S" and b.line_start <= line_no <= b.line_end
    ]
    if s_hits:
        best_s = min(s_hits, key=lambda b: (b.line_end - b.line_start, b.line_start))
        return (best_s.subsection_id, f"L{line_no:04d}", line_no, line_no)
    return ("S00", f"L{line_no:04d}", line_no, line_no)


def _line_offset_table(text: str) -> list[int]:
    starts = [0]
    pos = 0
    while True:
        idx = text.find("\n", pos)
        if idx == -1:
            break
        starts.append(idx + 1)
        pos = idx + 1
    return starts


def _offset_to_line(starts: list[int], offset: int) -> int:
    lo, hi = 0, len(starts) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if starts[mid] <= offset:
            lo = mid
        else:
            hi = mid - 1
    return lo + 1


def _is_term_introduced(
    rule: RequireIntroRule,
    *,
    line_no: int,
    subsection_id: str,
    intro_lines: list[str],
    blocks: Sequence[BlockSpan] | None,
) -> bool:
    flags = 0 if rule.case_sensitive else re.IGNORECASE
    term_parts = r"\s+".join(re.escape(p) for p in rule.term.split())
    term_pat = rf"{term_parts}s?"

    prior_text = "\n".join(intro_lines[:line_no])
    # 1. Explicit Typst *term* emphasis or block title (`title: [...]` / `title: "..."`) prior to or on `line_no`
    if re.search(rf"\*[^*\n]*\b{term_pat}\b[^*\n]*\*", prior_text, flags):
        return True
    if re.search(rf"title\s*:\s*(?:\[[^\]]*\b{term_pat}\b[^\]]*\]|\"[^\"]*\b{term_pat}\b[^\"]*\")", prior_text, flags):
        return True

    # 2. Local paragraph window or earlier lines in the same subsection containing any intro_marker
    if rule.intro_markers:
        sub_start_line = 1
        if blocks:
            for b in blocks:
                if b.kind == "S" and b.subsection_id == subsection_id:
                    sub_start_line = max(1, b.line_start)
                    break
        win_lo = max(1, min(sub_start_line, line_no - 10))
        win_hi = min(len(intro_lines), line_no + 8)
        window_text = "\n".join(intro_lines[win_lo - 1 : win_hi])
        win_cmp = window_text if rule.case_sensitive else window_text.lower()
        for marker in rule.intro_markers:
            m_cmp = marker if rule.case_sensitive else marker.lower()
            if m_cmp and m_cmp in win_cmp:
                return True
    return False


def check_lexicon_deterministically(
    text: str,
    lexicon: ProjectLexicon,
    *,
    blocks: Sequence[BlockSpan] | None = None,
    subsection_id: str | None = None,
    line_range: tuple[int, int] | None = None,
) -> list[DefectItem]:
    """Run 0-API deterministic lexicon/register checks on Typst prose."""
    prose = blank_non_prose_spans(text)
    intro_lines = (blank_non_prose_spans(text, keep_references=True).splitlines()
                   if lexicon.require_introduction else [])
    starts = _line_offset_table(prose)
    defects: list[DefectItem] = []
    seen_avoid: set[tuple[int, str]] = set()
    occupied_avoid_spans: list[tuple[int, int]] = []
    seen_intro: set[tuple[int, str]] = set()

    ordered_avoid = sorted(
        enumerate(lexicon.avoid_terms),
        key=lambda item: (-len(item[1].pattern), item[0]),
    )
    for _, rule in ordered_avoid:
        regex = _compile_phrase_regex(
            rule.pattern,
            case_sensitive=rule.case_sensitive,
            word_boundary=rule.word_boundary,
            allow_plural=False,
        )
        for m in regex.finditer(prose):
            ln = _offset_to_line(starts, m.start())
            if line_range is not None and not (line_range[0] <= ln <= line_range[1]):
                continue
            sub_id, blk_id, ls, le = _locate_block_for_line(ln, blocks)
            if subsection_id is not None and sub_id != subsection_id:
                continue
            if any(m.start() < end and start < m.end() for start, end in occupied_avoid_spans):
                continue
            key = (ln, rule.pattern.lower())
            if key in seen_avoid:
                continue
            seen_avoid.add(key)
            occupied_avoid_spans.append((m.start(), m.end()))
            matched = re.sub(r"\s+", " ", m.group(0)).strip()
            rx_parts = [f"Avoid unestablished register phrase {matched!r} at line {ln}"]
            if rule.reason:
                rx_parts.append(f"({rule.reason})")
            if rule.prefer:
                alts = ", ".join(repr(p) for p in rule.prefer)
                rx_parts.append(f"; use {alts} instead.")
            else:
                rx_parts.append(".")
            defects.append(
                DefectItem(
                    subsection_id=sub_id,
                    block_id=blk_id,
                    line_start=ls,
                    line_end=le,
                    template_id="L_avoided_register_term",
                    severity="major",
                    defect_probability=1.0,
                    confidence=1.0,
                    prescription=" ".join(rx_parts).replace(" ;", ";").replace(" .", "."),
                )
            )

    for rule in lexicon.require_introduction:
        regex = _compile_phrase_regex(
            rule.term,
            case_sensitive=rule.case_sensitive,
            word_boundary=True,
            allow_plural=True,
        )
        for m in regex.finditer(prose):
            ln = _offset_to_line(starts, m.start())
            if line_range is not None and not (line_range[0] <= ln <= line_range[1]):
                continue
            sub_id, blk_id, ls, le = _locate_block_for_line(ln, blocks)
            if subsection_id is not None and sub_id != subsection_id:
                continue
            if _is_term_introduced(
                rule,
                line_no=ln,
                subsection_id=sub_id,
                intro_lines=intro_lines,
                blocks=blocks,
            ):
                continue
            key = (ln, rule.term.lower())
            if key in seen_intro:
                continue
            seen_intro.add(key)
            matched = re.sub(r"\s+", " ", m.group(0)).strip()
            rx = (
                f"Term {matched!r} at line {ln} is used without explicit introduction "
                "or prior definition in this context"
            )
            if rule.reason:
                rx += f" ({rule.reason})"
            if rule.prefer:
                alts = ", ".join(repr(p) for p in rule.prefer)
                rx += f"; either define it explicitly first or use {alts}."
            else:
                rx += "; define it explicitly on first use or cite its defining reference."
            defects.append(
                DefectItem(
                    subsection_id=sub_id,
                    block_id=blk_id,
                    line_start=ls,
                    line_end=le,
                    template_id="L_unintroduced_term",
                    severity="major",
                    defect_probability=1.0,
                    confidence=1.0,
                    prescription=rx,
                )
            )

    defects.sort(key=lambda d: (d.line_start, d.template_id, d.block_id))
    return defects


_PURPOSE_STACCATO_RE = re.compile(
    r"(?:^|[.!?]\s+)(?:(?:First|Second|Third|Next|Finally|Now|Also|In particular|Moreover|Then),\s+[Tt]o|To)\s+([a-z]{2,})\b"
)
_NON_VERB_AFTER_TO: frozenset[str] = frozenset(
    {
        "the",
        "a",
        "an",
        "this",
        "that",
        "these",
        "those",
        "each",
        "every",
        "any",
        "all",
        "some",
        "no",
        "our",
        "its",
        "their",
        "his",
        "her",
        "my",
        "your",
        "one",
        "two",
        "such",
        "which",
        "whom",
        "date",
    }
)


def check_formulaic_purpose_staccato(
    text: str,
    *,
    blocks: Sequence[BlockSpan] | None = None,
    subsection_id: str | None = None,
    line_range: tuple[int, int] | None = None,
    min_count: int = 3,
) -> list[DefectItem]:
    """Deterministically flag single paragraphs that stack ``min_count`` or more
    sentence-opening ``'To <verb>...'`` purpose clauses (0 LLM API calls).
    """
    if blocks is None:
        from math_agent_linter.parser.blocks import extract_blocks

        blocks = extract_blocks(text)

    defects: list[DefectItem] = []
    for blk in blocks:
        if blk.kind != "P" or bool(blk.metadata.get("in_statement", False)):
            continue
        if subsection_id is not None and blk.subsection_id != subsection_id:
            continue
        if line_range is not None and (
            blk.line_end < line_range[0] or blk.line_start > line_range[1]
        ):
            continue

        prose = re.sub(r"\s+", " ", blank_non_prose_spans(blk.text)).strip()
        if not prose:
            continue
        openings = [
            f"To {m.group(1)}"
            for m in _PURPOSE_STACCATO_RE.finditer(prose)
            if m.group(1) not in _NON_VERB_AFTER_TO
        ]
        if len(openings) < min_count:
            continue

        preview = ", ".join(repr(op) for op in openings[:5])
        if len(openings) > 5:
            preview += f", ... ({len(openings)} total)"
        defects.append(
            DefectItem(
                subsection_id=blk.subsection_id,
                block_id=blk.block_id,
                line_start=blk.line_start,
                line_end=blk.line_end,
                template_id="L_formulaic_purpose_staccato",
                severity="major",
                defect_probability=1.0,
                confidence=1.0,
                prescription=(
                    f"Paragraph [{blk.block_id}] stacks {len(openings)} formulaic "
                    f"'To <verb>' sentence openings ({preview}). Split distinct "
                    "sub-stages into separate `#paragraph_tab` paragraphs and vary "
                    "transitions naturally (`Because ...`, `Substituting ... gives`, "
                    "`Hence ...`) rather than repeating 'To <verb>' every sentence."
                ),
            )
        )
    return defects


def render_lexicon_summary(lexicon: ProjectLexicon) -> str:
    """Format a compact project terminology/register reference block for LLM context."""
    sections: list[str] = []
    if lexicon.preferred_terms:
        lines = ["Preferred canonical terms:"]
        for entry in lexicon.preferred_terms:
            line = f"- {entry.canonical}"
            if entry.avoid_aliases:
                line += f" (avoid aliases: {', '.join(entry.avoid_aliases)})"
            if entry.note:
                line += f" — {entry.note}"
            lines.append(line)
        sections.append("\n".join(lines))

    if lexicon.avoid_terms:
        lines = ["Avoided register phrases (never use in prose):"]
        for rule in lexicon.avoid_terms:
            pref = f" -> prefer: {', '.join(rule.prefer)}" if rule.prefer else ""
            lines.append(f"- {rule.pattern!r}{pref}")
        sections.append("\n".join(lines))

    if lexicon.require_introduction:
        lines = ["Terms requiring explicit introduction/grounding:"]
        for rule in lexicon.require_introduction:
            pref = f" (or use {', '.join(rule.prefer)})" if rule.prefer else ""
            lines.append(f"- {rule.term!r}{pref}")
        sections.append("\n".join(lines))

    if lexicon.domain_notes:
        lines = ["Domain register notes:"]
        for note in lexicon.domain_notes:
            lines.append(f"- {note}")
        sections.append("\n".join(lines))

    return "\n\n".join(sections)


__all__ = [
    "AvoidTermRule",
    "PreferredTermEntry",
    "ProjectLexicon",
    "RequireIntroRule",
    "blank_non_prose_spans",
    "check_formulaic_purpose_staccato",
    "check_lexicon_deterministically",
    "discover_lexicon_path",
    "load_project_lexicon",
    "parse_simple_yaml",
    "render_lexicon_summary",
]
