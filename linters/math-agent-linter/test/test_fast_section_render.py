"""Unit and integration tests for symlink source forking and fast single-section rendering."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from math_agent_linter.catalog import build_questions
from math_agent_linter.cli import main as cli_main
from math_agent_linter.engine import (
    DecisionClient,
    MockGenAIClient,
    RenderError,
    fork_typst_sources,
    render_section_excerpt,
)
from math_agent_linter.engine.cache import compute_document_cache_keys
from math_agent_linter.engine.renderer import _is_target_file_compile_error
from math_agent_linter.parser import parse_typst_file

HAS_RENDER_TOOLS = all(
    shutil.which(bin_name) is not None
    for bin_name in ("typst", "pdftotext", "qpdf", "pdftoppm")
)


def _make_multichapter_book_repo(base_dir: Path) -> tuple[Path, Path]:
    """Create a realistic 2-chapter Typst book with cross-chapter refs, bib, and chapter wrappers."""
    repo = base_dir / "pde_mini_book"
    (repo / "chapter 1").mkdir(parents=True)
    (repo / "chapter 2").mkdir(parents=True)
    (repo / "Styles").mkdir(parents=True)
    (repo / "fonts").mkdir(parents=True)

    (repo / "Styles" / "styles.typ").write_text(
        '#let definition(title: none, body) = figure(\n'
        '  kind: "definition",\n'
        '  supplement: [Definition],\n'
        '  block(inset: 4pt)[*Definition (#title):* #body],\n'
        ')\n'
        '#let theorem(title: none, body) = figure(\n'
        '  kind: "theorem",\n'
        '  supplement: [Theorem],\n'
        '  block(inset: 4pt)[*Theorem (#title):* #body],\n'
        ')\n',
        encoding="utf-8",
    )

    (repo / "references.bib").write_text(
        "@book{Fourier,\n"
        "  author = {E. Stein and R. Shakarchi},\n"
        "  title = {Fourier Analysis: An Introduction},\n"
        "  year = {2003},\n"
        "}\n",
        encoding="utf-8",
    )

    (repo / "main.typ").write_text(
        '#import "Styles/styles.typ": *\n'
        '#let theme = sys.inputs.at("theme", default: "light")\n'
        '#set page(\n'
        '  width: 14cm,\n'
        '  height: 18cm,\n'
        '  fill: if theme == "dark" { rgb("#121212") } else { white },\n'
        ')\n'
        '#set text(fill: if theme == "dark" { rgb("#f0f0f0") } else { black })\n'
        '#set heading(numbering: "1.1 :")\n'
        '#set math.equation(numbering: "(1)")\n'
        '#show heading.where(level: 1): it => {\n'
        '  pagebreak(weak: true)\n'
        '  align(center + horizon, it)\n'
        '  pagebreak()\n'
        '}\n\n'
        '#include "chapter 1/chapter_1.typ"\n'
        '#include "chapter 2/chapter_2.typ"\n'
        '#bibliography("references.bib")\n',
        encoding="utf-8",
    )

    (repo / "chapter 1" / "chapter_1.typ").write_text(
        '= Preliminaries and Distributions\n\n'
        '#include "1.1.typ"\n',
        encoding="utf-8",
    )
    (repo / "chapter 1" / "1.1.typ").write_text(
        '#import "../Styles/styles.typ": *\n\n'
        '== Tempered Distributions\n\n'
        '#definition(title: [Distributional Derivative])[\n'
        '  Weak derivative tested against Schwartz functions.\n'
        '] <definition_of_distributional_derivative>\n\n'
        '$ hat(u)(xi) = integral u(x) e^(-i x dot xi) d x $ <unitary_fourier_transform>\n',
        encoding="utf-8",
    )

    (repo / "chapter 2" / "chapter_2.typ").write_text(
        '= Sobolev Spaces\n\n'
        '#include "2.1.typ"\n',
        encoding="utf-8",
    )
    target_path = repo / "chapter 2" / "2.1.typ"
    target_path.write_text(
        '#import "../Styles/styles.typ": *\n\n'
        '== Sobolev spaces on Euclidean space\n\n'
        'By @definition_of_distributional_derivative and @unitary_fourier_transform., '
        'we define fractional Sobolev norms using Plancherel (@Fourier).\n\n'
        '#definition(title: [Sobolev Space])[\n'
        '  $ norm(u)_(H^s)^2 = integral (1 + |xi|^2)^s |hat(u)(xi)|^2 d xi $ <sobolev_norm_eq>\n'
        '] <def_sobolev_space>\n\n'
        'As shown in @def_sobolev_space and @sobolev_norm_eq, the weight is strictly positive.\n\n'
        '#pagebreak()\n\n'
        '=== Embedding properties\n\n'
        'Second page of the Sobolev section for page-count verification.\n',
        encoding="utf-8",
    )
    return repo, target_path


# ---------------------------------------------------------------------------
# 1. Symlink-based fork_typst_sources isolation & fallback
# ---------------------------------------------------------------------------


def test_failed_section_and_book_attempts_preserve_user_pdfs(tmp_path, monkeypatch):
    repo, target = _make_multichapter_book_repo(tmp_path)
    light, dark = tmp_path / "kept.pdf", tmp_path / "kept-dark.pdf"
    light.write_bytes(b"prior light")
    dark.write_bytes(b"prior dark")
    attempts = []

    def fail(entry, output_pdf, **kwargs):
        attempts.append(Path(entry).name)
        raise RenderError(f"compile failed in {Path(entry).name}")

    monkeypatch.setattr("math_agent_linter.engine.renderer.compile_typst_to_pdf", fail)
    with pytest.raises(RenderError, match="main.typ"):
        render_section_excerpt(target, repo, compile_mode="auto", theme="both",
                               output_pdf=light, output_dark_pdf=dark, include_page_images=False)
    assert "_fast_section_entry.typ" in attempts and "main.typ" in attempts
    assert light.read_bytes() == b"prior light"
    assert dark.read_bytes() == b"prior dark"


@pytest.mark.skipif(not HAS_RENDER_TOOLS, reason="Typst and PDF tools required")
@pytest.mark.parametrize("single", [False, True])
def test_book_fork_includes_data_sources_and_tracks_their_bytes(tmp_path, single):
    repo = tmp_path / "book"
    repo.mkdir()
    target = repo / "chapter.typ"
    (repo / "main.typ").write_text('#include "chapter.typ"\n')
    inputs = {
        "Data.csv": "source,TableValue\n",
        "text.json": '{"label": "NamedValue"}',
        "input.toml": 'text = "AnotherValue"',
        "key.yaml": "text: SheetValue",
        "key.yml": "text: OtherValue",
        "name.txt": "TextValue",
        "tag.xml": "<node>NodeValue</node>",
    }
    for name, text in inputs.items():
        (repo / name).write_text(text, encoding="utf-8")
    target.write_text(
        '= Data\n\n#csv("Data.csv").first().last() #json("text.json").label\n'
        '#toml("input.toml").text #yaml("key.yaml").text #yaml("key.yml").text\n'
        '#read("name.txt") #xml("tag.xml").first().children.first()\n'
    )
    output = tmp_path / "excerpt.pdf"
    with render_section_excerpt(
        target, repo, compile_mode="book", output_pdf=output, include_page_images=False,
        verify_input=True, verify_single_include=single,
    ) as art:
        for name, text in inputs.items():
            assert art.compiled_inputs[name] == hashlib.sha256(text.encode()).hexdigest()
        content = subprocess.check_output(["pdftotext", str(output), "-"], text=True)
        assert "TableValue" in content and "NamedValue" in content and "NodeValue" in content


def test_fork_typst_sources_symlinks_unmodified_and_isolates_target(tmp_path: Path):
    repo, target = _make_multichapter_book_repo(tmp_path)
    (repo / "fonts" / "dummy.ttf").write_bytes(b"TTFDATA")

    # Case A: In-repo target (no replace_relpath)
    fork_a, mounted_a = fork_typst_sources(repo, tmp_path / "fork_a", target_path=target)
    assert mounted_a is not None
    assert (fork_a / "main.typ").is_symlink()
    assert (fork_a / "references.bib").is_symlink()
    assert (fork_a / "fonts" / "dummy.ttf").is_symlink()
    assert (fork_a / "chapter 1" / "1.1.typ").is_symlink()
    assert not mounted_a.is_symlink()
    assert mounted_a.is_file()

    # Mutating the mounted copy must NEVER mutate the original repo file
    original_text = target.read_text(encoding="utf-8")
    mounted_a.write_text("== Mutated Fork Copy\n", encoding="utf-8")
    assert target.read_text(encoding="utf-8") == original_text

    # Case B: External replacement draft via replace_relpath
    draft = tmp_path / "draft_2_1.typ"
    draft.write_text("== Replaced Sobolev Draft\nFresh content.\n", encoding="utf-8")
    fork_b, mounted_b = fork_typst_sources(
        repo,
        tmp_path / "fork_b",
        target_path=draft,
        replace_relpath="chapter 2/2.1.typ",
    )
    assert mounted_b == (fork_b / "chapter 2" / "2.1.typ").resolve()
    assert not mounted_b.is_symlink()
    assert "Fresh content." in mounted_b.read_text(encoding="utf-8")
    assert target.read_text(encoding="utf-8") == original_text


def test_fork_typst_sources_falls_back_to_copy_on_symlink_oserror(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    repo, target = _make_multichapter_book_repo(tmp_path)

    def _raise_oserror(*args, **kwargs):
        raise OSError("symlinks disabled")

    monkeypatch.setattr(os, "symlink", _raise_oserror)
    fork_root, mounted = fork_typst_sources(repo, tmp_path / "fork_copy", target_path=target)
    assert mounted is not None
    assert (fork_root / "main.typ").is_file()
    assert not (fork_root / "main.typ").is_symlink()
    assert mounted.is_file()


# ---------------------------------------------------------------------------
# 2. Fast section compilation, cross-chapter stubbing, and cache compatibility
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not HAS_RENDER_TOOLS,
    reason="typst, pdftotext, qpdf, and pdftoppm required for fast section render tests",
)
def test_fast_section_render_handles_cross_chapter_refs_and_matches_book_pages(
    tmp_path: Path,
):
    repo, target = _make_multichapter_book_repo(tmp_path)
    out_sec = tmp_path / "out_sec" / "sec.pdf"
    out_book = tmp_path / "out_book" / "book.pdf"

    # auto mode chooses fast section compile on nested multi-chapter books
    with render_section_excerpt(
        target,
        repo,
        output_pdf=out_sec,
        theme="both",
        compile_mode="auto",
        dpi=96,
    ) as sec_art:
        assert sec_art.compile_mode_used == "section"
        assert sec_art.page_range == (1, 2)
        assert sec_art.total_book_pages is None
        assert len(sec_art.page_texts) == 2
        assert len(sec_art.page_images_base64) == 2
        assert len(sec_art.dark_page_images_base64) == 2
        # Verify cross-chapter stubs rendered cleanly without blank pages or bibliography bleed
        assert "2.1 : Sobolev spaces on Euclidean space" in sec_art.page_texts[0]
        assert "Definition 0.0" in sec_art.page_texts[0]
        assert "Equation (0.0)" in sec_art.page_texts[0]
        assert "Bibliography" not in "\n".join(sec_art.page_texts)
        assert "Embedding properties" in sec_art.page_texts[1]
        # Verify Light and Dark themes are distinct
        assert sec_art.page_images_base64[0] != sec_art.dark_page_images_base64[0]

        # Check incremental cache key determinism on fast-section RenderedArtifact
        parsed = parse_typst_file(target, mode="document-check", repo_root=repo)
        questions = build_questions(parsed, include_multimodal=True)
        keys_run1 = compute_document_cache_keys(parsed, questions, rendered=sec_art)
        assert len(keys_run1) == len(questions)

    # Second fast-section run produces identical cache keys (100% cache hit compatibility)
    with render_section_excerpt(
        target,
        repo,
        theme="both",
        compile_mode="section",
        dpi=96,
    ) as sec_art2:
        assert sec_art2.compile_mode_used == "section"
        keys_run2 = compute_document_cache_keys(parsed, questions, rendered=sec_art2)
        assert keys_run2 == keys_run1

    # Compare page count against explicit compile_mode="book"
    with render_section_excerpt(
        target,
        repo,
        output_pdf=out_book,
        theme="light",
        compile_mode="book",
        dpi=96,
    ) as book_art:
        assert book_art.compile_mode_used == "book"
        assert book_art.total_book_pages is not None
        assert len(book_art.page_texts) == 2

    sec_txt = subprocess.run(
        ["pdftotext", str(out_sec), "-"], capture_output=True, text=True, check=True
    ).stdout
    assert "Tempered Distributions" not in sec_txt
    assert "Sobolev spaces on Euclidean space" in sec_txt


# ---------------------------------------------------------------------------
# 3. Genuine target errors fail fast; non-target fast errors fall back in auto
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not HAS_RENDER_TOOLS,
    reason="typst, pdftotext, qpdf, and pdftoppm required for fallback tests",
)
def test_broken_ref_and_syntax_error_in_target_fail_fast_without_book_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    repo, target = _make_multichapter_book_repo(tmp_path)
    # Introduce a genuinely nonexistent reference typo in target
    target.write_text(
        target.read_text(encoding="utf-8") + "\nSee @completely_nonexistent_label_xyz.\n",
        encoding="utf-8",
    )

    from math_agent_linter.engine import renderer as renderer_mod

    compile_calls: list[str] = []
    real_compile = renderer_mod.compile_typst_to_pdf

    def _spy_compile(entry_path, output_pdf, **kwargs):
        compile_calls.append(Path(entry_path).name)
        return real_compile(entry_path, output_pdf, **kwargs)

    monkeypatch.setattr(renderer_mod, "compile_typst_to_pdf", _spy_compile)

    with pytest.raises(RenderError, match="completely_nonexistent_label_xyz"):
        render_section_excerpt(target, repo, theme="light", compile_mode="auto", dpi=96)

    # Must fail fast on _fast_section_entry.typ without falling back to main.typ!
    assert compile_calls == ["_fast_section_entry.typ"]


@pytest.mark.skipif(
    not HAS_RENDER_TOOLS,
    reason="typst, pdftotext, qpdf, and pdftoppm required for fallback tests",
)
def test_auto_mode_falls_back_to_book_when_fast_entry_fails_outside_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    repo, target = _make_multichapter_book_repo(tmp_path)

    from math_agent_linter.engine import renderer as renderer_mod

    compile_calls: list[str] = []
    real_compile = renderer_mod.compile_typst_to_pdf

    def _fail_fast_entry(entry_path, output_pdf, **kwargs):
        name = Path(entry_path).name
        compile_calls.append(name)
        if name == "_fast_section_entry.typ":
            raise RenderError(
                "typst compile failed (exit 1) for _fast_section_entry.typ: "
                "error: unknown variable: exotic_book_helper\n"
                "  ┌─ _fast_section_entry.typ:12:3\n"
            )
        return real_compile(entry_path, output_pdf, **kwargs)

    monkeypatch.setattr(renderer_mod, "compile_typst_to_pdf", _fail_fast_entry)

    # compile_mode="auto" falls back cleanly to main.typ ("book")
    with render_section_excerpt(
        target, repo, theme="light", compile_mode="auto", dpi=96
    ) as art:
        assert art.compile_mode_used == "book"
        assert len(art.page_texts) == 2
        assert compile_calls == ["_fast_section_entry.typ", "main.typ"]

    # compile_mode="section" raises without fallback
    compile_calls.clear()
    with pytest.raises(RenderError, match="exotic_book_helper"):
        render_section_excerpt(
            target, repo, theme="light", compile_mode="section", dpi=96
        )
    assert compile_calls == ["_fast_section_entry.typ"]


def test_is_target_file_compile_error_allows_fallback_for_dynamic_cross_chapter_label(
    tmp_path: Path,
):
    fork_root = tmp_path / "fork"
    (fork_root / "chapter 1").mkdir(parents=True)
    (fork_root / "chapter 2").mkdir(parents=True)
    ch1 = fork_root / "chapter 1" / "1.1.typ"
    ch2 = fork_root / "chapter 2" / "2.1.typ"
    ch1.write_text('#my_macro("dyn_cross_label")\n', encoding="utf-8")
    ch2.write_text("See @dyn_cross_label.\n", encoding="utf-8")

    err_dyn = (
        "error: label <dyn_cross_label> does not exist in the document\n"
        "  ┌─ chapter 2/2.1.typ:1:5\n"
    )
    assert _is_target_file_compile_error(err_dyn, fork_root, {ch2}) is False

    err_typo = (
        "error: label <totally_missing_label> does not exist in the document\n"
        "  ┌─ chapter 2/2.1.typ:1:5\n"
    )
    assert _is_target_file_compile_error(err_typo, fork_root, {ch2}) is True


# ---------------------------------------------------------------------------
# 4. CLI `--compile-mode` on `render-excerpt` and `document-check`
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not HAS_RENDER_TOOLS,
    reason="typst, pdftotext, qpdf, and pdftoppm required for CLI compile-mode tests",
)
def test_cli_compile_mode_flag_on_render_excerpt_and_document_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    repo, target = _make_multichapter_book_repo(tmp_path)

    # 1. render-excerpt --compile-mode section --theme both --json
    out_sec = tmp_path / "cli_sec" / "excerpt.pdf"
    rc_sec = cli_main(
        [
            "render-excerpt",
            str(target),
            "--repo-root",
            str(repo),
            "--output-pdf",
            str(out_sec),
            "--theme",
            "both",
            "--compile-mode",
            "section",
            "--json",
        ]
    )
    assert rc_sec == 0
    payload_sec = json.loads(capsys.readouterr().out)
    assert payload_sec["compile_mode_used"] == "section"
    assert payload_sec["page_count"] == 2
    assert payload_sec["total_book_pages"] is None
    assert Path(payload_sec["output_pdf"]).is_file()
    assert Path(payload_sec["output_dark_pdf"]).is_file()

    # 2. render-excerpt --compile-mode book --json
    out_book = tmp_path / "cli_book" / "excerpt.pdf"
    rc_book = cli_main(
        [
            "render-excerpt",
            str(target),
            "--repo-root",
            str(repo),
            "--output-pdf",
            str(out_book),
            "--theme",
            "light",
            "--compile-mode",
            "book",
            "--json",
        ]
    )
    assert rc_book == 0
    payload_book = json.loads(capsys.readouterr().out)
    assert payload_book["compile_mode_used"] == "book"
    assert payload_book["page_count"] == 2
    assert payload_book["total_book_pages"] is not None

    # 3. document-check --compile-mode section --theme both --json (mocked Gemini)
    mock_genai = MockGenAIClient()
    monkeypatch.setattr(
        "math_agent_linter.cli.DecisionClient",
        lambda *a, **kw: DecisionClient(client=mock_genai, no_cache=True),
    )
    rc_doc = cli_main(
        [
            "document-check",
            str(target),
            "--repo-root",
            str(repo),
            "--theme",
            "both",
            "--compile-mode",
            "section",
            "--no-cache",
            "--json",
        ]
    )
    assert rc_doc == 0
    doc_payload = json.loads(capsys.readouterr().out)
    assert doc_payload["passed"] is True
    assert len(mock_genai.decisions.calls) >= 1
    sent_input = mock_genai.decisions.calls[0]["input"]
    img_blocks = [p for p in sent_input if isinstance(p, dict) and p.get("type") == "image"]
    assert len(img_blocks) == 4  # 2 pages * 2 themes


@pytest.mark.skipif(not HAS_RENDER_TOOLS, reason="requires the native Typst and PDF tools")
@pytest.mark.parametrize("layout", ["local-page", "last-float", "interior"])
def test_verified_excerpt_ends_on_the_last_physical_page_of_its_content(tmp_path: Path, layout: str):
    repo = tmp_path / "book"
    repo.mkdir()
    entry = repo / "main.typ"
    target = repo / "chapter.typ"
    page = "#set page(width: 166mm, height: 197mm, margin: 17mm)\n"
    before = "#set page(fill: white)\n" if layout == "local-page" else page
    after = "#pagebreak()\n= Appendix\n\nOutside" if layout == "interior" else ""
    entry.write_text(before + '#include "chapter.typ" // excerpt\n' + after, encoding="utf-8")
    content = "= Motion\n\nTrajectory.\n"
    if layout == "local-page":
        content = page + content
    else:
        content += "#block(height: 110mm)[Body]\n#place(bottom, float: true, block(height: 60mm)[Diagram])\n"
    target.write_text(content, encoding="utf-8")
    output = tmp_path / "excerpt.pdf"
    with render_section_excerpt(
        target, repo, output_pdf=output, compile_mode="book",
        verify_input=True, verify_single_include=True, include_page_images=False,
    ):
        pages = int(subprocess.check_output(["qpdf", "--show-npages", str(output)]))
        text = subprocess.check_output(["pdftotext", str(output), "-"], text=True)
    assert pages == (1 if layout == "local-page" else 2)
    assert "Trajectory" in text and "Outside" not in text
    if layout != "local-page":
        assert "Diagram" in text.split("\f")[1]
    assert target.read_text(encoding="utf-8") == content


def test_verify_input_rejects_duplicate_nonliteral_includes_and_reports_compiled_inputs(tmp_path: Path):
    """BLOCKER regressions: excerpt-coverage (all Typst include forms) and stale-book-dependencies."""
    repo = tmp_path / "book_dup"
    repo.mkdir()
    (repo / "macros.typ").write_text("#let tag = [verified]\n", encoding="utf-8")
    (repo / "wrap.typ").write_text('#include "chapter.typ"\n', encoding="utf-8")
    target = repo / "chapter.typ"
    target.write_text('#import "macros.typ": tag\n= Chapter One\n\nBody #tag.\n', encoding="utf-8")
    (repo / "main.typ").write_text('#include "wrap.typ"\n', encoding="utf-8")

    # 1. Valid single inclusion via intermediate wrapper reports full compiled_inputs (main, wrap, macros).
    out_ok = tmp_path / "ok.pdf"
    with render_section_excerpt(
        target,
        repo,
        output_pdf=out_ok,
        theme="both",
        compile_mode="book",
        verify_input=True,
        verify_single_include=True,
        include_page_images=False,
    ) as art:
        assert art.compiled_inputs is not None
        assert set(art.compiled_inputs) == {"main.typ", "wrap.typ", "macros.typ"}

    # 2. Duplicate inclusion via ANY non-line-level Typst form must fail closed under --verify-single-include,
    #    and must NOT overwrite an existing output_pdf or create an unverified output_pdf.
    duplicate_forms = [
        '#(include "chapter.typ")',
        '#include("chapter.typ")',
        '#if true { include "chapter.typ" }',
        '#box[#include "chapter.typ"]',
    ]
    sentinel = tmp_path / "sentinel.pdf"
    sentinel.write_bytes(b"%PDF-1.4 ORIGINAL SENTINEL\n")
    for idx, dup in enumerate(duplicate_forms):
        (repo / "main.typ").write_text(f'#include "wrap.typ"\n{dup}\n', encoding="utf-8")
        dest = sentinel if idx == 0 else tmp_path / f"dup_{idx}.pdf"
        with pytest.raises(RenderError, match="outside or beyond the single verified excerpt include"):
            render_section_excerpt(
                target,
                repo,
                output_pdf=dest,
                theme="light",
                compile_mode="book",
                verify_input=True,
                verify_single_include=True,
                include_page_images=False,
            )
        if idx == 0:
            assert sentinel.read_bytes() == b"%PDF-1.4 ORIGINAL SENTINEL\n"
        else:
            assert not dest.exists()


def test_renderer_edge_cases_quotes_nonliteral_verify_input_packages_symlinks_and_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """Regressions for all 6 linter edge cases from PR #19 merge review."""
    from math_agent_linter.cli import main as cli_main

    # (1) Plain --verify-input (without --verify-single-include) allows #(include ...) for general book compile.
    repo = tmp_path / "book_nonliteral"
    repo.mkdir()
    target = repo / "chapter.typ"
    target.write_text("= Chapter One\n\nBody text.\n", encoding="utf-8")
    (repo / "main.typ").write_text('#(include "chapter.typ")\n', encoding="utf-8")
    with render_section_excerpt(
        target,
        repo,
        output_pdf=tmp_path / "nonliteral.pdf",
        theme="light",
        compile_mode="book",
        verify_input=True,
        verify_single_include=False,
        include_page_images=False,
    ) as art:
        assert art.compiled_inputs is not None
        assert "main.typ" in art.compiled_inputs

    # (2) Unmatched Typst markup double quote `"` before literal #include must NOT hide the include.
    (repo / "main.typ").write_text('Opening "unclosed quote in prose\n#include "chapter.typ"\n', encoding="utf-8")
    with render_section_excerpt(
        target,
        repo,
        output_pdf=tmp_path / "quotes.pdf",
        theme="both",
        compile_mode="book",
        verify_input=True,
        verify_single_include=True,
        include_page_images=False,
    ) as art:
        assert art.compiled_inputs is not None
        assert "main.typ" in art.compiled_inputs

    # (3) Legitimate Typst package cache dependencies (@preview/...) are allowed and hashed.
    pkg_cache = tmp_path / "typst-pkg-cache"
    pkg_dir = pkg_cache / "preview" / "demo" / "0.1.0"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "typst.toml").write_text(
        '[package]\nname = "demo"\nversion = "0.1.0"\nentrypoint = "lib.typ"\n',
        encoding="utf-8",
    )
    (pkg_dir / "lib.typ").write_text("#let badge() = [PKG-OK]\n", encoding="utf-8")
    monkeypatch.setenv("TYPST_PACKAGE_CACHE_PATH", str(pkg_cache))
    (repo / "main.typ").write_text(
        '#import "@preview/demo:0.1.0": badge\n#badge()\n#include "chapter.typ"\n',
        encoding="utf-8",
    )
    with render_section_excerpt(
        target,
        repo,
        output_pdf=tmp_path / "pkg.pdf",
        theme="light",
        compile_mode="book",
        verify_input=True,
        verify_single_include=True,
        include_page_images=False,
    ) as art:
        assert art.compiled_inputs is not None
        assert "@package-cache/preview/demo/0.1.0/lib.typ" in art.compiled_inputs

    # (4) Out-of-tree symlink inside repo is never copied into fork_root.
    outside = tmp_path / "outside_secret.typ"
    outside.write_text("#let secret = [OUTSIDE]\n", encoding="utf-8")
    (repo / "leak.typ").symlink_to(outside)
    (repo / "main.typ").write_text('#import "leak.typ": secret\n#secret\n#include "chapter.typ"\n', encoding="utf-8")
    with pytest.raises(RenderError):
        render_section_excerpt(
            target,
            repo,
            output_pdf=tmp_path / "leak.pdf",
            theme="light",
            compile_mode="book",
            verify_input=True,
            verify_single_include=True,
            include_page_images=False,
        )

    # (4b) Intra-repo symlink records BOTH its real target hash and its symlink->target binding.
    (repo / "leak.typ").unlink()
    (repo / "style_real.typ").write_text("#let sty = [STY-OK]\n", encoding="utf-8")
    (repo / "style_alias.typ").symlink_to(repo / "style_real.typ")
    (repo / "main.typ").write_text(
        '#import "style_alias.typ": sty\n#sty\n#show heading: _ => [Renamed Rendered Title]\n#include "chapter.typ"\n',
        encoding="utf-8",
    )
    with render_section_excerpt(
        target,
        repo,
        output_pdf=tmp_path / "intra_symlink.pdf",
        theme="light",
        compile_mode="book",
        verify_input=True,
        verify_single_include=True,
        include_page_images=False,
    ) as art:
        assert art.compiled_inputs is not None
        assert "style_real.typ" in art.compiled_inputs
        assert art.compiled_inputs.get("style_alias.typ") == "symlink->style_real.typ"

    # (4c) Partial re-rendering of candidate (e.g. .children.first() duplicating only heading) must fail closed.
    (repo / "main.typ").write_text(
        '#include "chapter.typ"\n#pagebreak()\n#(include "chapter.typ").children.first()\n',
        encoding="utf-8",
    )
    with pytest.raises(RenderError, match="outside or beyond the single verified excerpt include"):
        render_section_excerpt(
            target,
            repo,
            output_pdf=tmp_path / "partial_dup.pdf",
            theme="light",
            compile_mode="book",
            verify_input=True,
            verify_single_include=True,
            include_page_images=False,
        )

    # (4d) Duplicate inclusion via intra-repo symlink alias pointing to target must fail closed.
    (repo / "chapter_alias.typ").symlink_to(target)
    (repo / "main.typ").write_text(
        '#include "chapter.typ"\n#pagebreak()\n#include "chapter_alias.typ"\n',
        encoding="utf-8",
    )
    with pytest.raises(RenderError, match="outside or beyond the single verified excerpt include"):
        render_section_excerpt(
            target,
            repo,
            output_pdf=tmp_path / "alias_dup.pdf",
            theme="light",
            compile_mode="book",
            verify_input=True,
            verify_single_include=True,
            include_page_images=False,
        )
    (repo / "chapter_alias.typ").unlink()

    # (5) Standalone document-check with --logical-target and --render-root (no main.typ) mounts outside candidate.
    standalone_root = tmp_path / "standalone_repo"
    standalone_root.mkdir()
    (standalone_root / "macros.typ").write_text("#let s_ok = [STANDALONE-OK]\n", encoding="utf-8")
    logical_file = standalone_root / "note.typ"
    logical_file.write_text('#import "macros.typ": s_ok\n= Original\n\n#s_ok\n', encoding="utf-8")
    candidate_copy = tmp_path / "outside_candidate.typ"
    candidate_copy.write_text('#import "macros.typ": s_ok\n= Candidate\n\n#s_ok\n', encoding="utf-8")
    from math_agent_linter.engine.decision_client import DecisionClient
    from test_engine import MockGenAIClient

    monkeypatch.setattr(
        "math_agent_linter.cli.DecisionClient",
        lambda *a, **kw: DecisionClient(client=MockGenAIClient(), no_cache=True),
    )
    rc_sa = cli_main([
        "document-check",
        str(candidate_copy),
        "--logical-target",
        str(logical_file),
        "--repo-root",
        str(standalone_root),
        "--render-root",
        str(standalone_root),
        "--no-cache",
        "--json",
    ])
    assert rc_sa == 0
    assert json.loads(capsys.readouterr().out)["passed"] is True

    # (6) document-check --compile-mode book --verify-input --dry-run must fail closed (exit 2).
    (repo / "main.typ").write_text('#include "chapter.typ"\n', encoding="utf-8")
    rc = cli_main([
        "document-check",
        str(target),
        "--repo-root",
        str(repo),
        "--compile-mode",
        "book",
        "--verify-input",
        "--dry-run",
        "--json",
    ])
    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is False
