"""Unit tests for math_agent_linter.engine.flow_extractor and `extract-flow` CLI."""

from __future__ import annotations

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from math_agent_linter.cli import main as cli_main
from math_agent_linter.engine.flow_extractor import (
    DEFAULT_AGY_EFFORT,
    DEFAULT_AGY_MODEL,
    AgyFlowBackend,
    ExtractedFlowBeat,
    ExtractedProofStep,
    ExtractedSectionFlow,
    FlowExtractionError,
    MockFlowBackend,
    chunk_section_candidates,
    collect_section_candidates,
    extract_chapter_flow,
    parse_agy_flow_stdout,
)


def _write_typ(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.strip() + "\n", encoding="utf-8")
    return path


def test_collect_section_candidates_skips_boilerplate_and_keeps_prose_and_theorems(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "book"
    ch = repo / "chapter 1"
    _write_typ(repo / "main.typ", '#include "chapter 1/chapter 1.typ"')
    _write_typ(
        ch / "chapter 1.typ",
        """
= Basic Theory

#include "1.1.typ"
#include "1.2.typ"
""",
    )
    _write_typ(
        ch / "figures.typ",
        """
#let fig_demo() = {
  box[figure]
}
""",
    )
    _write_typ(
        ch / "1.1.typ",
        """
== Geodesics #footnote[@Riemannian]

=== Equation Of Motion

#paragraph_tab
We seek curves whose intrinsic acceleration vanishes along the manifold, so we express the connection in local coordinates and examine what happens to each velocity component.
""",
    )
    _write_typ(
        ch / "1.2.typ",
        """
== Variations

=== First Variation

#theorem(title: "6.4 #footnote[@Riemannian]")[
  Every minimizing curve is a geodesic.
] <thm_min>
#proof[
  First assume no bends occur inside each smooth subinterval.

  #paragraph_tab
  Second, localize around each corner using a bump function.
]
""",
    )

    cands, processed, resolved_root = collect_section_candidates(ch, repo_root=repo)
    assert resolved_root == repo.resolve()
    assert processed == {
        "chapter 1/1.1.typ",
        "chapter 1/1.2.typ",
        "chapter 1/chapter 1.typ",
        "chapter 1/figures.typ",
    }
    assert [c.section_id for c in cands] == [
        "chapter 1/1.1.typ::S01",
        "chapter 1/1.2.typ::S01",
    ]
    assert cands[0].file_title == "Geodesics"
    assert cands[0].title == "Equation Of Motion"
    assert cands[1].file_title == "Variations"


def test_anchor_resolution_trailing_flowbox_label_refs_and_unknown_fallback(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "book"
    typ_file = _write_typ(
        repo / "sec.typ",
        """
== Variations

=== Minimizing Curves

#paragraph_tab
Why must shortest paths avoid both bends and corners? Consider @def_len first.

#definition(title: "Length")[
  $L(gamma) = integral abs(gamma') d t$.
] <def_len>

#theorem(title: "No Bends Or Corners")[
  Minimizers satisfy $D_t gamma' = 0$ and $Delta_i gamma' = 0$.
] <thm_6_4>
#proof[
  Step 1: split into no bends and no corners using @def_len.

  #paragraph_tab
  Step 2: localize with bump function $phi$ and integrate by parts:
  #flowbox[
    $ integral phi abs(D_t gamma')^2 d t = 0 $
  ]
]
""",
    )
    cands, _, _ = collect_section_candidates(typ_file, repo_root=repo)
    assert len(cands) == 1
    sec = cands[0]
    b_thm = next(b for b in sec.blocks_ordered if b.kind == "B" and b.metadata.get("tag") == "thm_6_4")
    p_proof = [b for b in sec.blocks_ordered if b.kind == "P" and b.metadata.get("in_proof")]
    assert len(p_proof) == 2

    class CustomBackend:
        backend_name = "custom"
        model_name = "custom-model"

        def extract_batch(self, sections):  # type: ignore[no-untyped-def]
            return [
                ExtractedSectionFlow(
                    section_id=sections[0].section_id,
                    summary="Motivate length minimizers and prove no bends or corners.",
                    beats=[
                        ExtractedFlowBeat(
                            role="setup",
                            title="Motivate minimizers",
                            anchor_block_ids=["P01", "B01", "NON_EXISTENT_ID"],
                            gist="To formalize shortest curves before varying them, define the length functional.",
                            proof_steps=[],
                        ),
                        ExtractedFlowBeat(
                            role="result",
                            title="Minimizers are geodesics",
                            anchor_block_ids=[b_thm.block_id],
                            gist="Because first variation vanishes for every proper variation, any unit-speed minimizer satisfies D_t gamma' = 0 and has no corners.",
                            proof_steps=[
                                ExtractedProofStep(
                                    role="gap",
                                    title="Decompose strategy",
                                    anchor_block_ids=[p_proof[0].block_id],
                                    gist="Because zero interior acceleration alone still permits zigzag corners, split the proof into interior bends and corner jumps.",
                                ),
                                ExtractedProofStep(
                                    role="move",
                                    title="Bump localization",
                                    anchor_block_ids=[p_proof[1].block_id],
                                    gist="To isolate smooth pieces without corner terms, test against phi D_t gamma' in the flowbox to force D_t gamma' = 0.",
                                ),
                            ],
                        ),
                    ],
                )
            ]

    out_path = repo / ".lagrangian" / "chapter-flow.json"
    res = extract_chapter_flow(
        typ_file, out_path=out_path, repo_root=repo, backend=CustomBackend()
    )
    nodes = res.flow_map.files[0].sections[0].nodes
    assert len(nodes) == 2

    beat1, beat2 = nodes
    assert beat1.anchor_block_ids == ["P01", "B01"]
    assert beat1.role == "setup"
    assert beat1.label == "def_len"
    assert "def_len" in beat1.refs
    assert beat1.children == []

    assert beat2.role == "result"
    assert beat2.label == "thm_6_4"
    assert "def_len" in beat2.refs
    assert len(beat2.children) == 2
    step1, step2 = beat2.children
    assert step1.kind == "proof_step"
    assert step1.role == "gap"
    assert step2.kind == "proof_step"
    assert step2.role == "move"
    # Final proof step extends across the trailing #flowbox up to proof_line_end
    assert step2.lines[1] == b_thm.metadata["proof_line_end"]

    # Unknown-only anchors fall back cleanly to section bounds
    class UnknownOnlyBackend:
        backend_name = "custom"
        model_name = "custom-model"

        def extract_batch(self, sections):  # type: ignore[no-untyped-def]
            return [
                ExtractedSectionFlow(
                    section_id=sections[0].section_id,
                    summary="Summary.",
                    beats=[
                        ExtractedFlowBeat(
                            role="setup",
                            title="Fallback beat",
                            anchor_block_ids=["MISSING_ID"],
                            gist="To cover unanchored blocks, fall back to section bounds.",
                            proof_steps=[],
                        )
                    ],
                )
            ]

    res_fallback = extract_chapter_flow(
        typ_file,
        out_path=out_path,
        repo_root=repo,
        backend=UnknownOnlyBackend(),
        force=True,
    )
    fb_node = res_fallback.flow_map.files[0].sections[0].nodes[0]
    assert fb_node.anchor_block_ids == []
    assert fb_node.lines == sec.lines


def test_incremental_reuse_shifts_lines_and_reextracts_only_modified_section(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "book"
    typ_file = _write_typ(
        repo / "ch1.typ",
        """
== Geodesics

=== First Section

#theorem(title: "First Theorem")[
  Statement one.
] <thm_one>
#proof[
  Paragraph one of proof one.

  #paragraph_tab
  Paragraph two of proof one.
]

=== Second Section

#paragraph_tab
This is a second subsection with enough prose words to be tracked independently in the flow map without theorems.
""",
    )
    out_path = repo / ".lagrangian" / "chapter-flow.json"

    b1 = MockFlowBackend()
    res1 = extract_chapter_flow(typ_file, out_path=out_path, repo_root=repo, backend=b1)
    assert res1.stats.sections_found == 2
    assert res1.stats.extracted == 2
    assert res1.stats.reused == 0
    assert res1.stats.batches == 1
    assert res1.stats.total_proof_steps == 2

    # Shift lines down by 4 blank lines -> 0 backend calls, lines shifted recursively
    shifted_text = "\n\n\n\n" + typ_file.read_text(encoding="utf-8")
    typ_file.write_text(shifted_text, encoding="utf-8")
    b2 = MockFlowBackend()
    res2 = extract_chapter_flow(typ_file, out_path=out_path, repo_root=repo, backend=b2)
    assert res2.stats.reused == 2
    assert res2.stats.extracted == 0
    assert res2.stats.batches == 0
    assert b2.calls == []

    sec1_orig = res1.flow_map.files[0].sections[0]
    sec1_shifted = res2.flow_map.files[0].sections[0]
    assert sec1_shifted.lines[0] == sec1_orig.lines[0] + 4
    assert sec1_shifted.nodes[0].lines[0] == sec1_orig.nodes[0].lines[0] + 4
    assert (
        sec1_shifted.nodes[0].children[0].lines[0]
        == sec1_orig.nodes[0].children[0].lines[0] + 4
    )

    # Edit only Second Section -> only S02 is re-extracted
    typ_file.write_text(
        shifted_text.replace("without theorems.", "after adding new intuition."),
        encoding="utf-8",
    )
    b3 = MockFlowBackend()
    res3 = extract_chapter_flow(typ_file, out_path=out_path, repo_root=repo, backend=b3)
    assert res3.stats.reused == 1
    assert res3.stats.extracted == 1
    assert b3.calls == [["ch1.typ::S02"]]


def test_renumbered_anchors_agree_with_a_fresh_map(tmp_path):
    original = """
== Main
=== First
#theorem(title: "Before")[An initial statement.] <before>

=== Target
#theorem(title: "After")[A subsequent statement.] <after>
#proof[
  First step of this proof.

  #paragraph_tab
  Last step of this proof.
]
"""
    source = _write_typ(tmp_path / "chapter.typ", original)
    out = tmp_path / "flow.json"
    initial = extract_chapter_flow(source, repo_root=tmp_path, out_path=out, backend=MockFlowBackend())
    first = initial.flow_map.files[0].sections[1]
    assert first.nodes[0].anchor_block_ids == ["B02"]
    _write_typ(source, original.replace("=== Target",
               '#lemma(title: "Extra")[Used later.]\n#proof[Another argument.]\n\n=== Target'))
    incremental = extract_chapter_flow(source, repo_root=tmp_path, out_path=out, backend=MockFlowBackend())
    fresh = extract_chapter_flow(
        source, repo_root=tmp_path, out_path=out, backend=MockFlowBackend(), force=True, dry_run=True
    )
    target = fresh.flow_map.files[0].sections[1]
    assert target.content_sha256 == first.content_sha256
    assert target.nodes[0].anchor_block_ids == ["B03"]
    assert len(target.nodes[0].children) == 2
    assert incremental.flow_map.files == fresh.flow_map.files


def test_parallel_partial_updates_merge_at_publication(tmp_path):
    synced = Barrier(2, timeout=10)
    out = tmp_path / ".lagrangian" / "chapter-flow.json"

    class Concurrent(MockFlowBackend):
        def extract_batch(self, sections):
            synced.wait()
            return super().extract_batch(sections)

    def publish(name):
        source = _write_typ(tmp_path / name, '=== Chapter\n#theorem(title: "One")[Proposition.]')
        return extract_chapter_flow(source, repo_root=tmp_path, out_path=out, backend=Concurrent())

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(publish, ["a.typ", "b.typ"]))
    assert all(result.stats.written for result in results)
    assert [f["file"] for f in json.loads(out.read_text())["files"]] == ["a.typ", "b.typ"]
    assert not list(out.parent.glob(".chapter-flow.json.tmp.*"))


def test_an_older_extraction_cannot_replace_a_newer_result_for_the_same_source(tmp_path):
    source = _write_typ(tmp_path / "chapter.typ", '=== Chapter\n#theorem(title: "Old")[Old text.]')
    out = tmp_path / "flow.json"

    class Paused(MockFlowBackend):
        def extract_batch(self, sections):
            _write_typ(source, '=== Chapter\n#theorem(title: "New")[Updated text.]')
            extract_chapter_flow(source, out_path=out, repo_root=tmp_path, backend=MockFlowBackend())
            return super().extract_batch(sections)

    with pytest.raises(FlowExtractionError, match="Concurrent flow update"):
        extract_chapter_flow(source, out_path=out, repo_root=tmp_path, backend=Paused())
    assert json.loads(out.read_text())["files"][0]["sections"][0]["nodes"][0]["title"] == "New"


def test_read_failure_does_not_replace_existing_map_with_a_partial_one(tmp_path, monkeypatch):
    source = _write_typ(tmp_path / "chapter.typ", '=== Chapter\n#theorem(title: "Test")[Proof.]')
    out = tmp_path / "flow.json"
    extract_chapter_flow(source, out_path=out, repo_root=tmp_path, backend=MockFlowBackend())
    original = out.read_bytes()
    read = Path.read_text

    def interrupted(path, *args, **kwargs):
        if path == out:
            raise OSError("temporary I/O failure")
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", interrupted)
    other = _write_typ(tmp_path / "other.typ", '=== Other\n#lemma(title: "Next")[Proposition.]')
    with pytest.raises(FlowExtractionError, match="read existing flow map"):
        extract_chapter_flow(other, out_path=out, repo_root=tmp_path, backend=MockFlowBackend())
    assert out.read_bytes() == original


def test_concurrent_atomic_writes_use_independent_temporary_files(tmp_path, monkeypatch):
    from math_agent_linter.engine import flow_extractor as flow

    out = tmp_path / "flow.json"
    src = _write_typ(tmp_path / "chapter.typ", '=== Chapter\n#theorem(title: "One")[Proposition.]')
    flow_map = extract_chapter_flow(src, out_path=out, dry_run=True).flow_map
    synced = Barrier(2, timeout=10)
    replace = flow.os.replace

    def synchronized_replace(tmp, dest):
        synced.wait()
        replace(tmp, dest)

    monkeypatch.setattr(flow.os, "replace", synchronized_replace)
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(flow._write_flow_map_atomically, out, flow_map) for _ in range(2)]
        for job in jobs:
            job.result()
    assert json.loads(out.read_text()) == flow_map.model_dump(mode="json")
    assert not list(tmp_path.glob(".flow.json.tmp.*"))


def test_single_file_partial_update_preserves_other_files(tmp_path: Path) -> None:
    repo = tmp_path / "book"
    _write_typ(repo / "main.typ", '#include "a.typ"\n#include "b.typ"')
    file_a = _write_typ(
        repo / "a.typ",
        """
=== A1
#paragraph_tab
Alpha section has more than enough mathematical prose words and motivation exposition to appear in the generated chapter flow map cleanly.
""",
    )
    _write_typ(
        repo / "b.typ",
        """
=== B1
#paragraph_tab
Beta section also has more than enough mathematical prose words and motivation exposition to stay preserved when only alpha is updated.
""",
    )
    out_path = repo / ".lagrangian" / "chapter-flow.json"

    extract_chapter_flow(repo, out_path=out_path, repo_root=repo, backend=MockFlowBackend())
    _write_typ(
        file_a,
        """
=== A1
#paragraph_tab
Alpha section now contains updated mathematical prose words and motivation exposition while beta section must remain completely untouched on disk.
""",
    )
    res = extract_chapter_flow(
        file_a, out_path=out_path, repo_root=repo, backend=MockFlowBackend()
    )
    assert [f.file for f in res.flow_map.files] == ["a.typ", "b.typ"]


def test_chunk_section_candidates_respects_count_and_char_budget(tmp_path: Path) -> None:
    repo = tmp_path / "book"
    typ_file = _write_typ(
        repo / "many.typ",
        "\n\n".join(
            f"=== Sec {i}\n\n#paragraph_tab\n"
            + ("word " * 40)
            for i in range(1, 6)
        ),
    )
    cands, _, _ = collect_section_candidates(typ_file, repo_root=repo)
    assert len(cands) == 5

    by_count = chunk_section_candidates(cands, batch_size=2, max_batch_chars=100_000)
    assert [len(b) for b in by_count] == [2, 2, 1]

    single_char_limit = len(cands[0].tagged_input) + 10
    by_chars = chunk_section_candidates(
        cands, batch_size=10, max_batch_chars=single_char_limit
    )
    assert all(len(b) == 1 for b in by_chars)


def test_agy_flow_backend_command_and_stdout_parsing(tmp_path: Path) -> None:
    sample_payload = {
        "sections": [
            {
                "section_id": "x.typ::S01",
                "summary": "Introduces X and proves it.",
                "beats": [
                    {
                        "role": "result",
                        "title": "Establish X",
                        "anchor_block_ids": ["B01"],
                        "gist": "To conclude the section, prove theorem X directly.",
                        "proof_steps": [],
                    }
                ],
            }
        ]
    }

    assert parse_agy_flow_stdout(json.dumps(sample_payload)).sections[0].section_id == "x.typ::S01"
    assert (
        parse_agy_flow_stdout(
            json.dumps({"structured_output": sample_payload})
        ).sections[0].section_id
        == "x.typ::S01"
    )
    ndjson = "\n".join(
        [
            json.dumps({"type": "status", "message": "working"}),
            json.dumps(
                {
                    "type": "final",
                    "result": "```json\n" + json.dumps(sample_payload) + "\n```",
                }
            ),
        ]
    )
    assert parse_agy_flow_stdout(ndjson).sections[0].section_id == "x.typ::S01"

    recorded: dict[str, object] = {}

    def fake_runner(argv, **kwargs):  # type: ignore[no-untyped-def]
        recorded["argv"] = list(argv)
        schema_idx = argv.index("--json-schema") + 1
        recorded["schema"] = json.loads(
            Path(argv[schema_idx]).read_text(encoding="utf-8")
        )
        return subprocess.CompletedProcess(
            args=argv,
            returncode=0,
            stdout=json.dumps({"structured_output": sample_payload}),
            stderr="",
        )

    typ_file = _write_typ(
        tmp_path / "x.typ",
        """
=== S1
#theorem(title: "X")[ $X$. ]
#proof[ Proof X. ]
""",
    )
    cands, _, _ = collect_section_candidates(typ_file, repo_root=tmp_path)
    backend = AgyFlowBackend(agy_bin="/fake/bin/agy", cwd=tmp_path, runner=fake_runner)
    out = backend.extract_batch(cands)
    assert len(out) == 1

    argv = recorded["argv"]
    assert isinstance(argv, list)
    assert argv[0] == "/fake/bin/agy"
    assert "--model" in argv and argv[argv.index("--model") + 1] == DEFAULT_AGY_MODEL
    assert "--effort" in argv and argv[argv.index("--effort") + 1] == DEFAULT_AGY_EFFORT
    assert "--mode" in argv and argv[argv.index("--mode") + 1] == "plan"
    assert "--output-format" in argv and argv[argv.index("--output-format") + 1] == "json"
    assert "--disable-slash-commands" in argv
    assert "$defs" not in json.dumps(recorded["schema"])


def test_cli_extract_flow_dry_run_and_extract_cards_removed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "book"
    _write_typ(repo / "main.typ", '#include "ch1/1.1.typ"')
    typ_file = _write_typ(
        repo / "ch1" / "1.1.typ",
        """
== Topic

=== Subtopic
#proposition(title: "Prop One")[ $P$. ] <prop_1>
#proof[
  Step one of prop one.

  #paragraph_tab
  Step two of prop one.
]
""",
    )
    out_file = repo / ".lagrangian" / "chapter-flow.json"

    rc_file = cli_main(["extract-flow", str(typ_file), "--dry-run", "--json"])
    assert rc_file == 0
    payload_file = json.loads(capsys.readouterr().out)
    assert payload_file["command"] == "extract-flow"
    assert payload_file["dry_run"] is True
    assert payload_file["out_path"] == str(out_file)
    assert payload_file["stats"]["sections_found"] == 1
    assert payload_file["stats"]["total_proof_steps"] == 2
    assert payload_file["stats"]["written"] is False
    assert not out_file.exists()

    rc_dir = cli_main(
        [
            "extract-flow",
            str(repo / "ch1"),
            "--repo-root",
            str(repo),
            "--dry-run",
            "--json",
        ]
    )
    assert rc_dir == 0
    payload_dir = json.loads(capsys.readouterr().out)
    assert payload_dir["stats"]["files_emitted"] == 1
    assert payload_dir["files"][0]["sections"][0]["nodes"][0]["label"] == "prop_1"

    with pytest.raises(SystemExit) as exc_info:
        cli_main(["extract-cards", str(typ_file)])
    assert exc_info.value.code == 2


def test_incompatible_flow_v1_file_triggers_clean_reextraction(tmp_path: Path) -> None:
    repo = tmp_path / "book"
    typ_file = _write_typ(
        repo / "ch3.typ",
        """
== Fourier
=== Distributions
#paragraph_tab
Introduce tempered distributions as continuous linear functionals on Schwartz space so Fourier duality extends cleanly.
""",
    )
    out_path = repo / ".lagrangian" / "chapter-flow.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # Write a legacy flow-v1 payload (without role/gist)
    out_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "extractor_version": "flow-v1",
                "backend": "agy",
                "model": "gemini-4-hydrogen-low",
                "lang": "en",
                "generated_at": "2026-12-01T18:58:03+09:00",
                "files": [
                    {
                        "file": "ch3.typ",
                        "title": "Fourier",
                        "file_sha256": "old",
                        "sections": [
                            {
                                "section_id": "ch3.typ::S01",
                                "subsection_id": "S01",
                                "title": "Distributions",
                                "lines": [2, 5],
                                "content_sha256": "old",
                                "summary": "Old summary.",
                                "nodes": [
                                    {
                                        "id": "ch3.typ::S01::beat-1",
                                        "kind": "beat",
                                        "title": "Old beat",
                                        "lines": [3, 5],
                                        "anchor_block_ids": ["P01"],
                                        "label": None,
                                        "motivation": "Old Q",
                                        "answer": "Old A",
                                        "bridge_to_next": None,
                                        "refs": [],
                                        "children": [],
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    backend = MockFlowBackend()
    res = extract_chapter_flow(typ_file, out_path=out_path, repo_root=repo, backend=backend)
    assert res.flow_map.extractor_version == "flow-v3"
    assert res.stats.reused == 0
    assert res.stats.extracted == 1
    assert res.flow_map.files[0].sections[0].nodes[0].role == "setup"
