"""Unit and real-corpus regression tests for the 4 parser structural fixes."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from math_agent_linter.catalog import build_questions
from math_agent_linter.parser import (
    compute_quantitative_signals,
    extract_blocks,
    index_repo_targets,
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
CANDIDATE_4_1 = (
    Path(__file__).resolve().parents[2]
    / "typst-linter"
    / "validation"
    / "TL-HANDOFF-20261116-01"
    / "candidate-sources"
    / "chapter 4"
    / "4.1.typ"
)
FIXTURE_4_1 = (
    Path(__file__).resolve().parent
    / "benchmark"
    / "fixtures"
    / "4.1_original_negative.typ"
)


# ---------------------------------------------------------------------------
# 1. Reference excerpt anchoring, comment/raw filtering, and repo cache safety
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not ((PDE_ROOT / "chapter 3/3.4.typ").is_file() and CANDIDATE_4_1.is_file()),
    reason="Real PDE corpus or candidate-sources/chapter 4/4.1.typ not available",
)
def test_real_r11_translation_trigonometric_basis_preserves_labeled_equation() -> None:
    """R11 (@translation-trigonometric-basis in S02) must retain the actual labeled translation equation."""
    doc_sec = parse_typst_file(
        CANDIDATE_4_1,
        mode="section-check",
        subsection_id="S02",
        repo_root=PDE_ROOT,
    )
    doc_full = parse_typst_file(
        CANDIDATE_4_1,
        mode="document-check",
        repo_root=PDE_ROOT,
    )

    r11 = next(r for r in doc_full.references if r.block_id == "R11")
    assert r11.subsection_id == "S02"
    assert r11.target_key == "translation-trigonometric-basis"
    assert r11.target_excerpt is not None
    # The trailing translation formula in 3.4.typ MUST NEVER be head-truncated off!
    assert "hat(tau_(a)f)(xi)=e^(-i a dot xi)hat(f)(xi)" in r11.target_excerpt
    assert "<translation-trigonometric-basis>" in r11.target_excerpt

    sec_ref = next(
        r for r in doc_sec.references if r.target_key == "translation-trigonometric-basis"
    )
    assert sec_ref.target_excerpt == r11.target_excerpt
    assert "hat(tau_(a)f)(xi)=e^(-i a dot xi)hat(f)(xi)" in doc_sec.tagged_text


def test_excerpt_tail_anchoring_on_long_preceding_prose_and_oversized_theorem() -> None:
    """Long prose before a trailing `$ ... $ <label>` or oversized `#theorem` keeps the labeled formula."""
    long_prose = (
        "We begin with an extended discussion of unitary Fourier representations on "
        "Euclidean space and establish basic orthogonality properties across scales. "
        * 6
    )
    src = f"""== Reference Excerpt Anchoring

=== Long preceding prose

#paragraph_tab
{long_prose}Applying translation by $a in bb(R)^(n)$ yields
$
  cal(F)(tau_(a) f)(xi) = e^(-i a dot xi) hat(f)(xi).
$ <eq-translation-phase>

#theorem(title: "Oversized theorem statement")[
Let $Omega subset bb(R)^(n)$ be a smooth bounded open domain with exterior unit normal $nu$.
{"Assume compatibility of initial and boundary data up to high order on the parabolic corner. " * 6}
Then the unique classical solution satisfies the energy identity
$
  norm(u(t))_(L^(2)(Omega))^(2) + 2 integral_(0)^(t) norm( nabla u(s) )_(L^(2)(Omega))^(2) thin d s = norm(u_(0))_(L^(2)(Omega))^(2).
$
] <thm-energy-identity>

#paragraph_tab
By @eq-translation-phase and @thm-energy-identity, the claim follows.
"""
    doc = parse_typst_text(src)
    by_key = {r.target_key: r for r in doc.references}

    eq_exc = by_key["eq-translation-phase"].target_excerpt or ""
    assert "cal(F)(tau_(a) f)(xi) = e^(-i a dot xi) hat(f)(xi)" in eq_exc
    assert "<eq-translation-phase>" in eq_exc
    assert len(eq_exc) <= 550

    thm_exc = by_key["thm-energy-identity"].target_excerpt or ""
    assert '#theorem(title: "Oversized theorem statement")' in thm_exc
    assert "norm(u(t))_(L^(2)(Omega))^(2)" in thm_exc
    assert "<thm-energy-identity>" in thm_exc
    assert len(thm_exc) <= 550


def test_ignores_labels_and_refs_in_comments_and_raw_backticks(tmp_path: Path) -> None:
    """Commented-out labels (`//`, `/* ... */`) and raw backtick blocks are never indexed."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "main.typ").write_text("// root\n", encoding="utf-8")

    (repo / "defs.typ").write_text(
        """== Definitions
// $ u = -1 $ <ghost-line-comment>
/*
#theorem(title: "Ghost")[
  $ u = -2 $
] <ghost-block-comment>
*/
Inline raw `$ u = -3 $ <ghost-inline-raw>` and fenced raw:
```typ
$ u = -4 $ <ghost-fenced-raw>
```
$
  u(x) = e^(-|x|^(2)).
$ <real-gaussian>
""",
        encoding="utf-8",
    )

    sec = repo / "sec.typ"
    sec.write_text(
        """#local-tag-scope(s => [
== Usage
// $ bad = 0 $ #(s.tag)("local-commented")
`#(s.tag)("local-raw")` and `@not-a-real-ref`
```typ
@fenced-fake-ref
#(s.tag)("fenced-raw-tag")
```
$
  v(x) = 2 u(x).
$ #(s.tag)("local-real")

Using @real-gaussian, #(s.ref)("local-real"), @ghost-line-comment, @ghost-block-comment, @ghost-inline-raw, @ghost-fenced-raw, and #(s.ref)("local-commented").
])
""",
        encoding="utf-8",
    )

    repo_idx = index_repo_targets(repo)
    assert "real-gaussian" in repo_idx
    assert "e^(-|x|^(2))" in repo_idx["real-gaussian"]
    for ghost in (
        "ghost-line-comment",
        "ghost-block-comment",
        "ghost-inline-raw",
        "ghost-fenced-raw",
    ):
        assert ghost not in repo_idx

    doc = parse_typst_file(sec, repo_root=repo)
    by_key = {r.target_key: r for r in doc.references}
    # Raw `@not-a-real-ref` and `@fenced-fake-ref` must not be extracted as references
    assert "not-a-real-ref" not in by_key
    assert "fenced-fake-ref" not in by_key

    assert by_key["real-gaussian"].target_excerpt is not None
    assert "v(x) = 2 u(x)" in (by_key["local-real"].target_excerpt or "")
    # Commented/raw labels must remain unresolved (`None`), never serving commented-out formulas!
    assert by_key["ghost-line-comment"].target_excerpt is None
    assert by_key["ghost-block-comment"].target_excerpt is None
    assert by_key["ghost-inline-raw"].target_excerpt is None
    assert by_key["ghost-fenced-raw"].target_excerpt is None
    assert by_key["local-commented"].target_excerpt is None


def test_repo_index_cache_invalidates_on_file_edits(tmp_path: Path) -> None:
    """Editing `.typ` or `.bib` files updates `index_repo_targets` immediately without stale cache."""
    repo = tmp_path / "live_repo"
    repo.mkdir()
    (repo / "main.typ").write_text("// main\n", encoding="utf-8")
    ch_file = repo / "ch1.typ"
    bib_file = repo / "refs.bib"

    ch_file.write_text(
        "== Chapter 1\n$\n  E = m c^(2).\n$ <energy-eq>\n",
        encoding="utf-8",
    )
    bib_file.write_text(
        "@book{Evans,\n  title={Partial Differential Equations},\n  author={Evans, L.C.},\n  year={1998}\n}\n",
        encoding="utf-8",
    )

    idx1 = index_repo_targets(repo)
    assert "E = m c^(2)" in idx1["energy-eq"]
    assert "(1998)" in idx1["Evans"]
    assert "new-eq" not in idx1

    # Edit in-place (and bump mtime_ns deterministically in case of coarse filesystem clock)
    ch_file.write_text(
        "== Chapter 1\n// $ E = m c^(2) $ <energy-eq>\n$\n  E^(2) = p^(2) c^(2) + m^(2) c^(4).\n$ <new-eq>\n",
        encoding="utf-8",
    )
    st = ch_file.stat()
    os.utime(ch_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    bib_file.write_text(
        "@book{Evans,\n  title={Partial Differential Equations},\n  author={Evans, L.C.},\n  year={2010}\n}\n",
        encoding="utf-8",
    )
    st_bib = bib_file.stat()
    os.utime(bib_file, ns=(st_bib.st_atime_ns, st_bib.st_mtime_ns + 1_000_000))

    idx2 = index_repo_targets(repo)
    assert "energy-eq" not in idx2
    assert "new-eq" in idx2
    assert "p^(2) c^(2)" in idx2["new-eq"]
    assert "(2010)" in idx2["Evans"]


# ---------------------------------------------------------------------------
# 2. Statement body prose [P] blocks (#definition/#proposition/#lemma/#theorem/#note)
# ---------------------------------------------------------------------------


def test_statement_bodies_emit_p_blocks_for_section_and_document_check_only() -> None:
    """Nontrivial prose inside theorem/definition/proposition/lemma/note emits [P] (in_statement=True, in_proof=False)."""
    src = """== Statement Prose Coverage

=== Main statements

#definition(title: "Weighted norm")[
For $s in bb(R)$, define $norm(u)_(H^(s))$ using the weight shown above.
]

#proposition(title: "Boundedness")[
The multiplier is harmless near zero; see Taylor, Proposition 1.5.
$
  norm(T u)_(2) <= C norm(u)_(2).
$
]
#proof[
Apply Plancherel's theorem on the frequency side:
$
  norm(hat(T u))_(2) <= C norm(hat(u))_(2).
$
]

#note(title: "Contextual remark")[
As discussed in the previous subsection, this bound is sharp.
]
"""
    sec_doc = parse_typst_text(src, mode="section-check", subsection_id="S01")
    doc_doc = parse_typst_text(src, mode="document-check")
    rdr_doc = parse_typst_text(src, mode="reader-check", subsection_id="S01")

    stmt_p = [
        b
        for b in sec_doc.blocks
        if b.kind == "P" and b.metadata.get("in_statement") is True
    ]
    assert len(stmt_p) == 3
    assert all(p.metadata.get("in_proof") is False for p in stmt_p)
    assert [p.metadata.get("parent_block_id") for p in stmt_p] == ["B01", "B02", "B03"]
    assert "shown above" in stmt_p[0].text
    assert "harmless near zero" in stmt_p[1].text
    assert "previous subsection" in stmt_p[2].text

    # Group 4 questions (e.g. P_unlinked_mention, P_fuzzy_metaphor_verb) are generated for statement [P] blocks
    sec_qs = build_questions(sec_doc)
    for p in stmt_p:
        p_tids = {q.template_id for q in sec_qs if q.block_id == p.block_id}
        assert "P_unlinked_mention" in p_tids
        assert "P_fuzzy_metaphor_verb" in p_tids

    # Document-check has identical statement [P] blocks and unique block IDs
    assert len([b for b in doc_doc.blocks if b.kind == "P" and b.metadata.get("in_statement")]) == 3
    assert len({b.block_id for b in doc_doc.blocks}) == len(doc_doc.blocks)

    # Reader-check strictly isolates #proof[...] paragraphs (in_proof=True) and excludes statement [P]
    rdr_p = [b for b in rdr_doc.blocks if b.kind == "P"]
    assert len(rdr_p) == 1
    assert rdr_p[0].metadata["in_proof"] is True
    assert not rdr_p[0].metadata.get("in_statement")
    assert "Plancherel's theorem" in rdr_p[0].text


# ---------------------------------------------------------------------------
# 3. reader-check opening proof paragraphs & <4-word transition paragraphs
# ---------------------------------------------------------------------------


def test_reader_check_keeps_opening_and_tabbed_proof_paragraphs_and_short_transitions() -> None:
    """Default reader-check keeps opening proof paragraphs AND <4-word prose transitions."""
    src = """#local-tag-scope(s => [
== Short Transitions and Multi-Paragraph Proofs

=== Main proof

#paragraph_tab
Consequently,
$
  norm(u)_(2) = norm(hat(u))_(2).
$ #(s.tag)("planch")

#theorem(title: "Two-stage estimate")[
For every $u in cal(S)$, $norm(T u)_(2) <= norm(u)_(2)$.
]
#proof[
Hence we obtain
#block(breakable: false)[
  $
    norm(T u)_(2) <= norm(m)_(infinity) norm(hat(u))_(2).
  $
]

#paragraph_tab
Applying #(s.ref)("planch") gives
$
  norm(T u)_(2) <= norm(u)_(2).
$
]
])
"""
    full_doc = parse_typst_text(src, mode="document-check")
    all_p = [b for b in full_doc.blocks if b.kind == "P"]
    # 1) "Consequently, $ ... $" (word_count=1)
    # 2) Theorem statement prose (word_count=2: "For", "every")
    # 3) Opening proof transition "Hence we obtain" (word_count=3, index=1, after_paragraph_tab=False)
    # 4) Tabbed proof transition "Applying ... gives $ ... $" (word_count=2, index=2, after_paragraph_tab=True)
    assert len(all_p) == 4
    assert any("Consequently," in p.text and p.metadata["word_count"] == 1 for p in all_p)
    assert any("Hence we obtain" in p.text and p.metadata["in_proof"] is True for p in all_p)
    assert any("Applying" in p.text and p.metadata["after_paragraph_tab"] is True for p in all_p)
    # Pure closing brackets `]` / `])` or tags never create spurious 0-word [P] blocks
    assert all(p.metadata["word_count"] >= 1 for p in all_p)

    # Default reader-check (all_proof_paragraphs=False) MUST keep BOTH proof paragraphs (opening + tabbed)
    rdr_doc = parse_typst_text(
        src,
        mode="reader-check",
        subsection_id="S01",
        all_proof_paragraphs=False,
    )
    rdr_p = [b for b in rdr_doc.blocks if b.kind == "P"]
    rdr_e = [b for b in rdr_doc.blocks if b.kind == "E"]
    assert len(rdr_p) == 2
    assert [p.metadata["after_paragraph_tab"] for p in rdr_p] == [False, True]
    assert [p.metadata["proof_paragraph_index"] for p in rdr_p] == [1, 2]
    assert len(rdr_e) == 2
    assert rdr_e[0].metadata["parent_paragraph_id"] == rdr_p[0].block_id
    assert rdr_e[1].metadata["parent_paragraph_id"] == rdr_p[1].block_id


# ---------------------------------------------------------------------------
# 4. tail_collapse_warning absolute floor & section-check isolation
# ---------------------------------------------------------------------------


def test_uniformly_compressed_draft_triggers_tail_collapse_and_section_check_isolates() -> None:
    """Uniformly compressed multi-subsection document triggers tail_collapse_warning; section-check never leaks."""
    compressed_a = """
#proposition(title: "First compressed claim")[
For all $u in H^(s)$, $D_(j) u in H^(s-1)$.
]
#proof[
Multiply on the Fourier side by $xi_(j)$ and bound the weight.
]

#proposition(title: "Second compressed claim")[
Difference quotients characterize $H^(s+1)$.
]
#proof[
Apply weak compactness and dominated convergence.
]
"""
    compressed_b = """
#proposition(title: "Third compressed claim")[
For $s > n/2$, elements of $H^(s)$ are bounded and continuous.
]
#proof[
Apply Cauchy-Schwarz in frequency space and integrate in polar coordinates.
]

#proposition(title: "Fourth compressed claim")[
Traces lose half a derivative on hyperplanes.
]
#proof[
Integrate out the normal frequency variable with Cauchy-Schwarz.
]
"""
    uniform_doc_src = (
        "== Uniformly Compressed Draft\n\n=== Part 1\n"
        + compressed_a
        + "\n=== Part 2\n"
        + compressed_b
    )

    doc_check = parse_typst_text(uniform_doc_src, mode="document-check")
    qs_doc = doc_check.quantitative_signals
    # Ratio is >= 1.0, yet absolute exposition density is compressed -> MUST warn!
    assert qs_doc.subsection_density_ratio_tail_vs_head is not None
    assert qs_doc.subsection_density_ratio_tail_vs_head >= 0.9
    assert qs_doc.tail_collapse_warning is True

    # In section-check on S01, later unfinished subsections must NOT leak into S01
    sec_s01 = parse_typst_text(
        uniform_doc_src, mode="section-check", subsection_id="S01"
    )
    assert sec_s01.quantitative_signals.tail_collapse_warning is False
    assert sec_s01.quantitative_signals.subsection_density_ratio_tail_vs_head is None
    assert list(sec_s01.quantitative_signals.subsection_metrics.keys()) == ["S01"]


@pytest.mark.skipif(
    not ((PDE_ROOT / "chapter 3").is_dir() and CANDIDATE_4_1.is_file()),
    reason="Real PDE corpus or candidate-sources/chapter 4/4.1.typ not available",
)
def test_real_corpus_gold_positives_vs_candidate_4_1_density_and_parsing() -> None:
    """Chapter 3 Gold Positives keep tail_collapse_warning=False while candidate 4.1.typ triggers True."""
    gold_files = [
        PDE_ROOT / "chapter 3" / "3.3.typ",
        PDE_ROOT / "chapter 3" / "3.4.typ",
        PDE_ROOT / "chapter 3" / "3.5.typ",
        PDE_ROOT / "chapter 3" / "3.6.typ",
        PDE_ROOT / "Supplementary" / "Schwartz_kernel_theorem.typ",
    ]
    for gold_path in gold_files:
        assert gold_path.is_file(), f"Missing Gold Positive: {gold_path}"
        doc = parse_typst_file(gold_path, mode="document-check", repo_root=PDE_ROOT)
        assert doc.quantitative_signals.tail_collapse_warning is False, (
            f"False tail_collapse_warning on Gold Positive {gold_path.name}: "
            f"{doc.quantitative_signals}"
        )
        # Verify clean unique block IDs and statement [P] extraction without broken tags
        ids = [b.block_id for b in doc.blocks]
        assert len(ids) == len(set(ids))
        assert any(
            b.kind == "P" and b.metadata.get("in_statement") is True
            for b in doc.blocks
        )
        for bid in ids:
            assert f"[{bid}]" in doc.tagged_text

    # Uniformly compressed candidate-sources/chapter 4/4.1.typ (ratio ~1.31) MUST trigger tail_collapse_warning!
    cand_doc = parse_typst_file(
        CANDIDATE_4_1, mode="document-check", repo_root=PDE_ROOT
    )
    assert cand_doc.quantitative_signals.tail_collapse_warning is True

    # Single-subsection section-check on S01 of candidate 4.1.typ and fixture 4.1.typ must not leak tail state
    cand_s01 = parse_typst_file(
        CANDIDATE_4_1,
        mode="section-check",
        subsection_id="S01",
        repo_root=PDE_ROOT,
    )
    assert cand_s01.quantitative_signals.tail_collapse_warning is False
    assert list(cand_s01.quantitative_signals.subsection_metrics.keys()) == ["S01"]

    # reader-check on candidate 4.1.typ S02 keeps BOTH opening and #paragraph_tab proof paragraphs
    # plus post-result transition paragraphs (reader_transition_candidate)
    cand_rdr_s02 = parse_typst_file(
        CANDIDATE_4_1,
        mode="reader-check",
        subsection_id="S02",
        repo_root=PDE_ROOT,
    )
    s02_p = [b for b in cand_rdr_s02.blocks if b.kind == "P"]
    proof_p = [p for p in s02_p if p.metadata.get("in_proof")]
    trans_p = [p for p in s02_p if p.metadata.get("reader_transition_candidate")]
    # S02 has 2 proofs: first has 1 paragraph, second ("Difference quotients") has opening + 1 #paragraph_tab = 3 proof paragraphs
    assert len(proof_p) == 3
    assert sum(1 for p in proof_p if not p.metadata["after_paragraph_tab"]) == 2
    assert sum(1 for p in proof_p if p.metadata["after_paragraph_tab"]) == 1
    assert len(trans_p) == 2
    assert len(s02_p) == len(proof_p) + len(trans_p)

    if FIXTURE_4_1.is_file():
        fix_s01 = parse_typst_file(
            FIXTURE_4_1,
            mode="section-check",
            subsection_id="S01",
            repo_root=PDE_ROOT,
        )
        assert fix_s01.quantitative_signals.tail_collapse_warning is False
