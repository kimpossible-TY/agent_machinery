"""Unit and live tests for the 4 structural blind-spot fixes in catalog.py & scorer.py.

Covers:
1. Fix #1: Split `P_justification_balance` into `P_missing_justification` (Tier-A blocker)
   + `P_footnote_spam` (non-blocking minor warning, active only when `#footnote` is present).
2. Fix #2: Post-theorem/proof transition motivation check (`P_transition_motivation`,
   active only when `after_theorem_or_proof=True` outside `#proof` and statement blocks).
3. Fix #3: Discourse-role `reader-check` activation for non-proof prose `[P]` with
   `reader_discourse_candidate=True` gated by attached `[E]` `E_role` weight >= 0.50.
4. Fix #4: Local block defect concentration gate (`local_block_concentration_passed` and
   `concentrated_defect_blocks`) grouping `[P]` + attached `[E]` and `[B]` non-minor defects.
5. Zero held-out leakage (`assert_zero_held_out_leakage()`) and live `gemini-decision-2`
   detection on synthetic unmotivated/compressed post-proof prose vs clean motivated prose.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Any

import pytest

_TEST_DIR = str(Path(__file__).resolve().parent)
if _TEST_DIR not in sys.path:
    sys.path.insert(0, _TEST_DIR)

from benchmark.splits import assert_zero_held_out_leakage
from math_agent_linter.catalog import (
    QUESTION_KEY_PATTERN,
    QUESTION_TEMPLATES,
    READER_CHECK_TEMPLATE_IDS,
    TEMPLATES_BY_ID,
    build_questions,
    build_reader_questions,
)
from math_agent_linter.engine import (
    CORE_MAJOR_TEMPLATES,
    DecisionClient,
    MockGenAIClient,
    ScoringConfig,
    evaluate_document,
    score_document,
)
from math_agent_linter.engine.cache import DecisionCache
from math_agent_linter.engine.decision_client import load_dotenv
from math_agent_linter.engine.scorer import (
    ANTI_DILUTION_DEFECT_TEMPLATES,
    BLOCKING_CORE_TEMPLATES,
    TIER_A_SINGLE_HIT_TEMPLATES,
    TIER_B_LOCAL_POLISH_TEMPLATES,
    evaluate_local_block_concentration,
)
from math_agent_linter.models import (
    BlockSpan,
    DecisionAnswer,
    ParsedDocument,
    QuantitativeSignals,
)
from math_agent_linter.parser import parse_typst_text


# ---------------------------------------------------------------------------
# 1. Fix #1 & Fix #2 — Catalog Metadata, Schema, Positive Phrasing & Leakage
# ---------------------------------------------------------------------------


def test_new_templates_metadata_positive_phrasing_schema_and_zero_leakage() -> None:
    from google.genai._gaos.types.decisions import CreateDecisionRequest

    assert "P_justification_balance" not in TEMPLATES_BY_ID
    assert len(QUESTION_TEMPLATES) == 37

    # Fix #1: P_missing_justification (Tier-A blocker)
    pmj = TEMPLATES_BY_ID["P_missing_justification"]
    assert pmj.group == "P"
    assert pmj.qtype == "noul"
    assert pmj.direction == "defect"
    assert pmj.is_tier1 is False
    assert "P_missing_justification" in CORE_MAJOR_TEMPLATES
    assert "P_missing_justification" in ANTI_DILUTION_DEFECT_TEMPLATES
    assert "P_missing_justification" in TIER_A_SINGLE_HIT_TEMPLATES
    assert "P_missing_justification" not in TIER_B_LOCAL_POLISH_TEMPLATES
    assert "P_missing_justification" in BLOCKING_CORE_TEMPLATES

    # Fix #1: P_footnote_spam (non-blocking warning)
    pfs = TEMPLATES_BY_ID["P_footnote_spam"]
    assert pfs.group == "P"
    assert pfs.qtype == "noul"
    assert pfs.direction == "defect"
    assert pfs.is_tier1 is False
    assert "P_footnote_spam" not in CORE_MAJOR_TEMPLATES
    assert "P_footnote_spam" not in ANTI_DILUTION_DEFECT_TEMPLATES
    assert "P_footnote_spam" not in TIER_A_SINGLE_HIT_TEMPLATES
    assert "P_footnote_spam" not in TIER_B_LOCAL_POLISH_TEMPLATES
    assert "P_footnote_spam" not in BLOCKING_CORE_TEMPLATES

    # Fix #2: P_transition_motivation (Tier-B blocker)
    ptm = TEMPLATES_BY_ID["P_transition_motivation"]
    assert ptm.group == "P"
    assert ptm.qtype == "noul"
    assert ptm.direction == "defect"
    assert ptm.is_tier1 is False
    assert "P_transition_motivation" in CORE_MAJOR_TEMPLATES
    assert "P_transition_motivation" in ANTI_DILUTION_DEFECT_TEMPLATES
    assert "P_transition_motivation" in TIER_B_LOCAL_POLISH_TEMPLATES
    assert "P_transition_motivation" not in TIER_A_SINGLE_HIT_TEMPLATES
    assert "P_transition_motivation" in BLOCKING_CORE_TEMPLATES

    assert TIER_A_SINGLE_HIT_TEMPLATES.isdisjoint(TIER_B_LOCAL_POLISH_TEMPLATES)

    # Positive phrasing & SDK schema validation on all 3 templates
    negative_patterns = re.compile(
        r"\b(does not|is not|are not|isn't|doesn't|aren't|fail to|fails to|never|lack|lacks|without)\b",
        re.IGNORECASE,
    )
    bdr = TEMPLATES_BY_ID["B_definition_rationale"]
    prs = TEMPLATES_BY_ID["P_register_shorthand"]
    specs = [
        pmj.instantiate("P05"),
        pfs.instantiate("P05"),
        ptm.instantiate("P05"),
        prs.instantiate("P05"),
        bdr.instantiate("B01"),
    ]
    for q in specs:
        assert QUESTION_KEY_PATTERN.fullmatch(q.key)
        assert f"[{q.block_id}]" in q.instructions
        assert "{block_id}" not in q.instructions
        assert not negative_patterns.search(q.instructions), (
            f"Negative phrasing in {q.key}: {q.instructions}"
        )
        assert isinstance(q.criteria, dict)
        for c_txt in q.criteria.values():
            assert not negative_patterns.search(c_txt), (
                f"Negative phrasing in {q.key} criteria: {c_txt}"
            )
        assert set(q.criteria.keys()) == {"true_description", "false_description"}
        assert q.prescription.strip()

    doc = ParsedDocument(
        target_path="schema_check.typ",
        mode="section-check",
        tagged_text="[S01]\n[B01]\n[P05]\n",
        blocks=[
            BlockSpan(block_id="S01", kind="S", subsection_id="S01", line_start=1, line_end=12, text="=== Sub"),
            BlockSpan(
                block_id="B01",
                kind="B",
                subsection_id="S01",
                line_start=3,
                line_end=6,
                text="#definition(title: [Test space])[...]",
                metadata={"block_type": "definition"},
            ),
            BlockSpan(block_id="P05", kind="P", subsection_id="S01", line_start=8, line_end=11, text="Body #footnote[n]."),
        ],
    )
    payloads = DecisionClient().build_request_payloads(doc, specs)
    assert len(payloads) == 1
    req = CreateDecisionRequest.model_validate(payloads[0])
    assert set(req.questions.keys()) == {
        "P05__P_missing_justification",
        "P05__P_footnote_spam",
        "P05__P_transition_motivation",
        "P05__P_register_shorthand",
        "B01__B_definition_rationale",
    }

    assert_zero_held_out_leakage()


# ---------------------------------------------------------------------------
# 2. Fix #1 & Fix #2 — Question Gating & Tier-A / Tier-B / Warning Behavior
# ---------------------------------------------------------------------------


def test_gating_for_missing_justification_footnote_spam_and_transition_motivation() -> None:
    doc = ParsedDocument(
        target_path="gating_blindspots.typ",
        mode="section-check",
        tagged_text="[S01]\n[P01]\n[P02]\n[P03]\n[P04]\n[P05]\n[P06]\n",
        blocks=[
            BlockSpan(block_id="S01", kind="S", subsection_id="S01", line_start=1, line_end=60, text="=== Sub"),
            # P01: statement paragraph -> skips all 3
            BlockSpan(
                block_id="P01",
                kind="P",
                subsection_id="S01",
                line_start=5,
                line_end=9,
                text="Every bounded operator admits a unique continuous extension across the dense subspace.",
                metadata={"in_statement": True, "in_proof": False, "word_count": 12},
            ),
            # P02: tiny glue prose (< 10 words) -> skips P_missing_justification & P_footnote_spam
            BlockSpan(
                block_id="P02",
                kind="P",
                subsection_id="S01",
                line_start=11,
                line_end=12,
                text="We now verify the converse.",
                metadata={"in_statement": False, "in_proof": False, "word_count": 5},
            ),
            # P03: post-theorem/proof prose with sufficient words, NO footnote
            BlockSpan(
                block_id="P03",
                kind="P",
                subsection_id="S01",
                line_start=15,
                line_end=22,
                text=(
                    "The dual pairing extends the inner product continuously across both weighted "
                    "spaces, and applying Riesz representation yields an isometric identification."
                ),
                metadata={
                    "in_statement": False,
                    "in_proof": False,
                    "after_theorem_or_proof": True,
                    "word_count": 21,
                },
            ),
            # P04: normal prose WITH #footnote, NOT after theorem/proof
            BlockSpan(
                block_id="P04",
                kind="P",
                subsection_id="S01",
                line_start=25,
                line_end=30,
                text=(
                    "Here we rescale the norm directly #footnote[Since 2 + 2 = 4.] "
                    "and record the resulting constant explicitly for later use."
                ),
                metadata={
                    "in_statement": False,
                    "in_proof": False,
                    "after_theorem_or_proof": False,
                    "word_count": 19,
                },
            ),
            # P05: in_proof paragraph even if after_theorem_or_proof were set -> skips P_transition_motivation
            BlockSpan(
                block_id="P05",
                kind="P",
                subsection_id="S01",
                line_start=35,
                line_end=42,
                text=(
                    "To prove completeness we transfer the Cauchy sequence through the isometric "
                    "operator into the reference Hilbert space and recover its limit."
                ),
                metadata={
                    "in_statement": False,
                    "in_proof": True,
                    "after_theorem_or_proof": True,
                    "word_count": 22,
                },
            ),
        ],
    )
    qs = build_questions(doc, include_multimodal=False)
    by_block: dict[str, set[str]] = {}
    for q in qs:
        by_block.setdefault(q.block_id, set()).add(q.template_id)

    # P01 (in_statement) skips all 3
    assert "P_missing_justification" not in by_block.get("P01", set())
    assert "P_footnote_spam" not in by_block.get("P01", set())
    assert "P_transition_motivation" not in by_block.get("P01", set())

    # P02 (tiny 5-word prose) skips P_missing_justification & P_footnote_spam & P_transition_motivation
    assert "P_missing_justification" not in by_block.get("P02", set())
    assert "P_footnote_spam" not in by_block.get("P02", set())
    assert "P_transition_motivation" not in by_block.get("P02", set())

    # P03 (post-theorem/proof prose, no footnote) gets P_missing_justification + P_transition_motivation ONLY
    assert "P_missing_justification" in by_block["P03"]
    assert "P_transition_motivation" in by_block["P03"]
    assert "P_footnote_spam" not in by_block["P03"]

    # P04 (normal prose with #footnote) gets P_missing_justification + P_footnote_spam ONLY
    assert "P_missing_justification" in by_block["P04"]
    assert "P_footnote_spam" in by_block["P04"]
    assert "P_transition_motivation" not in by_block["P04"]

    # P05 (in_proof) skips P_transition_motivation
    assert "P_transition_motivation" not in by_block["P05"]
    assert "P_missing_justification" in by_block["P05"]

    # Tier-A blocking check for P_missing_justification vs non-blocking P_footnote_spam
    rep_fn_only = evaluate_document(
        doc,
        decision_client=DecisionClient(
            client=MockGenAIClient(
                overrides={"P04__P_footnote_spam": {"type": "noul", "noul": 0.96, "confidence": 0.96}}
            )
        ),
        questions=qs,
    )
    assert rep_fn_only.passed is True
    assert len(rep_fn_only.defects) == 1
    assert rep_fn_only.defects[0].template_id == "P_footnote_spam"
    assert rep_fn_only.defects[0].severity == "minor"

    rep_mj = evaluate_document(
        doc,
        decision_client=DecisionClient(
            client=MockGenAIClient(
                overrides={
                    "P03__P_missing_justification": {"type": "noul", "noul": 0.88, "confidence": 0.90}
                }
            )
        ),
        questions=qs,
    )
    assert rep_mj.passed is False
    assert rep_mj.gate_verdict["core_tier_a_passed"] is False
    assert rep_mj.gate_verdict["tier_a_blocking_ids"] == ["P03__P_missing_justification"]


def test_transition_motivation_tier_b_quorum_vs_strict_scoped_lines() -> None:
    blocks: list[BlockSpan] = [
        BlockSpan(block_id="S01", kind="S", subsection_id="S01", line_start=1, line_end=260, text="=== Sub"),
    ]
    for idx in range(1, 21):
        ls = 10 + idx * 10
        blocks.append(
            BlockSpan(
                block_id=f"P{idx:02d}",
                kind="P",
                subsection_id="S01",
                line_start=ls,
                line_end=ls + 6,
                text="Substantive exploratory paragraph developing the next analytic estimate carefully.",
                metadata={
                    "in_statement": False,
                    "in_proof": False,
                    "after_theorem_or_proof": idx == 5,
                    "word_count": 14,
                },
            )
        )
    doc = ParsedDocument(
        target_path="transition_tier_b.typ",
        mode="section-check",
        tagged_text="\n".join(f"[{b.block_id}]" for b in blocks),
        blocks=blocks,
        quantitative_signals=QuantitativeSignals(
            subsection_metrics={"S01": {"prose_lines": 120.0, "theorem_block_count": 1.0}}
        ),
    )
    qs = build_questions(doc, include_multimodal=False)
    assert sum(1 for q in qs if q.template_id == "P_transition_motivation") == 1

    # Single moderate-high hit (0.86/0.88) in a 20-paragraph subsection:
    # full-subsection respects Tier-B quorum -> PASS, while localized `--lines 60:66` -> FAIL!
    rep = evaluate_document(
        doc,
        decision_client=DecisionClient(
            client=MockGenAIClient(
                overrides={
                    "P05__P_transition_motivation": {"type": "noul", "noul": 0.86, "confidence": 0.88}
                }
            )
        ),
        questions=qs,
        line_range=(60, 66),
    )
    assert rep.passed is True
    assert rep.gate_verdict["core_tier_b_passed"] is True
    assert rep.scoped_passed is False
    assert rep.gate_verdict["scoped"]["core_tier_b_passed"] is False
    assert rep.gate_verdict["scoped"]["tier_b_blocking_ids"] == ["P05__P_transition_motivation"]


# ---------------------------------------------------------------------------
# 3. Fix #3 — Discourse-Role `reader-check` Activation
# ---------------------------------------------------------------------------


def test_reader_check_discourse_role_skips_simple_definition_and_activates_derivation() -> None:
    doc = ParsedDocument(
        target_path="discourse_reader.typ",
        mode="reader-check",
        tagged_text="[P01]\n[E01]\n[P02]\n[E02]\n[P03]\n[E03]\n",
        blocks=[
            # P01: standard #proof paragraph (always active)
            BlockSpan(
                block_id="P01",
                kind="P",
                subsection_id="S01",
                line_start=10,
                line_end=18,
                text="Proof paragraph establishing the baseline identity.",
                metadata={
                    "in_proof": True,
                    "reader_discourse_candidate": False,
                    "equation_ids": ["E01"],
                },
            ),
            BlockSpan(
                block_id="E01",
                kind="E",
                subsection_id="S01",
                line_start=12,
                line_end=15,
                text="$ norm(T u) = norm(u) $",
                metadata={"in_proof": True, "parent_paragraph_id": "P01"},
            ),
            # P02: non-proof notation/definition prose (E_role = simple_definition -> SKIPPED!)
            BlockSpan(
                block_id="P02",
                kind="P",
                subsection_id="S01",
                line_start=20,
                line_end=25,
                text="We denote the weighted pairing by the following notation.",
                metadata={
                    "in_proof": False,
                    "reader_discourse_candidate": True,
                    "equation_ids": ["E02"],
                },
            ),
            BlockSpan(
                block_id="E02",
                kind="E",
                subsection_id="S01",
                line_start=22,
                line_end=24,
                text="$ chevron.l u, v chevron.r := integral u v $",
                metadata={"in_proof": False, "parent_paragraph_id": "P02"},
            ),
            # P03: non-proof unwrapped proof-like prose (E_role = operator_transfer + nontrivial_derivation >= 0.50 -> ACTIVATED!)
            BlockSpan(
                block_id="P03",
                kind="P",
                subsection_id="S01",
                line_start=30,
                line_end=37,
                text="Conversely, transporting the functional and applying Riesz gives the bound.",
                metadata={
                    "in_proof": False,
                    "reader_discourse_candidate": True,
                    "equation_ids": ["E03"],
                },
            ),
            BlockSpan(
                block_id="E03",
                kind="E",
                subsection_id="S01",
                line_start=32,
                line_end=35,
                text="$ |chevron.l u, v chevron.r| <= norm(u) norm(v) $",
                metadata={"in_proof": False, "parent_paragraph_id": "P03"},
            ),
        ],
    )

    qs = build_questions(doc)
    assert qs == build_reader_questions(doc)
    assert {q.template_id for q in qs} == READER_CHECK_TEMPLATE_IDS
    # 3 P blocks * 2 + 3 E blocks * 2 = 12 questions
    assert len(qs) == 12

    # Case A: P02 is simple_definition (weight 0.15 < 0.50) even with terrible P02/E02 raw scores -> SKIPPED cleanly!
    # P03 is clean AND activated (soft split weight 0.32 + 0.23 = 0.55 >= 0.50) -> PASS!
    overrides_clean: dict[str, Any] = {
        "E02__E_role": {
            "type": "choice",
            "choice": "simple_definition",
            "probabilities": {
                "simple_definition": 0.85,
                "operator_transfer": 0.10,
                "nontrivial_derivation": 0.05,
            },
            "confidence": 0.85,
        },
        # Even terrible raw answers on skipped P02/E02 MUST NOT emit defects or fail!
        "P02__P_missing_state_gap": {"type": "noul", "noul": 0.95, "confidence": 0.95},
        "E02__E_purpose_stated_before": {"type": "noul", "noul": 0.05, "confidence": 0.95},
        "E03__E_role": {
            "type": "choice",
            "choice": "simple_definition",
            "probabilities": {
                "simple_definition": 0.45,
                "operator_transfer": 0.32,
                "nontrivial_derivation": 0.23,
            },
            "confidence": 0.55,
        },
    }
    rep_clean = evaluate_document(
        doc,
        decision_client=DecisionClient(client=MockGenAIClient(overrides=overrides_clean)),
        questions=qs,
    )
    assert rep_clean.passed is True
    assert rep_clean.defects == []
    by_pid = {rp["block_id"]: rp for rp in rep_clean.reader_paragraphs}
    assert by_pid["P01"]["reader_discourse_candidate"] is False
    assert by_pid["P01"]["skipped"] is False
    assert by_pid["P02"]["reader_discourse_candidate"] is True
    assert by_pid["P02"]["discourse_activated"] is False
    assert by_pid["P02"]["skipped"] is True
    assert by_pid["P02"]["score"] is None
    assert by_pid["P02"]["passed"] is True
    assert by_pid["P02"]["defect_count"] == 0
    assert by_pid["P03"]["reader_discourse_candidate"] is True
    assert by_pid["P03"]["discourse_activated"] is True
    assert by_pid["P03"]["discourse_e_role_weight"] == pytest.approx(0.55, abs=1e-4)
    assert by_pid["P03"]["skipped"] is False
    assert by_pid["P03"]["passed"] is True

    # Case B: Activated P03 fails P_missing_state_gap and E_purpose_stated_before -> reader-check FAILS!
    overrides_fail = dict(overrides_clean)
    overrides_fail["E03__E_role"] = {
        "type": "choice",
        "choice": "operator_transfer",
        "probabilities": {
            "simple_definition": 0.05,
            "operator_transfer": 0.70,
            "nontrivial_derivation": 0.25,
        },
        "confidence": 0.92,
    }
    overrides_fail["P03__P_missing_state_gap"] = {"type": "noul", "noul": 0.88, "confidence": 0.90}
    overrides_fail["E03__E_purpose_stated_before"] = {"type": "noul", "noul": 0.14, "confidence": 0.91}

    rep_fail = evaluate_document(
        doc,
        decision_client=DecisionClient(client=MockGenAIClient(overrides=overrides_fail)),
        questions=qs,
        line_range=(28, 38),
    )
    assert rep_fail.passed is False
    assert rep_fail.scoped_passed is False
    assert rep_fail.gate_verdict["reader_paragraphs_passed"] is False
    by_pid_fail = {rp["block_id"]: rp for rp in rep_fail.reader_paragraphs}
    assert by_pid_fail["P02"]["skipped"] is True
    assert by_pid_fail["P03"]["discourse_activated"] is True
    assert by_pid_fail["P03"]["passed"] is False
    assert by_pid_fail["P03"]["defect_count"] == 2
    assert {d.block_id for d in rep_fail.defects} == {"P03", "E03"}


# ---------------------------------------------------------------------------
# 4. Fix #4 — Local Block Defect Concentration Gate
# ---------------------------------------------------------------------------


def test_local_block_concentration_gate_catches_clustered_moderate_defects_and_respects_scope() -> None:
    doc = ParsedDocument(
        target_path="concentration_demo.typ",
        mode="section-check",
        tagged_text="[S01]\n[B01]\n[P01]\n[E01]\n[P02]\n[E02]\n",
        blocks=[
            BlockSpan(block_id="S01", kind="S", subsection_id="S01", line_start=1, line_end=90, text="=== Sub"),
            BlockSpan(
                block_id="B01",
                kind="B",
                subsection_id="S01",
                line_start=5,
                line_end=20,
                text="#proposition[Claim] #proof[Body]",
            ),
            BlockSpan(
                block_id="P01",
                kind="P",
                subsection_id="S01",
                line_start=25,
                line_end=35,
                text=(
                    "Unmotivated compressed paragraph asserting a converse duality "
                    "and skipping intermediate estimates #footnote[Trivial note.]."
                ),
                metadata={
                    "in_statement": False,
                    "in_proof": False,
                    "after_theorem_or_proof": True,
                    "equation_ids": ["E01"],
                    "word_count": 20,
                },
            ),
            BlockSpan(
                block_id="E01",
                kind="E",
                subsection_id="S01",
                line_start=28,
                line_end=31,
                text="$ |chevron.l u, v chevron.r| <= norm(u) norm(v) $",
                metadata={"in_proof": False, "parent_paragraph_id": "P01"},
            ),
            BlockSpan(
                block_id="P02",
                kind="P",
                subsection_id="S01",
                line_start=50,
                line_end=60,
                text="Clean second paragraph with clear motivation and explicit justification steps.",
                metadata={
                    "in_statement": False,
                    "in_proof": False,
                    "equation_ids": ["E02"],
                    "word_count": 12,
                },
            ),
            BlockSpan(
                block_id="E02",
                kind="E",
                subsection_id="S01",
                line_start=54,
                line_end=56,
                text="$ a + b = b + a $",
                metadata={"in_proof": False, "parent_paragraph_id": "P02"},
            ),
        ],
        quantitative_signals=QuantitativeSignals(
            subsection_metrics={"S01": {"prose_lines": 40.0, "theorem_block_count": 1.0}}
        ),
    )
    qs = build_questions(doc, include_multimodal=False)

    # 3 distinct core defects on P01 + attached E01, EACH at 0.68/0.70 (below 0.78 Tier-A/B gate!):
    # core_defects_passed stays True, yet local_block_concentration_passed MUST trip and fail!
    conc_overrides: dict[str, Any] = {
        "P01__P_missing_justification": {"type": "noul", "noul": 0.68, "confidence": 0.70},
        "P01__P_transition_motivation": {"type": "noul", "noul": 0.65, "confidence": 0.68},
        "E01__E_role": {
            "type": "choice",
            "choice": "operator_transfer",
            "probabilities": {
                "operator_transfer": 0.90,
                "nontrivial_derivation": 0.05,
                "simple_definition": 0.05,
            },
            "confidence": 0.90,
        },
        "E01__E_purpose_stated_before": {"type": "noul", "noul": 0.30, "confidence": 0.72},
    }

    # Scoped on P02 (L50-60) -> full fails concentration, scoped PASSES!
    rep_outside = evaluate_document(
        doc,
        decision_client=DecisionClient(client=MockGenAIClient(overrides=conc_overrides)),
        questions=qs,
        line_range=(50, 60),
    )
    assert rep_outside.gate_verdict["core_defects_passed"] is True
    assert rep_outside.gate_verdict["local_block_concentration_passed"] is False
    assert rep_outside.passed is False
    blocks_conc = rep_outside.gate_verdict["concentrated_defect_blocks"]
    assert len(blocks_conc) == 1
    assert blocks_conc[0]["block_id"] == "P01"
    assert blocks_conc[0]["kind"] == "P"
    assert blocks_conc[0]["distinct_defect_count"] == 3
    assert set(blocks_conc[0]["template_ids"]) == {
        "E_purpose_stated_before",
        "P_missing_justification",
        "P_transition_motivation",
    }
    assert rep_outside.scoped_passed is True
    assert rep_outside.gate_verdict["scoped"]["local_block_concentration_passed"] is True
    assert rep_outside.gate_verdict["scoped"]["concentrated_defect_blocks"] == []

    # Scoped on P01 (L25-35) -> scoped FAILS concentration too!
    rep_inside = evaluate_document(
        doc,
        decision_client=DecisionClient(client=MockGenAIClient(overrides=conc_overrides)),
        questions=qs,
        line_range=(25, 35),
    )
    assert rep_inside.scoped_passed is False
    assert rep_inside.gate_verdict["scoped"]["core_defects_passed"] is True
    assert rep_inside.gate_verdict["scoped"]["local_block_concentration_passed"] is False
    assert rep_inside.gate_verdict["scoped"]["concentrated_defect_blocks"][0]["block_id"] == "P01"

    # Minor/non-core defects (P_footnote_spam + P_voice_clarity + E_equation_echo) NEVER trip concentration!
    minor_only_overrides: dict[str, Any] = {
        "P01__P_footnote_spam": {"type": "noul", "noul": 0.88, "confidence": 0.90},
        "P01__P_voice_clarity": {"type": "score", "score": 0.60, "confidence": 0.85},
        "E01__E_equation_echo": {"type": "noul", "noul": 0.80, "confidence": 0.85},
    }
    rep_minor = evaluate_document(
        doc,
        decision_client=DecisionClient(client=MockGenAIClient(overrides=minor_only_overrides)),
        questions=qs,
    )
    assert rep_minor.gate_verdict["local_block_concentration_passed"] is True
    assert rep_minor.passed is True

    # Dispersed moderate defects (2 on P01 + 1 on P02, max < 0.70) do NOT trip concentration!
    dispersed_overrides: dict[str, Any] = {
        "P01__P_missing_justification": {"type": "noul", "noul": 0.68, "confidence": 0.70},
        "P01__P_transition_motivation": {"type": "noul", "noul": 0.65, "confidence": 0.68},
        "P02__P_verbal_algebra": {"type": "noul", "noul": 0.66, "confidence": 0.70},
    }
    rep_dispersed = evaluate_document(
        doc,
        decision_client=DecisionClient(client=MockGenAIClient(overrides=dispersed_overrides)),
        questions=qs,
    )
    assert rep_dispersed.gate_verdict["local_block_concentration_passed"] is True
    assert rep_dispersed.passed is True

    # Two mild boundary defects (0.58 + 0.56) do NOT trip the 2-hit high-severity rule!
    two_mild_overrides: dict[str, Any] = {
        "P01__P_missing_justification": {"type": "noul", "noul": 0.58, "confidence": 0.75},
        "P01__P_transition_motivation": {"type": "noul", "noul": 0.56, "confidence": 0.75},
    }
    rep_two_mild = evaluate_document(
        doc,
        decision_client=DecisionClient(client=MockGenAIClient(overrides=two_mild_overrides)),
        questions=qs,
    )
    assert rep_two_mild.gate_verdict["local_block_concentration_passed"] is True
    assert rep_two_mild.passed is True

    # Two distinct non-minor defects with max >= 0.70, second >= 0.55, sum >= 1.30 TRIP concentration!
    two_severe_overrides: dict[str, Any] = {
        "P01__P_missing_justification": {"type": "noul", "noul": 0.76, "confidence": 0.76},
        "P01__P_transition_motivation": {"type": "noul", "noul": 0.56, "confidence": 0.56},
    }
    rep_two_severe = evaluate_document(
        doc,
        decision_client=DecisionClient(client=MockGenAIClient(overrides=two_severe_overrides)),
        questions=qs,
    )
    assert rep_two_severe.gate_verdict["core_defects_passed"] is True
    assert rep_two_severe.gate_verdict["local_block_concentration_passed"] is False
    assert rep_two_severe.passed is False
    assert rep_two_severe.gate_verdict["concentrated_defect_blocks"][0]["block_id"] == "P01"
    assert rep_two_severe.gate_verdict["concentrated_defect_blocks"][0]["distinct_defect_count"] == 2

    # [B] block with 3 distinct non-minor defects at >= 0.60/0.60 trips concentration too!
    b_conc_overrides: dict[str, Any] = {
        "B01__B_logical_granularity": {"type": "score", "score": 0.60, "confidence": 0.70},
        "B01__B_unstructured_multi_check": {"type": "noul", "noul": 0.68, "confidence": 0.70},
        "B01__B_hypotheses_complete": {"type": "noul", "noul": 0.35, "confidence": 0.70},
    }
    rep_b = evaluate_document(
        doc,
        decision_client=DecisionClient(client=MockGenAIClient(overrides=b_conc_overrides)),
        questions=qs,
    )
    assert rep_b.gate_verdict["local_block_concentration_passed"] is False
    assert rep_b.passed is False
    assert rep_b.gate_verdict["concentrated_defect_blocks"][0]["block_id"] == "B01"
    assert rep_b.gate_verdict["concentrated_defect_blocks"][0]["kind"] == "B"


# ---------------------------------------------------------------------------
# 5. Live `gemini-decision-2` Verification on Synthetic Post-Proof Prose
# ---------------------------------------------------------------------------

LIVE_BLINDSPOT_BAD_TYP = """\
== Weighted Sequence Spaces

=== Completeness and Dual Identification

#paragraph_tab
For a weight $q > 1$, let $ell_(q)^(2)$ denote the space of real sequences $a = (a_(n))_(n >= 0)$ with finite norm $norm(a)_(q)^(2) := sum_(n >= 0) q^(2 n) a_(n)^(2)$ and let $S_(q) : ell_(q)^(2) arrow.r ell^(2)$ be the diagonal scaling $(S_(q) a)_(n) := q^(n) a_(n)$.

#proposition(title: "Hilbert structure of weighted sequences")[
The operator $S_(q) : ell_(q)^(2) arrow.r ell^(2)$ is a surjective linear isometry, so $ell_(q)^(2)$ is a Hilbert space under $(a, b)_(q) := (S_(q) a, S_(q) b)_(ell^(2))$.
]
#proof[
For every $a in ell_(q)^(2)$, the definition of $S_(q)$ gives $norm(S_(q) a)_(ell^(2))^(2) = sum_(n >= 0) q^(2 n) a_(n)^(2) = norm(a)_(q)^(2)$. For any $b in ell^(2)$, the sequence $a_(n) := q^(-n) b_(n)$ satisfies $S_(q) a = b$ and $norm(a)_(q) = norm(b)_(ell^(2)) < infinity$. Pulling back the Hilbert structure of $ell^(2)$ through $S_(q)$ proves completeness.
]

#paragraph_tab
The duality pairing relevant to boundary traces extends the unweighted $ell^(2)$ pairing rather than the $ell_(q)^(2)$ inner product:
$
  |sum_(n >= 0) a_(n) b_(n)| <= norm(a)_(ell_(q)^(-1)) norm(b)_(ell_(q)^(2)).
$
Conversely, transporting any continuous linear functional on $ell_(q)^(2)$ to $ell^(2)$ via $S_(q)^(-1)$ and invoking the Riesz representation theorem produces a unique representing sequence in $ell_(q^(-1))^(2)$, so $(ell_(q)^(2))' tilde.eq ell_(q^(-1))^(2)$.
"""

LIVE_BLINDSPOT_CLEAN_TYP = """\
== Weighted Sequence Spaces

=== Completeness and Dual Identification

#paragraph_tab
For a weight $q > 1$, let $ell_(q)^(2)$ denote the space of real sequences $a = (a_(n))_(n >= 0)$ with finite norm $norm(a)_(q)^(2) := sum_(n >= 0) q^(2 n) a_(n)^(2)$ and let $S_(q) : ell_(q)^(2) arrow.r ell^(2)$ be the diagonal scaling $(S_(q) a)_(n) := q^(n) a_(n)$.

#proposition(title: "Hilbert structure of weighted sequences")[
The operator $S_(q) : ell_(q)^(2) arrow.r ell^(2)$ is a surjective linear isometry, so $ell_(q)^(2)$ is a Hilbert space under $(a, b)_(q) := (S_(q) a, S_(q) b)_(ell^(2))$.
]
#proof[
For every $a in ell_(q)^(2)$, the definition of $S_(q)$ gives $norm(S_(q) a)_(ell^(2))^(2) = sum_(n >= 0) q^(2 n) a_(n)^(2) = norm(a)_(q)^(2)$. For any $b in ell^(2)$, the sequence $a_(n) := q^(-n) b_(n)$ satisfies $S_(q) a = b$ and $norm(a)_(q) = norm(b)_(ell^(2)) < infinity$. Pulling back the Hilbert structure of $ell^(2)$ through $S_(q)$ proves completeness.
]

#paragraph_tab
Now that $ell_(q)^(2)$ is established as a Hilbert space, a natural next question is which sequences represent its continuous linear functionals via the unweighted $ell^(2)$ pairing rather than the $q$-weighted inner product. For $a in ell_(q)^(2)$ and $b in ell_(q^(-1))^(2)$, we define the bilinear pairing $chevron.l a, b chevron.r := sum_(n >= 0) a_(n) b_(n)$. Inserting reciprocal weights $q^(n) q^(-n) = 1$ and applying the Cauchy-Schwarz inequality yields
$
  |chevron.l a, b chevron.r|
  = |sum_(n >= 0) (q^(n) a_(n)) (q^(-n) b_(n))|
  <= (sum_(n >= 0) q^(2 n) a_(n)^(2))^(1/2) (sum_(n >= 0) q^(-2 n) b_(n)^(2))^(1/2)
  = norm(a)_(q) norm(b)_(q^(-1)).
$
Hence every $b in ell_(q^(-1))^(2)$ defines a continuous linear functional $a mapsto chevron.l a, b chevron.r$ on $ell_(q)^(2)$ with operator norm at most $norm(b)_(q^(-1))$.

#paragraph_tab
Conversely, let $ell in (ell_(q)^(2))'$ be any continuous linear functional. Because $S_(q)^(-1) : ell^(2) arrow.r ell_(q)^(2)$ is an isometric isomorphism, the composite map $c mapsto ell(S_(q)^(-1) c)$ is continuous on $ell^(2)$. By the Riesz representation theorem on $ell^(2)$, there exists a unique $g in ell^(2)$ such that $ell(S_(q)^(-1) c) = (c, g)_(ell^(2))$ for all $c in ell^(2)$. Setting $c = S_(q) a$ and $b := S_(q) g in ell_(q^(-1))^(2)$ (noting $norm(b)_(q^(-1)) = norm(g)_(ell^(2))$) gives
$
  ell(a) = (S_(q) a, g)_(ell^(2)) = sum_(n >= 0) q^(n) a_(n) g_(n) = sum_(n >= 0) a_(n) b_(n) = chevron.l a, b chevron.r.
$
Uniqueness of $b$ follows from injectivity of $S_(q)$ and uniqueness of $g$, establishing the isometric dual identification $(ell_(q)^(2))' tilde.eq ell_(q^(-1))^(2)$.
"""


@pytest.mark.parametrize("live", [False, True], ids=["offline", "gemini"])
def test_live_gemini_decision_catches_unmotivated_compressed_post_proof_prose(
    tmp_path: Path, live: bool,
) -> None:
    if live:
        load_dotenv()
        if not (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")):
            pytest.skip("GEMINI_API_KEY / GOOGLE_API_KEY not configured for live test")

    with DecisionCache(tmp_path / "blindspot_live_cache.sqlite3") as cache:
        if live:
            client = DecisionClient(cache=cache)
        else:
            mock = MockGenAIClient(overrides={
                "P_missing_justification": {"type": "noul", "noul": 0.9, "confidence": 0.95},
            })
            client = DecisionClient(client=mock, cache=cache)

        doc_bad = parse_typst_text(
            LIVE_BLINDSPOT_BAD_TYP,
            target_path="live_blindspot_bad.typ",
            mode="section-check",
            subsection_id="S01",
        )
        bad_p = next(b for b in doc_bad.blocks if b.kind == "P" and "boundary traces" in b.text)
        # Ensure metadata works even if parser hasn't set it yet; once struct-parser lands it is automatic.
        if not bad_p.metadata.get("after_theorem_or_proof"):
            bad_p = bad_p.model_copy(
                update={"metadata": {**bad_p.metadata, "after_theorem_or_proof": True}}
            )
            doc_bad = doc_bad.model_copy(
                update={
                    "blocks": [
                        bad_p if b.block_id == bad_p.block_id else b for b in doc_bad.blocks
                    ]
                }
            )
        q_bad = [
            q
            for q in build_questions(doc_bad, include_multimodal=False)
            if q.block_id == bad_p.block_id
            and q.template_id in ("P_missing_justification", "P_transition_motivation")
        ]
        required = {"P_missing_justification", "P_transition_motivation"}
        assert len(q_bad) == 2 and {q.template_id for q in q_bad} == required
        rep_bad = evaluate_document(
            doc_bad,
            decision_client=client,
            questions=q_bad,
            line_range=(bad_p.line_start, bad_p.line_end),
        )
        mj_ans = rep_bad.raw_answers[f"{bad_p.block_id}__P_missing_justification"]
        tm_ans = rep_bad.raw_answers[f"{bad_p.block_id}__P_transition_motivation"]
        assert mj_ans.noul is not None and tm_ans.noul is not None
        assert max(float(mj_ans.noul or 0.0), float(tm_ans.noul or 0.0)) >= 0.65, (
            f"Expected at least one of P_missing_justification / P_transition_motivation to fire "
            f"on compressed unmotivated duality paragraph, got mj={mj_ans}, tm={tm_ans}"
        )

        doc_clean = parse_typst_text(
            LIVE_BLINDSPOT_CLEAN_TYP,
            target_path="live_blindspot_clean.typ",
            mode="section-check",
            subsection_id="S01",
        )
        clean_p = next(
            b
            for b in doc_clean.blocks
            if b.kind == "P" and "natural next question" in b.text
        )
        if not clean_p.metadata.get("after_theorem_or_proof"):
            clean_p = clean_p.model_copy(
                update={"metadata": {**clean_p.metadata, "after_theorem_or_proof": True}}
            )
            doc_clean = doc_clean.model_copy(
                update={
                    "blocks": [
                        clean_p if b.block_id == clean_p.block_id else b
                        for b in doc_clean.blocks
                    ]
                }
            )
        q_clean = [
            q
            for q in build_questions(doc_clean, include_multimodal=False)
            if q.block_id == clean_p.block_id
            and q.template_id in ("P_missing_justification", "P_transition_motivation")
        ]
        assert len(q_clean) == 2 and {q.template_id for q in q_clean} == required
        if not live:
            mock.decisions.overrides.clear()
        rep_clean = evaluate_document(
            doc_clean,
            decision_client=client,
            questions=q_clean,
            line_range=(clean_p.line_start, clean_p.line_end),
        )
        for template in required:
            key = f"{clean_p.block_id}__{template}"
            assert key in rep_clean.raw_answers and rep_clean.raw_answers[key].noul is not None
        assert rep_clean.scoped_passed is True, (
            f"Expected clean motivated duality paragraph to pass, got defects: {rep_clean.defects}"
        )
