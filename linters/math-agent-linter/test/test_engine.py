"""Comprehensive unit tests for math_agent_linter models, catalog, engine, renderer, and CLI."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
from pathlib import Path
from typing import Any

import pytest

from math_agent_linter.catalog import (
    DEFAULT_BATCH_SIZE,
    QUESTION_KEY_PATTERN,
    QUESTION_TEMPLATES,
    READER_CHECK_TEMPLATE_IDS,
    TEMPLATES_BY_ID,
    TIER1_TEMPLATE_IDS,
    build_questions,
    build_reader_questions,
    chunk_questions,
    make_question_key,
    to_api_questions,
)
from math_agent_linter.cli import main as cli_main
from math_agent_linter.engine import (
    CORE_MAJOR_TEMPLATES,
    DEFAULT_DECISION_MODEL,
    DecisionClient,
    MockGenAIClient,
    RenderError,
    RenderedArtifact,
    ScoringConfig,
    aggregate_subsection_scores,
    build_decision_input,
    evaluate_document,
    extract_section_heading,
    fork_typst_sources,
    render_section_excerpt,
    render_typst_document,
    score_document,
)
from math_agent_linter.models import (
    BlockSpan,
    DecisionAnswer,
    EvaluationReport,
    ParsedDocument,
    QuantitativeSignals,
    QuestionSpec,
    ResolvedReference,
)


def _make_rich_doc(mode: str = "document-check") -> ParsedDocument:
    blocks = [
        BlockSpan(
            block_id="S01",
            kind="S",
            subsection_id="S01",
            line_start=1,
            line_end=40,
            text="=== Reflection and Periodization\n...",
        ),
        BlockSpan(
            block_id="B01",
            kind="B",
            subsection_id="S01",
            line_start=5,
            line_end=18,
            text="#proposition[Reflection identity] #proof[...]",
        ),
        BlockSpan(
            block_id="E01",
            kind="E",
            subsection_id="S01",
            line_start=10,
            line_end=15,
            text="$ u(x,t) = integral G(x-y, t) g(y) d y $",
        ),
        BlockSpan(
            block_id="P01",
            kind="P",
            subsection_id="S01",
            line_start=20,
            line_end=26,
            text="We translate each copy to the fundamental period.",
        ),
        BlockSpan(
            block_id="V01",
            kind="V",
            subsection_id="S01",
            line_start=28,
            line_end=38,
            text="#figure(cetz.canvas(...), caption: [Odd reflection across x = 0])",
        ),
    ]
    refs = [
        ResolvedReference(
            block_id="R01",
            subsection_id="S01",
            line_start=22,
            line_end=22,
            ref_syntax='(s.ref)("heat-kernel")',
            target_key="heat-kernel",
            target_excerpt="G(x, t) = (4 pi t)^(-n/2) exp(-|x|^2 / (4 t))",
            context_text="Using the whole-space heat kernel (s.ref)('heat-kernel'), we obtain...",
        )
    ]
    tagged_text = (
        "[S01]\n"
        "[B01]\n#proposition[Reflection identity]\n"
        "[E01]\n$ u(x,t) = integral G(x-y, t) g(y) d y $\n"
        "[P01]\nWe translate each copy to the fundamental period.\n"
        "[R01]\nUsing the whole-space heat kernel (s.ref)('heat-kernel')...\n"
        "[V01]\n#figure(cetz.canvas(...), caption: [Odd reflection across x = 0])\n"
    )
    return ParsedDocument(
        target_path="chapter 3/3.6.typ",
        mode=mode,  # type: ignore[arg-type]
        tagged_text=tagged_text,
        blocks=blocks,
        references=refs,
        glossary_summary="G(x,t): whole-space heat kernel on R^n x (0, inf).",
        quantitative_signals=QuantitativeSignals(
            subsection_metrics={"S01": {"prose_lines": 20.0, "theorem_block_count": 1.0}},
            subsection_density_ratio_tail_vs_head=0.95,
            tail_collapse_warning=False,
        ),
    )


# ---------------------------------------------------------------------------
# 1. Catalog completeness, key constraints, positive phrasing & SDK schema
# ---------------------------------------------------------------------------


def test_catalog_contains_all_spec_templates():
    expected_ids = {
        # Group 1 (S) - 6 templates
        "S_role",
        "S_baseline_bottleneck",
        "S_fake_dilemma",
        "S_interpretation",
        "S_exposition_density",
        "S_missing_visual_aid",
        # Group 2 (B) - 8 templates
        "B_hypotheses_complete",
        "B_type_index_error",
        "B_unverified_candidate",
        "B_logical_granularity",
        "B_trivial_algebra_bloat",
        "B_unstructured_multi_check",
        "B_proof_arc_coherence",
        "B_definition_rationale",
        "B_title_purity",
        # Group 3 (E) - 4 templates
        "E_role",
        "E_purpose_stated_before",
        "E_spatial_deixis_prose",
        "E_equation_echo",
        # Group 4 (P) - 13 templates
        "P_verbal_algebra",
        "P_lexical_drift",
        "P_fuzzy_metaphor_verb",
        "P_unlinked_mention",
        "P_missing_state_gap",
        "P_repeated_tool_no_contrast",
        "P_voice_clarity",
        "P_missing_justification",
        "P_footnote_spam",
        "P_transition_motivation",
        "P_register_shorthand",
        "P_missing_paragraph_break",
        "P_spurious_paragraph_break",
        # Group 5 (R) - 2 templates
        "R_supports_claim",
        "R_local_reconnection",
        # Group 6 (V) - 3 templates
        "V_nontrivial_value",
        "V_unambiguous_mapping",
        "V_rendered_legibility",
    }
    actual_ids = {tpl.template_id for tpl in QUESTION_TEMPLATES}
    assert actual_ids == expected_ids
    assert len(QUESTION_TEMPLATES) == 37

    routers = {tpl.template_id for tpl in QUESTION_TEMPLATES if tpl.direction == "router"}
    assert routers == {"S_role", "E_role"}

    tier1 = {tpl.template_id for tpl in QUESTION_TEMPLATES if tpl.is_tier1}
    assert tier1 == TIER1_TEMPLATE_IDS == {
        "B_hypotheses_complete",
        "B_type_index_error",
        "B_unverified_candidate",
        "R_supports_claim",
    }

    multimodal = {tpl.template_id for tpl in QUESTION_TEMPLATES if tpl.multimodal_only}
    assert multimodal == {"V_rendered_legibility"}


def test_build_questions_multimodal_toggle_and_constraints():
    doc = _make_rich_doc("section-check")
    q_text = build_questions(doc, include_multimodal=False)
    q_multi = build_questions(doc, include_multimodal=True)
    q_doc_multi = build_questions(_make_rich_doc("document-check"), include_multimodal=True)

    assert len(q_text) == 29
    assert len(q_multi) == 31
    assert len(q_doc_multi) == 32
    assert "V_rendered_legibility" not in {q.template_id for q in q_text}
    assert "V_rendered_legibility" in {q.template_id for q in q_multi}
    assert {"S01__V_rendered_legibility", "V01__V_rendered_legibility"}.issubset(
        {q.key for q in q_multi}
    )
    assert "B_title_purity" in {q.template_id for q in q_doc_multi}
    assert "S_missing_visual_aid" in {q.template_id for q in q_text}
    assert "B_title_purity" not in {q.template_id for q in q_text}
    assert "B_unstructured_multi_check" in {q.template_id for q in q_text}
    assert "P_unlinked_mention" in {q.template_id for q in q_text}
    assert "P_missing_state_gap" in {q.template_id for q in q_text}
    assert "P_repeated_tool_no_contrast" in {q.template_id for q in q_text}

    # Check every question obeys Decisions API constraints
    negative_patterns = re.compile(
        r"\b(does not|is not|are not|isn't|doesn't|aren't|fail to|fails to|never|lack|lacks|without)\b",
        re.IGNORECASE,
    )
    for q in q_multi:
        assert QUESTION_KEY_PATTERN.fullmatch(q.key), f"Bad key: {q.key}"
        assert len(q.key) <= 64
        assert f"[{q.block_id}]" in q.instructions, f"Missing block tag in {q.key}"
        assert "{block_id}" not in q.instructions, f"Unformatted placeholder in {q.key}"

        if q.qtype == "noul":
            assert isinstance(q.criteria, dict)
            assert set(q.criteria.keys()) == {"true_description", "false_description"}
            for desc in q.criteria.values():
                assert "{block_id}" not in desc, f"Unformatted placeholder in criteria of {q.key}"
            assert not negative_patterns.search(q.instructions), (
                f"Negative phrasing found in noul instruction {q.key}: {q.instructions}"
            )
        elif q.qtype == "choice":
            assert isinstance(q.criteria, dict) and len(q.criteria) >= 2
            assert list(q.criteria.keys()) == sorted(q.criteria.keys())
            for desc in q.criteria.values():
                assert "{block_id}" not in desc, f"Unformatted placeholder in criteria of {q.key}"
        elif q.qtype == "score":
            assert isinstance(q.criteria, list) and len(q.criteria) == 3
            for desc in q.criteria:
                assert "{block_id}" not in desc, f"Unformatted placeholder in criteria of {q.key}"

        if q.direction != "router":
            assert q.prescription.strip(), f"Missing prescription for {q.template_id}"


def test_question_key_sanitization_and_length_cap():
    long_id = "S" + "0" * 60
    key = make_question_key(long_id, "E_purpose_stated_before")
    assert len(key) <= 64
    assert QUESTION_KEY_PATTERN.fullmatch(key)

    weird_key = make_question_key("E 01/a:b", "E_role")
    assert QUESTION_KEY_PATTERN.fullmatch(weird_key)


def test_generated_payload_validates_against_google_genai_sdk_schema():
    from google.genai._gaos.types.decisions import CreateDecisionRequest

    doc = _make_rich_doc("document-check")
    questions = build_questions(doc, include_multimodal=True)
    client = DecisionClient()
    media = [
        {
            "type": "image",
            "data": "iVBORw0KGgo=",
            "mime_type": "image/png",
            "resolution": "high",
        },
        {
            "type": "document",
            "data": "JVBERi0xLjQ=",
            "mime_type": "application/pdf",
            "resolution": "high",
        },
    ]
    payloads = client.build_request_payloads(doc, questions, media_blocks=media)
    assert len(payloads) == 1
    req = CreateDecisionRequest.model_validate(payloads[0])
    assert req.model == DEFAULT_DECISION_MODEL
    assert len(req.questions) == 32


# ---------------------------------------------------------------------------
# 2. Batch chunking (> 950 questions)
# ---------------------------------------------------------------------------


def test_chunk_questions_splits_large_batches_and_keeps_blocks_together():
    questions: list[QuestionSpec] = []
    # 300 prose blocks * 5 templates = 1500 questions (> 950)
    for i in range(1, 301):
        bid = f"P{i:03d}"
        for tid in (
            "P_verbal_algebra",
            "P_lexical_drift",
            "P_fuzzy_metaphor_verb",
            "P_voice_clarity",
            "P_missing_justification",
        ):
            questions.append(TEMPLATES_BY_ID[tid].instantiate(bid))

    batches = chunk_questions(questions, max_per_request=DEFAULT_BATCH_SIZE)
    assert len(batches) == math.ceil(1500 / DEFAULT_BATCH_SIZE)
    assert all(1 <= len(b) <= DEFAULT_BATCH_SIZE for b in batches)
    assert sum(len(b) for b in batches) == 1500

    # No block_id split across batches
    batch_block_sets = [{q.block_id for q in b} for b in batches]
    for i in range(len(batch_block_sets)):
        for j in range(i + 1, len(batch_block_sets)):
            assert batch_block_sets[i].isdisjoint(batch_block_sets[j])

    # Every batch serializes cleanly under API 1000-question ceiling
    for b in batches:
        api_qs = to_api_questions(b)
        assert len(api_qs) == len(b) <= 1000


def test_chunk_questions_rejects_invalid_limit():
    with pytest.raises(ValueError):
        chunk_questions([], max_per_request=0)
    with pytest.raises(ValueError):
        chunk_questions([], max_per_request=1001)


# ---------------------------------------------------------------------------
# 3. Router gating (S_role and E_role)
# ---------------------------------------------------------------------------


def test_router_gating_deactivates_inapplicable_checks():
    doc = _make_rich_doc("section-check")
    questions = build_questions(doc, include_multimodal=False)

    # Set S01 to routine_support and E01 to simple_definition, while giving
    # terrible scores to the conditional questions (which MUST be ignored!).
    overrides: dict[str, Any] = {
        "S01__S_role": {
            "type": "choice",
            "choice": "routine_support",
            "probabilities": {
                "central_concept": 0.02,
                "major_result": 0.03,
                "routine_support": 0.95,
            },
            "confidence": 0.95,
        },
        "S01__S_baseline_bottleneck": {"type": "noul", "noul": 0.01, "confidence": 0.95},
        "S01__S_interpretation": {"type": "noul", "noul": 0.01, "confidence": 0.95},
        "E01__E_role": {
            "type": "choice",
            "choice": "simple_definition",
            "probabilities": {
                "nontrivial_derivation": 0.05,
                "simple_definition": 0.95,
            },
            "confidence": 0.95,
        },
        "E01__E_purpose_stated_before": {"type": "noul", "noul": 0.01, "confidence": 0.95},
    }
    mock = MockGenAIClient(overrides=overrides)
    report = evaluate_document(doc, decision_client=DecisionClient(client=mock))

    defect_tids = {d.template_id for d in report.defects}
    assert "S_baseline_bottleneck" not in defect_tids
    assert "S_interpretation" not in defect_tids
    assert "E_purpose_stated_before" not in defect_tids
    assert report.passed is True
    assert report.overall_score > 0.90


def test_router_gating_major_result_activates_interpretation_only():
    doc = _make_rich_doc("section-check")
    overrides: dict[str, Any] = {
        "S01__S_role": {
            "type": "choice",
            "choice": "major_result",
            "probabilities": {
                "central_concept": 0.05,
                "major_result": 0.90,
                "routine_support": 0.05,
            },
            "confidence": 0.90,
        },
        "S01__S_baseline_bottleneck": {"type": "noul", "noul": 0.02, "confidence": 0.95},
        "S01__S_interpretation": {"type": "noul", "noul": 0.05, "confidence": 0.95},
    }
    mock = MockGenAIClient(overrides=overrides)
    report = evaluate_document(doc, decision_client=DecisionClient(client=mock))
    defect_tids = {d.template_id for d in report.defects}
    assert "S_baseline_bottleneck" not in defect_tids
    assert "S_interpretation" in defect_tids


# ---------------------------------------------------------------------------
# 4. Priority-1 Math Gate Veto (caps overall_score <= 0.50 & passed = False)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "override"),
    [
        ("B01__B_hypotheses_complete", {"type": "noul", "noul": 0.10, "confidence": 0.95}),
        ("B01__B_type_index_error", {"type": "noul", "noul": 0.90, "confidence": 0.95}),
        ("B01__B_unverified_candidate", {"type": "noul", "noul": 0.88, "confidence": 0.95}),
        ("R01__R_supports_claim", {"type": "noul", "noul": 0.12, "confidence": 0.95}),
    ],
)
def test_tier1_veto_caps_score_and_fails_gate(key: str, override: dict[str, Any]):
    doc = _make_rich_doc("section-check")
    mock = MockGenAIClient(overrides={key: override})
    report = evaluate_document(doc, decision_client=DecisionClient(client=mock))

    assert report.tier1_math_gate_passed is False
    assert report.passed is False
    assert report.overall_score <= 0.50
    assert report.defects[0].severity == "critical"
    assert f"{report.defects[0].block_id}__{report.defects[0].template_id}" == key


def test_tier1_veto_skips_borderline_low_confidence_and_unresolved_ref():
    doc = _make_rich_doc("section-check")
    # Borderline low-confidence Tier-1 answer should flag review, NOT hard veto
    mock_borderline = MockGenAIClient(
        overrides={
            "R01__R_supports_claim": {"type": "noul", "noul": 0.45, "confidence": 0.55},
        }
    )
    rep_borderline = evaluate_document(
        doc, decision_client=DecisionClient(client=mock_borderline)
    )
    assert rep_borderline.tier1_math_gate_passed is True
    assert any(
        f["key"] == "R01__R_supports_claim"
        for f in rep_borderline.low_confidence_review_flags
    )

    # Empty/unresolved target_excerpt on R_supports_claim should NOT veto
    doc_unresolved = doc.model_copy(
        update={
            "references": [
                doc.references[0].model_copy(update={"target_excerpt": ""})
            ]
        }
    )
    mock_unresolved = MockGenAIClient(
        overrides={
            "R01__R_supports_claim": {"type": "noul", "noul": 0.05, "confidence": 0.95},
        }
    )
    rep_unresolved = evaluate_document(
        doc_unresolved, decision_client=DecisionClient(client=mock_unresolved)
    )
    assert rep_unresolved.tier1_math_gate_passed is True
    assert rep_unresolved.passed is True
    assert any(
        "unresolved" in str(f.get("reason", ""))
        for f in rep_unresolved.low_confidence_review_flags
    )


def test_quantitative_compression_signal_lowers_score_and_emits_density_defect():
    doc = _make_rich_doc("document-check").model_copy(
        update={
            "quantitative_signals": QuantitativeSignals(
                subsection_metrics={
                    "S01": {
                        "theorem_block_count": 3.0,
                        "proof_count": 3.0,
                        "prose_per_theorem": 4.5,
                        "lines_per_proof": 7.0,
                        "exposition_density": 8.0,
                    }
                },
                subsection_density_ratio_tail_vs_head=0.50,
                tail_collapse_warning=True,
            )
        }
    )
    mock = MockGenAIClient()
    report = evaluate_document(doc, decision_client=DecisionClient(client=mock))
    assert any(d.template_id == "S_exposition_density" for d in report.defects)
    assert report.subsection_scores["S01"] < 0.80
    assert report.passed is False
    assert report.gate_verdict["architecture"] == "conjunctive_v1"
    assert report.gate_verdict["quantitative_density_passed"] is False


# ---------------------------------------------------------------------------
# 5. Anti-Tail-Collapse Aggregation (0.5 * mean + 0.3 * p20 + 0.2 * min)
# ---------------------------------------------------------------------------


def test_anti_tail_collapse_formula_exact():
    # Scores with strong head and collapsed tail: arithmetic mean = 0.81 > 0.75,
    # but anti-tail-collapse formula drops below pass threshold!
    scores = [0.98, 0.96, 0.95, 0.35]
    # sorted: [0.35, 0.95, 0.96, 0.98]
    # mean = 0.81
    # p20: pos = 0.2 * 3 = 0.6 -> 0.35 + 0.6 * (0.95 - 0.35) = 0.35 + 0.36 = 0.71
    # min = 0.35
    # agg = 0.5*0.81 + 0.3*0.71 + 0.2*0.35 = 0.405 + 0.213 + 0.070 = 0.688
    expected = 0.5 * 0.81 + 0.3 * 0.71 + 0.2 * 0.35
    actual = aggregate_subsection_scores(scores)
    assert math.isclose(actual, expected, rel_tol=1e-9)
    assert actual < 0.75


def test_multi_subsection_tail_collapse_fails_document_check():
    blocks = [
        BlockSpan(block_id="S01", kind="S", subsection_id="S01", line_start=1, line_end=30, text="=== Intro"),
        BlockSpan(block_id="S02", kind="S", subsection_id="S02", line_start=31, line_end=60, text="=== Main"),
        BlockSpan(block_id="S03", kind="S", subsection_id="S03", line_start=61, line_end=90, text="=== Proof"),
        BlockSpan(block_id="S04", kind="S", subsection_id="S04", line_start=91, line_end=105, text="=== Summary"),
    ]
    doc = ParsedDocument(
        target_path="chapter 4/4.1.typ",
        mode="document-check",
        tagged_text="[S01]\n[S02]\n[S03]\n[S04]",
        blocks=blocks,
        quantitative_signals=QuantitativeSignals(
            subsection_density_ratio_tail_vs_head=0.38,
            tail_collapse_warning=True,
        ),
    )
    overrides = {
        "S04__S_exposition_density": {"type": "score", "score": 0.1, "confidence": 0.95},
        "S04__S_missing_visual_aid": {"type": "noul", "noul": 0.95, "confidence": 0.95},
        "S04__S_baseline_bottleneck": {"type": "noul", "noul": 0.05, "confidence": 0.95},
        "S04__S_interpretation": {"type": "noul", "noul": 0.05, "confidence": 0.95},
        "S04__S_fake_dilemma": {"type": "noul", "noul": 0.80, "confidence": 0.95},
    }
    mock = MockGenAIClient(overrides=overrides)
    report = evaluate_document(doc, decision_client=DecisionClient(client=mock))

    assert report.tier1_math_gate_passed is True
    assert report.subsection_scores["S01"] > 0.90
    assert report.subsection_scores["S04"] < 0.15
    assert report.overall_score < 0.75
    assert report.passed is False


# ---------------------------------------------------------------------------
# 6. Low-Confidence Flagging & Defect Sorting
# ---------------------------------------------------------------------------


def test_low_confidence_flags_and_penalty_softening():
    doc = _make_rich_doc("section-check")
    questions = [TEMPLATES_BY_ID["P_verbal_algebra"].instantiate("P01")]

    high_conf = {
        "P01__P_verbal_algebra": DecisionAnswer(
            key="P01__P_verbal_algebra", qtype="noul", noul=0.90, confidence=0.90
        )
    }
    low_conf = {
        "P01__P_verbal_algebra": DecisionAnswer(
            key="P01__P_verbal_algebra", qtype="noul", noul=0.90, confidence=0.40
        )
    }
    rep_high = score_document(doc, questions, high_conf)
    rep_low = score_document(doc, questions, low_conf)

    assert rep_high.low_confidence_review_flags == []
    assert len(rep_low.low_confidence_review_flags) == 1
    assert rep_low.low_confidence_review_flags[0]["key"] == "P01__P_verbal_algebra"
    assert rep_low.low_confidence_review_flags[0]["confidence"] == 0.40
    # Softened penalty yields higher numeric score than full-confidence failure
    assert rep_low.overall_score > rep_high.overall_score


def test_defect_sorting_and_balance_prescriptions():
    doc = _make_rich_doc("section-check")
    doc_with_fn = doc.model_copy(
        update={
            "blocks": [
                (
                    b.model_copy(
                        update={
                            "text": b.text + " #footnote[Elementary arithmetic note.]"
                        }
                    )
                    if b.block_id == "P01"
                    else b
                )
                for b in doc.blocks
            ]
        }
    )
    overrides = {
        "P01__P_footnote_spam": {"type": "noul", "noul": 0.90, "confidence": 0.92},
        "E01__E_spatial_deixis_prose": {"type": "noul", "noul": 0.96, "confidence": 0.95},
        "B01__B_trivial_algebra_bloat": {"type": "noul", "noul": 0.60, "confidence": 0.95},
        "B01__B_type_index_error": {"type": "noul", "noul": 0.70, "confidence": 0.95},
    }
    mock = MockGenAIClient(overrides=overrides)
    report = evaluate_document(doc_with_fn, decision_client=DecisionClient(client=mock))

    severities = [d.severity for d in report.defects]
    # critical comes before major, major before minor
    rank = {"critical": 0, "major": 1, "minor": 2}
    assert [rank[s] for s in severities] == sorted(rank[s] for s in severities)
    assert report.defects[0].template_id == "B_type_index_error"

    fn_defect = next(d for d in report.defects if d.template_id == "P_footnote_spam")
    assert fn_defect.severity == "minor"
    assert "footnote" in fn_defect.prescription.lower()


# ---------------------------------------------------------------------------
# 7. Multimodal Input Payload & Renderer
# ---------------------------------------------------------------------------


def test_multimodal_payload_shape_images_and_pdf():
    doc = _make_rich_doc("document-check")
    artifact = RenderedArtifact(
        page_images_base64=["QUJD", "REVG"],
        pdf_base64="JVBERg==",
    )
    img_blocks = artifact.to_multimodal_blocks(prefer="images", resolution="high")
    assert img_blocks == [
        {"type": "image", "data": "QUJD", "mime_type": "image/png", "resolution": "high"},
        {"type": "image", "data": "REVG", "mime_type": "image/png", "resolution": "high"},
    ]

    pdf_blocks = artifact.to_multimodal_blocks(prefer="pdf", resolution="high")
    assert pdf_blocks == [
        {"type": "document", "data": "JVBERg==", "mime_type": "application/pdf", "resolution": "high"}
    ]

    mock = MockGenAIClient()
    client = DecisionClient(client=mock)
    questions = build_questions(doc, include_multimodal=True)
    client.evaluate(doc, questions, media_blocks=img_blocks)

    assert len(mock.decisions.calls) == 1
    sent_input = mock.decisions.calls[0]["input"]
    assert isinstance(sent_input, list)
    assert sent_input[0]["type"] == "text"
    assert "[Target_R01]" in sent_input[0]["text"]
    assert "ESTABLISHED GLOSSARY" in sent_input[0]["text"]
    assert sent_input[1]["type"] == "image"
    assert sent_input[1]["resolution"] == "high"
    assert sent_input[2]["type"] == "image"


def test_build_decision_input_deduplicates_embedded_glossary_and_formats_criteria():
    glossary = "G(x,t): whole-space heat kernel on R^n x (0, inf)."
    doc = _make_rich_doc("section-check")
    doc_with_embedded = doc.model_copy(
        update={
            "glossary_summary": glossary,
            "tagged_text": f"[Glossary]\n{glossary}\n\n{doc.tagged_text}",
        }
    )
    text_input = build_decision_input(doc_with_embedded)
    assert isinstance(text_input, str)
    assert text_input.count(glossary) == 1
    assert "=== ESTABLISHED GLOSSARY & SYMBOLS ===" not in text_input

    r_spec = TEMPLATES_BY_ID["R_supports_claim"].instantiate("R07")
    assert isinstance(r_spec.criteria, dict)
    assert "[Target_R07]" in r_spec.criteria["true_description"]
    assert "[Target_R07]" in r_spec.criteria["false_description"]
    assert "{block_id}" not in r_spec.criteria["true_description"]


def test_load_dotenv_does_not_overwrite_existing_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from math_agent_linter.engine.decision_client import load_dotenv

    env_file = tmp_path / ".env"
    env_file.write_text(
        "# comment line\n"
        "MAL_TEST_UNSET=\"quoted_value\"\n"
        "export MAL_TEST_EXPORT='single_quoted'\n"
        "MAL_TEST_EXISTING=from_file\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("MAL_TEST_UNSET", raising=False)
    monkeypatch.delenv("MAL_TEST_EXPORT", raising=False)
    monkeypatch.setenv("MAL_TEST_EXISTING", "from_env")

    loaded = load_dotenv(env_file)
    assert loaded == ["MAL_TEST_UNSET", "MAL_TEST_EXPORT"]
    assert os.environ["MAL_TEST_UNSET"] == "quoted_value"
    assert os.environ["MAL_TEST_EXPORT"] == "single_quoted"
    assert os.environ["MAL_TEST_EXISTING"] == "from_env"


@pytest.mark.skipif(
    shutil.which("typst") is None or shutil.which("pdftoppm") is None,
    reason="typst and pdftoppm required for live renderer smoke test",
)
def test_renderer_compiles_typst_to_pdf_and_pngs(tmp_path: Path):
    typ_file = tmp_path / "sample.typ"
    typ_file.write_text("= Sample Math Note\n\n$ E = m c^2 $\n", encoding="utf-8")

    with render_typst_document(typ_file, dpi=150, include_pdf_base64=True) as art:
        assert art.pdf_path is not None and art.pdf_path.is_file()
        assert len(art.page_image_paths) == 1
        assert art.page_image_paths[0].is_file()
        assert art.pdf_base64 is not None and len(art.pdf_base64) > 20
        assert len(art.page_images_base64) == 1
        blocks = art.to_multimodal_blocks(prefer="images", resolution="high")
        assert blocks[0]["type"] == "image"
        assert blocks[0]["mime_type"] == "image/png"
        assert blocks[0]["resolution"] == "high"
        temp_pdf = art.pdf_path

    # Context manager cleans up temp directory cleanly without rm
    assert not temp_pdf.exists()


# ---------------------------------------------------------------------------
# 8. CLI dry-run tests (section-check and document-check)
# ---------------------------------------------------------------------------


def test_cli_section_check_and_document_check_dry_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    dummy_typ = tmp_path / "demo.typ"
    dummy_typ.write_text("=== Demo\nWe prove $1 + 1 = 2$.\n", encoding="utf-8")

    def _fake_parse(target_path: Path, *, mode: str, subsection_id=None, repo_root=None):
        return _make_rich_doc(mode=mode)

    monkeypatch.setattr("math_agent_linter.cli._parse_document", _fake_parse)

    # 1. section-check --dry-run --json
    code = cli_main(
        [
            "section-check",
            str(dummy_typ),
            "--subsection",
            "S01",
            "--glossary",
            "G: heat kernel",
            "--dry-run",
            "--json",
        ]
    )
    assert code == 0
    sec_out = json.loads(capsys.readouterr().out)
    assert sec_out["mode"] == "section-check"
    assert sec_out["dry_run"] is True
    assert sec_out["question_count"] == 29
    assert sec_out["batch_count"] == 1
    assert "S01__S_missing_visual_aid" in sec_out["batches"][0]["questions"]
    assert "B01__B_title_purity" not in sec_out["batches"][0]["questions"]
    assert "B01__B_unstructured_multi_check" in sec_out["batches"][0]["questions"]
    assert "P01__P_unlinked_mention" in sec_out["batches"][0]["questions"]
    assert "P01__P_missing_state_gap" in sec_out["batches"][0]["questions"]
    assert "P01__P_repeated_tool_no_contrast" in sec_out["batches"][0]["questions"]
    assert "V01__V_rendered_legibility" not in sec_out["batches"][0]["questions"]

    # 2. document-check --dry-run --json
    code2 = cli_main(["document-check", str(dummy_typ), "--dry-run", "--json"])
    assert code2 == 0
    doc_out = json.loads(capsys.readouterr().out)
    assert doc_out["mode"] == "document-check"
    assert doc_out["dry_run"] is True
    assert doc_out["question_count"] == 32
    assert "B01__B_title_purity" in doc_out["batches"][0]["questions"]
    assert "S01__V_rendered_legibility" in doc_out["batches"][0]["questions"]
    assert "V01__V_rendered_legibility" in doc_out["batches"][0]["questions"]

    # 3. Human-readable output
    code3 = cli_main(["section-check", str(dummy_typ), "--dry-run"])
    assert code3 == 0
    human_out = capsys.readouterr().out
    assert "math-agent-linter [section-check]" in human_out
    assert "PASS" in human_out


# ---------------------------------------------------------------------------
# 9. P_unlinked_mention, B_unstructured_multi_check, and Fork-Compile-Slice Excerpt Pipeline
# ---------------------------------------------------------------------------


def test_new_defect_templates_scoring_and_severity():
    assert "B_title_purity" not in CORE_MAJOR_TEMPLATES
    assert "B_unstructured_multi_check" in CORE_MAJOR_TEMPLATES
    assert "P_unlinked_mention" in CORE_MAJOR_TEMPLATES
    assert "P_missing_state_gap" in CORE_MAJOR_TEMPLATES

    doc = _make_rich_doc("section-check")
    overrides = {
        "B01__B_unstructured_multi_check": {"type": "noul", "noul": 0.89, "confidence": 0.91},
        "P01__P_unlinked_mention": {"type": "noul", "noul": 0.88, "confidence": 0.91},
        "P01__P_missing_state_gap": {"type": "noul", "noul": 0.87, "confidence": 0.90},
    }
    mock = MockGenAIClient(overrides=overrides)
    report = evaluate_document(doc, decision_client=DecisionClient(client=mock))

    by_tid = {d.template_id: d for d in report.defects}
    assert "B_unstructured_multi_check" in by_tid
    assert "P_unlinked_mention" in by_tid
    assert "P_missing_state_gap" in by_tid
    assert by_tid["B_unstructured_multi_check"].severity == "major"
    assert by_tid["P_unlinked_mention"].severity == "major"
    assert by_tid["P_missing_state_gap"].severity == "major"
    assert "@label" in by_tid["P_unlinked_mention"].prescription
    assert "displayed equations" in by_tid["B_unstructured_multi_check"].prescription.lower()
    assert "state-gap" in by_tid["P_missing_state_gap"].prescription.lower()


@pytest.mark.parametrize(("mode", "extra", "lines"), [
    ("section-check", ["--subsection", "S01"], "900:900"),
    ("reader-check", ["--subsection", "S01"], "900:900"),
    ("document-check", [], "900:900"),
    ("lexicon-check", [], "900:900"),
    ("section-check", ["--subsection", "S01"], "5:5"),
    ("section-check", [], "2:2"),
])
def test_cli_rejects_disjoint_ranges_before_dispatch(tmp_path, monkeypatch, capsys, mode, extra, lines):
    from math_agent_linter import cli
    source = tmp_path / "case.typ"
    source.write_text('=== A\n#lemma[First.]\n#proof[Reason.]\n=== B\nOther paragraph.\n')
    mock = MockGenAIClient(overrides={
        "B01__B_hypotheses_complete": {"type": "noul", "noul": 0.01, "confidence": 0.99}
    })
    monkeypatch.setattr(cli, "DecisionClient", lambda **kw: DecisionClient(client=mock, no_cache=True))
    monkeypatch.setattr(cli, "render_typst_document",
                        lambda *a, **kw: RenderedArtifact(page_images_base64=["YQ=="]))
    assert cli.main([mode, str(source), *extra, "--lines", lines, "--json"]) == 2
    assert "--lines" in capsys.readouterr().err
    assert not mock.decisions.calls


def test_disjoint_programmatic_checks_do_not_call_the_model_or_report_a_perfect_score():
    doc = _make_rich_doc("section-check")
    mock = MockGenAIClient()
    with pytest.raises(ValueError, match="outside"):
        evaluate_document(doc, decision_client=DecisionClient(client=mock), line_range=(900, 900))
    assert not mock.decisions.calls
    with pytest.raises(ValueError, match="outside"):
        score_document(doc, [], {}, line_range=(900, 900))


def test_scoped_line_range_gates_independently_of_untouched_blocks(tmp_path: Path, monkeypatch, capsys):
    """Scoped `--lines START:END` passes/fails based only on overlapping blocks, ignoring distant defects."""
    doc = ParsedDocument(
        target_path="sample.typ",
        mode="section-check",
        tagged_text="[S01] === Demo\n[P01] Bad old para.\n[P02] Clean edited para.",
        blocks=[
            BlockSpan(block_id="S01", kind="S", subsection_id="S01", line_start=1, line_end=100, text="..."),
            BlockSpan(block_id="P01", kind="P", subsection_id="S01", line_start=10, line_end=20, text="Bad old para."),
            BlockSpan(block_id="P02", kind="P", subsection_id="S01", line_start=80, line_end=95, text="Clean edited para."),
        ],
        references=[],
        glossary_summary="",
        quantitative_signals=QuantitativeSignals(),
    )
    overrides = {
        # Severe defects strictly in untouched P01 (L10-20)
        "P01__P_verbal_algebra": {"type": "noul", "noul": 0.96, "confidence": 0.96},
        "P01__P_lexical_drift": {"type": "noul", "noul": 0.95, "confidence": 0.95},
        "P01__P_register_shorthand": {"type": "noul", "noul": 0.92, "confidence": 0.95},
        "P01__P_missing_state_gap": {"type": "noul", "noul": 0.94, "confidence": 0.94},
        "P01__P_unlinked_mention": {"type": "noul", "noul": 0.93, "confidence": 0.93},
        "S01__S_exposition_density": {"type": "score", "score": 0.2, "probabilities": {"0": 0.8, "1": 0.2, "2": 0.0}, "confidence": 0.9},
    }
    mock = MockGenAIClient(overrides=overrides)
    rep_clean = evaluate_document(doc, decision_client=DecisionClient(client=mock), line_range=(80, 95))
    assert rep_clean.passed is False  # Full S01 fails due to P01/S01
    assert rep_clean.scoped_line_range == (80, 95)
    assert rep_clean.scoped_passed is True  # Edited span L80-95 is spotless
    assert rep_clean.scoped_score is not None and rep_clean.scoped_score >= 0.90
    assert rep_clean.scoped_defects == []

    rep_dirty = evaluate_document(doc, decision_client=DecisionClient(client=mock), line_range=(10, 20))
    assert rep_dirty.scoped_passed is False
    assert rep_dirty.scoped_score is not None and rep_dirty.scoped_score < 0.50
    assert {d.block_id for d in rep_dirty.scoped_defects} == {"P01"}

    # CLI `--lines` flag parsing + JSON output
    dummy_typ = tmp_path / "scoped.typ"
    dummy_typ.write_text("=== Demo\nBody.\n", encoding="utf-8")
    monkeypatch.setattr("math_agent_linter.cli._parse_document", lambda *a, **kw: doc)
    code = cli_main(["section-check", str(dummy_typ), "--subsection", "S01", "--lines", "80:95", "--dry-run", "--json"])
    assert code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["scoped_line_range"] == [80, 95]
    assert out["scoped_passed"] is True
    assert out["scoped_defects"] == []

    # Invalid --lines exits with code 2
    bad_code = cli_main(["section-check", str(dummy_typ), "--lines", "95:80", "--dry-run"])
    assert bad_code == 2


def test_fork_typst_sources_filters_non_assets_and_swaps_target(tmp_path: Path):
    repo = tmp_path / "book_repo"
    (repo / "chapter 4").mkdir(parents=True)
    (repo / "fonts").mkdir(parents=True)
    (repo / ".git").mkdir(parents=True)
    (repo / "build").mkdir(parents=True)
    (repo / "video").mkdir(parents=True)
    (repo / "output").mkdir(parents=True)

    (repo / "main.typ").write_text('#include "chapter 4/4.1.typ"\n', encoding="utf-8")
    (repo / "references.bib").write_text("@book{taylor, title={PDE}}\n", encoding="utf-8")
    (repo / "chapter 4" / "4.1.typ").write_text("== Original\nOld body.\n", encoding="utf-8")
    (repo / "fonts" / "dummy.ttf").write_bytes(b"TTF")
    (repo / "diagram.svg").write_text("<svg/>", encoding="utf-8")
    # Files that MUST be skipped:
    (repo / "main.pdf").write_bytes(b"%PDF-1.4")
    (repo / ".git" / "config.typ").write_text("ignored", encoding="utf-8")
    (repo / "build" / "cached.typ").write_text("ignored", encoding="utf-8")
    (repo / "video" / "clip.mp4").write_bytes(b"MP4")
    (repo / "output" / "out.pdf").write_bytes(b"%PDF")

    replacement = tmp_path / "draft_4_1.typ"
    replacement.write_text("== Replacement Section\nSwapped body.\n", encoding="utf-8")

    fork_dir = tmp_path / "fork"
    fork_root, mounted = fork_typst_sources(
        repo,
        fork_dir,
        target_path=replacement,
        replace_relpath="chapter 4/4.1.typ",
    )
    assert mounted == (fork_root / "chapter 4" / "4.1.typ").resolve()
    assert (fork_root / "main.typ").is_file()
    assert (fork_root / "references.bib").is_file()
    assert (fork_root / "fonts" / "dummy.ttf").is_file()
    assert (fork_root / "diagram.svg").is_file()
    assert "Swapped body." in (fork_root / "chapter 4" / "4.1.typ").read_text(encoding="utf-8")
    # Original repo untouched
    assert "Old body." in (repo / "chapter 4" / "4.1.typ").read_text(encoding="utf-8")
    # Skipped files and dirs absent
    assert not (fork_root / "main.pdf").exists()
    assert not (fork_root / ".git").exists()
    assert not (fork_root / "build").exists()
    assert not (fork_root / "video").exists()
    assert not (fork_root / "output").exists()

    # Path traversal rejected
    with pytest.raises(RenderError):
        fork_typst_sources(
            repo,
            tmp_path / "fork_bad",
            target_path=replacement,
            replace_relpath="../escape.typ",
        )


def test_extract_section_heading_prefers_h2_and_falls_back_to_h1(tmp_path: Path):
    f_h2 = tmp_path / "sec.typ"
    f_h2.write_text(
        '= Ignored Top\n== Sobolev spaces on Euclidean space <sec-sob>\nBody\n',
        encoding="utf-8",
    )
    assert extract_section_heading(f_h2) == (2, "Sobolev spaces on Euclidean space")

    f_h1 = tmp_path / "ch.typ"
    f_h1.write_text("= Chapter One\nBody\n", encoding="utf-8")
    assert extract_section_heading(f_h1) == (1, "Chapter One")


def _make_mini_book_repo(base_dir: Path) -> tuple[Path, Path]:
    """Create a minimal multi-section Typst book repo + external replacement draft."""
    repo = base_dir / "mini_book"
    (repo / "chapters").mkdir(parents=True)
    (repo / "build").mkdir(parents=True)
    (repo / "build" / "stale.pdf").write_bytes(b"%PDF-stale")

    (repo / "main.typ").write_text(
        '#let theme = sys.inputs.at("theme", default: "light")\n'
        '#set page(fill: if theme == "dark" { rgb("#111111") } else { white })\n'
        '#set text(fill: if theme == "dark" { white } else { black })\n'
        '#set heading(numbering: "1.1 :")\n'
        "= Sample Book\n"
        '#include "chapters/sec1.typ"\n'
        "#pagebreak()\n"
        '#include "chapters/sec2.typ"\n'
        "#pagebreak()\n"
        '#include "chapters/sec3.typ"\n',
        encoding="utf-8",
    )
    (repo / "chapters" / "sec1.typ").write_text(
        "== First Section\n\nAlpha marker page one.\n",
        encoding="utf-8",
    )
    (repo / "chapters" / "sec2.typ").write_text(
        "== Second Section\n\nOriginal second section text.\n",
        encoding="utf-8",
    )
    (repo / "chapters" / "sec3.typ").write_text(
        "== Third Section\n\nGamma marker page three.\n",
        encoding="utf-8",
    )

    replacement = base_dir / "draft_sec2.typ"
    replacement.write_text(
        "== Second Section\n\n"
        "Swapped draft page A.\n\n"
        "#pagebreak()\n\n"
        "Swapped draft page B.\n",
        encoding="utf-8",
    )
    return repo, replacement


@pytest.mark.skipif(
    any(shutil.which(b) is None for b in ("typst", "pdftotext", "qpdf", "pdftoppm")),
    reason="typst, pdftotext, qpdf, and pdftoppm required for excerpt integration test",
)
def test_render_section_excerpt_fork_compile_slice_and_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    import subprocess

    repo, replacement = _make_mini_book_repo(tmp_path)
    out_pdf = tmp_path / "out" / "sec2_excerpt.pdf"

    # 1. Direct API test with theme="both"
    with render_section_excerpt(
        replacement,
        repo,
        replace_relpath="chapters/sec2.typ",
        output_pdf=out_pdf,
        theme="both",
        dpi=100,
    ) as art:
        assert art.pdf_path == out_pdf.resolve()
        assert art.dark_pdf_path == out_pdf.with_name("sec2_excerpt_dark.pdf").resolve()
        assert art.pdf_path.is_file()
        assert art.dark_pdf_path.is_file()
        assert art.page_range == (2, 3)
        assert art.total_book_pages == 4
        assert art.section_heading == "Second Section"
        assert len(art.page_image_paths) == 2
        assert len(art.page_images_base64) == 2
        temp_img = art.page_image_paths[0]

    # Temp PNGs cleaned up, requested output PDFs preserved, original repo untouched
    assert not temp_img.exists()
    assert out_pdf.is_file()
    assert out_pdf.with_name("sec2_excerpt_dark.pdf").is_file()
    assert "Original second section text." in (repo / "chapters" / "sec2.typ").read_text(
        encoding="utf-8"
    )

    # Verify sliced PDF contains ONLY the swapped sec2 pages (not sec1 or sec3)
    extracted = subprocess.run(
        ["pdftotext", str(out_pdf), "-"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "Swapped draft page A." in extracted
    assert "Swapped draft page B." in extracted
    assert "Alpha marker page one." not in extracted
    assert "Gamma marker page three." not in extracted

    # 2. CLI `render-excerpt --json --theme both`
    cli_out_pdf = tmp_path / "cli_out" / "sec2.pdf"
    rc = cli_main(
        [
            "render-excerpt",
            str(replacement),
            "--repo-root",
            str(repo),
            "--replace-in-repo",
            "chapters/sec2.typ",
            "--output-pdf",
            str(cli_out_pdf),
            "--theme",
            "both",
            "--json",
        ]
    )
    assert rc == 0
    cli_json = json.loads(capsys.readouterr().out)
    assert cli_json["page_start"] == 2
    assert cli_json["page_end"] == 3
    assert cli_json["page_count"] == 2
    assert cli_json["total_book_pages"] == 4
    assert cli_json["section_heading"] == "Second Section"
    assert Path(cli_json["output_pdf"]).is_file()
    assert Path(cli_json["output_dark_pdf"]).is_file()

    # 3. CLI `document-check` with `--replace-in-repo` + `--output-pdf` (mocked Gemini)
    doc_out_pdf = tmp_path / "doc_out" / "sec2_checked.pdf"
    mock_genai = MockGenAIClient()

    monkeypatch.setattr(
        "math_agent_linter.cli.DecisionClient",
        lambda *a, **kw: DecisionClient(client=mock_genai),
    )
    monkeypatch.setattr(
        "math_agent_linter.cli._parse_document",
        lambda target_path, *, mode, subsection_id=None, repo_root=None: _make_rich_doc(
            mode=mode
        ),
    )
    rc2 = cli_main(
        [
            "document-check",
            str(replacement),
            "--repo-root",
            str(repo),
            "--replace-in-repo",
            "chapters/sec2.typ",
            "--output-pdf",
            str(doc_out_pdf),
            "--theme",
            "light",
            "--json",
        ]
    )
    assert rc2 == 0
    doc_rep = json.loads(capsys.readouterr().out)
    assert doc_rep["passed"] is True
    assert doc_out_pdf.is_file()
    # Verify multimodal image blocks from the 2-page excerpt were actually sent!
    assert len(mock_genai.decisions.calls) == 1
    sent_input = mock_genai.decisions.calls[0]["input"]
    assert isinstance(sent_input, list)
    img_blocks = [b for b in sent_input if b.get("type") == "image"]
    assert len(img_blocks) == 2


@pytest.mark.skipif(
    any(shutil.which(b) is None for b in ("typst", "pdftotext", "qpdf", "pdftoppm")),
    reason="typst, pdftotext, qpdf, and pdftoppm required for excerpt integration test",
)
def test_document_check_snapshot_uses_logical_target_and_separate_render_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    import subprocess

    repo, replacement = _make_mini_book_repo(tmp_path)
    (repo / "chapters" / "sec1.typ").write_text(
        "== First Section <label-in-first>\n\nAlpha marker page one.\n", encoding="utf-8"
    )
    snapshot = tmp_path / "private" / "selected.typ"
    snapshot.parent.mkdir()
    snapshot.write_text(
        "== Second Section\n\nSwapped draft page A @label-in-first.\n\n"
        "#pagebreak()\n\nSwapped draft page B.\n",
        encoding="utf-8",
    )
    mock = MockGenAIClient()
    monkeypatch.setattr(
        "math_agent_linter.cli.DecisionClient",
        lambda *a, **kw: DecisionClient(client=mock, no_cache=True),
    )

    # Infer the book root and candidate placement from --logical-target.
    out = tmp_path / "out" / "inferred.pdf"
    rc = cli_main([
        "document-check", str(snapshot),
        "--logical-target", str(repo / "chapters" / "sec2.typ"),
        "--output-pdf", str(out), "--output-dark-pdf", str(tmp_path / "out" / "inferred_dark.pdf"),
        "--theme", "both", "--compile-mode", "book", "--no-cache", "--json",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is True
    assert payload["api_called"] is True and payload["cache_stats"]["hits"] == 0
    extracted = subprocess.run(["pdftotext", str(out), "-"], capture_output=True, text=True,
                               check=True).stdout
    assert "Swapped draft page A" in extracted
    assert "Alpha marker page one." not in extracted
    assert any("First Section" in str(part.get("text", ""))
               for part in mock.decisions.calls[-1]["input"] if isinstance(part, dict))

    # Keep the layout root separate from the semantic project root.
    layout = tmp_path / "layout"
    layout.mkdir()
    (layout / "other.typ").write_text(
        '#set math.equation(numbering: "(1)")\n$ x = 1 $ <label-in-first>\n',
        encoding="utf-8",
    )
    (layout / "main.typ").write_text(
        '#let dark = sys.inputs.at("theme", default: "light") == "dark"\n'
        '#set page(fill: if dark { rgb("#111111") } else { white })\n'
        '#set text(fill: if dark { white } else { black })\n'
        '#include "other.typ"\n#include "chapter.typ"\n',
        encoding="utf-8",
    )
    out_layout = tmp_path / "out" / "layout.pdf"
    mock.decisions.calls.clear()
    rc2 = cli_main([
        "document-check", str(snapshot),
        "--repo-root", str(repo), "--render-root", str(layout),
        "--logical-target", str(repo / "chapters" / "sec2.typ"),
        "--replace-in-repo", "chapter.typ",
        "--output-pdf", str(out_layout),
        "--output-dark-pdf", str(tmp_path / "out" / "layout_dark.pdf"),
        "--theme", "both", "--compile-mode", "book", "--no-cache", "--json",
    ])
    assert rc2 == 0
    capsys.readouterr()
    assert out_layout.is_file()
    sent = "\n".join(str(part.get("text", ""))
                     for part in mock.decisions.calls[-1]["input"] if isinstance(part, dict))
    assert "First Section" in sent and "Layout Section" not in sent


    # With no override, the semantic relative path locates the same candidate
    # in a separate layout tree, even if the snapshot is outside both roots.
    (layout / "chapters").mkdir()
    main = layout / "main.typ"
    main.write_text(main.read_text().replace('"chapter.typ"', '"chapters/sec2.typ"'))
    args = [
        "document-check", str(snapshot),
        "--repo-root", str(repo), "--render-root", str(layout),
        "--logical-target", str(repo / "chapters" / "sec2.typ"),
        "--output-pdf", str(out_layout),
        "--output-dark-pdf", str(tmp_path / "out" / "layout_dark.pdf"),
        "--theme", "both", "--compile-mode", "book", "--no-cache", "--json",
    ]
    assert cli_main(args) == 0
    capsys.readouterr()
    extracted = subprocess.run(["pdftotext", str(out_layout), "-"], capture_output=True,
                               text=True, check=True).stdout
    assert "Swapped draft page A" in extracted

    # An identical heading in dark mode is insufficient. The dark compile
    # must have actually read the candidate before a model can see the PDF.
    main.write_text(main.read_text().replace(
        '#include "chapters/sec2.typ"',
        '#if dark [== Second Section\n\nUnrelated layout text.] '
        'else { include "chapters/sec2.typ" }',
    ))
    mock.decisions.calls.clear()
    assert cli_main([*args, "--verify-input"]) == 2
    failure = capsys.readouterr()
    assert "did not include the target" in failure.out + failure.err
    assert not mock.decisions.calls


@pytest.mark.skipif(
    any(shutil.which(b) is None for b in ("typst", "pdftotext", "qpdf", "pdftoppm")),
    reason="native Typst and PDF tools required for document integration tests",
)
@pytest.mark.parametrize("semantic_root", [True, False])
def test_verified_document_covers_entire_mounted_file(
    tmp_path, monkeypatch, capsys, semantic_root,
):
    import subprocess

    repo, replacement = _make_mini_book_repo(tmp_path)
    replacement.write_text(
        "= Chapter lead-in\n\nLead-in witness.\n#pagebreak()\n"
        "== Second Section\n\nFirst heading witness.\n#pagebreak()\n"
        "== Later Heading\n\nLater equation witness $ z = 17 $.\n"
    )
    target = repo / "chapters" / "sec2.typ"
    original = target.read_bytes()
    mock = MockGenAIClient()
    monkeypatch.setattr("math_agent_linter.cli.DecisionClient",
                        lambda *a, **kw: DecisionClient(client=mock, no_cache=True))
    light, dark = tmp_path / "light.pdf", tmp_path / "dark.pdf"
    semantic_args = ["--repo-root", str(repo)] if semantic_root else []
    assert cli_main([
        "document-check", str(replacement), "--render-root", str(repo), *semantic_args,
        "--replace-in-repo", "chapters/sec2.typ", "--output-pdf", str(light),
        "--output-dark-pdf", str(dark), "--theme", "both", "--compile-mode", "book",
        "--verify-input", "--verify-single-include", "--no-cache", "--json",
    ]) == 0
    assert json.loads(capsys.readouterr().out)["passed"]
    assert target.read_bytes() == original
    assert mock.decisions.calls
    for pdf in (light, dark):
        extracted = subprocess.check_output(["pdftotext", str(pdf), "-"], text=True)
        for text in ("Lead-in witness.", "First heading witness.", "Later equation witness"):
            assert text in extracted
        assert "Alpha marker page one." not in extracted
        assert "Gamma marker page three." not in extracted


@pytest.mark.skipif(
    any(shutil.which(b) is None for b in ("typst", "pdftotext", "qpdf", "pdftoppm")),
    reason="native Typst and PDF tools required for document integration tests",
)
@pytest.mark.parametrize("command", ["document-check", "lexicon-check"])
def test_linter_infers_book_through_external_symlink(tmp_path, monkeypatch, capsys, command):
    import subprocess

    repo, _ = _make_mini_book_repo(tmp_path)
    (repo / "rules").mkdir()
    (repo / "rules" / "lexicon.yaml").write_text("domain_notes: [Book vocabulary]\n")
    other = tmp_path / "other"
    (other / "rules").mkdir(parents=True)
    (other / "main.typ").write_text('#include "review.typ"\n')
    (other / "rules" / "lexicon.yaml").write_text("domain_notes: [Unrelated vocabulary]\n")
    alias = other / "review.typ"
    alias.symlink_to(repo / "chapters" / "sec2.typ")
    if command == "lexicon-check":
        assert cli_main([command, str(alias), "--json"]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert Path(payload["lexicon_path"]).resolve() == (repo / "rules/lexicon.yaml").resolve()
        return
    monkeypatch.setattr("math_agent_linter.cli.DecisionClient",
                        lambda *a, **kw: DecisionClient(client=MockGenAIClient(), no_cache=True))
    pdf = tmp_path / "review.pdf"
    assert cli_main(["document-check", str(alias), "--compile-mode", "book",
                     "--output-pdf", str(pdf), "--json"]) == 0
    extracted = subprocess.check_output(["pdftotext", str(pdf), "-"], text=True)
    assert "1.2" in extracted and "Original second section text." in extracted


@pytest.mark.skipif(
    any(shutil.which(b) is None for b in ("typst", "pdftotext", "qpdf")),
    reason="native Typst and PDF tools required for a verified excerpt",
)
def test_verified_book_keeps_deferred_figures_with_the_candidate(tmp_path):
    import subprocess

    main, target = tmp_path / "main.typ", tmp_path / "chapter.typ"
    main.write_text(
        '#set page(width: 200pt, height: 140pt, margin: 16pt)\n'
        '#include "chapter.typ"\n'
        '= Following chapter\n'
        '#lorem(60)\n'
    )
    target.write_text(
        '= Target chapter\n#lorem(40)\n'
        '#figure(rect(width: 140pt, height: 65pt), caption: [Deferred witness], placement: top)\n'
    )
    with render_section_excerpt(target, tmp_path, theme="both", compile_mode="book",
                                verify_input=True, verify_single_include=True,
                                include_page_images=False) as result:
        for pdf in (result.pdf_path, result.dark_pdf_path):
            assert "Deferred witness" in subprocess.check_output(
                ["pdftotext", str(pdf), "-"], text=True,
            )


# ---------------------------------------------------------------------------
# 10. Operator-Transfer Router, Repeated-Tool Contrast, and `reader-check`
# ---------------------------------------------------------------------------


def test_e_role_operator_transfer_activates_purpose_stated_before():
    """1-line operator-transfer identities activate E_purpose_stated_before as major defects."""
    assert "E_purpose_stated_before" in CORE_MAJOR_TEMPLATES
    assert "P_repeated_tool_no_contrast" in CORE_MAJOR_TEMPLATES

    doc = _make_rich_doc("section-check")
    overrides: dict[str, Any] = {
        "E01__E_role": {
            "type": "choice",
            "choice": "operator_transfer",
            "probabilities": {
                "nontrivial_derivation": 0.08,
                "operator_transfer": 0.89,
                "simple_definition": 0.03,
            },
            "confidence": 0.93,
        },
        "E01__E_purpose_stated_before": {
            "type": "noul",
            "noul": 0.08,
            "confidence": 0.94,
        },
        "P01__P_repeated_tool_no_contrast": {
            "type": "noul",
            "noul": 0.91,
            "confidence": 0.94,
        },
    }
    mock = MockGenAIClient(overrides=overrides)
    report = evaluate_document(doc, decision_client=DecisionClient(client=mock))

    by_tid = {d.template_id: d for d in report.defects}
    assert "E_purpose_stated_before" in by_tid
    assert by_tid["E_purpose_stated_before"].severity == "major"
    assert "purpose" in by_tid["E_purpose_stated_before"].prescription.lower()
    assert "P_repeated_tool_no_contrast" in by_tid
    assert by_tid["P_repeated_tool_no_contrast"].severity == "major"
    assert "contrast" in by_tid["P_repeated_tool_no_contrast"].prescription.lower()


def test_reader_check_questions_scoring_and_anti_dilution():
    """reader-check runs ONLY the 3 Sequential Reader checks and never dilutes a single bad sub-proof."""
    from math_agent_linter.parser import parse_typst_file

    fixtures_dir = Path(__file__).resolve().parent / "reader_check_fixtures"
    compressed_path = fixtures_dir / "completeness_compressed.typ"
    signposted_path = fixtures_dir / "completeness_signposted.typ"
    assert compressed_path.is_file()
    assert signposted_path.is_file()

    # Parse compressed completeness fixture in reader-check mode
    comp_doc = parse_typst_file(compressed_path, mode="reader-check", subsection_id="S01")
    assert comp_doc.mode == "reader-check"
    p_blocks = [b for b in comp_doc.blocks if b.kind == "P"]
    e_blocks = [b for b in comp_doc.blocks if b.kind == "E"]
    # All 3 proof paragraphs inside #proof[...]: opening + inner product + completeness
    assert len(p_blocks) == 3
    assert [bool(p.metadata.get("after_paragraph_tab")) for p in p_blocks] == [
        False,
        True,
        True,
    ]
    # Completeness paragraph owns the 2 isometry transfer equations (3 E blocks total across proof)
    comp_p = p_blocks[-1]
    assert "Next, we verify completeness." in comp_p.text
    assert len(comp_p.metadata["equation_ids"]) == 2
    assert len(e_blocks) == 3
    assert set(comp_p.metadata["equation_ids"]).issubset({e.block_id for e in e_blocks})

    # Question set is strictly the 4 READER_CHECK_TEMPLATE_IDS (zero S/B/R/V bloat)
    questions = build_questions(comp_doc)
    assert questions == build_reader_questions(comp_doc)
    assert {q.template_id for q in questions} == READER_CHECK_TEMPLATE_IDS
    # 3 P blocks * 2 P-templates + 3 E blocks * 2 E-templates = 12 questions
    assert len(questions) == 12

    # Simulate compressed completeness paragraph failing all 3 checks while earlier paragraphs pass
    e1_id, e2_id = comp_p.metadata["equation_ids"]
    comp_overrides: dict[str, Any] = {
        f"{comp_p.block_id}__P_missing_state_gap": {
            "type": "noul",
            "noul": 0.92,
            "confidence": 0.94,
        },
        f"{comp_p.block_id}__P_repeated_tool_no_contrast": {
            "type": "noul",
            "noul": 0.90,
            "confidence": 0.93,
        },
        f"{e1_id}__E_role": {
            "type": "choice",
            "choice": "operator_transfer",
            "probabilities": {
                "nontrivial_derivation": 0.10,
                "operator_transfer": 0.88,
                "simple_definition": 0.02,
            },
            "confidence": 0.92,
        },
        f"{e1_id}__E_purpose_stated_before": {
            "type": "noul",
            "noul": 0.12,
            "confidence": 0.93,
        },
        f"{e2_id}__E_role": {
            "type": "choice",
            "choice": "operator_transfer",
            "probabilities": {
                "nontrivial_derivation": 0.10,
                "operator_transfer": 0.88,
                "simple_definition": 0.02,
            },
            "confidence": 0.92,
        },
        f"{e2_id}__E_purpose_stated_before": {
            "type": "noul",
            "noul": 0.10,
            "confidence": 0.94,
        },
    }
    rep_comp = evaluate_document(
        comp_doc, decision_client=DecisionClient(client=MockGenAIClient(overrides=comp_overrides))
    )
    assert rep_comp.mode == "reader-check"
    assert rep_comp.passed is False
    assert len(rep_comp.reader_paragraphs) == 3
    assert rep_comp.reader_paragraphs[0]["passed"] is True
    assert rep_comp.reader_paragraphs[1]["passed"] is True
    bad_rp = rep_comp.reader_paragraphs[2]
    assert bad_rp["block_id"] == comp_p.block_id
    assert bad_rp["passed"] is False
    assert bad_rp["defect_count"] == 4
    assert bad_rp["checks"]["opening_roadmap"] < 0.2
    assert bad_rp["checks"]["purpose_before_operation"] < 0.2
    assert bad_rp["checks"]["repeated_tool_contrast"] < 0.2

    # Signposted fixture passes cleanly with high per-check scores
    sign_doc = parse_typst_file(signposted_path, mode="reader-check", subsection_id="S01")
    rep_sign = evaluate_document(
        sign_doc, decision_client=DecisionClient(client=MockGenAIClient())
    )
    assert rep_sign.passed is True
    assert rep_sign.overall_score > 0.90
    assert all(rp["passed"] is True for rp in rep_sign.reader_paragraphs)
    assert rep_sign.defects == []


def test_cli_reader_check_dry_run_scoping_and_errors(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
):
    """CLI `reader-check` supports --subsection, --lines, --all-proof-paragraphs, --dry-run, --json."""
    fixtures_dir = Path(__file__).resolve().parent / "reader_check_fixtures"
    compressed_path = fixtures_dir / "completeness_compressed.typ"

    # 1. Scoped to completeness sub-proof via --lines --dry-run --json
    rc = cli_main(
        [
            "reader-check",
            str(compressed_path),
            "--subsection",
            "S01",
            "--lines",
            "25:42",
            "--dry-run",
            "--json",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["mode"] == "reader-check"
    assert out["dry_run"] is True
    assert out["scoped_line_range"] == [25, 42]
    assert len(out["reader_paragraphs"]) == 1
    rp = out["reader_paragraphs"][0]
    assert rp["after_paragraph_tab"] is True
    assert len(rp["equation_ids"]) == 2
    assert set(rp["checks"].keys()) == {
        "opening_roadmap",
        "purpose_before_operation",
        "repeated_tool_contrast",
    }
    # 1 P block (2 questions) + 2 E blocks (4 questions) = 6 questions
    assert out["question_count"] == 6

    # 2. --all-proof-paragraphs includes opening proof paragraph too (3 paragraphs total)
    rc_all = cli_main(
        [
            "reader-check",
            str(compressed_path),
            "--all-proof-paragraphs",
            "--dry-run",
            "--json",
        ]
    )
    assert rc_all == 0
    out_all = json.loads(capsys.readouterr().out)
    assert len(out_all["reader_paragraphs"]) == 3
    assert out_all["reader_paragraphs"][0]["after_paragraph_tab"] is False

    # 3. Human-readable report shows Proof Paragraphs breakdown
    rc_human = cli_main(
        ["reader-check", str(compressed_path), "--lines", "25:42", "--dry-run"]
    )
    assert rc_human == 0
    human = capsys.readouterr().out
    assert "math-agent-linter [reader-check]" in human
    assert "Reader paragraphs: 1 scored, 0 skipped" in human
    assert "roadmap=" in human and "purpose=" in human and "contrast=" in human

    # 4. File with no #proof[...] passes cleanly with 0 questions
    no_proof = tmp_path / "no_proof.typ"
    no_proof.write_text("== Demo\n\n=== Intro\n\nJust a short prose paragraph here.\n", encoding="utf-8")
    rc_empty = cli_main(["reader-check", str(no_proof), "--dry-run", "--json"])
    assert rc_empty == 0
    out_empty = json.loads(capsys.readouterr().out)
    assert out_empty["passed"] is True
    assert out_empty["reader_paragraphs"] == []
    assert out_empty["question_count"] == 0

    # 5. Invalid --subsection and invalid --lines return exit code 2
    assert cli_main(["reader-check", str(compressed_path), "--subsection", "S99", "--dry-run"]) == 2
    assert cli_main(["reader-check", str(compressed_path), "--lines", "40:10", "--dry-run"]) == 2
