"""Conjunctive gate evaluation, soft router weighting, Tier-1 veto gate, and auxiliary convergence scoring."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from math_agent_linter.catalog import (
    READER_CHECK_TEMPLATE_IDS,
    ROUTER_CONDITIONS,
    TEMPLATES_BY_ID,
    TIER1_TEMPLATE_IDS,
)
from math_agent_linter.models import (
    DecisionAnswer,
    DefectItem,
    DefectSeverity,
    EvaluationReport,
    ParsedDocument,
    QuestionSpec,
    ResolvedReference,
)
from math_agent_linter.parser.density import density_subsection_ids

CORE_MAJOR_TEMPLATES: frozenset[str] = frozenset(
    {
        "S_exposition_density",
        "S_missing_visual_aid",
        "B_logical_granularity",
        "B_unstructured_multi_check",
        "B_proof_arc_coherence",
        "B_definition_rationale",
        "E_purpose_stated_before",
        "E_spatial_deixis_prose",
        "P_verbal_algebra",
        "P_lexical_drift",
        "P_register_shorthand",
        "P_fuzzy_metaphor_verb",
        "P_unlinked_mention",
        "P_missing_state_gap",
        "P_repeated_tool_no_contrast",
        "P_missing_justification",
        "P_transition_motivation",
        "P_missing_paragraph_break",
        "P_spurious_paragraph_break",
        "L_avoided_register_term",
        "L_unintroduced_term",
        "L_formulaic_purpose_staccato",
        "V_unambiguous_mapping",
        "V_rendered_legibility",
    }
)

# Core empirical failure-pattern templates (SPEC.md §2.2).
ANTI_DILUTION_DEFECT_TEMPLATES: frozenset[str] = frozenset(
    {
        "S_exposition_density",
        "S_missing_visual_aid",
        "B_logical_granularity",
        "B_unstructured_multi_check",
        "B_proof_arc_coherence",
        "B_definition_rationale",
        "E_purpose_stated_before",
        "E_spatial_deixis_prose",
        "P_verbal_algebra",
        "P_lexical_drift",
        "P_register_shorthand",
        "P_fuzzy_metaphor_verb",
        "P_unlinked_mention",
        "P_missing_state_gap",
        "P_repeated_tool_no_contrast",
        "P_missing_justification",
        "P_transition_motivation",
        "P_missing_paragraph_break",
        "P_spurious_paragraph_break",
        "V_nontrivial_value",
        "V_unambiguous_mapping",
        "V_rendered_legibility",
    }
)

# Tier A — single-hit severe structural blockers: one high-confidence hit blocks immediately.
# (Tier-1 math templates and document title/legibility templates are also single-hit, via
# their dedicated `tier1_math_gate_passed` / `rendered_legibility_passed` predicates.)
TIER_A_SINGLE_HIT_TEMPLATES: frozenset[str] = frozenset(
    {
        "S_exposition_density",
        "S_missing_visual_aid",
        "S_fake_dilemma",
        "B_logical_granularity",
        "B_unstructured_multi_check",
        "V_unambiguous_mapping",
        "P_fuzzy_metaphor_verb",
        "P_lexical_drift",
        "P_unlinked_mention",
        "P_missing_justification",
        "L_avoided_register_term",
        "L_unintroduced_term",
        "L_formulaic_purpose_staccato",
    }
)

# Tier B — local polish blockers asked once per equation/paragraph/subsection. Long
# subsections ask dozens of these, so a single hit is expected by multiple testing alone;
# full-subsection gating therefore requires a quorum, while scoped `--lines` windows and
# `reader-check` paragraphs stay strict (any hit blocks).
TIER_B_LOCAL_POLISH_TEMPLATES: frozenset[str] = frozenset(
    {
        "E_purpose_stated_before",
        "E_spatial_deixis_prose",
        "P_verbal_algebra",
        "P_missing_state_gap",
        "P_repeated_tool_no_contrast",
        "P_transition_motivation",
        "P_register_shorthand",
        "P_missing_paragraph_break",
        "P_spurious_paragraph_break",
        "B_proof_arc_coherence",
        "B_definition_rationale",
        "S_baseline_bottleneck",
        "S_interpretation",
        "V_nontrivial_value",
    }
)

# All structural/cognitive templates checked by `core_defects_passed`.
BLOCKING_CORE_TEMPLATES: frozenset[str] = (
    TIER_A_SINGLE_HIT_TEMPLATES | TIER_B_LOCAL_POLISH_TEMPLATES
)

SEVERITY_RANK: dict[DefectSeverity, int] = {
    "critical": 0,
    "major": 1,
    "minor": 2,
}


@dataclass(frozen=True)
class ScoringConfig:
    """Configurable thresholds and weights for conjunctive gating and auxiliary scoring."""

    pass_threshold: float = 0.75
    tier1_defect_threshold: float = 0.50
    tier1_veto_threshold: float = 0.70
    tier1_veto_confidence: float = 0.78
    tier1_score_cap: float = 0.50
    defect_report_threshold: float = 0.50
    major_defect_threshold: float = 0.75
    low_confidence_threshold: float = 0.65
    # Router continuous activation thresholds
    router_min_weight: float = 0.05
    router_defect_min_weight: float = 0.35
    # Unwarped auxiliary rubric importance weights
    subsection_template_weight: float = 2.5
    core_template_weight: float = 2.0
    default_template_weight: float = 1.0
    quant_compression_weight: float = 22.0
    # Conjunctive Gate thresholds (calibrated strictly on Train split)
    core_gate_defect_threshold: float = 0.78
    core_gate_confidence_threshold: float = 0.78
    # Tier B local-polish quorum (full-subsection gating only)
    min_local_polish_count: int = 2
    min_local_polish_rate: float = 0.10
    local_polish_cluster_count: int = 5
    local_polish_single_hit_threshold: float = 0.95
    legibility_major_threshold: float = 0.65
    reader_check_floor: float = 0.65
    reader_discourse_activation_threshold: float = 0.50
    # Local block defect concentration gate (section-check & document-check)
    local_concentration_prob_threshold: float = 0.60
    local_concentration_conf_threshold: float = 0.60
    local_concentration_min_defects: int = 3
    local_concentration_two_hit_max_prob: float = 0.70
    local_concentration_two_hit_second_prob: float = 0.55
    local_concentration_two_hit_sum_prob: float = 1.30
    # Quantitative structural density thresholds
    quant_min_prose_per_theorem: float = 7.0
    quant_multi_proof_min_lines: float = 18.0
    quant_multi_proof_min_density: float = 16.0
    quant_single_proof_min_lines: float = 12.0
    quant_single_proof_min_density: float = 14.0


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def linear_percentile(values: Sequence[float], q: float) -> float:
    """Compute linear-interpolated percentile `q` in [0, 100] (matching numpy linear)."""
    if not values:
        raise ValueError("Cannot compute percentile of an empty sequence")
    xs = sorted(float(v) for v in values)
    if len(xs) == 1:
        return xs[0]
    pos = (q / 100.0) * (len(xs) - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return xs[lo]
    frac = pos - lo
    return xs[lo] + frac * (xs[hi] - xs[lo])


def aggregate_subsection_scores(scores: Sequence[float]) -> float:
    """Anti-Tail-Collapse auxiliary score aggregation from SPEC.md Section 6.2.

    Computes ``0.5 * mean(S) + 0.3 * p20(S) + 0.2 * min(S)``.
    """
    if not scores:
        return 1.0
    xs = [float(s) for s in scores]
    mean_s = sum(xs) / len(xs)
    p20_s = linear_percentile(xs, 20.0)
    min_s = min(xs)
    return _clamp01(0.5 * mean_s + 0.3 * p20_s + 0.2 * min_s)


def _router_activation_weight(
    spec: QuestionSpec,
    answers: Mapping[str, DecisionAnswer],
) -> float:
    """Return continuous router activation weight in [0.0, 1.0] for a QuestionSpec."""
    if spec.direction == "router":
        return 0.0

    condition = ROUTER_CONDITIONS.get(spec.template_id)
    if condition is None:
        return 1.0

    router_template_id, allowed_choices = condition
    router_key = f"{spec.block_id}__{router_template_id}"
    router_answer = answers.get(router_key)
    if router_answer is None:
        # Standalone evaluation without router present: keep active at full weight.
        return 1.0
    if router_answer.probabilities:
        return _clamp01(
            sum(float(router_answer.probabilities.get(c, 0.0)) for c in allowed_choices)
        )
    if router_answer.choice is not None:
        return 1.0 if router_answer.choice in allowed_choices else 0.0
    return 1.0


def _is_question_active(
    spec: QuestionSpec,
    answers: Mapping[str, DecisionAnswer],
) -> bool:
    """Return True if a question has non-negligible router activation weight."""
    return _router_activation_weight(spec, answers) >= 0.05


def _score_single_answer(
    spec: QuestionSpec,
    answer: DecisionAnswer,
) -> tuple[float, float, str]:
    """Return `(raw_quality_score, defect_probability, prescription)` for one answer."""
    prescription = spec.prescription

    if spec.direction == "requirement":
        noul = 0.5 if answer.noul is None else _clamp01(answer.noul)
        return noul, 1.0 - noul, prescription

    if spec.direction == "defect":
        noul = 0.5 if answer.noul is None else _clamp01(answer.noul)
        return 1.0 - noul, noul, prescription

    if spec.direction == "scale":
        max_scale = (
            float(max(len(spec.criteria) - 1, 1))
            if isinstance(spec.criteria, list) and len(spec.criteria) >= 2
            else 2.0
        )
        raw_score = 0.0 if answer.score is None else float(answer.score)
        quality = _clamp01(raw_score / max_scale)
        return quality, 1.0 - quality, prescription

    if spec.direction == "application":
        quality = _clamp01(answer.probabilities.get("compatible", float(answer.choice == "compatible")))
        reason = {
            "converse": "Check the reversed implication or give an independent proof.",
            "missing_premise": "Identify and establish each hypothesis used at this step.",
        }.get(answer.choice, "Review the application against the cited statement.")
        return quality, 1.0 - quality, f"{reason} {prescription}"

    if spec.direction == "balance":
        if "balanced" in answer.probabilities:
            quality = _clamp01(answer.probabilities["balanced"])
        else:
            quality = 1.0 if answer.choice == "balanced" else 0.0
        defect_prob = 1.0 - quality
        if answer.choice == "footnote_spam":
            prescription = (
                "Remove redundant footnotes on elementary algebra and consolidate "
                "recurring explanations into concise main-text prose."
            )
        elif answer.choice == "missing_justification":
            prescription = (
                "Add a concise justification or explicit citation for the "
                "nontrivial theorem, identity, or borrowed convention."
            )
        return quality, defect_prob, prescription

    raise ValueError(f"Cannot score non-scored direction {spec.direction!r}")


def _template_weight(spec: QuestionSpec, config: ScoringConfig) -> float:
    """Assign principled structural importance weights for auxiliary rubric expectations."""
    if spec.template_id == "V_rendered_legibility":
        return config.core_template_weight
    if spec.group == "S":
        if spec.template_id == "S_interpretation":
            return 1.5
        return config.subsection_template_weight
    if spec.is_tier1 or spec.template_id in TIER1_TEMPLATE_IDS:
        return config.core_template_weight
    if (
        spec.template_id in CORE_MAJOR_TEMPLATES
        or spec.template_id in ("V_nontrivial_value", "B_title_purity")
    ):
        return config.core_template_weight
    return config.default_template_weight


def _determine_severity(
    spec: QuestionSpec,
    defect_probability: float,
    config: ScoringConfig,
    *,
    confidence: float = 1.0,
    is_tier1_veto: bool = False,
) -> DefectSeverity:
    """Classify defect severity, emitting `critical` ONLY when Tier-1 veto trips."""
    if spec.is_tier1 or spec.template_id in TIER1_TEMPLATE_IDS:
        if is_tier1_veto:
            return "critical"
        return "major" if defect_probability >= config.major_defect_threshold else "minor"
    if spec.template_id == "V_rendered_legibility":
        if (
            defect_probability >= config.legibility_major_threshold
            and confidence >= config.low_confidence_threshold
        ):
            return "major"
        return "minor"
    if spec.template_id == "P_footnote_spam":
        return "minor"
    if (
        spec.template_id in CORE_MAJOR_TEMPLATES
        or spec.template_id == "B_title_purity"
        or defect_probability >= config.major_defect_threshold
    ):
        return "major"
    return "minor"


def _build_block_lookup(
    doc: ParsedDocument,
) -> dict[str, tuple[str, int, int]]:
    """Map `block_id` -> `(subsection_id, line_start, line_end)`."""
    lookup: dict[str, tuple[str, int, int]] = {}
    for block in doc.blocks:
        lookup[block.block_id] = (block.subsection_id, block.line_start, block.line_end)
    for ref in doc.references:
        if ref.block_id not in lookup:
            lookup[ref.block_id] = (ref.subsection_id, ref.line_start, ref.line_end)
    return lookup


def _is_quantitatively_compressed(
    metrics: Mapping[str, float],
    config: ScoringConfig | None = None,
) -> bool:
    """General structural detector for multi-theorem textbook summary compression.

    Triggers when a subsection stacks multiple theorem/definition blocks with low
    explanatory prose per block and compressed proof(s) / low overall exposition
    density (SPEC.md §§2.2 & 6.3).
    """
    cfg = config or ScoringConfig()
    thm = float(metrics.get("theorem_block_count", 0.0))
    prf = float(metrics.get("proof_count", 0.0))
    prose_per_thm = float(metrics.get("prose_per_theorem", 999.0))
    lines_per_prf = float(metrics.get("lines_per_proof", 999.0))
    exp_density = float(metrics.get("exposition_density", 999.0))
    if thm < 2.0 or prf < 1.0 or prose_per_thm >= cfg.quant_min_prose_per_theorem:
        return False
    if prf >= 2.0:
        return (
            lines_per_prf < cfg.quant_multi_proof_min_lines
            and exp_density < cfg.quant_multi_proof_min_density
        )
    return (
        lines_per_prf < cfg.quant_single_proof_min_lines
        and exp_density < cfg.quant_single_proof_min_density
    )


def _is_blocking_core_defect(
    defect: DefectItem,
    mode: str,
    cfg: ScoringConfig,
) -> bool:
    """Return True iff `defect` trips the high-confidence `core_defects_passed` gate."""
    if defect.template_id not in BLOCKING_CORE_TEMPLATES:
        return False
    # In text-only section-check, visual CeTZ diagrams have no rendered PNGs.
    if mode == "section-check" and defect.template_id == "V_unambiguous_mapping":
        return False
    return (
        defect.defect_probability >= cfg.core_gate_defect_threshold
        and defect.confidence >= cfg.core_gate_confidence_threshold
    )


def evaluate_core_gate(
    defects: Sequence[DefectItem],
    *,
    mode: str,
    cfg: ScoringConfig,
    evaluated_block_counts: Mapping[str, int] | None = None,
    strict_local: bool = False,
) -> dict[str, Any]:
    """Pure two-tier `core_defects_passed` predicate.

    Tier A: any high-confidence hit blocks. Tier B: with ``strict_local`` any hit blocks;
    otherwise a subsection blocks only when its hits reach the quorum
    (``count >= min_local_polish_count`` and ``count / evaluated_blocks >=
    min_local_polish_rate``) or one hit has ``min(p, conf) >=
    local_polish_single_hit_threshold``.
    """
    counts = dict(evaluated_block_counts or {})
    tier_a_ids: list[str] = []
    tier_b_hits: dict[str, list[DefectItem]] = {}
    for d in defects:
        if not _is_blocking_core_defect(d, mode, cfg):
            continue
        if d.template_id in TIER_A_SINGLE_HIT_TEMPLATES:
            tier_a_ids.append(f"{d.block_id}__{d.template_id}")
        else:
            tier_b_hits.setdefault(d.subsection_id, []).append(d)

    tier_b_ids: list[str] = []
    quorum: dict[str, dict[str, Any]] = {}
    for sid, hits in tier_b_hits.items():
        n_eval = max(1, int(counts.get(sid, len(hits))))
        rate = len(hits) / n_eval
        single = any(
            min(h.defect_probability, h.confidence)
            >= cfg.local_polish_single_hit_threshold
            for h in hits
        )
        cluster = len(hits) >= cfg.local_polish_cluster_count
        if strict_local:
            blocked = True
        else:
            blocked = (
                single
                or cluster
                or (
                    len(hits) >= cfg.min_local_polish_count
                    and rate >= cfg.min_local_polish_rate
                )
            )
        quorum[sid] = {
            "hits": len(hits),
            "evaluated_blocks": n_eval,
            "rate": round(rate, 4),
            "single_hit_override": single,
            "cluster_override": cluster,
            "blocked": blocked,
        }
        if blocked:
            tier_b_ids.extend(f"{h.block_id}__{h.template_id}" for h in hits)

    tier_a_passed = not tier_a_ids
    tier_b_passed = not tier_b_ids
    return {
        "passed": tier_a_passed and tier_b_passed,
        "tier_a_passed": tier_a_passed,
        "tier_b_passed": tier_b_passed,
        "tier_a_blocking_ids": tier_a_ids,
        "tier_b_blocking_ids": tier_b_ids,
        "blocking_core_defect_ids": tier_a_ids + tier_b_ids,
        "local_polish_mode": "strict" if strict_local else "quorum",
        "local_polish_quorum": quorum,
    }


_CONCENTRATION_ELIGIBLE_TEMPLATES: frozenset[str] = (
    CORE_MAJOR_TEMPLATES | TIER1_TEMPLATE_IDS | frozenset({"B_title_purity"})
)


def _reader_discourse_e_role_weight(
    equation_ids: Sequence[str],
    answers: Mapping[str, DecisionAnswer],
) -> float:
    """Return max E_role activation weight for `{operator_transfer, nontrivial_derivation}`."""
    active_choices = ROUTER_CONDITIONS["E_purpose_stated_before"][1]
    max_w = 0.0
    for eid in equation_ids:
        ans = answers.get(f"{eid}__E_role")
        if ans is None:
            continue
        if ans.probabilities:
            w = _clamp01(
                sum(float(ans.probabilities.get(c, 0.0)) for c in active_choices)
            )
        elif ans.choice is not None:
            w = 1.0 if ans.choice in active_choices else 0.0
        else:
            w = 0.0
        if w > max_w:
            max_w = w
    return max_w


def evaluate_local_block_concentration(
    doc: ParsedDocument,
    defects: Sequence[DefectItem],
    *,
    mode: str,
    cfg: ScoringConfig,
) -> dict[str, Any]:
    """Detect when a single `[P]` (+ attached `[E]`) or `[B]` block concentrates
    multiple distinct non-minor defects even if each sits below the Tier-A/B ceiling.
    """
    if mode == "reader-check":
        return {"passed": True, "concentrated_defect_blocks": []}

    blocks_by_id = {b.block_id: b for b in doc.blocks}
    p_blocks = [b for b in doc.blocks if b.kind == "P"]

    e_to_parent_p: dict[str, str] = {}
    for pb in p_blocks:
        for eid in pb.metadata.get("equation_ids", []):
            e_to_parent_p[str(eid)] = pb.block_id
    for blk in doc.blocks:
        if blk.kind != "E":
            continue
        pid = blk.metadata.get("parent_paragraph_id")
        if pid is not None and str(pid) in blocks_by_id and blocks_by_id[str(pid)].kind == "P":
            e_to_parent_p[blk.block_id] = str(pid)
        elif blk.block_id not in e_to_parent_p:
            for pb in p_blocks:
                if (
                    pb.subsection_id == blk.subsection_id
                    and pb.line_start <= blk.line_start
                    and blk.line_end <= pb.line_end
                ):
                    e_to_parent_p[blk.block_id] = pb.block_id
                    break

    grouped: dict[str, list[DefectItem]] = {}
    grouped_two_hit: dict[str, list[DefectItem]] = {}
    for d in defects:
        if d.template_id not in _CONCENTRATION_ELIGIBLE_TEMPLATES:
            continue
        blk = blocks_by_id.get(d.block_id)
        if blk is None:
            continue
        group_bid: str | None = None
        if blk.kind in ("P", "B"):
            group_bid = blk.block_id
        elif blk.kind == "E":
            if blk.block_id in e_to_parent_p:
                group_bid = e_to_parent_p[blk.block_id]
            else:
                parent_bid = blk.metadata.get("parent_block_id")
                if (
                    parent_bid is not None
                    and str(parent_bid) in blocks_by_id
                    and blocks_by_id[str(parent_bid)].kind == "B"
                ):
                    group_bid = str(parent_bid)
        if group_bid is None:
            continue
        if (
            d.defect_probability >= cfg.local_concentration_prob_threshold
            and d.confidence >= cfg.local_concentration_conf_threshold
        ):
            grouped.setdefault(group_bid, []).append(d)
        if (
            d.defect_probability >= cfg.local_concentration_two_hit_second_prob
            and d.confidence >= cfg.local_concentration_two_hit_second_prob
        ):
            grouped_two_hit.setdefault(group_bid, []).append(d)

    concentrated: list[dict[str, Any]] = []
    for group_bid in sorted(set(grouped) | set(grouped_two_hit)):
        three_defects = grouped.get(group_bid, [])
        three_tids = sorted({d.template_id for d in three_defects})
        has_three_hit = len(three_tids) >= cfg.local_concentration_min_defects

        two_defects = grouped_two_hit.get(group_bid, [])
        best_by_tid: dict[str, DefectItem] = {}
        for d in two_defects:
            prev = best_by_tid.get(d.template_id)
            if prev is None or d.defect_probability > prev.defect_probability:
                best_by_tid[d.template_id] = d
        has_two_hit = False
        if len(best_by_tid) >= 2:
            top_two = sorted(
                best_by_tid.values(),
                key=lambda item: (-item.defect_probability, item.template_id),
            )[:2]
            p1, p2 = top_two[0].defect_probability, top_two[1].defect_probability
            has_two_hit = (
                p1 >= cfg.local_concentration_two_hit_max_prob
                and p2 >= cfg.local_concentration_two_hit_second_prob
                and (p1 + p2) >= cfg.local_concentration_two_hit_sum_prob
            )

        if not (has_three_hit or has_two_hit):
            continue

        grp_defects = three_defects if has_three_hit else list(best_by_tid.values())
        distinct_tids = sorted({d.template_id for d in grp_defects})
        grp_blk = blocks_by_id[group_bid]
        concentrated.append(
            {
                "block_id": group_bid,
                "kind": grp_blk.kind,
                "subsection_id": grp_blk.subsection_id,
                "line_start": grp_blk.line_start,
                "line_end": grp_blk.line_end,
                "distinct_defect_count": len(distinct_tids),
                "template_ids": distinct_tids,
                "defect_ids": [f"{d.block_id}__{d.template_id}" for d in grp_defects],
                "block_ids": sorted({d.block_id for d in grp_defects}),
                "max_defect_probability": round(
                    max(d.defect_probability for d in grp_defects), 4
                ),
                "min_confidence": round(min(d.confidence for d in grp_defects), 4),
            }
        )

    concentrated.sort(key=lambda item: (item["line_start"], item["block_id"]))
    return {
        "passed": len(concentrated) == 0,
        "concentrated_defect_blocks": concentrated,
    }


def _has_substantive_tail_collapse(
    doc: ParsedDocument,
    defects: Sequence[DefectItem],
) -> bool:
    """Return True when `tail_collapse_warning` reflects genuine structural tail collapse.

    Filters out tiny single-sentence page-mapping stubs (where every subsection has
    at most 1 theorem block, <= 2 prose lines, and zero `S_exposition_density` defects).
    """
    if not doc.quantitative_signals.tail_collapse_warning:
        return False
    metrics_map = doc.quantitative_signals.subsection_metrics
    if (
        len(metrics_map) >= 2
        and all(
            float(m.get("theorem_block_count", 0.0)) <= 1.0
            for m in metrics_map.values()
        )
        and not any(d.template_id == "S_exposition_density" for d in defects)
    ):
        return False
    return True


def _in_line_range(
    group: str,
    line_start: int,
    line_end: int,
    line_range: tuple[int, int],
) -> bool:
    """Return True if a block overlaps `line_range` (excluding coarse `[S]` unless mostly covered)."""
    r_start, r_end = line_range
    if line_start > r_end or r_start > line_end:
        return False
    if group == "S":
        span = max(1, line_end - line_start + 1)
        overlap = min(line_end, r_end) - max(line_start, r_start) + 1
        return overlap >= 0.5 * span
    return True


def validate_scoring_range(doc: ParsedDocument, line_range: tuple[int, int] | None) -> None:
    if line_range is None:
        return
    start, end = line_range
    if start < 1 or end < start:
        raise ValueError(f"Invalid line_range {line_range!r}: expected 1 <= start <= end")
    # A valid reader-check selection can legitimately have no proof paragraphs.
    if doc.mode != "reader-check" and not any(
        start <= block.line_end and block.line_start <= end
        for group in (doc.blocks, doc.references) for block in group
    ):
        raise ValueError(f"--lines {start}:{end} outside the selected document blocks")


def score_document(
    doc: ParsedDocument,
    questions: Sequence[QuestionSpec],
    answers: Mapping[str, DecisionAnswer],
    *,
    config: ScoringConfig | None = None,
    line_range: tuple[int, int] | None = None,
) -> EvaluationReport:
    """Aggregate Decisions API answers and quantitative signals via Conjunctive Gate + unwarped score."""
    validate_scoring_range(doc, line_range)
    cfg = config or ScoringConfig()
    block_lookup = _build_block_lookup(doc)
    ref_lookup: dict[str, ResolvedReference] = {
        ref.block_id: ref for ref in doc.references
    }

    # Per-subsection list of (effective_quality, weight) tuples for unwarped expectation
    subsection_weighted_scores: dict[str, list[tuple[float, float]]] = {}
    subsection_evaluated_blocks: dict[str, set[str]] = {}
    defects: list[DefectItem] = []
    emitted_density_defect_idx: dict[str, int] = {}
    low_confidence_flags: list[dict[str, Any]] = []
    tier1_failed = False

    scoped_weighted_scores: list[tuple[float, float]] = []
    scoped_tier1_failed = False
    scoped_quant_compressed = False
    scoped_defects: list[DefectItem] = []
    emitted_scoped_density_idx: dict[str, int] = {}

    is_reader_mode = doc.mode == "reader-check"
    reader_para_blocks = [b for b in doc.blocks if b.kind == "P"] if is_reader_mode else []
    block_to_reader_para: dict[str, str] = {}
    reader_para_eq_ids: dict[str, list[str]] = {}
    reader_para_discourse_weight: dict[str, float | None] = {}
    reader_para_discourse_activated: dict[str, bool] = {}
    skipped_reader_paras: set[str] = set()
    discourse_suppressed_reader_paras: set[str] = set()
    if is_reader_mode:
        for pb in reader_para_blocks:
            block_to_reader_para[pb.block_id] = pb.block_id
            reader_para_eq_ids[pb.block_id] = [
                str(eid) for eid in pb.metadata.get("equation_ids", [])
            ]
        for blk in doc.blocks:
            if blk.kind == "E":
                pid = blk.metadata.get("parent_paragraph_id")
                resolved_pid: str | None = None
                if pid and str(pid) in block_to_reader_para:
                    resolved_pid = str(pid)
                else:
                    for pb in reader_para_blocks:
                        if blk.block_id in reader_para_eq_ids.get(pb.block_id, []):
                            resolved_pid = pb.block_id
                            break
                        if (
                            pb.subsection_id == blk.subsection_id
                            and pb.line_start <= blk.line_start <= pb.line_end
                        ):
                            resolved_pid = pb.block_id
                            break
                if resolved_pid is not None:
                    block_to_reader_para[blk.block_id] = resolved_pid
                    if blk.block_id not in reader_para_eq_ids[resolved_pid]:
                        reader_para_eq_ids[resolved_pid].append(blk.block_id)

        for pb in reader_para_blocks:
            is_cand = bool(pb.metadata.get("reader_discourse_candidate", False)) and not bool(
                pb.metadata.get("in_proof", False)
            )
            is_trans_cand = bool(pb.metadata.get("reader_transition_candidate", False))
            if is_cand:
                e_w = _reader_discourse_e_role_weight(
                    reader_para_eq_ids.get(pb.block_id, []), answers
                )
                reader_para_discourse_weight[pb.block_id] = e_w
                if e_w >= cfg.reader_discourse_activation_threshold:
                    reader_para_discourse_activated[pb.block_id] = True
                else:
                    reader_para_discourse_activated[pb.block_id] = False
                    if is_trans_cand:
                        discourse_suppressed_reader_paras.add(pb.block_id)
                    else:
                        skipped_reader_paras.add(pb.block_id)
            else:
                reader_para_discourse_weight[pb.block_id] = None
                reader_para_discourse_activated[pb.block_id] = True

    reader_para_weighted: dict[str, list[tuple[float, float]]] = {
        pb.block_id: [] for pb in reader_para_blocks
    }
    reader_para_defects: dict[str, int] = {pb.block_id: 0 for pb in reader_para_blocks}
    reader_para_roadmap: dict[str, float | None] = {pb.block_id: None for pb in reader_para_blocks}
    reader_para_purpose: dict[str, list[float]] = {pb.block_id: [] for pb in reader_para_blocks}
    reader_para_contrast: dict[str, float | None] = {pb.block_id: None for pb in reader_para_blocks}
    reader_para_transition: dict[str, float | None] = {pb.block_id: None for pb in reader_para_blocks}

    for spec in questions:
        answer = answers.get(spec.key)
        if answer is None:
            continue

        if is_reader_mode:
            r_pid_check = block_to_reader_para.get(spec.block_id)
            if r_pid_check in skipped_reader_paras:
                continue
            if (
                r_pid_check in discourse_suppressed_reader_paras
                and spec.template_id in READER_CHECK_TEMPLATE_IDS
            ):
                continue

        subsection_id, line_start, line_end = block_lookup.get(
            spec.block_id, ("S00", 1, 1)
        )

        if spec.direction == "router":
            if answer.confidence < cfg.low_confidence_threshold:
                low_confidence_flags.append(
                    {
                        "key": spec.key,
                        "block_id": spec.block_id,
                        "template_id": spec.template_id,
                        "subsection_id": subsection_id,
                        "line_start": line_start,
                        "line_end": line_end,
                        "confidence": answer.confidence,
                        "choice": answer.choice,
                        "reason": (
                            f"router confidence {answer.confidence:.2f} "
                            f"< {cfg.low_confidence_threshold:.2f}"
                        ),
                    }
                )
            continue

        router_w = _router_activation_weight(spec, answers)
        if router_w < cfg.router_min_weight:
            continue

        raw_quality, defect_prob, prescription = _score_single_answer(spec, answer)
        is_tier1 = spec.is_tier1 or (spec.template_id in TIER1_TEMPLATE_IDS)

        # Unresolved reference target guard: an empty/missing target_excerpt
        # cannot prove a mathematical contradiction; route to review flags
        # instead of issuing a false Tier-1 veto.
        unresolved_ref = False
        if spec.template_id == "R_supports_claim":
            ref_obj = ref_lookup.get(spec.block_id)
            if ref_obj is not None and not (ref_obj.target_excerpt or "").strip():
                unresolved_ref = True

        if unresolved_ref:
            low_confidence_flags.append(
                {
                    "key": spec.key,
                    "block_id": spec.block_id,
                    "template_id": spec.template_id,
                    "subsection_id": subsection_id,
                    "line_start": line_start,
                    "line_end": line_end,
                    "confidence": answer.confidence,
                    "raw_quality_score": round(raw_quality, 4),
                    "defect_probability": round(defect_prob, 4),
                    "reason": "unresolved or empty reference target_excerpt",
                }
            )
            continue

        if answer.confidence < cfg.low_confidence_threshold:
            low_confidence_flags.append(
                {
                    "key": spec.key,
                    "block_id": spec.block_id,
                    "template_id": spec.template_id,
                    "subsection_id": subsection_id,
                    "line_start": line_start,
                    "line_end": line_end,
                    "confidence": answer.confidence,
                    "raw_quality_score": round(raw_quality, 4),
                    "defect_probability": round(defect_prob, 4),
                    "reason": (
                        f"confidence {answer.confidence:.2f} "
                        f"< {cfg.low_confidence_threshold:.2f}"
                    ),
                }
            )
            penalty_scale = _clamp01(answer.confidence / cfg.low_confidence_threshold)
            effective_quality = _clamp01(1.0 - (1.0 - raw_quality) * penalty_scale)
        else:
            effective_quality = raw_quality

        weight = _template_weight(spec, cfg) * router_w
        subsection_weighted_scores.setdefault(subsection_id, []).append(
            (effective_quality, weight)
        )
        if spec.template_id in TIER_B_LOCAL_POLISH_TEMPLATES:
            subsection_evaluated_blocks.setdefault(subsection_id, set()).add(spec.block_id)
        in_scope = line_range is not None and _in_line_range(
            spec.group, line_start, line_end, line_range
        )
        if in_scope:
            scoped_weighted_scores.append((effective_quality, weight))

        reader_pid = block_to_reader_para.get(spec.block_id) if is_reader_mode else None
        if reader_pid is not None:
            reader_para_weighted[reader_pid].append((effective_quality, weight))
            if spec.template_id == "P_missing_state_gap":
                reader_para_roadmap[reader_pid] = round(effective_quality, 4)
            elif spec.template_id == "E_purpose_stated_before":
                reader_para_purpose[reader_pid].append(effective_quality)
            elif spec.template_id == "P_repeated_tool_no_contrast":
                reader_para_contrast[reader_pid] = round(effective_quality, 4)
            elif spec.template_id == "P_transition_motivation":
                reader_para_transition[reader_pid] = round(effective_quality, 4)

        is_tier1_veto = (
            is_tier1
            and defect_prob >= cfg.tier1_veto_threshold
            and answer.confidence >= cfg.tier1_veto_confidence
        )
        if is_tier1_veto:
            tier1_failed = True
            if in_scope:
                scoped_tier1_failed = True

        threshold = (
            cfg.tier1_defect_threshold if is_tier1 else cfg.defect_report_threshold
        )
        if defect_prob >= threshold and (
            router_w >= cfg.router_defect_min_weight
            or defect_prob * router_w >= threshold
        ):
            # Both checks trigger hard gates downstream. The low-confidence
            # review flag above keeps the evidence without turning it into a veto.
            if (is_tier1 or spec.template_id == "B_title_purity") and (
                answer.confidence < cfg.low_confidence_threshold
            ):
                continue
            if is_tier1 and not is_tier1_veto:
                low_confidence_flags.append(
                    {
                        "key": spec.key,
                        "block_id": spec.block_id,
                        "template_id": spec.template_id,
                        "subsection_id": subsection_id,
                        "line_start": line_start,
                        "line_end": line_end,
                        "confidence": answer.confidence,
                        "raw_quality_score": round(raw_quality, 4),
                        "defect_probability": round(defect_prob, 4),
                        "reason": "borderline Tier-1 check below hard-veto threshold",
                    }
                )
                prescription = prescription.removeprefix("[Tier-1 Math Gate]").strip()
            severity = _determine_severity(
                spec,
                defect_prob,
                cfg,
                confidence=answer.confidence,
                is_tier1_veto=is_tier1_veto,
            )
            defect_item = DefectItem(
                subsection_id=subsection_id,
                block_id=spec.block_id,
                line_start=line_start,
                line_end=line_end,
                template_id=spec.template_id,
                severity=severity,
                defect_probability=round(defect_prob, 4),
                confidence=round(answer.confidence, 4),
                prescription=prescription,
            )
            defects.append(defect_item)
            if spec.template_id == "S_exposition_density":
                emitted_density_defect_idx[subsection_id] = len(defects) - 1
            if reader_pid is not None:
                reader_para_defects[reader_pid] = reader_para_defects.get(reader_pid, 0) + 1
            if in_scope:
                scoped_defects.append(defect_item)
                if spec.template_id == "S_exposition_density":
                    emitted_scoped_density_idx[subsection_id] = len(scoped_defects) - 1

    # Deterministic quantitative structural density signal — skipped in reader-check
    quant_compressed_subs: set[str] = set()
    if not is_reader_mode:
        for sid, metrics in doc.quantitative_signals.subsection_metrics.items():
            if sid not in subsection_weighted_scores:
                continue
            if _is_quantitatively_compressed(metrics, cfg):
                quant_compressed_subs.add(sid)
                exp_density = float(metrics.get("exposition_density", 10.0))
                ppt = float(metrics.get("prose_per_theorem", 5.0))
                quant_quality = min(0.45, _clamp01(min(exp_density / 24.0, ppt / 12.0)))
                quant_defect_prob = round(_clamp01(1.0 - quant_quality), 4)
                subsection_weighted_scores[sid].append(
                    (quant_quality, cfg.quant_compression_weight)
                )

                _, s_ls, s_le = block_lookup.get(sid, (sid, 1, 1))
                density_tpl = TEMPLATES_BY_ID["S_exposition_density"]
                prev_idx = emitted_density_defect_idx.get(sid)
                if prev_idx is None:
                    quant_item = DefectItem(
                        subsection_id=sid,
                        block_id=sid,
                        line_start=s_ls,
                        line_end=s_le,
                        template_id="S_exposition_density",
                        severity="major",
                        defect_probability=quant_defect_prob,
                        confidence=0.95,
                        prescription=density_tpl.prescription,
                    )
                    defects.append(quant_item)
                    emitted_density_defect_idx[sid] = len(defects) - 1
                else:
                    prev_item = defects[prev_idx]
                    if (
                        prev_item.confidence < 0.70
                        or prev_item.defect_probability < quant_defect_prob
                    ):
                        quant_item = DefectItem(
                            subsection_id=sid,
                            block_id=sid,
                            line_start=s_ls,
                            line_end=s_le,
                            template_id="S_exposition_density",
                            severity="major",
                            defect_probability=round(
                                max(prev_item.defect_probability, quant_defect_prob), 4
                            ),
                            confidence=0.95,
                            prescription=density_tpl.prescription,
                        )
                        defects[prev_idx] = quant_item
                    else:
                        quant_item = prev_item

                if line_range is not None:
                    overlaps_compressed_block = _in_line_range(
                        "S", s_ls, s_le, line_range
                    ) or any(
                        b.subsection_id == sid
                        and b.kind == "B"
                        and _in_line_range("B", b.line_start, b.line_end, line_range)
                        for b in doc.blocks
                    )
                    if overlaps_compressed_block:
                        scoped_quant_compressed = True
                        scoped_weighted_scores.append(
                            (quant_quality, cfg.quant_compression_weight)
                        )
                        s_prev_idx = emitted_scoped_density_idx.get(sid)
                        if s_prev_idx is None:
                            scoped_defects.append(quant_item)
                            emitted_scoped_density_idx[sid] = len(scoped_defects) - 1
                        else:
                            scoped_defects[s_prev_idx] = quant_item

    # Deterministic 0-API lexicon/register defects (skipped in reader-check)
    if not is_reader_mode:
        for det_d in getattr(doc, "deterministic_defects", ()) or ():
            defects.append(det_d)
            subsection_weighted_scores.setdefault(det_d.subsection_id, []).append(
                (0.0, cfg.core_template_weight)
            )
            if line_range is not None and _in_line_range(
                "P", det_d.line_start, det_d.line_end, line_range
            ):
                scoped_defects.append(det_d)
                scoped_weighted_scores.append((0.0, cfg.core_template_weight))

    # Unwarped auxiliary convergence score per subsection (pure weighted expectation)
    subsection_scores: dict[str, float] = {}
    for sid, weighted_vals in subsection_weighted_scores.items():
        if not weighted_vals:
            continue
        total_w = sum(w for _, w in weighted_vals)
        base_score = (
            sum(val * w for val, w in weighted_vals) / total_w if total_w > 0 else 1.0
        )
        subsection_scores[sid] = round(_clamp01(base_score), 4)

    reader_paragraphs: list[dict[str, Any]] = []
    if is_reader_mode:
        for pb in reader_para_blocks:
            pid = pb.block_id
            is_cand = bool(pb.metadata.get("reader_discourse_candidate", False)) and not bool(
                pb.metadata.get("in_proof", False)
            )
            is_skipped = pid in skipped_reader_paras
            discourse_activated = reader_para_discourse_activated.get(pid, True)
            discourse_w = reader_para_discourse_weight.get(pid)
            if is_skipped:
                reader_paragraphs.append(
                    {
                        "block_id": pid,
                        "parent_block_id": pb.metadata.get("parent_block_id"),
                        "subsection_id": pb.subsection_id,
                        "line_start": pb.line_start,
                        "line_end": pb.line_end,
                        "after_paragraph_tab": bool(
                            pb.metadata.get("after_paragraph_tab", False)
                        ),
                        "equation_ids": list(reader_para_eq_ids.get(pid, [])),
                        "reader_discourse_candidate": is_cand,
                        "discourse_activated": False,
                        "discourse_e_role_weight": (
                            round(discourse_w, 4) if discourse_w is not None else None
                        ),
                        "skipped": True,
                        "score": None,
                        "passed": True,
                        "defect_count": 0,
                        "checks": {
                            "opening_roadmap": None,
                            "purpose_before_operation": None,
                            "repeated_tool_contrast": None,
                        },
                    }
                )
                continue

            w_vals = reader_para_weighted.get(pid, [])
            if w_vals:
                tot_w = sum(w for _, w in w_vals)
                p_val = sum(val * w for val, w in w_vals) / tot_w if tot_w > 0 else 1.0
            else:
                p_val = 1.0
            p_score = round(_clamp01(p_val), 4)
            p_defects = reader_para_defects.get(pid, 0)
            roadmap_val = reader_para_roadmap.get(pid)
            purpose_list = reader_para_purpose.get(pid, [])
            purpose_score = (
                round(sum(purpose_list) / len(purpose_list), 4)
                if purpose_list
                else None
            )
            contrast_val = reader_para_contrast.get(pid)
            transition_val = reader_para_transition.get(pid)
            active_checks = [
                v
                for v in (roadmap_val, purpose_score, contrast_val, transition_val)
                if v is not None
            ]
            checks_floor_ok = all(v >= cfg.reader_check_floor for v in active_checks)
            p_passed = (
                p_defects == 0
                and checks_floor_ok
                and p_score >= cfg.pass_threshold
            )
            checks_dict: dict[str, float | None] = {
                "opening_roadmap": roadmap_val,
                "purpose_before_operation": purpose_score,
                "repeated_tool_contrast": contrast_val,
            }
            if transition_val is not None:
                checks_dict["transition_motivation"] = transition_val
            reader_paragraphs.append(
                {
                    "block_id": pid,
                    "parent_block_id": pb.metadata.get("parent_block_id"),
                    "subsection_id": pb.subsection_id,
                    "line_start": pb.line_start,
                    "line_end": pb.line_end,
                    "after_paragraph_tab": bool(
                        pb.metadata.get("after_paragraph_tab", False)
                    ),
                    "equation_ids": list(reader_para_eq_ids.get(pid, [])),
                    "reader_discourse_candidate": is_cand,
                    "discourse_activated": discourse_activated,
                    "discourse_e_role_weight": (
                        round(discourse_w, 4) if discourse_w is not None else None
                    ),
                    "skipped": False,
                    "score": p_score,
                    "pass_threshold": cfg.pass_threshold,
                    "check_floor": cfg.reader_check_floor,
                    "passed": p_passed,
                    "defect_count": p_defects,
                    "checks": checks_dict,
                }
            )
        unwarped_overall = aggregate_subsection_scores(
            [float(rp["score"]) for rp in reader_paragraphs if not rp.get("skipped", False)]
        )
    else:
        unwarped_overall = aggregate_subsection_scores(list(subsection_scores.values()))

    defects.sort(
        key=lambda d: (
            SEVERITY_RANK[d.severity],
            -d.defect_probability,
            d.line_start,
            d.block_id,
            d.template_id,
        )
    )

    # Conjunctive Gate (explicit AND of orthogonal predicates)
    tier1_math_gate_passed = not tier1_failed
    evaluated_block_counts = {
        sid: len(bids) for sid, bids in subsection_evaluated_blocks.items()
    }
    core_gate = evaluate_core_gate(
        defects,
        mode=doc.mode,
        cfg=cfg,
        evaluated_block_counts=evaluated_block_counts,
        strict_local=is_reader_mode,
    )
    blocking_core_defect_ids = core_gate["blocking_core_defect_ids"]
    core_defects_passed = bool(core_gate["passed"])
    local_conc = evaluate_local_block_concentration(
        doc,
        defects,
        mode=doc.mode,
        cfg=cfg,
    )
    local_block_concentration_passed = bool(local_conc["passed"])
    concentrated_defect_blocks = local_conc["concentrated_defect_blocks"]
    effective_tail_collapse = (
        doc.mode == "document-check"
        and _has_substantive_tail_collapse(doc, defects)
    )
    quantitative_density_passed = (
        True
        if is_reader_mode
        else (len(quant_compressed_subs) == 0 and not effective_tail_collapse)
    )
    rendered_legibility_passed = (
        True
        if doc.mode != "document-check"
        else not any(
            d.template_id == "B_title_purity"
            or (
                d.template_id == "V_rendered_legibility"
                and d.severity in ("critical", "major")
            )
            for d in defects
        )
    )
    reader_paragraphs_passed = (
        True
        if not is_reader_mode
        else all(bool(rp["passed"]) for rp in reader_paragraphs)
    )

    passed = (
        tier1_math_gate_passed
        and core_defects_passed
        and local_block_concentration_passed
        and quantitative_density_passed
        and rendered_legibility_passed
        and reader_paragraphs_passed
    )

    overall_score = (
        min(unwarped_overall, cfg.tier1_score_cap)
        if not tier1_math_gate_passed
        else unwarped_overall
    )

    gate_verdict: dict[str, Any] = {
        "architecture": "conjunctive_v1",
        "tier1_math_gate_passed": tier1_math_gate_passed,
        "core_defects_passed": core_defects_passed,
        "blocking_core_defect_ids": blocking_core_defect_ids,
        "core_tier_a_passed": core_gate["tier_a_passed"],
        "core_tier_b_passed": core_gate["tier_b_passed"],
        "tier_a_blocking_ids": core_gate["tier_a_blocking_ids"],
        "tier_b_blocking_ids": core_gate["tier_b_blocking_ids"],
        "local_polish_mode": core_gate["local_polish_mode"],
        "local_polish_quorum": core_gate["local_polish_quorum"],
        "local_block_concentration_passed": local_block_concentration_passed,
        "concentrated_defect_blocks": concentrated_defect_blocks,
        "evaluated_block_counts": evaluated_block_counts,
        "quantitative_density_passed": quantitative_density_passed,
        "rendered_legibility_passed": rendered_legibility_passed,
        "reader_paragraphs_passed": reader_paragraphs_passed,
        "auxiliary_score": round(unwarped_overall, 4),
    }

    scoped_score: float | None = None
    scoped_passed: bool | None = None
    if line_range is not None:
        if scoped_weighted_scores:
            scoped_total_w = sum(w for _, w in scoped_weighted_scores)
            unwarped_scoped = (
                sum(val * w for val, w in scoped_weighted_scores) / scoped_total_w
                if scoped_total_w > 0
                else 1.0
            )
        else:
            unwarped_scoped = 1.0

        scoped_defects.sort(
            key=lambda d: (
                SEVERITY_RANK[d.severity],
                -d.defect_probability,
                d.line_start,
                d.block_id,
                d.template_id,
            )
        )

        scoped_tier1_passed = not scoped_tier1_failed
        scoped_core_gate = evaluate_core_gate(
            scoped_defects,
            mode=doc.mode,
            cfg=cfg,
            strict_local=True,
        )
        scoped_blocking_core_ids = scoped_core_gate["blocking_core_defect_ids"]
        scoped_core_passed = bool(scoped_core_gate["passed"])
        scoped_conc = evaluate_local_block_concentration(
            doc,
            scoped_defects,
            mode=doc.mode,
            cfg=cfg,
        )
        scoped_concentration_passed = bool(scoped_conc["passed"])
        scoped_concentrated_blocks = scoped_conc["concentrated_defect_blocks"]
        scoped_tail_collapse = False
        if effective_tail_collapse:
            ids = density_subsection_ids(doc.blocks, doc.quantitative_signals.subsection_metrics)
            tail = set(ids[len(ids) // 2:])
            scoped_tail_collapse = any(
                block.subsection_id in tail and block.kind in ("S", "B")
                and _in_line_range(block.kind, block.line_start, block.line_end, line_range)
                for block in doc.blocks
            )
        scoped_quant_passed = (
            True
            if is_reader_mode
            else (not scoped_quant_compressed and not scoped_tail_collapse)
        )
        scoped_legibility_passed = (
            True
            if doc.mode != "document-check"
            else not any(
                d.template_id == "B_title_purity"
                or (
                    d.template_id == "V_rendered_legibility"
                    and d.severity in ("critical", "major")
                )
                for d in scoped_defects
            )
        )
        if is_reader_mode:
            scoped_reader_paras = [
                rp
                for rp in reader_paragraphs
                if _in_line_range(
                    "P", int(rp["line_start"]), int(rp["line_end"]), line_range
                )
            ]
            scoped_reader_passed = all(
                bool(rp["passed"]) for rp in scoped_reader_paras
            )
        else:
            scoped_reader_passed = True

        scoped_passed = (
            scoped_tier1_passed
            and scoped_core_passed
            and scoped_concentration_passed
            and scoped_quant_passed
            and scoped_legibility_passed
            and scoped_reader_passed
        )
        s_val = (
            min(unwarped_scoped, cfg.tier1_score_cap)
            if not scoped_tier1_passed
            else unwarped_scoped
        )
        scoped_score = round(_clamp01(s_val), 4)

        gate_verdict["scoped"] = {
            "line_range": [line_range[0], line_range[1]],
            "passed": scoped_passed,
            "tier1_math_gate_passed": scoped_tier1_passed,
            "core_defects_passed": scoped_core_passed,
            "blocking_core_defect_ids": scoped_blocking_core_ids,
            "core_tier_a_passed": scoped_core_gate["tier_a_passed"],
            "core_tier_b_passed": scoped_core_gate["tier_b_passed"],
            "tier_a_blocking_ids": scoped_core_gate["tier_a_blocking_ids"],
            "tier_b_blocking_ids": scoped_core_gate["tier_b_blocking_ids"],
            "local_polish_mode": "strict",
            "local_block_concentration_passed": scoped_concentration_passed,
            "concentrated_defect_blocks": scoped_concentrated_blocks,
            "quantitative_density_passed": scoped_quant_passed,
            "rendered_legibility_passed": scoped_legibility_passed,
            "reader_paragraphs_passed": scoped_reader_passed,
            "auxiliary_score": round(_clamp01(unwarped_scoped), 4),
        }

    return EvaluationReport(
        mode=doc.mode,
        target_path=doc.target_path,
        overall_score=round(overall_score, 4),
        passed=passed,
        tier1_math_gate_passed=tier1_math_gate_passed,
        quantitative_signals=doc.quantitative_signals,
        subsection_scores=subsection_scores,
        defects=defects,
        low_confidence_review_flags=low_confidence_flags,
        raw_answers=dict(answers),
        scoped_line_range=line_range,
        scoped_score=scoped_score,
        scoped_passed=scoped_passed,
        scoped_defects=scoped_defects,
        reader_paragraphs=reader_paragraphs,
        gate_verdict=gate_verdict,
    )


__all__ = [
    "ANTI_DILUTION_DEFECT_TEMPLATES",
    "BLOCKING_CORE_TEMPLATES",
    "CORE_MAJOR_TEMPLATES",
    "SEVERITY_RANK",
    "TIER_A_SINGLE_HIT_TEMPLATES",
    "TIER_B_LOCAL_POLISH_TEMPLATES",
    "ScoringConfig",
    "aggregate_subsection_scores",
    "evaluate_core_gate",
    "evaluate_local_block_concentration",
    "linear_percentile",
    "score_document",
]
