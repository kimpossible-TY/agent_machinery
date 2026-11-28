"""Unit tests for Tier-1 gating consistency, anti-dilution calibration, soft router weighting,
multimodal [S]+[V] legibility, B_title_purity, DefectItem.subsection_id, and zero 4.1.typ leakage.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import math_agent_linter.catalog as catalog_mod
from math_agent_linter.catalog import (
    QUESTION_TEMPLATES,
    TEMPLATES_BY_ID,
    build_questions,
)
from math_agent_linter.engine import (
    DecisionClient,
    MockGenAIClient,
    ScoringConfig,
    evaluate_document,
    score_document,
)
from math_agent_linter.engine.scorer import (
    ANTI_DILUTION_DEFECT_TEMPLATES,
    _is_quantitatively_compressed,
)
from math_agent_linter.models import (
    BlockSpan,
    DecisionAnswer,
    ParsedDocument,
    QuantitativeSignals,
    ResolvedReference,
)


def _sample_doc(mode: str = "section-check") -> ParsedDocument:
    blocks = [
        BlockSpan(
            block_id="S02",
            kind="S",
            subsection_id="S02",
            line_start=97,
            line_end=130,
            text="=== Derivatives and increments\n...",
        ),
        BlockSpan(
            block_id="B05",
            kind="B",
            subsection_id="S02",
            line_start=99,
            line_end=110,
            text="#proposition[...]\n#proof[...]",
        ),
        BlockSpan(
            block_id="E10",
            kind="E",
            subsection_id="S02",
            line_start=101,
            line_end=104,
            text="$ u = v $",
        ),
        BlockSpan(
            block_id="P10",
            kind="P",
            subsection_id="S02",
            line_start=106,
            line_end=109,
            text="Short proof prose.",
        ),
    ]
    refs = [
        ResolvedReference(
            block_id="R11",
            subsection_id="S02",
            line_start=113,
            line_end=113,
            ref_syntax="@some-identity",
            target_key="some-identity",
            target_excerpt="Let f be square-integrable...",
            context_text="Apply @some-identity.",
        )
    ]
    return ParsedDocument(
        target_path="sample.typ",
        mode=mode,  # type: ignore[arg-type]
        tagged_text="[S02]\n[B05]\n[E10]\n[P10]\n[R11]",
        blocks=blocks,
        references=refs,
        quantitative_signals=QuantitativeSignals(
            subsection_metrics={
                "S02": {
                    "prose_lines": 20.0,
                    "theorem_block_count": 1.0,
                    "proof_count": 1.0,
                    "prose_per_theorem": 20.0,
                    "lines_per_proof": 25.0,
                    "exposition_density": 32.5,
                }
            }
        ),
    )


def test_tier1_never_emits_critical_when_tier1_gate_passes() -> None:
    """Borderline Tier-1 answer (p=0.7047, conf=0.7047 < 0.78) must never emit [critical]."""
    doc = _sample_doc("section-check")
    overrides: dict[str, Any] = {
        "R11__R_supports_claim": {
            "type": "noul",
            "noul": 1.0 - 0.7047,
            "confidence": 0.7047,
        }
    }
    report = evaluate_document(
        doc, decision_client=DecisionClient(client=MockGenAIClient(overrides=overrides))
    )
    assert report.tier1_math_gate_passed is True
    assert all(d.severity != "critical" for d in report.defects)
    r11_defects = [d for d in report.defects if d.block_id == "R11" and d.template_id == "R_supports_claim"]
    assert len(r11_defects) == 1
    assert r11_defects[0].severity == "minor"
    assert not r11_defects[0].prescription.startswith("[Tier-1 Math Gate]")
    assert r11_defects[0].subsection_id == "S02"
    assert any(
        f["key"] == "R11__R_supports_claim" and "borderline Tier-1" in f["reason"]
        for f in report.low_confidence_review_flags
    )


def test_tier1_genuine_veto_emits_critical_and_fails_gate() -> None:
    """High-confidence Tier-1 failure (p=0.88, conf=0.88) trips veto and emits [critical]."""
    doc = _sample_doc("section-check")
    overrides: dict[str, Any] = {
        "R11__R_supports_claim": {
            "type": "noul",
            "noul": 0.12,
            "confidence": 0.88,
        }
    }
    report = evaluate_document(
        doc, decision_client=DecisionClient(client=MockGenAIClient(overrides=overrides))
    )
    assert report.tier1_math_gate_passed is False
    assert report.passed is False
    assert report.overall_score <= 0.50
    assert report.defects[0].severity == "critical"
    assert report.defects[0].prescription.startswith("[Tier-1 Math Gate]")
    assert report.defects[0].subsection_id == "S02"


def test_quantitatively_compressed_single_and_multi_proof_detection_and_inversion_fix() -> None:
    """Single-proof compressed subsection (prf=1, thm=4, ppt=6.25, lpp=7) triggers & upgrades low-conf defect."""
    assert _is_quantitatively_compressed(
        {
            "theorem_block_count": 4.0,
            "proof_count": 1.0,
            "prose_per_theorem": 6.25,
            "lines_per_proof": 7.0,
            "exposition_density": 12.75,
        }
    ) is True
    # Chapter 3 3.3.typ S01 profile (ppt=7.167 >= 7.0) must NOT trigger!
    assert _is_quantitatively_compressed(
        {
            "theorem_block_count": 6.0,
            "proof_count": 2.0,
            "prose_per_theorem": 7.167,
            "lines_per_proof": 3.0,
            "exposition_density": 8.667,
        }
    ) is False

    doc = _sample_doc("section-check").model_copy(
        update={
            "quantitative_signals": QuantitativeSignals(
                subsection_metrics={
                    "S02": {
                        "prose_lines": 8.0,
                        "theorem_block_count": 2.0,
                        "proof_count": 2.0,
                        "prose_per_theorem": 4.0,
                        "lines_per_proof": 6.0,
                        "exposition_density": 7.0,
                    }
                },
                tail_collapse_warning=False,
            )
        }
    )
    # Simulate a low-confidence model S_exposition_density defect that previously suppressed the 0.95 quant defect
    overrides: dict[str, Any] = {
        "S02__S_exposition_density": {
            "type": "score",
            "score": 0.95,
            "confidence": 0.45,
        }
    }
    report = evaluate_document(
        doc,
        decision_client=DecisionClient(client=MockGenAIClient(overrides=overrides)),
        line_range=(99, 110),
    )
    assert report.passed is False
    assert report.overall_score < 0.75
    assert report.scoped_passed is False
    assert report.scoped_score is not None and report.scoped_score < 0.75

    s_defs = [d for d in report.defects if d.template_id == "S_exposition_density"]
    assert len(s_defs) == 1
    assert s_defs[0].confidence == 0.95
    assert s_defs[0].defect_probability >= 0.65
    assert s_defs[0].subsection_id == "S02"

    scoped_s_defs = [d for d in report.scoped_defects if d.template_id == "S_exposition_density"]
    assert len(scoped_s_defs) == 1
    assert scoped_s_defs[0].confidence == 0.95


def test_soft_router_weighting_scales_conditional_questions_smoothly() -> None:
    """Continuous router probabilities weight E_purpose_stated_before instead of brittle argmax."""
    assert "E_purpose_stated_before" in ANTI_DILUTION_DEFECT_TEMPLATES
    assert "B_logical_granularity" in ANTI_DILUTION_DEFECT_TEMPLATES

    doc = _sample_doc("section-check")
    qs = build_questions(doc, include_multimodal=False)

    # Router assigns 0.48 to operator_transfer + 0.04 to nontrivial_derivation = 0.52 total active weight,
    # even though argmax might barely favor simple_definition (0.48 vs 0.48)!
    overrides_split: dict[str, Any] = {
        "E10__E_role": {
            "type": "choice",
            "choice": "simple_definition",
            "probabilities": {
                "nontrivial_derivation": 0.08,
                "operator_transfer": 0.44,
                "simple_definition": 0.48,
            },
            "confidence": 0.48,
        },
        "E10__E_purpose_stated_before": {
            "type": "noul",
            "noul": 0.10,
            "confidence": 0.90,
        },
    }
    rep_split = evaluate_document(
        doc,
        decision_client=DecisionClient(client=MockGenAIClient(overrides=overrides_split)),
        questions=qs,
    )
    # Because router_w = 0.08 + 0.44 = 0.52 >= 0.35 and defect_prob = 0.90, E_purpose_stated_before IS emitted!
    assert any(d.template_id == "E_purpose_stated_before" for d in rep_split.defects)

    # Fallback when probabilities dict is empty: uses choice membership cleanly
    ans_map = {
        q.key: DecisionAnswer(key=q.key, qtype=q.qtype, noul=0.95 if q.direction == "requirement" else 0.05, score=1.9, choice="central_concept", confidence=0.95)
        for q in qs
    }
    ans_map["E10__E_role"] = DecisionAnswer(
        key="E10__E_role", qtype="choice", choice="simple_definition", probabilities={}, confidence=0.95
    )
    ans_map["E10__E_purpose_stated_before"] = DecisionAnswer(
        key="E10__E_purpose_stated_before", qtype="noul", noul=0.05, confidence=0.95
    )
    rep_empty_probs = score_document(doc, qs, ans_map, config=ScoringConfig())
    assert not any(d.template_id == "E_purpose_stated_before" for d in rep_empty_probs.defects)


def test_multimodal_legibility_on_subsection_and_b_title_purity_in_document_check() -> None:
    """document-check includes B_title_purity and evaluates V_rendered_legibility on [S] even with 0 [V] blocks."""
    doc_sec = _sample_doc("section-check")
    q_sec = build_questions(doc_sec, include_multimodal=False)
    assert not any(q.template_id == "V_rendered_legibility" for q in q_sec)
    assert not any(q.template_id == "B_title_purity" for q in q_sec)

    doc_mm = _sample_doc("document-check")
    q_mm = build_questions(doc_mm, include_multimodal=True)
    keys = {q.key for q in q_mm}
    assert "S02__V_rendered_legibility" in keys
    assert "B05__B_title_purity" in keys

    # Verify dirty title & subsection legibility failure fail document-check with major defects
    overrides: dict[str, Any] = {
        "B05__B_title_purity": {"type": "noul", "noul": 0.92, "confidence": 0.92},
        "S02__V_rendered_legibility": {"type": "score", "score": 0.2, "confidence": 0.90},
    }
    rep = evaluate_document(
        doc_mm,
        decision_client=DecisionClient(client=MockGenAIClient(overrides=overrides)),
        include_multimodal=True,
        questions=q_mm,
    )
    by_key = {(d.block_id, d.template_id): d for d in rep.defects}
    assert ("B05", "B_title_purity") in by_key
    assert by_key[("B05", "B_title_purity")].severity == "major"
    assert ("S02", "V_rendered_legibility") in by_key
    assert by_key[("S02", "V_rendered_legibility")].severity == "major"


def test_zero_4_1_verbatim_data_leakage_in_catalog_and_benchmark_runner() -> None:
    """Ensure catalog.py and test/benchmark/runner.py contain zero verbatim 4.1.typ leakage."""
    repo_dir = Path(__file__).resolve().parent.parent
    catalog_src = Path(catalog_mod.__file__).read_text(encoding="utf-8")
    runner_src = (repo_dir / "test" / "benchmark" / "runner.py").read_text(encoding="utf-8")

    forbidden_substrings = [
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
        "polynomial growth",
        "2xi_(1)",
        "in PDE regularity arguments",
    ]
    for leak in forbidden_substrings:
        assert leak not in catalog_src, f"4.1.typ leakage {leak!r} found in catalog.py"
        assert leak not in runner_src, f"4.1.typ leakage {leak!r} found in test/benchmark/runner.py"

    assert len(QUESTION_TEMPLATES) == 37
    assert "B_title_purity" in TEMPLATES_BY_ID
    assert "P_missing_justification" in TEMPLATES_BY_ID
    assert "P_footnote_spam" in TEMPLATES_BY_ID
    assert "P_transition_motivation" in TEMPLATES_BY_ID
    assert "P_justification_balance" not in TEMPLATES_BY_ID
