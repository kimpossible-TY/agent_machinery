"""Unit and live integration tests for the Salsa/Bazel-style Content-Addressed Incremental Decision Cache."""

from __future__ import annotations

import base64
import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from math_agent_linter.catalog import TEMPLATES_BY_ID, build_questions
from math_agent_linter.cli import main as cli_main
from math_agent_linter.engine import (
    DecisionClient,
    MockGenAIClient,
    RenderedArtifact,
    evaluate_document,
)
from math_agent_linter.engine.cache import (
    CACHE_SCHEMA_VERSION,
    DEFAULT_CACHE_PATH,
    DecisionCache,
    DocumentDependencyIndex,
    compute_document_cache_keys,
    compute_question_cache_key,
    resolve_cache_path,
)
from math_agent_linter.engine.decision_client import (
    evaluate_document_questions,
    load_dotenv,
)
from math_agent_linter.models import DecisionAnswer
from math_agent_linter.parser import parse_typst_file, parse_typst_text


MULTI_BLOCK_SUBSECTION_TYP = """\
== Fourier Multiplier Preliminaries

=== Localized Multiplier Bounds

We motivate Fourier multipliers by examining how frequency weights control spatial regularity on Schwartz functions.
Before introducing singular kernels, we establish the baseline Hilbert-space theory where Fourier inversion acts unitarily.
This baseline clarifies exactly where pointwise symbol bounds suffice and where frequency derivatives become necessary.
$ M_m u(x) := (2 pi)^(-n/2) integral_(bb(R)^n) e^(i x dot xi) m(xi) hat(u)(xi) d xi $ <multiplier_def>

#lemma(title: "Plancherel L2 boundedness")[
Let $m in L^infinity(bb(R)^n)$. For every $u in cal(S)(bb(R)^n)$, the multiplier operator satisfies the energy bound
$ norm(M_m u)_(L^2) <= norm(m)_(L^infinity) norm(u)_(L^2). $
] <plancherel_multiplier>

#proof[
To connect spatial energy with frequency multiplication, apply Plancherel's theorem to the definition in @multiplier_def.
That unitary identity converts the spatial $L^2$ norm directly into the frequency $L^2$ norm of the product $m hat(u)$.

#paragraph_tab
Because $|m(xi) hat(u)(xi)| <= norm(m)_(L^infinity) |hat(u)(xi)|$ pointwise for almost every frequency $xi$, integrating the squared modulus over $bb(R)^n$ completes the estimate.
]

#paragraph_tab
The $L^2$ bound in @plancherel_multiplier relies solely on pointwise boundedness of the symbol and needs zero smoothness in frequency.

#paragraph_tab
When we pass from $L^2$ to $L^p$ for $p != 2$, Plancherel's identity disappears and symbol derivatives govern spatial kernel decay.
Isolating individual dyadic shells lets us measure how each frequency scale contributes to the physical convolution kernel.

#paragraph_tab
To quantify dyadic frequency localization near $|xi| sim 2^j$, we introduce a smooth Littlewood-Paley partition of unity recalled from @plancherel_multiplier:
$ sum_(j = -infinity)^(infinity) psi(2^(-j) xi) = 1 quad (xi != 0). $

#theorem(title: "Dyadic pieces stability")[
For each dyadic scale $j in bb(Z)$ and $u in cal(S)(bb(R)^n)$, the localized piece $Delta_j u$ belongs to $cal(S)(bb(R)^n)$ with uniform $L^1$ kernel norm.
] <dyadic_stability>

#proof[
Rescaling the smooth compactly supported cutoff produces a dilate of a fixed Schwartz convolution kernel whose $L^1(bb(R)^n)$ norm is scale-invariant.
Young's convolution inequality therefore yields a scale-independent bound across every dyadic shell $j in bb(Z)$.
]

#figure(
  rect(inset: 6pt)[Dyadic annulus $2^(j-1) <= |xi| <= 2^(j+1)$],
  caption: [Schematic frequency annulus supporting the Littlewood-Paley cutoff $psi(2^(-j) xi)$.],
)
"""


# ---------------------------------------------------------------------------
# 1. Identical document evaluated twice -> 100% cache hit, 0 API calls, 0.0 jitter
# ---------------------------------------------------------------------------


def test_reusing_a_lazy_client_keeps_default_cache_but_injected_client_stays_offline(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace

    monkeypatch.setenv("MATH_AGENT_LINTER_CACHE_DIR", str(tmp_path))
    monkeypatch.delenv("MATH_AGENT_LINTER_NO_CACHE", raising=False)
    mock = MockGenAIClient()
    sdk = SimpleNamespace(Client=lambda **kwargs: mock)
    monkeypatch.setitem(sys.modules, "google", SimpleNamespace(genai=sdk))
    doc = parse_typst_text(MULTI_BLOCK_SUBSECTION_TYP, target_path="text.typ", mode="section-check")
    questions = build_questions(doc, include_multimodal=False)[:1]
    client = DecisionClient()
    first = client.evaluate(doc, questions)
    assert first and len(mock.decisions.calls) == 1
    assert client.evaluate(doc, questions) == first
    assert client.last_cache_stats == {"hits": 1, "misses": 0, "total": 1}
    assert not client.last_request_attempted
    assert len(mock.decisions.calls) == 1
    injected = DecisionClient(client=mock)
    injected.evaluate(doc, questions)
    assert injected.last_request_attempted
    assert len(mock.decisions.calls) == 2
    client.evaluate(doc, questions, no_cache=True)
    assert len(mock.decisions.calls) == 3


@pytest.mark.parametrize("dark_index", [True, False])
def test_dark_pagination_invalidates_the_correct_image(tmp_path, dark_index):
    title = "Opening geometric phase overview"
    caption = "First schematic phase diagram in the region."
    source = f"== Visuals\n\n=== {title}\n\n#figure(rect[Alpha], caption: [{caption}])\n"
    doc = parse_typst_text(source, target_path="vis.typ", mode="document-check")
    visual = next(q for q in build_questions(doc, include_multimodal=True)
                  if q.key == "V01__V_rendered_legibility")
    with DecisionCache(tmp_path / "visual.sqlite") as cache:
        def evaluate(first, second):
            artifact = RenderedArtifact(
                page_images_base64=["YQ=="],
                dark_page_images_base64=[first, second],
                page_texts=[title + "\n" + caption],
                theme="both",
            )
            if dark_index:
                artifact.dark_page_texts = [title, caption]
            media = artifact.to_multimodal_blocks(blocks=doc.blocks)
            client = DecisionClient(client=MockGenAIClient(), cache=cache, rendered=artifact)
            client.evaluate(doc, [visual], media_blocks=media)
            return client.last_cache_stats["hits"]

        assert evaluate("Yg==", "Yw==") == 0
        assert evaluate("Yg==", "ZA==") == 0
        assert evaluate("Yg==", "ZA==") == 1
        assert evaluate("ZQ==", "ZA==") == int(dark_index)


@pytest.mark.parametrize("map_pages", [False, True])
def test_visual_cache_distinguishes_request_resolution_for_the_same_png(tmp_path, map_pages):
    source = "== Visuals\n\n=== Shapes\n\n#figure(rect[Alpha], caption: [Shape Alpha])\n"
    doc = parse_typst_text(source, target_path="vis.typ", mode="document-check")
    questions = build_questions(doc, include_multimodal=True)
    visual = next(q for q in questions if q.key == "S01__V_rendered_legibility")
    text = next(q for q in questions if not q.multimodal_only)
    artifact = RenderedArtifact(
        page_images_base64=[base64.b64encode(b"one unchanged page").decode("ascii")],
        page_texts=["1.1 : Shapes\nShape Alpha"] if map_pages else [],
    )
    with DecisionCache(tmp_path / "visual.sqlite") as cache:
        def evaluate(resolution, score):
            mock = MockGenAIClient({visual.key: {"type": "score", "score": score, "confidence": 0.95}})
            client = DecisionClient(client=mock, cache=cache, rendered=artifact)
            media = artifact.to_multimodal_blocks(resolution=resolution)
            index = DocumentDependencyIndex(doc, rendered=artifact, media_blocks=media)
            context = index.multimodal_context_for_block(visual.block_id)
            assert context["mode"] == ("mapped_pages" if map_pages else "all_rendered_pages")
            answers = client.evaluate(doc, [visual, text], media_blocks=media)
            return answers[visual.key].score, client.last_cache_stats["hits"]

        assert evaluate("high", 2.0) == (2.0, 0)
        assert evaluate("medium", 0.0) == (0.0, 1)
        assert evaluate("high", 0.0) == (2.0, 2)


def test_identical_document_second_run_has_100_percent_hits_zero_api_calls_and_zero_jitter(
    tmp_path: Path,
):
    typ_a = tmp_path / "sec_a.typ"
    typ_b = tmp_path / "copied_probe.typ"
    typ_a.write_text(MULTI_BLOCK_SUBSECTION_TYP, encoding="utf-8")
    typ_b.write_text(MULTI_BLOCK_SUBSECTION_TYP, encoding="utf-8")

    doc_a = parse_typst_file(typ_a, mode="section-check", subsection_id="S01")
    questions_a = build_questions(doc_a, include_multimodal=False)
    assert len(questions_a) > 25

    with DecisionCache(tmp_path / "cache" / "decision_cache.sqlite3") as cache:
        assert cache.journal_mode() == "wal"

        mock_run1 = MockGenAIClient(
            overrides={
                "P04__P_voice_clarity": {
                    "type": "score",
                    "score": 1.37,
                    "probabilities": {"0": 0.05, "1": 0.53, "2": 0.42},
                    "confidence": 0.88,
                }
            }
        )
        client1 = DecisionClient(client=mock_run1, cache=cache)
        rep1 = evaluate_document(doc_a, decision_client=client1, questions=questions_a)

        assert client1.last_cache_stats == {
            "hits": 0,
            "misses": len(questions_a),
            "total": len(questions_a),
        }
        assert len(mock_run1.decisions.calls) == 1
        assert cache.count() == len(questions_a)

        # Run 2 with a DIFFERENT mock that would return drastically different scores
        # if any API call were ever made — proving 0 API calls and 0.0 Judge Jitter!
        poison_overrides = {
            q.key: {"type": q.qtype, "noul": 0.5, "score": 0.0, "choice": "footnote_spam", "confidence": 0.11}
            for q in questions_a
            if q.qtype in ("noul", "score")
        }
        mock_run2 = MockGenAIClient(overrides=poison_overrides)
        client2 = DecisionClient(client=mock_run2, cache=cache)
        rep2 = evaluate_document(doc_a, decision_client=client2, questions=questions_a)

        assert client2.last_cache_stats == {
            "hits": len(questions_a),
            "misses": 0,
            "total": len(questions_a),
        }
        assert mock_run2.decisions.calls == []
        assert rep2.overall_score == rep1.overall_score
        assert abs(rep2.overall_score - rep1.overall_score) == 0.0
        assert rep2.passed == rep1.passed
        assert rep2.defects == rep1.defects
        assert rep2.raw_answers == rep1.raw_answers

        # Run 3 on a copied file at a different path (`copied_probe.typ`) -> still 100% cache hit!
        doc_b = parse_typst_file(typ_b, mode="section-check", subsection_id="S01")
        answers_b, stats_b = evaluate_document_questions(
            doc_b,
            build_questions(doc_b, include_multimodal=False),
            decision_client=DecisionClient(client=mock_run2, cache=cache),
        )
        assert stats_b == {
            "hits": len(questions_a),
            "misses": 0,
            "total": len(questions_a),
        }
        assert mock_run2.decisions.calls == []
        assert list(answers_b.keys()) == [q.key for q in questions_a]


# ---------------------------------------------------------------------------
# 2. Mutating 1 paragraph [P] in a multi-block subsection -> surgical invalidation
# ---------------------------------------------------------------------------


def test_mutating_one_paragraph_invalidates_only_edited_paragraph_and_immediate_neighbor(
    tmp_path: Path,
):
    doc1 = parse_typst_text(
        MULTI_BLOCK_SUBSECTION_TYP,
        target_path="sec.typ",
        mode="section-check",
        subsection_id="S01",
    )
    q1 = build_questions(doc1, include_multimodal=False)

    # Identify P04 ("The L^2 bound in @plancherel_multiplier relies solely...")
    target_sentence = (
        "The $L^2$ bound in @plancherel_multiplier relies solely on pointwise "
        "boundedness of the symbol and needs zero smoothness in frequency."
    )
    replacement_sentence = (
        "The $L^2$ estimate in @plancherel_multiplier requires only essential "
        "boundedness of the multiplier symbol without differentiability hypotheses."
    )
    assert target_sentence in MULTI_BLOCK_SUBSECTION_TYP

    p_edited = next(b for b in doc1.blocks if b.kind == "P" and "pointwise boundedness" in b.text)
    p_neighbor = next(
        b for b in doc1.blocks if b.kind == "P" and "Plancherel's identity disappears" in b.text
    )
    p_non_adjacent = [
        b.block_id
        for b in doc1.blocks
        if b.kind == "P" and b.block_id not in {p_edited.block_id, p_neighbor.block_id}
    ]
    b_ids = [b.block_id for b in doc1.blocks if b.kind == "B"]
    e_ids = [b.block_id for b in doc1.blocks if b.kind == "E"]
    v_ids = [b.block_id for b in doc1.blocks if b.kind == "V"]
    r_outside_edited = [
        r.block_id
        for r in doc1.references
        if not (p_edited.line_start <= r.line_start <= p_edited.line_end)
    ]
    assert len(b_ids) == 2
    assert len(e_ids) >= 2
    assert len(v_ids) == 1
    assert len(p_non_adjacent) >= 4
    assert len(r_outside_edited) >= 2

    with DecisionCache(tmp_path / "cache.sqlite3") as cache:
        mock1 = MockGenAIClient()
        c1 = DecisionClient(client=mock1, cache=cache)
        _ = evaluate_document(doc1, decision_client=c1, questions=q1)
        assert c1.last_cache_stats["misses"] == len(q1)

        mutated_src = MULTI_BLOCK_SUBSECTION_TYP.replace(
            target_sentence, replacement_sentence, 1
        )
        doc2 = parse_typst_text(
            mutated_src,
            target_path="sec.typ",
            mode="section-check",
            subsection_id="S01",
        )
        q2 = build_questions(doc2, include_multimodal=False)

        mock2 = MockGenAIClient()
        c2 = DecisionClient(client=mock2, cache=cache)
        _ = evaluate_document(doc2, decision_client=c2, questions=q2)

        stats = c2.last_cache_stats
        assert 0 < stats["misses"] < stats["total"]
        assert stats["hits"] > 0
        assert stats["hits"] + stats["misses"] == len(q2)

        assert len(mock2.decisions.calls) == 1
        sent_keys = set(mock2.decisions.calls[0]["questions"].keys())
        sent_block_ids = {k.split("__", 1)[0] for k in sent_keys}

        # Edited paragraph, its immediate successor, its inline R ref, and S01 miss:
        assert p_edited.block_id in sent_block_ids
        assert p_neighbor.block_id in sent_block_ids
        assert "S01" in sent_block_ids

        # ALL untouched [B], [V], [E], non-adjacent [P], and outside [R] blocks MUST HIT!
        untouched_ids = (
            set(b_ids)
            | set(e_ids)
            | set(v_ids)
            | set(p_non_adjacent)
            | set(r_outside_edited)
        )
        assert sent_block_ids.isdisjoint(untouched_ids), (
            f"Untouched blocks unexpectedly invalidated: {sent_block_ids & untouched_ids}"
        )


def test_mutating_final_proof_paragraph_preserves_earlier_proof_paragraph_and_other_theorems(
    tmp_path: Path,
):
    doc1 = parse_typst_text(
        MULTI_BLOCK_SUBSECTION_TYP,
        target_path="sec.typ",
        mode="section-check",
        subsection_id="S01",
    )
    q1 = build_questions(doc1, include_multimodal=False)
    p_proof_1 = next(
        b for b in doc1.blocks if b.kind == "P" and "apply Plancherel's theorem" in b.text
    )
    p_proof_2 = next(
        b for b in doc1.blocks if b.kind == "P" and "integrating the squared modulus" in b.text
    )
    b02 = next(b for b in doc1.blocks if b.kind == "B" and "Dyadic pieces stability" in b.text)

    with DecisionCache(tmp_path / "proof_edit_cache.sqlite3") as cache:
        c1 = DecisionClient(client=MockGenAIClient(), cache=cache)
        _ = evaluate_document(doc1, decision_client=c1, questions=q1)

        mutated_src = MULTI_BLOCK_SUBSECTION_TYP.replace(
            "completes the estimate.",
            "establishes the desired L2 operator bound.",
            1,
        )
        doc2 = parse_typst_text(
            mutated_src,
            target_path="sec.typ",
            mode="section-check",
            subsection_id="S01",
        )
        q2 = build_questions(doc2, include_multimodal=False)
        mock2 = MockGenAIClient()
        c2 = DecisionClient(client=mock2, cache=cache)
        _ = evaluate_document(doc2, decision_client=c2, questions=q2)

        sent_block_ids = {
            k.split("__", 1)[0] for k in mock2.decisions.calls[0]["questions"].keys()
        }
        assert p_proof_2.block_id in sent_block_ids
        assert "B01" in sent_block_ids
        # Earlier proof paragraph in B01 and unrelated Theorem B02 stay cached!
        assert p_proof_1.block_id not in sent_block_ids
        assert b02.block_id not in sent_block_ids


# ---------------------------------------------------------------------------
# 3. Changing a referenced [Target_R] excerpt invalidates ONLY that [R] block
# ---------------------------------------------------------------------------


def test_changing_referenced_target_excerpt_invalidates_only_that_r_block(
    tmp_path: Path,
):
    repo = tmp_path / "book_repo"
    (repo / "chapters").mkdir(parents=True)
    (repo / "main.typ").write_text(
        '#include "chapters/ch1.typ"\n#include "chapters/ch2.typ"\n',
        encoding="utf-8",
    )
    ch1 = repo / "chapters" / "ch1.typ"
    ch2 = repo / "chapters" / "ch2.typ"

    ch1.write_text(
        "== Prior Foundations\n\n"
        '#lemma(title: "Alpha Energy Identity")[\n'
        "For smooth compactly supported $u$, the energy equals $E(u) = norm(nabla u)_(L^2)^2$.\n"
        "] <alpha_lemma>\n\n"
        '#lemma(title: "Beta Sobolev Embedding")[\n'
        "For $s > n/2$, $H^s(bb(R)^n)$ embeds continuously into $L^infinity(bb(R)^n)$.\n"
        "] <beta_lemma>\n",
        encoding="utf-8",
    )
    ch2.write_text(
        "== Target Chapter\n\n"
        "=== Energy Decay Application\n\n"
        "Combining the gradient identity in @alpha_lemma with the pointwise control in @beta_lemma, "
        "we obtain uniform decay along the evolution:\n"
        "$ E(u(t)) <= C E(u(0)). $\n\n"
        '#proposition(title: "Uniform Decay")[\n'
        "Every smooth solution satisfies $sup_x |u(t, x)| <= C (1 + t)^(-n/4)$.\n"
        "]\n\n"
        "#proof[\n"
        "Substitute the dispersive norm bound directly into the energy inequality.\n"
        "]\n",
        encoding="utf-8",
    )

    doc1 = parse_typst_file(
        ch2, mode="section-check", subsection_id="S01", repo_root=repo
    )
    q1 = build_questions(doc1, include_multimodal=False)
    r_alpha = next(r for r in doc1.references if r.target_key == "alpha_lemma")
    r_beta = next(r for r in doc1.references if r.target_key == "beta_lemma")
    assert r_alpha.target_excerpt and "Alpha Energy Identity" in r_alpha.target_excerpt
    assert r_beta.target_excerpt and "Beta Sobolev Embedding" in r_beta.target_excerpt

    with DecisionCache(tmp_path / "ref_cache.sqlite3") as cache:
        c1 = DecisionClient(client=MockGenAIClient(), cache=cache)
        _ = evaluate_document(doc1, decision_client=c1, questions=q1)
        assert c1.last_cache_stats["misses"] == len(q1)

        # Edit ONLY <alpha_lemma> in ch1.typ (ch2.typ is 100% untouched!)
        ch1.write_text(
            ch1.read_text(encoding="utf-8").replace(
                "E(u) = norm(nabla u)_(L^2)^2",
                "E(u) = 1/2 norm(nabla u)_(L^2)^2 + m^2 norm(u)_(L^2)^2",
                1,
            ),
            encoding="utf-8",
        )

        doc2 = parse_typst_file(
            ch2, mode="section-check", subsection_id="S01", repo_root=repo
        )
        q2 = build_questions(doc2, include_multimodal=False)
        mock2 = MockGenAIClient()
        c2 = DecisionClient(client=mock2, cache=cache)
        _ = evaluate_document(doc2, decision_client=c2, questions=q2)

        assert c2.last_cache_stats == {
            "hits": len(q2) - 2,
            "misses": 2,
            "total": len(q2),
        }
        assert len(mock2.decisions.calls) == 1
        missed_keys = set(mock2.decisions.calls[0]["questions"].keys())
        assert missed_keys == {
            f"{r_alpha.block_id}__R_supports_claim",
            f"{r_alpha.block_id}__R_local_reconnection",
        }


# ---------------------------------------------------------------------------
# 4. Multimodal PNG SHA-256 invalidates V_rendered_legibility per mapped page
# ---------------------------------------------------------------------------


def test_multimodal_png_digest_invalidates_only_affected_page_legibility_while_text_hits(
    tmp_path: Path,
):
    two_page_src = (
        "== Two Page Visual Check\n\n"
        "=== Page One Subsection\n\n"
        "Opening geometric phase overview on excerpt page one.\n\n"
        "#figure(rect[Diagram Alpha], caption: [First schematic phase diagram on page one.])\n\n"
        "=== Page Two Subsection\n\n"
        "Second subsection asymptotic analysis on excerpt page two.\n\n"
        "#figure(rect[Diagram Beta], caption: [Second schematic stationary diagram on page two.])\n"
    )
    doc = parse_typst_text(two_page_src, target_path="vis.typ", mode="document-check")
    questions = build_questions(doc, include_multimodal=True)
    assert {
        "S01__V_rendered_legibility",
        "V01__V_rendered_legibility",
        "S02__V_rendered_legibility",
        "V02__V_rendered_legibility",
    }.issubset({q.key for q in questions})

    page_texts = [
        "1.1 : Page One Subsection\nOpening geometric phase overview on excerpt page one.\nFirst schematic phase diagram on page one.",
        "1.2 : Page Two Subsection\nSecond subsection asymptotic analysis on excerpt page two.\nSecond schematic stationary diagram on page two.",
    ]
    art1 = RenderedArtifact(
        page_images_base64=[
            base64.b64encode(b"PNG_LIGHT_PAGE_1_V1").decode("ascii"),
            base64.b64encode(b"PNG_LIGHT_PAGE_2_V1").decode("ascii"),
        ],
        dark_page_images_base64=[
            base64.b64encode(b"PNG_DARK_PAGE_1_V1").decode("ascii"),
            base64.b64encode(b"PNG_DARK_PAGE_2_V1").decode("ascii"),
        ],
        page_texts=page_texts,
        dark_page_texts=page_texts,
        page_range=(10, 11),
        theme="both",
    )
    media1 = art1.to_multimodal_blocks(prefer="images", blocks=doc.blocks)

    with DecisionCache(tmp_path / "mm_cache.sqlite3") as cache:
        mock1 = MockGenAIClient()
        c1 = DecisionClient(client=mock1, cache=cache, rendered=art1)
        _ = evaluate_document(
            doc,
            decision_client=c1,
            media_blocks=media1,
            include_multimodal=True,
            questions=questions,
        )
        assert c1.last_cache_stats["misses"] == len(questions)

        # Mutate ONLY Dark Theme PNG bytes on Excerpt Page 2!
        art2 = RenderedArtifact(
            page_images_base64=list(art1.page_images_base64),
            dark_page_images_base64=[
                art1.dark_page_images_base64[0],
                base64.b64encode(b"PNG_DARK_PAGE_2_MODIFIED_OVERFLOW").decode("ascii"),
            ],
            page_texts=page_texts,
            dark_page_texts=page_texts,
            page_range=(10, 11),
            theme="both",
        )
        media2 = art2.to_multimodal_blocks(prefer="images", blocks=doc.blocks)

        mock2 = MockGenAIClient()
        c2 = DecisionClient(client=mock2, cache=cache, rendered=art2)
        _ = evaluate_document(
            doc,
            decision_client=c2,
            media_blocks=media2,
            include_multimodal=True,
            questions=questions,
        )

        # ONLY Page 2's V_rendered_legibility questions (S02 & V02) miss;
        # Page 1's V_rendered_legibility AND all text-only questions hit!
        assert c2.last_cache_stats == {
            "hits": len(questions) - 2,
            "misses": 2,
            "total": len(questions),
        }
        missed_keys = set(mock2.decisions.calls[0]["questions"].keys())
        assert missed_keys == {
            "S02__V_rendered_legibility",
            "V02__V_rendered_legibility",
        }


# ---------------------------------------------------------------------------
# 5. CLI --cache-dir, --no-cache, MATH_AGENT_LINTER_NO_CACHE=1, and --dry-run
# ---------------------------------------------------------------------------


def test_cli_cache_dir_no_cache_env_and_dry_run_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    typ_file = tmp_path / "cli_note.typ"
    typ_file.write_text(MULTI_BLOCK_SUBSECTION_TYP, encoding="utf-8")
    cache_dir = tmp_path / "custom_cache"

    mock_genai = MockGenAIClient()
    monkeypatch.setattr(
        "math_agent_linter.cli.DecisionClient",
        lambda *a, **kw: DecisionClient(
            client=kw.pop("client", None) or mock_genai, **kw
        ),
    )

    # 1. `--dry-run` MUST NOT write mock answers into `--cache-dir`
    rc_dry = cli_main(
        [
            "section-check",
            str(typ_file),
            "--subsection",
            "S01",
            "--cache-dir",
            str(cache_dir),
            "--dry-run",
            "--json",
        ]
    )
    assert rc_dry == 0
    _ = json.loads(capsys.readouterr().out)
    assert not (cache_dir / "decision_cache.sqlite3").exists()

    # 2. First non-dry CLI run populates cache_dir (`hits == 0, misses == total`)
    mock_genai.decisions.calls.clear()
    rc1 = cli_main(
        [
            "section-check",
            str(typ_file),
            "--subsection",
            "S01",
            "--cache-dir",
            str(cache_dir),
            "--json",
        ]
    )
    assert rc1 == 0
    out1 = json.loads(capsys.readouterr().out)
    assert (cache_dir / "decision_cache.sqlite3").is_file()
    total_q = out1["cache_stats"]["total"]
    assert total_q > 20
    assert out1["cache_stats"] == {"hits": 0, "misses": total_q, "total": total_q}
    assert out1["api_called"] is True
    assert len(mock_genai.decisions.calls) == 1

    # 3. Second CLI run hits 100% (`hits == total, misses == 0`) with 0 API calls
    mock_genai.decisions.calls.clear()
    rc2 = cli_main(
        [
            "section-check",
            str(typ_file),
            "--subsection",
            "S01",
            "--cache-dir",
            str(cache_dir),
            "--json",
        ]
    )
    assert rc2 == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["cache_stats"] == {"hits": total_q, "misses": 0, "total": total_q}
    assert out2["api_called"] is False
    assert out2["overall_score"] == out1["overall_score"]
    assert mock_genai.decisions.calls == []

    # 4. `--no-cache` bypasses cache cleanly (`hits == 0, misses == total`)
    rc_nocache = cli_main(
        [
            "section-check",
            str(typ_file),
            "--subsection",
            "S01",
            "--cache-dir",
            str(cache_dir),
            "--no-cache",
            "--json",
        ]
    )
    assert rc_nocache == 0
    out_nocache = json.loads(capsys.readouterr().out)
    assert out_nocache["cache_stats"] == {
        "hits": 0,
        "misses": total_q,
        "total": total_q,
    }
    assert len(mock_genai.decisions.calls) == 1

    # 5. `MATH_AGENT_LINTER_NO_CACHE=1` also bypasses cache cleanly
    mock_genai.decisions.calls.clear()
    monkeypatch.setenv("MATH_AGENT_LINTER_NO_CACHE", "1")
    rc_env_nc = cli_main(
        [
            "section-check",
            str(typ_file),
            "--subsection",
            "S01",
            "--cache-dir",
            str(cache_dir),
            "--json",
        ]
    )
    assert rc_env_nc == 0
    out_env_nc = json.loads(capsys.readouterr().out)
    assert out_env_nc["cache_stats"] == {
        "hits": 0,
        "misses": total_q,
        "total": total_q,
    }
    assert len(mock_genai.decisions.calls) == 1
    monkeypatch.delenv("MATH_AGENT_LINTER_NO_CACHE", raising=False)

    # 6. `reader-check --cache-dir` also caches cleanly across runs
    mock_genai.decisions.calls.clear()
    rc_rdr1 = cli_main(
        [
            "reader-check",
            str(typ_file),
            "--subsection",
            "S01",
            "--cache-dir",
            str(cache_dir),
            "--json",
        ]
    )
    assert rc_rdr1 == 0
    rdr_out1 = json.loads(capsys.readouterr().out)
    rdr_total = rdr_out1["cache_stats"]["total"]
    assert rdr_total > 0
    assert rdr_out1["cache_stats"] == {"hits": 0, "misses": rdr_total, "total": rdr_total}
    advisory_total = rdr_out1["reader_tool_advisory"]["cache_stats"]["total"]
    assert advisory_total > 0
    assert rdr_out1["reader_tool_advisory"]["cache_stats"]["misses"] == advisory_total
    assert len(mock_genai.decisions.calls) == 2  # independent scored and advisory batches

    mock_genai.decisions.calls.clear()
    rc_rdr2 = cli_main(
        [
            "reader-check",
            str(typ_file),
            "--subsection",
            "S01",
            "--cache-dir",
            str(cache_dir),
            "--json",
        ]
    )
    assert rc_rdr2 == 0
    rdr_out2 = json.loads(capsys.readouterr().out)
    assert rdr_out2["cache_stats"] == {"hits": rdr_total, "misses": 0, "total": rdr_total}
    assert rdr_out2["reader_tool_advisory"]["cache_stats"]["hits"] == advisory_total
    assert rdr_out2["api_called"] is False
    assert mock_genai.decisions.calls == []


# ---------------------------------------------------------------------------
# 6. Atomic batch lookup/upsert > 1,000 keys & path resolution contract
# ---------------------------------------------------------------------------


def test_decision_cache_batch_chunking_and_default_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("MATH_AGENT_LINTER_CACHE_DIR", raising=False)
    assert resolve_cache_path() == DEFAULT_CACHE_PATH
    assert DEFAULT_CACHE_PATH.name == "decision_cache.sqlite3"
    assert DEFAULT_CACHE_PATH.parent.name == ".cache"
    assert CACHE_SCHEMA_VERSION == "salsa-v1"

    with DecisionCache(tmp_path / "bulk.sqlite3") as cache:
        entries: list[tuple[str, str, str, DecisionAnswer]] = []
        lookup: dict[str, str] = {}
        for i in range(1200):
            ckey = f"{i:064x}"
            qkey = f"P{i:04d}__P_voice_clarity"
            ans = DecisionAnswer(
                key=qkey,
                qtype="score",
                score=1.8,
                probabilities={"0": 0.0, "1": 0.2, "2": 0.8},
                confidence=0.93,
            )
            entries.append((ckey, "P_voice_clarity", "gemini-decision-2", ans))
            # Lookup under a renumbered question key to verify key rebinding!
            lookup[f"P{i + 10:04d}__P_voice_clarity"] = ckey

        cache.put_many(entries)
        assert cache.count() == 1200

        fetched = cache.get_many(lookup)
        assert len(fetched) == 1200
        sample_key = "P0010__P_voice_clarity"
        assert fetched[sample_key].key == sample_key
        assert fetched[sample_key].score == 1.8

    # Verify compute_question_cache_key matches compute_document_cache_keys
    doc = parse_typst_text(
        MULTI_BLOCK_SUBSECTION_TYP, mode="section-check", subsection_id="S01"
    )
    qs = build_questions(doc)
    batch_keys = compute_document_cache_keys(doc, qs)
    assert batch_keys[qs[0].key] == compute_question_cache_key(doc, qs[0])


# ---------------------------------------------------------------------------
# 7. Live Gemini Decisions API incremental cache check
# ---------------------------------------------------------------------------


def test_live_decisions_api_incremental_cache_zero_jitter_and_fast_hit(tmp_path: Path):
    load_dotenv()
    if not (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")):
        pytest.skip("GEMINI_API_KEY / GOOGLE_API_KEY not configured for live cache test")

    live_typ = tmp_path / "live_cache_probe.typ"
    live_typ.write_text(
        "== Live Cache Probe\n\n"
        "=== Energy Identity\n\n"
        "To track conservation along smooth waves, define the standard quadratic energy functional:\n"
        "$ E(u) := 1/2 integral_(bb(R)^n) |nabla u(x)|^2 d x. $\n\n"
        '#lemma(title: "Nonnegativity of Dirichlet energy")[\n'
        "For every $u in cal(S)(bb(R)^n)$, the energy satisfies $E(u) >= 0$.\n"
        "]\n\n"
        "#proof[\n"
        "The integrand $|nabla u(x)|^2$ is everywhere nonnegative on $bb(R)^n$, so its integral is nonnegative.\n"
        "]\n",
        encoding="utf-8",
    )
    doc = parse_typst_file(live_typ, mode="section-check", subsection_id="S01")
    questions = build_questions(doc, include_multimodal=False)

    with DecisionCache(tmp_path / "live_cache" / "decision_cache.sqlite3") as cache:
        c1 = DecisionClient(cache=cache)
        rep1 = evaluate_document(doc, decision_client=c1, questions=questions)
        assert c1.last_cache_stats == {
            "hits": 0,
            "misses": len(questions),
            "total": len(questions),
        }

        t0 = time.perf_counter()
        c2 = DecisionClient(cache=cache)
        rep2 = evaluate_document(doc, decision_client=c2, questions=questions)
        elapsed = time.perf_counter() - t0

        assert c2.last_cache_stats == {
            "hits": len(questions),
            "misses": 0,
            "total": len(questions),
        }
        assert elapsed < 0.25
        assert rep2.overall_score == rep1.overall_score
        assert rep2.defects == rep1.defects


def test_reader_reuse_check_invalidates_when_other_application_changes(tmp_path: Path):
    # Even a lines-only recheck must not reuse a verdict based on an older proof.
    text = MULTI_BLOCK_SUBSECTION_TYP
    line = next(i for i, s in enumerate(text.splitlines(), 1) if "apply Plancherel's theorem" in s)

    def contrast_key(source):
        doc = parse_typst_text(
            source, target_path=str(tmp_path / "sec.typ"), repo_root=tmp_path, mode="reader-check",
            subsection_id="S01", line_range=(line, line),
        )
        questions = build_questions(doc, include_multimodal=False)
        spec = next(q for q in questions if q.template_id == "P_repeated_tool_no_contrast")
        assert "first proof paragraph" in spec.instructions
        return compute_question_cache_key(doc, spec, model="test")

    assert contrast_key(text) != contrast_key(text.replace(
        "completes the estimate.", "uses the same identity in reverse.",
    ))
