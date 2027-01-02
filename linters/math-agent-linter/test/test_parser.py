"""Comprehensive unit and real-corpus smoke tests for math_agent_linter.parser."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from math_agent_linter.parser import (
    build_tagged_text,
    compute_quantitative_signals,
    extract_blocks,
    extract_glossary_summary,
    parse_typst_file,
    parse_typst_text,
)

PDE_ROOT = Path(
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
FILE_3_3 = PDE_ROOT / "chapter 3" / "3.3.typ"
FILE_3_4 = PDE_ROOT / "chapter 3" / "3.4.typ"
FILE_3_6 = PDE_ROOT / "chapter 3" / "3.6.typ"
FILE_4_1 = (
    Path(__file__).resolve().parent
    / "benchmark"
    / "fixtures"
    / "4.1_original_negative.typ"
)


# ---------------------------------------------------------------------------
# Synthetic structural edge cases
# ---------------------------------------------------------------------------


def test_nested_brackets_math_strings_and_annot_inside_display_eq() -> None:
    """Display math with embedded #annot[... $Omega$ ...], #footnote[... $x$ ...], and f^("#")."""
    src = """#import "@preview/mannot:0.4.0": *

#local-tag-scope(s => [
== Method of images

#paragraph_tab
Reflect the source across the plane to obtain the image potential below.
#local-scope-annotations(m => [
  #block(breakable: false)[
  $
    V(x) := f^("#")(x)
      + mark(C(x-z), tag: #(m.tag)("real"))
      - mark(C(x-z^(*)), tag: #(m.tag)("image")).
      #dots_space #footnote[Here $C(r) = 1/(4pi|r|)$ satisfies $-Delta C = delta_(0)$.]
    #annot((m.tag)("real"), pos: top)[source in $Omega$]
    #annot((m.tag)("image"), pos: bottom)[source outside $Omega$]
  $ #(s.tag)("image-potential")
  ]
], parent: s, name: "electrostatic-sources")
This potential vanishes on the boundary plane and decays at infinity.
])
"""
    doc = parse_typst_text(src)
    e_blocks = [b for b in doc.blocks if b.kind == "E"]
    v_blocks = [b for b in doc.blocks if b.kind == "V"]

    assert len(e_blocks) == 1
    eq = e_blocks[0]
    assert eq.block_id == "E01"
    assert eq.subsection_id == "S00"
    assert eq.metadata["has_mannot"] is True
    assert eq.metadata["tag"] == "image-potential"
    assert 'f^("#")(x)' in eq.text
    assert "#annot((m.tag)(\"image\")" in eq.text
    assert "Reflect the source" in eq.metadata["prev_sentence"]
    assert "vanishes on the boundary" in eq.metadata["next_sentence"]

    assert len(v_blocks) == 1
    vis = v_blocks[0]
    assert vis.metadata["visual_kind"] == "local-scope-annotations"
    assert vis.metadata["has_annot"] is True
    assert vis.metadata["name"] == "electrostatic-sources"

    # Package import "@preview/mannot:0.4.0" must NOT be mistaken for a @label ref
    assert doc.references == []


def test_theorem_proof_pairing_and_standalone_proof() -> None:
    """Immediately following #proof[...] pairs into [B..]; separated #proof[...] stays its own [B..]."""
    src = """== Demo section

=== First subsection

#definition(title: [Nested [bracket] title])[
Let $u in L^(2)$ be a measurable function with finite norm.
] #(s.tag)("def-l2")

#proposition(title: "Paired proposition")[
Every smooth compactly supported function lies in $L^(2)$.
] #(s.tag)("prop-paired")
#proof[
Integrate $|f(x)|^(2)$ over the compact support $K$:
$
  integral_(K) |f(x)|^(2) thin d x <= |K| norm(f)_(infinity)^(2) < infinity.
$
Thus the squared norm is finite.
]

#theorem(title: "Bridged theorem") <thm-bridged>[
The operator $T$ is bounded on $L^(2)$.
]

#paragraph_tab
Before giving the proof, let's note that the bridge paragraph separates statement and proof.

#proof[
Apply Plancherel's theorem to estimate the operator norm directly on the Fourier side.
]
"""
    # Note: Typst puts label after ']', test standard syntax for bridged theorem too
    src_fixed = src.replace(
        '#theorem(title: "Bridged theorem") <thm-bridged>[\nThe operator $T$ is bounded on $L^(2)$.\n]',
        '#theorem(title: "Bridged theorem")[\nThe operator $T$ is bounded on $L^(2)$.\n] <thm-bridged>',
    )
    doc = parse_typst_text(src_fixed)
    b_blocks = [b for b in doc.blocks if b.kind == "B"]
    assert len(b_blocks) == 4

    assert b_blocks[0].metadata["block_type"] == "definition"
    assert b_blocks[0].metadata["title"] == "Nested [bracket] title"
    assert b_blocks[0].metadata["has_proof"] is False
    assert b_blocks[0].metadata["tag"] == "def-l2"

    assert b_blocks[1].metadata["block_type"] == "proposition"
    assert b_blocks[1].metadata["has_proof"] is True
    assert b_blocks[1].metadata["proof_line_start"] > b_blocks[1].metadata["statement_line_end"]

    assert b_blocks[2].metadata["block_type"] == "theorem"
    assert b_blocks[2].metadata["has_proof"] is False
    assert b_blocks[2].metadata["tag"] == "thm-bridged"

    assert b_blocks[3].metadata["block_type"] == "proof"
    assert b_blocks[3].metadata["has_proof"] is True

    # Display equation inside paired proof is also extracted
    e_blocks = [b for b in doc.blocks if b.kind == "E"]
    assert len(e_blocks) == 1
    assert e_blocks[0].metadata["in_proof"] is True


def test_single_line_display_vs_inline_math_and_flowbox_arrow() -> None:
    """Standalone `$ x = y $` is [E..], while inline `$x = y$` and `$arrow.b$` are not."""
    src = """== Visual and equation forms

#paragraph_tab
Inline math $a + b = c$ stays inside prose, while a standalone display equation follows:
$ a^(2) + b^(2) = c^(2). $ #(s.tag)("pythag")

#flowbox[
  $
    x + 1 = 2
  $

  $arrow.b$

  $
    x = 1.
  $
]

#figure(
  my-diagram(),
  caption: [A geometric diagram illustrating the reflection across $x = 0$.],
) #(s.tag)("geom-fig")
"""
    doc = parse_typst_text(src)
    e_blocks = [b for b in doc.blocks if b.kind == "E"]
    v_blocks = [b for b in doc.blocks if b.kind == "V"]

    # Should find pythag + two equations inside flowbox, NOT inline math or $arrow.b$
    assert len(e_blocks) == 3
    assert e_blocks[0].metadata["tag"] == "pythag"
    assert all("arrow.b" not in e.text for e in e_blocks)

    assert len(v_blocks) == 2
    assert v_blocks[0].metadata["visual_kind"] == "flowbox"
    assert v_blocks[1].metadata["visual_kind"] == "figure"
    assert "geometric diagram" in (v_blocks[1].metadata["caption"] or "")


def test_references_local_cross_file_bib_and_project_ref(tmp_path: Path) -> None:
    """Resolve #(s.ref), arbitrary (sk.ref), @label across files, .bib, and #project-ref."""
    # Create sibling project for #project-ref("complex-analysis", <thm-max>)
    sibling_dir = tmp_path / "Complex_analysis"
    sibling_dir.mkdir()
    (sibling_dir / "harmonic.typ").write_text(
        '#theorem(title: "Maximum principle")[\nA harmonic function attains its maximum on the boundary.\n] <thm-max>\n',
        encoding="utf-8",
    )

    repo_dir = tmp_path / "My_PDE"
    repo_dir.mkdir()
    (repo_dir / "main.typ").write_text("// main\n", encoding="utf-8")
    (repo_dir / "references.bib").write_text(
        '@book{Stein,\n  title={Fourier Analysis},\n  author={Stein, E.M.},\n  year={2003}\n}\n',
        encoding="utf-8",
    )
    (repo_dir / "prev.typ").write_text(
        '#definition(title: "Fourier transform")[\n$hat(f)(xi) := integral f(x) e^(-i x dot xi) thin d x$.\n] <def-fourier>\n',
        encoding="utf-8",
    )

    target_file = repo_dir / "sec.typ"
    target_file.write_text(
        """#import "@preview/mannot:0.4.0": *

#local-tag-scope(sk => [
== Reference resolution test

#definition(title: "Local weight")[
Set $w(xi) := (1 + |xi|^(2))^(1/2)$.
] #(sk.tag)("local-weight")

#paragraph_tab
Using #(sk.ref)("local-weight") together with @def-fourier and @Stein, we also invoke #project-ref("complex-analysis", <thm-max>).
Email "test@example.com" in a string must not be matched.
])
""",
        encoding="utf-8",
    )

    doc = parse_typst_file(target_file)
    assert len(doc.references) == 4
    by_key = {r.target_key: r for r in doc.references}

    assert "local-weight" in by_key
    assert "w(xi)" in (by_key["local-weight"].target_excerpt or "")

    assert "def-fourier" in by_key
    assert "Fourier transform" in (by_key["def-fourier"].target_excerpt or "")

    assert "Stein" in by_key
    assert "Fourier Analysis" in (by_key["Stein"].target_excerpt or "")

    assert "complex-analysis:thm-max" in by_key
    assert "Maximum principle" in (
        by_key["complex-analysis:thm-max"].target_excerpt or ""
    )

    # Verify tagged_text includes inline [R01] markers and [Target_R01] appendix
    assert "[R01]" in doc.tagged_text
    assert "[Target_R01]" in doc.tagged_text
    assert "[Target_R04]" in doc.tagged_text


@pytest.mark.parametrize("include_offsets", [False, True])
@pytest.mark.parametrize("math", ["", " $ a\n= b $"])
def test_same_line_statements_and_proofs_have_distinct_owners(include_offsets, math):
    text = (f'#lemma[First.{math}] #proof[First proof.{math}] '
            f'#lemma[Second.{math}] #proof[Second proof.{math}]')
    blocks = extract_blocks(text, include_offsets=include_offsets)
    statements = [b for b in blocks if b.kind == "B"]
    paragraphs = [p for p in blocks if p.kind == "P"]
    equations = [e for e in blocks if e.kind == "E"]
    assert (len(statements), len(paragraphs), len(equations)) == (2, 4, 4 if math else 0)
    for idx, stmt in enumerate(statements):
        typed, proof = paragraphs[2 * idx:2 * idx + 2]
        assert stmt.metadata["statement_paragraph_ids"] == [typed.block_id]
        assert stmt.metadata["proof_paragraph_ids"] == [proof.block_id]
        assert proof.metadata["proof_paragraph_count"] == 1
        for para in (typed, proof):
            assert para.metadata["parent_block_id"] == stmt.block_id
            assert ("start_offset" in para.metadata) == include_offsets
        for para, equation in zip((typed, proof), equations[2 * idx:2 * idx + 2]):
            assert equation.metadata["parent_block_id"] == stmt.block_id
            assert equation.metadata["parent_paragraph_id"] == para.block_id
            assert para.metadata["equation_ids"] == [equation.block_id]
    doc = parse_typst_text(text, target_path="inline.typ", mode="reader-check")
    assert [p.metadata["parent_block_id"] for p in doc.blocks if p.kind == "P"] == ["B01", "B02"]


def test_scoped_tags_shadow_and_restore_without_aliasing_global_labels(tmp_path):
    source = """#local-tag-scope(s => [
#lemma[First statement.] #(s.tag)("step")
#(s.ref)("step")
// #local-tag-scope(s => [ inert
#local-tag-scope(s => [
#lemma[Inner statement.] #(s.tag)("step")
#(s.ref)("step")
])
#(s.ref)("step")
#local-tag-scope(t => [
#lemma[Other variable.] #(t.tag)("step")
#(t.ref)("step") #(s.ref)("step")
])
])
#local-tag-scope(s => [
#lemma[Second statement.] #(s.tag)("step")
#(s.ref)("step")
])
#lemma[Global statement.] <step>
@step #(s.ref)("step")
"""
    doc = parse_typst_text(source, target_path=str(tmp_path / "reference.typ"), mode="document-check")
    expected = ["First statement", "Inner statement", "First statement", "Other variable",
                "First statement", "Second statement", "Global statement", None]
    assert len(doc.references) == len(expected)
    for ref, value in zip(doc.references, expected):
        assert ref.target_key == "step"
        if value is None:
            assert ref.target_excerpt is None
        else:
            assert value in ref.target_excerpt
            assert not any(x in ref.target_excerpt for x in expected if x and x != value)


def test_long_local_statements_retain_hypotheses_and_conclusions_by_scope(tmp_path):
    def tagged(name, proof):
        return (
            "#local-tag-scope(s => [\n"
            f"#theorem[\nAssume {name} applies.\n"
            + "Intermediate calculation.\n" * 96
            + f"Therefore {name} holds.\n"
            + '] #(s.tag)("same")\n'
            + ("#proof[Proof detail excluded.]\n" if proof else "")
            + 'Apply #(s.ref)("same").\n])\n'
        )

    source = tagged("first", True) + tagged("second", False) + '@same\n'
    doc = parse_typst_text(source, target_path=str(tmp_path / "long.typ"), mode="document-check")
    assert len(doc.references) == 3
    for ref, name, other in zip(doc.references, ("first", "second"), ("second", "first")):
        assert f"Assume {name} applies." in ref.target_excerpt
        assert f"Therefore {name} holds." in ref.target_excerpt
        assert "Proof detail" not in ref.target_excerpt
        assert other not in ref.target_excerpt
    assert doc.references[-1].target_excerpt is None


def test_duplicate_local_tag_and_unrelated_variable_stay_unresolved(tmp_path):
    source = """#local-tag-scope(s => [
#lemma[First.] #(s.tag)("step")
#lemma[Another.] #(s.tag)("step")
#(s.ref)("step") #(unrelated.ref)("step") @step
])
"""
    doc = parse_typst_text(source, target_path=str(tmp_path / "reference.typ"), mode="document-check")
    assert [r.target_excerpt for r in doc.references] == [None, None, None]


@pytest.mark.parametrize("sibling_exists", [True, False])
def test_external_project_never_uses_current_project_label(tmp_path, sibling_exists):
    project = tmp_path / "current-book"
    project.mkdir()
    if sibling_exists:
        sibling = tmp_path / "other-book"
        sibling.mkdir()
        (sibling / "main.typ").write_text("#lemma[External.] <other>\n")
    target = project / "main.typ"
    target.write_text('#lemma[Local only.] <same>\n#project-ref("other-book", <same>) @same\n')
    doc = parse_typst_file(target, mode="document-check", repo_root=project)
    foreign, local = doc.references
    assert foreign.target_key == "other-book:same"
    assert foreign.target_excerpt is None
    assert "Local only" in local.target_excerpt
    from math_agent_linter.engine import DecisionClient, MockGenAIClient, evaluate_document
    mock = MockGenAIClient(overrides={
        "R01__R_supports_claim": {"type": "noul", "noul": 0.05, "confidence": 0.95}
    })
    report = evaluate_document(doc, decision_client=DecisionClient(client=mock))
    assert report.tier1_math_gate_passed
    assert any(f["block_id"] == "R01" and "unresolved" in f["reason"]
               for f in report.low_confidence_review_flags)


def test_project_ref_requires_angle_label_and_resolves_catalog_slug(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`#project-ref` rejects string second args (matching typst-linter) and resolves catalog slugs like `pde`."""
    from math_agent_linter.parser.references import _load_project_catalog_titles

    catalog = tmp_path / ".local/share/typst/packages/local/project-references/0.1.0/projects.json"
    catalog.parent.mkdir(parents=True)
    catalog.write_text('{"projects":{"pde":{"title":"Partial Differential Equations"}}}',
                       encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    sib_pde = tmp_path / "Partial_Differential_Equations"
    sib_pde.mkdir()
    (sib_pde / "ch1.typ").write_text(
        '#lemma(title: "Zero acceleration")[\n$u\'\'(t) = 0$.\n] <zero_acceleration>\n',
        encoding="utf-8",
    )

    consumer_dir = tmp_path / "Consumer_Notes"
    consumer_dir.mkdir()
    (consumer_dir / "main.typ").write_text("// main\n", encoding="utf-8")
    sec_file = consumer_dir / "sec.typ"
    sec_file.write_text(
        """== Cross-project reference contract

#paragraph_tab
Valid angle-bracket call #project-ref("pde", <zero_acceleration>) is resolved, whereas invalid string-label call #project-ref("pde", "zero_acceleration") is ignored.
""",
        encoding="utf-8",
    )

    _load_project_catalog_titles.cache_clear()
    try:
        doc = parse_typst_file(sec_file)
    finally:
        _load_project_catalog_titles.cache_clear()
    assert len(doc.references) == 1
    assert doc.references[0].target_key == "pde:zero_acceleration"
    assert "Zero acceleration" in (doc.references[0].target_excerpt or "")


def test_section_check_mode_glossary_and_filtering() -> None:
    """section-check filters blocks/refs to target subsection and builds prior glossary."""
    src = """== Main Topic

=== First part

#definition(title: "Sobolev weight")[
For real $s$, the *Sobolev weight* is $w_(s)(xi) := (1+|xi|^(2))^(s/2)$.
] #(s.tag)("wt")

#paragraph_tab
This subsection establishes the basic weight notation before we differentiate it.

=== Second part

#paragraph_tab
Recalling the weight #(s.ref)("wt"), we now compute its derivatives carefully.
$
  partial_(j) w_(s)(xi) = s xi_(j) (1+|xi|^(2))^(s/2 - 1).
$
This derivative preserves polynomial growth at infinity.
"""
    sec = parse_typst_text(src, mode="section-check", subsection_id="S02")
    assert sec.mode == "section-check"
    assert all(b.subsection_id == "S02" for b in sec.blocks)
    assert all(r.subsection_id == "S02" for r in sec.references)
    # Local ref to S01 target STILL resolves!
    assert len(sec.references) == 1
    assert sec.references[0].target_key == "wt"
    assert "Sobolev weight" in (sec.references[0].target_excerpt or "")

    # Glossary summary extracted from prior subsection S01
    assert "Sobolev weight" in sec.glossary_summary
    assert "w_(s)(xi)" in sec.glossary_summary
    assert "=== PRIOR SUBSECTIONS GLOSSARY ===" in sec.tagged_text
    assert "[S02]" in sec.tagged_text
    assert "[S01]" not in sec.tagged_text

    # Default subsection_id=None selects last subsection (S02)
    sec_default = parse_typst_text(src, mode="section-check")
    assert [b.block_id for b in sec_default.blocks if b.kind == "S"] == ["S02"]

    # Invalid subsection raises ValueError
    with pytest.raises(ValueError, match="not found"):
        parse_typst_text(src, mode="section-check", subsection_id="S99")


def test_density_signals_synthetic_balanced_vs_collapsed() -> None:
    """Synthetic balanced document has no warning; tail-collapsed document triggers warning."""
    rich_sub = """
#paragraph_tab
First we motivate why the naive boundary condition fails for the free-space operator.
We check how the singularity interacts with the reflection plane across all dimensions.
The candidate construction splits the integral into positive and negative half-spaces.
Each step preserves smoothness up to the boundary and keeps the initial datum fixed.
We verify decay at infinity using an explicit comparison function before concluding.
Next we compare the spatial kernel with its spectral expansion in Fourier modes.
The two representations illuminate complementary asymptotic regimes of the solution.
For small times, the reflected Gaussian sum converges rapidly with only a few images.
For large times, the spectral series decays exponentially in the squared frequencies.
Both perspectives agree pointwise by uniqueness of bounded classical solutions.

#figure(demo-diagram(), caption: [Geometric illustration of the reflected images.])

#proposition(title: "Detailed result")[
The constructed kernel solves the boundary value problem uniquely.
]
#proof[
Step one checks the differential equation directly on the open half-space.
Step two verifies the odd symmetry under reflection across the boundary wall.
Step three confirms that every derivative converges uniformly on compact strips.
Step four recovers the initial datum via the approximate identity property.
Step five applies the comparison principle to rule out distinct bounded solutions.
Step six introduces a quadratic barrier to control the behavior at spatial infinity.
Step seven adds a linear time correction so the heat operator stays strictly negative.
Step eight lets the barrier parameter tend to zero to conclude $v = 0$.
Step nine repeats the same argument for $-v$ to finish the uniqueness proof.
Step ten summarizes why the extension method produces the unique physical solution.
Step eleven notes that regularity follows from smoothing of the Gaussian kernel.
Step twelve records the uniform $L^(infinity)$ bound from unit Gaussian mass.
Step thirteen checks continuity up to the boundary face at every positive time.
Step fourteen verifies compatibility of the boundary and initial conditions.
Step fifteen closes the argument with no omitted intermediate estimates.
Step sixteen checks the endpoint limit as time approaches zero from above.
Step seventeen verifies positivity of the heat kernel on the interior domain.
Step eighteen confirms symmetry in the source and observer coordinates.
Step nineteen checks the semigroup property via Chapman-Kolmogorov composition.
Step twenty concludes the proof completely.
]
"""
    collapsed_sub = """
#proposition(title: "Terse proposition one")[
Boundedness holds for all $s > n/2$.
]
#proof[
Apply Cauchy-Schwarz and polar coordinates; the tail converges.
]

#proposition(title: "Terse proposition two")[
Hölder regularity follows for $s = n/2 + alpha$.
]
#proof[
Split the frequency integral at $rho^(-1)$ and integrate.
]
"""

    balanced_doc = (
        "== Balanced\n\n=== Part 1\n"
        + rich_sub
        + "\n=== Part 2\n"
        + rich_sub
    )
    collapsed_doc = (
        "== Collapsed\n\n=== Part 1\n"
        + rich_sub
        + "\n=== Part 2\n"
        + collapsed_sub
    )

    bal_blocks = extract_blocks(balanced_doc)
    bal_sig = compute_quantitative_signals(balanced_doc, bal_blocks)
    assert bal_sig.subsection_density_ratio_tail_vs_head == pytest.approx(1.0, abs=0.05)
    assert bal_sig.tail_collapse_warning is False

    col_blocks = extract_blocks(collapsed_doc)
    col_sig = compute_quantitative_signals(collapsed_doc, col_blocks)
    assert col_sig.subsection_density_ratio_tail_vs_head is not None
    assert col_sig.subsection_density_ratio_tail_vs_head < 0.5
    assert col_sig.tail_collapse_warning is True

    # Single-subsection document -> ratio is None, warning is False
    single_doc = "== Single\n\n=== Only part\n" + rich_sub
    single_sig = compute_quantitative_signals(single_doc, extract_blocks(single_doc))
    assert single_sig.subsection_density_ratio_tail_vs_head is None
    assert single_sig.tail_collapse_warning is False


# ---------------------------------------------------------------------------
# Real PDE corpus smoke tests
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not FILE_4_1.exists(), reason="Real PDE corpus not available")
def test_real_4_1_captures_known_defect_spans_and_tail_collapse() -> None:
    """4.1.typ: lines 87-93 & 230-234 captured in [E..], trivial mannot in [V..], tail collapse True."""
    doc = parse_typst_file(FILE_4_1, repo_root=PDE_ROOT)

    s_ids = [b.block_id for b in doc.blocks if b.kind == "S"]
    assert s_ids == ["S00", "S01", "S02", "S03", "S04"]

    e_blocks = [b for b in doc.blocks if b.kind == "E"]
    # Verify lines 87-93 are captured by an [E..] span with post-equation deixis sentence
    e_87_93 = [b for b in e_blocks if b.line_start <= 87 and b.line_end >= 93]
    assert len(e_87_93) == 1
    assert "two terms in the second derivative" in e_87_93[0].metadata["next_sentence"].lower()

    # Verify lines 230-234 are captured by an [E..] span with post-equation deixis sentence
    e_230_234 = [b for b in e_blocks if b.line_start <= 230 and b.line_end >= 234]
    assert len(e_230_234) == 1
    assert "first term accounts for" in e_230_234[0].metadata["next_sentence"].lower()

    # Verify line 25 deixis is also covered by E01
    e_25 = [b for b in e_blocks if b.line_start <= 25 <= b.line_end]
    assert len(e_25) == 1

    # Verify V01 captures the mannot block at lines 36-46
    v_blocks = [b for b in doc.blocks if b.kind == "V"]
    assert len(v_blocks) == 1
    assert v_blocks[0].line_start <= 38 and v_blocks[0].line_end >= 44
    assert v_blocks[0].metadata["visual_kind"] == "local-scope-annotations"
    assert v_blocks[0].metadata["has_annot"] is True

    # The fixture contains both local and external references.
    assert len(doc.references) >= 25

    # Tail collapse warning MUST trigger on 4.1.typ
    qs = doc.quantitative_signals
    assert qs.subsection_density_ratio_tail_vs_head is not None
    assert qs.subsection_density_ratio_tail_vs_head < 0.75
    assert qs.tail_collapse_warning is True

    # Verify section-check on S03 produces prior glossary and S03-only blocks
    sec = parse_typst_file(FILE_4_1, mode="section-check", subsection_id="S03", repo_root=PDE_ROOT)
    assert all(b.subsection_id == "S03" for b in sec.blocks)
    assert "Sobolev space of real order" in sec.glossary_summary


@pytest.mark.skipif(not FILE_3_4.is_file(), reason="Cross-file and bibliography references need the PDE corpus")
def test_real_4_1_resolves_all_local_external_and_bib_references() -> None:
    doc = parse_typst_file(FILE_4_1, repo_root=PDE_ROOT)
    assert len(doc.references) >= 25
    resolved_count = sum(1 for r in doc.references if r.target_excerpt)
    assert resolved_count == len(doc.references)


@pytest.mark.skipif(not FILE_3_6.exists(), reason="Real PDE corpus not available")
def test_real_3_6_gold_no_tail_collapse_and_full_resolution() -> None:
    """3.6.typ: Gold Positive extracts rich visuals/blocks/refs and does NOT trigger tail collapse."""
    doc = parse_typst_file(FILE_3_6)

    s_ids = [b.block_id for b in doc.blocks if b.kind == "S"]
    assert s_ids == ["S00", "S01", "S02", "S03"]

    v_blocks = [b for b in doc.blocks if b.kind == "V"]
    visual_kinds = {b.metadata["visual_kind"] for b in v_blocks}
    assert {"figure", "flowbox", "local-scope-annotations"}.issubset(visual_kinds)

    # All references (including #project-ref to complex-analysis / fourier-analysis) resolve
    assert len(doc.references) >= 90
    resolved_count = sum(1 for r in doc.references if r.target_excerpt)
    assert resolved_count == len(doc.references)

    # Tail collapse warning MUST NOT trigger on Gold 3.6.typ
    qs = doc.quantitative_signals
    assert qs.subsection_density_ratio_tail_vs_head is not None
    assert qs.tail_collapse_warning is False


@pytest.mark.skipif(
    not (FILE_3_3.exists() and FILE_3_4.exists()),
    reason="Real PDE corpus not available",
)
def test_real_3_3_and_3_4_gold_parse_cleanly() -> None:
    """3.3.typ (document-wide local-scope-annotations) and 3.4.typ (mannot-scope) parse cleanly."""
    doc33 = parse_typst_file(FILE_3_3)
    assert len([b for b in doc33.blocks if b.kind == "S"]) == 7
    assert len([b for b in doc33.blocks if b.kind == "B"]) >= 20
    assert doc33.quantitative_signals.tail_collapse_warning is False

    doc34 = parse_typst_file(FILE_3_4)
    assert len([b for b in doc34.blocks if b.kind == "S"]) == 5
    assert any(
        b.kind == "V" and b.metadata["visual_kind"] == "mannot-scope"
        for b in doc34.blocks
    )
    assert doc34.quantitative_signals.tail_collapse_warning is False


def test_reader_check_isolates_paragraph_tab_subproofs_and_context() -> None:
    """reader-check evaluates all paragraphs inside #proof[...] by default while keeping enclosing context."""
    fixtures_dir = Path(__file__).resolve().parent / "reader_check_fixtures"
    comp_file = fixtures_dir / "completeness_compressed.typ"

    # Full parsed blocks link proof paragraphs and equations to enclosing [B]
    full_doc = parse_typst_file(comp_file, mode="document-check")
    proof_b = next(b for b in full_doc.blocks if b.kind == "B" and b.metadata.get("has_proof"))
    assert len(proof_b.metadata["proof_paragraph_ids"]) == 3

    # Default reader-check selects all 3 proof paragraphs (opening + 2 #paragraph_tab sub-proofs)
    rdr = parse_typst_file(comp_file, mode="reader-check", subsection_id="S01")
    p_blocks = [b for b in rdr.blocks if b.kind == "P"]
    e_blocks = [b for b in rdr.blocks if b.kind == "E"]
    assert len(p_blocks) == 3
    assert [p.metadata["after_paragraph_tab"] for p in p_blocks] == [False, True, True]
    assert all(p.metadata["parent_block_id"] == proof_b.block_id for p in p_blocks)
    assert len(e_blocks) == 3
    assert e_blocks[0].metadata["parent_paragraph_id"] == p_blocks[0].block_id
    assert all(e.metadata["parent_paragraph_id"] == p_blocks[2].block_id for e in e_blocks[1:])
    # Enclosing proposition statement and resolved #(s.ref) target are kept in tagged_text
    assert "Sobolev Hilbert structure" in rdr.tagged_text
    assert "[Target_R" in rdr.tagged_text

    # Line-scoped reader-check isolates ONLY the completeness paragraph
    rdr_scoped = parse_typst_file(comp_file, mode="reader-check", line_range=(25, 42))
    assert [b.kind for b in rdr_scoped.blocks].count("P") == 1
    assert [b.kind for b in rdr_scoped.blocks].count("E") == 2


@pytest.mark.skipif(
    not (PDE_ROOT / "chapter 4" / "4.1.typ").exists(),
    reason="Real PDE corpus 4.1.typ not available",
)
def test_real_4_1_reader_check_isolates_completeness_subproof() -> None:
    """Real chapter 4/4.1.typ isolates the completeness subproof paragraph + its 2 isometry transfer equations cleanly."""
    real_4_1 = PDE_ROOT / "chapter 4" / "4.1.typ"
    sec = parse_typst_file(
        real_4_1,
        mode="section-check",
        subsection_id="S01",
        repo_root=PDE_ROOT,
    )
    comp_p = next(
        b for b in sec.blocks if b.kind == "P" and "Next, we verify completeness." in b.text
    )
    rdr = parse_typst_file(
        real_4_1,
        mode="reader-check",
        subsection_id="S01",
        line_range=(comp_p.line_start, comp_p.line_end),
        repo_root=PDE_ROOT,
    )
    p_blocks = [b for b in rdr.blocks if b.kind == "P"]
    e_blocks = [b for b in rdr.blocks if b.kind == "E"]
    assert len(p_blocks) == 1
    assert "Next, we verify completeness." in p_blocks[0].text
    assert p_blocks[0].metadata["after_paragraph_tab"] is True
    assert p_blocks[0].metadata["parent_block_id"] is not None
    assert len(e_blocks) == 2
    assert all(e.metadata["parent_paragraph_id"] == p_blocks[0].block_id for e in e_blocks)
    # Enclosing proposition statement is included in tagged_text so model sees the Hilbert claim
    assert "Sobolev Hilbert structure and Schwartz density" in rdr.tagged_text
