"""DSPy-style three-way benchmark partition and Train-only Conjunctive Gate threshold fitter.

Splits:
- ``train``: the ONLY split permitted inside ``fit_conjunctive_thresholds(...)``.
- ``dev_val``: the former held-out validation split. Its results were observed once
  (board #42) and informed the user's approval of the two-tier gate design, so it is
  transparently labeled a development set rather than a sealed held-out set.
- ``sealed_test``: brand-new, never-observed out-of-domain chapters (chapter 1/2)
  plus deterministic perturbation negatives derived from those sealed files.
"""

from __future__ import annotations

import inspect
import os
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, Mapping, Sequence

import math_agent_linter.catalog as catalog_mod
import math_agent_linter.engine.scorer as scorer_mod
from math_agent_linter.engine.scorer import (
    BLOCKING_CORE_TEMPLATES,
    ScoringConfig,
    evaluate_core_gate,
    score_document,
)
from math_agent_linter.models import (
    DecisionAnswer,
    EvaluationMode,
    EvaluationReport,
    ParsedDocument,
    QuestionSpec,
)

SplitName = Literal["train", "dev_val", "sealed_test"]
SourceKind = Literal["pde_repo", "test_fixture", "candidate_sources"]
SPLIT_NAMES: tuple[SplitName, ...] = ("train", "dev_val", "sealed_test")

TEST_ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = TEST_ROOT.parent
FIXTURES_DIR = TEST_ROOT / "fixtures"
DEFAULT_PDE_CORPUS_ROOT = Path(
    os.environ.get("PDE_REPO_ROOT")
    or os.environ.get("MATH_CORPUS_ROOT")
    or (
        Path.home()
        / "Documents"
        / "Department_of_Defense_Typst"
        / "study"
        / "Partial_Differential_Equations"
    )
).expanduser()
DEFAULT_CANDIDATE_SOURCES_ROOT = (
    REPO_ROOT.parent
    / "typst-linter"
    / "validation"
    / "TL-HANDOFF-20261116-01"
    / "candidate-sources"
)


class SplitLeakageError(ValueError):
    """Raised when non-train data is passed into threshold fitting or leaked into code."""


@dataclass(frozen=True)
class SplitTarget:
    """Immutable specification of a single benchmark evaluation target.

    When ``perturbation`` is set, the gold file at ``relative_path`` is mutated by the
    named deterministic mutator from ``synthetic_perturbations`` and ``subsection_id`` may
    be ``"auto:last"`` or ``"auto:contains:<marker>"`` (resolved on the mutated text).
    """

    target_id: str
    split: SplitName
    expected_pass: bool
    source_kind: SourceKind
    relative_path: str
    mode: EvaluationMode = "section-check"
    subsection_id: str | None = None
    line_range: tuple[int, int] | None = None
    perturbation: str | None = None
    description: str = ""

    def resolve_path(
        self,
        *,
        pde_repo_root: str | Path = DEFAULT_PDE_CORPUS_ROOT,
        fixtures_dir: str | Path = FIXTURES_DIR,
        candidate_sources_root: str | Path = DEFAULT_CANDIDATE_SOURCES_ROOT,
    ) -> Path:
        """Resolve the concrete `.typ` path for this target."""
        if self.source_kind == "pde_repo":
            return Path(pde_repo_root) / self.relative_path
        if self.source_kind == "test_fixture":
            return Path(fixtures_dir) / self.relative_path
        if self.source_kind == "candidate_sources":
            return Path(candidate_sources_root) / self.relative_path
        raise ValueError(f"Unknown source_kind: {self.source_kind!r}")


@dataclass(frozen=True)
class SplitExample:
    """Pre-evaluated `(doc, questions, answers)` bundle ready for deterministic scoring."""

    target_id: str
    split: SplitName
    expected_pass: bool
    doc: ParsedDocument
    questions: tuple[QuestionSpec, ...]
    answers: Mapping[str, DecisionAnswer]
    line_range: tuple[int, int] | None = None


@dataclass(frozen=True)
class SplitMetrics:
    """Conjunctive Gate performance summary for one split."""

    split: str
    total_examples: int
    positive_count: int
    negative_count: int
    gold_passed: int
    gold_failed: int
    negative_failed: int
    negative_passed: int
    gold_pass_rate: float
    gold_fpr: float
    negative_fail_rate: float
    balanced_accuracy: float
    precision: float
    recall: float
    f1: float
    per_example: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "split": self.split,
            "total_examples": self.total_examples,
            "positive_count": self.positive_count,
            "negative_count": self.negative_count,
            "gold_passed": self.gold_passed,
            "gold_failed": self.gold_failed,
            "negative_failed": self.negative_failed,
            "negative_passed": self.negative_passed,
            "gold_pass_rate": self.gold_pass_rate,
            "gold_fpr": self.gold_fpr,
            "negative_fail_rate": self.negative_fail_rate,
            "balanced_accuracy": self.balanced_accuracy,
            "precision": self.precision,
            "recall": self.recall,
            "f1": self.f1,
            "per_example": list(self.per_example),
        }


def _subsection_targets(
    *,
    prefix: str,
    split: SplitName,
    expected_pass: bool,
    source_kind: SourceKind,
    relative_path: str,
    subsection_ids: Sequence[str],
    include_document_check: bool = False,
) -> tuple[SplitTarget, ...]:
    items: list[SplitTarget] = [
        SplitTarget(
            target_id=f"{prefix}_{sid}",
            split=split,
            expected_pass=expected_pass,
            source_kind=source_kind,
            relative_path=relative_path,
            mode="section-check",
            subsection_id=sid,
            description=f"{relative_path} subsection {sid}",
        )
        for sid in subsection_ids
    ]
    if include_document_check:
        items.append(
            SplitTarget(
                target_id=f"{prefix}_doc",
                split=split,
                expected_pass=expected_pass,
                source_kind=source_kind,
                relative_path=relative_path,
                mode="document-check",
                description=f"{relative_path} full document-check",
            )
        )
    return tuple(items)


def _fixture(
    target_id: str,
    expected_pass: bool,
    relative_path: str,
    mode: EvaluationMode,
    subsection_id: str | None,
    description: str,
) -> SplitTarget:
    return SplitTarget(
        target_id=target_id,
        split="train",
        expected_pass=expected_pass,
        source_kind="test_fixture",
        relative_path=relative_path,
        mode=mode,
        subsection_id=subsection_id,
        description=description,
    )


_TRAIN_TARGETS: tuple[SplitTarget, ...] = (
    # Real Gold Positives: chapter 3 (3.3, 3.4) + clean modern-macro chapter 2 (2.2, 2.3)
    *_subsection_targets(
        prefix="train_ch3_3_3",
        split="train",
        expected_pass=True,
        source_kind="pde_repo",
        relative_path="chapter 3/3.3.typ",
        subsection_ids=("S00", "S01", "S02", "S03", "S04", "S05", "S06"),
        include_document_check=True,
    ),
    *_subsection_targets(
        prefix="train_ch3_3_4",
        split="train",
        expected_pass=True,
        source_kind="pde_repo",
        relative_path="chapter 3/3.4.typ",
        subsection_ids=("S00", "S01", "S02", "S03", "S04"),
        include_document_check=True,
    ),
    *_subsection_targets(
        prefix="train_ch2_2_2",
        split="train",
        expected_pass=True,
        source_kind="pde_repo",
        relative_path="chapter 2/2.2.typ",
        subsection_ids=("S00", "S01"),
    ),
    *_subsection_targets(
        prefix="train_ch2_2_3",
        split="train",
        expected_pass=True,
        source_kind="pde_repo",
        relative_path="chapter 2/2.3.typ",
        subsection_ids=("S00", "S01"),
    ),
    # Synthetic Positive fixtures in test/fixtures/
    _fixture("train_syn_pos_exploratory_S01", True, "positive_exploratory_section.typ",
             "section-check", "S01", "Synthetic exploratory section positive"),
    _fixture("train_syn_pos_exploratory_doc", True, "positive_exploratory_section.typ",
             "document-check", None, "Synthetic exploratory section positive (document-check)"),
    _fixture("train_syn_pos_signposted_S01", True, "positive_signposted_proof.typ",
             "section-check", "S01", "Synthetic signposted proof positive"),
    _fixture("train_syn_pos_signposted_reader", True, "positive_signposted_proof.typ",
             "reader-check", "S01", "Synthetic signposted proof positive (reader-check)"),
    # Synthetic Negative fixtures in test/fixtures/
    _fixture("train_syn_neg_compressed_tail_S02", False, "compressed_tail.typ",
             "section-check", "S02", "Synthetic compressed tail subsection negative"),
    _fixture("train_syn_neg_compressed_tail_doc", False, "compressed_tail.typ",
             "document-check", None, "Synthetic compressed tail negative (document-check)"),
    _fixture("train_syn_neg_spatial_deixis_S01", False, "spatial_deixis.typ",
             "section-check", "S01", "Synthetic spatial deixis + fuzzy verb negative"),
    _fixture("train_syn_neg_unverified_candidate_S01", False, "unverified_candidate.typ",
             "section-check", "S01", "Synthetic Tier-1 unverified candidate negative"),
    _fixture("train_syn_neg_completeness_compressed_reader", False, "completeness_compressed.typ",
             "reader-check", "S01", "Synthetic compressed sub-proof negative (reader-check)"),
    _fixture("train_syn_neg_completeness_compressed_S01", False, "completeness_compressed.typ",
             "section-check", "S01", "Synthetic compressed sub-proof negative (section-check)"),
    _fixture("train_syn_neg_dirty_title_verbal_algebra_S01", False,
             "dirty_title_and_verbal_algebra.typ", "section-check", "S01",
             "Synthetic verbal algebra negative"),
    _fixture("train_syn_neg_dirty_title_verbal_algebra_doc", False,
             "dirty_title_and_verbal_algebra.typ", "document-check", None,
             "Synthetic dirty title + verbal algebra negative (document-check)"),
)

_DEV_VAL_TARGETS: tuple[SplitTarget, ...] = (
    *_subsection_targets(
        prefix="dev_val_ch3_3_5",
        split="dev_val",
        expected_pass=True,
        source_kind="pde_repo",
        relative_path="chapter 3/3.5.typ",
        subsection_ids=("S00", "S01", "S02", "S03"),
        include_document_check=True,
    ),
    *_subsection_targets(
        prefix="dev_val_ch3_3_6",
        split="dev_val",
        expected_pass=True,
        source_kind="pde_repo",
        relative_path="chapter 3/3.6.typ",
        subsection_ids=("S00", "S01", "S02", "S03"),
        include_document_check=True,
    ),
    *_subsection_targets(
        prefix="dev_val_supp_schwartz_kernel",
        split="dev_val",
        expected_pass=True,
        source_kind="pde_repo",
        relative_path="Supplementary/Schwartz_kernel_theorem.typ",
        subsection_ids=("S00", "S01", "S02", "S03", "S04"),
        include_document_check=True,
    ),
    SplitTarget(
        target_id="dev_val_cand_4_1_S01_L86_96",
        split="dev_val",
        expected_pass=False,
        source_kind="candidate_sources",
        relative_path="chapter 4/4.1.typ",
        mode="section-check",
        subsection_id="S01",
        line_range=(86, 96),
        description="Candidate 4.1.typ S01 localized span (L86:96)",
    ),
    *_subsection_targets(
        prefix="dev_val_cand_4_1",
        split="dev_val",
        expected_pass=False,
        source_kind="candidate_sources",
        relative_path="chapter 4/4.1.typ",
        subsection_ids=("S02", "S03", "S04"),
        include_document_check=True,
    ),
)

_SEALED_TEST_TARGETS: tuple[SplitTarget, ...] = (
    # Unseen out-of-domain Gold Positives (modern `#paragraph_tab` macro files)
    *_subsection_targets(
        prefix="sealed_ch2_2_4",
        split="sealed_test",
        expected_pass=True,
        source_kind="pde_repo",
        relative_path="chapter 2/2.4.typ",
        subsection_ids=("S01", "S02", "S03", "S04", "S05"),
    ),
    *_subsection_targets(
        prefix="sealed_ch2_2_5",
        split="sealed_test",
        expected_pass=True,
        source_kind="pde_repo",
        relative_path="chapter 2/2.5.typ",
        subsection_ids=("S00", "S01", "S02"),
    ),
    *_subsection_targets(
        prefix="sealed_ch1_1_15",
        split="sealed_test",
        expected_pass=True,
        source_kind="pde_repo",
        relative_path="chapter 1/1.15.typ",
        subsection_ids=("S00", "S01"),
    ),
    *_subsection_targets(
        prefix="sealed_ch1_1_16",
        split="sealed_test",
        expected_pass=True,
        source_kind="pde_repo",
        relative_path="chapter 1/1.16.typ",
        subsection_ids=("S00", "S01", "S02", "S03", "S04"),
    ),
    # Deterministic perturbation negatives built from the sealed gold files
    SplitTarget(
        target_id="sealed_pert_2_5_spatial_deixis",
        split="sealed_test",
        expected_pass=False,
        source_kind="pde_repo",
        relative_path="chapter 2/2.5.typ",
        mode="section-check",
        subsection_id="auto:contains:The first term on the right-hand side represents",
        perturbation="inject_spatial_deixis",
        description="2.5 with mannot annotations stripped and positional prose injected",
    ),
    SplitTarget(
        target_id="sealed_pert_2_4_lexical_drift",
        split="sealed_test",
        expected_pass=False,
        source_kind="pde_repo",
        relative_path="chapter 2/2.4.typ",
        mode="section-check",
        subsection_id="auto:contains:harmless",
        perturbation="inject_lexical_drift",
        description="2.4 with alias drift and fuzzy metaphor verbs injected",
    ),
    SplitTarget(
        target_id="sealed_pert_2_4_tail_collapse",
        split="sealed_test",
        expected_pass=False,
        source_kind="pde_repo",
        relative_path="chapter 2/2.4.typ",
        mode="section-check",
        subsection_id="auto:last",
        perturbation="inject_tail_collapse",
        description="2.4 with tail subsections collapsed into terse proposition stacks",
    ),
    SplitTarget(
        target_id="sealed_pert_2_5_fake_dilemma",
        split="sealed_test",
        expected_pass=False,
        source_kind="pde_repo",
        relative_path="chapter 2/2.5.typ",
        mode="section-check",
        subsection_id="auto:contains:naively inverting",
        perturbation="inject_fake_dilemma",
        description="2.5 with an artificial failed-approach narrative injected",
    ),
)

# Files intentionally excluded from all splits so parser/typo artifacts do not distort metrics.
LEGACY_EXCLUDED: Mapping[str, str] = MappingProxyType(
    {
        "chapter 1/1.11.typ": "early-generation file with known typos",
        "chapter 2/2.6.typ": "legacy `#paragraph-tab` macro",
        "chapter 2/2.7.typ": "legacy `#paragraph-tab` macro",
        "chapter 2/2.8.typ": "legacy `#paragraph-tab` macro, no subsections",
        "chapter 2/2.9.typ": "legacy `#paragraph-tab` macro",
        "chapter 2/2.10.typ": "legacy `#paragraph-tab` macro, no subsections",
        "chapter 2/2.11.typ": "legacy `#paragraph-tab` macro",
    }
)

BENCHMARK_SPLITS: Mapping[SplitName, tuple[SplitTarget, ...]] = MappingProxyType(
    {
        "train": _TRAIN_TARGETS,
        "dev_val": _DEV_VAL_TARGETS,
        "sealed_test": _SEALED_TEST_TARGETS,
    }
)


def get_split_targets(
    split: SplitName,
    *,
    modes: Sequence[EvaluationMode] | None = None,
) -> tuple[SplitTarget, ...]:
    """Return targets in `split`, optionally filtered by `EvaluationMode`."""
    targets = BENCHMARK_SPLITS[split]
    if modes is None:
        return targets
    allowed = set(modes)
    return tuple(t for t in targets if t.mode in allowed)


_OTHER_PREDICATES = (
    "tier1_math_gate_passed",
    "quantitative_density_passed",
    "rendered_legibility_passed",
    "reader_paragraphs_passed",
)


def _failing_predicate_names(verdict: Mapping[str, Any]) -> list[str]:
    pred_keys = (
        "tier1_math_gate_passed",
        "core_defects_passed",
        "quantitative_density_passed",
        "rendered_legibility_passed",
        "reader_paragraphs_passed",
    )
    return [k for k in pred_keys if not bool(verdict.get(k, True))]


def _active_view(
    rep: EvaluationReport, ex: SplitExample
) -> tuple[bool, float, Mapping[str, Any]]:
    if ex.line_range is not None:
        score = rep.scoped_score if rep.scoped_score is not None else rep.overall_score
        return bool(rep.scoped_passed), score, rep.gate_verdict.get("scoped", rep.gate_verdict)
    return bool(rep.passed), rep.overall_score, rep.gate_verdict


def _metrics_from_outcomes(
    split_name: str,
    outcomes: Sequence[tuple[bool, bool]],
    per_example: Sequence[dict[str, Any]],
) -> SplitMetrics:
    gold_passed = sum(1 for exp, act in outcomes if exp and act)
    gold_failed = sum(1 for exp, act in outcomes if exp and not act)
    neg_failed = sum(1 for exp, act in outcomes if not exp and not act)
    neg_passed = sum(1 for exp, act in outcomes if not exp and act)
    pos_count = gold_passed + gold_failed
    neg_count = neg_failed + neg_passed
    gold_pass_rate = (gold_passed / pos_count) if pos_count > 0 else 1.0
    gold_fpr = (gold_failed / pos_count) if pos_count > 0 else 0.0
    neg_fail_rate = (neg_failed / neg_count) if neg_count > 0 else 1.0
    balanced_acc = 0.5 * (gold_pass_rate + neg_fail_rate)
    if neg_failed == 0 and gold_failed == 0:
        precision = 1.0 if neg_count == 0 else 0.0
    else:
        precision = neg_failed / (neg_failed + gold_failed)
    recall = neg_fail_rate
    f1 = (
        (2.0 * precision * recall / (precision + recall))
        if (precision + recall) > 0.0
        else 0.0
    )
    return SplitMetrics(
        split=split_name,
        total_examples=len(outcomes),
        positive_count=pos_count,
        negative_count=neg_count,
        gold_passed=gold_passed,
        gold_failed=gold_failed,
        negative_failed=neg_failed,
        negative_passed=neg_passed,
        gold_pass_rate=round(gold_pass_rate, 4),
        gold_fpr=round(gold_fpr, 4),
        negative_fail_rate=round(neg_fail_rate, 4),
        balanced_accuracy=round(balanced_acc, 4),
        precision=round(precision, 4),
        recall=round(recall, 4),
        f1=round(f1, 4),
        per_example=tuple(per_example),
    )


def evaluate_split(
    examples: Sequence[SplitExample],
    config: ScoringConfig | None = None,
) -> SplitMetrics:
    """Evaluate a sequence of `SplitExample` items under `config` without fitting."""
    cfg = config or ScoringConfig()
    split_labels = {ex.split for ex in examples}
    split_name = next(iter(split_labels)) if len(split_labels) == 1 else "mixed"

    outcomes: list[tuple[bool, bool]] = []
    per_example: list[dict[str, Any]] = []
    for ex in examples:
        rep = score_document(
            ex.doc, ex.questions, ex.answers, config=cfg, line_range=ex.line_range
        )
        actual_pass, active_score, verdict = _active_view(rep, ex)
        outcomes.append((ex.expected_pass, actual_pass))
        per_example.append(
            {
                "target_id": ex.target_id,
                "split": ex.split,
                "mode": ex.doc.mode,
                "expected_pass": ex.expected_pass,
                "actual_pass": actual_pass,
                "correct": actual_pass == ex.expected_pass,
                "auxiliary_score": active_score,
                "failing_predicates": _failing_predicate_names(verdict),
                "blocking_core_defect_ids": list(verdict.get("blocking_core_defect_ids", [])),
                "tier_a_blocking_ids": list(verdict.get("tier_a_blocking_ids", [])),
                "tier_b_blocking_ids": list(verdict.get("tier_b_blocking_ids", [])),
                "local_polish_quorum": dict(verdict.get("local_polish_quorum", {})),
            }
        )
    return _metrics_from_outcomes(split_name, outcomes, per_example)


def _assert_train_only(train_examples: Sequence[SplitExample]) -> None:
    non_train_targets = [
        t for name in SPLIT_NAMES if name != "train" for t in BENCHMARK_SPLITS[name]
    ]
    non_train_ids = {t.target_id for t in non_train_targets}
    non_train_relpaths = {t.relative_path for t in non_train_targets}
    non_train_filenames = {Path(t.relative_path).name for t in non_train_targets}
    for ex in train_examples:
        if ex.split != "train" or ex.target_id in non_train_ids:
            raise SplitLeakageError(
                f"Non-train example {ex.target_id!r} (split={ex.split!r}) "
                "cannot be passed to fit_conjunctive_thresholds"
            )
        norm_path = ex.doc.target_path.replace("\\", "/")
        if Path(norm_path).name in non_train_filenames or any(
            rel in norm_path for rel in non_train_relpaths
        ):
            raise SplitLeakageError(
                f"Non-train path {ex.doc.target_path!r} detected in fit_conjunctive_thresholds"
            )


def _fast_core_outcome(
    rep: EvaluationReport, ex: SplitExample, cfg: ScoringConfig
) -> bool:
    """Recompute gate pass/fail for new core-gate thresholds from a cached report."""
    if ex.line_range is not None:
        verdict = rep.gate_verdict.get("scoped", rep.gate_verdict)
        core = evaluate_core_gate(
            rep.scoped_defects, mode=ex.doc.mode, cfg=cfg, strict_local=True
        )
    else:
        verdict = rep.gate_verdict
        core = evaluate_core_gate(
            rep.defects,
            mode=ex.doc.mode,
            cfg=cfg,
            evaluated_block_counts=verdict.get("evaluated_block_counts", {}),
            strict_local=ex.doc.mode == "reader-check",
        )
    return bool(core["passed"]) and all(bool(verdict.get(k, True)) for k in _OTHER_PREDICATES)


def _class_balanced_objective(
    outcomes: Sequence[tuple[bool, bool]],
) -> tuple[float, float]:
    """Return `(balanced_accuracy, f1)`; balanced accuracy weighs both classes equally."""
    m = _metrics_from_outcomes("train", outcomes, ())
    return m.balanced_accuracy, m.f1


_CORE_PRIOR = {
    "core_gate_defect_threshold": 0.78,
    "core_gate_confidence_threshold": 0.78,
    "min_local_polish_count": 2,
    "min_local_polish_rate": 0.10,
    "local_polish_single_hit_threshold": 0.95,
}


def _prior_distance(cand: ScoringConfig) -> float:
    return (
        abs(cand.core_gate_defect_threshold - _CORE_PRIOR["core_gate_defect_threshold"])
        + abs(cand.core_gate_confidence_threshold - _CORE_PRIOR["core_gate_confidence_threshold"])
        + 0.05 * abs(cand.min_local_polish_count - _CORE_PRIOR["min_local_polish_count"])
        + abs(cand.min_local_polish_rate - _CORE_PRIOR["min_local_polish_rate"])
        + abs(
            cand.local_polish_single_hit_threshold
            - _CORE_PRIOR["local_polish_single_hit_threshold"]
        )
    )


def fit_conjunctive_thresholds(
    train_examples: Sequence[SplitExample],
    *,
    base_config: ScoringConfig | None = None,
) -> ScoringConfig:
    """Fit Conjunctive Gate thresholds strictly on `train_examples`.

    Joint grid search over Tier A/B hit thresholds and the Tier B quorum
    `(min_local_polish_count, min_local_polish_rate, local_polish_single_hit_threshold)`,
    then coordinate refinement of the quantitative density thresholds. The objective is
    class-balanced (balanced accuracy first, then F1), so adding more positives can never
    out-vote the negatives; ties prefer the configuration closest to the documented prior.
    Raises `SplitLeakageError` if any `dev_val` or `sealed_test` example is supplied.
    """
    if not train_examples:
        raise ValueError("train_examples must be non-empty")
    _assert_train_only(train_examples)

    cfg = base_config or ScoringConfig()
    base_reports = [
        score_document(ex.doc, ex.questions, ex.answers, config=cfg, line_range=ex.line_range)
        for ex in train_examples
    ]

    hit_grid = (0.70, 0.75, 0.78, 0.80, 0.82, 0.85, 0.88)
    count_grid = (1, 2, 3, 4)
    rate_grid = (0.0, 0.05, 0.10, 0.15, 0.20)
    single_grid = (0.90, 0.93, 0.95, 0.98, 1.01)

    best_cfg = cfg
    best_key: tuple[float, float, float] | None = None
    for p_th in hit_grid:
        for c_th in hit_grid:
            for n_min in count_grid:
                for r_min in rate_grid:
                    for s_th in single_grid:
                        cand = replace(
                            cfg,
                            core_gate_defect_threshold=p_th,
                            core_gate_confidence_threshold=c_th,
                            min_local_polish_count=n_min,
                            min_local_polish_rate=r_min,
                            local_polish_single_hit_threshold=s_th,
                        )
                        outcomes = [
                            (ex.expected_pass, _fast_core_outcome(rep, ex, cand))
                            for rep, ex in zip(base_reports, train_examples)
                        ]
                        bal, f1 = _class_balanced_objective(outcomes)
                        key = (bal, f1, -round(_prior_distance(cand), 6))
                        if best_key is None or key > best_key:
                            best_key = key
                            best_cfg = cand

    quant_grids: tuple[tuple[str, tuple[float, ...]], ...] = (
        ("quant_min_prose_per_theorem", (6.0, 6.5, 7.0, 7.5)),
        ("quant_multi_proof_min_lines", (15.0, 18.0, 20.0)),
        ("quant_multi_proof_min_density", (14.0, 16.0, 18.0)),
        ("quant_single_proof_min_lines", (10.0, 12.0, 14.0)),
        ("quant_single_proof_min_density", (12.0, 14.0, 16.0)),
    )
    for field_name, candidates in quant_grids:
        prior_val = getattr(cfg, field_name)
        m_best = evaluate_split(train_examples, best_cfg)
        best_q = (m_best.balanced_accuracy, m_best.f1, -abs(getattr(best_cfg, field_name) - prior_val))
        for val in candidates:
            cand = replace(best_cfg, **{field_name: val})
            m_cand = evaluate_split(train_examples, cand)
            cand_q = (m_cand.balanced_accuracy, m_cand.f1, -abs(val - prior_val))
            if cand_q > best_q:
                best_q = cand_q
                best_cfg = cand

    return best_cfg


HELD_OUT_FORBIDDEN_FILENAMES: tuple[str, ...] = (
    "3.5.typ",
    "3.6.typ",
    "Schwartz_kernel_theorem.typ",
    "4.1.typ",
    "2.4.typ",
    "2.5.typ",
    "1.15.typ",
    "1.16.typ",
    "candidate-sources",
    "TL-HANDOFF-20261116-01",
)

HELD_OUT_FORBIDDEN_PHRASES: tuple[str, ...] = (
    "Lambda^s",
    "Lambda^(s)",
    "Lambda^(-s)",
    "u_m",
    "u_(m)",
    "H^s",
    "H^(s)",
    "sesquilinearity",
    "in the trace proof",
    "at the end of the previous subsection",
    "from the first subsection",
    "Next, we verify completeness",
    "Taylor, Proposition",
    "translation-trigonometric-basis",
    "2xi_(1)",
    "in PDE regularity arguments",
    "Hankel transforms",
    "Mellin transform",
    "Jacobi's transformation",
    "Poisson's summation formula",
    "separable test functions",
)


def assert_zero_held_out_leakage() -> None:
    """Verify no dev_val/sealed_test filenames or verbatim phrases leak into code or fixtures."""
    catalog_src = Path(catalog_mod.__file__).read_text(encoding="utf-8")
    scorer_src = Path(scorer_mod.__file__).read_text(encoding="utf-8")
    fitter_src = "\n".join(
        inspect.getsource(fn)
        for fn in (
            fit_conjunctive_thresholds,
            _fast_core_outcome,
            _class_balanced_objective,
            _prior_distance,
        )
    )
    runner_src = (Path(__file__).resolve().parent / "runner.py").read_text(encoding="utf-8")

    for label, src in {
        "catalog.py": catalog_src,
        "scorer.py": scorer_src,
        "fit_conjunctive_thresholds": fitter_src,
    }.items():
        for fn in HELD_OUT_FORBIDDEN_FILENAMES:
            if fn in src:
                raise SplitLeakageError(f"Held-out filename {fn!r} leaked into {label}")

    phrase_targets: dict[str, str] = {
        "catalog.py": catalog_src,
        "scorer.py": scorer_src,
        "fit_conjunctive_thresholds": fitter_src,
        "runner.py": runner_src,
    }
    if FIXTURES_DIR.is_dir():
        for typ_path in sorted(FIXTURES_DIR.glob("*.typ")):
            phrase_targets[f"fixtures/{typ_path.name}"] = typ_path.read_text(encoding="utf-8")
    for label, src in phrase_targets.items():
        for phrase in HELD_OUT_FORBIDDEN_PHRASES:
            if phrase in src:
                raise SplitLeakageError(
                    f"Held-out verbatim phrase {phrase!r} leaked into {label}"
                )


# Backwards-compatible alias referenced by older reports (core templates set).
_ = BLOCKING_CORE_TEMPLATES

__all__ = [
    "BENCHMARK_SPLITS",
    "DEFAULT_CANDIDATE_SOURCES_ROOT",
    "DEFAULT_PDE_CORPUS_ROOT",
    "FIXTURES_DIR",
    "HELD_OUT_FORBIDDEN_FILENAMES",
    "HELD_OUT_FORBIDDEN_PHRASES",
    "LEGACY_EXCLUDED",
    "SPLIT_NAMES",
    "SplitExample",
    "SplitLeakageError",
    "SplitMetrics",
    "SplitName",
    "SplitTarget",
    "assert_zero_held_out_leakage",
    "evaluate_split",
    "fit_conjunctive_thresholds",
    "get_split_targets",
]
