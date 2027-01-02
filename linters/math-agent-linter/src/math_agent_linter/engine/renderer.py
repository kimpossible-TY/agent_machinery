"""Typst PDF compilation and page-to-PNG rendering pipeline for multimodal document-check."""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Mapping, Sequence
from uuid import uuid4

from math_agent_linter.parser.blocks import (
    skip_block_comment,
    skip_line_comment,
    skip_raw_text,
    skip_string,
)

EXCERPT_SOURCE_EXTENSIONS: frozenset[str] = frozenset(
    {".typ", ".bib", ".ttf", ".otf", ".png", ".jpg", ".jpeg", ".svg",
     ".csv", ".json", ".toml", ".yaml", ".yml", ".xml", ".txt"}
)

EXCERPT_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "build",
        "video",
        "output",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".vscode",
        ".github",
        ".agents",
        ".opencode",
    }
)

_HEADING_LINE_RE = re.compile(r"^\s*(={1,2})\s+(.+?)\s*$")
_INCLUDE_RE = re.compile(r'#include\s+"([^"]+)"')
_TOC_LEADER_RE = re.compile(r"(?:\.\s*){4,}")
_NUMBERED_COLON_PREFIX_RE = re.compile(
    r"^(?:chapter\s+)?([a-z0-9]+(?:\.[a-z0-9]+)*)\s*:\s*(.+)$",
    re.IGNORECASE,
)
_NUMBERED_SPACE_PREFIX_RE = re.compile(
    r"^(?:chapter\s+)?(\d+(?:\.\d+)*)\s+(.+)$",
    re.IGNORECASE,
)


class RenderError(RuntimeError):
    """Raised when Typst compilation or PDF-to-PNG conversion fails."""


class CandidateCompileError(RenderError):
    """Compiler diagnostics accompanied by the candidate's path in the staged project."""

    def __init__(self, message: str, candidate_path: Path):
        super().__init__(message)
        self.candidate_path = candidate_path


def _natural_sort_key(path: Path) -> list[int | str]:
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", path.name)]


def discover_font_paths(
    target_path: str | Path,
    repo_root: str | Path | None = None,
    extra_font_paths: Sequence[str | Path] = (),
) -> list[Path]:
    """Locate Typst font directories near `repo_root` or ancestors of `target_path`."""
    candidates: list[Path] = []
    seen: set[Path] = set()

    def _add_if_dir(path: Path) -> None:
        resolved = path.resolve()
        if resolved.is_dir() and resolved not in seen:
            seen.add(resolved)
            candidates.append(resolved)

    for raw in extra_font_paths:
        _add_if_dir(Path(raw))

    if repo_root is not None:
        _add_if_dir(Path(repo_root) / "fonts")

    target = Path(target_path).resolve()
    start_dir = target.parent if target.is_file() or not target.exists() else target
    for ancestor in (start_dir, *start_dir.parents):
        _add_if_dir(ancestor / "fonts")
        if repo_root is not None and ancestor == Path(repo_root).resolve():
            break

    return candidates


def _logical_path(path: Path) -> Path:
    """Normalize `.` and `..` without dereferencing symlinks at or inside `fork_root`."""
    return Path(os.path.normpath(str(path)))


def _typst_layout_args(target, repo_root, font_paths, sys_inputs, creation_timestamp=None):
    cmd: list[str] = []
    if repo_root is not None:
        cmd.extend(["--root", str(Path(repo_root).resolve())])

    resolved_fonts = discover_font_paths(
        target,
        repo_root=repo_root,
        extra_font_paths=font_paths,
    )
    for fp in resolved_fonts:
        cmd.extend(["--font-path", str(fp)])

    if sys_inputs:
        for key, value in sys_inputs.items():
            cmd.extend(["--input", f"{key}={value}"])

    if creation_timestamp is not None:
        cmd.extend(["--creation-timestamp", str(creation_timestamp)])
    return cmd


def compile_typst_to_pdf(
    target_path: str | Path,
    output_pdf: str | Path,
    *,
    repo_root: str | Path | None = None,
    font_paths: Sequence[str | Path] = (),
    sys_inputs: Mapping[str, str] | None = None,
    typst_bin: str = "typst",
    required_input: Path | None = None,
    creation_timestamp: int | None = None,
    dependencies_out: list[Path] | None = None,
) -> Path:
    """Compile a `.typ` file to a PDF using `typst compile`."""
    raw_target = Path(target_path)
    if repo_root is not None:
        resolved_root = Path(repo_root).resolve()
        logical_target = _logical_path(raw_target.parent.resolve() / raw_target.name)
        try:
            logical_target.relative_to(resolved_root)
            target = logical_target
        except ValueError:
            target = raw_target.resolve()
    else:
        target = raw_target.resolve()
    out_pdf = Path(output_pdf).resolve()
    out_pdf.parent.mkdir(parents=True, exist_ok=True)

    cmd = [typst_bin, "compile",
           *_typst_layout_args(target, repo_root, font_paths, sys_inputs, creation_timestamp)]
    if required_input is not None:
        cmd.extend(["--deps", "-", "--deps-format", "json"])
    cmd.extend([str(target), str(out_pdf)])

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except FileNotFoundError as exc:
        raise RenderError(f"Typst executable not found: {typst_bin!r}") from exc

    if proc.returncode != 0 or not out_pdf.exists():
        stderr = (proc.stderr or proc.stdout or "").strip()
        message = f"typst compile failed (exit {proc.returncode}) for {target}: {stderr}"
        if required_input is not None:
            raise CandidateCompileError(message, required_input)
        raise RenderError(message)

    if required_input is not None:
        try:
            dependencies = json.loads(proc.stdout)["inputs"]
        except (ValueError, TypeError, KeyError) as exc:
            raise RenderError("Typst did not return its input dependency list.") from exc
        resolved_deps = [Path(dep).resolve() for dep in dependencies]
        if dependencies_out is not None:
            dependencies_out.extend(resolved_deps)
        if required_input.resolve() not in resolved_deps:
            raise RenderError(f"Compiled entry did not include the target: {required_input}")

    return out_pdf


def pdf_to_png_pages(
    pdf_path: str | Path,
    output_dir: str | Path,
    *,
    dpi: int = 150,
    prefix: str = "page",
    pdftoppm_bin: str = "pdftoppm",
) -> list[Path]:
    """Convert a PDF into per-page PNG images using `pdftoppm -png -r <dpi>`."""
    pdf = Path(pdf_path).resolve()
    if not pdf.is_file():
        raise RenderError(f"PDF file does not exist: {pdf}")

    out_dir = Path(output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    out_prefix = out_dir / prefix

    cmd = [pdftoppm_bin, "-png", "-r", str(dpi), str(pdf), str(out_prefix)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except FileNotFoundError as exc:
        raise RenderError(f"pdftoppm executable not found: {pdftoppm_bin!r}") from exc

    if proc.returncode != 0:
        stderr = (proc.stderr or proc.stdout or "").strip()
        raise RenderError(
            f"pdftoppm failed (exit {proc.returncode}) for {pdf}: {stderr}"
        )

    pages = sorted(out_dir.glob(f"{prefix}-*.png"), key=_natural_sort_key)
    if not pages:
        pages = sorted(out_dir.glob(f"{prefix}*.png"), key=_natural_sort_key)
    if not pages:
        raise RenderError(f"pdftoppm produced no PNG pages for {pdf}")
    return pages


def encode_file_base64(path: str | Path) -> str:
    """Read a binary file and return standard base64 text."""
    return base64.b64encode(Path(path).read_bytes()).decode("ascii")


def extract_pdf_page_texts(
    pdf_path: str | Path,
    *,
    max_pages: int | None = None,
    pdftotext_bin: str = "pdftotext",
) -> list[str]:
    """Extract 1-indexed per-page plain text from a PDF using `pdftotext`."""
    pdf = Path(pdf_path).resolve()
    if not pdf.is_file():
        raise RenderError(f"PDF file does not exist: {pdf}")

    try:
        proc = subprocess.run(
            [pdftotext_bin, str(pdf), "-"],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise RenderError(f"pdftotext executable not found: {pdftotext_bin!r}") from exc

    if proc.returncode != 0:
        stderr = (proc.stderr or proc.stdout or "").strip()
        raise RenderError(
            f"pdftotext failed (exit {proc.returncode}) for {pdf}: {stderr}"
        )

    pages = proc.stdout.split("\x0c")
    if pages and pages[-1] == "":
        pages.pop()
    elif pages and not pages[-1].strip() and len(pages) > 1 and proc.stdout.endswith("\x0c"):
        pages.pop()

    if max_pages is not None and max_pages > 0:
        pages = pages[:max_pages]
    return pages


def _try_extract_pdf_page_texts(
    pdf_path: str | Path,
    *,
    max_pages: int | None = None,
    pdftotext_bin: str = "pdftotext",
) -> list[str]:
    """Best-effort `pdftotext` extraction for standalone renders where `pdftotext` may be optional."""
    try:
        return extract_pdf_page_texts(
            pdf_path,
            max_pages=max_pages,
            pdftotext_bin=pdftotext_bin,
        )
    except RenderError:
        return []


def _alpha_word_stream(text: str, *, join_hyphen_wraps: bool = False) -> str:
    """Normalize text via NFKC and convert into space-padded lowercase alphabetic word tokens."""
    norm = unicodedata.normalize("NFKC", text)
    if join_hyphen_wraps:
        norm = re.sub(r"([A-Za-z])-[ \t]*\r?\n[ \t]*([A-Za-z])", r"\1\2", norm)
    words = re.findall(r"[A-Za-z]{2,}", norm.lower())
    return f" {' '.join(words)} " if words else ""


def _clean_typst_for_probes(raw: str) -> str:
    """Strip Typst comments, math formulas, refs, labels, and macro heads to isolate prose phrases."""
    s = re.sub(r"/\*.*?\*/", " ", raw, flags=re.DOTALL)
    s = re.sub(r"//[^\n]*", " ", s)
    s = re.sub(r"https?://\S+", " ", s)
    # Remove inline and display math blocks ($...$) so prose word windows stay contiguous.
    s = re.sub(r"\$[^$]*\$", " | ", s)
    # Remove labels, @refs, and tag markers that render as numbers rather than literal identifiers.
    s = re.sub(r"<[A-Za-z0-9_.:-]+>", " | ", s)
    s = re.sub(r"@[A-Za-z0-9_.:-]+", " | ", s)
    s = re.sub(r"#\([A-Za-z_][A-Za-z0-9_.]*\)\([^)]*\)", " | ", s)
    # Drop #import/#let/#set/#show lines and macro call identifiers.
    s = re.sub(r"(?m)^\s*#(?:import|include|let|set|show)\b[^\n]*$", " | ", s)
    s = re.sub(r"#[A-Za-z_][A-Za-z0-9_-]*", " ", s)
    s = re.sub(
        r"\b(?:title|caption|prefix|pos|dx|dy|leader-connect|color|tag|name|breakable)\s*:",
        " | ",
        s,
    )
    return s


def _ngrams_from_chunk(words: list[str], *, from_end: bool = False) -> list[str]:
    """Generate 6->5->4->3 word n-grams from either the start or end of a word list."""
    out: list[str] = []
    for n in (6, 5, 4, 3):
        if len(words) >= n:
            gram = " ".join(words[-n:] if from_end else words[:n])
            if len(gram) >= 12 and gram not in out:
                out.append(gram)
    return out


def _extract_block_probes(block: Any) -> tuple[list[str], list[str]]:
    """Extract ordered `(start_probes, end_probes)` lowercase word phrases for PDF page matching."""
    kind = str(getattr(block, "kind", ""))
    text = str(getattr(block, "text", "") or "")
    meta: Mapping[str, Any] = getattr(block, "metadata", None) or {}

    start_probes: list[str] = []
    end_probes: list[str] = []

    def _add_phrase_probes(raw_fragment: str, target: list[str], *, from_end: bool = False, allow_two: bool = False) -> None:
        cleaned = _clean_typst_for_probes(raw_fragment)
        chunks = [c.strip() for c in cleaned.split("|") if c.strip()]
        ordered_chunks = list(reversed(chunks)) if from_end else chunks
        for ch in ordered_chunks:
            words = re.findall(r"[A-Za-z]{2,}", unicodedata.normalize("NFKC", ch).lower())
            if not words:
                continue
            for gram in _ngrams_from_chunk(words, from_end=from_end):
                if gram not in target:
                    target.append(gram)
            if allow_two and len(words) >= 2:
                gram2 = " ".join(words[-2:] if from_end else words[:2])
                if len(gram2) >= 10 and gram2 not in target:
                    target.append(gram2)

    if kind == "B":
        title = str(meta.get("title") or "").strip()
        if title:
            _add_phrase_probes(title, start_probes, from_end=False, allow_two=True)
        _add_phrase_probes(text[:600], start_probes, from_end=False)
        _add_phrase_probes(text[-600:], end_probes, from_end=True)
    elif kind == "V":
        caption = str(meta.get("caption") or "").strip()
        if caption:
            _add_phrase_probes(caption, start_probes, from_end=False, allow_two=True)
            _add_phrase_probes(caption, end_probes, from_end=True, allow_two=True)
        no_comments = re.sub(r"//[^\n]*", " ", re.sub(r"/\*.*?\*/", " ", text, flags=re.DOTALL))
        bracket_labels = re.findall(r"\[([^\[\]\n]{4,140})\]", no_comments)
        for lbl in bracket_labels[:6]:
            _add_phrase_probes(lbl, start_probes, from_end=False, allow_two=True)
        for lbl in reversed(bracket_labels[-4:]):
            _add_phrase_probes(lbl, end_probes, from_end=True, allow_two=True)
    elif kind == "P":
        _add_phrase_probes(text[:500], start_probes, from_end=False)
        _add_phrase_probes(text[-500:], end_probes, from_end=True)
    elif kind == "E":
        prev_s = str(meta.get("prev_sentence") or "").strip()
        next_s = str(meta.get("next_sentence") or "").strip()
        if prev_s:
            _add_phrase_probes(prev_s, start_probes, from_end=True, allow_two=True)
        no_comments = re.sub(r"//[^\n]*", " ", text)
        for lbl in re.findall(r"\[([^\[\]\n]{4,120})\]", no_comments)[:4]:
            _add_phrase_probes(lbl, start_probes, from_end=False, allow_two=True)
        if next_s:
            _add_phrase_probes(next_s, end_probes, from_end=False, allow_two=True)
            if not start_probes:
                _add_phrase_probes(next_s, start_probes, from_end=False, allow_two=True)

    return start_probes[:10], end_probes[:10]


def map_blocks_to_excerpt_pages(
    blocks: Sequence[Any],
    page_texts: Sequence[str],
) -> dict[str, tuple[int, int]]:
    """Deterministically map parsed blocks (`[S]`, `[B]`, `[V]`, `[P]`, `[E]`) to 1-indexed excerpt page spans."""
    n_pages = len(page_texts)
    if n_pages == 0 or not blocks:
        return {}
    if n_pages == 1:
        return {str(getattr(b, "block_id")): (1, 1) for b in blocks if getattr(b, "block_id", None)}

    page_raw_streams = [_alpha_word_stream(p, join_hyphen_wraps=False) for p in page_texts]
    page_joined_streams = [_alpha_word_stream(p, join_hyphen_wraps=True) for p in page_texts]

    def _probe_matches_page(probe: str, page_num: int) -> bool:
        needle = f" {probe} "
        idx = page_num - 1
        return needle in page_joined_streams[idx] or needle in page_raw_streams[idx]

    def _find_probe_page(
        probes: Sequence[str],
        lo_page: int,
        hi_page: int,
        *,
        prefer_from: int | None = None,
    ) -> int | None:
        lo = max(1, min(lo_page, n_pages))
        hi = max(lo, min(hi_page, n_pages))
        start_from = max(lo, min(prefer_from, hi)) if prefer_from is not None else lo
        for probe in probes:
            for p in range(start_from, hi + 1):
                if _probe_matches_page(probe, p):
                    return p
            if start_from > lo and len(probe.split()) >= 4:
                for p in range(lo, start_from):
                    if _probe_matches_page(probe, p):
                        return p
        return None

    # 1. Locate subsection [Sxx] boundaries monotonically across 1..n_pages.
    s_blocks = sorted(
        (b for b in blocks if getattr(b, "kind", None) == "S"),
        key=lambda b: (int(getattr(b, "line_start", 1)), int(getattr(b, "line_end", 1))),
    )
    s_starts: list[tuple[Any, int, int]] = []  # (block, start_page, matched_line_index)
    s_cursor = 1
    for idx, sb in enumerate(s_blocks):
        meta = getattr(sb, "metadata", None) or {}
        lvl = int(meta.get("heading_level", 3))
        title = str(meta.get("title") or "").strip()
        norm_title = _normalize_heading_text(title)
        if idx == 0 and (lvl <= 2 or not norm_title):
            s_starts.append((sb, 1, 0))
            s_cursor = 1
            continue

        matched_p: int | None = None
        matched_line = 0
        if norm_title:
            for p in range(s_cursor, n_pages + 1):
                raw_lines = [ln.strip() for ln in page_texts[p - 1].splitlines() if ln.strip()]
                if _is_toc_page(raw_lines):
                    continue
                for li_idx, ln in enumerate(raw_lines):
                    # Skip running header on line 0 for h2 titles on pages > 1.
                    if p > 1 and li_idx == 0 and lvl <= 2:
                        continue
                    if _line_matches_heading(ln, norm_title):
                        matched_p = p
                        matched_line = li_idx
                        break
                    if li_idx + 1 < len(raw_lines) and _line_matches_heading(
                        f"{ln} {raw_lines[li_idx + 1]}", norm_title
                    ):
                        matched_p = p
                        matched_line = li_idx
                        break
                if matched_p is not None:
                    break

        if matched_p is None:
            s_probes, _ = _extract_block_probes(sb)
            if not s_probes:
                # Fallback: extract probes from beginning of subsection text
                cleaned = _clean_typst_for_probes(str(getattr(sb, "text", ""))[:600])
                words = re.findall(r"[A-Za-z]{2,}", unicodedata.normalize("NFKC", cleaned).lower())
                s_probes = _ngrams_from_chunk(words, from_end=False)
            hit = _find_probe_page(s_probes, s_cursor, n_pages, prefer_from=s_cursor)
            matched_p = hit if hit is not None else s_cursor
            matched_line = 2

        s_starts.append((sb, matched_p, matched_line))
        s_cursor = matched_p

    result: dict[str, tuple[int, int]] = {}
    sub_windows: dict[str, tuple[int, int]] = {}
    for idx, (sb, sp, _) in enumerate(s_starts):
        sid = str(getattr(sb, "block_id"))
        if idx + 1 < len(s_starts):
            _, next_sp, next_li = s_starts[idx + 1]
            if next_sp <= sp:
                ep = sp
            elif next_li <= 1:
                # Next subsection begins at top of next_sp (after at most 1 running-header line).
                ep = max(sp, next_sp - 1)
            else:
                ep = next_sp
        else:
            ep = n_pages
        result[sid] = (sp, ep)
        sub_windows[sid] = (sp, ep)

    # 2. Within each subsection window, anchor B, V, P blocks monotonically, then resolve E & unanchored blocks.
    non_s_blocks = [b for b in blocks if getattr(b, "kind", None) in ("B", "V", "P", "E")]
    by_sub: dict[str, list[Any]] = {}
    for b in non_s_blocks:
        sid = str(getattr(b, "subsection_id", "") or "")
        by_sub.setdefault(sid, []).append(b)

    for sid, sub_list in by_sub.items():
        s_lo, s_hi = sub_windows.get(sid, (1, n_pages))
        ordered = sorted(
            sub_list,
            key=lambda b: (int(getattr(b, "line_start", 1)), int(getattr(b, "line_end", 1))),
        )
        if s_lo == s_hi:
            for b in ordered:
                result[str(getattr(b, "block_id"))] = (s_lo, s_hi)
            continue

        anchored: dict[str, tuple[int, int]] = {}
        cursor = s_lo
        active_b_ends: list[tuple[int, int]] = []  # (b_line_end, b_end_page)

        for b in ordered:
            kind = str(getattr(b, "kind", ""))
            if kind not in ("B", "V", "P"):
                continue
            bid = str(getattr(b, "block_id"))
            ls = int(getattr(b, "line_start", 1))
            le = int(getattr(b, "line_end", ls))

            while active_b_ends and ls > active_b_ends[0][0]:
                _, finished_p = active_b_ends.pop(0)
                cursor = max(cursor, finished_p)

            s_probes, e_probes = _extract_block_probes(b)
            p_start = _find_probe_page(s_probes, s_lo, s_hi, prefer_from=cursor)
            if p_start is None and e_probes:
                p_end_only = _find_probe_page(e_probes, s_lo, s_hi, prefer_from=cursor)
                if p_end_only is not None:
                    p_start = p_end_only

            if p_start is not None:
                p_end = p_start
                if e_probes and le - ls >= 4:
                    hit_end = _find_probe_page(
                        e_probes,
                        p_start,
                        min(s_hi, p_start + 4),
                        prefer_from=p_start,
                    )
                    if hit_end is not None and hit_end >= p_start:
                        p_end = hit_end
                anchored[bid] = (p_start, p_end)
                cursor = max(cursor, p_start)
                if kind == "B":
                    active_b_ends.append((le, p_end))
                    active_b_ends.sort(key=lambda x: x[0])
                elif p_end > p_start:
                    cursor = max(cursor, p_end)

        v_spans = [
            (
                int(getattr(b, "line_start", 1)),
                int(getattr(b, "line_end", 1)),
                anchored[str(getattr(b, "block_id"))],
            )
            for b in ordered
            if getattr(b, "kind", None) == "V" and str(getattr(b, "block_id")) in anchored
        ]
        b_spans = [
            (
                int(getattr(b, "line_start", 1)),
                int(getattr(b, "line_end", 1)),
                anchored[str(getattr(b, "block_id"))],
            )
            for b in ordered
            if getattr(b, "kind", None) == "B" and str(getattr(b, "block_id")) in anchored
        ]

        # Resolve [E] blocks using enclosing [V]/[B], neighbor anchors, and prev/next sentence probes.
        for b in ordered:
            if getattr(b, "kind", None) != "E":
                continue
            bid = str(getattr(b, "block_id"))
            ls = int(getattr(b, "line_start", 1))
            le = int(getattr(b, "line_end", ls))

            # If inside an anchored visual block (e.g. #mannot-scope), inherit its exact page(s).
            enclosing_v = next(
                (v_rng for v_ls, v_le, v_rng in v_spans if v_ls <= ls and le <= v_le),
                None,
            )
            if enclosing_v is not None:
                anchored[bid] = enclosing_v
                continue

            lo_bound, hi_bound = s_lo, s_hi
            for b_ls, b_le, (bp_s, bp_e) in b_spans:
                if b_ls <= ls and le <= b_le:
                    lo_bound = max(lo_bound, bp_s)
                    hi_bound = min(hi_bound, bp_e)
                    break

            for other in ordered:
                obid = str(getattr(other, "block_id"))
                if obid not in anchored:
                    continue
                ols = int(getattr(other, "line_start", 1))
                ole = int(getattr(other, "line_end", ols))
                op_s, op_e = anchored[obid]
                if ole <= ls:
                    lo_bound = max(lo_bound, op_s)
                elif ols >= le:
                    hi_bound = min(hi_bound, op_e)
                    break

            if hi_bound < lo_bound:
                hi_bound = lo_bound

            if lo_bound == hi_bound:
                anchored[bid] = (lo_bound, hi_bound)
                continue

            s_probes, e_probes = _extract_block_probes(b)
            hit_s = _find_probe_page(s_probes, lo_bound, hi_bound, prefer_from=lo_bound)
            hit_e = (
                _find_probe_page(
                    e_probes,
                    hit_s if hit_s is not None else lo_bound,
                    hi_bound,
                    prefer_from=hit_s if hit_s is not None else lo_bound,
                )
                if e_probes
                else None
            )
            if hit_s is not None and hit_e is not None:
                anchored[bid] = (hit_s, max(hit_s, hit_e))
            elif hit_s is not None:
                anchored[bid] = (hit_s, hit_s)
            elif hit_e is not None:
                anchored[bid] = (hit_e, hit_e)

        # Fill any remaining unanchored blocks via nearest anchored neighbors in line order.
        s_block_obj = next((sb for sb in s_blocks if str(getattr(sb, "block_id")) == sid), None)
        s_line_start = int(getattr(s_block_obj, "line_start", 1)) if s_block_obj else 1
        s_line_end = int(getattr(s_block_obj, "line_end", s_line_start + 1)) if s_block_obj else s_line_start + 1

        for idx_b, b in enumerate(ordered):
            bid = str(getattr(b, "block_id"))
            if bid in anchored:
                result[bid] = anchored[bid]
                continue

            ls = int(getattr(b, "line_start", 1))
            le = int(getattr(b, "line_end", ls))

            prev_line, prev_page = s_line_start, s_lo
            for prev_b in reversed(ordered[:idx_b]):
                pbid = str(getattr(prev_b, "block_id"))
                if pbid in anchored:
                    prev_line = int(getattr(prev_b, "line_end", ls))
                    prev_page = anchored[pbid][1]
                    break

            next_line, next_page = s_line_end, s_hi
            for next_b in ordered[idx_b + 1 :]:
                nbid = str(getattr(next_b, "block_id"))
                if nbid in anchored:
                    next_line = int(getattr(next_b, "line_start", le))
                    next_page = anchored[nbid][0]
                    break

            lo_p = max(s_lo, min(prev_page, s_hi))
            hi_p = max(lo_p, min(next_page, s_hi))
            if lo_p == hi_p or hi_p - lo_p == 1:
                result[bid] = (lo_p, hi_p)
            else:
                span_lines = max(1, next_line - prev_line)
                frac = max(0.0, min(1.0, (ls - prev_line) / span_lines))
                est = lo_p + round(frac * (hi_p - lo_p))
                est = max(lo_p, min(hi_p, est))
                result[bid] = (est, min(hi_p, est + 1))

    return result


def _format_excerpt_page_span(
    p_start: int,
    p_end: int,
    *,
    page_range: tuple[int, int] | None = None,
) -> str:
    """Format 1-indexed excerpt page(s) plus optional book page number(s)."""
    if p_start == p_end:
        base = f"Excerpt Page {p_start}"
        if page_range is not None:
            book_p = page_range[0] + p_start - 1
            base += f" (Book Page {book_p})"
        return base

    base = f"Excerpt Pages {p_start}-{p_end}"
    if page_range is not None:
        b_start = page_range[0] + p_start - 1
        b_end = page_range[0] + p_end - 1
        base += f" (Book Pages {b_start}-{b_end})"
    return base


def build_rendered_page_index(
    blocks: Sequence[Any],
    page_texts: Sequence[str],
    *,
    page_range: tuple[int, int] | None = None,
    theme: str | None = None,
) -> str:
    """Build a deterministic `[Rendered Page Index]` mapping `[S]`, `[V]`, `[B]`, and `[E]` blocks to pages."""
    if not page_texts or not blocks:
        return ""

    mapping = map_blocks_to_excerpt_pages(blocks, page_texts)
    if not mapping:
        return ""

    n_pages = len(page_texts)
    header_parts = [f"Excerpt Pages 1-{n_pages} ({n_pages} total)"]
    if page_range is not None:
        header_parts.append(f"Book Pages {page_range[0]}-{page_range[1]}")
    if theme == "both":
        header_parts.append("Rendered Themes: Light + Dark")
    elif theme == "dark":
        header_parts.append("Rendered Theme: Dark")
    elif theme == "light":
        header_parts.append("Rendered Theme: Light")

    lines: list[str] = [
        "=== [Rendered Page Index] ===",
        "Use this deterministic block-to-page index to inspect the exact rendered PNG page(s) for each block:",
        "Summary: " + " | ".join(header_parts),
    ]

    indexed_kinds = {"S", "B", "V", "E"}
    kind_rank = {"S": 0, "B": 1, "V": 2, "E": 3}
    ordered_blocks = sorted(
        (b for b in blocks if getattr(b, "kind", None) in indexed_kinds),
        key=lambda b: (
            int(getattr(b, "line_start", 1)),
            kind_rank.get(str(getattr(b, "kind", "")), 9),
            int(getattr(b, "line_end", 1)),
        ),
    )

    for b in ordered_blocks:
        bid = str(getattr(b, "block_id", ""))
        if not bid or bid not in mapping:
            continue
        kind = str(getattr(b, "kind", ""))
        sid = str(getattr(b, "subsection_id", "") or "")
        ls = int(getattr(b, "line_start", 1))
        le = int(getattr(b, "line_end", ls))
        meta = getattr(b, "metadata", None) or {}
        p_start, p_end = mapping[bid]
        page_str = _format_excerpt_page_span(p_start, p_end, page_range=page_range)

        if kind == "S":
            title = str(meta.get("title") or "").strip()
            title_part = f', "{title}"' if title else ""
            lines.append(f"- [{bid}] (subsection, L{ls}-L{le}{title_part}): {page_str}")
        elif kind == "V":
            vkind = str(meta.get("visual_kind") or "visual")
            lines.append(f"- [{bid}] ({sid}, {vkind}, L{ls}-L{le}): {page_str}")
        elif kind == "B":
            btype = str(meta.get("block_type") or "block")
            title = str(meta.get("title") or "").strip()
            title_part = f' "{title}"' if title else ""
            lines.append(f"- [{bid}] ({sid}, {btype}{title_part}, L{ls}-L{le}): {page_str}")
        elif kind == "E":
            lines.append(f"- [{bid}] ({sid}, equation, L{ls}-L{le}): {page_str}")

    return "\n".join(lines)


@dataclass
class RenderedArtifact:
    """Rendered PDF and/or PNG page artifacts ready for Decisions API multimodal input."""

    pdf_path: Path | None = None
    page_image_paths: list[Path] = field(default_factory=list)
    pdf_base64: str | None = None
    page_images_base64: list[str] = field(default_factory=list)
    dark_pdf_path: Path | None = None
    dark_page_image_paths: list[Path] = field(default_factory=list)
    dark_page_images_base64: list[str] = field(default_factory=list)
    page_texts: list[str] = field(default_factory=list)
    page_range: tuple[int, int] | None = None
    total_book_pages: int | None = None
    section_heading: str | None = None
    theme: Literal["light", "dark", "both"] | None = None
    compile_mode_used: Literal["section", "book"] | None = None
    compiled_inputs: dict[str, str] | None = None
    _temp_dir: tempfile.TemporaryDirectory[str] | None = field(
        default=None, repr=False
    )
    dark_page_texts: list[str] = field(default_factory=list)
    dark_page_range: tuple[int, int] | None = None
    dark_total_book_pages: int | None = None

    def _format_page_label(
        self,
        page_num: int,
        total_pages: int,
        theme_name: Literal["Light", "Dark"],
    ) -> str:
        label = f"Excerpt Page {page_num} of {total_pages} — {theme_name} Theme"
        page_range = self.page_range
        if theme_name == "Dark" and self.dark_page_range is not None:
            page_range = self.dark_page_range
        if page_range is not None and self.compile_mode_used != "section":
            book_page = page_range[0] + page_num - 1
            if book_page <= page_range[1]:
                label += f" (Book Page {book_page})"
        return label

    def build_page_index(self, blocks: Sequence[Any]) -> str:
        """Build `[Rendered Page Index]` text mapping parsed blocks to this artifact's excerpt pages."""
        effective_page_range = (
            None if self.compile_mode_used == "section" else self.page_range
        )
        both = bool(self.page_images_base64 and self.dark_page_images_base64)
        primary = build_rendered_page_index(
            blocks,
            self.page_texts,
            page_range=effective_page_range,
            theme="light" if both or self.theme == "both" else self.theme,
        )
        if not both:
            return primary
        dark = build_rendered_page_index(
            blocks, self.dark_page_texts,
            page_range=None if self.compile_mode_used == "section" else (
                self.dark_page_range or self.page_range
            ),
            theme="dark",
        )
        # Share the index only when every displayed span and book offset agrees.
        if primary and primary == dark.replace("Rendered Theme: Dark", "Rendered Theme: Light", 1):
            return primary.replace("Rendered Theme: Light", "Rendered Themes: Light + Dark", 1)
        return "\n\n".join(index for index in (primary, dark) if index)

    def to_multimodal_blocks(
        self,
        *,
        prefer: Literal["images", "pdf"] = "images",
        resolution: Literal["low", "medium", "high", "ultra_high"] = "high",
        include_labels: bool | None = None,
        blocks: Sequence[Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Build Decisions API multimodal content blocks (`text` labels/index + `image` or `document`)."""
        has_any_images = bool(self.page_images_base64 or self.dark_page_images_base64)
        effective_labels = (
            include_labels
            if include_labels is not None
            else (bool(self.dark_page_images_base64) or self.theme is not None)
        )

        def _build_image_parts() -> list[dict[str, Any]]:
            parts: list[dict[str, Any]] = []
            if blocks is not None and (self.page_texts or self.dark_page_texts):
                idx_text = self.build_page_index(blocks)
                if idx_text:
                    parts.append({"type": "text", "text": idx_text})

            if self.page_images_base64 and self.dark_page_images_base64:
                n_light = len(self.page_images_base64)
                n_dark = len(self.dark_page_images_base64)
                for idx in range(max(n_light, n_dark)):
                    page_num = idx + 1
                    if idx < n_light:
                        if effective_labels:
                            parts.append(
                                {
                                    "type": "text",
                                    "text": self._format_page_label(page_num, n_light, "Light"),
                                }
                            )
                        parts.append(
                            {
                                "type": "image",
                                "data": self.page_images_base64[idx],
                                "mime_type": "image/png",
                                "resolution": resolution,
                            }
                        )
                    if idx < n_dark:
                        if effective_labels:
                            parts.append(
                                {
                                    "type": "text",
                                    "text": self._format_page_label(page_num, n_dark, "Dark"),
                                }
                            )
                        parts.append(
                            {
                                "type": "image",
                                "data": self.dark_page_images_base64[idx],
                                "mime_type": "image/png",
                                "resolution": resolution,
                            }
                        )
                return parts

            if self.page_images_base64:
                n_pages = len(self.page_images_base64)
                single_theme: Literal["Light", "Dark"] = (
                    "Dark" if self.theme == "dark" else "Light"
                )
                for idx, b64 in enumerate(self.page_images_base64, start=1):
                    if effective_labels:
                        parts.append(
                            {
                                "type": "text",
                                "text": self._format_page_label(idx, n_pages, single_theme),
                            }
                        )
                    parts.append(
                        {
                            "type": "image",
                            "data": b64,
                            "mime_type": "image/png",
                            "resolution": resolution,
                        }
                    )
                return parts

            if self.dark_page_images_base64:
                n_dark = len(self.dark_page_images_base64)
                for idx, b64 in enumerate(self.dark_page_images_base64, start=1):
                    if effective_labels:
                        parts.append(
                            {
                                "type": "text",
                                "text": self._format_page_label(idx, n_dark, "Dark"),
                            }
                        )
                    parts.append(
                        {
                            "type": "image",
                            "data": b64,
                            "mime_type": "image/png",
                            "resolution": resolution,
                        }
                    )
            return parts

        if prefer == "images" and has_any_images:
            return _build_image_parts()
        if self.pdf_base64 is not None:
            out_docs: list[dict[str, Any]] = []
            if blocks is not None and self.page_texts:
                # The PDF attachment contains just the primary theme.
                idx_text = build_rendered_page_index(
                    blocks, self.page_texts,
                    page_range=None if self.compile_mode_used == "section" else self.page_range,
                    theme="light" if self.theme == "both" else self.theme,
                )
                if idx_text:
                    out_docs.append({"type": "text", "text": idx_text})
            out_docs.append(
                {
                    "type": "document",
                    "data": self.pdf_base64,
                    "mime_type": "application/pdf",
                    "resolution": resolution,
                }
            )
            return out_docs
        if has_any_images:
            return _build_image_parts()
        return []

    def cleanup(self) -> None:
        """Clean up any managed temporary directory without invoking external shell tools."""
        if self._temp_dir is not None:
            self._temp_dir.cleanup()
            self._temp_dir = None

    def __enter__(self) -> RenderedArtifact:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.cleanup()


def load_pdf_as_artifact(
    pdf_path: str | Path,
    *,
    dpi: int = 150,
    include_page_images: bool = True,
    include_pdf_base64: bool = False,
    max_pages: int | None = None,
    pdftoppm_bin: str = "pdftoppm",
) -> RenderedArtifact:
    """Wrap an existing PDF file into a RenderedArtifact with optional PNG rasterization."""
    pdf = Path(pdf_path).resolve()
    if not pdf.is_file():
        raise RenderError(f"PDF file does not exist: {pdf}")

    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    page_paths: list[Path] = []
    page_b64: list[str] = []

    if include_page_images:
        temp_dir = tempfile.TemporaryDirectory(prefix="math_agent_linter_pages_")
        try:
            page_paths = pdf_to_png_pages(
                pdf,
                temp_dir.name,
                dpi=dpi,
                pdftoppm_bin=pdftoppm_bin,
            )
            if max_pages is not None and max_pages > 0:
                page_paths = page_paths[:max_pages]
            page_b64 = [encode_file_base64(p) for p in page_paths]
        except Exception:
            temp_dir.cleanup()
            raise

    pdf_b64 = encode_file_base64(pdf) if (include_pdf_base64 or not include_page_images) else None
    page_texts = _try_extract_pdf_page_texts(pdf, max_pages=max_pages)

    return RenderedArtifact(
        pdf_path=pdf,
        page_image_paths=page_paths,
        pdf_base64=pdf_b64,
        page_images_base64=page_b64,
        page_texts=page_texts,
        _temp_dir=temp_dir,
    )


def render_typst_document(
    target_path: str | Path,
    *,
    pdf_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    font_paths: Sequence[str | Path] = (),
    dpi: int = 150,
    include_page_images: bool = True,
    include_pdf_base64: bool = False,
    max_pages: int | None = None,
    sys_inputs: Mapping[str, str] | None = None,
    typst_bin: str = "typst",
    pdftoppm_bin: str = "pdftoppm",
) -> RenderedArtifact:
    """Compile a Typst file to PDF (unless `pdf_path` is given) and rasterize to PNGs."""
    if pdf_path is not None:
        return load_pdf_as_artifact(
            pdf_path,
            dpi=dpi,
            include_page_images=include_page_images,
            include_pdf_base64=include_pdf_base64,
            max_pages=max_pages,
            pdftoppm_bin=pdftoppm_bin,
        )

    temp_dir = tempfile.TemporaryDirectory(prefix="math_agent_linter_render_")
    try:
        temp_root = Path(temp_dir.name)
        compiled_pdf = compile_typst_to_pdf(
            target_path,
            temp_root / "rendered.pdf",
            repo_root=repo_root,
            font_paths=font_paths,
            sys_inputs=sys_inputs,
            typst_bin=typst_bin,
        )

        page_paths: list[Path] = []
        page_b64: list[str] = []
        if include_page_images:
            page_paths = pdf_to_png_pages(
                compiled_pdf,
                temp_root / "pages",
                dpi=dpi,
                pdftoppm_bin=pdftoppm_bin,
            )
            if max_pages is not None and max_pages > 0:
                page_paths = page_paths[:max_pages]
            page_b64 = [encode_file_base64(p) for p in page_paths]

        pdf_b64 = (
            encode_file_base64(compiled_pdf)
            if (include_pdf_base64 or not include_page_images)
            else None
        )
        page_texts = _try_extract_pdf_page_texts(compiled_pdf, max_pages=max_pages)

        return RenderedArtifact(
            pdf_path=compiled_pdf,
            page_image_paths=page_paths,
            pdf_base64=pdf_b64,
            page_images_base64=page_b64,
            page_texts=page_texts,
            _temp_dir=temp_dir,
        )
    except Exception:
        temp_dir.cleanup()
        raise


def _clean_typst_heading(raw: str) -> str:
    """Strip trailing labels, comments, and simple markup from a Typst heading."""
    text = re.sub(r"//.*$", "", raw).strip()
    text = re.sub(r"\s*<[A-Za-z0-9_.:-]+>\s*$", "", text).strip()
    text = re.sub(r"\s*#\(s\.tag\)\([^)]*\)\s*$", "", text).strip()
    text = text.replace("*", "").replace("_", "")
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _normalize_heading_text(text: str) -> str:
    """Normalize punctuation, invisible characters, whitespace, and case for PDF matching."""
    cleaned = (
        text.replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\u02bc", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u2013", "-")
        .replace("\u2014", "-")
        .replace("\u2060", "")
        .replace("\ufeff", "")
        .replace("\u200b", "")
        .replace("\xa0", " ")
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip().lower()
    return cleaned


def _strip_numbering_prefix(norm_line: str) -> tuple[int | None, str]:
    """Strip an optional Typst heading number prefix and return `(level, remainder)`."""
    m = _NUMBERED_COLON_PREFIX_RE.match(norm_line)
    if m:
        num_token, rest = m.group(1), m.group(2).strip()
        if rest and any(ch.isalpha() for ch in rest):
            level = num_token.count(".") + 1
            return level, rest

    m2 = _NUMBERED_SPACE_PREFIX_RE.match(norm_line)
    if m2:
        num_token, rest = m2.group(1), m2.group(2).strip()
        if rest and any(ch.isalpha() for ch in rest):
            level = num_token.count(".") + 1
            return level, rest

    return None, norm_line


def extract_section_heading(typ_path: str | Path) -> tuple[int, str]:
    """Extract the first `==` heading (or `=` heading fallback) from a `.typ` file."""
    path = Path(typ_path)
    if not path.is_file():
        raise RenderError(f"Typst target file does not exist: {path}")

    text = path.read_text(encoding="utf-8")
    fallback_h1: str | None = None
    for line in text.splitlines():
        m = _HEADING_LINE_RE.match(line)
        if not m:
            continue
        level = len(m.group(1))
        title = _clean_typst_heading(m.group(2))
        if not title:
            continue
        if level == 2:
            return 2, title
        if level == 1 and fallback_h1 is None:
            fallback_h1 = title

    if fallback_h1 is not None:
        return 1, fallback_h1
    raise RenderError(f"No `==` or `=` heading found in {path}")


def _collect_book_headings(
    entry_typ: Path,
    fork_root: Path,
    *,
    _visited: set[Path] | None = None,
) -> list[tuple[int, str, Path]]:
    """Collect ordered `(level, heading_title, source_path)` across `#include`d `.typ` files."""
    visited = _visited if _visited is not None else set()
    logical = _logical_path(entry_typ)
    if logical in visited or not logical.is_file():
        return []
    visited.add(logical)

    headings: list[tuple[int, str, Path]] = []
    for line in logical.read_text(encoding="utf-8").splitlines():
        stripped = line.lstrip()
        if stripped.startswith("//"):
            continue
        inc_match = _INCLUDE_RE.search(line)
        if inc_match:
            inc_raw = inc_match.group(1)
            inc_path = _logical_path(
                (fork_root / inc_raw.lstrip("/"))
                if inc_raw.startswith("/")
                else (logical.parent / inc_raw)
            )
            headings.extend(
                _collect_book_headings(inc_path, fork_root, _visited=visited)
            )
            continue

        h_match = _HEADING_LINE_RE.match(line)
        if h_match:
            level = len(h_match.group(1))
            title = _clean_typst_heading(h_match.group(2))
            if title:
                headings.append((level, title, logical))

    return headings


def fork_typst_sources(
    repo_root: str | Path,
    dest_dir: str | Path,
    *,
    target_path: str | Path | None = None,
    replace_relpath: str | Path | None = None,
    copy_sources: bool = False,
) -> tuple[Path, Path | None]:
    """Create a lightweight symlinked source fork of `repo_root` inside `dest_dir`.

    Skips `.git`, `.venv`, `build`, `video`, `output`, `*.pdf`, `*.mp4`, etc.
    Unmodified repository files are symlinked (`os.symlink`, falling back to
    `shutil.copy2` on `OSError`), while the mounted `target_path` / `replace_relpath`
    is always materialized as an isolated real copy so `repo_root` is never mutated.
    Copy the rest of the source tree when compilation and location queries must
    use the same layout inputs.
    """
    src_root = Path(repo_root).resolve()
    if not src_root.is_dir():
        raise RenderError(f"Repository root directory does not exist: {src_root}")

    fork_root = Path(dest_dir).resolve()
    fork_root.mkdir(parents=True, exist_ok=True)

    for dirpath, dirnames, filenames in os.walk(src_root):
        # Prune skipped/hidden directories in place so we never descend into them.
        dirnames[:] = [
            d
            for d in dirnames
            if d not in EXCERPT_SKIP_DIRS and not d.startswith(".")
        ]
        cur_dir = Path(dirpath)
        rel_dir = cur_dir.relative_to(src_root)
        for fname in filenames:
            if fname.startswith("."):
                continue
            ext = Path(fname).suffix.lower()
            if ext not in EXCERPT_SOURCE_EXTENSIONS:
                continue
            src_file = cur_dir / fname
            if src_file.is_symlink():
                try:
                    resolved_src = src_file.resolve(strict=True)
                except OSError:
                    continue
                if not resolved_src.is_relative_to(src_root):
                    continue
            if not src_file.is_file():
                continue
            dst_file = fork_root / rel_dir / fname
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            if dst_file.is_symlink() or dst_file.exists():
                dst_file.unlink()
            if copy_sources:
                shutil.copy2(src_file, dst_file)
                continue
            try:
                os.symlink(src_file, dst_file)
            except OSError:
                shutil.copy2(src_file, dst_file)

    mounted_path: Path | None = None
    if target_path is not None:
        target = Path(target_path).resolve()
        if not target.is_file():
            raise RenderError(f"Target Typst file does not exist: {target}")

        if replace_relpath is not None:
            rel = Path(replace_relpath)
            if rel.is_absolute():
                raise RenderError(
                    f"replace_relpath must be relative to repo_root, got {rel}"
                )
            dest_target = _logical_path(fork_root / rel)
            try:
                dest_target.relative_to(fork_root)
            except ValueError as exc:
                raise RenderError(
                    f"replace_relpath escapes fork root: {replace_relpath}"
                ) from exc
        else:
            try:
                rel = target.relative_to(src_root)
            except ValueError as exc:
                raise RenderError(
                    f"Target file {target} is outside repo_root {src_root}; "
                    "pass replace_relpath / --replace-in-repo to specify mount path."
                ) from exc
            dest_target = _logical_path(fork_root / rel)

        dest_target.parent.mkdir(parents=True, exist_ok=True)
        if dest_target.is_symlink() or dest_target.exists():
            dest_target.unlink()
        shutil.copy2(target, dest_target)
        mounted_path = dest_target.resolve()

    return fork_root, mounted_path


_FAST_SECTION_AUTO_MIN_OTHER_FILES = 4
_FAST_SECTION_AUTO_MIN_OTHER_BYTES = 16_384
_FAST_STUB_FIGURE_KIND = "__linter_stub"
_TYPST_COMMENTS_AND_STRINGS_RE = re.compile(
    r"/\*.*?\*/"
    r"|//[^\n]*"
    r"|```[\s\S]*?```"
    r"|`[^`\n]*`"
    r'|"(?:\\.|[^"\\])*"',
    flags=re.DOTALL,
)
_TYPST_AT_REF_RE = re.compile(r"(?<![A-Za-z0-9_\\])@([A-Za-z][A-Za-z0-9_.:-]*)")
_TYPST_FUNC_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_])ref\(\s*<([A-Za-z0-9_.:-]+)>\s*(?:,|\))"
)
_TYPST_LABEL_DEF_RE = re.compile(r"<([A-Za-z0-9_.:-]+)>")
_TYPST_DYNAMIC_LABEL_RE = re.compile(r'\blabel\(\s*"([A-Za-z0-9_.:-]+)"\s*\)')
_BIB_ENTRY_KEY_RE = re.compile(r"@\w+\s*\{\s*([^,\s]+)\s*,")
_TYPST_DIAG_PATH_RE = re.compile(r"┌─\s+(.+?):(\d+):(\d+)")
_TYPST_MISSING_LABEL_RE = re.compile(
    r"label\s+`?<([A-Za-z0-9_.:-]+)>`?\s+does\s+not\s+exist"
)


@dataclass
class _FastSectionContext:
    """Book context surrounding a single section for synthetic fast-section compilation."""

    include_chain: list[Path] | None
    book_part_header: str | None
    setup_lines: list[str]
    enclosing_headings: list[tuple[int, str]]
    chapter_offset: int
    section_offset: int
    other_included_files: list[Path]
    other_included_bytes: int


def _strip_typst_comments_and_strings(text: str) -> str:
    """Strip Typst comments, raw spans, and string literals while keeping line counts."""

    def _repl(match: re.Match[str]) -> str:
        newlines = match.group(0).count("\n")
        return ("\n" * newlines) if newlines > 0 else " "

    return _TYPST_COMMENTS_AND_STRINGS_RE.sub(_repl, text)


def _extract_main_preamble(main_text: str) -> str:
    """Extract `main.typ` preamble lines before the first content/include/book-part directive."""
    lines = main_text.splitlines(keepends=True)
    depth = 0
    in_block_comment = False
    offset = 0

    for line in lines:
        if depth == 0 and not in_block_comment:
            stripped = line.lstrip()
            if (
                re.match(r"^#(?:include|book-part|bibliography)\b", stripped)
                or re.match(r"^=\s+", stripped)
            ):
                return main_text[:offset].rstrip()

        i = 0
        n = len(line)
        in_string = False
        while i < n:
            ch = line[i]
            nxt = line[i + 1] if i + 1 < n else ""
            if in_block_comment:
                if ch == "*" and nxt == "/":
                    in_block_comment = False
                    i += 2
                    continue
                i += 1
                continue
            if in_string:
                if ch == "\\" and i + 1 < n:
                    i += 2
                    continue
                if ch == '"':
                    in_string = False
                i += 1
                continue
            if ch == "/" and nxt == "/":
                break
            if ch == "/" and nxt == "*":
                in_block_comment = True
                i += 2
                continue
            if ch == '"':
                in_string = True
                i += 1
                continue
            if ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth = max(0, depth - 1)
            i += 1

        offset += len(line)

    return main_text.rstrip()


def _extract_bibliography_calls(main_text: str) -> list[str]:
    """Extract non-commented `#bibliography(...)` calls from `main.typ`."""
    calls: list[str] = []
    i = 0
    n = len(main_text)
    in_block_comment = False
    in_string = False

    while i < n:
        ch = main_text[i]
        nxt = main_text[i + 1] if i + 1 < n else ""
        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue
        if in_string:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == "/" and nxt == "/":
            nl = main_text.find("\n", i)
            i = n if nl == -1 else nl + 1
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if ch == '"':
            in_string = True
            i += 1
            continue

        if main_text.startswith("#bibliography", i):
            after = i + len("#bibliography")
            j = after
            while j < n and main_text[j] in " \t":
                j += 1
            if j < n and main_text[j] == "(":
                depth = 0
                k = j
                str_mode = False
                while k < n:
                    c = main_text[k]
                    if str_mode:
                        if c == "\\" and k + 1 < n:
                            k += 2
                            continue
                        if c == '"':
                            str_mode = False
                    else:
                        if c == '"':
                            str_mode = True
                        elif c == "(":
                            depth += 1
                        elif c == ")":
                            depth -= 1
                            if depth == 0:
                                calls.append(main_text[i : k + 1].strip())
                                i = k + 1
                                break
                    k += 1
                else:
                    i = after
                continue
        i += 1

    return calls


def _resolve_typst_include_path(inc_raw: str, current_file: Path, fork_root: Path) -> Path:
    if inc_raw.startswith("/"):
        return _logical_path(fork_root / inc_raw.lstrip("/"))
    return _logical_path(current_file.parent / inc_raw)


def _iter_typst_includes(typ_path: Path, fork_root: Path) -> list[Path]:
    """Return ordered `#include` logical paths from a single `.typ` file (skipping comments)."""
    if not typ_path.is_file():
        return []
    out: list[Path] = []
    for line in typ_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        if line.lstrip().startswith("//"):
            continue
        for m in _INCLUDE_RE.finditer(line):
            out.append(_resolve_typst_include_path(m.group(1), typ_path, fork_root))
    return out


def _collect_subtree_typ_files(root_typ: Path, fork_root: Path) -> set[Path]:
    """Collect `root_typ` plus all `.typ` files recursively `#include`d by it."""
    seen: set[Path] = set()
    stack = [_logical_path(root_typ)]
    while stack:
        cur = stack.pop()
        if cur in seen or not cur.is_file():
            continue
        seen.add(cur)
        for child in _iter_typst_includes(cur, fork_root):
            if child not in seen:
                stack.append(child)
    return seen


def _find_include_tree_and_chain(
    fork_entry: Path,
    fork_root: Path,
    mounted_target: Path,
) -> tuple[list[Path], list[Path] | None]:
    """Collect all reachable included `.typ` files and the include chain to `mounted_target`."""
    entry_logical = _logical_path(fork_entry)
    target_logical = _logical_path(mounted_target)
    all_included: list[Path] = []
    seen_all: set[Path] = set()
    found_chain: list[Path] | None = None

    def _walk(cur: Path, chain: list[Path], active: set[Path]) -> None:
        nonlocal found_chain
        for inc in _iter_typst_includes(cur, fork_root):
            if not inc.is_file():
                continue
            if inc not in seen_all:
                seen_all.add(inc)
                all_included.append(inc)
            if inc == target_logical and found_chain is None:
                found_chain = [*chain, inc]
            if inc not in active:
                active.add(inc)
                _walk(inc, [*chain, inc], active)
                active.remove(inc)

    _walk(entry_logical, [entry_logical], {entry_logical})
    return all_included, found_chain


def _count_headings_in_typ(
    typ_path: Path,
    fork_root: Path,
    level: int,
    *,
    _visited: set[Path] | None = None,
) -> int:
    visited = _visited if _visited is not None else set()
    logical = _logical_path(typ_path)
    if logical in visited or not logical.is_file():
        return 0
    visited.add(logical)

    count = 0
    for line in logical.read_text(encoding="utf-8", errors="ignore").splitlines():
        if line.lstrip().startswith("//"):
            continue
        inc_match = _INCLUDE_RE.search(line)
        if inc_match:
            child = _resolve_typst_include_path(inc_match.group(1), logical, fork_root)
            count += _count_headings_in_typ(child, fork_root, level, _visited=visited)
            continue
        h_match = _HEADING_LINE_RE.match(line)
        if h_match and len(h_match.group(1)) == level:
            count += 1
    return count


def _find_enclosing_book_part(
    main_text: str,
    fork_entry: Path,
    fork_root: Path,
    top_include: Path,
) -> tuple[str | None, list[Path]]:
    """Find `#book-part(...)` wrapping `top_include` and preceding includes in the same part."""
    n = len(main_text)
    i = 0
    in_block_comment = False
    in_string = False

    def _consume_balanced(start: int, open_ch: str, close_ch: str) -> int | None:
        depth = 0
        pos = start
        str_m = False
        while pos < n:
            c = main_text[pos]
            if str_m:
                if c == "\\" and pos + 1 < n:
                    pos += 2
                    continue
                if c == '"':
                    str_m = False
            else:
                if c == '"':
                    str_m = True
                elif c == open_ch:
                    depth += 1
                elif c == close_ch:
                    depth -= 1
                    if depth == 0:
                        return pos + 1
            pos += 1
        return None

    while i < n:
        ch = main_text[i]
        nxt = main_text[i + 1] if i + 1 < n else ""
        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue
        if in_string:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == "/" and nxt == "/":
            nl = main_text.find("\n", i)
            i = n if nl == -1 else nl + 1
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if ch == '"':
            in_string = True
            i += 1
            continue

        if main_text.startswith("#book-part", i):
            after = i + len("#book-part")
            if after < n and (main_text[after].isalnum() or main_text[after] in "_-"):
                i += 1
                continue
            header_end = after
            pos = after
            while pos < n and main_text[pos] in " \t":
                pos += 1
            if pos < n and main_text[pos] == "(":
                paren_end = _consume_balanced(pos, "(", ")")
                if paren_end is None:
                    i = after
                    continue
                header_end = paren_end
                pos = paren_end
                while pos < n and main_text[pos] in " \t\r\n":
                    pos += 1
            if pos < n and main_text[pos] == "[":
                body_end = _consume_balanced(pos, "[", "]")
                if body_end is not None:
                    header = main_text[i:header_end].strip()
                    body = main_text[pos + 1 : body_end - 1]
                    preceding: list[Path] = []
                    for line in body.splitlines():
                        if line.lstrip().startswith("//"):
                            continue
                        for m in _INCLUDE_RE.finditer(line):
                            inc_p = _resolve_typst_include_path(
                                m.group(1), fork_entry, fork_root
                            )
                            if inc_p == top_include:
                                return header, preceding
                            preceding.append(inc_p)
                    i = body_end
                    continue
        i += 1

    return None, []


def _analyze_book_target_context(
    fork_entry: Path,
    fork_root: Path,
    mounted_target: Path,
    target_level: int,
) -> _FastSectionContext:
    """Analyze the book structure around `mounted_target` for fast single-section compilation."""
    main_text = fork_entry.read_text(encoding="utf-8", errors="ignore")
    all_included, include_chain = _find_include_tree_and_chain(
        fork_entry, fork_root, mounted_target
    )
    target_subtree = _collect_subtree_typ_files(mounted_target, fork_root)

    other_included_files = [p for p in all_included if p not in target_subtree]
    other_included_bytes = sum(
        p.stat().st_size for p in other_included_files if p.is_file()
    )

    book_part_header: str | None = None
    setup_lines: list[str] = []
    enclosing_headings: list[tuple[int, str]] = []
    chapter_offset = 0
    section_offset = 0

    if include_chain and len(include_chain) >= 2:
        top_include = include_chain[1]
        book_part_header, part_preceding = _find_enclosing_book_part(
            main_text, fork_entry, fork_root, top_include
        )
        if book_part_header is not None:
            for prev_inc in part_preceding:
                chapter_offset += _count_headings_in_typ(prev_inc, fork_root, 1)
        else:
            # Capture non-book-part setup lines (e.g. `#set heading(...)`,
            # `#heading-numbering-style.update(...)`) and preceding level-1 headings.
            pending_setup: list[str] = []
            for line in main_text.splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("//"):
                    continue
                inc_m = _INCLUDE_RE.search(line)
                if inc_m:
                    inc_p = _resolve_typst_include_path(
                        inc_m.group(1), fork_entry, fork_root
                    )
                    if inc_p == top_include:
                        setup_lines = pending_setup
                        break
                    chapter_offset += _count_headings_in_typ(inc_p, fork_root, 1)
                    pending_setup = []
                    continue
                if stripped.startswith("#set heading(") or stripped.startswith(
                    "#heading-numbering-style.update("
                ):
                    pending_setup.append(stripped)
                elif re.match(r"^=\s+", stripped):
                    # Reset chapter_offset only if this heading IS the enclosing heading for top_include
                    pass

        # Collect enclosing headings (< target_level) and preceding sibling sections along wrappers.
        for idx in range(len(include_chain) - 1):
            wrapper = include_chain[idx]
            child = include_chain[idx + 1]
            latest_by_level: dict[int, str] = {}
            is_immediate_parent = idx == len(include_chain) - 2
            for line in wrapper.read_text(encoding="utf-8", errors="ignore").splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("//"):
                    continue
                inc_m = _INCLUDE_RE.search(line)
                if inc_m:
                    inc_p = _resolve_typst_include_path(
                        inc_m.group(1), wrapper, fork_root
                    )
                    if inc_p == child:
                        break
                    if is_immediate_parent and target_level >= 2:
                        section_offset += _count_headings_in_typ(
                            inc_p, fork_root, target_level
                        )
                    continue
                h_m = _HEADING_LINE_RE.match(stripped)
                if h_m:
                    lvl = len(h_m.group(1))
                    if lvl < target_level:
                        latest_by_level[lvl] = stripped
                        # Clear deeper headings when a higher heading resets context
                        for deeper in [k for k in latest_by_level if k > lvl]:
                            del latest_by_level[deeper]
                        if is_immediate_parent:
                            section_offset = 0
                    elif is_immediate_parent and lvl == target_level:
                        section_offset += 1

            for lvl in sorted(latest_by_level):
                enclosing_headings.append((lvl, latest_by_level[lvl]))

    return _FastSectionContext(
        include_chain=include_chain,
        book_part_header=book_part_header,
        setup_lines=setup_lines,
        enclosing_headings=enclosing_headings,
        chapter_offset=chapter_offset,
        section_offset=section_offset,
        other_included_files=other_included_files,
        other_included_bytes=other_included_bytes,
    )


def _should_use_fast_section_compile(ctx: _FastSectionContext) -> bool:
    """Decide whether `compile_mode='auto'` should use fast single-section compilation."""
    if ctx.include_chain is None:
        return True
    if len(ctx.include_chain) >= 3:
        return True
    if len(ctx.other_included_files) >= _FAST_SECTION_AUTO_MIN_OTHER_FILES:
        return True
    if ctx.other_included_bytes >= _FAST_SECTION_AUTO_MIN_OTHER_BYTES:
        return True
    return False


def _infer_stub_supplement(key: str, surrounding_lines: Sequence[str], def_line: str) -> str:
    """Infer a realistic Typst reference supplement for a cross-chapter stub label."""
    before_label = def_line.split(f"<{key}>", 1)[0].strip()
    if before_label.endswith("$") or before_label == "$":
        return "Equation (0.0)"
    if re.match(r"^={1,6}\s+", before_label):
        return "Section 0.0"

    ctx_blob = " ".join([*surrounding_lines, def_line]).lower()
    key_lower = key.lower()
    for macro, label_text in (
        ("definition", "Definition 0.0"),
        ("theorem", "Theorem 0.0"),
        ("proposition", "Proposition 0.0"),
        ("lemma", "Lemma 0.0"),
        ("corollary", "Corollary 0.0"),
        ("remark", "Remark 0.0"),
        ("example", "Example 0.0"),
        ("figure", "Figure 0.0"),
    ):
        if f"#{macro}" in ctx_blob or macro in key_lower:
            return label_text
    return "Ref."


def _collect_external_ref_stubs(
    fork_root: Path,
    mounted_target: Path,
    *,
    extra_local_text: str = "",
) -> tuple[list[tuple[str, str]], bool, set[Path]]:
    """Find cross-chapter `@label` refs in `mounted_target` that exist elsewhere in `fork_root`."""
    target_files = _collect_subtree_typ_files(mounted_target, fork_root)
    cleaned_parts: list[str] = []
    for tf in sorted(target_files):
        raw = tf.read_text(encoding="utf-8", errors="ignore")
        cleaned_parts.append(_strip_typst_comments_and_strings(raw))
    combined_cleaned = "\n".join(cleaned_parts)

    refs: set[str] = set()
    for m in _TYPST_AT_REF_RE.finditer(combined_cleaned):
        key = m.group(1).rstrip(".:")
        if key:
            refs.add(key)
    for m in _TYPST_FUNC_REF_RE.finditer(combined_cleaned):
        key = m.group(1).rstrip(".:")
        if key:
            refs.add(key)

    local_blob = combined_cleaned + "\n" + _strip_typst_comments_and_strings(extra_local_text)
    local_labels = set(_TYPST_LABEL_DEF_RE.findall(local_blob))
    for tf in target_files:
        raw = tf.read_text(encoding="utf-8", errors="ignore")
        local_labels.update(_TYPST_DYNAMIC_LABEL_RE.findall(raw))

    bib_keys: set[str] = set()
    for bp in fork_root.rglob("*.bib"):
        if not bp.is_file():
            continue
        bt = bp.read_text(encoding="utf-8", errors="ignore")
        bib_keys.update(_BIB_ENTRY_KEY_RE.findall(bt))

    has_citations = bool(refs & bib_keys) or ("cite(" in combined_cleaned) or (
        not bib_keys and bool(refs)
    )
    candidates = sorted(refs - local_labels - bib_keys)
    if not candidates:
        return [], has_citations, target_files

    remaining = set(candidates)
    found_supplements: dict[str, str] = {}

    for dirpath, dirnames, filenames in os.walk(fork_root):
        dirnames[:] = [
            d for d in dirnames if d not in EXCERPT_SKIP_DIRS and not d.startswith(".")
        ]
        cur_dir = Path(dirpath)
        for fname in filenames:
            if fname.startswith(".") or not fname.lower().endswith(".typ"):
                continue
            cand_path = _logical_path(cur_dir / fname)
            if cand_path in target_files or cand_path.name == "_fast_section_entry.typ":
                continue
            if not cand_path.is_file():
                continue
            try:
                text = cand_path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if "<" not in text and "label(" not in text:
                continue
            lines = text.splitlines()
            for key in list(remaining):
                marker = f"<{key}>"
                dyn_marker = f'label("{key}")'
                if marker not in text and dyn_marker not in text:
                    continue
                for line_idx, ln in enumerate(lines):
                    if ln.lstrip().startswith("//"):
                        continue
                    if marker in ln or dyn_marker in ln:
                        start_idx = max(0, line_idx - 6)
                        found_supplements[key] = _infer_stub_supplement(
                            key, lines[start_idx:line_idx], ln
                        )
                        remaining.discard(key)
                        break
            if not remaining:
                break
        if not remaining:
            break

    stubs = [(k, found_supplements[k]) for k in candidates if k in found_supplements]
    return stubs, has_citations, target_files


def _build_fast_section_entry(
    fork_entry: Path,
    fork_root: Path,
    mounted_target: Path,
    target_level: int,
    ctx: _FastSectionContext,
) -> tuple[Path, set[Path]]:
    """Write `_fast_section_entry.typ` inside `fork_root` for fast single-section compilation."""
    main_text = fork_entry.read_text(encoding="utf-8", errors="ignore")
    preamble = _extract_main_preamble(main_text)
    bib_calls = _extract_bibliography_calls(main_text)

    extra_local_text = "\n".join(line for _, line in ctx.enclosing_headings)
    stubs, has_citations, target_files = _collect_external_ref_stubs(
        fork_root,
        mounted_target,
        extra_local_text=extra_local_text,
    )

    mounted_rel = _logical_path(mounted_target).relative_to(fork_root)
    rel_escaped = mounted_rel.as_posix().replace("\\", "\\\\").replace('"', '\\"')

    parts: list[str] = []
    if preamble:
        parts.append(preamble)

    if stubs:
        parts.append(
            f'#show ref: it => {{\n'
            f'  if it.element != none and it.element.func() == figure and it.element.kind == "{_FAST_STUB_FIGURE_KIND}" {{\n'
            f'    it.element.supplement\n'
            f'  }} else {{\n'
            f'    it\n'
            f'  }}\n'
            f'}}'
        )

    body_lines: list[str] = []
    for setup_ln in ctx.setup_lines:
        body_lines.append(setup_ln)

    has_h1 = any(lvl == 1 for lvl, _ in ctx.enclosing_headings)
    if has_h1 and ctx.chapter_offset > 0:
        body_lines.append(f"#counter(heading).update({ctx.chapter_offset})")

    for _, h_line in ctx.enclosing_headings:
        body_lines.append(h_line)

    if ctx.section_offset > 0:
        if has_h1:
            body_lines.append(
                f"#counter(heading).update(({ctx.chapter_offset + 1}, {ctx.section_offset}))"
            )
        elif target_level == 1:
            body_lines.append(f"#counter(heading).update({ctx.section_offset})")
        else:
            body_lines.append(f"#counter(heading).update((1, {ctx.section_offset}))")

    if stubs:
        stub_lines = [
            f'  #figure(kind: "{_FAST_STUB_FIGURE_KIND}", supplement: [{supp}], numbering: none)[] <{key}>'
            for key, supp in stubs
        ]
        body_lines.append("#place(top + left, hide[\n" + "\n".join(stub_lines) + "\n])")

    body_lines.append(f'#include "{rel_escaped}"')

    if ctx.book_part_header is not None:
        indented_body = "\n".join(f"  {ln}" if ln else "" for ln in "\n".join(body_lines).splitlines())
        parts.append(f"{ctx.book_part_header}[\n{indented_body}\n]")
    else:
        parts.append("\n".join(body_lines))

    if has_citations and bib_calls:
        parts.extend(bib_calls)

    fast_entry = fork_root / "_fast_section_entry.typ"
    fast_entry.write_text("\n\n".join(parts) + "\n", encoding="utf-8")
    return fast_entry, target_files


def _is_target_file_compile_error(
    err_msg: str,
    fork_root: Path,
    target_files: set[Path],
) -> bool:
    """Return True if a Typst `RenderError` originates cleanly inside `target_files`."""
    target_rel_strs: set[str] = set()
    resolved_targets: set[Path] = set()
    for tf in target_files:
        try:
            target_rel_strs.add(_logical_path(tf).relative_to(fork_root).as_posix())
        except ValueError:
            target_rel_strs.add(tf.name)
        try:
            resolved_targets.add(tf.resolve())
        except OSError:
            pass

    def _diag_matches_target(dp: str) -> bool:
        norm_dp = dp.replace("\\", "/")
        stripped_dp = norm_dp.lstrip("./")
        if norm_dp in target_rel_strs or stripped_dp in target_rel_strs:
            return True
        if any(norm_dp.endswith("/" + rel_s) for rel_s in target_rel_strs):
            return True
        try:
            if Path(dp).resolve() in resolved_targets:
                return True
        except OSError:
            pass
        return False

    diag_paths = [m.group(1) for m in _TYPST_DIAG_PATH_RE.finditer(err_msg)]
    points_to_target = any(_diag_matches_target(dp) for dp in diag_paths)
    if not points_to_target:
        return False

    # If the error is a missing label that actually appears somewhere else in the
    # repo (e.g. dynamically emitted by a cross-chapter macro), allow book fallback.
    missing_labels = _TYPST_MISSING_LABEL_RE.findall(err_msg)
    if missing_labels:
        for dirpath, dirnames, filenames in os.walk(fork_root):
            dirnames[:] = [
                d for d in dirnames if d not in EXCERPT_SKIP_DIRS and not d.startswith(".")
            ]
            cur_dir = Path(dirpath)
            for fname in filenames:
                if fname.startswith(".") or not fname.lower().endswith(".typ"):
                    continue
                cand_path = _logical_path(cur_dir / fname)
                if cand_path in target_files or cand_path.name == "_fast_section_entry.typ":
                    continue
                try:
                    text = cand_path.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                if any(lbl in text for lbl in missing_labels):
                    return False

    return True


def _is_toc_page(lines: Sequence[str]) -> bool:
    non_empty = [ln.strip() for ln in lines if ln.strip()]
    if not non_empty:
        return False
    first_norm = _normalize_heading_text(non_empty[0])
    if first_norm in {"contents", "table of contents"}:
        return True
    leader_lines = sum(1 for ln in non_empty if _TOC_LEADER_RE.search(ln))
    return leader_lines >= 3


def _line_matches_heading(raw_line: str, norm_target: str) -> bool:
    if _TOC_LEADER_RE.search(raw_line):
        return False
    norm = _normalize_heading_text(raw_line)
    if not norm:
        return False
    if norm == norm_target:
        return True
    _, stripped = _strip_numbering_prefix(norm)
    return stripped == norm_target


def find_section_page_range(
    pdf_path: str | Path,
    target_heading: str,
    *,
    target_level: int = 2,
    next_headings: Sequence[str] = (),
    pdftotext_bin: str = "pdftotext",
) -> tuple[int, int, int]:
    """Locate 1-indexed `(start_page, end_page, total_pages)` for a section in a book PDF."""
    pdf = Path(pdf_path).resolve()
    if not pdf.is_file():
        raise RenderError(f"PDF file does not exist: {pdf}")

    try:
        proc = subprocess.run(
            [pdftotext_bin, str(pdf), "-"],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise RenderError(f"pdftotext executable not found: {pdftotext_bin!r}") from exc

    if proc.returncode != 0:
        stderr = (proc.stderr or proc.stdout or "").strip()
        raise RenderError(
            f"pdftotext failed (exit {proc.returncode}) for {pdf}: {stderr}"
        )

    pages = proc.stdout.split("\x0c")
    if pages and not pages[-1].strip():
        pages.pop()
    total_pages = len(pages)
    if total_pages == 0:
        raise RenderError(f"PDF contains no extractable pages: {pdf}")

    norm_target = _normalize_heading_text(target_heading)
    norm_next = {
        _normalize_heading_text(h)
        for h in next_headings
        if _normalize_heading_text(h) and _normalize_heading_text(h) != norm_target
    }

    def _page_has_heading(page_lines: list[str], needle: str) -> bool:
        non_empty = [ln.strip() for ln in page_lines if ln.strip()]
        for ln in non_empty:
            if _line_matches_heading(ln, needle):
                return True
        # Handle headings wrapped across two consecutive lines.
        for a, b in zip(non_empty, non_empty[1:]):
            if _TOC_LEADER_RE.search(a) or _TOC_LEADER_RE.search(b):
                continue
            if _line_matches_heading(f"{a} {b}", needle):
                return True
        return False

    start_page: int | None = None
    for idx, page_text in enumerate(pages, 1):
        lines = page_text.splitlines()
        if _is_toc_page(lines):
            continue
        if _page_has_heading(lines, norm_target):
            start_page = idx
            break

    if start_page is None:
        raise RenderError(
            f"Could not locate section heading {target_heading!r} in compiled PDF {pdf}"
        )

    end_page = total_pages
    for idx in range(start_page + 1, total_pages + 1):
        lines = pages[idx - 1].splitlines()
        if _is_toc_page(lines):
            continue
        non_empty = [ln.strip() for ln in lines if ln.strip()]
        hit_boundary = False

        # 1. Explicit Bibliography / References boundary
        for ln in non_empty[:8]:
            if _TOC_LEADER_RE.search(ln):
                continue
            norm_ln = _normalize_heading_text(ln)
            if norm_ln in {"bibliography", "references"}:
                hit_boundary = True
                break

        # 2. Known subsequent same/higher-level heading from the book's #include tree
        if not hit_boundary and norm_next:
            for candidate in norm_next:
                if _page_has_heading(lines, candidate):
                    hit_boundary = True
                    break

        # 3. General numbered section/chapter header boundary (different from target)
        if not hit_boundary:
            for ln in non_empty[:8]:
                if _TOC_LEADER_RE.search(ln):
                    continue
                norm_ln = _normalize_heading_text(ln)
                m = _NUMBERED_COLON_PREFIX_RE.match(norm_ln)
                if not m:
                    continue
                num_token, rest = m.group(1), m.group(2).strip()
                level = num_token.count(".") + 1
                if (
                    level <= target_level
                    and rest
                    and any(ch.isalpha() for ch in rest)
                    and rest != norm_target
                ):
                    hit_boundary = True
                    break

        if hit_boundary:
            end_page = idx - 1
            break

    return start_page, max(start_page, end_page), total_pages


def slice_pdf_pages(
    input_pdf: str | Path,
    output_pdf: str | Path,
    start_page: int,
    end_page: int,
    *,
    qpdf_bin: str = "qpdf",
) -> Path:
    """Extract 1-indexed inclusive page range `[start_page, end_page]` using `qpdf`."""
    in_pdf = Path(input_pdf).resolve()
    if not in_pdf.is_file():
        raise RenderError(f"Input PDF does not exist: {in_pdf}")
    if start_page < 1 or end_page < start_page:
        raise RenderError(f"Invalid PDF page range: {start_page}-{end_page}")

    out_pdf = Path(output_pdf).resolve()
    out_pdf.parent.mkdir(parents=True, exist_ok=True)

    cmd = [
        qpdf_bin,
        "--empty",
        "--pages",
        str(in_pdf),
        f"{start_page}-{end_page}",
        "--",
        str(out_pdf),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except FileNotFoundError as exc:
        raise RenderError(f"qpdf executable not found: {qpdf_bin!r}") from exc

    # qpdf exits 0 on clean success and 3 on success with warnings.
    if proc.returncode not in (0, 3) or not out_pdf.is_file():
        stderr = (proc.stderr or proc.stdout or "").strip()
        raise RenderError(
            f"qpdf failed (exit {proc.returncode}) slicing {in_pdf} "
            f"pages {start_page}-{end_page}: {stderr}"
        )
    return out_pdf


def _sha256_file(path: Path, *, max_bytes: int | None = None) -> str:
    """Compute SHA-256 of a file incrementally, enforcing max_bytes before reading."""
    if max_bytes is not None:
        st = path.stat()
        if st.st_size > max_bytes:
            raise RenderError(f"Compiled dependency exceeds size limit ({max_bytes} bytes): {path.name}")
    hasher = hashlib.sha256()
    total = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise RenderError(f"Compiled dependency exceeds size limit ({max_bytes} bytes): {path.name}")
            hasher.update(chunk)
    return hasher.hexdigest()


def _typst_package_roots() -> list[tuple[str, Path]]:
    """Return Typst's package cache and local package roots in resolution priority order."""
    roots: list[tuple[str, Path]] = []
    seen: set[Path] = set()

    def _add(prefix: str, candidate: Path) -> None:
        try:
            resolved = candidate.expanduser().resolve()
        except OSError:
            return
        if resolved in seen or not resolved.is_dir():
            return
        seen.add(resolved)
        roots.append((prefix, resolved))

    env_cache = os.environ.get("TYPST_PACKAGE_CACHE_PATH", "").strip()
    if env_cache:
        _add("@package-cache", Path(env_cache))
    xdg_cache = os.environ.get("XDG_CACHE_HOME", "").strip()
    if xdg_cache:
        _add("@package-cache", Path(xdg_cache) / "typst" / "packages")
    _add("@package-cache", Path.home() / "Library" / "Caches" / "typst" / "packages")
    _add("@package-cache", Path.home() / ".cache" / "typst" / "packages")

    env_local = os.environ.get("TYPST_PACKAGE_PATH", "").strip()
    if env_local:
        _add("@package-local", Path(env_local))
    xdg_data = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg_data:
        _add("@package-local", Path(xdg_data) / "typst" / "packages")
    _add("@package-local", Path.home() / "Library" / "Application Support" / "typst" / "packages")
    _add("@package-local", Path.home() / ".local" / "share" / "typst" / "packages")
    return roots


def _classify_compiled_dependency(
    dep: Path,
    *,
    fork_resolved: Path,
    repo_resolved: Path,
    package_roots: Sequence[tuple[str, Path]],
    strict: bool,
) -> list[tuple[str, str | None]]:
    """Map a Typst --deps path to verified project-relative or package-relative key(s).

    Each item is `(key, fixed_value)`. When `fixed_value` is `None`, the caller hashes `dep`'s
    contents. For intra-repo symlinks, returns BOTH the canonical target file entry and an
    explicit `symlink-><target>` binding on the logical path so later symlink retargeting is
    caught even if the previous target file's bytes remain unchanged.
    """
    try:
        rel = dep.relative_to(fork_resolved)
    except ValueError:
        rel = None
    if rel is not None:
        orig = repo_resolved / rel
        if orig.exists() or orig.is_symlink():
            try:
                orig_resolved = orig.resolve(strict=True)
            except OSError as exc:
                raise RenderError(f"Compiled dependency is unreadable: {rel.as_posix()}") from exc
            if not orig_resolved.is_relative_to(repo_resolved):
                raise RenderError(f"Compiled dependency escapes project root via symlink: {rel.as_posix()}")
            canon_rel = orig_resolved.relative_to(repo_resolved).as_posix()
            if orig.is_symlink() or canon_rel != rel.as_posix():
                return [(canon_rel, None), (rel.as_posix(), f"symlink->{canon_rel}")]
            return [(canon_rel, None)]
        return [(rel.as_posix(), None)]

    try:
        rel_repo = dep.relative_to(repo_resolved)
    except ValueError:
        rel_repo = None
    if rel_repo is not None:
        return [(rel_repo.as_posix(), None)]

    for prefix, pkg_root in package_roots:
        try:
            rel_pkg = dep.relative_to(pkg_root)
        except ValueError:
            continue
        if len(rel_pkg.parts) >= 4 and ".." not in rel_pkg.parts:
            return [(f"{prefix}/{rel_pkg.as_posix()}", None)]

    if strict:
        raise RenderError(f"Compiled dependency escapes project root: {dep}")
    return []


def _publish_pdf_atomic(staged_pdf: Path, dest_pdf: Path) -> None:
    """Atomically publish a verified staged PDF to dest_pdf without leaving partial outputs."""
    dest_pdf.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest_pdf.name}.", suffix=".tmp", dir=str(dest_pdf.parent))
    tmp_path = Path(tmp_name)
    try:
        os.close(fd)
        shutil.copyfile(staged_pdf, tmp_path)
        os.replace(tmp_path, dest_pdf)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


_TYPST_CODE_KEYWORDS = frozenset(
    {"let", "set", "show", "import", "include", "if", "for", "while", "return", "break", "continue"}
)


def _skip_typst_markup_block(source: str, pos: int) -> int:
    """Skip a bracketed Typst markup block `[...]` where `"` is a smart quote, not a code string."""
    n = len(source)
    if pos >= n or source[pos] != "[":
        return pos
    i = pos + 1
    depth = 1
    while i < n and depth > 0:
        ch = source[i]
        if ch == "\\":
            i += 2
        elif source.startswith("/*", i):
            i = skip_block_comment(source, i)
        elif source.startswith("//", i):
            i = skip_line_comment(source, i)
        elif ch == "`":
            i = skip_raw_text(source, i)
        elif ch == "[":
            depth += 1
            i += 1
        elif ch == "]":
            depth -= 1
            i += 1
        elif ch == "#":
            i = _skip_typst_code_expr(source, i)
        else:
            i += 1
    return i


def _skip_typst_code_delimited(source: str, pos: int) -> int:
    """Skip a balanced `(...)` or `{...}` Typst code group, respecting strings, comments, raw, and `[...]`."""
    n = len(source)
    if pos >= n or source[pos] not in ("(", "{"):
        return pos
    close_ch = ")" if source[pos] == "(" else "}"
    i = pos + 1
    while i < n:
        ch = source[i]
        if source.startswith("/*", i):
            i = skip_block_comment(source, i)
        elif source.startswith("//", i):
            i = skip_line_comment(source, i)
        elif ch == "`":
            i = skip_raw_text(source, i)
        elif ch == '"':
            i = skip_string(source, i)
        elif ch == "[":
            i = _skip_typst_markup_block(source, i)
        elif ch in ("(", "{"):
            i = _skip_typst_code_delimited(source, i)
        elif ch == close_ch:
            return i + 1
        else:
            i += 1
    return n


def _skip_typst_code_expr(source: str, pos: int) -> int:
    """Skip a `#...` Typst code expression starting at `pos`."""
    n = len(source)
    if pos >= n or source[pos] != "#":
        return pos
    i = pos + 1
    if i >= n:
        return i
    if source[i] in ("(", "{"):
        return _skip_typst_code_delimited(source, i)
    if source[i] == "[":
        return _skip_typst_markup_block(source, i)

    ident_match = re.match(r"[A-Za-z_][A-Za-z0-9_-]*", source[i:])
    if ident_match is None:
        return i + 1
    word = ident_match.group(0)
    i += len(word)

    if word in _TYPST_CODE_KEYWORDS:
        while i < n:
            ch = source[i]
            if source.startswith("/*", i):
                i = skip_block_comment(source, i)
            elif source.startswith("//", i):
                i = skip_line_comment(source, i)
            elif ch == "`":
                i = skip_raw_text(source, i)
            elif ch == '"':
                i = skip_string(source, i)
            elif ch == "[":
                i = _skip_typst_markup_block(source, i)
            elif ch in ("(", "{"):
                i = _skip_typst_code_delimited(source, i)
            elif ch == ";":
                return i + 1
            elif ch == "\n":
                return i + 1
            else:
                i += 1
        return n

    # Function call or field access chain: #foo.bar(...)[...]
    while i < n:
        ch = source[i]
        if ch == ".":
            m = re.match(r"\.[A-Za-z_][A-Za-z0-9_-]*", source[i:])
            if m is None:
                break
            i += len(m.group(0))
        elif ch in ("(", "{"):
            i = _skip_typst_code_delimited(source, i)
        elif ch == "[":
            i = _skip_typst_markup_block(source, i)
        else:
            break
    return i


def _mark_target_includes(
    fork: Path,
    mounted: Path,
    *,
    entry: Path,
    original_hashes: dict[Path, str] | None = None,
) -> tuple[str, list[tuple[Path, str]], bool]:
    """Mark the candidate's literal markup include without changing its source bytes."""
    marker = "math-excerpt-" + uuid4().hex
    include_line = re.compile(r'^([ \t]*)#include[ \t]+"([^"\r\n]+)"([ \t]*(?://[^\r\n]*)?\r?)$', re.M)
    marked_sites: list[tuple[Path, str]] = []
    ends_book = False

    for path in fork.rglob("*"):
        if path == mounted or path.suffix.lower() != ".typ" or not path.is_file():
            continue

        raw_bytes = path.read_bytes()
        source = raw_bytes.decode("utf-8", errors="surrogateescape")
        edits = []
        n = len(source)
        i = 0
        line_start = True
        while i < n:
            ch = source[i]
            if ch == "\\":
                line_start = False
                i += 2
            elif source.startswith("/*", i):
                end_c = skip_block_comment(source, i)
                if "\n" in source[i:end_c]:
                    line_start = False
                i = end_c
            elif source.startswith("//", i):
                i = skip_line_comment(source, i)
                line_start = True
            elif ch == "`":
                i = skip_raw_text(source, i)
                line_start = False
            elif ch == "\n":
                i += 1
                line_start = True
            elif ch in (" ", "\t", "\r"):
                i += 1
            elif ch == "#":
                if line_start:
                    # Back up to start of line to capture leading indentation.
                    bol = source.rfind("\n", 0, i) + 1
                    m = include_line.match(source, bol)
                    if m is not None and m.start() == bol:
                        indent, name, suffix = m.groups()
                        included = fork / name.lstrip("/") if name.startswith("/") else path.parent / name
                        if _logical_path(included) == mounted:
                            start = f'(context [#metadata(here().page()) <{marker}-start>])'
                            end = f'(context [#metadata(here().page()) <{marker}-end>])'
                            # At the end of the entry Typst already drains pending floats.
                            # An explicit flush after an included #set page can instead
                            # start an empty page with the enclosing page style.
                            terminal = path == entry and not source[m.end():].strip()
                            ends_book |= terminal
                            flush = "" if terminal else " + place.flush()"
                            edits.append((
                                m.start(),
                                m.end(),
                                f'{indent}#({start} + (include "{name}"){flush} + {end}){suffix}',
                            ))
                            marked_sites.append((path, name))
                        i = m.end()
                        line_start = False
                        continue
                i = _skip_typst_code_expr(source, i)
                line_start = (i > 0 and source[i - 1] == "\n")
            else:
                # In Typst markup mode, `"` is a smart quote, never a code string delimiter.
                line_start = False
                i += 1

        marked = source
        for start, end, replacement in reversed(edits):
            marked = marked[:start] + replacement + marked[end:]
        if marked != source:
            if original_hashes is not None:
                original_hashes[path.resolve()] = hashlib.sha256(raw_bytes).hexdigest()
            # Replace only the fork copy. A copied source can retain read-only permissions.
            path.unlink()
            path.write_bytes(marked.encode("utf-8", errors="surrogateescape"))
    return marker, marked_sites, ends_book


def _verify_single_rendered_inclusion(
    entry: Path,
    fork: Path,
    mounted: Path,
    marker: str,
    marked_sites: Sequence[tuple[Path, str]],
    *,
    repo_root: Path,
    orig_target_paths: Sequence[Path],
    themes_inputs: Sequence[Mapping[str, str] | None],
    font_paths: Sequence[str | Path],
    typst_bin: str,
    timestamp: int | None,
    work_root: Path,
) -> None:
    """Confirm the mounted target is read and rendered ONLY via the single marked excerpt include.

    1. Clone `mounted` under a unique sibling name with head & tail probes, and redirect ONLY
       the marked literal include site(s) to that clone.
    2. Compile with `--deps - --deps-format json`: if `mounted` still appears in Typst's inputs
       (via any partial slice `.children.first()`, `read()`, `eval()`, `#box[...]`, etc.), fail
       closed immediately.
    3. Query `<start>`, `<head>`, `<tail>`, `<end>` markers: require exact 4-marker sequence with
       monotonic pages so even duplicated wrapper includes or loops fail closed.
    """
    if not marked_sites:
        raise RenderError(
            "Compiled entry did not include the target exactly once as a rendered literal markup include."
        )
    original_bytes = mounted.read_bytes()
    head_probe = f"#context [#metadata(here().page()) <{marker}-head>]\n".encode("utf-8")
    tail_probe = f"\n#context [#metadata(here().page()) <{marker}-tail>]\n".encode("utf-8")
    if original_bytes.startswith(b"\xef\xbb\xbf"):
        clone_bytes = b"\xef\xbb\xbf" + head_probe + original_bytes[3:] + tail_probe
    else:
        clone_bytes = head_probe + original_bytes + tail_probe

    clone_path = mounted.with_name(f".__math_linter_single_{marker}.typ")
    clone_path.write_bytes(clone_bytes)
    clone_resolved = clone_path.resolve()
    mounted_resolved = mounted.resolve()
    fork_resolved = fork.resolve()

    saved_includers: dict[Path, bytes] = {}
    try:
        for includer_path, raw_name in marked_sites:
            if includer_path not in saved_includers:
                saved_includers[includer_path] = includer_path.read_bytes()
            text = includer_path.read_bytes().decode("utf-8", errors="surrogateescape")
            if raw_name.startswith("/"):
                clone_ref = "/" + clone_path.relative_to(fork_resolved).as_posix()
            else:
                clone_ref = os.path.relpath(clone_path, includer_path.parent).replace(os.sep, "/")
            old_frag = f'<{marker}-start>]) + (include "{raw_name}")'
            new_frag = f'<{marker}-start>]) + (include "{clone_ref}")'
            updated = text.replace(old_frag, new_frag)
            includer_path.unlink()
            includer_path.write_bytes(updated.encode("utf-8", errors="surrogateescape"))

        expected_labels = [
            f"<{marker}-start>",
            f"<{marker}-head>",
            f"<{marker}-tail>",
            f"<{marker}-end>",
        ]
        selector = (
            f"selector(<{marker}-start>)"
            f".or(<{marker}-head>)"
            f".or(<{marker}-tail>)"
            f".or(<{marker}-end>)"
        )
        for idx, sys_inputs in enumerate(themes_inputs):
            probe_deps: list[Path] = []
            compile_typst_to_pdf(
                entry,
                work_root / f"verify_single_{idx}.pdf",
                repo_root=fork,
                font_paths=font_paths,
                sys_inputs=sys_inputs,
                typst_bin=typst_bin,
                required_input=clone_path,
                creation_timestamp=timestamp,
                dependencies_out=probe_deps,
            )
            if clone_resolved not in probe_deps or mounted_resolved in probe_deps:
                raise RenderError(
                    "Compiled entry rendered the target outside or beyond the single verified excerpt include."
                )
            if orig_target_paths:
                repo_resolved = repo_root.resolve()
                for dep in probe_deps:
                    if dep == clone_resolved:
                        continue
                    try:
                        rel_dep = dep.relative_to(fork_resolved)
                    except ValueError:
                        continue
                    orig_dep = repo_resolved / rel_dep
                    if orig_dep.exists() or orig_dep.is_symlink():
                        try:
                            if orig_dep.resolve(strict=True) in orig_target_paths:
                                raise RenderError(
                                    "Compiled entry rendered the target outside or beyond the single verified excerpt include."
                                )
                        except OSError:
                            continue

            cmd = [
                typst_bin,
                "query",
                *_typst_layout_args(entry, fork, font_paths, sys_inputs, timestamp),
                str(entry),
                selector,
            ]
            try:
                query = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=60)
                items = json.loads(query.stdout)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                raise RenderError("Cannot verify single inclusion of the candidate across all Typst forms.") from exc
            if (
                not isinstance(items, list)
                or len(items) != 4
                or [item.get("label") if isinstance(item, dict) else None for item in items] != expected_labels
                or any(type(item.get("value")) is not int for item in items)
                or not (items[0]["value"] <= items[1]["value"] <= items[2]["value"] <= items[3]["value"])
            ):
                raise RenderError(
                    "Compiled entry rendered the target outside or beyond the single verified excerpt include."
                )
    finally:
        for includer_path, orig in saved_includers.items():
            try:
                includer_path.unlink(missing_ok=True)
                includer_path.write_bytes(orig)
            except OSError:
                pass
        try:
            clone_path.unlink(missing_ok=True)
        except OSError:
            pass


def _verified_page_range(
    entry, fork, marker, full_pdf, *, sys_inputs, font_paths, typst_bin, qpdf_bin, timestamp,
):
    """Find both ends of the laid-out candidate in this theme, or fail closed."""
    try:
        count = subprocess.run([qpdf_bin, "--show-npages", str(full_pdf)],
                               capture_output=True, text=True, check=True, timeout=60)
        total = int(count.stdout)
        if marker is None:
            return 1, total, total  # The candidate is the book entry itself.
        selector = f"selector(<{marker}-start>).or(<{marker}-end>)"
        cmd = [typst_bin, "query", *_typst_layout_args(entry, fork, font_paths, sys_inputs, timestamp),
               "--field", "value", str(entry), selector]
        query = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=60)
        pages = json.loads(query.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise RenderError("Cannot verify the candidate's rendered page range.") from exc
    if (not isinstance(pages, list) or len(pages) != 2
            or any(type(page) is not int for page in pages)
            or not 1 <= pages[0] <= pages[1] <= total):
        raise RenderError("Compiled entry did not include the target exactly once "
                          "as a rendered literal markup include.")
    return pages[0], pages[1], total


def render_section_excerpt(
    target_path: str | Path,
    repo_root: str | Path,
    *,
    replace_relpath: str | Path | None = None,
    output_pdf: str | Path | None = None,
    output_dark_pdf: str | Path | None = None,
    theme: Literal["light", "dark", "both"] = "light",
    compile_mode: Literal["auto", "section", "book"] = "auto",
    entry_file: str = "main.typ",
    font_paths: Sequence[str | Path] = (),
    dpi: int = 150,
    verify_input: bool = False,
    verify_single_include: bool = False,
    include_page_images: bool = True,
    include_pdf_base64: bool = False,
    max_pages: int | None = None,
    typst_bin: str = "typst",
    pdftotext_bin: str = "pdftotext",
    qpdf_bin: str = "qpdf",
    pdftoppm_bin: str = "pdftoppm",
) -> RenderedArtifact:
    """Fork Typst sources, swap `target_path`, compile section/book, and slice section pages.

    The lightweight symlinked source fork and intermediate PDF(s) are created inside
    a temporary working directory that is discarded immediately before returning.
    With `compile_mode='auto'` (default), multi-chapter or large books compile a
    lightweight synthetic single-section entry first and fall back cleanly to full-book
    compilation if synthetic compilation fails outside the target file.
    """
    if theme not in ("light", "dark", "both"):
        raise RenderError(f"Unsupported theme {theme!r}; expected 'light', 'dark', or 'both'.")
    if compile_mode not in ("auto", "section", "book"):
        raise RenderError(
            f"Unsupported compile_mode {compile_mode!r}; expected 'auto', 'section', or 'book'."
        )
    if verify_single_include and compile_mode != "book":
        raise RenderError("verify_single_include requires compile_mode='book'.")

    target = Path(target_path).resolve()
    repo = Path(repo_root).resolve()
    if not (repo / entry_file).is_file():
        raise RenderError(f"Entry Typst file not found in repo_root: {repo / entry_file}")

    target_level, target_heading = extract_section_heading(target)
    verify_deps = verify_input or verify_single_include
    cover_file = verify_single_include
    timestamp = int(time.time()) if cover_file else None
    package_roots = _typst_package_roots() if verify_deps else ()

    need_artifact_temp = include_page_images or (
        output_pdf is None and (theme != "dark" or output_dark_pdf is None)
    )
    artifact_temp_dir: tempfile.TemporaryDirectory[str] | None = (
        tempfile.TemporaryDirectory(prefix="math_agent_linter_excerpt_")
        if need_artifact_temp
        else None
    )

    try:
        with tempfile.TemporaryDirectory(prefix="math_agent_linter_fork_") as work_dir:
            work_root = Path(work_dir)
            fork_root, mounted_target = fork_typst_sources(
                repo,
                work_root / "fork",
                target_path=target,
                replace_relpath=replace_relpath,
                copy_sources=cover_file,
            )
            fork_entry = fork_root / entry_file
            assert mounted_target is not None

            next_headings: list[str] = []
            if not cover_file:
                # Determine subsequent same/higher-level headings from the forked book tree.
                book_headings = _collect_book_headings(fork_entry, fork_root)
                norm_target = _normalize_heading_text(target_heading)
                target_idx: int | None = None
                mounted_logical = _logical_path(mounted_target)
                for i, (lvl, title, src_p) in enumerate(book_headings):
                    if (
                        _logical_path(src_p) == mounted_logical
                        and lvl == target_level
                        and _normalize_heading_text(title) == norm_target
                    ):
                        target_idx = i
                        break
                if target_idx is None:
                    for i, (lvl, title, _) in enumerate(book_headings):
                        if lvl == target_level and _normalize_heading_text(title) == norm_target:
                            target_idx = i
                            break

                if target_idx is not None:
                    for lvl, title, _ in book_headings[target_idx + 1 :]:
                        if lvl <= target_level:
                            next_headings.append(title)

            light_out: Path | None = None
            dark_out: Path | None = None
            if theme == "light":
                light_out = (
                    Path(output_pdf).resolve()
                    if output_pdf is not None
                    else Path(artifact_temp_dir.name) / "excerpt.pdf"  # type: ignore[union-attr]
                )
            elif theme == "dark":
                chosen_dark = output_dark_pdf if output_dark_pdf is not None else output_pdf
                dark_out = (
                    Path(chosen_dark).resolve()
                    if chosen_dark is not None
                    else Path(artifact_temp_dir.name) / "excerpt_dark.pdf"  # type: ignore[union-attr]
                )
            else:  # theme == "both"
                light_out = (
                    Path(output_pdf).resolve()
                    if output_pdf is not None
                    else Path(artifact_temp_dir.name) / "excerpt.pdf"  # type: ignore[union-attr]
                )
                if output_dark_pdf is not None:
                    dark_out = Path(output_dark_pdf).resolve()
                elif output_pdf is not None:
                    dark_out = light_out.with_name(
                        f"{light_out.stem}_dark{light_out.suffix}"
                    )
                else:
                    dark_out = Path(artifact_temp_dir.name) / "excerpt_dark.pdf"  # type: ignore[union-attr]

            resolved_range: tuple[int, int] | None = None
            dark_range: tuple[int, int] | None = None
            dark_total: int | None = None
            total_book_pages: int | None = None
            compile_mode_used: Literal["section", "book"] = "book"
            compiled_inputs: dict[str, str] | None = {} if verify_deps else None

            def _compile_and_slice(
                compile_entry: Path,
                *,
                is_section_mode: bool,
            ) -> tuple[tuple[int, int] | None, int | None]:
                nonlocal dark_range, dark_total
                # Typst requires the entry file argument itself to be physically inside
                # `--root` (not a symlink pointing outside `fork_root`).
                if compile_entry.is_symlink():
                    src_entry = compile_entry.resolve()
                    compile_entry.unlink()
                    shutil.copy2(src_entry, compile_entry)

                original_hashes: dict[Path, str] = {}
                marker = None
                ends_book = False
                marked_sites: list[tuple[Path, str]] = []
                if cover_file and mounted_target != compile_entry:
                    marker, marked_sites, ends_book = _mark_target_includes(
                        fork_root, mounted_target, entry=compile_entry, original_hashes=original_hashes
                    )
                prefix = "section" if is_section_mode else "book"
                slice_next_headings: Sequence[str] = () if is_section_mode else next_headings
                local_range: tuple[int, int] | None = None
                local_total: int | None = None
                fork_resolved = fork_root.resolve()
                mounted_resolved = mounted_target.resolve()

                def _compile_theme(
                    theme_tag: Literal["light", "dark"],
                    staged_pdf: Path,
                    sys_inputs: Mapping[str, str] | None,
                ) -> tuple[int, int, int, dict[str, str]]:
                    deps: list[Path] = []
                    full_pdf = compile_typst_to_pdf(
                        compile_entry,
                        work_root / f"{prefix}_{theme_tag}.pdf",
                        repo_root=fork_root,
                        font_paths=font_paths,
                        sys_inputs=sys_inputs,
                        typst_bin=typst_bin,
                        **({"required_input": mounted_target, "dependencies_out": deps} if verify_deps else {}),
                        **({"creation_timestamp": timestamp} if cover_file else {}),
                    )
                    theme_deps: dict[str, str] = {}
                    if verify_deps:
                        for dep in deps:
                            if dep == mounted_resolved:
                                continue
                            entries = _classify_compiled_dependency(
                                dep,
                                fork_resolved=fork_resolved,
                                repo_resolved=repo,
                                package_roots=package_roots,
                                strict=cover_file,
                            )
                            if not entries:
                                continue
                            content_sha = (
                                original_hashes[dep]
                                if dep in original_hashes
                                else _sha256_file(dep, max_bytes=(16 << 20) if cover_file else None)
                            )
                            for rel_key, fixed_val in entries:
                                val = content_sha if fixed_val is None else fixed_val
                                prev = theme_deps.get(rel_key)
                                if prev is not None and prev != val:
                                    raise RenderError(f"Conflicting compiled dependency entry: {rel_key}")
                                theme_deps[rel_key] = val
                    if cover_file:
                        sp, ep, tp = _verified_page_range(
                            compile_entry, fork_root, marker, full_pdf, sys_inputs=sys_inputs,
                            font_paths=font_paths, typst_bin=typst_bin, qpdf_bin=qpdf_bin,
                            timestamp=timestamp,
                        )
                        if ends_book:
                            # The final float can land after the closing metadata marker.
                            ep = tp
                    else:
                        sp, ep, tp = find_section_page_range(
                            full_pdf,
                            target_heading,
                            target_level=target_level,
                            next_headings=slice_next_headings,
                            pdftotext_bin=pdftotext_bin,
                        )
                    slice_pdf_pages(
                        full_pdf,
                        staged_pdf,
                        sp,
                        ep,
                        qpdf_bin=qpdf_bin,
                    )
                    return sp, ep, tp, theme_deps

                def _merge_deps(theme_deps: dict[str, str]) -> None:
                    if compiled_inputs is None:
                        return
                    for rel, sha in theme_deps.items():
                        prev = compiled_inputs.get(rel)
                        if prev is not None and prev != sha:
                            raise RenderError(f"Compiled dependency changed across themes: {rel}")
                        compiled_inputs[rel] = sha

                compiled_theme_inputs: list[Mapping[str, str] | None] = []
                staged_outputs: list[tuple[Path, Path]] = []
                if light_out is not None and dark_out is not None:
                    staged_light = work_root / f"{prefix}_excerpt_light.pdf"
                    staged_dark = work_root / f"{prefix}_excerpt_dark.pdf"
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        f_light = pool.submit(_compile_theme, "light", staged_light, None)
                        f_dark = pool.submit(_compile_theme, "dark", staged_dark, {"theme": "dark"})
                        light_exc: Exception | None = None
                        dark_exc: Exception | None = None
                        light_res: tuple[int, int, int, dict[str, str]] | None = None
                        dark_res: tuple[int, int, int, dict[str, str]] | None = None
                        try:
                            light_res = f_light.result()
                        except Exception as exc:
                            light_exc = exc
                        try:
                            dark_res = f_dark.result()
                        except Exception as exc:
                            dark_exc = exc
                        if light_exc is not None:
                            raise light_exc
                        if dark_exc is not None:
                            raise dark_exc
                    assert light_res is not None and dark_res is not None
                    start_p, end_p, total_p, light_deps = light_res
                    d_start, d_end = dark_res[:2]
                    dark_range = (1, d_end - d_start + 1) if is_section_mode else (d_start, d_end)
                    dark_total = None if is_section_mode else dark_res[2]
                    _merge_deps(light_deps)
                    _merge_deps(dark_res[3])
                    compiled_theme_inputs = [None, {"theme": "dark"}]
                    staged_outputs = [(staged_light, light_out), (staged_dark, dark_out)]
                    if is_section_mode:
                        local_range = (1, end_p - start_p + 1)
                        local_total = None
                    else:
                        local_range = (start_p, end_p)
                        local_total = total_p
                elif light_out is not None:
                    staged_light = work_root / f"{prefix}_excerpt_light.pdf"
                    start_p, end_p, total_p, light_deps = _compile_theme("light", staged_light, None)
                    _merge_deps(light_deps)
                    compiled_theme_inputs = [None]
                    staged_outputs = [(staged_light, light_out)]
                    if is_section_mode:
                        local_range = (1, end_p - start_p + 1)
                        local_total = None
                    else:
                        local_range = (start_p, end_p)
                        local_total = total_p
                elif dark_out is not None:
                    staged_dark = work_root / f"{prefix}_excerpt_dark.pdf"
                    d_start, d_end, d_total, dark_deps = _compile_theme("dark", staged_dark, {"theme": "dark"})
                    _merge_deps(dark_deps)
                    compiled_theme_inputs = [{"theme": "dark"}]
                    staged_outputs = [(staged_dark, dark_out)]
                    if is_section_mode:
                        local_range = (1, d_end - d_start + 1)
                        local_total = None
                    else:
                        local_range = (d_start, d_end)
                        local_total = d_total

                if cover_file and marker is not None:
                    orig_targets: list[Path] = []
                    try:
                        mounted_rel = mounted_resolved.relative_to(fork_resolved)
                    except ValueError:
                        mounted_rel = None
                    if mounted_rel is not None:
                        orig_at_mount = repo / mounted_rel
                        if orig_at_mount.exists() or orig_at_mount.is_symlink():
                            try:
                                orig_targets.append(orig_at_mount.resolve(strict=True))
                            except OSError:
                                pass
                    if target.is_relative_to(repo) and target not in orig_targets:
                        orig_targets.append(target)
                    _verify_single_rendered_inclusion(
                        compile_entry,
                        fork_root,
                        mounted_target,
                        marker,
                        marked_sites,
                        repo_root=repo,
                        orig_target_paths=orig_targets,
                        themes_inputs=compiled_theme_inputs,
                        font_paths=font_paths,
                        typst_bin=typst_bin,
                        timestamp=timestamp,
                        work_root=work_root,
                    )

                for staged_pdf, dest_pdf in staged_outputs:
                    _publish_pdf_atomic(staged_pdf, dest_pdf)

                return local_range, local_total

            if compile_mode == "book":
                resolved_range, total_book_pages = _compile_and_slice(
                    fork_entry, is_section_mode=False
                )
                compile_mode_used = "book"
            else:
                sec_ctx = _analyze_book_target_context(
                    fork_entry, fork_root, mounted_target, target_level
                )
                try_fast = compile_mode == "section" or _should_use_fast_section_compile(sec_ctx)
                if try_fast:
                    fast_entry, target_files = _build_fast_section_entry(
                        fork_entry,
                        fork_root,
                        mounted_target,
                        target_level,
                        sec_ctx,
                    )
                    try:
                        resolved_range, total_book_pages = _compile_and_slice(
                            fast_entry, is_section_mode=True
                        )
                        compile_mode_used = "section"
                    except RenderError as exc:
                        if compile_mode == "section" or _is_target_file_compile_error(
                            str(exc), fork_root, target_files
                        ):
                            raise
                        # Each attempt stages its PDFs under work_root. The
                        # destinations may still contain the user's last good copy.
                        resolved_range, total_book_pages = _compile_and_slice(
                            fork_entry, is_section_mode=False
                        )
                        compile_mode_used = "book"
                else:
                    resolved_range, total_book_pages = _compile_and_slice(
                        fork_entry, is_section_mode=False
                    )
                    compile_mode_used = "book"

        primary_pdf = light_out if light_out is not None else dark_out
        assert primary_pdf is not None

        page_paths: list[Path] = []
        page_b64: list[str] = []
        dark_page_paths: list[Path] = []
        dark_page_b64: list[str] = []
        dark_page_texts: list[str] = []

        def _rasterize_and_encode(pdf_file: Path, out_dir: Path, img_prefix: str) -> tuple[list[Path], list[str]]:
            paths = pdf_to_png_pages(
                pdf_file,
                out_dir,
                dpi=dpi,
                prefix=img_prefix,
                pdftoppm_bin=pdftoppm_bin,
            )
            if max_pages is not None and max_pages > 0:
                paths = paths[:max_pages]
            return paths, [encode_file_base64(p) for p in paths]

        if include_page_images:
            assert artifact_temp_dir is not None
            has_dark_pngs = theme == "both" and dark_out is not None and dark_out.is_file()
            workers = 4 if has_dark_pngs else 2
            with ThreadPoolExecutor(max_workers=workers) as pool:
                f_texts = pool.submit(
                    extract_pdf_page_texts,
                    primary_pdf,
                    max_pages=max_pages,
                    pdftotext_bin=pdftotext_bin,
                )
                f_light_imgs = pool.submit(
                    _rasterize_and_encode,
                    primary_pdf,
                    Path(artifact_temp_dir.name) / "pages",
                    "page",
                )
                f_dark_imgs = (
                    pool.submit(
                        _rasterize_and_encode,
                        dark_out,
                        Path(artifact_temp_dir.name) / "pages_dark",
                        "dark_page",
                    )
                    if has_dark_pngs and dark_out is not None
                    else None
                )
                f_dark_texts = (
                    pool.submit(
                        extract_pdf_page_texts, dark_out,
                        max_pages=max_pages, pdftotext_bin=pdftotext_bin,
                    )
                    if has_dark_pngs and dark_out is not None
                    else None
                )
                page_texts = f_texts.result()
                if f_dark_texts is not None:
                    dark_page_texts = f_dark_texts.result()
                page_paths, page_b64 = f_light_imgs.result()
                if f_dark_imgs is not None:
                    dark_page_paths, dark_page_b64 = f_dark_imgs.result()
        else:
            page_texts = extract_pdf_page_texts(
                primary_pdf,
                max_pages=max_pages,
                pdftotext_bin=pdftotext_bin,
            )

        pdf_b64 = (
            encode_file_base64(primary_pdf)
            if (include_pdf_base64 or (not include_page_images and output_pdf is None and output_dark_pdf is None))
            else None
        )

        return RenderedArtifact(
            pdf_path=primary_pdf,
            dark_pdf_path=dark_out,
            page_image_paths=page_paths,
            pdf_base64=pdf_b64,
            page_images_base64=page_b64,
            dark_page_image_paths=dark_page_paths,
            dark_page_images_base64=dark_page_b64,
            page_texts=page_texts,
            dark_page_texts=dark_page_texts,
            dark_page_range=dark_range,
            dark_total_book_pages=dark_total,
            page_range=resolved_range,
            total_book_pages=total_book_pages,
            section_heading=target_heading,
            theme=theme,
            compile_mode_used=compile_mode_used,
            compiled_inputs=dict(sorted(compiled_inputs.items())) if compiled_inputs is not None else None,
            _temp_dir=artifact_temp_dir,
        )
    except Exception:
        if artifact_temp_dir is not None:
            artifact_temp_dir.cleanup()
        raise


__all__ = [
    "EXCERPT_SKIP_DIRS",
    "EXCERPT_SOURCE_EXTENSIONS",
    "RenderError",
    "RenderedArtifact",
    "build_rendered_page_index",
    "compile_typst_to_pdf",
    "discover_font_paths",
    "encode_file_base64",
    "extract_pdf_page_texts",
    "extract_section_heading",
    "find_section_page_range",
    "fork_typst_sources",
    "load_pdf_as_artifact",
    "map_blocks_to_excerpt_pages",
    "pdf_to_png_pages",
    "render_section_excerpt",
    "render_typst_document",
    "slice_pdf_pages",
]
