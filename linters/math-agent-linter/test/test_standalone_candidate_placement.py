"""Offline regression tests for standalone candidate mount selection.

The real CLI and renderer path runs; only the external Typst/PDF binaries and
the Decisions API client are replaced with deterministic local fixtures.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from math_agent_linter.cli import main as cli_main
from math_agent_linter.engine import DecisionClient, MockGenAIClient, RenderError
from math_agent_linter.engine import renderer


_IMPORT_RE = re.compile(r'#(?:import|include)\s+"([^"]+)"')
_FILE_PNG = b"\x89PNG\r\n\x1a\nfixture"


def _install_offline_compiler(monkeypatch: pytest.MonkeyPatch) -> tuple[list[dict], dict[Path, str]]:
    """Replace only external compiler/PDF tools with a deterministic resolver."""
    compiles: list[dict] = []
    compiled_texts: dict[Path, str] = {}

    def fake_compile(
        target_path,
        output_pdf,
        *,
        repo_root=None,
        font_paths=(),
        sys_inputs=None,
        typst_bin="typst",
        required_input=None,
        creation_timestamp=None,
        dependencies_out=None,
        **_kwargs,
    ):
        target = Path(target_path).resolve()
        source = target.read_text(encoding="utf-8")
        resolved_dependencies: list[dict] = []
        for raw_dep in _IMPORT_RE.findall(source):
            if raw_dep.startswith("/"):
                assert repo_root is not None
                dep = Path(
                    os.path.normpath(
                        str(Path(repo_root).resolve() / raw_dep.lstrip("/"))
                    )
                )
            else:
                dep = Path(os.path.normpath(str(target.parent / raw_dep)))
            if not dep.exists() or not dep.is_file():
                raise RenderError(
                    f"offline fixture missing relative dependency {raw_dep!r} "
                    f"from {target}"
                )
            resolved_dependencies.append(
                {
                    "specifier": raw_dep,
                    "path": dep,
                    "text": dep.read_text(encoding="utf-8"),
                }
            )
        out = Path(output_pdf).resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"%PDF-1.4 offline fixture\n")
        combined = source + "\n" + "\n".join(d["text"] for d in resolved_dependencies)
        compiled_texts[out] = combined
        compiles.append(
            {
                "target": target,
                "repo_root": Path(repo_root).resolve() if repo_root is not None else None,
                "source": source,
                "dependencies": resolved_dependencies,
                "text": combined,
            }
        )
        if dependencies_out is not None:
            dependencies_out.extend([target, *(d["path"] for d in resolved_dependencies)])
        return out

    def fake_png_pages(pdf_path, output_dir, *, dpi=150, pdftoppm_bin="pdftoppm", **_kwargs):
        out_dir = Path(output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        page = out_dir / "page-1.png"
        page.write_bytes(_FILE_PNG)
        return [page]

    def fake_page_texts(pdf_path, *, max_pages=None, pdftotext_bin="pdftotext"):
        return [compiled_texts[Path(pdf_path).resolve()]]

    monkeypatch.setattr(renderer, "compile_typst_to_pdf", fake_compile)
    monkeypatch.setattr(renderer, "pdf_to_png_pages", fake_png_pages)
    monkeypatch.setattr(renderer, "_try_extract_pdf_page_texts", fake_page_texts)
    return compiles, compiled_texts


def _install_offline_decision_client(monkeypatch: pytest.MonkeyPatch) -> None:
    mock = MockGenAIClient()
    monkeypatch.setattr(
        "math_agent_linter.cli.DecisionClient",
        lambda *args, **kwargs: DecisionClient(client=mock, no_cache=True),
    )


def _write_repo(tmp_path: Path) -> tuple[Path, Path, Path]:
    repo = tmp_path / "repo"
    chapters = repo / "chapters"
    chapters.mkdir(parents=True)
    (chapters / "lib.typ").write_text(
        "#let marker = [LOGICAL-DEPENDENCY]\n", encoding="utf-8"
    )
    section = chapters / "section.typ"
    section.write_text(
        '= Original section\n\n#import "lib.typ": marker\n#marker\n\n'
        "Original logical text.\n",
        encoding="utf-8",
    )
    return repo, chapters, section


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _run_document_check(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    repo: Path,
    target: Path,
    logical_target: Path | None = None,
    render_root: Path | None = None,
    replace_in_repo: str | None = None,
) -> tuple[int, str, str, list[dict]]:
    compiles, _ = _install_offline_compiler(monkeypatch)
    _install_offline_decision_client(monkeypatch)
    argv = [
        "document-check",
        str(target),
        "--repo-root",
        str(repo),
        "--render-root",
        str(render_root or repo),
        "--no-cache",
        "--json",
    ]
    if logical_target is not None:
        argv.extend(["--logical-target", str(logical_target)])
    if replace_in_repo is not None:
        argv.extend(["--replace-in-repo", replace_in_repo])
    rc = cli_main(argv)
    captured = capsys.readouterr()
    return rc, captured.out, captured.err, compiles


@pytest.mark.parametrize("decoy", [False, True])
def test_in_root_private_draft_mounts_at_logical_location(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    decoy: bool,
) -> None:
    repo, chapters, section = _write_repo(tmp_path)
    draft = repo / "private" / "deeper" / "selected.typ"
    draft.parent.mkdir(parents=True)
    draft.write_text(
        '= Candidate section\n\n#import "lib.typ": marker\n#marker\n\n'
        "Selected candidate text.\n",
        encoding="utf-8",
    )
    if decoy:
        (draft.parent / "lib.typ").write_text(
            "#let marker = [WRONG-PRIVATE-DEPENDENCY]\n", encoding="utf-8"
        )
    before_repo = _snapshot(repo)

    rc, out, err, compiles = _run_document_check(
        monkeypatch,
        capsys,
        repo=repo,
        target=draft,
        logical_target=section,
    )

    assert rc == 0, (out, err)
    assert json.loads(out)["passed"] is True
    assert len(compiles) == 1
    compiled = compiles[0]
    assert compiled["target"] != draft.resolve()
    assert compiled["target"] != section.resolve()
    assert compiled["repo_root"] != repo.resolve()
    assert compiled["target"].relative_to(compiled["repo_root"]).as_posix() == (
        "chapters/section.typ"
    )
    assert "= Candidate section" in compiled["source"]
    assert len(compiled["dependencies"]) == 1
    dependency = compiled["dependencies"][0]
    assert dependency["path"].relative_to(compiled["repo_root"]).as_posix() == (
        "chapters/lib.typ"
    )
    assert "LOGICAL-DEPENDENCY" in dependency["text"]
    assert "WRONG-PRIVATE-DEPENDENCY" not in compiled["text"]
    assert dependency["path"] != draft.parent / "lib.typ"
    assert _snapshot(repo) == before_repo
    assert chapters.is_dir()


def test_matching_in_root_target_compiles_directly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, chapters, section = _write_repo(tmp_path)
    section.write_text(
        '= Candidate section\n\n#import "lib.typ": marker\n#marker\n\n'
        "Candidate already at logical location.\n",
        encoding="utf-8",
    )
    before_repo = _snapshot(repo)

    rc, out, err, compiles = _run_document_check(
        monkeypatch,
        capsys,
        repo=repo,
        target=section,
        logical_target=section,
    )

    assert rc == 0, (out, err)
    assert json.loads(out)["passed"] is True
    assert len(compiles) == 1
    compiled = compiles[0]
    assert compiled["target"] == section.resolve()
    assert compiled["repo_root"] == repo.resolve()
    assert len(compiled["dependencies"]) == 1
    assert compiled["dependencies"][0]["path"] == (chapters / "lib.typ").resolve()
    assert "LOGICAL-DEPENDENCY" in compiled["dependencies"][0]["text"]
    assert _snapshot(repo) == before_repo


def test_external_draft_mounts_at_logical_location(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, chapters, section = _write_repo(tmp_path)
    outside = tmp_path / "private_snapshot"
    outside.mkdir()
    draft = outside / "selected.typ"
    draft.write_text(
        '= Candidate section\n\n#import "lib.typ": marker\n#marker\n\n'
        "External candidate text.\n",
        encoding="utf-8",
    )
    (outside / "lib.typ").write_text(
        "#let marker = [WRONG-EXTERNAL-DEPENDENCY]\n", encoding="utf-8"
    )
    before_repo = _snapshot(repo)
    before_draft = _snapshot(outside)

    rc, out, err, compiles = _run_document_check(
        monkeypatch,
        capsys,
        repo=repo,
        target=draft,
        logical_target=section,
        render_root=repo,
    )

    assert rc == 0, (out, err)
    assert json.loads(out)["passed"] is True
    assert len(compiles) == 1
    compiled = compiles[0]
    assert compiled["target"] != draft.resolve()
    assert compiled["target"] != section.resolve()
    assert compiled["repo_root"] != repo.resolve()
    assert compiled["target"].relative_to(compiled["repo_root"]).as_posix() == (
        "chapters/section.typ"
    )
    assert compiled["source"] == before_draft[draft.name].decode("utf-8")
    assert len(compiled["dependencies"]) == 1
    dependency = compiled["dependencies"][0]
    assert dependency["path"].relative_to(compiled["repo_root"]).as_posix() == (
        "chapters/lib.typ"
    )
    assert "LOGICAL-DEPENDENCY" in dependency["text"]
    assert "WRONG-EXTERNAL-DEPENDENCY" not in compiled["text"]
    assert _snapshot(repo) == before_repo
    assert _snapshot(outside) == before_draft
    assert chapters.is_dir()


@pytest.mark.parametrize("absolute_mount", [False, True])
def test_standalone_mount_containment_rejects_in_root_escape(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    absolute_mount: bool,
) -> None:
    repo, _chapters, section = _write_repo(tmp_path)
    draft = repo / "private" / "deeper" / "selected.typ"
    draft.parent.mkdir(parents=True)
    draft.write_text("= Candidate section\n\nCandidate text.\n", encoding="utf-8")
    before_repo = _snapshot(repo)
    mount = (
        str(tmp_path / "outside" / "escape.typ")
        if absolute_mount
        else "../escape.typ"
    )

    rc, out, err, compiles = _run_document_check(
        monkeypatch,
        capsys,
        repo=repo,
        target=draft,
        logical_target=section,
        replace_in_repo=mount,
    )

    assert rc == 2, (out, err)
    assert compiles == []
    assert "Error rendering" in err
    assert _snapshot(repo) == before_repo


@pytest.mark.parametrize("absolute_mount", [False, True])
def test_standalone_mount_containment_rejects_external_escape(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    absolute_mount: bool,
) -> None:
    repo, _chapters, section = _write_repo(tmp_path)
    draft = tmp_path / "outside" / "selected.typ"
    draft.parent.mkdir(parents=True)
    draft.write_text("= Candidate section\n\nCandidate text.\n", encoding="utf-8")
    before_repo = _snapshot(repo)
    mount = (
        str(tmp_path / "elsewhere" / "escape.typ")
        if absolute_mount
        else "../escape.typ"
    )

    rc, out, err, compiles = _run_document_check(
        monkeypatch,
        capsys,
        repo=repo,
        target=draft,
        logical_target=section,
        replace_in_repo=mount,
    )

    assert rc == 2, (out, err)
    assert compiles == []
    assert "Error rendering" in err
    assert _snapshot(repo) == before_repo
