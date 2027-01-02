"""Deterministic quantitative density and tail-collapse metrics for Typst notes."""

from __future__ import annotations

import re

from math_agent_linter.models import BlockSpan, QuantitativeSignals
from math_agent_linter.parser.blocks import _BOILERPLATE_LINE_RE, _WORD_RE

_INLINE_MATH_RE = re.compile(r"\$[^$\n]+\$")


def _count_prose_lines_in_range(
    lines: list[str],
    line_start: int,
    line_end: int,
    eq_line_ranges: list[tuple[int, int]],
) -> int:
    """Count non-empty prose lines outside display-math equations."""
    in_eq_lines: set[int] = set()
    for eq_s, eq_e in eq_line_ranges:
        for ln in range(eq_s, eq_e + 1):
            in_eq_lines.add(ln)

    count = 0
    for ln_no in range(max(1, line_start), min(len(lines), line_end) + 1):
        if ln_no in in_eq_lines:
            continue
        raw = lines[ln_no - 1].strip()
        if not raw or raw.startswith("==") or _BOILERPLATE_LINE_RE.match(raw):
            continue
        if raw in ("$", "[", "]", "])", "],"):
            continue
        # Strip inline math and tag/ref macros before counting prose words
        no_math = _INLINE_MATH_RE.sub(" ", raw)
        no_macros = re.sub(r"#\([A-Za-z_][A-Za-z0-9_]*\.(?:tag|ref)\)\([^)]*\)", " ", no_math)
        no_macros = re.sub(r"#[A-Za-z_][A-Za-z0-9_-]*", " ", no_macros)
        if len(_WORD_RE.findall(no_macros)) >= 3:
            count += 1
    return count


def density_subsection_ids(
    blocks: list[BlockSpan], metrics: dict[str, dict[str, float]]
) -> list[str]:
    """Ordered sections used by both the global density split and scoped gate."""
    sections = sorted((b for b in blocks if b.kind == "S"), key=lambda b: b.line_start)
    numbered = sum(s.subsection_id != "S00" for s in sections)
    ids = []
    for section in sections:
        sid = section.subsection_id
        if sid == "S00" and numbered:
            m = metrics.get(sid, {})
            has_math = any(m.get(k, 0) for k in ("theorem_block_count", "proof_count", "display_eq_count"))
            empty = not m.get("prose_lines") and not m.get("visual_count")
            short = numbered >= 2 and section.line_end - section.line_start + 1 < 25
            if not has_math and (empty or short):
                continue
        ids.append(sid)
    return ids


def compute_quantitative_signals(
    text: str,
    blocks: list[BlockSpan],
    *,
    allow_tail_collapse: bool = True,
) -> QuantitativeSignals:
    """Compute per-subsection structural density and tail-collapse signals."""
    lines = text.splitlines()
    s_blocks = sorted(
        (b for b in blocks if b.kind == "S"),
        key=lambda b: b.line_start,
    )
    if not s_blocks:
        return QuantitativeSignals()

    # Pre-group blocks by subsection_id
    by_sub: dict[str, list[BlockSpan]] = {s.subsection_id: [] for s in s_blocks}
    for blk in blocks:
        if blk.kind != "S" and blk.subsection_id in by_sub:
            by_sub[blk.subsection_id].append(blk)

    subsection_metrics: dict[str, dict[str, float]] = {}

    for s_blk in s_blocks:
        sid = s_blk.subsection_id
        sub_blocks = by_sub[sid]

        e_blocks = [b for b in sub_blocks if b.kind == "E"]
        b_blocks = [b for b in sub_blocks if b.kind == "B"]
        v_blocks = [b for b in sub_blocks if b.kind == "V"]

        eq_math_ranges = [
            (
                int(e.metadata.get("math_line_start", e.line_start)),
                int(e.metadata.get("math_line_end", e.line_end)),
            )
            for e in e_blocks
        ]
        prose_lines = float(
            _count_prose_lines_in_range(
                lines, s_blk.line_start, s_blk.line_end, eq_math_ranges
            )
        )
        display_eq_count = float(len(e_blocks))
        theorem_block_count = float(
            sum(1 for b in b_blocks if b.metadata.get("block_type") != "proof")
        )
        proof_lengths: list[int] = []
        for b in b_blocks:
            if b.metadata.get("has_proof"):
                p_start = int(b.metadata.get("proof_line_start", b.line_start))
                p_end = int(b.metadata.get("proof_line_end", b.line_end))
                proof_lengths.append(max(1, p_end - p_start + 1))
        proof_count = float(len(proof_lengths))
        visual_count = float(len(v_blocks))

        prose_per_theorem = round(prose_lines / max(1.0, theorem_block_count), 3)
        lines_per_proof = (
            round(sum(proof_lengths) / proof_count, 3) if proof_count > 0 else 0.0
        )

        # Composite exposition density score used for tail-vs-head comparison:
        # - rewards sustained prose per theorem (capped so 0-theorem sections don't inflate head)
        # - rewards detailed proofs when proofs are present (neutral 17.5 when no proofs)
        # - rewards visual aids (capped at 3)
        capped_ppt = min(prose_per_theorem, 30.0)
        proof_term = (
            0.5 * min(lines_per_proof, 40.0) if proof_count > 0 else 17.5
        )
        visual_term = 3.0 * min(visual_count, 3.0)
        exposition_density = round(capped_ppt + proof_term + visual_term, 3)

        subsection_metrics[sid] = {
            "prose_lines": prose_lines,
            "display_eq_count": display_eq_count,
            "theorem_block_count": theorem_block_count,
            "proof_count": proof_count,
            "visual_count": visual_count,
            "prose_per_theorem": prose_per_theorem,
            "lines_per_proof": lines_per_proof,
            "exposition_density": exposition_density,
        }

    substantive_ids = density_subsection_ids(s_blocks, subsection_metrics)
    if not allow_tail_collapse or len(substantive_ids) < 2:
        return QuantitativeSignals(
            subsection_metrics=subsection_metrics,
            subsection_density_ratio_tail_vs_head=None,
            tail_collapse_warning=False,
        )

    mid = len(substantive_ids) // 2
    head_ids = substantive_ids[:mid]
    tail_ids = substantive_ids[mid:]

    head_density = sum(
        subsection_metrics[sid]["exposition_density"] for sid in head_ids
    ) / len(head_ids)
    tail_density = sum(
        subsection_metrics[sid]["exposition_density"] for sid in tail_ids
    ) / len(tail_ids)
    overall_density = sum(
        subsection_metrics[sid]["exposition_density"] for sid in substantive_ids
    ) / len(substantive_ids)
    first_density = subsection_metrics[substantive_ids[0]]["exposition_density"]

    tail_theorems = sum(
        subsection_metrics[sid]["theorem_block_count"] for sid in tail_ids
    )
    tail_proofs = sum(
        subsection_metrics[sid]["proof_count"] for sid in tail_ids
    )
    low_absolute_density = (
        tail_theorems >= 1.0
        and tail_proofs >= 1.0
        and (tail_density < 18.0 or overall_density < 18.0)
    )

    ratio_tail_vs_head = (
        round(tail_density / head_density, 4) if head_density > 0 else 1.0
    )
    ratio_tail_vs_first = (
        tail_density / first_density if first_density > 0 else 1.0
    )

    tail_collapse_warning = bool(
        (ratio_tail_vs_head < 0.75 and tail_density < 28.0)
        or (ratio_tail_vs_first < 0.55 and tail_density < 22.0)
        or (ratio_tail_vs_head < 0.55)
        or low_absolute_density
    )

    return QuantitativeSignals(
        subsection_metrics=subsection_metrics,
        subsection_density_ratio_tail_vs_head=ratio_tail_vs_head,
        tail_collapse_warning=tail_collapse_warning,
    )
