"""Typst structural parser, reference resolver, and density analyzer."""

from __future__ import annotations

from pathlib import Path

from math_agent_linter.lexicon import (
    check_formulaic_purpose_staccato,
    check_lexicon_deterministically,
    discover_lexicon_path,
    load_project_lexicon,
    render_lexicon_summary,
)
from math_agent_linter.models import (
    BlockSpan,
    DefectItem,
    EvaluationMode,
    ParsedDocument,
)
from math_agent_linter.parser.blocks import (
    build_tagged_text,
    extract_blocks,
    extract_glossary_summary,
)
from math_agent_linter.parser.density import compute_quantitative_signals
from math_agent_linter.parser.references import (
    extract_and_resolve_references,
    index_repo_targets,
    infer_repo_root,
)


def validate_line_scope(
    text: str, blocks: list[BlockSpan], line_range: tuple[int, int],
    *, subsection_id: str | None = None, default_last: bool = False,
) -> None:
    """A padded range may reach past EOF, but it must intersect the selected source."""
    start, end = line_range
    if start < 1 or end < start or start > len(text.splitlines()):
        raise ValueError(f"--lines {start}:{end} outside the document")
    if subsection_id is not None or default_last:
        sections = [b for b in blocks if b.kind == "S"]
        if subsection_id is None and sections:
            subsection_id = sections[-1].subsection_id
        if not any(b.subsection_id == subsection_id and start <= b.line_end and b.line_start <= end
                   for b in sections):
            raise ValueError(f"--lines {start}:{end} outside subsection {subsection_id}")


def _select_reader_blocks(
    all_blocks: list,
    *,
    subsection_id: str | None = None,
    line_range: tuple[int, int] | None = None,
    all_proof_paragraphs: bool = False,
) -> tuple[list, list]:
    """Select proof paragraphs (`#proof[...]`), equation-bearing prose, and post-result transition `[P]` candidates."""
    _ = all_proof_paragraphs  # Kept accepted for backward CLI/API compatibility
    proof_paras = [
        b
        for b in all_blocks
        if b.kind == "P"
        and b.metadata.get("in_proof") is True
        and (subsection_id is None or b.subsection_id == subsection_id)
    ]
    discourse_paras = [
        b
        for b in all_blocks
        if b.kind == "P"
        and not b.metadata.get("in_proof")
        and not b.metadata.get("in_statement")
        and bool(b.metadata.get("equation_ids"))
        and int(b.metadata.get("word_count", 0)) >= 2
        and (subsection_id is None or b.subsection_id == subsection_id)
    ]
    transition_paras = [
        b
        for b in all_blocks
        if b.kind == "P"
        and not b.metadata.get("in_proof")
        and not b.metadata.get("in_statement")
        and bool(b.metadata.get("after_theorem_or_proof"))
        and (
            (
                str(b.metadata.get("preceding_block_type") or "")
                in ("theorem", "proposition", "lemma", "corollary", "proof")
                and int(b.metadata.get("word_count", 0)) >= 6
            )
            or (
                str(b.metadata.get("preceding_block_type") or "") == "definition"
                and bool(b.metadata.get("equation_ids"))
                and int(b.metadata.get("word_count", 0)) >= 20
            )
        )
        and (subsection_id is None or b.subsection_id == subsection_id)
    ]
    transition_ids = {b.block_id for b in transition_paras}

    by_id: dict[str, object] = {}
    for b in (*proof_paras, *discourse_paras, *transition_paras):
        if b.block_id not in by_id:
            by_id[b.block_id] = b
    candidate_paras = list(by_id.values())
    if line_range is not None:
        r_start, r_end = line_range
        selected_p = [
            p
            for p in candidate_paras
            if p.line_start <= r_end and r_start <= p.line_end
        ]
    else:
        selected_p = list(candidate_paras)

    for p in selected_p:
        is_non_proof = not bool(p.metadata.get("in_proof"))
        p.metadata["reader_discourse_candidate"] = is_non_proof and bool(
            p.metadata.get("equation_ids")
        )
        p.metadata["reader_transition_candidate"] = p.block_id in transition_ids

    selected_p.sort(key=lambda b: (b.line_start, b.line_end, b.block_id))
    selected_p_ids = {p.block_id for p in selected_p}

    selected_e = []
    for blk in all_blocks:
        if blk.kind != "E":
            continue
        parent_pid = blk.metadata.get("parent_paragraph_id")
        if parent_pid in selected_p_ids:
            selected_e.append(blk)
            continue
        if parent_pid is None and blk.metadata.get("in_proof"):
            for p in selected_p:
                if p.metadata.get("in_proof") and p.line_start <= blk.line_start <= p.line_end:
                    selected_e.append(blk)
                    break

    selected_e.sort(key=lambda b: (b.line_start, b.line_end, b.block_id))
    return selected_p, selected_e


def parse_typst_text(
    text: str,
    target_path: str = "<memory>",
    mode: EvaluationMode = "document-check",
    subsection_id: str | None = None,
    repo_root: str | Path | None = None,
    line_range: tuple[int, int] | None = None,
    all_proof_paragraphs: bool = False,
    lexicon_path: str | Path | None = None,
    *,
    source_is_snapshot: bool = False,
) -> ParsedDocument:
    """Parse Typst source text into a structured, tagged ParsedDocument."""
    all_blocks = extract_blocks(text)
    if line_range is not None:
        validate_line_scope(text, all_blocks, line_range, subsection_id=subsection_id,
                            default_last=mode == "section-check")
    exclude_file = (
        Path(target_path).resolve()
        if source_is_snapshot and str(target_path) != "<memory>"
        else None
    )
    all_refs = extract_and_resolve_references(
        text,
        all_blocks,
        target_path=target_path,
        repo_root=repo_root,
        exclude_file=exclude_file,
    )
    signals = compute_quantitative_signals(
        text,
        all_blocks,
        allow_tail_collapse=(mode == "document-check"),
    )
    lexicon_origin = Path(target_path).parent if source_is_snapshot else target_path
    resolved_lex_path = discover_lexicon_path(
        lexicon_origin if lexicon_origin != "<memory>" else None,
        repo_root=repo_root,
        explicit_lexicon=lexicon_path,
    )
    lexicon_obj = load_project_lexicon(resolved_lex_path) if resolved_lex_path else None
    lexicon_summary = render_lexicon_summary(lexicon_obj) if lexicon_obj else ""

    if mode == "reader-check":
        s_blocks = sorted(
            (b for b in all_blocks if b.kind == "S"),
            key=lambda b: b.line_start,
        )
        target_s = None
        if subsection_id is not None:
            matches = [b for b in s_blocks if b.subsection_id == subsection_id]
            if not matches:
                available = ", ".join(b.subsection_id for b in s_blocks)
                raise ValueError(
                    f"Subsection '{subsection_id}' not found. Available: {available}"
                )
            target_s = matches[0]

        selected_p, selected_e = _select_reader_blocks(
            all_blocks,
            subsection_id=subsection_id,
            line_range=line_range,
            all_proof_paragraphs=all_proof_paragraphs,
        )
        reader_blocks = sorted(
            selected_p + selected_e,
            key=lambda b: (b.line_start, 0 if b.kind == "P" else 1, b.line_end),
        )

        # Give the advisory the local lead-in even on single-line rechecks.
        # Keep these passages separate from the hard gate's question selection.
        lines = text.splitlines()
        starts = {b.subsection_id: b.line_start for b in s_blocks}
        previous = {}
        advisory_passages = []
        for block in sorted((b for b in all_blocks if b.kind == "P"), key=lambda b: b.line_start):
            sid = block.subsection_id
            first = previous.get(sid, starts.get(sid, 1))
            previous[sid] = block.line_start
            if subsection_id is not None and sid != subsection_id:
                continue
            if line_range and (block.line_end < line_range[0] or block.line_start > line_range[1]):
                continue
            if block.metadata.get("in_statement") and not block.metadata.get("in_proof"):
                continue
            lead_in = "\n".join(lines[first - 1:block.line_start - 1])[-2400:]
            advisory_passages.append(block.model_copy(update={
                "metadata": {**block.metadata, "reader_lead_in": lead_in},
            }))

        if not selected_p:
            return ParsedDocument(
                target_path=target_path,
                mode=mode,
                tagged_text="",
                blocks=[],
                reader_advisory_passages=advisory_passages,
                references=[],
                glossary_summary="",
                lexicon_summary=lexicon_summary,
                deterministic_defects=[],
                quantitative_signals=signals,
            )

        parent_b_ids = {
            str(p.metadata["parent_block_id"])
            for p in selected_p
            if p.metadata.get("parent_block_id")
        }
        for p in selected_p:
            if p.metadata.get("reader_transition_candidate") and p.metadata.get("preceding_block_id"):
                parent_b_ids.add(str(p.metadata["preceding_block_id"]))
        enclosing_b = sorted(
            (b for b in all_blocks if b.kind == "B" and b.block_id in parent_b_ids),
            key=lambda b: b.line_start,
        )

        lines = text.splitlines()
        earliest_target_line = min(
            [selected_p[0].line_start]
            + ([enclosing_b[0].line_start] if enclosing_b else [])
        )
        glossary_cutoff = (
            target_s.line_start
            if target_s is not None
            else earliest_target_line
        )
        prior_text = "\n".join(lines[: max(0, glossary_cutoff - 1)])
        glossary_summary = extract_glossary_summary(prior_text)

        context_ranges: list[tuple[int, int]] = [
            (b.line_start, b.line_end) for b in enclosing_b
        ]
        covered_b_ids = {b.block_id for b in enclosing_b}
        e_by_parent: dict[str, list] = {}
        for eq in selected_e:
            pid = eq.metadata.get("parent_paragraph_id")
            if pid:
                e_by_parent.setdefault(str(pid), []).append(eq)
        for p in selected_p:
            p_bid = p.metadata.get("parent_block_id")
            if p_bid and str(p_bid) in covered_b_ids:
                continue
            attached = e_by_parent.get(p.block_id, [])
            p_end = max([p.line_end] + [eq.line_end for eq in attached])
            context_ranges.append((p.line_start, p_end))
        # Merge overlapping/adjacent ranges cleanly
        merged_ranges: list[tuple[int, int]] = []
        for ls, le in sorted(context_ranges):
            if merged_ranges and ls <= merged_ranges[-1][1] + 1:
                merged_ranges[-1] = (merged_ranges[-1][0], max(merged_ranges[-1][1], le))
            else:
                merged_ranges.append((ls, le))

        filtered_refs = [
            r
            for r in all_refs
            if any(ls <= r.line_start <= le for ls, le in merged_ranges)
        ]

        # Build context-rich tagged text containing enclosing theorem/proof blocks
        # while tagging ONLY the enclosing [B] headers and target [P]/[E] spans.
        display_blocks = enclosing_b + reader_blocks
        parts: list[str] = []
        if glossary_summary.strip():
            parts.append("=== PRIOR SUBSECTIONS GLOSSARY ===")
            parts.append(glossary_summary.strip())
            parts.append("")
            parts.append("=== TARGET PROOF CONTEXT (TAGGED) ===")

        for ls, le in merged_ranges:
            slice_blocks = [
                b for b in display_blocks if ls <= b.line_start <= le
            ]
            slice_refs = [
                r for r in filtered_refs if ls <= r.line_start <= le
            ]
            parts.append(
                build_tagged_text(
                    text,
                    slice_blocks,
                    references=slice_refs,
                    glossary_summary="",
                    line_range=(ls, le),
                )
            )

        tagged_text = "\n\n".join(p for p in parts if p)
        return ParsedDocument(
            target_path=target_path,
            mode=mode,
            tagged_text=tagged_text,
            blocks=reader_blocks,
            reader_advisory_passages=advisory_passages,
            references=filtered_refs,
            glossary_summary=glossary_summary,
            lexicon_summary=lexicon_summary,
            deterministic_defects=[],
            quantitative_signals=signals,
        )

    if mode == "section-check":
        s_blocks = sorted(
            (b for b in all_blocks if b.kind == "S"),
            key=lambda b: b.line_start,
        )
        if not s_blocks:
            raise ValueError("No subsections found in Typst document.")

        if subsection_id is None:
            target_s = s_blocks[-1]
        else:
            matches = [b for b in s_blocks if b.subsection_id == subsection_id]
            if not matches:
                available = ", ".join(b.subsection_id for b in s_blocks)
                raise ValueError(
                    f"Subsection '{subsection_id}' not found. Available: {available}"
                )
            target_s = matches[0]

        lines = text.splitlines()
        prior_text = "\n".join(lines[: max(0, target_s.line_start - 1)])
        glossary_summary = extract_glossary_summary(prior_text)

        filtered_blocks = [
            b for b in all_blocks if b.subsection_id == target_s.subsection_id
        ]
        filtered_refs = [
            r for r in all_refs if r.subsection_id == target_s.subsection_id
        ]
        section_metrics = {
            sid: m
            for sid, m in signals.subsection_metrics.items()
            if sid == target_s.subsection_id
        }
        section_signals = signals.model_copy(
            update={
                "subsection_metrics": section_metrics,
                "subsection_density_ratio_tail_vs_head": None,
                "tail_collapse_warning": False,
            }
        )
        tagged_text = build_tagged_text(
            text,
            filtered_blocks,
            references=filtered_refs,
            glossary_summary=glossary_summary,
            line_range=(target_s.line_start, target_s.line_end),
        )
        det_defects: list[DefectItem] = (
            check_lexicon_deterministically(
                text,
                lexicon_obj,
                blocks=all_blocks,
                subsection_id=target_s.subsection_id,
            )
            if lexicon_obj is not None
            else []
        )
        det_defects.extend(
            check_formulaic_purpose_staccato(
                text,
                blocks=all_blocks,
                subsection_id=target_s.subsection_id,
            )
        )
        det_defects.sort(key=lambda d: (d.line_start, d.template_id, d.block_id))
        return ParsedDocument(
            target_path=target_path,
            mode=mode,
            tagged_text=tagged_text,
            blocks=filtered_blocks,
            references=filtered_refs,
            glossary_summary=glossary_summary,
            lexicon_summary=lexicon_summary,
            deterministic_defects=det_defects,
            quantitative_signals=section_signals,
        )

    tagged_text = build_tagged_text(
        text,
        all_blocks,
        references=all_refs,
    )
    det_defects_doc: list[DefectItem] = (
        check_lexicon_deterministically(
            text,
            lexicon_obj,
            blocks=all_blocks,
        )
        if lexicon_obj is not None
        else []
    )
    det_defects_doc.extend(
        check_formulaic_purpose_staccato(
            text,
            blocks=all_blocks,
        )
    )
    det_defects_doc.sort(key=lambda d: (d.line_start, d.template_id, d.block_id))
    return ParsedDocument(
        target_path=target_path,
        mode=mode,
        tagged_text=tagged_text,
        blocks=all_blocks,
        references=all_refs,
        glossary_summary="",
        lexicon_summary=lexicon_summary,
        deterministic_defects=det_defects_doc,
        quantitative_signals=signals,
    )


def parse_typst_file(
    path: str | Path,
    mode: EvaluationMode = "document-check",
    subsection_id: str | None = None,
    repo_root: str | Path | None = None,
    line_range: tuple[int, int] | None = None,
    all_proof_paragraphs: bool = False,
    lexicon_path: str | Path | None = None,
    *,
    logical_target: Path | None = None,
) -> ParsedDocument:
    """Read and parse a Typst file from disk into a ParsedDocument."""
    file_path = Path(path)
    text = file_path.read_text(encoding="utf-8")
    return parse_typst_text(
        text,
        target_path=str(logical_target if logical_target is not None else file_path),
        mode=mode,
        subsection_id=subsection_id,
        repo_root=repo_root,
        line_range=line_range,
        all_proof_paragraphs=all_proof_paragraphs,
        lexicon_path=lexicon_path,
        source_is_snapshot=logical_target is not None,
    )


__all__ = [
    "build_tagged_text",
    "compute_quantitative_signals",
    "extract_and_resolve_references",
    "extract_blocks",
    "extract_glossary_summary",
    "index_repo_targets",
    "infer_repo_root",
    "parse_typst_file",
    "parse_typst_text",
]
