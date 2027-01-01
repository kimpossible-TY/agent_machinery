"""Unit tests for two-tier Conjunctive Gate (`(b-2)`), unwarped auxiliary convergence score,
and DSPy-style three-way `train` / `dev_val` / `sealed_test` calibration splits.
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError
import math
from pathlib import Path
import sys
from typing import Any

import pytest

_TEST_DIR = str(Path(__file__).resolve().parent)
if _TEST_DIR not in sys.path:
    sys.path.insert(0, _TEST_DIR)

from benchmark.runner import collect_split_examples, run_split_calibration
from benchmark.splits import (
    BENCHMARK_SPLITS,
    DEFAULT_CANDIDATE_SOURCES_ROOT,
    DEFAULT_PDE_CORPUS_ROOT,
    FIXTURES_DIR,
    LEGACY_EXCLUDED,
    SplitExample,
    SplitLeakageError,
    _fast_core_outcome,
    assert_zero_held_out_leakage,
    evaluate_split,
    fit_conjunctive_thresholds,
    get_split_targets,
)
from math_agent_linter.catalog import TEMPLATES_BY_ID, build_questions
from math_agent_linter.engine import (
    DecisionClient,
    MockGenAIClient,
    ScoringConfig,
    evaluate_document,
    score_document,
)
from math_agent_linter.engine.scorer import (
    TIER_A_SINGLE_HIT_TEMPLATES,
    TIER_B_LOCAL_POLISH_TEMPLATES,
)
from math_agent_linter.models import (
    BlockSpan,
    DecisionAnswer,
    EvaluationReport,
    ParsedDocument,
    QuantitativeSignals,
    ResolvedReference,
)
from math_agent_linter.parser import parse_typst_file


def _build_large_subsection_doc(
    *,
    mode: str = "section-check",
    prose_count: int = 20,
    tail_collapse_warning: bool = False,
) -> ParsedDocument:
    blocks: list[BlockSpan] = [
        BlockSpan(
            block_id="S01",
            kind="S",
            subsection_id="S01",
            line_start=1,
            line_end=260,
            text="=== Large Exploratory Subsection\n...",
        ),
        BlockSpan(
            block_id="B01",
            kind="B",
            subsection_id="S01",
            line_start=5,
            line_end=35,
            text='#proposition(title: "Clean statement")[...]\n#proof[...]',
        ),
        BlockSpan(
            block_id="E01",
            kind="E",
            subsection_id="S01",
            line_start=12,
            line_end=16,
            text="$ E(t) = e^(-2 gamma t) E(0) $",
        ),
    ]
    for idx in range(1, prose_count + 1):
        ls = 40 + idx * 8
        blocks.append(
            BlockSpan(
                block_id=f"P{idx:02d}",
                kind="P",
                subsection_id="S01",
                line_start=ls,
                line_end=ls + 5,
                text=f"Exploratory paragraph {idx} motivating the step.",
            )
        )
    refs = [
        ResolvedReference(
            block_id="R01",
            subsection_id="S01",
            line_start=42,
            line_end=42,
            ref_syntax='#(s.ref)("energy")',
            target_key="energy",
            target_excerpt="E(t) = integral u(x, t)^2 dx",
            context_text='Using #(s.ref)("energy"), we conclude...',
        )
    ]
    return ParsedDocument(
        target_path="synthetic_large.typ",
        mode=mode,  # type: ignore[arg-type]
        tagged_text="\n".join(f"[{b.block_id}]" for b in blocks) + "\n[R01]",
        blocks=blocks,
        references=refs,
        quantitative_signals=QuantitativeSignals(
            subsection_metrics={
                "S01": {
                    "prose_lines": 60.0,
                    "theorem_block_count": 1.0,
                    "proof_count": 1.0,
                    "prose_per_theorem": 60.0,
                    "lines_per_proof": 28.0,
                    "exposition_density": 44.0,
                }
            },
            tail_collapse_warning=tail_collapse_warning,
        ),
    )


# ---------------------------------------------------------------------------
# 1. EvaluationReport backwards compatibility & gate_verdict / cache_stats
# ---------------------------------------------------------------------------


def test_evaluation_report_defaults_gate_verdict_and_cache_stats() -> None:
    rep = EvaluationReport(
        mode="section-check",
        target_path="demo.typ",
        overall_score=0.91,
        passed=True,
        tier1_math_gate_passed=True,
        quantitative_signals=QuantitativeSignals(),
    )
    assert rep.gate_verdict == {}
    assert rep.cache_stats == {}
    dumped = rep.model_dump(mode="json")
    assert dumped["gate_verdict"] == {}
    assert dumped["cache_stats"] == {}


# ---------------------------------------------------------------------------
# 2. Two-Tier Core Gate (Tier A Single-Hit vs Tier B Multiple-Testing Quorum)
# ---------------------------------------------------------------------------


def test_tier_a_single_hit_blocks_large_section_without_warping_score() -> None:
    """A single high-confidence Tier A blocker (`P_fuzzy_metaphor_verb`) in a 24-block
    subsection blocks immediately while keeping `overall_score` equal to the unwarped expectation.
    """
    assert "P_fuzzy_metaphor_verb" in TIER_A_SINGLE_HIT_TEMPLATES
    assert "E_spatial_deixis_prose" in TIER_B_LOCAL_POLISH_TEMPLATES
    assert TIER_A_SINGLE_HIT_TEMPLATES.isdisjoint(TIER_B_LOCAL_POLISH_TEMPLATES)

    doc = _build_large_subsection_doc(mode="section-check", prose_count=20)
    questions = build_questions(doc, include_multimodal=False)

    overrides: dict[str, Any] = {
        "P01__P_fuzzy_metaphor_verb": {
            "type": "noul",
            "noul": 0.90,
            "confidence": 0.92,
        }
    }
    report = evaluate_document(
        doc,
        decision_client=DecisionClient(client=MockGenAIClient(overrides=overrides)),
        questions=questions,
    )

    assert report.overall_score > 0.90
    assert report.subsection_scores["S01"] == report.overall_score
    assert report.gate_verdict["auxiliary_score"] == report.overall_score

    assert report.passed is False
    gv = report.gate_verdict
    assert gv["architecture"] == "conjunctive_v1"
    assert gv["tier1_math_gate_passed"] is True
    assert gv["core_defects_passed"] is False
    assert gv["core_tier_a_passed"] is False
    assert gv["core_tier_b_passed"] is True
    assert gv["tier_a_blocking_ids"] == ["P01__P_fuzzy_metaphor_verb"]
    assert gv["blocking_core_defect_ids"] == ["P01__P_fuzzy_metaphor_verb"]
    assert gv["local_polish_mode"] == "quorum"


def test_tier_b_quorum_prevents_multiple_testing_fp_while_blocking_clusters_and_scoped_lines() -> None:
    """Tier B local polish templates require a quorum in long subsections,
    block immediately when clustered or ultra-high-confidence, and stay strict in `--lines`.
    """
    doc = _build_large_subsection_doc(mode="section-check", prose_count=20)
    questions = build_questions(doc, include_multimodal=False)

    # Case 1: Single moderate-high Tier B hit (1 / 24 blocks = 4.2% < 10%) in full subsection -> PASS
    # while localized `--lines 10:18` over E01 stays STRICT -> FAIL!
    single_override: dict[str, Any] = {
        "E01__E_spatial_deixis_prose": {
            "type": "noul",
            "noul": 0.88,
            "confidence": 0.88,
        }
    }
    rep_single = evaluate_document(
        doc,
        decision_client=DecisionClient(client=MockGenAIClient(overrides=single_override)),
        questions=questions,
        line_range=(10, 18),
    )
    assert rep_single.passed is True
    assert rep_single.gate_verdict["core_tier_b_passed"] is True
    assert rep_single.gate_verdict["local_polish_quorum"]["S01"]["hits"] == 1
    assert rep_single.gate_verdict["local_polish_quorum"]["S01"]["blocked"] is False
    # Scoped `--lines 10:18` keeps strict single-hit sensitivity
    assert rep_single.scoped_passed is False
    assert rep_single.gate_verdict["scoped"]["local_polish_mode"] == "strict"
    assert rep_single.gate_verdict["scoped"]["core_tier_b_passed"] is False
    assert rep_single.gate_verdict["scoped"]["tier_b_blocking_ids"] == [
        "E01__E_spatial_deixis_prose"
    ]

    # Case 2: Clustered Tier B quorum (3 / 24 = 12.5% >= 10% and count=3 >= 2) -> FAIL full subsection
    cluster_overrides: dict[str, Any] = {
        "E01__E_spatial_deixis_prose": {"type": "noul", "noul": 0.86, "confidence": 0.88},
        "P01__P_verbal_algebra": {"type": "noul", "noul": 0.85, "confidence": 0.87},
        "P02__P_verbal_algebra": {"type": "noul", "noul": 0.84, "confidence": 0.86},
    }
    rep_cluster = evaluate_document(
        doc,
        decision_client=DecisionClient(client=MockGenAIClient(overrides=cluster_overrides)),
        questions=questions,
    )
    assert rep_cluster.passed is False
    assert rep_cluster.gate_verdict["core_tier_a_passed"] is True
    assert rep_cluster.gate_verdict["core_tier_b_passed"] is False
    assert rep_cluster.gate_verdict["local_polish_quorum"]["S01"]["hits"] == 3
    assert rep_cluster.gate_verdict["local_polish_quorum"]["S01"]["blocked"] is True
    assert len(rep_cluster.gate_verdict["tier_b_blocking_ids"]) == 3


def test_exact_unwarped_weighted_expectation_no_multiplicative_or_additive_distortion() -> None:
    """Verify `subsection_scores` and `scoped_score` match exact `sum(q * w) / sum(w)`."""
    doc = ParsedDocument(
        target_path="exact_math.typ",
        mode="section-check",
        tagged_text="[S01]\n[P01]\n[E01]",
        blocks=[
            BlockSpan(block_id="S01", kind="S", subsection_id="S01", line_start=1, line_end=30, text="=== Sub"),
            BlockSpan(block_id="P01", kind="P", subsection_id="S01", line_start=5, line_end=12, text="Prose."),
            BlockSpan(block_id="E01", kind="E", subsection_id="S01", line_start=15, line_end=20, text="$ a = b $"),
        ],
        quantitative_signals=QuantitativeSignals(
            subsection_metrics={"S01": {"prose_lines": 12.0, "theorem_block_count": 0.0}}
        ),
    )
    q_s = TEMPLATES_BY_ID["S_exposition_density"].instantiate("S01")  # weight 2.5
    q_p = TEMPLATES_BY_ID["P_fuzzy_metaphor_verb"].instantiate("P01")  # weight 2.0 (Tier A)
    q_e = TEMPLATES_BY_ID["E_equation_echo"].instantiate("E01")  # weight 1.0
    qs = [q_s, q_p, q_e]

    answers = {
        q_s.key: DecisionAnswer(key=q_s.key, qtype="score", score=1.6, confidence=0.90),  # q = 0.80
        q_p.key: DecisionAnswer(key=q_p.key, qtype="noul", noul=0.85, confidence=0.92),   # q = 0.15
        q_e.key: DecisionAnswer(key=q_e.key, qtype="noul", noul=0.30, confidence=0.90),   # q = 0.70
    }
    cfg = ScoringConfig()
    rep = score_document(doc, qs, answers, config=cfg, line_range=(4, 13))

    expected_sub = (0.80 * 2.5 + 0.15 * 2.0 + 0.70 * 1.0) / (2.5 + 2.0 + 1.0)
    assert math.isclose(rep.subsection_scores["S01"], round(expected_sub, 4), abs_tol=1e-4)
    assert math.isclose(rep.overall_score, round(expected_sub, 4), abs_tol=1e-4)
    assert rep.scoped_score == pytest.approx(0.15, abs=1e-4)
    assert rep.passed is False
    assert rep.scoped_passed is False
    assert rep.gate_verdict["scoped"]["blocking_core_defect_ids"] == ["P01__P_fuzzy_metaphor_verb"]


def test_minor_polish_and_low_confidence_core_flags_do_not_falsely_block_gate() -> None:
    """Style polish defects (`E_equation_echo`, `R_local_reconnection`, `P_footnote_spam`)
    and low-confidence core flags do NOT fail `core_defects_passed`.
    """
    base_doc = _build_large_subsection_doc(mode="section-check", prose_count=6)
    doc = base_doc.model_copy(
        update={
            "blocks": [
                (
                    b.model_copy(
                        update={"text": b.text + " #footnote[Trivial arithmetic.]"}
                    )
                    if b.block_id == "P01"
                    else b
                )
                for b in base_doc.blocks
            ]
        }
    )
    overrides: dict[str, Any] = {
        "E01__E_equation_echo": {"type": "noul", "noul": 0.84, "confidence": 0.85},
        "R01__R_local_reconnection": {"type": "noul", "noul": 0.20, "confidence": 0.85},
        "P01__P_footnote_spam": {"type": "noul", "noul": 0.85, "confidence": 0.88},
        "B01__B_logical_granularity": {"type": "score", "score": 0.45, "confidence": 0.62},
    }
    rep = evaluate_document(
        doc, decision_client=DecisionClient(client=MockGenAIClient(overrides=overrides))
    )
    assert len(rep.defects) == 4
    assert rep.gate_verdict["core_defects_passed"] is True
    assert rep.gate_verdict["local_block_concentration_passed"] is True
    assert rep.gate_verdict["blocking_core_defect_ids"] == []
    assert rep.passed is True


# ---------------------------------------------------------------------------
# 3. Individual Conjunctive Predicates & math-runner gate.py compatibility
# ---------------------------------------------------------------------------


def test_low_confidence_title_is_flagged_without_a_rendering_veto() -> None:
    doc = _build_large_subsection_doc(mode="document-check", prose_count=4)
    mock = MockGenAIClient(
        overrides={"B01__B_title_purity": {"type": "noul", "noul": 0.55, "confidence": 0.01}}
    )
    report = evaluate_document(
        doc, decision_client=DecisionClient(client=mock), include_multimodal=True, line_range=(5, 35)
    )
    assert any(d["template_id"] == "B_title_purity" for d in report.low_confidence_review_flags)
    assert report.passed and report.scoped_passed
    assert report.gate_verdict["rendered_legibility_passed"]
    assert report.gate_verdict["scoped"]["rendered_legibility_passed"]
    assert not any(d.template_id == "B_title_purity" for d in report.defects)
    # Mechanical punctuation and numbering rules belong to the Typst pass.
    spec = next(q for q in build_questions(doc, include_multimodal=True) if q.template_id == "B_title_purity")
    assert "semicolon" not in (spec.instructions + str(spec.criteria)).lower()


def test_document_cli_keeps_tail_warning_out_of_the_clean_head_range(monkeypatch, capsys):
    import json
    from math_agent_linter import cli
    from math_agent_linter.engine import RenderedArtifact

    monkeypatch.setattr(cli, "DecisionClient", lambda **kw: DecisionClient(client=MockGenAIClient(), **kw))
    monkeypatch.setattr(cli, "render_typst_document",
                        lambda *a, **kw: RenderedArtifact(page_images_base64=["YQ=="]))
    args = ["document-check", str(FIXTURES_DIR / "compressed_tail.typ"), "--no-cache", "--json"]
    assert cli.main([*args, "--lines", "4:35"]) == 0
    head = json.loads(capsys.readouterr().out)
    assert head["quantitative_signals"]["tail_collapse_warning"] is True
    assert head["passed"] is False and head["scoped_passed"] is True
    assert head["scoped_defects"] == []
    assert head["gate_verdict"]["scoped"]["quantitative_density_passed"]
    assert cli.main([*args, "--lines", "37:60"]) == 1
    tail = json.loads(capsys.readouterr().out)
    assert tail["scoped_passed"] is False
    assert not tail["gate_verdict"]["scoped"]["quantitative_density_passed"]
    assert cli.main(args) == 1
    assert not json.loads(capsys.readouterr().out)["passed"]


def test_conjunctive_predicates_tail_collapse_legibility_and_reader_floor() -> None:
    doc_tail = _build_large_subsection_doc(
        mode="document-check", prose_count=4, tail_collapse_warning=True
    )
    rep_tail = evaluate_document(
        doc_tail, decision_client=DecisionClient(client=MockGenAIClient())
    )
    assert rep_tail.overall_score > 0.90
    assert rep_tail.passed is False
    assert rep_tail.gate_verdict["quantitative_density_passed"] is False
    assert rep_tail.gate_verdict["core_defects_passed"] is True

    doc_clean = _build_large_subsection_doc(
        mode="document-check", prose_count=4, tail_collapse_warning=False
    )
    rep_title = evaluate_document(
        doc_clean,
        decision_client=DecisionClient(
            client=MockGenAIClient(
                overrides={"B01__B_title_purity": {"type": "noul", "noul": 0.91, "confidence": 0.93}}
            )
        ),
        include_multimodal=True,
    )
    assert rep_title.passed is False
    assert rep_title.gate_verdict["rendered_legibility_passed"] is False
    assert rep_title.gate_verdict["core_defects_passed"] is True

    signposted_path = FIXTURES_DIR / "positive_signposted_proof.typ"
    rdr_doc = parse_typst_file(signposted_path, mode="reader-check", subsection_id="S01")
    rdr_qs = build_questions(rdr_doc)
    tab_p = next(b for b in rdr_doc.blocks if b.kind == "P" and b.metadata.get("after_paragraph_tab"))
    rdr_overrides: dict[str, Any] = {
        f"{tab_p.block_id}__P_missing_state_gap": {"type": "noul", "noul": 0.40, "confidence": 0.90},
        f"{tab_p.block_id}__P_repeated_tool_no_contrast": {"type": "noul", "noul": 0.02, "confidence": 0.95},
    }
    rep_rdr = evaluate_document(
        rdr_doc,
        decision_client=DecisionClient(client=MockGenAIClient(overrides=rdr_overrides)),
        questions=rdr_qs,
    )
    target_rp = next(rp for rp in rep_rdr.reader_paragraphs if rp["block_id"] == tab_p.block_id)
    assert target_rp["defect_count"] == 0
    assert target_rp["score"] >= 0.75
    assert target_rp["checks"]["opening_roadmap"] == pytest.approx(0.60)
    assert target_rp["passed"] is False
    assert rep_rdr.gate_verdict["local_polish_mode"] == "strict"
    assert rep_rdr.gate_verdict["reader_paragraphs_passed"] is False
    assert rep_rdr.passed is False


def test_math_runner_gate_payload_contract_compatibility() -> None:
    """Ensure EvaluationReport JSON payload contains all keys consumed by math_runner/gate.py."""
    doc = _build_large_subsection_doc(mode="section-check", prose_count=3)
    rep = evaluate_document(
        doc,
        decision_client=DecisionClient(client=MockGenAIClient()),
        line_range=(10, 50),
    )
    payload = rep.model_dump(mode="json")
    required_gate_py_keys = {
        "passed",
        "scoped_passed",
        "tier1_math_gate_passed",
        "overall_score",
        "scoped_score",
        "defects",
        "scoped_defects",
        "subsection_scores",
        "quantitative_signals",
        "reader_paragraphs",
        "gate_verdict",
        "cache_stats",
    }
    assert required_gate_py_keys.issubset(payload.keys())
    assert "scoped" in payload["gate_verdict"]


# ---------------------------------------------------------------------------
# 4. DSPy-style Three-Way Split (`train` / `dev_val` / `sealed_test`) & Fitter
# ---------------------------------------------------------------------------


def test_three_way_benchmark_splits_immutability_disjointness_and_zero_leakage() -> None:
    assert set(BENCHMARK_SPLITS.keys()) == {"train", "dev_val", "sealed_test"}

    with pytest.raises(TypeError):
        BENCHMARK_SPLITS["extra"] = ()  # type: ignore[index]
    with pytest.raises(FrozenInstanceError):
        BENCHMARK_SPLITS["train"][0].expected_pass = False  # type: ignore[misc]

    train_t = BENCHMARK_SPLITS["train"]
    dev_t = BENCHMARK_SPLITS["dev_val"]
    test_t = BENCHMARK_SPLITS["sealed_test"]

    assert all(t.split == "train" for t in train_t)
    assert all(t.split == "dev_val" for t in dev_t)
    assert all(t.split == "sealed_test" for t in test_t)

    # All target IDs and source files are strictly disjoint across the three splits
    id_sets = [{t.target_id for t in group} for group in (train_t, dev_t, test_t)]
    assert id_sets[0].isdisjoint(id_sets[1])
    assert id_sets[0].isdisjoint(id_sets[2])
    assert id_sets[1].isdisjoint(id_sets[2])

    path_sets = [
        {(t.source_kind, t.relative_path) for t in group}
        for group in (train_t, dev_t, test_t)
    ]
    assert path_sets[0].isdisjoint(path_sets[1])
    assert path_sets[0].isdisjoint(path_sets[2])
    assert path_sets[1].isdisjoint(path_sets[2])

    # Verify required split membership and legacy exclusions
    assert {("pde_repo", "chapter 3/3.3.typ"), ("pde_repo", "chapter 3/3.4.typ"),
            ("pde_repo", "chapter 2/2.2.typ"), ("pde_repo", "chapter 2/2.3.typ")}.issubset(path_sets[0])
    assert {("pde_repo", "chapter 3/3.5.typ"), ("pde_repo", "chapter 3/3.6.typ"),
            ("pde_repo", "Supplementary/Schwartz_kernel_theorem.typ"),
            ("candidate_sources", "chapter 4/4.1.typ")}.issubset(path_sets[1])
    assert {("pde_repo", "chapter 2/2.4.typ"), ("pde_repo", "chapter 2/2.5.typ"),
            ("pde_repo", "chapter 1/1.15.typ"), ("pde_repo", "chapter 1/1.16.typ")}.issubset(path_sets[2])
    assert "chapter 2/2.6.typ" in LEGACY_EXCLUDED
    assert "chapter 1/1.11.typ" in LEGACY_EXCLUDED

    assert_zero_held_out_leakage()


def test_fit_conjunctive_thresholds_rejects_dev_val_and_sealed_test_leakage() -> None:
    doc_clean = _build_large_subsection_doc(mode="section-check", prose_count=2)
    qs = tuple(build_questions(doc_clean))
    ans = DecisionClient(client=MockGenAIClient()).evaluate(doc_clean, list(qs))

    for bad_split, bad_id in (
        ("dev_val", "dev_val_ch3_3_5_S01"),
        ("sealed_test", "sealed_ch2_2_4_S01"),
    ):
        with pytest.raises(SplitLeakageError):
            fit_conjunctive_thresholds(
                [
                    SplitExample(
                        target_id=bad_id,
                        split=bad_split,  # type: ignore[arg-type]
                        expected_pass=True,
                        doc=doc_clean,
                        questions=qs,
                        answers=ans,
                    )
                ]
            )

    for leaked_path in ("candidate-sources/chapter 4/4.1.typ", "chapter 2/2.4.typ", "chapter 1/1.16.typ"):
        disguised = SplitExample(
            target_id="sneaky_example",
            split="train",
            expected_pass=False,
            doc=doc_clean.model_copy(update={"target_path": leaked_path}),
            questions=qs,
            answers=ans,
        )
        with pytest.raises(SplitLeakageError):
            fit_conjunctive_thresholds([disguised])


def test_empty_sealed_split_reports_no_measurement(monkeypatch) -> None:
    modes = ("document-check",)
    assert not get_split_targets("sealed_test", modes=modes)
    with pytest.raises(ValueError, match="empty"):
        evaluate_split([])

    doc = _build_large_subsection_doc(mode="document-check", prose_count=3)
    questions = tuple(build_questions(doc))
    answers = DecisionClient(client=MockGenAIClient()).evaluate(doc, list(questions))
    train = SplitExample("train_positive", "train", True, doc, questions, answers)

    def collect(split, **kwargs):
        assert kwargs["modes"] == modes
        return [train] if split == "train" else []

    monkeypatch.setattr("benchmark.runner.collect_split_examples", collect)
    summary = run_split_calibration(modes=modes, eval_splits=("sealed_test",))
    sealed = summary["sealed_test"]
    assert sealed["split"] == "sealed_test"
    assert sealed["total_examples"] == 0 and sealed["per_example"] == []
    for metric in ("gold_pass_rate", "gold_fpr", "negative_fail_rate",
                   "balanced_accuracy", "precision", "recall", "f1"):
        assert sealed[metric] is None


def test_fit_respects_local_block_concentration() -> None:
    doc = _build_large_subsection_doc(prose_count=3)
    questions = tuple(build_questions(doc))
    config = ScoringConfig()

    def example(key, p, second=None, span=None):
        data = {"P01__P_fuzzy_metaphor_verb": {"type": "noul", "noul": p, "confidence": 0.9}}
        if second is not None:
            data["P01__P_lexical_drift"] = {"type": "noul", "noul": second, "confidence": 0.9}
        answers = DecisionClient(client=MockGenAIClient(overrides=data)).evaluate(doc, list(questions))
        return SplitExample(key, "train", key == "good", doc, questions, answers, span)

    for span, passed in ((None, False), ((48, 53), False), ((56, 61), True)):
        item = example("good", 0.70, 0.70, span)
        report = score_document(doc, questions, item.answers, config=config, line_range=span)
        assert (report.passed if span is None else report.scoped_passed) is passed
        assert _fast_core_outcome(report, item, config) is passed
        failures = evaluate_split([item]).per_example[0]["failing_predicates"]
        assert failures == ([] if passed else ["local_block_concentration_passed"])

    train = [example("good", 0.84, 0.65), example("bad1", 0.80), example("bad2", 0.90)]
    fitted = fit_conjunctive_thresholds(train)
    assert evaluate_split(train, fitted).balanced_accuracy >= evaluate_split(train).balanced_accuracy


def test_fit_conjunctive_thresholds_class_balanced_and_three_way_dry_run() -> None:
    # 1. Synthetic threshold adaptation test: Tier A noisy positive at 0.79 vs negative at 0.86
    doc_pos = _build_large_subsection_doc(mode="section-check", prose_count=3)
    qs = tuple(build_questions(doc_pos))
    ans_pos = DecisionClient(
        client=MockGenAIClient(
            overrides={"P01__P_fuzzy_metaphor_verb": {"type": "noul", "noul": 0.79, "confidence": 0.79}}
        )
    ).evaluate(doc_pos, list(qs))
    ans_neg = DecisionClient(
        client=MockGenAIClient(
            overrides={"P01__P_fuzzy_metaphor_verb": {"type": "noul", "noul": 0.86, "confidence": 0.86}}
        )
    ).evaluate(doc_pos, list(qs))

    # Even with 10x more positives than negatives, class-balanced objective MUST still catch the negative!
    train_exs = [
        SplitExample(
            target_id=f"train_noisy_pos_{i}",
            split="train",
            expected_pass=True,
            doc=doc_pos,
            questions=qs,
            answers=ans_pos,
        )
        for i in range(10)
    ] + [
        SplitExample(
            target_id="train_clear_neg",
            split="train",
            expected_pass=False,
            doc=doc_pos,
            questions=qs,
            answers=ans_neg,
        )
    ]
    fitted = fit_conjunctive_thresholds(train_exs)
    assert 0.80 <= max(fitted.core_gate_defect_threshold, fitted.core_gate_confidence_threshold) <= 0.85
    m_synth = evaluate_split(train_exs, fitted)
    assert m_synth.gold_fpr == 0.0
    assert m_synth.negative_fail_rate == 1.0
    assert m_synth.balanced_accuracy == 1.0


def test_real_corpus_three_way_dry_run() -> None:
    targets = [target for group in BENCHMARK_SPLITS.values() for target in group]
    for kind, root in (("pde_repo", DEFAULT_PDE_CORPUS_ROOT),
                       ("candidate_sources", DEFAULT_CANDIDATE_SOURCES_ROOT)):
        if not any((root / t.relative_path).is_file() for t in targets if t.source_kind == kind):
            pytest.skip(f"Three-way calibration needs external {kind} documents in {root}")
    cal = run_split_calibration(
        modes=("section-check", "reader-check"),
        live=False,
    )
    assert cal["train"]["gold_fpr"] == 0.0
    assert cal["train"]["negative_fail_rate"] == 1.0
    assert cal["dev_val"]["gold_fpr"] == 0.0
    assert cal["dev_val"]["negative_fail_rate"] == 1.0
    assert cal["sealed_test"]["negative_fail_rate"] == 1.0
    # 1.15 S00 is legitimately quantitatively compressed (6 theorems, 2 short proofs)
    assert cal["sealed_test"]["gold_pass_rate"] >= 0.90

    sec_dev_targets = get_split_targets("dev_val", modes=("section-check",))
    assert len(sec_dev_targets) == 17
    sec_sealed_targets = get_split_targets("sealed_test", modes=("section-check",))
    assert len(sec_sealed_targets) == 19  # 15 unseen gold subsections + 4 perturbations
    sealed_exs = collect_split_examples("sealed_test", modes=("section-check",), live=False)
    assert len(sealed_exs) == 19
