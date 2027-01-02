"""Pytest suite for test/benchmark/ manifest, synthetic perturbations, and calibration runner."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

_TEST_DIR = str(Path(__file__).resolve().parent)
if _TEST_DIR not in sys.path:
    sys.path.insert(0, _TEST_DIR)

from math_agent_linter.catalog import TEMPLATES_BY_ID
from math_agent_linter.engine.renderer import RenderError, RenderedArtifact
from math_agent_linter.models import (
    DecisionAnswer,
    DefectItem,
    EvaluationReport,
    QuantitativeSignals,
    QuestionSpec,
)
from math_agent_linter.parser import parse_typst_text
import benchmark.runner as runner_mod
from benchmark import DEFAULT_MANIFEST_PATH
from benchmark.runner import (
    DocumentBenchmarkResult,
    DryRunDecisionEvaluator,
    _evaluate_document,
    compute_benchmark_metrics,
    compute_defect_recall,
    format_summary_report,
    load_manifest,
    main,
    resolve_repo_root,
    run_benchmark,
    spans_overlap,
)
from benchmark.synthetic_perturbations import (
    generate_synthetic_suite,
    inject_fake_dilemma,
    inject_lexical_drift,
    inject_spatial_deixis,
    inject_tail_collapse,
)


# ---------------------------------------------------------------------------
# 1. Manifest & Real PDE Corpus Verification
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def pde_root() -> Path:
    manifest = load_manifest(DEFAULT_MANIFEST_PATH)
    root = resolve_repo_root(manifest)
    external = [d["relative_path"] for d in manifest["documents"] if not d.get("fixture_path")]
    if not any((root / p).is_file() for p in external):
        pytest.skip("External PDE corpus unavailable. Set PDE_REPO_ROOT to run this comparison.")
    return root


@pytest.fixture
def bundled_manifest(tmp_path: Path) -> Path:
    manifest = load_manifest()
    negative = next(d for d in manifest["documents"] if d["id"] == "ch4_4_1")
    negative["fixture_path"] = str(DEFAULT_MANIFEST_PATH.parent / negative["fixture_path"])
    positive = {
        "id": "ch3_sample", "relative_path": "positive_signposted_proof.typ",
        "fixture_path": str(Path(_TEST_DIR) / "fixtures" / "positive_signposted_proof.typ"),
        "split": "gold_positive", "expected_pass": True,
        "subsections": [{"subsection_id": "S01"}],
    }
    path = tmp_path / "bundled.json"
    path.write_text(json.dumps({"documents": [positive, negative]}), encoding="utf-8")
    return path


@pytest.fixture(params=["bundled", "pde"])
def cli_corpus(request, bundled_manifest: Path) -> list[str]:
    if request.param == "pde":
        request.getfixturevalue("pde_root")
        return []
    return ["--manifest", str(bundled_manifest), "--repo-root", str(bundled_manifest.parent)]


class TestManifestIntegrity:
    def test_manifest_structure_and_splits(self) -> None:
        manifest = load_manifest(DEFAULT_MANIFEST_PATH)
        assert manifest["schema_version"] == "1.0"
        assert manifest["repo_root_env_var"] == "PDE_REPO_ROOT"

        docs = manifest["documents"]
        gold_docs = [d for d in docs if d["split"] == "gold_positive"]
        neg_docs = [d for d in docs if d["split"] == "hard_negative"]

        assert len(gold_docs) == 5
        assert all(d["expected_pass"] is True for d in gold_docs)
        assert {d["relative_path"] for d in gold_docs} == {
            "chapter 3/3.3.typ",
            "chapter 3/3.4.typ",
            "chapter 3/3.5.typ",
            "chapter 3/3.6.typ",
            "Supplementary/Schwartz_kernel_theorem.typ",
        }

        assert len(neg_docs) == 1
        assert neg_docs[0]["relative_path"] == "chapter 4/4.1.typ"
        assert neg_docs[0]["expected_pass"] is False
        assert len(neg_docs[0]["labeled_defects"]) >= 15

    def test_resolve_repo_root_env_and_override(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        manifest = load_manifest(DEFAULT_MANIFEST_PATH)
        env_dir = tmp_path / "env_pde"
        cli_dir = tmp_path / "cli_pde"

        monkeypatch.setenv("PDE_REPO_ROOT", str(env_dir))
        assert resolve_repo_root(manifest) == env_dir
        assert resolve_repo_root(manifest, override=cli_dir) == cli_dir

        monkeypatch.delenv("PDE_REPO_ROOT", raising=False)
        assert resolve_repo_root(manifest) == Path(manifest["default_repo_root"]).expanduser()

    def test_all_manifest_files_and_subsection_spans_exist(self, pde_root: Path) -> None:
        manifest = load_manifest(DEFAULT_MANIFEST_PATH)
        repo_root = pde_root
        assert repo_root.is_dir(), f"PDE corpus root missing: {repo_root}"

        manifest_dir = DEFAULT_MANIFEST_PATH.resolve().parent
        for doc in manifest["documents"]:
            file_path = (
                manifest_dir / doc["fixture_path"]
                if doc.get("fixture_path")
                else repo_root / doc["relative_path"]
            )
            assert file_path.is_file(), f"Missing corpus file: {file_path}"
            lines = file_path.read_text(encoding="utf-8").splitlines()
            assert len(lines) == doc["total_lines"], (
                f"Line count mismatch for {doc['relative_path']}: "
                f"actual={len(lines)} vs manifest={doc['total_lines']}"
            )

            for sub in doc["subsections"]:
                st = sub["line_start"]
                en = sub["line_end"]
                assert 1 <= st <= en <= len(lines), (
                    f"Invalid subsection span {st}..{en} in {doc['relative_path']}"
                )
                first_line = lines[st - 1]
                if sub["subsection_id"] == "S00":
                    assert first_line.startswith("== ")
                    assert doc["title"] in first_line
                else:
                    assert first_line.startswith("=== ")
                    assert sub["heading"] in first_line

    def test_all_labeled_defect_spans_match_expected_text(self) -> None:
        manifest = load_manifest(DEFAULT_MANIFEST_PATH)
        repo_root = resolve_repo_root(manifest)
        manifest_dir = DEFAULT_MANIFEST_PATH.resolve().parent
        neg_doc = next(d for d in manifest["documents"] if d["id"] == "ch4_4_1")
        neg_path = (
            manifest_dir / neg_doc["fixture_path"]
            if neg_doc.get("fixture_path")
            else repo_root / neg_doc["relative_path"]
        )
        lines = neg_path.read_text(encoding="utf-8").splitlines()

        seen_ids: set[str] = set()
        seen_templates: set[str] = set()

        for defect in neg_doc["labeled_defects"]:
            did = defect["defect_id"]
            assert did not in seen_ids, f"Duplicate defect_id: {did}"
            seen_ids.add(did)

            tid = defect["template_id"]
            assert tid in TEMPLATES_BY_ID, f"Unknown template_id in manifest: {tid}"
            seen_templates.add(tid)

            st = defect["line_start"]
            en = defect["line_end"]
            assert 1 <= st <= en <= len(lines), f"Out-of-bounds span {st}..{en} for {did}"

            span_text = "\n".join(lines[st - 1 : en])
            excerpt = defect["expected_excerpt"]
            assert excerpt in span_text, (
                f"Expected excerpt not found in 4.1.typ L{st}..L{en} for {did}:\n"
                f"  excerpt: {excerpt!r}\n  span:\n{span_text}"
            )

        # Ensure all core defect families required for 4.1.typ are represented
        assert {
            "E_spatial_deixis_prose",
            "V_nontrivial_value",
            "P_verbal_algebra",
            "P_lexical_drift",
            "P_fuzzy_metaphor_verb",
            "R_local_reconnection",
            "S_exposition_density",
            "S_missing_visual_aid",
        }.issubset(seen_templates)


# ---------------------------------------------------------------------------
# 2. Synthetic Perturbation Mutators
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module", params=["bundled", "pde"])
def gold_3_6_text(request) -> str:
    if request.param == "bundled":
        # Two equal sections give the collapse mutator a clean head and a separate tail.
        text = (Path(_TEST_DIR) / "fixtures" / "positive_exploratory_section.typ").read_text(
            encoding="utf-8"
        )
        prefix, section = text.rstrip().removesuffix("])").split("=== ", 1)
        return prefix + ("=== " + section) * 2 + "])\n"
    repo_root = request.getfixturevalue("pde_root")
    return (repo_root / "chapter 3/3.6.typ").read_text(encoding="utf-8")


class TestSyntheticPerturbations:
    def test_annotation_inline_math_does_not_break_display(self) -> None:
        text = (
            '#local-scope-annotations(m => [\n$\n'
            '  mark(x, tag: #(m.tag)("x")) = y\n'
            '  #annot((m.tag)("x"))[input in $Omega$]\n'
            '$ #(s.tag)("identity")\n], parent: s, name: "example")'
        )
        variant = inject_spatial_deixis(text)
        assert "[input in" not in variant
        assert variant.count("$") == 2
        assert 'x = y\n$ #(s.tag)("identity")' in variant

    def test_inject_spatial_deixis_strips_mannot_and_adds_prose(
        self, gold_3_6_text: str
    ) -> None:
        excerpt = "\n".join(gold_3_6_text.splitlines()[:120])
        assert "#local-scope-annotations" in excerpt
        assert "#annot(" in excerpt

        mutated_1 = inject_spatial_deixis(excerpt)
        mutated_2 = inject_spatial_deixis(excerpt)
        assert mutated_1 == mutated_2  # Deterministic
        assert "#local-scope-annotations" not in mutated_1
        assert "#annot(" not in mutated_1
        assert "The first term on the right-hand side represents" in mutated_1
        assert "the second term on the right-hand side" in mutated_1

    def test_inject_lexical_drift_aliases_and_fuzzy_verbs(
        self, gold_3_6_text: str
    ) -> None:
        excerpt = "\n".join(gold_3_6_text.splitlines()[:160])
        mutated_1 = inject_lexical_drift(excerpt)
        mutated_2 = inject_lexical_drift(excerpt)
        assert mutated_1 == mutated_2  # Deterministic
        assert mutated_1 != excerpt
        lower = mutated_1.lower()
        assert "harmless" in lower
        assert "absorbs" in lower
        assert any(
            alias in lower
            for alias in (
                "propagation weight",
                "smoothing base",
                "attenuation proxy",
                "response multiplier",
            )
        )

    def test_inject_tail_collapse_compresses_tail_and_triggers_signal(
        self, gold_3_6_text: str
    ) -> None:
        mutated_1 = inject_tail_collapse(gold_3_6_text)
        mutated_2 = inject_tail_collapse(gold_3_6_text)
        assert mutated_1 == mutated_2  # Deterministic
        assert len(mutated_1) < len(gold_3_6_text)
        assert "This completes the proof." in mutated_1
        assert mutated_1.count("#figure(") < gold_3_6_text.count("#figure(")

        # Verify parser quantitative density drops on tail-collapsed variant
        gold_doc = parse_typst_text(gold_3_6_text, target_path="3.6.typ")
        collapsed_doc = parse_typst_text(mutated_1, target_path="3.6_collapsed.typ")
        assert gold_doc.quantitative_signals.tail_collapse_warning is False
        assert collapsed_doc.quantitative_signals.tail_collapse_warning is True

    def test_inject_fake_dilemma_inserts_unnecessary_failure_narrative(
        self, gold_3_6_text: str
    ) -> None:
        mutated_1 = inject_fake_dilemma(gold_3_6_text)
        mutated_2 = inject_fake_dilemma(gold_3_6_text)
        assert mutated_1 == mutated_2  # Deterministic
        assert mutated_1 != gold_3_6_text
        assert "naively inverting" in mutated_1.lower()
        assert "catastrophically fails" in mutated_1.lower()

    def test_generate_synthetic_suite_covers_all_four_mutators(
        self, gold_3_6_text: str
    ) -> None:
        suite = generate_synthetic_suite(gold_3_6_text, source_id="ch3_3_6")
        assert len(suite) == 4
        names = [c.perturbation_name for c in suite]
        assert names == [
            "inject_spatial_deixis",
            "inject_lexical_drift",
            "inject_tail_collapse",
            "inject_fake_dilemma",
        ]
        for case in suite:
            assert case.mutated_text != gold_3_6_text
            assert all(t in TEMPLATES_BY_ID for t in case.expected_templates)


# ---------------------------------------------------------------------------
# 3. Metric Calculation Unit Tests
# ---------------------------------------------------------------------------


class TestRunnerMetrics:
    @pytest.mark.parametrize(("template", "probs", "active"), [
        ("E_purpose_stated_before", {"simple_definition": .48, "operator_transfer": .44,
                                     "nontrivial_derivation": .08}, True),
        ("S_baseline_bottleneck", {"major_result": .55, "central_concept": .45}, True),
        ("S_baseline_bottleneck", {"major_result": .96, "central_concept": .04}, False),
    ])
    def test_discrimination_uses_active_router_mass(self, template, probs, active) -> None:
        group = template[0]
        block = group + "01"
        role = group + "_role"
        router = QuestionSpec(key=f"{block}__{role}", block_id=block, template_id=role,
                              group=group, direction="router", instructions="", qtype="choice")
        item = QuestionSpec(key=f"{block}__{template}", block_id=block, template_id=template,
                            group=group, direction="requirement", instructions="", qtype="noul")
        answers = {
            router.key: DecisionAnswer(key=router.key, qtype="choice", probabilities=probs,
                                       choice=max(probs, key=probs.get)),
            item.key: DecisionAnswer(key=item.key, qtype="noul", noul=.05),
        }
        report = EvaluationReport(
            mode="document-check", target_path="input.typ", overall_score=.8, passed=True,
            tier1_math_gate_passed=True, quantitative_signals=QuantitativeSignals(), raw_answers=answers,
        )
        doc = DocumentBenchmarkResult("ch3_mock", "input.typ", "gold_positive", True,
                                      report, [router, item])
        metrics = compute_benchmark_metrics({}, [doc])
        rows = metrics["template_discrimination"]
        assert len(rows) == metrics["ch3_total_evaluated_checks"] == int(active)
        if active:
            assert rows[0]["template_id"] == template
            assert rows[0]["gold_mean_quality"] == pytest.approx(.05)

    def test_spans_overlap(self) -> None:
        assert spans_overlap(10, 20, 15, 25) is True
        assert spans_overlap(10, 20, 20, 30) is True
        assert spans_overlap(25, 25, 21, 25) is True
        assert spans_overlap(10, 19, 20, 30) is False
        assert spans_overlap(31, 40, 20, 30) is False

    def test_compute_defect_recall_requires_overlap_and_template_match(self) -> None:
        labeled = [
            {"defect_id": "d1", "template_id": "E_spatial_deixis_prose", "line_start": 87, "line_end": 93},
            {"defect_id": "d2", "template_id": "P_verbal_algebra", "line_start": 52, "line_end": 52},
            {"defect_id": "d3", "template_id": "R_local_reconnection", "line_start": 183, "line_end": 183},
        ]
        predicted = [
            # Overlaps d1 and matches template_id -> MATCH
            DefectItem(
                block_id="E04",
                line_start=86,
                line_end=93,
                template_id="E_spatial_deixis_prose",
                severity="major",
                defect_probability=0.92,
                confidence=0.92,
                prescription="fix",
            ),
            # Overlaps d2 but WRONG template_id -> NO MATCH
            DefectItem(
                block_id="P05",
                line_start=50,
                line_end=55,
                template_id="P_lexical_drift",
                severity="major",
                defect_probability=0.85,
                confidence=0.90,
                prescription="fix",
            ),
            # Right template_id for d3 but NON-OVERLAPPING lines -> NO MATCH
            DefectItem(
                block_id="R10",
                line_start=200,
                line_end=201,
                template_id="R_local_reconnection",
                severity="minor",
                defect_probability=0.80,
                confidence=0.90,
                prescription="fix",
            ),
        ]
        rec = compute_defect_recall(labeled, predicted)
        assert rec["total_labeled"] == 3
        assert rec["matched_count"] == 1
        assert rec["recall"] == pytest.approx(1 / 3, abs=1e-4)
        assert rec["matched_defect_ids"] == ["d1"]
        assert rec["missed_defect_ids"] == ["d2", "d3"]

    def test_compute_benchmark_metrics_separation_fp_and_discrimination(self) -> None:
        mini_manifest = {
            "documents": [
                {
                    "id": "ch3_mock",
                    "relative_path": "chapter 3/mock.typ",
                    "split": "gold_positive",
                    "expected_pass": True,
                    "subsections": [
                        {"subsection_id": "S01", "expected_defective": False},
                        {"subsection_id": "S02", "expected_defective": False},
                    ],
                    "labeled_defects": [],
                },
                {
                    "id": "ch4_mock",
                    "relative_path": "chapter 4/mock.typ",
                    "split": "hard_negative",
                    "expected_pass": False,
                    "subsections": [
                        {"subsection_id": "S00", "expected_defective": False},
                        {"subsection_id": "S01", "expected_defective": True},
                        {"subsection_id": "S02", "expected_defective": True},
                    ],
                    "labeled_defects": [
                        {
                            "defect_id": "neg_1",
                            "template_id": "E_spatial_deixis_prose",
                            "line_start": 10,
                            "line_end": 12,
                        }
                    ],
                },
            ]
        }

        q_gold = QuestionSpec(
            key="E01__E_spatial_deixis_prose",
            block_id="E01",
            template_id="E_spatial_deixis_prose",
            qtype="noul",
            instructions="Check [E01]",
            criteria={"true_description": "yes", "false_description": "no"},
            group="E",
            direction="defect",
        )
        gold_res = DocumentBenchmarkResult(
            doc_id="ch3_mock",
            relative_path="chapter 3/mock.typ",
            split="gold_positive",
            expected_pass=True,
            questions=[q_gold],
            report=EvaluationReport(
                mode="document-check",
                target_path="chapter 3/mock.typ",
                overall_score=0.90,
                passed=True,
                tier1_math_gate_passed=True,
                quantitative_signals=QuantitativeSignals(),
                subsection_scores={"S01": 0.92, "S02": 0.88},
                defects=[],
                raw_answers={
                    q_gold.key: DecisionAnswer(
                        key=q_gold.key, qtype="noul", noul=0.05, confidence=0.95
                    )
                },
            ),
        )
        neg_res = DocumentBenchmarkResult(
            doc_id="ch4_mock",
            relative_path="chapter 4/mock.typ",
            split="hard_negative",
            expected_pass=False,
            questions=[q_gold],
            report=EvaluationReport(
                mode="document-check",
                target_path="chapter 4/mock.typ",
                overall_score=0.55,
                passed=False,
                tier1_math_gate_passed=True,
                quantitative_signals=QuantitativeSignals(tail_collapse_warning=True),
                subsection_scores={"S00": 0.95, "S01": 0.62, "S02": 0.48},
                defects=[
                    DefectItem(
                        block_id="E01",
                        line_start=11,
                        line_end=13,
                        template_id="E_spatial_deixis_prose",
                        severity="major",
                        defect_probability=0.90,
                        confidence=0.95,
                        prescription="use mannot",
                    )
                ],
                raw_answers={
                    q_gold.key: DecisionAnswer(
                        key=q_gold.key, qtype="noul", noul=0.90, confidence=0.95
                    )
                },
            ),
        )

        metrics = compute_benchmark_metrics(
            mini_manifest, [gold_res, neg_res], pass_threshold=0.75
        )
        assert metrics["gold_min_subsection_score"] == pytest.approx(0.88)
        assert metrics["gold_mean_subsection_score"] == pytest.approx(0.90)
        # S00 is non-defective intro so max defective negative is S01 (0.62)
        assert metrics["hard_negative_max_score"] == pytest.approx(0.62)
        assert metrics["hard_negative_mean_score"] == pytest.approx(0.55)
        assert metrics["separation_margin"] == pytest.approx(0.26)
        assert metrics["separation_passed"] is True
        assert metrics["ch3_false_positive_rate"] == pytest.approx(0.0)
        assert metrics["labeled_defect_recall"]["recall"] == pytest.approx(1.0)

        disc = metrics["template_discrimination"]
        assert len(disc) == 1
        assert disc[0]["template_id"] == "E_spatial_deixis_prose"
        assert disc[0]["gold_mean_quality"] == pytest.approx(0.95)
        assert disc[0]["negative_mean_quality"] == pytest.approx(0.10)
        assert disc[0]["discrimination_delta"] == pytest.approx(0.85)
        assert disc[0]["status"] == "strong"

        # Even identical line ranges, template and label IDs refer to distinct files.
        missed = replace(
            neg_res, doc_id="other", relative_path="other.typ",
            report=neg_res.report.model_copy(update={"target_path": "other.typ", "defects": []}),
        )
        other = dict(mini_manifest["documents"][1], id="other", relative_path="other.typ")
        mini_manifest["documents"].append(other)
        recall = compute_benchmark_metrics(mini_manifest, [neg_res, missed])["labeled_defect_recall"]
        assert recall["recall"] == 0.5
        assert recall["matched_defect_ids"] == recall["missed_defect_ids"] == ["neg_1"]
        assert [(r["doc_id"], r["matched"]) for r in recall["details"]] == [
            ("ch4_mock", True), ("other", False)
        ]


# ---------------------------------------------------------------------------
# 4. End-to-End Dry-Run & CLI Integration Tests
# ---------------------------------------------------------------------------


class TestRunnerDryRunE2E:
    @pytest.mark.parametrize("mode", ["document-check", "section-check"])
    def test_bundled_corpus_preserves_gate_and_span_recall(
        self, bundled_manifest: Path, mode
    ) -> None:
        result = run_benchmark(
            mode=mode, manifest_path=bundled_manifest, repo_root=bundled_manifest.parent,
        )
        assert [d["actual_pass"] for d in result["documents"]] == [True, False]
        recall = result["metrics"]["labeled_defect_recall"]
        assert recall["matched_count"] == recall["total_labeled"] == 17

    def test_threshold_affects_score_diagnostics_only(self, tmp_path: Path) -> None:
        root = Path(_TEST_DIR) / "fixtures"
        entry = {"id": "ch3_sample", "relative_path": "positive_signposted_proof.typ",
                 "split": "gold_positive", "expected_pass": True}
        manifest = tmp_path / "manifest.json"
        manifest.write_text(json.dumps({"documents": [entry]}), encoding="utf-8")
        for cutoff, fp in ((.01, 0.0), (.99, 1.0)):
            result = run_benchmark(manifest_path=manifest, repo_root=root, pass_threshold=cutoff)
            doc = result["documents"][0]
            assert .01 < doc["overall_score"] < .99
            assert doc["actual_pass"] is True
            assert result["metrics"]["ch3_false_positive_rate"] == fp
            assert result["metrics"]["pass_threshold_scope"] == "subsection_scores"
            assert "conjunctive gate" in format_summary_report(result)
        assert "subsection scores" in " ".join(runner_mod.build_arg_parser().format_help().split())

    def test_documented_runner_help_uses_script_entrypoint(self) -> None:
        script = "test/benchmark/runner.py"
        proc = subprocess.run(
            [sys.executable, script, "--help"], cwd=Path(_TEST_DIR).parent,
            capture_output=True, text=True, check=True,
        )
        assert f"python {script}" in proc.stdout
        assert "--dry-run" in proc.stdout

    @pytest.mark.parametrize("book", [True, False])
    def test_render_fixture_and_mutation_under_temporary_project_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, book
    ) -> None:
        root = tmp_path / "project"
        root.mkdir()
        if book:
            (root / "main.typ").write_text('#include "chapter/source.typ"', encoding="utf-8")
        target = root / "chapter" / "source.typ"
        target.parent.mkdir()
        target.write_text("unmodified project", encoding="utf-8")
        (root / "style.typ").write_text("project style", encoding="utf-8")
        source = tmp_path / "fixture.typ"
        source.write_text("== Demo\n\n=== Test\n\nOriginal text.\n", encoding="utf-8")
        manifest = tmp_path / "manifest.json"
        entry = {"id": "ch3_3_6", "relative_path": "chapter/source.typ", "fixture_path": source.name,
                 "split": "gold_positive", "expected_pass": True}
        manifest.write_text(json.dumps({"documents": [entry]}), encoding="utf-8")
        seen = []

        def render(path, repo_root, *, replace_relpath=None):
            if book:
                assert repo_root == root and replace_relpath == entry["relative_path"]
            else:
                assert Path(path).relative_to(repo_root) == Path(entry["relative_path"])
            assert (Path(repo_root) / "style.typ").read_text() == "project style"
            seen.append((Path(path), Path(path).read_text()))
            return RenderedArtifact(page_images_base64=["AAAA"])

        def evaluate(doc, questions, *, media_blocks):
            assert media_blocks
            return DryRunDecisionEvaluator().evaluate(doc, questions)

        monkeypatch.setenv("GEMINI_API_KEY", "offline-test")
        renderer = "render_section_excerpt" if book else "render_typst_document"
        monkeypatch.setattr(runner_mod, renderer, render)
        monkeypatch.setattr(runner_mod, "_evaluate_live", evaluate)
        monkeypatch.setattr(runner_mod, "generate_synthetic_suite", lambda text, source_id: [
            runner_mod.PerturbedCase("case", "edit", source_id, (), "", text + "Added.")
        ])
        run_benchmark(live=True, manifest_path=manifest, repo_root=root)
        assert [value for _, value in seen] == [source.read_text(), source.read_text() + "Added."]
        assert not any(path.exists() for path, _ in seen)
        assert target.read_text() == "unmodified project"

    @pytest.mark.parametrize("mode", ["section-check", "document-check"])
    def test_synthetic_control_cannot_claim_existing_defect(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode
    ) -> None:
        source = Path(_TEST_DIR) / "fixtures" / "dirty_title_and_verbal_algebra.typ"
        target = tmp_path / "test.typ"
        target.write_bytes(source.read_bytes())
        manifest = tmp_path / "manifest.json"
        entry = {"id": "ch3_3_6", "relative_path": target.name, "split": "gold_positive",
                 "expected_pass": True, "subsections": [{"subsection_id": "S01"}]}
        manifest.write_text(json.dumps({"documents": [entry]}), encoding="utf-8")

        def controls(text, source_id):
            return [
                runner_mod.PerturbedCase(name, name, source_id, ("P_verbal_algebra",), "", value)
                for name, value in (("same", text), ("trailing_line", text + "\n"))
            ]

        monkeypatch.setattr(runner_mod, "generate_synthetic_suite", controls)
        result = run_benchmark(mode=mode, manifest_path=manifest, repo_root=tmp_path)
        assert len(result["synthetic_perturbations"]) == 2
        for row in result["synthetic_perturbations"]:
            assert row["score_drop"] == row["mean_subsection_drop"] == 0
            assert "P_verbal_algebra" in row["triggered_templates"]
            assert not row["matched_expected"]
            assert not row["new_triggered_templates"]

    @pytest.mark.usefixtures("pde_root")
    def test_run_benchmark_document_check_dry_run(self) -> None:
        result = run_benchmark(mode="document-check", live=False, include_synthetic=True)
        assert result["mode"] == "document-check"
        assert result["execution"] == "dry-run"

        m = result["metrics"]
        assert m["gold_subsection_count"] == 25
        assert m["hard_negative_defective_subsection_count"] == 4
        assert m["separation_margin"] > 0.0
        assert m["gold_min_subsection_score"] > m["hard_negative_max_score"]
        assert m["ch3_false_positive_rate"] == 0.0
        assert m["labeled_defect_recall"]["total_labeled"] == 17
        assert m["labeled_defect_recall"]["recall"] == 1.0
        assert len(m["template_discrimination"]) >= 15

        docs_by_id = {d["id"]: d for d in result["documents"]}
        assert docs_by_id["ch3_3_6"]["tail_collapse_warning"] is False
        assert docs_by_id["ch4_4_1"]["tail_collapse_warning"] is True

        syn = result["synthetic_perturbations"]
        assert len(syn) == 4
        for item in syn:
            assert item["matched_expected"] is True, f"Synthetic miss: {item}"
            assert item["score_drop"] > 0.0

        summary_text = format_summary_report(result)
        assert "Separation margin" in summary_text
        assert "Per-Template Discrimination Table" in summary_text
        assert "4.1.typ labeled defect recall" in summary_text

    @pytest.mark.usefixtures("pde_root")
    def test_run_benchmark_section_check_dry_run(self) -> None:
        result = run_benchmark(mode="section-check", live=False, include_synthetic=False)
        assert result["mode"] == "section-check"
        assert result["metrics"]["separation_margin"] > 0.0
        assert result["metrics"]["labeled_defect_recall"]["recall"] == 1.0

    def test_cli_dry_run_writes_json_output(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], cli_corpus: list[str]
    ) -> None:
        out_path = tmp_path / "benchmark_report.json"
        rc = main(
            [
                "--mode",
                "document-check",
                "--dry-run",
                "--no-synthetic",
                "--output",
                str(out_path),
                *cli_corpus,
            ]
        )
        assert rc == 0
        captured = capsys.readouterr().out
        assert "Calibration Benchmark" in captured
        assert out_path.is_file()
        payload = json.loads(out_path.read_text(encoding="utf-8"))
        assert payload["execution"] == "dry-run"
        assert payload["metrics"]["labeled_defect_recall"]["total_labeled"] == 17
        assert payload["metrics"]["labeled_defect_recall"]["recall"] == 1.0

    def test_live_mode_requires_gemini_api_key(
        self, monkeypatch: pytest.MonkeyPatch, bundled_manifest: Path
    ) -> None:
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
            run_benchmark(mode="document-check", live=True, include_synthetic=False,
                          manifest_path=bundled_manifest, repo_root=bundled_manifest.parent)

    def test_direct_script_invocation_dry_run(self, cli_corpus: list[str]) -> None:
        repo_dir = Path(__file__).resolve().parent.parent
        script_path = repo_dir / "test" / "benchmark" / "runner.py"
        proc = subprocess.run(
            [sys.executable, str(script_path), "--dry-run", "--no-synthetic", *cli_corpus],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"Direct script failed:\n{proc.stderr}"
        assert "Calibration Benchmark" in proc.stdout
        assert "4.1.typ labeled defect recall:  100.00%" in proc.stdout

    def test_live_multimodal_attaches_media_and_falls_back_on_render_error(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        typ_file = tmp_path / "sample.typ"
        typ_file.write_text(
            "== Demo\n\n=== Visual section\n\n"
            "#figure(rect(), caption: [A simple diagram.])\n",
            encoding="utf-8",
        )
        doc = parse_typst_text(typ_file.read_text(encoding="utf-8"), target_path=str(typ_file))
        monkeypatch.setenv("GEMINI_API_KEY", "test-key")
        evaluator = DryRunDecisionEvaluator()

        captured_calls: list[tuple[list[QuestionSpec], object]] = []

        def _fake_live(d, qs, *, media_blocks=None):
            captured_calls.append((list(qs), media_blocks))
            return evaluator.evaluate(d, qs)

        monkeypatch.setattr(runner_mod, "_evaluate_live", _fake_live)

        # Case 1: renderer succeeds -> media_blocks attached AND V_rendered_legibility included
        def _fake_render_ok(path, *, repo_root=None):
            _ = (path, repo_root)
            return RenderedArtifact(page_images_base64=["AAAA"])

        monkeypatch.setattr(runner_mod, "render_typst_document", _fake_render_ok)
        _, qs_ok = _evaluate_document(
            doc,
            live=True,
            include_multimodal=True,
            pass_threshold=0.75,
            dry_run_evaluator=evaluator,
            repo_root=tmp_path,
        )
        assert any(q.template_id == "V_rendered_legibility" for q in qs_ok)
        assert captured_calls[-1][1] == [
            {
                "type": "image",
                "data": "AAAA",
                "mime_type": "image/png",
                "resolution": "high",
            }
        ]

        # Case 2: renderer raises RenderError -> media_blocks is None AND V_rendered_legibility omitted
        def _fake_render_fail(path, *, repo_root=None):
            _ = (path, repo_root)
            raise RenderError("typst compile failed")

        monkeypatch.setattr(runner_mod, "render_typst_document", _fake_render_fail)
        _, qs_fallback = _evaluate_document(
            doc,
            live=True,
            include_multimodal=True,
            pass_threshold=0.75,
            dry_run_evaluator=evaluator,
            repo_root=tmp_path,
        )
        assert not any(q.template_id == "V_rendered_legibility" for q in qs_fallback)
        assert captured_calls[-1][1] is None
