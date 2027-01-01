"""Command-line interface for math-agent-linter (`section-check`, `reader-check`, `document-check`, `render-excerpt`, `extract-flow`)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from math_agent_linter.catalog import build_questions
from math_agent_linter.engine import (
    DEFAULT_AGY_EFFORT,
    DEFAULT_AGY_MODEL,
    DEFAULT_AGY_TIMEOUT_SEC,
    DEFAULT_FLOW_BATCH_SIZE,
    DEFAULT_GENAI_MODEL,
    DEFAULT_MAX_BATCH_CHARS,
    AgyFlowBackend,
    DecisionClient,
    FlowExtractionError,
    GenAIFlowBackend,
    MockGenAIClient,
    RenderError,
    RenderedArtifact,
    evaluate_document,
    extract_chapter_flow,
    extract_section_heading,
    render_section_excerpt,
    render_typst_document,
)
from math_agent_linter.engine.cache import resolve_decision_cache
from math_agent_linter.engine.renderer import CandidateCompileError
from math_agent_linter.lexicon import (
    check_lexicon_deterministically,
    discover_lexicon_path,
    load_project_lexicon,
)
from math_agent_linter.math_wiki import (
    MAX_WIKI_BYTES,
    application_questions,
    inspect_cards,
    load_cards,
    read_project_file,
)
from math_agent_linter.parser.references import infer_repo_root
from math_agent_linter.parser import validate_line_scope
from math_agent_linter.models import EvaluationReport, ParsedDocument
from math_agent_linter.parser.blocks import extract_blocks
from math_agent_linter.review.cli import add_review_parser, run_review


def _is_within_dir(path: Path, directory: Path) -> bool:
    try:
        path.resolve().relative_to(directory.resolve())
        return True
    except ValueError:
        return False


def _needs_standalone_mount(
    target_path: Path, render_root: Path, replace_relpath: str | Path
) -> bool:
    """Mount the candidate unless it already sits at its required logical path.

    A copy inside render_root at a different location must still be forked so
    relative imports resolve from the logical parent. Escaping or absolute
    mount paths are sent to fork_typst_sources so its containment checks reject
    them instead of compiling the misplaced file directly.
    """
    rel = Path(replace_relpath)
    if rel.is_absolute() or ".." in rel.parts:
        return True
    root = render_root.resolve()
    mount_target = (root / rel).resolve()
    try:
        mount_target.relative_to(root)
    except ValueError:
        return True
    return target_path.resolve() != mount_target


def _infer_book_repo_root(
    target_path: Path, *, content_path: Path | None = None
) -> Path | None:
    """Infer enclosing Typst book root (`main.typ`) from the logical manuscript path."""
    logical = (target_path.resolve() if content_path is None else
               target_path.parent.resolve() / target_path.name)
    source = Path(content_path) if content_path is not None else logical
    try:
        target_src = source.read_text(encoding="utf-8")
    except OSError:
        return None

    parent = logical.parent
    for cand in (parent, *list(parent.parents)[:3]):
        main_typ = cand / "main.typ"
        if not main_typ.is_file() or main_typ.resolve() == logical.resolve():
            continue
        try:
            main_src = main_typ.read_text(encoding="utf-8")
        except OSError:
            continue
        if logical.name in main_src or '#import "../' in target_src:
            return cand
    return None


def _emit_render_failure(
    message: str,
    *,
    target_path: Path,
    as_json: bool,
) -> int:
    """Report a hard `document-check` render/compile failure and return exit code 2."""
    print(message, file=sys.stderr)
    if as_json:
        print(
            json.dumps(
                {
                    "error": message,
                    "mode": "document-check",
                    "target_path": str(target_path),
                    "passed": False,
                    "exit_code": 2,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
    return 2


def _parse_line_range(raw: str | None) -> tuple[int, int] | None:
    """Parse `--lines START:END` (or `START-END` / single `LINE`) into `(start, end)`."""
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
            f"Invalid --lines specification {raw!r}: expected START:END (e.g. 145:175)"
        ) from exc
    if start < 1 or end < start:
        raise ValueError(
            f"Invalid --lines range {raw!r}: expected 1 <= START <= END"
        )
    return (start, end)


def _load_glossary_arg(glossary: str | None) -> str | None:
    if glossary is None:
        return None
    candidate = Path(glossary)
    if candidate.is_file():
        return candidate.read_text(encoding="utf-8")
    return glossary


def _summarize_payload_input(inp: Any) -> Any:
    """Keep dry-run JSON concise by summarizing binary base64 media blocks."""
    if isinstance(inp, str):
        return {"type": "text", "length_chars": len(inp)}
    if isinstance(inp, list):
        summary: list[dict[str, Any]] = []
        for item in inp:
            if not isinstance(item, dict):
                summary.append({"raw": str(item)})
                continue
            item_type = item.get("type")
            if item_type == "text":
                summary.append(
                    {"type": "text", "length_chars": len(item.get("text", ""))}
                )
            else:
                summary.append(
                    {
                        "type": item_type,
                        "mime_type": item.get("mime_type"),
                        "resolution": item.get("resolution"),
                        "data_base64_chars": len(item.get("data", "") or ""),
                    }
                )
        return summary
    return inp


def _attach_cache_stats(
    report: EvaluationReport,
    cache_stats: dict[str, int],
) -> EvaluationReport:
    """Attach `cache_stats` cleanly regardless of `EvaluationReport` field presence."""
    if "cache_stats" in type(report).model_fields:
        return report.model_copy(update={"cache_stats": dict(cache_stats)})
    if hasattr(report, "cache_stats"):
        report.cache_stats = dict(cache_stats)  # type: ignore[attr-defined]
    else:
        object.__setattr__(report, "__dict__", {**report.__dict__, "cache_stats": dict(cache_stats)})
    return report


def _format_human_report(
    report: EvaluationReport,
    *,
    dry_run: bool = False,
    question_count: int | None = None,
    batch_count: int | None = None,
    cache_stats: dict[str, int] | None = None,
) -> str:
    status = "PASS" if report.passed else "FAIL"
    tier1 = "PASS" if report.tier1_math_gate_passed else "VETOED (<= 0.50 cap)"
    has_scores = report.mode != "reader-check" or any(not rp.get("skipped") for rp in report.reader_paragraphs)
    overall = f"{report.overall_score:.3f}" if has_scores else "n/a (no scored paragraphs)"
    lines = [
        f"math-agent-linter [{report.mode}] — {report.target_path}",
        f"  Status: {status} | Overall Score: {overall} | Tier-1 Math Gate: {tier1}",
    ]
    if report.scoped_line_range is not None and report.scoped_score is not None:
        s_start, s_end = report.scoped_line_range
        s_status = "PASS" if report.scoped_passed else "FAIL"
        scope_score = f"{report.scoped_score:.3f}" if has_scores else "n/a"
        lines.append(
            f"  Scoped Range L{s_start}-L{s_end}: {s_status} | "
            f"Scoped Score: {scope_score} | "
            f"Scoped Defects: {len(report.scoped_defects)}"
        )
    effective_stats = cache_stats or getattr(report, "cache_stats", None)
    if dry_run:
        lines.append(
            f"  Dry-run: {question_count or 0} questions across {batch_count or 0} API batch(es)"
        )
    elif isinstance(effective_stats, dict) and effective_stats.get("total", 0) > 0:
        lines.append(
            f"  Incremental Cache: {effective_stats.get('hits', 0)}/{effective_stats.get('total', 0)} hits "
            f"({effective_stats.get('misses', 0)} misses)"
        )
    qs = report.quantitative_signals
    if qs.subsection_density_ratio_tail_vs_head is not None or qs.tail_collapse_warning:
        lines.append(
            f"  Quantitative Signals: tail/head density ratio={qs.subsection_density_ratio_tail_vs_head} "
            f"| tail_collapse_warning={qs.tail_collapse_warning}"
        )
    if report.subsection_scores and has_scores:
        sub_str = ", ".join(
            f"{sid}={score:.3f}" for sid, score in sorted(report.subsection_scores.items())
        )
        lines.append(f"  Subsections: {sub_str}")
    if report.mode == "reader-check":
        if report.reader_paragraphs:
            scored = sum(not rp.get("skipped") for rp in report.reader_paragraphs)
            lines.append(f"  Reader paragraphs: {scored} scored, {len(report.reader_paragraphs) - scored} skipped")
            for rp in report.reader_paragraphs:
                if rp.get("skipped"):
                    lines.append(f"    - {rp['block_id']} L{rp['line_start']}-L{rp['line_end']}: SKIPPED")
                    continue
                p_status = "PASS" if rp.get("passed") else "FAIL"
                parent = rp.get("parent_block_id") or "-"
                checks = rp.get("checks") or {}
                rm = checks.get("opening_roadmap")
                pu = checks.get("purpose_before_operation")
                ct = checks.get("repeated_tool_contrast")
                transition = checks.get("transition_motivation")
                rm_s = f"{rm:.2f}" if rm is not None else "n/a"
                pu_s = f"{pu:.2f}" if pu is not None else "n/a"
                ct_s = f"{ct:.2f}" if ct is not None else "n/a"
                lines.append(
                    f"    - {rp.get('block_id')} ({parent}, {rp.get('subsection_id')}, "
                    f"L{rp.get('line_start')}-L{rp.get('line_end')}): {p_status} | "
                    f"score={float(rp.get('score', 1.0)):.3f} | "
                    f"roadmap={rm_s}, purpose={pu_s}, contrast={ct_s}"
                    + (f", transition={transition:.2f}" if transition is not None else "")
                )
        else:
            lines.append("  Reader paragraphs: none selected by the hard checks")
        advisory = report.reader_tool_advisory
        for row in advisory.get("paragraphs", []):
            lines.append(f"    - {row['block_id']} L{row['line_start']}-L{row['line_end']}: "
                         f"tool introduction (advisory)={row['verdict']}, hard checks={row['hard_check_status']}")
            if row.get("suggestion"):
                lines.append(f"      {row['suggestion']}")
        if advisory.get("error"):
            lines.append(f"  Tool introduction advisory unavailable ({advisory['error']})")
    if report.defects:
        lines.append(f"  Defects ({len(report.defects)}):")
        for d in report.defects:
            lines.append(
                f"    - [{d.severity.upper()}] {d.block_id} (L{d.line_start}-L{d.line_end}) "
                f"{d.template_id} (p_defect={d.defect_probability:.2f}, conf={d.confidence:.2f}): "
                f"{d.prescription}"
            )
    else:
        lines.append("  Defects: none")
    if report.low_confidence_review_flags:
        lines.append(
            f"  Low-Confidence Review Flags ({len(report.low_confidence_review_flags)}):"
        )
        for flag in report.low_confidence_review_flags:
            lines.append(
                f"    - {flag.get('key')} ({flag.get('block_id')}, conf={flag.get('confidence')}): "
                f"{flag.get('reason')}"
            )
    return "\n".join(lines)


def _parse_document(
    target_path: Path,
    *,
    mode: str,
    subsection_id: str | None = None,
    repo_root: Path | None = None,
    line_range: tuple[int, int] | None = None,
    all_proof_paragraphs: bool = False,
    lexicon_path: str | Path | None = None,
    logical_target: Path | None = None,
) -> ParsedDocument:
    from math_agent_linter.parser import parse_typst_file

    kwargs: dict[str, Any] = {
        "mode": mode,
        "subsection_id": subsection_id,
        "repo_root": repo_root,
        "line_range": line_range,
        "all_proof_paragraphs": all_proof_paragraphs,
    }
    if lexicon_path is not None:
        kwargs["lexicon_path"] = lexicon_path
    if logical_target is not None:
        kwargs["logical_target"] = logical_target
    return parse_typst_file(target_path, **kwargs)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="math-agent-linter",
        description=(
            "Semantic linter for mathematical Typst notes powered by "
            "Gemini Decisions API (gemini-decision-2)."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    add_review_parser(subparsers)

    wiki = subparsers.add_parser("wiki-context", help="Read source-checked theorem cards before drafting.")
    wiki.add_argument("--repo-root", type=Path, required=True)
    wiki.add_argument("--query", help="Filter by theorem label or topic alias.")

    wiki_inspect = subparsers.add_parser("wiki-inspect", help="Report changes to theorem card sources as JSON.")
    wiki_inspect.add_argument("--repo-root", type=Path, required=True)
    wiki_inspect.add_argument("--candidate", action="store_true", help="Validate candidate card JSON from stdin.")

    # Stage 1: section-check
    sec = subparsers.add_parser(
        "section-check",
        help="Fast text-only gate run right after drafting a subsection.",
    )
    sec.add_argument("file", help="Path to target .typ file.")
    sec.add_argument(
        "--subsection",
        dest="subsection_id",
        default=None,
        help="Optional subsection ID to evaluate (e.g. S01).",
    )
    sec.add_argument(
        "--glossary",
        default=None,
        help="Optional glossary summary text or path to a glossary text file.",
    )
    sec.add_argument(
        "--repo-root",
        default=None,
        help="Optional Typst project root for resolving cross-file references.",
    )
    sec.add_argument(
        "--lines",
        default=None,
        help="Optional line range START:END (e.g. 145:175) for strict localized gating.",
    )
    sec.add_argument(
        "--lexicon",
        default=None,
        help="Optional path to project lexicon.yaml (auto-discovers <repo_root>/rules/lexicon.yaml if omitted).",
    )
    sec.add_argument(
        "--cache-dir",
        dest="cache_dir",
        default=None,
        help="Optional directory (or SQLite file path) for the incremental Decisions API cache.",
    )
    sec.add_argument(
        "--no-cache",
        dest="no_cache",
        action="store_true",
        help="Bypass the incremental Decisions API cache for this run.",
    )
    sec.add_argument(
        "--dry-run",
        action="store_true",
        help="Build payloads and score with offline mock without calling Gemini API.",
    )
    sec.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit structured JSON output.",
    )

    # Lightweight Sequential Reader Pass: reader-check
    rdr = subparsers.add_parser(
        "reader-check",
        help=(
            "Check #paragraph_tab proof paragraphs, selected explanatory passages "
            "and post-result transitions for roadmaps, purpose, contrast and motivation."
        ),
    )
    rdr.add_argument("file", help="Path to target .typ file.")
    rdr.add_argument(
        "--subsection",
        dest="subsection_id",
        default=None,
        help="Optional subsection ID to scope the reader check (e.g. S01).",
    )
    rdr.add_argument(
        "--lines",
        default=None,
        help="Optional line range START:END (e.g. 170:185) to scope the reader check.",
    )
    rdr.add_argument(
        "--all-proof-paragraphs",
        action="store_true",
        help="Evaluate all paragraphs inside #proof[...] blocks (including opening paragraphs without #paragraph_tab).",
    )
    rdr.add_argument(
        "--glossary",
        default=None,
        help="Optional glossary summary text or path to a glossary text file.",
    )
    rdr.add_argument(
        "--repo-root",
        default=None,
        help="Optional Typst project root for resolving cross-file references.",
    )
    rdr.add_argument(
        "--lexicon",
        default=None,
        help="Optional path to project lexicon.yaml (auto-discovers <repo_root>/rules/lexicon.yaml if omitted).",
    )
    rdr.add_argument(
        "--cache-dir",
        dest="cache_dir",
        default=None,
        help="Optional directory (or SQLite file path) for the incremental Decisions API cache.",
    )
    rdr.add_argument(
        "--no-cache",
        dest="no_cache",
        action="store_true",
        help="Bypass the incremental Decisions API cache for this run.",
    )
    rdr.add_argument(
        "--dry-run",
        action="store_true",
        help="Build payloads and score with offline mock without calling Gemini API.",
    )
    rdr.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit structured JSON output.",
    )

    # Stage 2: document-check
    doc = subparsers.add_parser(
        "document-check",
        help="Full-document multimodal gate (text + compiled PDF/page PNGs).",
    )
    doc.add_argument("file", help="Path to target .typ file.")
    for semantic_check in (sec, rdr, doc):
        semantic_check.add_argument(
            "--logical-target", type=Path,
            help="Project path of the manuscript when file is a private snapshot.",
        )
    doc.add_argument(
        "--pdf",
        default=None,
        help="Optional pre-compiled PDF path (skips typst compile).",
    )
    doc.add_argument(
        "--repo-root",
        default=None,
        help="Optional Typst project root for semantic references and lexicon discovery.",
    )
    doc.add_argument(
        "--render-root",
        type=Path,
        default=None,
        help=(
            "Optional Typst layout root when compilation uses a separate temporary "
            "project (defaults to --repo-root)."
        ),
    )
    doc.add_argument(
        "--font-path",
        action="append",
        default=[],
        help="Extra font directory passed to `typst compile --font-path` (repeatable).",
    )
    doc.add_argument(
        "--replace-in-repo",
        default=None,
        help=(
            "Relative mount path inside the layout root (e.g. 'chapter 4/4.1.typ'). "
            "Defaults to the logical target's path relative to --repo-root."
        ),
    )
    doc.add_argument(
        "--output-pdf",
        default=None,
        help=(
            "Save the sliced section excerpt PDF to this path (when --theme both, "
            "dark PDF is saved alongside as <stem>_dark.pdf unless --output-dark-pdf is set)."
        ),
    )
    doc.add_argument(
        "--output-dark-pdf",
        default=None,
        help="Optional explicit output path for the dark-theme excerpt PDF.",
    )
    doc.add_argument(
        "--theme",
        choices=("light", "dark", "both"),
        default="light",
        help="Theme(s) to compile when slicing from a full book repo (default: light).",
    )
    doc.add_argument(
        "--compile-mode",
        dest="compile_mode",
        choices=("auto", "section", "book"),
        default="auto",
        help=(
            "Compilation strategy for book excerpts: 'auto' (fast single-section compile "
            "with safe full-book fallback, default), 'section' (fast single-section only), "
            "or 'book' (full-book compile)."
        ),
    )
    doc.add_argument(
        "--lines",
        default=None,
        help="Optional line range START:END (e.g. 145:175) for strict localized gating.",
    )
    doc.add_argument(
        "--verify-input", action="store_true",
        help="Require each compiled book theme to include the mounted file.",
    )
    doc.add_argument(
        "--verify-single-include", action="store_true",
        help="Require exact single literal markup inclusion and full excerpt coverage in book mode.",
    )
    doc.add_argument(
        "--lexicon",
        default=None,
        help="Optional path to project lexicon.yaml (auto-discovers <repo_root>/rules/lexicon.yaml if omitted).",
    )
    doc.add_argument(
        "--cache-dir",
        dest="cache_dir",
        default=None,
        help="Optional directory (or SQLite file path) for the incremental Decisions API cache.",
    )
    doc.add_argument(
        "--no-cache",
        dest="no_cache",
        action="store_true",
        help="Bypass the incremental Decisions API cache for this run.",
    )
    doc.add_argument(
        "--dry-run",
        action="store_true",
        help="Build payloads and score with offline mock without calling Gemini API.",
    )
    doc.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit structured JSON output.",
    )

    # Fast 0-API deterministic lexicon/register check: lexicon-check
    lex = subparsers.add_parser(
        "lexicon-check",
        help="Fast 0-API deterministic terminology/register check against rules/lexicon.yaml.",
    )
    lex.add_argument("file", help="Path to target .typ file.")
    lex.add_argument(
        "--subsection",
        dest="subsection_id",
        default=None,
        help="Optional subsection ID to filter (e.g. S01).",
    )
    lex.add_argument(
        "--lines",
        default=None,
        help="Optional line range START:END (e.g. 145:175).",
    )
    lex.add_argument(
        "--repo-root",
        default=None,
        help="Optional Typst project root for discovering rules/lexicon.yaml.",
    )
    lex.add_argument(
        "--lexicon",
        default=None,
        help="Optional path to lexicon.yaml (auto-discovers <repo_root>/rules/lexicon.yaml if omitted).",
    )
    lex.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit structured JSON output.",
    )

    heading = subparsers.add_parser(
        "excerpt-heading", help="Check whether a Typst source has an excerpt heading."
    )
    heading.add_argument("file", help="Path to target .typ file.")

    # First-class fork-compile-slice PDF excerpt command
    exc = subparsers.add_parser(
        "render-excerpt",
        help=(
            "Fork Typst sources from --repo-root, compile main.typ, and slice "
            "only the target section's pages into a clean PDF excerpt."
        ),
    )
    exc.add_argument("--verify-input", action="store_true", help="Require the compiled entry to include the target file.")
    exc.add_argument(
        "--verify-single-include",
        action="store_true",
        help="Require exact single literal markup inclusion and full excerpt coverage in book mode.",
    )
    exc.add_argument("file", help="Path to target .typ file.")
    exc.add_argument(
        "--repo-root",
        required=True,
        help="Typst book repository root containing main.typ.",
    )
    exc.add_argument(
        "--replace-in-repo",
        default=None,
        help=(
            "Relative path inside --repo-root where <file> should be swapped in "
            "(optional when <file> already lives inside --repo-root)."
        ),
    )
    exc.add_argument(
        "--output-pdf",
        required=True,
        help=(
            "Destination path for the sliced excerpt PDF (when --theme both, "
            "dark PDF is saved alongside as <stem>_dark.pdf unless --output-dark-pdf is set)."
        ),
    )
    exc.add_argument(
        "--output-dark-pdf",
        default=None,
        help="Optional explicit output path for the dark-theme excerpt PDF.",
    )
    exc.add_argument(
        "--theme",
        choices=("light", "dark", "both"),
        default="light",
        help="Theme(s) to compile: light, dark, or both (default: light).",
    )
    exc.add_argument(
        "--compile-mode",
        dest="compile_mode",
        choices=("auto", "section", "book"),
        default="auto",
        help=(
            "Compilation strategy: 'auto' (fast single-section compile with safe "
            "full-book fallback, default), 'section' (fast single-section only), "
            "or 'book' (full-book compile)."
        ),
    )
    exc.add_argument(
        "--font-path",
        action="append",
        default=[],
        help="Extra font directory passed to `typst compile --font-path` (repeatable).",
    )
    exc.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit structured JSON summary.",
    )

    # Narrative flow map extractor: extract-flow
    flow = subparsers.add_parser(
        "extract-flow",
        help="Extract English fractal logical flow map (role + gist) into .lagrangian/chapter-flow.json.",
    )
    flow.add_argument(
        "target",
        help="Path to a .typ file or directory containing .typ files.",
    )
    flow.add_argument(
        "--out",
        default=None,
        help="Output JSON path (default: <repo_root or target_dir>/.lagrangian/chapter-flow.json).",
    )
    flow.add_argument(
        "--repo-root",
        default=None,
        help="Optional Typst project root for relative paths and cross-file references.",
    )
    flow.add_argument(
        "--backend",
        choices=("agy", "genai"),
        default="agy",
        help="Extraction backend (default: agy).",
    )
    flow.add_argument(
        "--model",
        default=None,
        help=(
            f"Optional model override (defaults: {DEFAULT_AGY_MODEL} for agy, "
            f"{DEFAULT_GENAI_MODEL} for genai)."
        ),
    )
    flow.add_argument(
        "--effort",
        default=DEFAULT_AGY_EFFORT,
        help=f"Reasoning effort for agy backend (default: {DEFAULT_AGY_EFFORT}).",
    )
    flow.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_FLOW_BATCH_SIZE,
        help=f"Maximum subsections per backend batch call (default: {DEFAULT_FLOW_BATCH_SIZE}).",
    )
    flow.add_argument(
        "--max-batch-chars",
        type=int,
        default=DEFAULT_MAX_BATCH_CHARS,
        help=f"Maximum prompt characters per backend batch call (default: {DEFAULT_MAX_BATCH_CHARS}).",
    )
    flow.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_AGY_TIMEOUT_SEC,
        help=f"Timeout in seconds per agy batch call (default: {DEFAULT_AGY_TIMEOUT_SEC}).",
    )
    flow.add_argument(
        "--force",
        action="store_true",
        help="Bypass incremental SHA-256 cache reuse and re-extract all subsections.",
    )
    flow.add_argument(
        "--dry-run",
        action="store_true",
        help="Parse subsections and simulate incremental merge with offline mock without writing --out.",
    )
    flow.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit structured JSON summary.",
    )

    return parser


def _infer_dir_repo_root(target_dir: Path) -> Path | None:
    resolved = target_dir.resolve()
    for cand in (resolved, *list(resolved.parents)[:3]):
        if (cand / "main.typ").is_file():
            return cand
    return resolved


def _run_extract_flow(args: argparse.Namespace) -> int:
    target_path = Path(args.target)
    if not target_path.exists():
        print(f"Error: target path not found: {target_path}", file=sys.stderr)
        return 2

    repo_root = Path(args.repo_root) if args.repo_root else None
    if repo_root is None:
        repo_root = (
            _infer_book_repo_root(target_path)
            if target_path.is_file()
            else _infer_dir_repo_root(target_path)
        )

    if args.out:
        out_path = Path(args.out)
    else:
        base_dir = (
            repo_root
            if repo_root is not None
            else (target_path if target_path.is_dir() else target_path.parent)
        )
        out_path = base_dir / ".lagrangian" / "chapter-flow.json"

    backend = None
    if not args.dry_run:
        if args.backend == "agy":
            cwd = repo_root or (target_path if target_path.is_dir() else target_path.parent)
            backend = AgyFlowBackend(
                model=args.model or DEFAULT_AGY_MODEL,
                effort=args.effort,
                timeout_sec=args.timeout,
                cwd=cwd,
            )
        else:
            backend = GenAIFlowBackend(model=args.model or DEFAULT_GENAI_MODEL)

    try:
        result = extract_chapter_flow(
            target_path,
            out_path=out_path,
            repo_root=repo_root,
            backend=backend,
            batch_size=args.batch_size,
            max_batch_chars=args.max_batch_chars,
            force=args.force,
            dry_run=args.dry_run,
        )
    except (FileNotFoundError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except FlowExtractionError as exc:
        print(f"Error extracting chapter flow: {exc}", file=sys.stderr)
        return 1

    if args.as_json:
        payload = {
            "command": "extract-flow",
            "target": str(target_path),
            "out_path": str(result.out_path),
            "dry_run": bool(args.dry_run),
            "backend": result.flow_map.backend,
            "model": result.flow_map.model,
            "lang": result.flow_map.lang,
            "stats": {
                "files_scanned": result.stats.files_scanned,
                "files_emitted": result.stats.files_emitted,
                "sections_found": result.stats.sections_found,
                "reused": result.stats.reused,
                "extracted": result.stats.extracted,
                "batches": result.stats.batches,
                "total_beats": result.stats.total_beats,
                "total_proof_steps": result.stats.total_proof_steps,
                "written": result.stats.written,
            },
            "files": [f.model_dump(mode="json") for f in result.flow_map.files],
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        mode_tag = " [DRY-RUN]" if args.dry_run else ""
        print(
            f"Chapter flow{mode_tag}: {result.stats.sections_found} sections "
            f"(files_emitted={result.stats.files_emitted}, reused={result.stats.reused}, "
            f"extracted={result.stats.extracted}, batches={result.stats.batches}, "
            f"beats={result.stats.total_beats}, proof_steps={result.stats.total_proof_steps})"
        )
        print(f"Output: {result.out_path} (written={result.stats.written})")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.command == "review":
        return run_review(args)

    if args.command == "wiki-inspect":
        try:
            if args.candidate:
                cards = load_cards(args.repo_root, candidate=sys.stdin.buffer.read(MAX_WIKI_BYTES + 1))
                report = {"card_count": len(cards)}
            else:
                report = inspect_cards(args.repo_root)
            print(json.dumps(report, ensure_ascii=False))
        except (ValueError, OSError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        return 0

    if args.command == "wiki-context":
        try:
            cards = load_cards(args.repo_root)
        except (ValueError, OSError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        print(json.dumps([card.model_dump() for card in cards
                          if not args.query or card.matches(args.query)], ensure_ascii=False, indent=2))
        return 0

    if args.command == "extract-flow":
        return _run_extract_flow(args)

    target_path = Path(args.file)
    if not target_path.is_file():
        print(f"Error: target file not found: {target_path}", file=sys.stderr)
        return 2

    if args.command == "excerpt-heading":
        try:
            extract_section_heading(target_path)
        except (RenderError, OSError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        return 0

    repo_root = Path(args.repo_root) if args.repo_root else None
    mode = args.command  # "section-check", "document-check", or "render-excerpt"

    if mode == "render-excerpt":
        assert repo_root is not None
        if args.verify_single_include and args.compile_mode != "book":
            return _emit_render_failure(
                "Error: --verify-single-include requires --compile-mode book.",
                target_path=target_path,
                as_json=args.as_json,
            )
        try:
            with render_section_excerpt(
                target_path,
                repo_root,
                replace_relpath=args.replace_in_repo,
                output_pdf=args.output_pdf,
                output_dark_pdf=args.output_dark_pdf,
                theme=args.theme,
                compile_mode=args.compile_mode,
                font_paths=args.font_path,
                verify_input=args.verify_input,
                verify_single_include=args.verify_single_include,
                include_page_images=False,
                include_pdf_base64=False,
            ) as artifact:
                start_p, end_p = artifact.page_range or (None, None)
                page_count = (
                    (end_p - start_p + 1)
                    if (start_p is not None and end_p is not None)
                    else None
                )
                result_payload = {
                    "target_path": str(target_path),
                    "repo_root": str(repo_root),
                    "replace_in_repo": args.replace_in_repo,
                    "theme": args.theme,
                    "compile_mode_used": artifact.compile_mode_used,
                    "section_heading": artifact.section_heading,
                    "page_start": start_p,
                    "page_end": end_p,
                    "page_count": page_count,
                    "total_book_pages": artifact.total_book_pages,
                    "output_pdf": str(artifact.pdf_path) if artifact.pdf_path else None,
                    "output_dark_pdf": (
                        str(artifact.dark_pdf_path) if artifact.dark_pdf_path else None
                    ),
                    **(
                        {"compiled_inputs": artifact.compiled_inputs}
                        if artifact.compiled_inputs is not None
                        else {}
                    ),
                }
                if args.theme == "both" and artifact.dark_page_range is not None:
                    dark_first, dark_last = artifact.dark_page_range
                    result_payload.update(
                        dark_page_start=dark_first,
                        dark_page_end=dark_last,
                        dark_page_count=dark_last - dark_first + 1,
                        dark_total_book_pages=artifact.dark_total_book_pages,
                    )
        except RenderError as exc:
            if args.as_json and isinstance(exc, CandidateCompileError):
                print(json.dumps({"compiler_target": str(exc.candidate_path)}))
            print(f"Error rendering section excerpt: {exc}", file=sys.stderr)
            return 2

        if args.as_json:
            print(json.dumps(result_payload, indent=2, ensure_ascii=False))
        else:
            def page_summary(label: str, prefix: str = "") -> str:
                first = result_payload[prefix + "page_start"]
                last = result_payload[prefix + "page_end"]
                count = result_payload[prefix + "page_count"]
                total = result_payload[prefix + "total_book_pages"]
                detail = (
                    f"{count} of {total} book pages" if total is not None else
                    f"{count} section pages, mode={result_payload['compile_mode_used']}"
                )
                return f"  {label}: {first}-{last} ({detail})"

            dual = args.theme == "both"
            lines = [
                f"Rendered section excerpt: {result_payload['section_heading']}",
                page_summary("Light pages" if dual else "Pages"),
                f"  PDF ({'light' if dual else args.theme}): {result_payload['output_pdf']}",
            ]
            if dual and "dark_page_start" in result_payload:
                lines.append(page_summary("Dark pages", "dark_"))
            if result_payload["output_dark_pdf"] and dual:
                lines.append(f"  Dark PDF: {result_payload['output_dark_pdf']}")
            print("\n".join(lines))
        return 0

    try:
        line_range = _parse_line_range(getattr(args, "lines", None))
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if mode == "lexicon-check":
        if repo_root is None:
            repo_root = _infer_book_repo_root(target_path)
        try:
            lex_path = discover_lexicon_path(
                target_path,
                repo_root=repo_root,
                explicit_lexicon=getattr(args, "lexicon", None),
            )
            defects = []
            if lex_path is not None or line_range is not None:
                src_text = target_path.read_text(encoding="utf-8")
                blocks = extract_blocks(src_text)
                if line_range is not None:
                    validate_line_scope(src_text, blocks, line_range, subsection_id=args.subsection_id)
            if lex_path is not None:
                lex_obj = load_project_lexicon(lex_path)
                defects = check_lexicon_deterministically(
                    src_text,
                    lex_obj,
                    blocks=blocks,
                    subsection_id=args.subsection_id,
                    line_range=line_range,
                )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

        passed = len(defects) == 0
        payload = {
            "mode": "lexicon-check",
            "target_path": str(target_path),
            "lexicon_path": str(lex_path) if lex_path else None,
            "passed": passed,
            "defect_count": len(defects),
            "defects": [d.model_dump(mode="json") for d in defects],
        }
        if args.as_json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            status = "PASS" if passed else "FAIL"
            lines = [
                f"math-agent-linter [lexicon-check] — {target_path}",
                f"  Status: {status} | Lexicon: {lex_path or 'none'} | Defects: {len(defects)}",
            ]
            for d in defects:
                lines.append(
                    f"    - [{d.severity.upper()}] {d.block_id} (L{d.line_start}-L{d.line_end}) "
                    f"{d.template_id}: {d.prescription}"
                )
            print("\n".join(lines))
        return 0 if passed else 1

    lexicon_arg = getattr(args, "lexicon", None)
    logical_target = args.logical_target
    if logical_target is not None:
        logical_target = logical_target.parent.resolve() / logical_target.name
    source_context: dict[str, Any] = {"logical_target": logical_target} if logical_target is not None else {}
    if line_range is not None:
        source_context["line_range"] = line_range

    if mode == "reader-check":
        try:
            parse_kw: dict[str, Any] = {
                "mode": "reader-check",
                "subsection_id": args.subsection_id,
                "repo_root": repo_root,
                "all_proof_paragraphs": args.all_proof_paragraphs,
            }
            if lexicon_arg is not None:
                parse_kw["lexicon_path"] = lexicon_arg
            parsed_doc = _parse_document(target_path, **parse_kw, **source_context)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        glossary_text = _load_glossary_arg(args.glossary)
        media_blocks: list[dict[str, Any]] = []
        include_multimodal = False
        rendered: RenderedArtifact | None = None
    elif mode == "section-check":
        try:
            parse_kw = {
                "mode": "section-check",
                "subsection_id": args.subsection_id,
                "repo_root": repo_root,
            }
            if lexicon_arg is not None:
                parse_kw["lexicon_path"] = lexicon_arg
            parsed_doc = _parse_document(target_path, **parse_kw, **source_context)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        glossary_text = _load_glossary_arg(args.glossary)
        media_blocks = []
        include_multimodal = False
        rendered = None
    else:
        if args.replace_in_repo is not None and repo_root is None and args.render_root is None:
            print(
                "Error: --replace-in-repo requires --render-root or --repo-root.",
                file=sys.stderr,
            )
            return 2

        logical_path = logical_target if logical_target is not None else target_path.resolve()
        if repo_root is None:
            repo_root = _infer_book_repo_root(
                logical_path, content_path=target_path if logical_target is not None else None,
            )

        try:
            parse_kw = {
                "mode": "document-check",
                "subsection_id": None,
                "repo_root": repo_root,
            }
            if lexicon_arg is not None:
                parse_kw["lexicon_path"] = lexicon_arg
            parsed_doc = _parse_document(target_path, **parse_kw, **source_context)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        glossary_text = None
        rendered = None
        media_blocks = []
        include_multimodal = False

        render_root = (
            args.render_root.parent.resolve() / args.render_root.name
            if args.render_root is not None
            else repo_root
        )
        has_book_main = render_root is not None and (render_root / "main.typ").is_file()
        replace_relpath = args.replace_in_repo
        if replace_relpath is None and repo_root is not None:
            try:
                logical_norm = logical_path.parent.resolve() / logical_path.name
                replace_relpath = logical_norm.relative_to(repo_root.resolve()).as_posix()
            except ValueError:
                replace_relpath = None
        use_excerpt_pipeline = (
            has_book_main
            and (
                args.replace_in_repo is not None
                or replace_relpath is not None
                or args.output_pdf is not None
                or args.output_dark_pdf is not None
                or _is_within_dir(logical_path, render_root)  # type: ignore[arg-type]
            )
        )
        if args.verify_single_include and args.compile_mode != "book":
            return _emit_render_failure(
                "Error: --verify-single-include requires --compile-mode book.",
                target_path=target_path,
                as_json=args.as_json,
            )
        if (args.verify_input or args.verify_single_include) and (
            args.pdf is not None or args.dry_run or not use_excerpt_pipeline
        ):
            return _emit_render_failure(
                "Error: --verify-input/--verify-single-include requires live compilation of a book excerpt.",
                target_path=target_path,
                as_json=args.as_json,
            )

        if args.pdf is not None:
            try:
                rendered = render_typst_document(
                    target_path,
                    pdf_path=args.pdf,
                    repo_root=render_root,
                    font_paths=args.font_path,
                )
                total_imgs = len(rendered.page_images_base64) + len(
                    rendered.dark_page_images_base64
                )
                img_resolution = "medium" if total_imgs > 16 else "high"
                media_blocks = rendered.to_multimodal_blocks(
                    prefer="images",
                    resolution=img_resolution,
                    include_labels=True,
                    blocks=parsed_doc.blocks,
                )
                if not media_blocks:
                    raise RenderError(f"PDF produced no multimodal blocks: {args.pdf}")
                include_multimodal = True
            except RenderError as exc:
                if rendered is not None:
                    rendered.cleanup()
                return _emit_render_failure(
                    f"Error rendering PDF: {exc}",
                    target_path=target_path,
                    as_json=args.as_json,
                )
        elif not args.dry_run:
            if use_excerpt_pipeline:
                assert render_root is not None
                try:
                    rendered = render_section_excerpt(
                        target_path,
                        render_root,
                        replace_relpath=replace_relpath,
                        output_pdf=args.output_pdf,
                        output_dark_pdf=args.output_dark_pdf,
                        theme=args.theme,
                        compile_mode=args.compile_mode,
                        font_paths=args.font_path,
                        verify_input=args.verify_input,
                        verify_single_include=args.verify_single_include,
                    )
                    total_imgs = len(rendered.page_images_base64) + len(
                        rendered.dark_page_images_base64
                    )
                    img_resolution = "medium" if total_imgs > 16 else "high"
                    media_blocks = rendered.to_multimodal_blocks(
                        prefer="images",
                        resolution=img_resolution,
                        include_labels=True,
                        blocks=parsed_doc.blocks,
                    )
                    if not media_blocks:
                        raise RenderError(
                            f"Section excerpt produced no multimodal blocks for {target_path}"
                        )
                    include_multimodal = True
                except RenderError as exc:
                    if rendered is not None:
                        rendered.cleanup()
                    return _emit_render_failure(
                        f"Error rendering section excerpt: {exc}",
                        target_path=target_path,
                        as_json=args.as_json,
                    )
            else:
                try:
                    if (
                        render_root is not None
                        and replace_relpath is not None
                        and _needs_standalone_mount(
                            target_path, render_root, replace_relpath
                        )
                    ):
                        import tempfile
                        from math_agent_linter.engine.renderer import fork_typst_sources

                        with tempfile.TemporaryDirectory(prefix="math_agent_linter_standalone_") as fork_tmp:
                            fork_root, mounted = fork_typst_sources(
                                render_root,
                                Path(fork_tmp) / "fork",
                                target_path=target_path,
                                replace_relpath=replace_relpath,
                            )
                            assert mounted is not None
                            rendered = render_typst_document(
                                mounted,
                                repo_root=fork_root,
                                font_paths=args.font_path,
                            )
                    else:
                        rendered = render_typst_document(
                            target_path,
                            repo_root=render_root,
                            font_paths=args.font_path,
                        )
                    total_imgs = len(rendered.page_images_base64) + len(
                        rendered.dark_page_images_base64
                    )
                    img_resolution = "medium" if total_imgs > 16 else "high"
                    media_blocks = rendered.to_multimodal_blocks(
                        prefer="images",
                        resolution=img_resolution,
                        include_labels=True,
                        blocks=parsed_doc.blocks,
                    )
                    if not media_blocks:
                        raise RenderError(
                            f"Typst document produced no multimodal blocks for {target_path}"
                        )
                    include_multimodal = True
                except RenderError as exc:
                    if rendered is not None:
                        rendered.cleanup()
                    return _emit_render_failure(
                        f"Error rendering Typst document: {exc}",
                        target_path=target_path,
                        as_json=args.as_json,
                    )
        else:
            # In document-check --dry-run without --pdf, include multimodal questions
            # so dry-run payload inspection exercises V_rendered_legibility too.
            include_multimodal = True

    cache = None
    try:
        questions = build_questions(parsed_doc, include_multimodal=include_multimodal)
        if mode == "section-check":
            try:
                wiki_root = (repo_root or infer_repo_root(logical_target or target_path)).resolve()
                if logical_target is None:
                    cards = load_cards(wiki_root)
                else:
                    def card_source(source: Path) -> bytes:
                        if source == logical_target:
                            return read_project_file(target_path.parent.resolve(), Path(target_path.name))
                        return read_project_file(wiki_root, source.relative_to(wiki_root))

                    cards = load_cards(wiki_root, source_reader=card_source)
            except (ValueError, OSError) as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 2
            questions.extend(application_questions(parsed_doc, cards, line_range))
        if args.dry_run:
            mock_client = MockGenAIClient()
            client = DecisionClient(client=mock_client, no_cache=True)
            payloads = client.build_request_payloads(
                parsed_doc,
                questions,
                media_blocks=media_blocks or None,
                glossary_text=glossary_text,
            )
            report = evaluate_document(
                parsed_doc,
                decision_client=client,
                media_blocks=media_blocks or None,
                glossary_text=glossary_text,
                include_multimodal=include_multimodal,
                questions=questions,
                line_range=line_range,
            )
            if mode == "reader-check":
                report.reader_tool_advisory["simulated"] = True
            dry_stats = {
                "hits": 0,
                "misses": len(questions),
                "total": len(questions),
            }
            report = _attach_cache_stats(report, dry_stats)
            if args.as_json:
                out_data = report.model_dump(mode="json")
                if rendered is not None and rendered.compiled_inputs is not None:
                    out_data["compiled_inputs"] = rendered.compiled_inputs
                out_data["cache_stats"] = dry_stats
                out_data["api_called"] = False
                out_data["dry_run"] = True
                out_data["question_count"] = len(questions)
                out_data["batch_count"] = len(payloads)
                out_data["batches"] = [
                    {
                        "model": batch["model"],
                        "input_summary": _summarize_payload_input(batch["input"]),
                        "question_count": len(batch["questions"]),
                        "questions": batch["questions"],
                    }
                    for batch in payloads
                ]
                print(json.dumps(out_data, indent=2, ensure_ascii=False))
            else:
                print(
                    _format_human_report(
                        report,
                        dry_run=True,
                        question_count=len(questions),
                        batch_count=len(payloads),
                        cache_stats=dry_stats,
                    )
                )
            return 0

        no_cache_flag = bool(getattr(args, "no_cache", False))
        cache = resolve_decision_cache(
            cache_dir=getattr(args, "cache_dir", None),
            no_cache=no_cache_flag,
            dry_run=False,
        )
        client = DecisionClient(
            cache=cache,
            rendered=rendered,
            no_cache=no_cache_flag,
        )
        report = evaluate_document(
            parsed_doc,
            decision_client=client,
            media_blocks=media_blocks or None,
            glossary_text=glossary_text,
            include_multimodal=include_multimodal,
            questions=questions,
            line_range=line_range,
        )
        cache_stats = dict(client.last_cache_stats)
        report = _attach_cache_stats(report, cache_stats)
        if args.as_json:
            out_data = report.model_dump(mode="json")
            if rendered is not None and rendered.compiled_inputs is not None:
                out_data["compiled_inputs"] = rendered.compiled_inputs
            out_data["cache_stats"] = cache_stats
            print(json.dumps(out_data, indent=2, ensure_ascii=False))
        else:
            print(_format_human_report(report, cache_stats=cache_stats))
        effective_passed = (
            report.scoped_passed
            if report.scoped_passed is not None
            else report.passed
        )
        return 0 if effective_passed else 1
    finally:
        if cache is not None:
            cache.close()
        if rendered is not None:
            rendered.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
