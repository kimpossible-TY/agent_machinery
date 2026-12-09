"""Unit and real-corpus tests for structural blind-spot parser upgrades:
1. Post-theorem/proof transition metadata (`after_theorem_or_proof`, `preceding_block_id`, `preceding_block_type`).
2. Non-proof `[P]`-`[E]` parent linkage (`parent_paragraph_id`, `equation_ids`).
3. Discourse-role `reader-check` candidate selection (`reader_discourse_candidate`).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from math_agent_linter.parser import (
    extract_blocks,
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
REAL_4_1 = PDE_ROOT / "chapter 4" / "4.1.typ"
FIXTURE_4_1 = (
    Path(__file__).resolve().parent
    / "benchmark"
    / "fixtures"
    / "4.1_original_negative.typ"
)


# ---------------------------------------------------------------------------
# 1. Post-theorem/proof transition metadata
# ---------------------------------------------------------------------------


def test_after_theorem_or_proof_tracks_first_top_level_prose_per_subsection() -> None:
    """First top-level [P] after a closed [B] gets after_theorem_or_proof=True; resets across second [P] and ===."""
    src = """#local-tag-scope(s => [
== Structural Transitions

=== First subsection

#paragraph_tab
Opening prose before any theorem block should not be flagged as post-theorem.

#definition(title: "Weight function")[
For $s in bb(R)$, define $w_(s)(xi) := (1 + |xi|^(2))^(s/2)$.
] #(s.tag)("def-w")

#proposition(title: "Isometric isomorphism")[
The multiplier $Lambda^(s)$ maps $H^(s)$ isometrically onto $L^(2)$.
] #(s.tag)("prop-iso")
#proof[
By Plancherel's theorem, $norm(Lambda^(s) u)_(2) = norm(u)_(H^(s))$.

#paragraph_tab
Surjectivity follows by applying the inverse multiplier $Lambda^(-s)$.
]

#figure(demo-diagram(), caption: [Intervening figure before transition prose.])

#paragraph_tab
First prose paragraph after proposition and proof should inherit the proposition block.

#paragraph_tab
Second prose paragraph after the same block must have after_theorem_or_proof equal to False.

#theorem(title: "Bridged result")[
Every bounded linear functional on $L^(2)$ is represented by an inner product.
]

#paragraph_tab
Bridge paragraph immediately after a proof-less theorem still marks after_theorem_or_proof.

#proof[
Invoke Riesz representation directly on the Hilbert space.
]

#paragraph_tab
Prose right after a standalone proof block marks after_theorem_or_proof with block_type proof.

#note(title: "Closing remark")[
This note closes the first subsection right before the next heading.
]

=== Second subsection

#paragraph_tab
Opening prose of a new subsection must NOT inherit the note from the previous subsection.
])
"""
    blocks = extract_blocks(src)
    p_blocks = [b for b in blocks if b.kind == "P"]
    b_blocks = [b for b in blocks if b.kind == "B"]
    assert [b.metadata["block_type"] for b in b_blocks] == [
        "definition",
        "proposition",
        "theorem",
        "proof",
        "note",
    ]

    def find_p(substr: str):
        matches = [p for p in p_blocks if substr in p.text]
        assert len(matches) == 1, f"Expected 1 paragraph matching {substr!r}, got {len(matches)}"
        return matches[0]

    # Opening prose before any [B] -> False
    p_open = find_p("Opening prose before any theorem")
    assert p_open.metadata["after_theorem_or_proof"] is False
    assert "preceding_block_id" not in p_open.metadata

    # Statement and proof paragraphs -> always False
    for p in p_blocks:
        if p.metadata.get("in_proof") or p.metadata.get("in_statement"):
            assert p.metadata["after_theorem_or_proof"] is False

    # First prose after consecutive #definition + #proposition/#proof (with intervening #figure) -> True, linked to B02
    p_after_prop = find_p("First prose paragraph after proposition")
    assert p_after_prop.metadata["after_theorem_or_proof"] is True
    assert p_after_prop.metadata["preceding_block_id"] == b_blocks[1].block_id
    assert p_after_prop.metadata["preceding_block_type"] == "proposition"

    # Second prose after same block -> False
    p_second = find_p("Second prose paragraph after the same block")
    assert p_second.metadata["after_theorem_or_proof"] is False
    assert "preceding_block_id" not in p_second.metadata

    # Bridge paragraph immediately after proof-less #theorem -> True, linked to B03
    p_bridge = find_p("Bridge paragraph immediately after")
    assert p_bridge.metadata["after_theorem_or_proof"] is True
    assert p_bridge.metadata["preceding_block_id"] == b_blocks[2].block_id
    assert p_bridge.metadata["preceding_block_type"] == "theorem"

    # Prose immediately after standalone #proof -> True, linked to B04
    p_after_standalone_proof = find_p("Prose right after a standalone proof")
    assert p_after_standalone_proof.metadata["after_theorem_or_proof"] is True
    assert p_after_standalone_proof.metadata["preceding_block_id"] == b_blocks[3].block_id
    assert p_after_standalone_proof.metadata["preceding_block_type"] == "proof"

    # Opening prose of next subsection after #note at end of previous subsection -> False
    p_next_sub = find_p("Opening prose of a new subsection")
    assert p_next_sub.subsection_id == "S02"
    assert p_next_sub.metadata["after_theorem_or_proof"] is False
    assert "preceding_block_id" not in p_next_sub.metadata


# ---------------------------------------------------------------------------
# 2. Non-proof [P]-[E] linkage
# ---------------------------------------------------------------------------


def test_non_proof_parent_paragraph_and_equation_ids_linkage() -> None:
    """Non-proof prose [P] links both enclosed display equations and directly attached wrapper equations."""
    src = """#local-tag-scope(s => [
== Equation Linkage

=== Pairing and wrappers

#paragraph_tab
For $u in H^(s)$ and $v in H^(-s)$, define the distributional pairing by
$
  chevron.l u, v chevron.r := integral hat(u) overline(hat(v)) thin d xi.
$
Inserting reciprocal weights and applying Cauchy-Schwarz yields
$
  |chevron.l u, v chevron.r| <= norm(u)_(H^(s)) norm(v)_(H^(-s)).
$
Hence each $v in H^(-s)$ induces a bounded linear functional on $H^(s)$.

#paragraph_tab
This prose paragraph contains only inline math $x + y = z$ and no display equations.

#paragraph_tab
Next we wrap a display equation in a non-breakable block immediately below:
#block(breakable: false)[
  $
    ell(u) = (Lambda^(s) u, g)_(L^(2)) = chevron.l u, v chevron.r.
  $
]

#paragraph_tab
Finally, an annotated display equation attaches directly to its lead-in prose:
#local-scope-annotations(m => [
  #block(breakable: false)[
    $
      V(x) = mark(C(x - z), tag: #(m.tag)("real")) - C(x - z^(*)).
      #annot((m.tag)("real"), pos: top)[real source]
    $
  ]
], parent: s, name: "sources")

#flowbox[
  $
    a = b
  $

  $arrow.b$

  $
    b = a.
  $
]
])
"""
    blocks = extract_blocks(src)
    p_blocks = [b for b in blocks if b.kind == "P"]
    e_blocks = [b for b in blocks if b.kind == "E"]

    assert len(p_blocks) == 4
    assert len(e_blocks) == 6  # 2 enclosed + 1 #block + 1 #local-scope-annotations + 2 #flowbox

    p_enclosed, p_plain, p_block_wrap, p_annot_wrap = p_blocks
    e_pair, e_cs, e_riesz, e_annot, e_flow1, e_flow2 = e_blocks

    # Directly enclosed equations
    assert p_enclosed.metadata["equation_ids"] == [e_pair.block_id, e_cs.block_id]
    assert e_pair.metadata["parent_paragraph_id"] == p_enclosed.block_id
    assert e_cs.metadata["parent_paragraph_id"] == p_enclosed.block_id

    # Plain prose with no display equation
    assert p_plain.metadata["equation_ids"] == []

    # Directly attached #block-wrapped equation
    assert p_block_wrap.metadata["equation_ids"] == [e_riesz.block_id]
    assert e_riesz.metadata["parent_paragraph_id"] == p_block_wrap.block_id

    # Directly attached #local-scope-annotations-wrapped equation
    assert p_annot_wrap.metadata["equation_ids"] == [e_annot.block_id]
    assert e_annot.metadata["parent_paragraph_id"] == p_annot_wrap.block_id

    # Flowbox equations separated by blank line do NOT attach to p_annot_wrap
    assert "parent_paragraph_id" not in e_flow1.metadata
    assert "parent_paragraph_id" not in e_flow2.metadata


# ---------------------------------------------------------------------------
# 3. Discourse-role reader-check candidates
# ---------------------------------------------------------------------------


def test_reader_check_selects_proof_and_non_proof_discourse_candidates() -> None:
    """reader-check keeps #proof [P] (reader_discourse_candidate=False) AND adds non-proof eq-bearing [P] (True)."""
    src = """#local-tag-scope(s => [
== Discourse Role Selection

=== Hilbert and duality

#definition(title: "Sobolev norm")[
For real $s$, the Sobolev norm is given by
$
  norm(u)_(H^(s))^(2) := integral (1 + |xi|^(2))^(s) |hat(u)(xi)|^(2) thin d xi.
$
] #(s.tag)("def-norm")

#paragraph_tab
This introductory prose paragraph has no display equation and must NOT enter reader-check.

#proposition(title: "Isometry")[
$Lambda^(s) : H^(s) arrow.r L^(2)$ is an isometric isomorphism.
] #(s.tag)("prop-iso")
#proof[
Plancherel's theorem directly establishes the norm identity:
$
  norm(Lambda^(s) u)_(2) = norm(u)_(H^(s)).
$ #(s.tag)("iso-eq")
]

#paragraph_tab
By #(s.ref)("prop-iso"), the pairing between $H^(s)$ and $H^(-s)$ satisfies the Cauchy-Schwarz bound
$
  |chevron.l u, v chevron.r| <= norm(u)_(H^(s)) norm(v)_(H^(-s)),
$
and Riesz representation identifies $(H^(s))' tilde.equiv H^(-s)$ via $Lambda^(s)$.

#paragraph_tab
This closing remark has no display equations and must NOT enter reader-check.

#paragraph_tab
Consequently,
$
  norm(u)_(2) = norm(hat(u))_(2).
$
])
"""
    rdr = parse_typst_text(src, mode="reader-check", subsection_id="S01")
    rdr_p = [b for b in rdr.blocks if b.kind == "P"]
    rdr_e = [b for b in rdr.blocks if b.kind == "E"]

    # Exactly 2 paragraphs selected: 1 proof paragraph + 1 non-proof discourse candidate
    # Excluded: #definition statement [P], two eq-less prose paragraphs, and 1-word "Consequently,"
    assert len(rdr_p) == 2
    assert len(rdr_e) == 2

    p_proof, p_disc = rdr_p
    assert p_proof.metadata["in_proof"] is True
    assert p_proof.metadata["reader_discourse_candidate"] is False
    assert "Plancherel's theorem" in p_proof.text

    assert p_disc.metadata["in_proof"] is False
    assert p_disc.metadata["in_statement"] is False
    assert p_disc.metadata["reader_discourse_candidate"] is True
    assert p_disc.metadata["after_theorem_or_proof"] is True
    assert "Riesz representation" in p_disc.text

    # Attached equations match both selected paragraphs
    assert rdr_e[0].metadata["parent_paragraph_id"] == p_proof.block_id
    assert rdr_e[1].metadata["parent_paragraph_id"] == p_disc.block_id

    # Tagged text includes BOTH enclosing [B] proof context AND the non-proof discourse candidate + resolved ref target!
    assert f"[{p_proof.block_id}]" in rdr.tagged_text
    assert f"[{p_disc.block_id}]" in rdr.tagged_text
    assert f"[{rdr_e[1].block_id}]" in rdr.tagged_text
    assert "Isometry" in rdr.tagged_text
    assert "[Target_R" in rdr.tagged_text

    # Line-scoped reader-check targeting ONLY the non-proof discourse candidate works cleanly
    rdr_disc_only = parse_typst_text(
        src,
        mode="reader-check",
        subsection_id="S01",
        line_range=(p_disc.line_start, p_disc.line_end),
    )
    assert [b.block_id for b in rdr_disc_only.blocks if b.kind == "P"] == [p_disc.block_id]
    assert [b.block_id for b in rdr_disc_only.blocks if b.kind == "E"] == [rdr_e[1].block_id]
    assert f"[{p_disc.block_id}]" in rdr_disc_only.tagged_text
    assert f"[{rdr_e[1].block_id}]" in rdr_disc_only.tagged_text


def test_reader_check_prose_without_equations_returns_empty() -> None:
    """A subsection with only equation-free prose and definitions produces zero reader-check blocks."""
    src = """== Plain section

=== Definitions only

#definition(title: "Weight")[
Set $w_(s)(xi) := (1 + |xi|^(2))^(s/2)$.
$
  w_(s)(xi) >= 1.
$
]

#paragraph_tab
This explanatory paragraph discusses the weight without any display equation.
"""
    rdr = parse_typst_text(src, mode="reader-check", subsection_id="S01")
    assert rdr.blocks == []
    assert rdr.tagged_text == ""


# ---------------------------------------------------------------------------
# 4. Real corpus verification (chapter 4/4.1.typ & 4.1_original_negative.typ)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not REAL_4_1.exists(), reason="Real PDE corpus 4.1.typ not available")
def test_real_4_1_p22_post_proof_metadata_linkage_and_reader_candidate() -> None:
    """Verify post-proof transition & equation-bearing prose metadata in real chapter 4/4.1.typ."""
    doc = parse_typst_file(REAL_4_1, mode="document-check", repo_root=PDE_ROOT)

    hilbert_b = next(
        b for b in doc.blocks if b.kind == "B" and b.metadata.get("tag") == "hilbert"
    )
    proof_ps = [
        b
        for b in doc.blocks
        if b.kind == "P" and b.metadata.get("parent_block_id") == hilbert_b.block_id
    ]
    assert len(proof_ps) >= 1
    last_proof_p = proof_ps[-1]

    post_p = next(
        b
        for b in doc.blocks
        if b.kind == "P" and b.metadata.get("preceding_block_id") == hilbert_b.block_id
    )
    assert post_p.subsection_id == "S01"
    assert post_p.metadata["in_proof"] is False
    assert post_p.metadata["in_statement"] is False
    assert post_p.metadata["after_theorem_or_proof"] is True
    assert post_p.metadata["preceding_block_id"] == hilbert_b.block_id
    assert post_p.metadata["preceding_block_type"] == "proposition"

    # Pairing prose paragraph after dual-space definition links to its display equation(s)
    pairing_p = next(
        b
        for b in doc.blocks
        if b.kind == "P"
        and b.subsection_id == "S01"
        and b.line_start > post_p.line_end
        and "chevron.l u, v chevron.r :=" in b.text
    )
    eq_ids = pairing_p.metadata["equation_ids"]
    assert len(eq_ids) >= 1
    for eid in eq_ids:
        e_blk = next(b for b in doc.blocks if b.block_id == eid)
        assert e_blk.metadata["parent_paragraph_id"] == pairing_p.block_id

    # Consecutive top-level prose paragraphs in S01 do NOT inherit after_theorem_or_proof
    s01_non_after = [
        b
        for b in doc.blocks
        if b.kind == "P"
        and b.subsection_id == "S01"
        and b.metadata.get("in_proof") is False
        and b.metadata.get("in_statement") is False
        and b.metadata.get("after_theorem_or_proof") is False
    ]
    assert len(s01_non_after) >= 1

    # reader-check over [last_proof_p .. pairing_p] selects proof paragraph, transition candidate,
    # and equation-bearing discourse candidate + its enclosed equations
    rdr = parse_typst_file(
        REAL_4_1,
        mode="reader-check",
        subsection_id="S01",
        line_range=(last_proof_p.line_start, pairing_p.line_end),
        repo_root=PDE_ROOT,
    )
    rdr_p_by_id = {b.block_id: b for b in rdr.blocks if b.kind == "P"}
    rdr_e_by_id = {b.block_id: b for b in rdr.blocks if b.kind == "E"}

    assert last_proof_p.block_id in rdr_p_by_id
    assert rdr_p_by_id[last_proof_p.block_id].metadata["in_proof"] is True
    assert rdr_p_by_id[last_proof_p.block_id].metadata["reader_discourse_candidate"] is False

    assert post_p.block_id in rdr_p_by_id
    assert rdr_p_by_id[post_p.block_id].metadata["in_proof"] is False
    assert rdr_p_by_id[post_p.block_id].metadata["reader_transition_candidate"] is True

    assert pairing_p.block_id in rdr_p_by_id
    assert rdr_p_by_id[pairing_p.block_id].metadata["in_proof"] is False
    assert rdr_p_by_id[pairing_p.block_id].metadata["reader_discourse_candidate"] is True
    first_eid = eq_ids[0]
    assert first_eid in rdr_e_by_id
    assert rdr_e_by_id[first_eid].metadata["parent_paragraph_id"] == pairing_p.block_id

    # Transition paragraph, discourse paragraph, and equation all appear tagged in reader-check tagged_text
    assert f"[{post_p.block_id}]" in rdr.tagged_text
    assert f"[{pairing_p.block_id}]" in rdr.tagged_text
    assert f"[{first_eid}]" in rdr.tagged_text


@pytest.mark.skipif(not FIXTURE_4_1.exists(), reason="4.1_original_negative.typ fixture not available")
def test_fixture_4_1_original_negative_duality_paragraph_linkage_and_reader_candidate() -> None:
    """Original negative 4.1 fixture's post-proof duality paragraph (P21 + E18) is also caught cleanly."""
    doc = parse_typst_file(FIXTURE_4_1, mode="document-check", repo_root=PDE_ROOT)
    hilbert_b = next(
        b for b in doc.blocks if b.kind == "B" and b.metadata.get("tag") == "hilbert"
    )
    p21 = next(
        b
        for b in doc.blocks
        if b.kind == "P" and "duality relevant to distributions" in b.text
    )
    assert p21.metadata["after_theorem_or_proof"] is True
    assert p21.metadata["preceding_block_id"] == hilbert_b.block_id
    assert p21.metadata["preceding_block_type"] == "proposition"
    assert len(p21.metadata["equation_ids"]) == 1

    eid = p21.metadata["equation_ids"][0]
    e_blk = next(b for b in doc.blocks if b.block_id == eid)
    assert e_blk.metadata["parent_paragraph_id"] == p21.block_id

    rdr = parse_typst_file(
        FIXTURE_4_1,
        mode="reader-check",
        subsection_id="S01",
        line_range=(p21.line_start, p21.line_end),
        repo_root=PDE_ROOT,
    )
    assert [b.block_id for b in rdr.blocks if b.kind == "P"] == [p21.block_id]
    assert rdr.blocks[0].metadata["reader_discourse_candidate"] is True
    assert [b.block_id for b in rdr.blocks if b.kind == "E"] == [eid]
    assert f"[{p21.block_id}]" in rdr.tagged_text
    assert f"[{eid}]" in rdr.tagged_text
