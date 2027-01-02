"""Tests for project lexicon (`lexicon-check`), register templates, `B_definition_rationale`,
post-result transition checks in `reader-check`, Salsa cache invariance, and zero leakage.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

import pytest

_TEST_DIR = str(Path(__file__).resolve().parent)
if _TEST_DIR not in sys.path:
    sys.path.insert(0, _TEST_DIR)

from benchmark.splits import assert_zero_held_out_leakage
from math_agent_linter.catalog import TEMPLATES_BY_ID, build_questions, build_reader_questions
from math_agent_linter.cli import main as cli_main
from math_agent_linter.engine import DecisionClient, MockGenAIClient, evaluate_document
from math_agent_linter.engine.cache import DocumentDependencyIndex
from math_agent_linter.lexicon import (
    blank_non_prose_spans,
    check_lexicon_deterministically,
    load_project_lexicon,
    parse_simple_yaml,
)
from math_agent_linter.parser import parse_typst_file, parse_typst_text


SAMPLE_LEXICON_YAML = """\
# Project lexicon fixture
avoid_terms:
  - pattern: "on the Fourier side"
    prefer: ["under the Fourier transform", "in the frequency variable"]
    reason: "Use explicit transform phrasing."
  - pattern: "Fourier side"
    prefer: ["frequency variable", "Fourier transform side"]
    reason: "Use explicit transform phrasing."
  - pattern: "by standard yoga"
    prefer: ["state the explicit mathematical mechanism"]

require_introduction:
  - term: "Fourier mode"
    intro_markers: ["#(s.ref)", "exponential mode", "orthonormal basis"]
    prefer: ["frequency component"]

preferred_terms:
  - canonical: "frequency variable"
    avoid_aliases: ["Fourier side"]

domain_notes:
  - "Reserve 'pull back' for geometric pullback."
"""


def test_parse_simple_yaml_and_blank_non_prose_spans(tmp_path: Path) -> None:
    parsed = parse_simple_yaml(SAMPLE_LEXICON_YAML)
    assert len(parsed["avoid_terms"]) == 3
    assert parsed["avoid_terms"][0]["pattern"] == "on the Fourier side"
    assert parsed["avoid_terms"][0]["prefer"] == [
        "under the Fourier transform",
        "in the frequency variable",
    ]
    assert parsed["require_introduction"][0]["term"] == "Fourier mode"
    assert parsed["preferred_terms"][0]["canonical"] == "frequency variable"
    assert parsed["domain_notes"] == ["Reserve 'pull back' for geometric pullback."]

    typ_src = (
        "== Demo\n\n=== Setup\n\n"
        "// on the Fourier side in a comment\n"
        "$ \"on the Fourier side\" + Fourier_side $\n"
        "See @on-the-fourier-side and #(s.ref)(\"on-the-fourier-side\").\n"
        "On the Fourier side, the operator multiplies by $xi$.\n"
        "On a standalone Fourier side remark, the weights decay.\n"
    )
    blanked = blank_non_prose_spans(typ_src)
    assert len(blanked) == len(typ_src)
    assert blanked.count("\n") == typ_src.count("\n")
    assert "comment" not in blanked
    assert "Fourier_side" not in blanked
    assert "@on-the-fourier-side" not in blanked
    assert "On the Fourier side" in blanked

    lex_path = tmp_path / "lexicon.yaml"
    lex_path.write_text(SAMPLE_LEXICON_YAML, encoding="utf-8")
    lex = load_project_lexicon(lex_path)
    defects = check_lexicon_deterministically(typ_src, lex)
    assert len(defects) == 2
    assert defects[0].template_id == "L_avoided_register_term"
    assert defects[0].line_start == 8
    assert "under the Fourier transform" in defects[0].prescription
    assert defects[1].template_id == "L_avoided_register_term"
    assert defects[1].line_start == 9
    assert "frequency variable" in defects[1].prescription


@pytest.mark.parametrize("hidden", [
    "// *Fourier mode* will be introduced later.",
    "// An exponential mode was not defined.",
    '/* outer /* inner */ #(s.ref)("basis") */',
    '/* #definition(title: "Fourier mode")[Example.] */',
    chr(96) + "orthonormal basis" + chr(96),
    "$ \"exponential mode\" $",
])
def test_invisible_introduction_markers_do_not_license_a_term(tmp_path, hidden):
    path = tmp_path / "lexicon.yaml"
    path.write_text(SAMPLE_LEXICON_YAML)
    lex = load_project_lexicon(path)
    sentence = "Each Fourier mode decays rapidly."
    for text, line in ((hidden + "\n" + sentence, 2), (sentence + "\n" + hidden, 1)):
        defects = check_lexicon_deterministically(text, lex)
        assert [(d.template_id, d.line_start) for d in defects] == [("L_unintroduced_term", line)]


def test_nested_comment_is_invisible_to_lexicon_checks(tmp_path):
    path = tmp_path / "lexicon.yaml"
    path.write_text(SAMPLE_LEXICON_YAML)
    lex = load_project_lexicon(path)
    text = "/* note /* inner */ on the Fourier side */\nWe proceed by standard yoga."
    defects = check_lexicon_deterministically(text, lex)
    assert [d.line_start for d in defects] == [2]


def test_require_introduction_grounded_vs_ungrounded(tmp_path: Path) -> None:
    lex_path = tmp_path / "lexicon.yaml"
    lex_path.write_text(SAMPLE_LEXICON_YAML, encoding="utf-8")
    lex = load_project_lexicon(lex_path)

    ungrounded = (
        "== Spectral Note\n\n=== Expansion\n\n"
        "#paragraph_tab\n"
        "Each Fourier mode decays rapidly.\n"
    )
    d_bad = check_lexicon_deterministically(ungrounded, lex)
    assert len(d_bad) == 1
    assert d_bad[0].template_id == "L_unintroduced_term"
    assert d_bad[0].line_start == 6

    grounded_emph = (
        "== Spectral Note\n\n=== Expansion\n\n"
        "#paragraph_tab\n"
        "We define a *Fourier mode* to be $e^(i m dot x)$. Each Fourier mode is smooth.\n"
    )
    assert check_lexicon_deterministically(grounded_emph, lex) == []

    grounded_ref = (
        "== Spectral Note\n\n=== Expansion\n\n"
        "#paragraph_tab\n"
        "By the series in #(s.ref)(\"basis\"), each Fourier mode is normalized.\n"
    )
    assert check_lexicon_deterministically(grounded_ref, lex) == []


def test_cli_lexicon_check_and_score_document_blocking(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "book"
    (repo / "rules").mkdir(parents=True)
    (repo / "chapter 1").mkdir(parents=True)
    (repo / "main.typ").write_text('#include "chapter 1/sec.typ"\n', encoding="utf-8")
    (repo / "rules" / "lexicon.yaml").write_text(SAMPLE_LEXICON_YAML, encoding="utf-8")

    bad_typ = repo / "chapter 1" / "sec.typ"
    bad_typ.write_text(
        "== Demo\n\n=== Sub\n\n"
        "#paragraph_tab\n"
        "On the Fourier side, differentiation multiplies by a polynomial.\n",
        encoding="utf-8",
    )

    rc_bad = cli_main(["lexicon-check", str(bad_typ), "--repo-root", str(repo), "--json"])
    assert rc_bad == 1
    out_bad = json.loads(capsys.readouterr().out)
    assert out_bad["passed"] is False
    assert out_bad["defect_count"] == 1
    assert out_bad["defects"][0]["template_id"] == "L_avoided_register_term"

    # section-check evaluation blocks via deterministic_defects even if mock LLM answers pass!
    parsed = parse_typst_file(bad_typ, mode="section-check", subsection_id="S01", repo_root=repo)
    assert len(parsed.deterministic_defects) == 1
    assert "Avoided register phrases" in parsed.lexicon_summary
    rep = evaluate_document(parsed, decision_client=DecisionClient(client=MockGenAIClient()))
    assert rep.passed is False
    assert any(d.template_id == "L_avoided_register_term" for d in rep.defects)

    # Missing explicit --lexicon returns exit code 2
    rc_missing = cli_main(
        ["lexicon-check", str(bad_typ), "--lexicon", str(tmp_path / "nope.yaml")]
    )
    assert rc_missing == 2
    _ = capsys.readouterr()

    # Clean file exits 0
    good_typ = repo / "chapter 1" / "good.typ"
    good_typ.write_text(
        "== Demo\n\n=== Sub\n\n"
        "#paragraph_tab\n"
        "Under the Fourier transform, differentiation multiplies by a polynomial.\n",
        encoding="utf-8",
    )
    rc_ok = cli_main(["lexicon-check", str(good_typ), "--repo-root", str(repo), "--json"])
    assert rc_ok == 0
    out_ok = json.loads(capsys.readouterr().out)
    assert out_ok["passed"] is True
    assert out_ok["defect_count"] == 0


def test_b_definition_rationale_and_reader_check_post_result_transitions() -> None:
    # 1. Definition-only subsection without #proof and without post-theorem transition -> 0 reader questions
    def_only = (
        "== Spaces\n\n=== Setup\n\n"
        "#paragraph_tab\n"
        "We motivate weighted spaces first.\n\n"
        "#definition(title: [Weighted space])[\n"
        "For $s in bb(R)$, define $W^(s) := {u in cal(S)^(*) : (1+|xi|^(2))^(s/2) hat(u) in L^(2)}$.\n"
        "]\n"
    )
    doc_def_sec = parse_typst_text(def_only, mode="section-check", subsection_id="S01")
    qs_def_sec = build_questions(doc_def_sec)
    assert any(q.template_id == "B_definition_rationale" for q in qs_def_sec)
    assert any(q.template_id == "P_register_shorthand" for q in qs_def_sec)
    assert not any(q.template_id == "B_proof_arc_coherence" for q in qs_def_sec)

    # 1b. Proof with < 3 paragraphs skips B_proof_arc_coherence; >= 3 paragraphs activates it!
    two_para_proof = (
        "== Spaces\n\n=== Short\n\n"
        "#lemma(title: [Two-step lemma])[\n"
        "Every element satisfies $x = x$.\n"
        "]\n"
        "#proof[\n"
        "First paragraph of the proof.\n\n"
        "#paragraph_tab\n"
        "Second paragraph of the proof.\n"
        "]\n"
    )
    qs_two = build_questions(parse_typst_text(two_para_proof, mode="section-check", subsection_id="S01"))
    assert not any(q.template_id == "B_proof_arc_coherence" for q in qs_two)

    three_para_proof = (
        "== Spaces\n\n=== Long\n\n"
        "#lemma(title: [Three-step lemma])[\n"
        "Every element satisfies $x = x$.\n"
        "]\n"
        "#proof[\n"
        "First paragraph of the proof.\n\n"
        "#paragraph_tab\n"
        "Second paragraph of the proof.\n\n"
        "#paragraph_tab\n"
        "Third paragraph of the proof.\n"
        "]\n"
    )
    qs_three = build_questions(parse_typst_text(three_para_proof, mode="section-check", subsection_id="S01"))
    assert any(q.template_id == "B_proof_arc_coherence" for q in qs_three)

    doc_def_rdr = parse_typst_text(def_only, mode="reader-check", subsection_id="S01")
    assert build_reader_questions(doc_def_rdr) == []

    # 1c. Post-definition paragraph introducing a displayed candidate pairing (>=20 words)
    # is selected as reader_transition_candidate and evaluated even if E_role=simple_definition
    def_with_candidate = (
        "== Spaces\n\n=== Duality\n\n"
        "#definition(title: [Dual space])[\n"
        "The dual space $X^(*)$ consists of all continuous linear functionals on $X$.\n"
        "]\n\n"
        "#paragraph_tab\n"
        "With the dual space fixed, we ask which tempered distributions represent continuous linear functionals under a single $s$-independent extension of the inner product. For $u in X^(s)$ and $v in X^(-s)$, consider the candidate pairing\n"
        "$\n"
        " chevron.l u, v chevron.r := integral hat(u) overline(hat(v)) thin d xi.\n"
        "$\n"
    )
    doc_def_cand = parse_typst_text(def_with_candidate, mode="reader-check", subsection_id="S01")
    cand_qs = build_reader_questions(doc_def_cand)
    cand_trans_qs = [q for q in cand_qs if q.template_id == "P_transition_motivation"]
    assert len(cand_trans_qs) == 1
    cand_pid = cand_trans_qs[0].block_id
    cand_eids = [b.block_id for b in doc_def_cand.blocks if b.kind == "E"]
    assert len(cand_eids) == 1
    cand_overrides: dict[str, Any] = {
        f"{cand_eids[0]}__E_role": {
            "type": "choice",
            "choice": "simple_definition",
            "probabilities": {"simple_definition": 0.95, "nontrivial_derivation": 0.03, "operator_transfer": 0.02},
            "confidence": 0.95,
        },
        f"{cand_pid}__P_transition_motivation": {
            "type": "noul",
            "noul": 0.91,
            "confidence": 0.93,
        },
    }
    cand_rep = evaluate_document(
        doc_def_cand,
        decision_client=DecisionClient(client=MockGenAIClient(overrides=cand_overrides)),
    )
    assert cand_rep.passed is False
    assert any(
        d.block_id == cand_pid and d.template_id == "P_transition_motivation"
        for d in cand_rep.defects
    )

    # 2. Proposition + proof followed by a non-proof transition paragraph -> picked up by reader-check!
    with_trans = (
        "== Spaces\n\n=== Duality\n\n"
        "#proposition(title: [Hilbert structure])[\n"
        "The space $X^(s)$ is a Hilbert space.\n"
        "] #(s.tag)(\"hilbert\")\n"
        "#proof[\n"
        "The map $T$ is an isometric isomorphism onto $L^(2)$.\n\n"
        "#paragraph_tab\n"
        "Because $L^(2)$ is complete, pulling limits back via $T^(-1)$ gives completeness of $X^(s)$.\n"
        "]\n\n"
        "#paragraph_tab\n"
        "Once a space is a Hilbert space, the natural next step is to ask which distributions represent its dual.\n"
    )
    doc_rdr = parse_typst_text(with_trans, mode="reader-check", subsection_id="S01")
    r_qs = build_reader_questions(doc_rdr)
    trans_qs = [q for q in r_qs if q.template_id == "P_transition_motivation"]
    assert len(trans_qs) == 1
    trans_bid = trans_qs[0].block_id

    overrides: dict[str, Any] = {
        f"{trans_bid}__P_transition_motivation": {
            "type": "noul",
            "noul": 0.92,
            "confidence": 0.95,
        }
    }
    rep = evaluate_document(
        doc_rdr, decision_client=DecisionClient(client=MockGenAIClient(overrides=overrides))
    )
    assert rep.passed is False
    assert any(
        d.block_id == trans_bid and d.template_id == "P_transition_motivation"
        for d in rep.defects
    )
    trans_rps = [rp for rp in rep.reader_paragraphs if rp["block_id"] == trans_bid]
    assert len(trans_rps) == 1
    assert trans_rps[0]["passed"] is False
    assert "transition_motivation" in trans_rps[0]["checks"]
    assert trans_rps[0]["checks"]["transition_motivation"] < 0.2

    # Proof paragraphs still keep strictly the 3 proof check keys
    proof_rps = [rp for rp in rep.reader_paragraphs if rp["block_id"] != trans_bid]
    assert len(proof_rps) == 2
    assert all(
        set(rp["checks"].keys())
        == {
            "opening_roadmap",
            "purpose_before_operation",
            "repeated_tool_contrast",
        }
        for rp in proof_rps
    )


def test_salsa_cache_invariance_for_lexicon_and_definition_next_p() -> None:
    src_a = (
        "== Demo\n\n=== Sub\n\n"
        "#paragraph_tab\n"
        "Motivation before the definition.\n\n"
        "#definition(title: [Space $X$])[\n"
        "Let $X$ be the space of square-integrable functions.\n"
        "]\n\n"
        "#paragraph_tab\n"
        "First explanation after definition.\n"
    )
    src_b = src_a.replace("First explanation after definition.", "Updated explanation after definition.")

    doc_a = parse_typst_text(src_a, mode="section-check", subsection_id="S01")
    doc_b = parse_typst_text(src_b, mode="section-check", subsection_id="S01")
    doc_a_lex = doc_a.model_copy(update={"lexicon_summary": "Avoided: 'Fourier side'"})

    qs_a = build_questions(doc_a)
    idx_a = DocumentDependencyIndex(doc_a)
    idx_b = DocumentDependencyIndex(doc_b)
    idx_lex = DocumentDependencyIndex(doc_a_lex)

    for q in qs_a:
        ka = idx_a.compute_key(q, model="gemini-decision-2")
        klex = idx_lex.compute_key(q, model="gemini-decision-2")
        if q.template_id == "P_register_shorthand":
            assert ka != klex
        else:
            assert ka == klex, f"lexicon_summary polluted cache key for {q.template_id}"

        if q.block_id in {b.block_id for b in doc_a.blocks if b.kind == "B"}:
            kb = idx_b.compute_key(q, model="gemini-decision-2")
            if q.template_id == "B_definition_rationale":
                assert ka != kb
            else:
                assert ka == kb, f"next_motivation_p polluted cache key for {q.template_id}"

    assert_zero_held_out_leakage()


def test_formulaic_purpose_staccato_blocks_when_three_or_more() -> None:
    staccato_src = (
        "== Demo\n\n=== Staccato\n\n"
        "#proposition(title: [Boundedness])[\n"
        "The map $T$ is bounded.\n"
        "]\n"
        "#proof[\n"
        "To express $T$ in frequencies, apply the transform. "
        "To verify integrability, bound the tail. "
        "To obtain the estimate, apply Cauchy-Schwarz.\n"
        "]\n"
    )
    doc_bad = parse_typst_text(staccato_src, mode="section-check", subsection_id="S01")
    assert any(
        d.template_id == "L_formulaic_purpose_staccato" for d in doc_bad.deterministic_defects
    )
    rep_bad = evaluate_document(doc_bad, decision_client=DecisionClient(client=MockGenAIClient()))
    assert rep_bad.passed is False
    assert any(d.template_id == "L_formulaic_purpose_staccato" for d in rep_bad.defects)

    varied_src = (
        "== Demo\n\n=== Natural\n\n"
        "#proposition(title: [Boundedness])[\n"
        "The map $T$ is bounded.\n"
        "]\n"
        "#proof[\n"
        "To express $T$ in frequencies, apply the transform. "
        "Because the tail decays, integrability follows immediately. "
        "To obtain the final estimate, apply Cauchy-Schwarz.\n"
        "]\n"
    )
    doc_ok = parse_typst_text(varied_src, mode="section-check", subsection_id="S01")
    assert not any(
        d.template_id == "L_formulaic_purpose_staccato" for d in doc_ok.deterministic_defects
    )
