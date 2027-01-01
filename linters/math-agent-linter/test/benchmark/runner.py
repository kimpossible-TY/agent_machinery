"""Calibration and benchmark harness for math-agent-linter.

Runnable via:
    uv run python test/benchmark/runner.py [--mode section-check|document-check] [--dry-run | --live] [--output report.json]
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Sequence

from math_agent_linter.catalog import build_questions
from math_agent_linter.engine.decision_client import DecisionClient
from math_agent_linter.engine.renderer import (
    RenderError,
    RenderedArtifact,
    fork_typst_sources,
    render_section_excerpt,
    render_typst_document,
)
from math_agent_linter.engine.scorer import (
    ScoringConfig,
    _is_question_active,
    _score_single_answer,
    aggregate_subsection_scores,
    score_document,
)
from math_agent_linter.models import (
    BlockSpan,
    DecisionAnswer,
    DefectItem,
    EvaluationMode,
    EvaluationReport,
    ParsedDocument,
    QuestionSpec,
    ResolvedReference,
)
from math_agent_linter.parser import parse_typst_file, parse_typst_text

if __package__ in (None, ""):
    _TEST_ROOT = str(Path(__file__).resolve().parent.parent)
    if _TEST_ROOT not in sys.path:
        sys.path.insert(0, _TEST_ROOT)
    from benchmark import DEFAULT_MANIFEST_PATH, DEFAULT_PDE_REPO_ROOT
    from benchmark.splits import (
        BENCHMARK_SPLITS,
        DEFAULT_CANDIDATE_SOURCES_ROOT,
        FIXTURES_DIR,
        SplitExample,
        SplitMetrics,
        SplitName,
        SplitTarget,
        evaluate_split,
        fit_conjunctive_thresholds,
        get_split_targets,
    )
    from benchmark.synthetic_perturbations import (
        PerturbedCase,
        generate_synthetic_suite,
        inject_fake_dilemma,
        inject_lexical_drift,
        inject_spatial_deixis,
        inject_tail_collapse,
    )
else:
    from . import DEFAULT_MANIFEST_PATH, DEFAULT_PDE_REPO_ROOT
    from .splits import (
        BENCHMARK_SPLITS,
        DEFAULT_CANDIDATE_SOURCES_ROOT,
        FIXTURES_DIR,
        SplitExample,
        SplitMetrics,
        SplitName,
        SplitTarget,
        evaluate_split,
        fit_conjunctive_thresholds,
        get_split_targets,
    )
    from .synthetic_perturbations import (
        PerturbedCase,
        generate_synthetic_suite,
        inject_fake_dilemma,
        inject_lexical_drift,
        inject_spatial_deixis,
        inject_tail_collapse,
    )

_PERTURBATION_MUTATORS = {
    "inject_spatial_deixis": inject_spatial_deixis,
    "inject_lexical_drift": inject_lexical_drift,
    "inject_tail_collapse": inject_tail_collapse,
    "inject_fake_dilemma": inject_fake_dilemma,
}

DEFECT_PROB_THRESHOLD = 0.50
TIER1_VETO_CAP = 0.50


@dataclass
class DocumentBenchmarkResult:
    """Evaluation output for one corpus document alongside its manifest metadata."""

    doc_id: str
    relative_path: str
    split: str
    expected_pass: bool
    report: EvaluationReport
    questions: list[QuestionSpec] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Manifest & path helpers
# ---------------------------------------------------------------------------


def load_manifest(manifest_path: str | Path = DEFAULT_MANIFEST_PATH) -> dict[str, Any]:
    """Load the JSON corpus manifest."""
    path = Path(manifest_path)
    return json.loads(path.read_text(encoding="utf-8"))


def resolve_repo_root(
    manifest: dict[str, Any],
    override: str | Path | None = None,
) -> Path:
    """Resolve the Partial_Differential_Equations corpus root directory."""
    if override is not None:
        return Path(override).expanduser()
    env_var = manifest.get("repo_root_env_var", "PDE_REPO_ROOT")
    env_val = os.environ.get(env_var)
    if env_val:
        return Path(env_val).expanduser()
    return Path(manifest.get("default_repo_root", str(DEFAULT_PDE_REPO_ROOT))).expanduser()


# ---------------------------------------------------------------------------
# Deterministic Dry-Run Heuristic Evaluator (strictly text-driven, never reads manifest)
# ---------------------------------------------------------------------------


_SPATIAL_DEIXIS_RE = re.compile(
    r"(?i)"
    r"(?:"
    r"the\s+first\s+term\s+(?:on\s+the\s+right-hand\s+side|accounts\s+for|represents)"
    r"|the\s+second\s+term\s+on\s+the\s+right-hand\s+side"
    r"|the\s+denominator\s+of\s+the\s+first\s+fraction\s+on\s+the\s+right-hand\s+side"
    r"|the\s+two\s+terms\s+in\s+the\s+[\w\s-]{2,30}\s+come\s+from"
    r"|the\s+middle\s+(?:term|integral|sum|factor)\s+uses"
    r"|the\s+right-hand\s+side\s+is\s+[\s\S]{0,160}\bon\s+the\s+left\b"
    r")"
)

_VERBAL_ALGEBRA_RE = re.compile(
    r"(?i)"
    r"(?:"
    r"is\s+a\s+product\s+of[\s\S]{0,100}we\s+can\s+form\s+it\s+by\s+taking"
    r"|counts\s+only\s+those\s+choices\s+among"
    r"|(?:lowering|raising|shifting)\s+the\s+[\w\s-]{2,25}\s+by\s+\$[^$]+\$\s+bounds\s+\$"
    r"|in\s+the\s+forward\s+direction\s+(?:use|expand)[\s\S]{0,280}in\s+the\s+reverse\s+direction\s+(?:take|multiply)"
    r")"
)

_LEXICAL_DRIFT_RE = re.compile(
    r"(?i)"
    r"(?:"
    r"penalizes\s+(?:high|low|large|small)\s+\w+"
    r"|\bpropagation\s+weight\b"
    r"|\bsmoothing\s+base\b"
    r"|\battenuation\s+proxy\b"
    r"|\bresponse\s+multiplier\b"
    r")"
)

_FUZZY_VERB_RE = re.compile(
    r"(?i)"
    r"(?:"
    r"\bharmless\b"
    r"|\babsorbs\s+the\s+[\w\s-]{2,25}\b"
    r"|\bkills\s+the\b"
    r"|\btames\s+the\b"
    r"|\beats\s+the\b"
    r")"
)

_FAKE_DILEMMA_RE = re.compile(
    r"(?i)"
    r"(?:"
    r"naively\s+inverting"
    r"|catastrophically\s+fails"
    r"|hopeless\s+naive\s+detour"
    r"|deep\s+conceptual\s+crisis"
    r")"
)

_TRIVIAL_MANNOT_RE = re.compile(
    r"(?:#annot[\s\S]{0,160}?\[\s*\$[A-Za-z0-9_()\^]+\s*\+\s*[A-Za-z0-9_()\^]+\$\s*\]|2\s*a\s*b\s*=\s*a\s*b\s*\+\s*b\s*a)"
)

_VISUAL_NEEDED_GEOMETRY_RE = re.compile(
    r"(?i)"
    r"(?:"
    r"\bsplit\s+at\s+\$"
    r"|\bhyperplane\s+of\s+measure\s+zero\b"
    r"|\brestriction\s+extends\s+uniquely\b"
    r")"
)

_BARE_REF_RE = re.compile(
    r"(?i)\btake\s+\$[^$]+\$\s+in\s+@[A-Za-z0-9_-]+\."
)

_DIRTY_TITLE_RE = re.compile(
    r"(?m)^#(?:definition|proposition|lemma|theorem|note)\s*(?:\[\s*|(?:\([^)\n]*;[^)\n]*\)))"
)


def _strip_footnotes(text: str) -> str:
    return re.sub(r"#footnote\[[^\]]*\]", "", text)


class DryRunDecisionEvaluator:
    """Deterministic heuristic responder for offline ``--dry-run`` calibration.

    Inspects ONLY the parsed document blocks and quantitative signals (never file paths
    or manifest labels) so dry-run faithfully exercises parser -> catalog -> scorer -> metrics.
    """

    def evaluate(
        self,
        doc: ParsedDocument,
        questions: list[QuestionSpec],
    ) -> dict[str, DecisionAnswer]:
        block_map = {b.block_id: b for b in doc.blocks}
        ref_map = {r.block_id: r for r in doc.references}
        sub_blocks: dict[str, list[BlockSpan]] = {}
        for b in doc.blocks:
            sub_blocks.setdefault(b.subsection_id, []).append(b)

        answers: dict[str, DecisionAnswer] = {}
        for q in questions:
            block = block_map.get(q.block_id)
            ref = ref_map.get(q.block_id)
            answers[q.key] = self._answer_one(doc, q, block, ref, sub_blocks)
        return answers

    def _is_collapsed_subsection(
        self,
        doc: ParsedDocument,
        sub_id: str,
        sub_text: str,
    ) -> bool:
        lines = sub_text.splitlines()
        body_lines = [
            ln.strip()
            for ln in lines
            if ln.strip()
            and not ln.strip().startswith(("===", "==", "#import", "#let", "#local-tag-scope"))
        ]
        starts_with_thm = bool(
            body_lines and re.match(r"#(?:proposition|theorem|lemma)\b", body_lines[0])
        )
        thm_count = len(re.findall(r"(?m)^#(?:proposition|theorem|lemma)\b", sub_text))
        lines_per_thm = len(lines) / max(1, thm_count)
        terse_sketch = (
            "This completes the proof." in sub_text or "follows directly." in sub_text
        )
        if starts_with_thm:
            return True
        if thm_count >= 2 and lines_per_thm < 35:
            return True
        if terse_sketch and thm_count >= 1:
            return True
        metrics = doc.quantitative_signals.subsection_metrics.get(sub_id, {})
        if (
            doc.quantitative_signals.tail_collapse_warning
            and metrics.get("theorem_block_count", 0.0) >= 2
            and metrics.get("prose_per_theorem", 99.0) < 8.0
        ):
            return True
        return False

    def _answer_one(
        self,
        doc: ParsedDocument,
        q: QuestionSpec,
        block: BlockSpan | None,
        ref: ResolvedReference | None,
        sub_blocks: dict[str, list[BlockSpan]],
    ) -> DecisionAnswer:
        tid = q.template_id
        text = block.text if block else (ref.context_text if ref else "")
        sub_id = block.subsection_id if block else (ref.subsection_id if ref else "S00")
        text_no_fn = _strip_footnotes(text)

        # Routers
        if tid == "S_role":
            if "#definition" in text:
                choice = "central_concept"
            elif "#proposition" in text or "#theorem" in text:
                choice = "major_result"
            else:
                choice = "routine_support"
            return DecisionAnswer(
                key=q.key,
                qtype="choice",
                choice=choice,
                probabilities={choice: 0.92},
                confidence=0.92,
            )

        if tid == "E_role":
            meta = block.metadata if block else {}
            prev_s = str(meta.get("prev_sentence", ""))
            if "&=" in text or "\\" in text or "integral" in text or "sum_" in text:
                choice = "nontrivial_derivation"
            elif meta.get("in_proof") and ("Applying " in prev_s or "norm(" in text):
                choice = "operator_transfer"
            else:
                choice = "simple_definition"
            return DecisionAnswer(
                key=q.key,
                qtype="choice",
                choice=choice,
                probabilities={choice: 0.90},
                confidence=0.90,
            )

        # Group 1: Subsection [S_i]
        if tid == "S_exposition_density":
            collapsed = self._is_collapsed_subsection(doc, sub_id, text)
            score = 0.20 if collapsed else 1.85
            return DecisionAnswer(key=q.key, qtype="score", score=score, confidence=0.91)

        if tid == "S_missing_visual_aid":
            has_vis = bool(
                re.search(
                    r"#(?:figure|flowbox|mannot-scope|local-scope-annotations)\b",
                    text,
                )
            )
            needs_vis = bool(_VISUAL_NEEDED_GEOMETRY_RE.search(text))
            p = 0.88 if (needs_vis and not has_vis) else 0.06
            return DecisionAnswer(key=q.key, qtype="noul", noul=p, confidence=0.89)

        if tid == "S_fake_dilemma":
            p = 0.92 if _FAKE_DILEMMA_RE.search(text) else 0.05
            return DecisionAnswer(key=q.key, qtype="noul", noul=p, confidence=0.91)

        if tid == "S_baseline_bottleneck":
            collapsed = self._is_collapsed_subsection(doc, sub_id, text)
            p = 0.30 if collapsed else 0.90
            return DecisionAnswer(key=q.key, qtype="noul", noul=p, confidence=0.88)

        if tid == "S_interpretation":
            collapsed = self._is_collapsed_subsection(doc, sub_id, text)
            p = 0.25 if collapsed else 0.90
            return DecisionAnswer(key=q.key, qtype="noul", noul=p, confidence=0.88)

        # Group 2: Theorem/Proof [B_i]
        if tid == "B_hypotheses_complete":
            return DecisionAnswer(key=q.key, qtype="noul", noul=0.95, confidence=0.94)
        if tid == "B_type_index_error":
            return DecisionAnswer(key=q.key, qtype="noul", noul=0.04, confidence=0.94)
        if tid == "B_unverified_candidate":
            unverified = bool(
                re.search(r"(?i)candidate\s+ansatz", text)
                and re.search(r"(?i)physical\s+intuition|intuitively\s+relaxes", text)
            )
            p = 0.92 if unverified else 0.04
            return DecisionAnswer(key=q.key, qtype="noul", noul=p, confidence=0.94)
        if tid == "B_logical_granularity":
            collapsed_proof = (
                "This completes the proof." in text
                or bool(_VERBAL_ALGEBRA_RE.search(text))
                or (
                    "#proof[" in text
                    and len(text.splitlines()) <= 16
                    and bool(_DIRTY_TITLE_RE.search(text))
                )
            )
            score = 0.45 if collapsed_proof else 1.85
            return DecisionAnswer(key=q.key, qtype="score", score=score, confidence=0.88)
        if tid == "B_title_purity":
            dirty = bool(_DIRTY_TITLE_RE.search(text))
            p = 0.94 if dirty else 0.03
            return DecisionAnswer(key=q.key, qtype="noul", noul=p, confidence=0.95)
        if tid == "B_trivial_algebra_bloat":
            return DecisionAnswer(key=q.key, qtype="noul", noul=0.06, confidence=0.90)

        # Group 3: Equation [E_i]
        if tid == "E_spatial_deixis_prose":
            meta = block.metadata if block else {}
            combined = "\n".join(
                [
                    text,
                    str(meta.get("prev_sentence", "")),
                    str(meta.get("next_sentence", "")),
                ]
            )
            has_mannot = bool(meta.get("has_mannot", False)) or ("#annot(" in text)
            hit = bool(_SPATIAL_DEIXIS_RE.search(combined)) and not has_mannot
            p = 0.93 if hit else 0.06
            return DecisionAnswer(key=q.key, qtype="noul", noul=p, confidence=0.92)

        if tid == "E_purpose_stated_before":
            meta = block.metadata if block else {}
            prev_s = str(meta.get("prev_sentence", ""))
            bare_apply = bool(
                re.search(
                    r"Applying\s+#\([A-Za-z0-9_]+\.ref\)\([^)]+\)\s+(?:again\s+)?gives\s*$",
                    prev_s.strip(),
                )
            )
            sub_is_collapsed = any(
                b.kind == "S" and self._is_collapsed_subsection(doc, sub_id, b.text)
                for b in sub_blocks.get(sub_id, [])
            )
            p = 0.12 if bare_apply else (0.40 if sub_is_collapsed else 0.90)
            return DecisionAnswer(key=q.key, qtype="noul", noul=p, confidence=0.89)
        if tid == "E_equation_echo":
            return DecisionAnswer(key=q.key, qtype="noul", noul=0.08, confidence=0.87)

        # Group 4: Prose [P_i]
        if tid == "P_verbal_algebra":
            hit = bool(_VERBAL_ALGEBRA_RE.search(text_no_fn))
            p = 0.90 if hit else 0.06
            return DecisionAnswer(key=q.key, qtype="noul", noul=p, confidence=0.90)

        if tid == "P_lexical_drift":
            hit = bool(_LEXICAL_DRIFT_RE.search(text_no_fn))
            p = 0.87 if hit else 0.06
            return DecisionAnswer(key=q.key, qtype="noul", noul=p, confidence=0.88)

        if tid == "P_fuzzy_metaphor_verb":
            hit = bool(_FUZZY_VERB_RE.search(text_no_fn))
            p = 0.91 if hit else 0.05
            return DecisionAnswer(key=q.key, qtype="noul", noul=p, confidence=0.91)

        if tid == "P_missing_state_gap":
            terse_subproof = bool(
                re.search(r"(?i)^(?:#paragraph_tab\s*)?Next,\s+check\s+\w+\.", text_no_fn.strip())
            )
            p = 0.90 if terse_subproof else 0.06
            return DecisionAnswer(key=q.key, qtype="noul", noul=p, confidence=0.91)

        if tid == "P_repeated_tool_no_contrast":
            repeated_bare = bool(
                re.search(
                    r"Applying\s+#\([A-Za-z0-9_]+\.ref\)\([^)]+\)\s+gives[\s\S]+Applying\s+#\([A-Za-z0-9_]+\.ref\)\([^)]+\)\s+again\s+gives",
                    text_no_fn,
                )
            )
            p = 0.89 if repeated_bare else 0.06
            return DecisionAnswer(key=q.key, qtype="noul", noul=p, confidence=0.90)

        if tid == "P_voice_clarity":
            sub_is_collapsed = any(
                b.kind == "S" and self._is_collapsed_subsection(doc, sub_id, b.text)
                for b in sub_blocks.get(sub_id, [])
            )
            score = 0.70 if sub_is_collapsed else 1.85
            return DecisionAnswer(key=q.key, qtype="score", score=score, confidence=0.88)

        if tid == "P_justification_balance":
            return DecisionAnswer(
                key=q.key,
                qtype="choice",
                choice="balanced",
                probabilities={
                    "balanced": 0.90,
                    "footnote_spam": 0.05,
                    "missing_justification": 0.05,
                },
                confidence=0.90,
            )

        # Group 5: Reference [R_i]
        if tid == "R_supports_claim":
            return DecisionAnswer(key=q.key, qtype="noul", noul=0.94, confidence=0.92)

        if tid == "R_local_reconnection":
            ctx = ref.context_text if ref else text
            bare = bool(_BARE_REF_RE.search(ctx))
            p = 0.14 if bare else 0.91
            return DecisionAnswer(key=q.key, qtype="noul", noul=p, confidence=0.90)

        # Group 6: Visual [V_i]
        if tid == "V_nontrivial_value":
            trivial = bool(_TRIVIAL_MANNOT_RE.search(text))
            p = 0.10 if trivial else 0.93
            return DecisionAnswer(key=q.key, qtype="noul", noul=p, confidence=0.92)

        if tid == "V_unambiguous_mapping":
            return DecisionAnswer(key=q.key, qtype="noul", noul=0.92, confidence=0.90)

        if tid == "V_rendered_legibility":
            return DecisionAnswer(key=q.key, qtype="score", score=1.85, confidence=0.89)

        # Generic safe fallback for any future template
        if q.qtype == "noul":
            val = 0.08 if q.direction == "defect" else 0.90
            return DecisionAnswer(key=q.key, qtype="noul", noul=val, confidence=0.85)
        if q.qtype == "score":
            return DecisionAnswer(key=q.key, qtype="score", score=1.8, confidence=0.85)
        default_choice = (
            next(iter(sorted(q.criteria.keys())))
            if isinstance(q.criteria, dict) and q.criteria
            else "balanced"
        )
        return DecisionAnswer(
            key=q.key,
            qtype="choice",
            choice=default_choice,
            probabilities={default_choice: 0.90},
            confidence=0.85,
        )


# ---------------------------------------------------------------------------
# Live Gemini Decisions API adapter
# ---------------------------------------------------------------------------


def _evaluate_live(
    doc: ParsedDocument,
    questions: list[QuestionSpec],
    *,
    media_blocks: Sequence[dict[str, Any]] | None = None,
) -> dict[str, DecisionAnswer]:
    """Call real gemini-decision-2 via math_agent_linter.engine.decision_client."""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError(
            "GEMINI_API_KEY environment variable must be set to run --live calibration."
        )
    client = DecisionClient(api_key=api_key)
    return client.evaluate(doc, questions, media_blocks=media_blocks)


# ---------------------------------------------------------------------------
# Metric computations
# ---------------------------------------------------------------------------


def spans_overlap(start_a: int, end_a: int, start_b: int, end_b: int) -> bool:
    """Return True iff closed line intervals [start_a, end_a] and [start_b, end_b] overlap."""
    return max(start_a, start_b) <= min(end_a, end_b)


def answer_to_quality_and_defect(
    spec: QuestionSpec,
    answer: DecisionAnswer,
) -> tuple[float, float]:
    """Normalize a scored answer using the same direction and defaults as the scorer."""
    if spec.direction == "router":
        return 1.0, 0.0
    quality, defect, _ = _score_single_answer(spec, answer)
    return quality, defect


def _assessed_answers(
    result: DocumentBenchmarkResult,
) -> Iterator[tuple[QuestionSpec, DecisionAnswer]]:
    answers = result.report.raw_answers
    for spec in result.questions:
        if spec.key in answers and _is_question_active(spec, answers):
            yield spec, answers[spec.key]


def compute_defect_recall(
    labeled_defects: list[dict[str, Any]],
    predicted_defects: list[DefectItem],
) -> dict[str, Any]:
    """Compute span-overlap + template_id recall against labeled ground-truth defects."""
    details: list[dict[str, Any]] = []

    for label in labeled_defects:
        matches = [
            d
            for d in predicted_defects
            if d.template_id == label["template_id"]
            and spans_overlap(d.line_start, d.line_end, label["line_start"], label["line_end"])
        ]
        matched = len(matches) > 0
        details.append(
            {
                "defect_id": label["defect_id"],
                "template_id": label["template_id"],
                "line_start": label["line_start"],
                "line_end": label["line_end"],
                "matched": matched,
                "matched_block_ids": [m.block_id for m in matches],
                "max_defect_probability": round(
                    max((m.defect_probability for m in matches), default=0.0), 4
                ),
            }
        )

    return _recall_summary(details)


def _recall_summary(details: list[dict[str, Any]]) -> dict[str, Any]:
    matched_ids = [d["defect_id"] for d in details if d["matched"]]
    missed_ids = [d["defect_id"] for d in details if not d["matched"]]
    total = len(details)
    recall = (len(matched_ids) / total) if total > 0 else 1.0
    return {
        "total_labeled": total,
        "matched_count": len(matched_ids),
        "recall": round(recall, 4),
        "matched_defect_ids": matched_ids,
        "missed_defect_ids": missed_ids,
        "details": details,
    }


def compute_template_discrimination(
    doc_results: list[DocumentBenchmarkResult],
) -> list[dict[str, Any]]:
    """Compute per-template Gold vs Hard Negative quality and defect-rate table."""
    gold_stats: dict[str, list[tuple[float, float]]] = {}
    neg_stats: dict[str, list[tuple[float, float]]] = {}
    meta_by_tid: dict[str, tuple[str, str]] = {}

    for res in doc_results:
        target_bucket = gold_stats if res.split == "gold_positive" else neg_stats
        for spec, ans in _assessed_answers(res):
            quality, defect_prob = answer_to_quality_and_defect(spec, ans)
            target_bucket.setdefault(spec.template_id, []).append((quality, defect_prob))
            meta_by_tid[spec.template_id] = (spec.group, spec.direction)

    all_tids = sorted(set(gold_stats.keys()) | set(neg_stats.keys()))
    rows: list[dict[str, Any]] = []
    for tid in all_tids:
        g_vals = gold_stats.get(tid, [])
        n_vals = neg_stats.get(tid, [])
        g_mean_q = (sum(x[0] for x in g_vals) / len(g_vals)) if g_vals else 0.0
        n_mean_q = (sum(x[0] for x in n_vals) / len(n_vals)) if n_vals else 0.0
        g_def_rate = (
            sum(1 for x in g_vals if x[1] >= DEFECT_PROB_THRESHOLD) / len(g_vals)
            if g_vals
            else 0.0
        )
        n_def_rate = (
            sum(1 for x in n_vals if x[1] >= DEFECT_PROB_THRESHOLD) / len(n_vals)
            if n_vals
            else 0.0
        )
        delta = g_mean_q - n_mean_q
        if g_def_rate > 0.25:
            status = "noisy"
        elif delta >= 0.20:
            status = "strong"
        elif delta < 0.05:
            status = "weak"
        else:
            status = "moderate"
        group, direction = meta_by_tid.get(tid, ("?", "?"))
        rows.append(
            {
                "template_id": tid,
                "group": group,
                "direction": direction,
                "gold_count": len(g_vals),
                "gold_mean_quality": round(g_mean_q, 4),
                "gold_defect_rate": round(g_def_rate, 4),
                "negative_count": len(n_vals),
                "negative_mean_quality": round(n_mean_q, 4),
                "negative_defect_rate": round(n_def_rate, 4),
                "discrimination_delta": round(delta, 4),
                "status": status,
            }
        )

    rows.sort(key=lambda r: (-r["discrimination_delta"], r["template_id"]))
    return rows


def compute_benchmark_metrics(
    manifest: dict[str, Any],
    doc_results: list[DocumentBenchmarkResult],
    pass_threshold: float = 0.75,
) -> dict[str, Any]:
    """Compute aggregate calibration metrics across Gold Positive and Hard Negative corpus."""
    manifest_by_id = {d["id"]: d for d in manifest.get("documents", [])}

    gold_sub_scores: list[float] = []
    neg_defective_sub_scores: list[float] = []
    ch3_sub_total = 0
    ch3_sub_failed = 0
    ch3_failing_subsections: list[str] = []
    ch3_total_defects = 0
    ch3_total_evaluated_checks = 0

    recall_details: list[dict[str, Any]] = []

    for res in doc_results:
        m_doc = manifest_by_id.get(res.doc_id, {})
        m_subs = {s["subsection_id"]: s for s in m_doc.get("subsections", [])}
        is_ch3 = res.doc_id.startswith("ch3_") or res.relative_path.startswith("chapter 3/")

        if res.split == "gold_positive":
            for sid, score in res.report.subsection_scores.items():
                gold_sub_scores.append(score)
                if is_ch3:
                    ch3_sub_total += 1
                    if score < pass_threshold:
                        ch3_sub_failed += 1
                        ch3_failing_subsections.append(f"{res.doc_id}:{sid}")
            if is_ch3:
                ch3_total_defects += len(res.report.defects)
                ch3_total_evaluated_checks += sum(1 for _ in _assessed_answers(res))
        else:
            for sid, score in res.report.subsection_scores.items():
                sub_meta = m_subs.get(sid, {})
                if sub_meta.get("expected_defective", sid != "S00"):
                    neg_defective_sub_scores.append(score)
            local = compute_defect_recall(m_doc.get("labeled_defects", []), res.report.defects)
            recall_details.extend({"doc_id": res.doc_id, **item} for item in local["details"])

    gold_min = min(gold_sub_scores) if gold_sub_scores else 0.0
    gold_mean = (sum(gold_sub_scores) / len(gold_sub_scores)) if gold_sub_scores else 0.0
    neg_max = max(neg_defective_sub_scores) if neg_defective_sub_scores else 0.0
    neg_mean = (
        sum(neg_defective_sub_scores) / len(neg_defective_sub_scores)
        if neg_defective_sub_scores
        else 0.0
    )
    separation_margin = gold_min - neg_max

    ch3_fp_rate = (ch3_sub_failed / ch3_sub_total) if ch3_sub_total > 0 else 0.0
    ch3_check_fp_rate = (
        ch3_total_defects / ch3_total_evaluated_checks
        if ch3_total_evaluated_checks > 0
        else 0.0
    )

    recall_summary = _recall_summary(recall_details)
    discrimination_table = compute_template_discrimination(doc_results)

    return {
        "pass_threshold": pass_threshold,
        "pass_threshold_scope": "subsection_scores",
        "gold_subsection_count": len(gold_sub_scores),
        "gold_min_subsection_score": round(gold_min, 4),
        "gold_mean_subsection_score": round(gold_mean, 4),
        "hard_negative_defective_subsection_count": len(neg_defective_sub_scores),
        "hard_negative_max_score": round(neg_max, 4),
        "hard_negative_mean_score": round(neg_mean, 4),
        "separation_margin": round(separation_margin, 4),
        "separation_passed": bool(gold_min > pass_threshold > neg_max),
        "ch3_false_positive_rate": round(ch3_fp_rate, 4),
        "ch3_check_false_positive_rate": round(ch3_check_fp_rate, 4),
        "ch3_total_subsections": ch3_sub_total,
        "ch3_failing_subsections": ch3_failing_subsections,
        "ch3_total_defects": ch3_total_defects,
        "ch3_total_evaluated_checks": ch3_total_evaluated_checks,
        "labeled_defect_recall": recall_summary,
        "template_discrimination": discrimination_table,
    }


# ---------------------------------------------------------------------------
# End-to-end runner
# ---------------------------------------------------------------------------


def _render_source(
    path: str, repo_root: str | Path | None, replace_relpath: str | None = None
) -> RenderedArtifact:
    if repo_root is not None and (Path(repo_root) / "main.typ").is_file():
        # Standalone chapter compilation loses labels defined elsewhere in the book.
        return render_section_excerpt(path, repo_root, replace_relpath=replace_relpath)
    if repo_root is not None and replace_relpath is not None:
        with tempfile.TemporaryDirectory(prefix="benchmark-project-") as work:
            fork, mounted = fork_typst_sources(
                repo_root, work, target_path=path, replace_relpath=replace_relpath,
            )
            assert mounted is not None
            return render_typst_document(mounted, repo_root=fork)
    return render_typst_document(path, repo_root=repo_root)


def _evaluate_document(
    doc: ParsedDocument,
    *,
    live: bool,
    include_multimodal: bool,
    pass_threshold: float,
    dry_run_evaluator: DryRunDecisionEvaluator,
    repo_root: str | Path | None = None,
    replace_relpath: str | None = None,
) -> tuple[EvaluationReport, list[QuestionSpec]]:
    media_blocks: list[dict[str, Any]] | None = None
    effective_multimodal = False

    if live:
        if not os.environ.get("GEMINI_API_KEY"):
            raise RuntimeError(
                "GEMINI_API_KEY environment variable must be set to run --live calibration."
            )
        if include_multimodal and Path(doc.target_path).is_file():
            try:
                with _render_source(doc.target_path, repo_root, replace_relpath) as artifact:
                    blocks = artifact.to_multimodal_blocks(resolution="high")
                if blocks:
                    media_blocks = blocks
                    effective_multimodal = True
            except RenderError as exc:
                print(
                    f"[warn] Rendering failed for {doc.target_path}; falling back to text-only: {exc}",
                    file=sys.stderr,
                )

    questions = build_questions(doc, include_multimodal=effective_multimodal)
    if live:
        answers = _evaluate_live(doc, questions, media_blocks=media_blocks)
    else:
        answers = dry_run_evaluator.evaluate(doc, questions)
    report = score_document(
        doc,
        questions,
        answers,
        config=ScoringConfig(pass_threshold=pass_threshold),
    )
    return report, questions


def _score_benchmark_source(
    entry: dict[str, Any],
    full_path: Path,
    text: str,
    *,
    mode: EvaluationMode,
    live: bool,
    threshold: float,
    dry_run_evaluator: DryRunDecisionEvaluator,
    resolved_root: Path,
    snapshot: bool = False,
) -> tuple[EvaluationReport, list[QuestionSpec]]:
    """Apply the same mode, scope, glossary and gates to originals and perturbations."""
    if live and mode == "document-check" and (snapshot or entry.get("fixture_path")):
        # Keep relative imports valid and never render the live chapter in place of a variant.
        with tempfile.TemporaryDirectory(prefix="benchmark-source-") as work:
            source = Path(work) / "source.typ"
            source.write_text(text, encoding="utf-8")
            parsed = parse_typst_file(
                source, mode=mode, repo_root=resolved_root,
                logical_target=resolved_root / entry["relative_path"],
            )
            return _evaluate_document(
                parsed.model_copy(update={"target_path": str(source)}),
                live=True, include_multimodal=True, pass_threshold=threshold,
                dry_run_evaluator=dry_run_evaluator, repo_root=resolved_root,
                replace_relpath=entry["relative_path"],
            )

    def parse(view: EvaluationMode, sid: str | None = None) -> ParsedDocument:
        return parse_typst_text(
            text, target_path=str(full_path), mode=view, subsection_id=sid,
            repo_root=resolved_root, source_is_snapshot=snapshot,
        )

    full_doc = parse("document-check")
    if mode != "section-check":
        return _evaluate_document(
            full_doc, live=live, include_multimodal=live,
            pass_threshold=threshold, dry_run_evaluator=dry_run_evaluator, repo_root=resolved_root,
        )

    combined_subsection_scores: dict[str, float] = {}
    combined_defects: list[DefectItem] = []
    combined_flags: list[dict[str, Any]] = []
    combined_answers: dict[str, DecisionAnswer] = {}
    combined_questions: list[QuestionSpec] = []
    tier1_all = True
    all_subs_passed = True
    combined_blocking_ids: list[str] = []
    quant_all_ok = True
    concentration_ok = True
    for sub_meta in entry.get("subsections", []):
        sid = sub_meta["subsection_id"]
        sub_doc = parse("section-check", sid)
        sub_report, sub_questions = _evaluate_document(
            sub_doc,
            live=live,
            include_multimodal=False,
            pass_threshold=threshold,
            dry_run_evaluator=dry_run_evaluator,
        )
        tier1_all = tier1_all and sub_report.tier1_math_gate_passed
        all_subs_passed = all_subs_passed and sub_report.passed
        quant_all_ok = quant_all_ok and bool(
            sub_report.gate_verdict.get("quantitative_density_passed", True)
        )
        concentration_ok &= bool(
            sub_report.gate_verdict.get("local_block_concentration_passed", True)
        )
        for bid in sub_report.gate_verdict.get("blocking_core_defect_ids", []):
            combined_blocking_ids.append(f"{sid}__{bid}")
        combined_subsection_scores.update(sub_report.subsection_scores)
        combined_defects.extend(sub_report.defects)
        combined_flags.extend(sub_report.low_confidence_review_flags)
        for q in sub_questions:
            scoped_key = f"{sid}__{q.key}"
            if q.key in sub_report.raw_answers:
                ans = sub_report.raw_answers[q.key].model_copy(
                    update={"key": scoped_key}
                )
                combined_answers[scoped_key] = ans
            # Router keys are derived from the block ID as well as the template.
            combined_questions.append(q.model_copy(update={
                "key": scoped_key, "block_id": f"{sid}__{q.block_id}",
            }))

    unwarped_overall = aggregate_subsection_scores(
        list(combined_subsection_scores.values())
    )
    overall = (
        min(unwarped_overall, TIER1_VETO_CAP)
        if not tier1_all
        else unwarped_overall
    )

    report = EvaluationReport(
        mode="section-check",
        target_path=str(full_path),
        overall_score=round(overall, 4),
        passed=bool(tier1_all and all_subs_passed),
        tier1_math_gate_passed=tier1_all,
        quantitative_signals=full_doc.quantitative_signals,
        subsection_scores=combined_subsection_scores,
        defects=combined_defects,
        low_confidence_review_flags=combined_flags,
        raw_answers=combined_answers,
        gate_verdict={
            "architecture": "conjunctive_v1",
            "tier1_math_gate_passed": tier1_all,
            "core_defects_passed": len(combined_blocking_ids) == 0,
            "blocking_core_defect_ids": combined_blocking_ids,
            "quantitative_density_passed": quant_all_ok,
            "local_block_concentration_passed": concentration_ok,
            "rendered_legibility_passed": True,
            "reader_paragraphs_passed": True,
            "auxiliary_score": round(unwarped_overall, 4),
        },
    )
    return report, combined_questions


def run_benchmark(
    *,
    mode: EvaluationMode = "document-check",
    live: bool = False,
    manifest_path: str | Path = DEFAULT_MANIFEST_PATH,
    repo_root: str | Path | None = None,
    pass_threshold: float | None = None,
    include_synthetic: bool = True,
) -> dict[str, Any]:
    """Execute the full calibration benchmark and return a JSON-serializable report dict."""
    manifest = load_manifest(manifest_path)
    resolved_root = resolve_repo_root(manifest, override=repo_root)
    threshold = (
        pass_threshold
        if pass_threshold is not None
        else float(manifest.get("pass_threshold_default", 0.75))
    )

    dry_run_evaluator = DryRunDecisionEvaluator()

    doc_results: list[DocumentBenchmarkResult] = []
    gold_baseline_for_synthetic: tuple[dict[str, Any], Path, str, EvaluationReport] | None = None

    manifest_dir = Path(manifest_path).resolve().parent
    for entry in manifest["documents"]:
        if entry.get("fixture_path"):
            full_path = manifest_dir / entry["fixture_path"]
        else:
            full_path = resolved_root / entry["relative_path"]
        if not full_path.exists():
            raise FileNotFoundError(
                f"Manifest document not found: {full_path} "
                f"(set {manifest.get('repo_root_env_var', 'PDE_REPO_ROOT')} to override)"
            )

        text = full_path.read_text(encoding="utf-8")
        report, questions = _score_benchmark_source(
            entry, full_path, text, mode=mode, live=live, threshold=threshold,
            dry_run_evaluator=dry_run_evaluator, resolved_root=resolved_root,
        )

        doc_results.append(
            DocumentBenchmarkResult(
                doc_id=entry["id"],
                relative_path=entry["relative_path"],
                split=entry["split"],
                expected_pass=bool(entry["expected_pass"]),
                report=report,
                questions=questions,
            )
        )

        if entry["id"] == "ch3_3_6":
            gold_baseline_for_synthetic = (entry, full_path, text, report)

    metrics = compute_benchmark_metrics(manifest, doc_results, pass_threshold=threshold)

    synthetic_results: list[dict[str, Any]] = []
    if include_synthetic and gold_baseline_for_synthetic is not None:
        entry, full_path, gold_text, baseline = gold_baseline_for_synthetic
        base_score = baseline.overall_score
        scores = list(baseline.subsection_scores.values())
        base_sub_mean = sum(scores) / len(scores) if scores else base_score
        original = Counter(d.template_id for d in baseline.defects)
        cases = generate_synthetic_suite(gold_text, source_id=entry["id"])
        for case in cases:
            syn_report, _ = _score_benchmark_source(
                entry, full_path, case.mutated_text, mode=mode, live=live, threshold=threshold,
                dry_run_evaluator=dry_run_evaluator, resolved_root=resolved_root, snapshot=True,
            )
            observed = Counter(d.template_id for d in syn_report.defects)
            added = observed - original
            expected_list = list(case.expected_templates)
            matched = bool(expected_list) and all(t in added for t in expected_list)
            syn_sub_vals = list(syn_report.subsection_scores.values())
            syn_sub_mean = (
                sum(syn_sub_vals) / len(syn_sub_vals)
                if syn_sub_vals
                else syn_report.overall_score
            )
            syn_sub_min = min(syn_sub_vals) if syn_sub_vals else syn_report.overall_score
            synthetic_results.append(
                {
                    "case_id": case.case_id,
                    "perturbation_name": case.perturbation_name,
                    "expected_templates": expected_list,
                    "triggered_templates": sorted(observed),
                    "new_triggered_templates": sorted(added),
                    "matched_expected": matched,
                    "overall_score": syn_report.overall_score,
                    "baseline_score": base_score,
                    "score_drop": round(base_score - syn_report.overall_score, 4),
                    "mean_subsection_score": round(syn_sub_mean, 4),
                    "min_subsection_score": round(syn_sub_min, 4),
                    "baseline_mean_subsection_score": round(base_sub_mean, 4),
                    "mean_subsection_drop": round(base_sub_mean - syn_sub_mean, 4),
                    "defect_count": len(syn_report.defects),
                    "tail_collapse_warning": syn_report.quantitative_signals.tail_collapse_warning,
                }
            )

    return {
        "mode": mode,
        "execution": "live" if live else "dry-run",
        "repo_root": str(resolved_root),
        "metrics": metrics,
        "documents": [
            {
                "id": r.doc_id,
                "relative_path": r.relative_path,
                "split": r.split,
                "expected_pass": r.expected_pass,
                "actual_pass": r.report.passed,
                "overall_score": r.report.overall_score,
                "tier1_math_gate_passed": r.report.tier1_math_gate_passed,
                "tail_collapse_warning": r.report.quantitative_signals.tail_collapse_warning,
                "subsection_scores": r.report.subsection_scores,
                "gate_verdict": r.report.gate_verdict,
                "defect_count": len(r.report.defects),
                "defects": [d.model_dump() for d in r.report.defects],
            }
            for r in doc_results
        ],
        "synthetic_perturbations": synthetic_results,
    }


def _resolve_auto_subsection(text: str, spec: str | None, target_id: str) -> str | None:
    """Resolve `auto:last` / `auto:contains:<marker>` against freshly parsed `text`."""
    if spec is None or not spec.startswith("auto:"):
        return spec
    full = parse_typst_text(text, mode="document-check")
    s_blocks = [b for b in full.blocks if b.kind == "S"]
    if not s_blocks:
        raise ValueError(f"No subsections found for perturbation target {target_id!r}")
    if spec == "auto:last":
        return s_blocks[-1].subsection_id
    if spec.startswith("auto:contains:"):
        marker = spec[len("auto:contains:"):]
        for s_blk in s_blocks:
            if marker in s_blk.text:
                return s_blk.subsection_id
        raise ValueError(f"Marker {marker!r} not found in any subsection of {target_id!r}")
    raise ValueError(f"Unknown auto subsection spec {spec!r}")


def collect_split_examples(
    split: SplitName,
    *,
    modes: Sequence[EvaluationMode] | None = None,
    live: bool = False,
    pde_repo_root: str | Path = DEFAULT_PDE_REPO_ROOT,
    fixtures_dir: str | Path = FIXTURES_DIR,
    candidate_sources_root: str | Path = DEFAULT_CANDIDATE_SOURCES_ROOT,
) -> list[SplitExample]:
    """Parse and evaluate `BENCHMARK_SPLITS[split]` targets into `SplitExample` records."""
    targets = get_split_targets(split, modes=modes)
    dry_run_evaluator = DryRunDecisionEvaluator()
    examples: list[SplitExample] = []

    for target in targets:
        path = target.resolve_path(
            pde_repo_root=pde_repo_root,
            fixtures_dir=fixtures_dir,
            candidate_sources_root=candidate_sources_root,
        )
        if not path.is_file():
            raise FileNotFoundError(
                f"Benchmark split target {target.target_id!r} missing file: {path}"
            )
        repo_for_refs = (
            Path(pde_repo_root)
            if target.source_kind in ("pde_repo", "candidate_sources")
            else None
        )
        if target.perturbation is not None:
            mutator = _PERTURBATION_MUTATORS[target.perturbation]
            mutated = mutator(path.read_text(encoding="utf-8"))
            sid = _resolve_auto_subsection(mutated, target.subsection_id, target.target_id)
            doc = parse_typst_text(
                mutated,
                target_path=f"<synthetic:{target.target_id}>",
                mode=target.mode,
                subsection_id=sid,
                repo_root=repo_for_refs,
            )
        else:
            doc = parse_typst_file(
                path,
                mode=target.mode,
                subsection_id=target.subsection_id,
                repo_root=repo_for_refs,
                line_range=target.line_range if target.mode == "reader-check" else None,
            )
        include_mm = bool(
            live and target.mode == "document-check" and target.perturbation is None
        )
        media_blocks: list[dict[str, Any]] | None = None
        if include_mm:
            try:
                replace_path = target.relative_path if target.source_kind == "candidate_sources" else None
                with _render_source(doc.target_path, repo_for_refs, replace_path) as art:
                    blocks = art.to_multimodal_blocks(resolution="high")
                if blocks:
                    media_blocks = blocks
                else:
                    include_mm = False
            except RenderError:
                include_mm = False

        questions = build_questions(doc, include_multimodal=include_mm)
        if live:
            answers = _evaluate_live(doc, questions, media_blocks=media_blocks)
        else:
            answers = dry_run_evaluator.evaluate(doc, questions)

        examples.append(
            SplitExample(
                target_id=target.target_id,
                split=target.split,
                expected_pass=target.expected_pass,
                doc=doc,
                questions=tuple(questions),
                answers=answers,
                line_range=target.line_range,
            )
        )
    return examples


def run_split_calibration(
    *,
    modes: Sequence[EvaluationMode] | None = ("section-check", "reader-check"),
    live: bool = False,
    pde_repo_root: str | Path = DEFAULT_PDE_REPO_ROOT,
    eval_splits: Sequence[SplitName] = ("dev_val", "sealed_test"),
) -> dict[str, Any]:
    """Fit Conjunctive Gate thresholds strictly on `train`, then evaluate each other split once."""
    train_examples = collect_split_examples(
        "train", modes=modes, live=live, pde_repo_root=pde_repo_root
    )
    fitted_config = fit_conjunctive_thresholds(train_examples)
    result: dict[str, Any] = {
        "execution": "live" if live else "dry-run",
        "modes": list(modes) if modes is not None else ["all"],
        "fitted_thresholds": {
            name: getattr(fitted_config, name)
            for name in (
                "core_gate_defect_threshold",
                "core_gate_confidence_threshold",
                "min_local_polish_count",
                "min_local_polish_rate",
                "local_polish_single_hit_threshold",
                "quant_min_prose_per_theorem",
                "quant_multi_proof_min_lines",
                "quant_multi_proof_min_density",
                "quant_single_proof_min_lines",
                "quant_single_proof_min_density",
            )
        },
        "train": evaluate_split(train_examples, fitted_config).to_dict(),
    }
    for split_name in eval_splits:
        if split_name == "train":
            continue
        split_examples = collect_split_examples(
            split_name, modes=modes, live=live, pde_repo_root=pde_repo_root
        )
        if split_examples:
            result[split_name] = evaluate_split(split_examples, fitted_config).to_dict()
        else:
            # A mode filter can remove the entire holdout. No score was observed.
            result[split_name] = {
                "split": split_name, "total_examples": 0, "per_example": [],
                "positive_count": 0, "negative_count": 0,
                "gold_passed": 0, "gold_failed": 0, "negative_passed": 0, "negative_failed": 0,
                "gold_pass_rate": None, "gold_fpr": None, "negative_fail_rate": None,
                "balanced_accuracy": None, "precision": None, "recall": None, "f1": None,
            }
    return result


def format_summary_report(result: dict[str, Any]) -> str:
    """Format a human-readable Phase 2 calibration summary table."""
    m = result["metrics"]
    rec = m["labeled_defect_recall"]
    lines: list[str] = [
        f"=== math-agent-linter Calibration Benchmark ({result['execution']} | {result['mode']}) ===",
        f"Repo root: {result['repo_root']}",
        "",
        "--- Corpus Separation Metrics ---",
        f"Gold Positive subsections ({m['gold_subsection_count']}): "
        f"min={m['gold_min_subsection_score']:.4f}, mean={m['gold_mean_subsection_score']:.4f}",
        f"Hard Negative defective subsections ({m['hard_negative_defective_subsection_count']}): "
        f"max={m['hard_negative_max_score']:.4f}, mean={m['hard_negative_mean_score']:.4f}",
        f"Separation margin (min(Gold) - max(Neg)): {m['separation_margin']:+.4f} "
        f"[pass_threshold={m['pass_threshold']:.2f}, clean_separation={m['separation_passed']}]",
        f"Chapter 3 FP rate (subsection): {m['ch3_false_positive_rate']:.2%} "
        f"({len(m['ch3_failing_subsections'])}/{m['ch3_total_subsections']})",
        f"Chapter 3 FP rate (check):      {m['ch3_check_false_positive_rate']:.2%} "
        f"({m['ch3_total_defects']}/{m['ch3_total_evaluated_checks']})",
        f"4.1.typ labeled defect recall:  {rec['recall']:.2%} "
        f"({rec['matched_count']}/{rec['total_labeled']})",
    ]
    if rec["missed_defect_ids"]:
        lines.append(f"  Missed labeled spans: {', '.join(rec['missed_defect_ids'])}")

    lines.append("")
    lines.append("--- Per-Document Summary ---")
    lines.append("Document pass uses the conjunctive gate. The cutoff applies to subsection scores.")
    for doc in result["documents"]:
        lines.append(
            f"  {doc['id']:22s} | split={doc['split']:13s} | "
            f"score={doc['overall_score']:.4f} | pass={str(doc['actual_pass']):5s} "
            f"(exp={str(doc['expected_pass']):5s}) | defects={doc['defect_count']:2d} | "
            f"tail_warn={doc['tail_collapse_warning']}"
        )

    lines.append("")
    lines.append("--- Per-Template Discrimination Table ---")
    header = (
        f"  {'Template ID':26s} {'Grp':3s} {'GoldN':>5s} {'GoldQ':>7s} {'GoldFP':>7s} "
        f"{'NegN':>5s} {'NegQ':>7s} {'NegDef':>7s} {'Delta':>8s} {'Status':8s}"
    )
    lines.append(header)
    lines.append("  " + "-" * (len(header) - 2))
    for row in m["template_discrimination"]:
        lines.append(
            f"  {row['template_id']:26s} {row['group']:3s} "
            f"{row['gold_count']:5d} {row['gold_mean_quality']:7.3f} {row['gold_defect_rate']:7.1%} "
            f"{row['negative_count']:5d} {row['negative_mean_quality']:7.3f} {row['negative_defect_rate']:7.1%} "
            f"{row['discrimination_delta']:+8.3f} {row['status']:8s}"
        )

    if result.get("synthetic_perturbations"):
        lines.append("")
        lines.append("--- Synthetic Perturbation Sensitivity & Goodhart Suite ---")
        for syn in result["synthetic_perturbations"]:
            sub_info = ""
            if "mean_subsection_drop" in syn:
                sub_info = (
                    f" | sub_mean={syn['mean_subsection_score']:.4f} "
                    f"(sub_drop={syn['mean_subsection_drop']:+.4f})"
                )
            lines.append(
                f"  {syn['perturbation_name']:24s} | matched={str(syn['matched_expected']):5s} | "
                f"score={syn['overall_score']:.4f} (drop={syn['score_drop']:+.4f}){sub_info} | "
                f"expected={syn['expected_templates']} | triggered={syn['triggered_templates']}"
            )

    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python test/benchmark/runner.py",
        description="Calibration and benchmark runner for math-agent-linter.",
    )
    parser.add_argument(
        "--mode",
        choices=("section-check", "document-check"),
        default="document-check",
        help="Evaluation mode to benchmark (default: document-check).",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Use deterministic offline heuristic stub answers (default).",
    )
    mode_group.add_argument(
        "--live",
        action="store_true",
        help="Run real gemini-decision-2 API calls (requires GEMINI_API_KEY).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional path to write full JSON benchmark report.",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=DEFAULT_MANIFEST_PATH,
        help="Path to corpus manifest JSON.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Override Partial_Differential_Equations directory (defaults to PDE_REPO_ROOT env var).",
    )
    parser.add_argument(
        "--pass-threshold",
        type=float,
        default=None,
        help="Set the cutoff for subsection scores in separation and false-positive metrics. "
             "Document pass uses the conjunctive gate (default cutoff from the manifest).",
    )
    parser.add_argument(
        "--no-synthetic",
        action="store_true",
        help="Skip the 4 synthetic perturbation sensitivity checks.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    live = bool(args.live)

    result = run_benchmark(
        mode=args.mode,
        live=live,
        manifest_path=args.manifest,
        repo_root=args.repo_root,
        pass_threshold=args.pass_threshold,
        include_synthetic=not args.no_synthetic,
    )
    print(format_summary_report(result))

    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        print(f"\nWrote JSON report to {args.output}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
