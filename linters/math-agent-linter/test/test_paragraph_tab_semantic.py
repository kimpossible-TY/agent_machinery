"""Unit and live tests for semantic `#paragraph_tab` paragraph-boundary evaluation.

Covers:
1. Question generation gating for `P_missing_paragraph_break` and `P_spurious_paragraph_break`.
2. Decisions API schema compliance, positive phrasing, and zero held-out leakage.
3. Conjunctive Gate Tier-B integration (quorum in full-subsection vs. strict in `--lines`).
4. Live `gemini-decision-1` detection on synthetic Typst fixtures (missing break,
   spurious break, and clean well-segmented prose).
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
)
from math_agent_linter.engine import (
    CORE_MAJOR_TEMPLATES,
    DecisionClient,
    MockGenAIClient,
    evaluate_document,
)
from math_agent_linter.engine.cache import DecisionCache
from math_agent_linter.engine.decision_client import load_dotenv
from math_agent_linter.engine.scorer import (
    ANTI_DILUTION_DEFECT_TEMPLATES,
    BLOCKING_CORE_TEMPLATES,
    TIER_A_SINGLE_HIT_TEMPLATES,
    TIER_B_LOCAL_POLISH_TEMPLATES,
)
from math_agent_linter.models import (
    BlockSpan,
    ParsedDocument,
    QuantitativeSignals,
)
from math_agent_linter.parser import parse_typst_text


# ---------------------------------------------------------------------------
# 1. Template metadata, Decisions API constraints & zero held-out leakage
# ---------------------------------------------------------------------------


def test_paragraph_tab_templates_metadata_constraints_and_zero_leakage() -> None:
    from google.genai._gaos.types.decisions import CreateDecisionRequest

    for tid in ("P_missing_paragraph_break", "P_spurious_paragraph_break"):
        assert tid in TEMPLATES_BY_ID
        tpl = TEMPLATES_BY_ID[tid]
        assert tpl.group == "P"
        assert tpl.qtype == "noul"
        assert tpl.direction == "defect"
        assert tpl.is_tier1 is False
        assert tpl.multimodal_only is False
        assert tpl.document_only is False
        assert tid not in READER_CHECK_TEMPLATE_IDS
        assert tid in CORE_MAJOR_TEMPLATES
        assert tid in ANTI_DILUTION_DEFECT_TEMPLATES
        assert tid in TIER_B_LOCAL_POLISH_TEMPLATES
        assert tid in BLOCKING_CORE_TEMPLATES
        assert tid not in TIER_A_SINGLE_HIT_TEMPLATES
        assert tpl.prescription.strip()

    negative_patterns = re.compile(
        r"\b(does not|is not|are not|isn't|doesn't|aren't|fail to|fails to|never|lack|lacks|without)\b",
        re.IGNORECASE,
    )
    specs = [
        TEMPLATES_BY_ID["P_missing_paragraph_break"].instantiate("P03"),
        TEMPLATES_BY_ID["P_spurious_paragraph_break"].instantiate("P04"),
    ]
    for q in specs:
        assert QUESTION_KEY_PATTERN.fullmatch(q.key)
        assert f"[{q.block_id}]" in q.instructions
        assert "{block_id}" not in q.instructions
        assert not negative_patterns.search(q.instructions), (
            f"Negative phrasing in {q.key}: {q.instructions}"
        )
        assert isinstance(q.criteria, dict)
        assert set(q.criteria.keys()) == {"true_description", "false_description"}
        for desc in q.criteria.values():
            assert "{block_id}" not in desc

    # Validate full payload against Google GenAI Decisions API schema
    doc = ParsedDocument(
        target_path="ptab_schema.typ",
        mode="section-check",
        tagged_text="[S01]\n[P03]\n[P04]\n",
        blocks=[
            BlockSpan(block_id="S01", kind="S", subsection_id="S01", line_start=1, line_end=10, text="=== Demo"),
            BlockSpan(block_id="P03", kind="P", subsection_id="S01", line_start=3, line_end=6, text="Substantial."),
            BlockSpan(block_id="P04", kind="P", subsection_id="S01", line_start=8, line_end=9, text="Continuation."),
        ],
    )
    payloads = DecisionClient().build_request_payloads(doc, specs)
    assert len(payloads) == 1
    req = CreateDecisionRequest.model_validate(payloads[0])
    assert set(req.questions.keys()) == {
        "P03__P_missing_paragraph_break",
        "P04__P_spurious_paragraph_break",
    }

    assert len(QUESTION_TEMPLATES) == 37
    assert_zero_held_out_leakage()


# ---------------------------------------------------------------------------
# 2. Question generation gating rules
# ---------------------------------------------------------------------------


GATING_SAMPLE_TYP = """\
== Operator Preliminaries

=== Gating Scenarios

#paragraph_tab
This short introductory remark states one focused point right after the heading.

#paragraph_tab
This brief second paragraph immediately follows the opening paragraph.

#paragraph_tab
Here we develop a much longer exploratory paragraph that motivates why weighted Hilbert norms arise in boundary problems, explains how integrating by parts transfers derivatives onto smooth test functions, compares the natural energy norm with the ambient square-integrable norm, and traces how the duality pairing remains bounded whenever the test space carries enough regularity across the entire domain.

#theorem(title: "Long Multi-Sentence Statement")[
Let $T$ be a bounded linear operator on a separable Hilbert space. First, its adjoint $T^*$ is uniquely determined by the inner-product identity for every pair of vectors. Second, the operator norm of the adjoint coincides with the operator norm of $T$. Third, the composite operator $T^* T$ is self-adjoint and nonnegative on the whole space.
]

#proof[
First, we verify linearity of the integral kernel by expanding the superposition directly. Second, we check continuity via Cauchy-Schwarz. Third, we prove symmetry by exchanging the integration order.

#paragraph_tab
where $C > 0$ depends only on the dimension.
]

#paragraph_tab
After the proof finishes, this short closing remark begins a fresh top-level paragraph.
"""


def test_question_generation_gating_for_paragraph_tab_templates() -> None:
    for mode in ("section-check", "document-check"):
        doc = parse_typst_text(
            GATING_SAMPLE_TYP,
            target_path="gating.typ",
            mode=mode,
            subsection_id="S01" if mode == "section-check" else None,
        )
        qs = build_questions(doc, include_multimodal=False)
        by_block: dict[str, set[str]] = {}
        for q in qs:
            by_block.setdefault(q.block_id, set()).add(q.template_id)

        p_blocks = [b for b in doc.blocks if b.kind == "P"]
        assert len(p_blocks) == 7

        p_after_heading = next(b for b in p_blocks if "right after the heading" in b.text)
        p_brief_second = next(b for b in p_blocks if "brief second paragraph" in b.text)
        p_long = next(b for b in p_blocks if "much longer exploratory paragraph" in b.text)
        p_stmt = next(b for b in p_blocks if "separable Hilbert space" in b.text)
        p_proof_3sent = next(b for b in p_blocks if "verify linearity" in b.text)
        p_spurious = next(b for b in p_blocks if "depends only on the dimension" in b.text)
        p_after_proof = next(b for b in p_blocks if "After the proof finishes" in b.text)

        # 1. Opening paragraph right after `===` heading: skips BOTH (cannot merge into heading)
        assert p_after_heading.metadata["after_paragraph_tab"] is True
        assert "P_missing_paragraph_break" not in by_block[p_after_heading.block_id]
        assert "P_spurious_paragraph_break" not in by_block[p_after_heading.block_id]

        # 2. Brief second paragraph after preceding `[P]` with `#paragraph_tab`: fires spurious_break only
        assert p_brief_second.metadata["after_paragraph_tab"] is True
        assert "P_missing_paragraph_break" not in by_block[p_brief_second.block_id]
        assert "P_spurious_paragraph_break" in by_block[p_brief_second.block_id]

        # 3. Long (>= 55 words) standalone paragraph: fires missing_break only (never contradicted by spurious)
        assert p_long.metadata["word_count"] >= 55
        assert p_long.metadata["after_paragraph_tab"] is True
        assert "P_missing_paragraph_break" in by_block[p_long.block_id]
        assert "P_spurious_paragraph_break" not in by_block[p_long.block_id]

        # 4. Multi-sentence statement paragraph (in_statement=True): skips BOTH
        assert p_stmt.metadata["in_statement"] is True
        assert "P_missing_paragraph_break" not in by_block[p_stmt.block_id]
        assert "P_spurious_paragraph_break" not in by_block[p_stmt.block_id]

        # 5. Proof opening paragraph (>= 3 sentences, after_paragraph_tab=False): fires missing_break only
        assert p_proof_3sent.metadata["in_proof"] is True
        assert p_proof_3sent.metadata["after_paragraph_tab"] is False
        assert "P_missing_paragraph_break" in by_block[p_proof_3sent.block_id]
        assert "P_spurious_paragraph_break" not in by_block[p_proof_3sent.block_id]

        # 6. Short continuation after #paragraph_tab inside proof: fires spurious_break only
        assert p_spurious.metadata["in_proof"] is True
        assert p_spurious.metadata["after_paragraph_tab"] is True
        assert "P_missing_paragraph_break" not in by_block[p_spurious.block_id]
        assert "P_spurious_paragraph_break" in by_block[p_spurious.block_id]

        # 7. Opening paragraph right after `#proof[...]` closes: skips BOTH (cannot merge into closed proof)
        assert p_after_proof.metadata["after_paragraph_tab"] is True
        assert "P_missing_paragraph_break" not in by_block[p_after_proof.block_id]
        assert "P_spurious_paragraph_break" not in by_block[p_after_proof.block_id]

    # reader-check mode MUST NOT emit either paragraph-boundary template
    rdr_doc = parse_typst_text(
        GATING_SAMPLE_TYP,
        target_path="gating.typ",
        mode="reader-check",
        subsection_id="S01",
    )
    rdr_tids = {q.template_id for q in build_questions(rdr_doc)}
    assert "P_missing_paragraph_break" not in rdr_tids
    assert "P_spurious_paragraph_break" not in rdr_tids


def test_gating_tiny_after_ptab_continuation_still_triggers_spurious_check() -> None:
    """Even a <4-word continuation after `#paragraph_tab` (e.g. 'where $C > 0$.') must be checked."""
    doc = ParsedDocument(
        target_path="tiny_cont.typ",
        mode="section-check",
        tagged_text="[S01]\n[P01] We obtain the bound.\n[E01] $ norm(u) <= C $\n[P02] where $C > 0$.\n",
        blocks=[
            BlockSpan(block_id="S01", kind="S", subsection_id="S01", line_start=1, line_end=6, text="=== Demo"),
            BlockSpan(
                block_id="P01",
                kind="P",
                subsection_id="S01",
                line_start=2,
                line_end=3,
                text="We obtain the bound.\n$ norm(u) <= C $",
                metadata={"in_statement": False, "after_paragraph_tab": True, "word_count": 4},
            ),
            BlockSpan(
                block_id="E01",
                kind="E",
                subsection_id="S01",
                line_start=3,
                line_end=3,
                text="$ norm(u) <= C $",
            ),
            BlockSpan(
                block_id="P02",
                kind="P",
                subsection_id="S01",
                line_start=5,
                line_end=5,
                text="where $C > 0$.",
                metadata={"in_statement": False, "after_paragraph_tab": True, "word_count": 1},
            ),
        ],
    )
    qs = build_questions(doc, include_multimodal=False)
    p02_tids = {q.template_id for q in qs if q.block_id == "P02"}
    assert "P_spurious_paragraph_break" in p02_tids
    assert "P_missing_paragraph_break" not in p02_tids


# ---------------------------------------------------------------------------
# 3. Conjunctive Gate Tier-B scoring integration
# ---------------------------------------------------------------------------


def test_paragraph_tab_templates_tier_b_quorum_and_strict_scoped_gating() -> None:
    blocks: list[BlockSpan] = [
        BlockSpan(block_id="S01", kind="S", subsection_id="S01", line_start=1, line_end=220, text="=== Large"),
    ]
    long_prose = (
        "This exploratory paragraph develops a detailed argument about smooth cutoffs, "
        "carefully tracking each bound across every scale so the reader can reconstruct "
        "all dependencies explicitly without guessing any hidden steps in the derivation. "
        "We compare the localized energy with the global integral over the ambient space "
        "and note how the scaling factor behaves uniformly across dimensions."
    )
    short_prose = "This brief follow-up paragraph continues the preceding estimate."
    for idx in range(1, 21):
        ls = 5 + idx * 10
        is_long = idx == 1 or idx >= 4
        blocks.append(
            BlockSpan(
                block_id=f"P{idx:02d}",
                kind="P",
                subsection_id="S01",
                line_start=ls,
                line_end=ls + 6,
                text=long_prose if is_long else short_prose,
                metadata={
                    "in_statement": False,
                    "after_paragraph_tab": True,
                    "word_count": 62 if is_long else 8,
                },
            )
        )
    doc = ParsedDocument(
        target_path="tier_b_ptab.typ",
        mode="section-check",
        tagged_text="\n".join(f"[{b.block_id}]" for b in blocks),
        blocks=blocks,
        quantitative_signals=QuantitativeSignals(
            subsection_metrics={"S01": {"prose_lines": 120.0, "theorem_block_count": 0.0}}
        ),
    )
    questions = build_questions(doc, include_multimodal=False)

    # Single moderate-high hit (1 / 21 < 10%) in full subsection -> PASS full, FAIL scoped `--lines`!
    single_hit: dict[str, Any] = {
        "P01__P_missing_paragraph_break": {"type": "noul", "noul": 0.87, "confidence": 0.88},
    }
    rep_single = evaluate_document(
        doc,
        decision_client=DecisionClient(client=MockGenAIClient(overrides=single_hit)),
        questions=questions,
        line_range=(15, 21),
    )
    assert rep_single.passed is True
    assert rep_single.gate_verdict["core_tier_b_passed"] is True
    assert rep_single.defects[0].template_id == "P_missing_paragraph_break"
    assert rep_single.defects[0].severity == "major"
    assert "#paragraph_tab" in rep_single.defects[0].prescription
    assert rep_single.scoped_passed is False
    assert rep_single.gate_verdict["scoped"]["tier_b_blocking_ids"] == [
        "P01__P_missing_paragraph_break"
    ]

    # Clustered hits (>= 2 and >= 10%) across both templates -> FAIL full subsection!
    clustered: dict[str, Any] = {
        "P01__P_missing_paragraph_break": {"type": "noul", "noul": 0.88, "confidence": 0.89},
        "P02__P_spurious_paragraph_break": {"type": "noul", "noul": 0.89, "confidence": 0.90},
        "P03__P_spurious_paragraph_break": {"type": "noul", "noul": 0.86, "confidence": 0.88},
    }
    rep_cluster = evaluate_document(
        doc,
        decision_client=DecisionClient(client=MockGenAIClient(overrides=clustered)),
        questions=questions,
    )
    assert rep_cluster.passed is False
    assert rep_cluster.gate_verdict["core_tier_a_passed"] is True
    assert rep_cluster.gate_verdict["core_tier_b_passed"] is False
    assert set(rep_cluster.gate_verdict["tier_b_blocking_ids"]) == set(clustered.keys())


# ---------------------------------------------------------------------------
# 4. Live `gemini-decision-1` detection on synthetic Typst fixtures
# ---------------------------------------------------------------------------


LIVE_MISSING_BREAK_TYP = """\
== Integral Kernel Operators

=== Fundamental Structural Properties

#paragraph_tab
We study an integral operator $K$ acting on square-integrable functions on a bounded domain $Omega subset bb(R)^d$ through a continuous symmetric kernel $k(x, y) = k(y, x)$ satisfying $|k(x, y)| <= M$.

#proposition(title: "Linearity, boundedness, and symmetry of the integral operator")[
The operator $(K f)(x) := integral_Omega k(x, y) f(y) d y$ is linear, bounded on $L^2(Omega)$, and symmetric with respect to the $L^2(Omega)$ inner product.
]

#proof[
First, we establish linearity of $K$ directly from linearity of the Lebesgue integral: for any functions $f, g in L^2(Omega)$ and scalars $alpha, beta in bb(R)$, expanding $K(alpha f + beta g)(x) = integral_Omega k(x, y)(alpha f(y) + beta g(y)) d y$ splits into $alpha (K f)(x) + beta (K g)(x)$ at every point $x in Omega$, which completes the linearity verification. Next, turning to $L^2(Omega)$ boundedness, we estimate the pointwise magnitude $|(K f)(x)| <= integral_Omega |k(x, y)| |f(y)| d y$ using the Cauchy-Schwarz inequality to obtain $|(K f)(x)|^2 <= (integral_Omega |k(x, y)|^2 d y) norm(f)_(L^2)^2$, and integrating over $x in Omega$ yields $norm(K f)_(L^2) <= M |Omega| norm(f)_(L^2)$, showing $K$ maps $L^2(Omega)$ continuously into itself. Finally, to prove symmetry of $K$ with respect to the $L^2(Omega)$ inner product, we form the double integral $chevron.l K f, g chevron.r = integral_Omega integral_Omega k(x, y) f(y) g(x) d y d x$, invoke Fubini's theorem justified by the uniform bound $M$ and Cauchy-Schwarz, and apply the kernel symmetry $k(x, y) = k(y, x)$ after exchanging the integration order to obtain $chevron.l f, K g chevron.r$, concluding all three claims.
]
"""

LIVE_SPURIOUS_BREAK_TYP = """\
== Energy Estimates for Elliptic Models

=== Coercivity Bound

#paragraph_tab
To control the gradient norm uniformly across smooth compactly supported functions, we apply integration by parts to the quadratic form associated with the uniformly elliptic matrix $A(x)$:
$ integral_(bb(R)^d) A(x) nabla u(x) dot nabla u(x) d x >= C integral_(bb(R)^d) |nabla u(x)|^2 d x, $

#paragraph_tab
where $C > 0$ depends only on the dimension.
"""

LIVE_CLEAN_PROSE_TYP = """\
== Integral Kernel Operators

=== Coercivity and Operator Properties

#paragraph_tab
To control the gradient norm uniformly across smooth compactly supported functions, we apply integration by parts to the quadratic form associated with the uniformly elliptic matrix $A(x)$:
$ integral_(bb(R)^d) A(x) nabla u(x) dot nabla u(x) d x >= C integral_(bb(R)^d) |nabla u(x)|^2 d x, $
where $C > 0$ depends only on the dimension.

#paragraph_tab
Having established this baseline coercivity bound, we now examine a continuous symmetric kernel $k(x, y) = k(y, x)$ on a bounded domain $Omega subset bb(R)^d$ with $|k(x, y)| <= M$.

#proposition(title: "Linearity and boundedness of the integral operator")[
The operator $(K f)(x) := integral_Omega k(x, y) f(y) d y$ is linear and bounded on $L^2(Omega)$.
]

#proof[
We begin by checking linearity directly from the Lebesgue integral. For any $f, g in L^2(Omega)$ and scalars $alpha, beta in bb(R)$, we compute
$ K(alpha f + beta g)(x) = integral_Omega k(x, y)(alpha f(y) + beta g(y)) d y = alpha (K f)(x) + beta (K g)(x), $
which establishes linearity immediately.

#paragraph_tab
With linearity settled, it remains to verify that $K$ maps $L^2(Omega)$ continuously into itself. Applying the Cauchy-Schwarz inequality to the integral defining $(K f)(x)$ yields
$ |(K f)(x)|^2 <= (integral_Omega |k(x, y)|^2 d y) norm(f)_(L^2)^2 <= M^2 |Omega| norm(f)_(L^2)^2. $
Integrating both sides over $x in Omega$ gives $norm(K f)_(L^2) <= M |Omega| norm(f)_(L^2)$, completing the boundedness proof.
]
"""


def test_live_gemini_decision_detects_missing_and_spurious_paragraph_breaks(
    tmp_path: Path,
) -> None:
    load_dotenv()
    if not (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")):
        pytest.skip("GEMINI_API_KEY / GOOGLE_API_KEY not configured for live test")

    with DecisionCache(tmp_path / "ptab_live_cache.sqlite3") as cache:
        client = DecisionClient(cache=cache)

        # (i) Unbroken ~150-word proof mashing 3 distinct claims -> triggers P_missing_paragraph_break
        doc_missing = parse_typst_text(
            LIVE_MISSING_BREAK_TYP,
            target_path="live_missing.typ",
            mode="section-check",
            subsection_id="S01",
        )
        q_missing = [
            q
            for q in build_questions(doc_missing, include_multimodal=False)
            if q.template_id in ("P_missing_paragraph_break", "P_spurious_paragraph_break")
        ]
        proof_p = next(b for b in doc_missing.blocks if b.kind == "P" and b.metadata.get("in_proof"))
        assert f"{proof_p.block_id}__P_missing_paragraph_break" in {q.key for q in q_missing}
        rep_missing = evaluate_document(doc_missing, decision_client=client, questions=q_missing)
        missing_ans = rep_missing.raw_answers[f"{proof_p.block_id}__P_missing_paragraph_break"]
        assert missing_ans.noul is not None and missing_ans.noul >= 0.70, (
            f"Expected P_missing_paragraph_break to trigger on mashed 3-claim proof, got {missing_ans}"
        )
        assert any(
            d.block_id == proof_p.block_id and d.template_id == "P_missing_paragraph_break"
            for d in rep_missing.defects
        )

        # (ii) Artificial `#paragraph_tab` before "where C > 0..." -> triggers P_spurious_paragraph_break
        doc_spurious = parse_typst_text(
            LIVE_SPURIOUS_BREAK_TYP,
            target_path="live_spurious.typ",
            mode="section-check",
            subsection_id="S01",
        )
        q_spurious = [
            q
            for q in build_questions(doc_spurious, include_multimodal=False)
            if q.template_id in ("P_missing_paragraph_break", "P_spurious_paragraph_break")
        ]
        where_p = next(
            b for b in doc_spurious.blocks if b.kind == "P" and "depends only on the dimension" in b.text
        )
        assert f"{where_p.block_id}__P_spurious_paragraph_break" in {q.key for q in q_spurious}
        rep_spurious = evaluate_document(doc_spurious, decision_client=client, questions=q_spurious)
        spurious_ans = rep_spurious.raw_answers[f"{where_p.block_id}__P_spurious_paragraph_break"]
        assert spurious_ans.noul is not None and spurious_ans.noul >= 0.70, (
            f"Expected P_spurious_paragraph_break to trigger on detached 'where C > 0' clause, got {spurious_ans}"
        )
        assert any(
            d.block_id == where_p.block_id and d.template_id == "P_spurious_paragraph_break"
            for d in rep_spurious.defects
        )

        # (iii) Clean well-segmented prose and proof -> passes BOTH templates with zero defects!
        doc_clean = parse_typst_text(
            LIVE_CLEAN_PROSE_TYP,
            target_path="live_clean.typ",
            mode="section-check",
            subsection_id="S01",
        )
        q_clean = [
            q
            for q in build_questions(doc_clean, include_multimodal=False)
            if q.template_id in ("P_missing_paragraph_break", "P_spurious_paragraph_break")
        ]
        assert {q.template_id for q in q_clean} == {
            "P_missing_paragraph_break",
            "P_spurious_paragraph_break",
        }
        rep_clean = evaluate_document(doc_clean, decision_client=client, questions=q_clean)
        assert rep_clean.defects == [], (
            f"Expected clean well-segmented prose to pass both paragraph-boundary checks, got defects: {rep_clean.defects}"
        )
        assert rep_clean.passed is True
