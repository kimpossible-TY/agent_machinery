"""Unit and integration tests for multimodal dark-theme rendering, page index mapping, and strict CLI compile gating."""

from __future__ import annotations

import base64
import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from math_agent_linter.catalog import TEMPLATES_BY_ID, build_questions
from math_agent_linter.cli import main as cli_main
from math_agent_linter.engine.decision_client import (
    DEFAULT_DECISION_MODEL,
    DecisionClient,
    MockGenAIClient,
    build_decision_input,
    load_dotenv,
)
from math_agent_linter.engine.renderer import (
    RenderedArtifact,
    build_rendered_page_index,
    extract_pdf_page_texts,
    map_blocks_to_excerpt_pages,
    render_section_excerpt,
)
from math_agent_linter.parser import parse_typst_file


def _make_multipage_book_repo(base_dir: Path) -> tuple[Path, Path]:
    """Create a 3-section book repo where Section 2 spans 3 excerpt pages (Book Pages 2-4)."""
    repo = base_dir / "book_repo"
    (repo / "chapters").mkdir(parents=True)

    (repo / "macros.typ").write_text(
        '#let definition(title: none, body) = block[*Definition (#title) :* #body]\n'
        '#let lemma(title: none, body) = block[*Lemma (#title) :* #body]\n'
        '#let proof(body) = block[_Proof._ #body]\n'
        '#let paragraph_tab = h(1em)\n',
        encoding="utf-8",
    )

    (repo / "main.typ").write_text(
        '#let theme = sys.inputs.at("theme", default: "light")\n'
        '#set page(width: 14cm, height: 18cm, fill: if theme == "dark" { rgb("#121212") } else { white })\n'
        '#set text(fill: if theme == "dark" { rgb("#f0f0f0") } else { black })\n'
        '#set heading(numbering: "1.1 :")\n'
        "= Analysis Notes\n"
        '#include "chapters/sec1.typ"\n'
        "#pagebreak()\n"
        '#include "chapters/sec2.typ"\n'
        "#pagebreak()\n"
        '#include "chapters/sec3.typ"\n',
        encoding="utf-8",
    )
    (repo / "chapters" / "sec1.typ").write_text(
        "== Preparatory Preliminaries\n\nOpening chapter setup text before the target section.\n",
        encoding="utf-8",
    )
    sec2_path = repo / "chapters" / "sec2.typ"
    sec2_path.write_text(
        '#import "../macros.typ": *\n\n'
        "== Oscillatory Integrals and Stationary Phase\n\n"
        "We begin on the opening excerpt page by studying oscillatory behaviour of smooth waves.\n\n"
        "#figure(\n"
        "  rect(inset: 6pt)[Phase oscillation schematic diagram],\n"
        "  caption: [Schematic profile of high-frequency phase cancellation.],\n"
        ")\n\n"
        "$ I(lambda) = integral_(bb(R)^n) e^(i lambda phi(x)) a(x) d x $\n\n"
        "#pagebreak()\n\n"
        "=== Non-stationary phase localization\n\n"
        "When the phase gradient never vanishes on the support, repeated integration by parts yields rapid decay.\n\n"
        '#lemma(title: "Non-stationary integration operator")[\n'
        "For smooth compactly supported amplitude functions with nonvanishing phase gradient,\n"
        "$ L u(x) = (1 / (i |nabla phi(x)|^2)) nabla phi(x) dot nabla u(x) $\n"
        "]\n\n"
        "#proof[\n"
        "Direct differentiation of the exponential phase factor confirms the identity.\n"
        "]\n\n"
        "#pagebreak()\n\n"
        "=== Stationary critical point asymptotics\n\n"
        "Near an isolated nondegenerate critical point, quadratic Taylor expansion governs the leading term.\n\n"
        '#definition(title: "Nondegenerate Hessian signature")[\n'
        "The signature of the symmetric Hessian matrix determines the limiting oscillatory phase shift.\n"
        "]\n\n"
        "$ det nabla^2 phi(x_0) != 0 $\n",
        encoding="utf-8",
    )
    (repo / "chapters" / "sec3.typ").write_text(
        "== Subsequent Dispersive Estimates\n\nTrailing chapter material excluded from the slice.\n",
        encoding="utf-8",
    )
    return repo, sec2_path


# ---------------------------------------------------------------------------
# (a) theme="both" dark + light PNG rendering and labeled multimodal blocks
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    any(shutil.which(b) is None for b in ("typst", "pdftotext", "qpdf", "pdftoppm")),
    reason="Typst and PDF tools required",
)
def test_dark_pagination_uses_dark_book_offset_and_figure_page(tmp_path, capsys):
    repo, target = _make_multipage_book_repo(tmp_path)
    dark_break = '#if sys.inputs.at("theme", default: "light") == "dark" { pagebreak() }\n'
    first = target.with_name("sec1.typ")
    first.write_text(first.read_text() + "\n" + dark_break + "Prior text.\n")
    target.write_text(target.read_text().replace("#figure(", dark_break + "#figure("))
    doc = parse_typst_file(target, mode="document-check", repo_root=repo)
    with render_section_excerpt(target, repo, theme="both", compile_mode="book", dpi=72) as art:
        media = art.to_multimodal_blocks(blocks=doc.blocks)
        labels = [p["text"] for p in media if p["type"] == "text"]
        light, dark = labels[0].split("Rendered Theme: Dark")
        assert "Rendered Theme: Light" in light
        assert any("[V01]" in s and "Excerpt Page 1 (Book Page 2)" in s for s in light.splitlines())
        assert any("[V01]" in s and "Excerpt Page 2 (Book Page 4)" in s for s in dark.splitlines())
        assert "Excerpt Page 2 of 4 — Dark Theme (Book Page 4)" in labels
        assert "Schematic profile" in art.dark_page_texts[1]

    args = ["render-excerpt", str(target), "--repo-root", str(repo),
            "--output-pdf", str(tmp_path / "out.pdf"), "--theme", "both", "--compile-mode", "book"]
    assert cli_main([*args, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert (report["page_start"], report["page_end"], report["page_count"]) == (2, 4, 3)
    assert (report["dark_page_start"], report["dark_page_end"], report["dark_page_count"]) == (3, 6, 4)
    assert report["dark_total_book_pages"] == report["total_book_pages"] + 2
    for prefix, key, offset in (("", "output_pdf", 0), ("dark_", "output_dark_pdf", 1)):
        texts = extract_pdf_page_texts(Path(report[key]))
        assert len(texts) == report[prefix + "page_count"]
        assert "Schematic profile" in texts[offset]
    assert cli_main(args) == 0
    summary = capsys.readouterr().out
    assert "Light pages: 2-4" in summary and "Dark pages: 3-6" in summary


def test_to_multimodal_blocks_emits_labeled_light_and_dark_themes_and_validates_sdk():
    from google.genai._gaos.types.decisions import CreateDecisionRequest

    art = RenderedArtifact(
        page_images_base64=["QUJD", "REVG"],
        dark_page_images_base64=["R0hJ", "SktM"],
        page_range=(227, 228),
        theme="both",
    )
    blocks = art.to_multimodal_blocks(prefer="images", resolution="high")

    # 2 pages * (light label + light image + dark label + dark image) = 8 parts
    assert len(blocks) == 8
    text_labels = [b["text"] for b in blocks if b["type"] == "text"]
    img_parts = [b for b in blocks if b["type"] == "image"]

    assert len(text_labels) == 4
    assert len(img_parts) == 4
    assert "Excerpt Page 1 of 2 — Light Theme" in text_labels[0]
    assert "Book Page 227" in text_labels[0]
    assert "Excerpt Page 1 of 2 — Dark Theme" in text_labels[1]
    assert "Book Page 227" in text_labels[1]
    assert "Excerpt Page 2 of 2 — Light Theme" in text_labels[2]
    assert "Book Page 228" in text_labels[2]
    assert "Excerpt Page 2 of 2 — Dark Theme" in text_labels[3]
    assert "Book Page 228" in text_labels[3]
    assert [p["data"] for p in img_parts] == ["QUJD", "R0hJ", "REVG", "SktM"]

    # Validate full request against google-genai SDK Pydantic schema
    req = CreateDecisionRequest.model_validate(
        {
            "model": DEFAULT_DECISION_MODEL,
            "input": [{"type": "text", "text": "Document context"}, *blocks],
            "questions": {
                "V01__V_rendered_legibility": {
                    "type": "score",
                    "instructions": "Evaluate [V01].",
                    "criteria": ["0 - bad", "1 - ok", "2 - clean"],
                }
            },
        }
    )
    assert req.model == DEFAULT_DECISION_MODEL
    assert isinstance(req.input, list)
    assert len(req.input) == 9


@pytest.mark.skipif(
    any(shutil.which(b) is None for b in ("typst", "pdftotext", "qpdf", "pdftoppm")),
    reason="typst, pdftotext, qpdf, and pdftoppm required for live excerpt rendering test",
)
def test_render_section_excerpt_theme_both_populates_light_dark_pngs_and_page_texts(
    tmp_path: Path,
):
    repo, sec2_path = _make_multipage_book_repo(tmp_path)
    out_light = tmp_path / "artifacts" / "sec2.pdf"

    with render_section_excerpt(
        sec2_path,
        repo,
        output_pdf=out_light,
        theme="both",
        dpi=96,
    ) as art:
        assert art.theme == "both"
        assert art.page_range == (2, 4)
        assert len(art.page_image_paths) == 3
        assert len(art.page_images_base64) == 3
        assert len(art.dark_page_image_paths) == 3
        assert len(art.dark_page_images_base64) == 3
        assert len(art.page_texts) == 3

        # Light and dark PNGs must both be valid PNG files and visually distinct
        for lp, dp, lb64, db64 in zip(
            art.page_image_paths,
            art.dark_page_image_paths,
            art.page_images_base64,
            art.dark_page_images_base64,
            strict=True,
        ):
            assert lp.is_file() and dp.is_file()
            l_raw = base64.b64decode(lb64)
            d_raw = base64.b64decode(db64)
            assert l_raw.startswith(b"\x89PNG\r\n\x1a\n")
            assert d_raw.startswith(b"\x89PNG\r\n\x1a\n")
            assert lb64 != db64

        assert "Oscillatory Integrals" in art.page_texts[0]
        assert "Non-stationary phase localization" in art.page_texts[1]
        assert "Stationary critical point asymptotics" in art.page_texts[2]

        mm_blocks = art.to_multimodal_blocks(prefer="images", resolution="medium")
        mm_texts = [b["text"] for b in mm_blocks if b["type"] == "text"]
        mm_imgs = [b for b in mm_blocks if b["type"] == "image"]
        assert len(mm_imgs) == 6  # 3 light + 3 dark
        assert any("Excerpt Page 1 of 3 — Light Theme" in t for t in mm_texts)
        assert any("Excerpt Page 1 of 3 — Dark Theme" in t for t in mm_texts)
        assert any("Excerpt Page 3 of 3 — Dark Theme" in t for t in mm_texts)

        light_tmp = art.page_image_paths[0]
        dark_tmp = art.dark_page_image_paths[0]

    assert not light_tmp.exists()
    assert not dark_tmp.exists()
    assert out_light.is_file()
    assert out_light.with_name("sec2_dark.pdf").is_file()


# ---------------------------------------------------------------------------
# (b) document-check hard-fails (exit 2) on compile/render error
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    shutil.which("typst") is None,
    reason="typst required to verify compile failure handling",
)
def test_document_check_compile_error_exits_2_without_downgrading(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    mock_genai = MockGenAIClient()
    monkeypatch.setattr(
        "math_agent_linter.cli.DecisionClient",
        lambda *a, **kw: DecisionClient(client=mock_genai),
    )

    # Case 1: Standalone uncompilable Typst file (no --repo-root, no --output-pdf)
    broken_standalone = tmp_path / "broken_standalone.typ"
    broken_standalone.write_text(
        "== Broken Section\n\n#unknown_nonexistent_macro_xyz[uncompilable]\n$ unclosed_math \n",
        encoding="utf-8",
    )
    rc_standalone = cli_main(["document-check", str(broken_standalone)])
    captured_standalone = capsys.readouterr()
    assert rc_standalone == 2
    assert "Warning: skipping multimodal render" not in captured_standalone.err
    assert "Error rendering Typst document" in captured_standalone.err
    assert mock_genai.decisions.calls == []

    # Case 2: Uncompilable file INSIDE a book repo WITHOUT --output-pdf or --replace-in-repo
    # (the exact explicit_excerpt_req == False regression)
    repo, sec2_path = _make_multipage_book_repo(tmp_path)
    sec2_path.write_text(
        "== Broken In-Repo Section\n\n#undefined_book_macro_abc(123)\n",
        encoding="utf-8",
    )
    rc_in_repo = cli_main(
        [
            "document-check",
            str(sec2_path),
            "--repo-root",
            str(repo),
            "--json",
        ]
    )
    captured_repo = capsys.readouterr()
    assert rc_in_repo == 2
    assert "Warning: skipping multimodal render" not in captured_repo.err
    assert "Error rendering section excerpt" in captured_repo.err
    err_json = json.loads(captured_repo.out)
    assert err_json["exit_code"] == 2
    assert err_json["passed"] is False
    assert "error" in err_json
    assert mock_genai.decisions.calls == []

    # Case 3: --dry-run (without --pdf) still succeeds for offline payload inspection
    rc_dry = cli_main(["document-check", str(broken_standalone), "--dry-run"])
    _ = capsys.readouterr()
    assert rc_dry == 0


# ---------------------------------------------------------------------------
# (c) Deterministic [Rendered Page Index] mapping + CLI & live Decisions API
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    any(shutil.which(b) is None for b in ("typst", "pdftotext", "qpdf", "pdftoppm")),
    reason="typst, pdftotext, qpdf, and pdftoppm required for page index integration test",
)
def test_rendered_page_index_maps_blocks_accurately_and_wires_through_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    from google.genai._gaos.types.decisions import CreateDecisionRequest

    repo, sec2_path = _make_multipage_book_repo(tmp_path)
    parsed_doc = parse_typst_file(sec2_path, mode="document-check", repo_root=repo)

    with render_section_excerpt(sec2_path, repo, theme="both", dpi=96) as art:
        page_map = map_blocks_to_excerpt_pages(parsed_doc.blocks, art.page_texts)
        index_text = art.build_page_index(parsed_doc.blocks)

    assert "[Rendered Page Index]" in index_text
    assert "Book Pages 2-4" in index_text
    assert "Rendered Themes: Light + Dark" in index_text

    # S00 + V01 + first equation are on Excerpt Page 1 (Book Page 2)
    assert page_map["S00"] == (1, 1)
    assert page_map["V01"] == (1, 1)
    # S01 + B01 are on Excerpt Page 2 (Book Page 3)
    assert page_map["S01"] == (2, 2)
    assert page_map["B01"] == (2, 2)
    # S02 + B02 + final equation are on Excerpt Page 3 (Book Page 4)
    assert page_map["S02"] == (3, 3)
    assert page_map["B02"] == (3, 3)

    e_blocks = [b for b in parsed_doc.blocks if b.kind == "E"]
    assert len(e_blocks) >= 3
    assert page_map[e_blocks[0].block_id] == (1, 1)
    assert page_map[e_blocks[1].block_id] == (2, 2)
    assert page_map[e_blocks[-1].block_id] == (3, 3)

    for b in parsed_doc.blocks:
        if b.kind in ("S", "V", "B", "E"):
            assert f"[{b.block_id}]" in index_text

    assert "Excerpt Page 1 (Book Page 2)" in index_text
    assert "Excerpt Page 2 (Book Page 3)" in index_text
    assert "Excerpt Page 3 (Book Page 4)" in index_text

    # Verify CLI `document-check --theme both` sends [Rendered Page Index] + 6 light/dark PNGs
    mock_genai = MockGenAIClient()
    monkeypatch.setattr(
        "math_agent_linter.cli.DecisionClient",
        lambda *a, **kw: DecisionClient(client=mock_genai),
    )
    rc = cli_main(
        [
            "document-check",
            str(sec2_path),
            "--repo-root",
            str(repo),
            "--theme",
            "both",
            "--json",
        ]
    )
    assert rc == 0
    _ = json.loads(capsys.readouterr().out)
    assert len(mock_genai.decisions.calls) >= 1

    call_payload = mock_genai.decisions.calls[0]
    CreateDecisionRequest.model_validate(call_payload)

    sent_input = call_payload["input"]
    assert isinstance(sent_input, list)
    text_parts = [p["text"] for p in sent_input if p["type"] == "text"]
    img_parts = [p for p in sent_input if p["type"] == "image"]

    assert len(img_parts) == 6  # 3 pages * 2 themes
    assert any("[Rendered Page Index]" in t for t in text_parts)
    assert any("Excerpt Page 1 of 3 — Light Theme" in t for t in text_parts)
    assert any("Excerpt Page 1 of 3 — Dark Theme" in t for t in text_parts)
    assert any("Excerpt Page 3 of 3 — Dark Theme" in t for t in text_parts)


def test_build_decision_input_accepts_explicit_page_index_without_duplication():
    repo_doc = parse_typst_file
    _ = repo_doc
    index_sample = build_rendered_page_index([], [])
    assert index_sample == ""

    from math_agent_linter.models import BlockSpan, ParsedDocument

    doc = ParsedDocument(
        target_path="sec.typ",
        mode="document-check",
        tagged_text="[S01] === Intro\n[V01] #figure([])",
        blocks=[
            BlockSpan(block_id="S01", kind="S", subsection_id="S01", line_start=1, line_end=5, text="=== Intro"),
            BlockSpan(block_id="V01", kind="V", subsection_id="S01", line_start=2, line_end=4, text="#figure([])"),
        ],
    )
    idx_txt = build_rendered_page_index(doc.blocks, ["Intro page content"], page_range=(10, 10), theme="both")
    assert "[Rendered Page Index]" in idx_txt
    assert "Excerpt Page 1 (Book Page 10)" in idx_txt

    media = [
        {"type": "text", "text": idx_txt},
        {"type": "text", "text": "Excerpt Page 1 of 1 — Light Theme"},
        {"type": "image", "data": "QUJD", "mime_type": "image/png", "resolution": "high"},
    ]
    built = build_decision_input(doc, media_blocks=media, page_index_text=idx_txt)
    assert isinstance(built, list)
    # Must not duplicate [Rendered Page Index] when already inside media_blocks
    idx_occurrences = [
        b for b in built if b.get("type") == "text" and "[Rendered Page Index]" in b.get("text", "")
    ]
    assert len(idx_occurrences) == 1


@pytest.mark.skipif(
    any(shutil.which(b) is None for b in ("typst", "pdftotext", "qpdf", "pdftoppm")),
    reason="typst, pdftotext, qpdf, and pdftoppm required for live multimodal API smoke test",
)
def test_live_decisions_api_accepts_labeled_light_and_dark_multimodal_payload(
    tmp_path: Path,
):
    load_dotenv()
    if not (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")):
        pytest.skip("GEMINI_API_KEY / GOOGLE_API_KEY not configured for live API test")

    repo, sec2_path = _make_multipage_book_repo(tmp_path)
    parsed_doc = parse_typst_file(sec2_path, mode="document-check", repo_root=repo)

    with render_section_excerpt(sec2_path, repo, theme="both", dpi=96) as art:
        media_blocks = art.to_multimodal_blocks(
            prefer="images",
            resolution="medium",
            include_labels=True,
            blocks=parsed_doc.blocks,
        )

    v_spec = TEMPLATES_BY_ID["V_rendered_legibility"].instantiate("V01")
    client = DecisionClient()
    answers = client.evaluate(parsed_doc, [v_spec], media_blocks=media_blocks)
    assert v_spec.key in answers
    ans = answers[v_spec.key]
    assert ans.qtype == "score"
    assert ans.score is not None and 0.0 <= ans.score <= 2.0
    assert 0.0 <= ans.confidence <= 1.0
    assert len(build_questions(parsed_doc, include_multimodal=True)) > 0
