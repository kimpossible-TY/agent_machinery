"""Unit and integration tests for Pure Reducer (`reducer.py`), `ARCHITECT_REWRITE` tier,
`store.py` skip-gate invariants, and end-to-end In-Memory Span-Splicing ACI wiring in `state_machine.py`.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import FrozenInstanceError
import io
import json
import os
from pathlib import Path
import textwrap
from unittest import mock
import unittest

from math_runner import reducer, store
from math_runner.cli import main as cli_main
from math_runner.workspace_guard import sha256_file

from helpers import cleanup_tree_with_unlink, make_case_dir, write_executable as _write_executable


SAMPLE_TYPST_DOC = """\
#import "../Styles/styles.typ": *

#local-tag-scope(s => [
== Fourier multipliers and Sobolev spaces

=== Equivalent norms and tail proof

#proposition[
  Out-of-scope untitled proposition above line 18.
]
#proof[
  Short proof line 1.
]

#proposition(title: [Plancherel norm equivalence])[
  For every $s in RR$ and $u in cal(S)(RR^n)$, the Sobolev norm is equivalent to the weighted Fourier $L^2$ norm.
]
#proof[
  Opening proof line before line 22.

  #paragraph_tab
  Scoped tail proof line 22 with display equation:
  $
    norm(u)_(H^s)^2 = integral_(RR^n) (1 + abs(xi)^2)^s abs(hat(u)(xi))^2 dif xi .
  $
  Closing scoped tail line 26.
]

=== Compressed trace subsection

#proposition(title: [Trace operator; Taylor 1.6])[
  Compressed trace statement.
]
#proof[
  Compressed 1-line trace proof.
]
])
"""


class PureReducerAndInvariantsTests(unittest.TestCase):
    def test_inserted_or_deleted_heading_cannot_transfer_completion_by_number(self):
        from math_runner.reducer import compute_kept_completed_subsections as retained

        old = "== Book\n=== A\nOne\n=== B\nTwo\n=== C\nThree\n"
        new = old.replace("=== B", "=== New\nDraft\n=== B")
        self.assertEqual(retained(old, new, ["S01", "S03"]), ["S01"])
        self.assertEqual(retained(new, old, ["S03"]), [])
        self.assertEqual(retained(old, old.replace("One", "One\nMore"), ["S03"]), ["S03"])
        repeated = old.replace("=== C", "=== B")
        self.assertEqual(retained(repeated, repeated.replace("=== B", "=== X\n=== B", 1), ["S03"]), [])

    def test_identical_subsections_do_not_inherit_their_neighbours_completion(self):
        retained = reducer.compute_kept_completed_subsections
        old = "== Book\n=== A\nOne\n=== B\nTwo\n=== B\nTwo\n"
        new = old.replace("=== B", "=== New\nDraft\n=== B", 1)
        self.assertEqual(retained(old, new, ["S01", "S03"], (2, 9)), ["S01"])
        self.assertEqual(retained(new, old, ["S03"], (2, 7)), [])
        self.assertEqual(retained(old, old.replace("One", "Revised"), ["S03"], (2, 7)), ["S03"])

    def test_shared_macro_boundary_reaches_a_balanced_window(self):
        for first, second, line in (("block", "align(left)", 8), ("align(left)", "block", 3)):
            text = f"== Topic\n#{first}[\n  first\n  block\n] #{second}[\n  other\n  second\n  line\n]\n"
            atoms = reducer._extract_balanced_atoms(text)

            class BoundedPasses(list):
                count = 0

                def __iter__(self):
                    self.count += 1
                    if self.count > 2 * len(text.splitlines()) + 2:
                        raise AssertionError("non-converging window")
                    return super().__iter__()

            with self.subTest(line=line), mock.patch.object(
                    reducer, "_extract_balanced_atoms", return_value=BoundedPasses(atoms)):
                spans = reducer.compute_allowed_aci_spans(
                    text, repair_tier="patch_local", subsection_id="S01", scope_lines=(2, 9),
                    repair_targets=[dict(template_id="P_missing_state_gap", line_start=line,
                                         line_end=line, subsection_id="S01")])
                self.assertEqual(spans, [(2, 9)])

    def setUp(self) -> None:
        self.case_dir = make_case_dir("reducer")
        self.db_path = self.case_dir / "state" / "math_runner.sqlite3"

    def tearDown(self) -> None:
        cleanup_tree_with_unlink(self.case_dir)

    def test_reducer_module_is_pure_and_transition_decision_is_frozen(self) -> None:
        reducer_src = Path(reducer.__file__).read_text(encoding="utf-8")
        for forbidden_io in ("import sqlite3", "import subprocess", "open(", "read_text(", "write_text("):
            self.assertNotIn(forbidden_io, reducer_src)

        dec = reducer.reduce_gate_outcome(passed=True, gate_phase="single", subsection_id="S01")
        self.assertEqual(dec.next_state, "DONE")
        with self.assertRaises(FrozenInstanceError):
            dec.next_state = "GATING"  # type: ignore[misc]

    def test_store_architect_rewrite_transitions_and_forbidden_skip_to_done(self) -> None:
        self.assertIn("ARCHITECT_REWRITE", store.ALL_STATES)
        self.assertIn("SCOPED_FIX_LOOP", store.ALL_STATES)
        self.assertEqual(store.VALID_TRANSITIONS, store.ALLOWED_TRANSITIONS)
        self.assertIn(("ARCHITECT_REWRITE", "DONE"), store.FORBIDDEN_SKIP_TRANSITIONS)
        self.assertIn("ARCHITECT_REWRITE", store.VALID_TRANSITIONS["GATING"])
        self.assertEqual(
            {"GATING", "PAUSED_APPROVAL", "PAUSED_QUOTA", "BLOCKED", "FAILED", "CANCELLED"}.issubset(
                store.VALID_TRANSITIONS["ARCHITECT_REWRITE"]
            ),
            True,
        )

        with closing(store.connect(self.db_path)) as conn:
            store.create_run(
                conn,
                run_id="r-arch-inv",
                target_file="/repo/4.1.typ",
                repo_root="/repo",
                scope_mode="subsection",
                base_sha256="sha-init",
                context={},
                authorized=True,
                now=10,
            )
            store.commit_step(conn, "r-arch-inv", next_state="SCOPE_VALIDATED", reason="ok", context={}, now=11)
            store.commit_step(conn, "r-arch-inv", next_state="MODEL_SELECTED", reason="ok", context={}, now=12)
            store.commit_step(conn, "r-arch-inv", next_state="GATING", reason="start_gate", context={}, now=13)
            store.commit_step(
                conn,
                "r-arch-inv",
                next_state="ARCHITECT_REWRITE",
                reason="density_compressed",
                context={},
                now=14,
            )

            # Hard Invariant: ARCHITECT_REWRITE -> DONE is strictly forbidden at SQLite layer
            with self.assertRaises(store.InvalidTransitionError):
                store.commit_step(
                    conn,
                    "r-arch-inv",
                    next_state="DONE",
                    reason="illegal_skip_gating",
                    context={},
                    current_sha256="sha-new",
                    verified_gate_sha256="sha-new",
                    now=15,
                )

            # Pause & resume round-trip from ARCHITECT_REWRITE
            store.commit_step(
                conn,
                "r-arch-inv",
                next_state="PAUSED_QUOTA",
                reason="429",
                context={},
                pause_reason="quota_exhausted",
                resume_after=100,
                now=16,
            )
            store.commit_step(
                conn,
                "r-arch-inv",
                next_state="ARCHITECT_REWRITE",
                reason="resumed",
                context={},
                now=101,
            )
            store.commit_step(
                conn,
                "r-arch-inv",
                next_state="GATING",
                reason="rewritten",
                context={},
                current_sha256="sha-new",
                verified_gate_sha256=None,
                now=102,
            )
            done = store.commit_step(
                conn,
                "r-arch-inv",
                next_state="DONE",
                reason="gate_passed",
                context={},
                current_sha256="sha-new",
                verified_gate_sha256="sha-new",
                now=103,
            )
            self.assertEqual(done["state"], "DONE")

    def test_classify_repair_tier_prioritizes_stage1_then_structural_vs_local(self) -> None:
        # 1) Stage 1 typst-lint defects ALWAYS route to patch_local first even if mixed with structural defects
        mixed = [
            {"engine": "typst-lint", "template_id": "authoring.clean-block-title", "subsection_id": "S02"},
            {"engine": "section-check", "template_id": "S_exposition_density", "subsection_id": "S02"},
        ]
        self.assertEqual(
            reducer.classify_repair_tier(
                mixed,
                document_result={"quantitative_signals": {"tail_collapse_warning": True}},
            ),
            "patch_local",
        )

        # 2) Structural expansion templates -> expand_structure
        for tid in ("S_exposition_density", "B_logical_granularity", "B_unstructured_multi_check"):
            self.assertEqual(
                reducer.classify_repair_tier(
                    [{"engine": "section-check", "template_id": tid, "subsection_id": "S02"}]
                ),
                "expand_structure",
            )

        # 3) Conjunctive quantitative_density_passed=False or tail_collapse_warning -> expand_structure
        self.assertEqual(
            reducer.classify_repair_tier(
                [{"engine": "section-check", "template_id": "P_verbal_algebra", "subsection_id": "S02"}],
                subsection_result={"gate_verdict": {"quantitative_density_passed": False}},
            ),
            "expand_structure",
        )
        self.assertEqual(
            reducer.classify_repair_tier(
                [{"engine": "document-check", "template_id": "S_interpretation", "subsection_id": "S04"}],
                document_result={"quantitative_signals": {"tail_collapse_warning": True}},
            ),
            "expand_structure",
        )

        # 4) Localized reader/equation/reference defects -> patch_local
        local_defects = [
            {"engine": "reader-check", "template_id": "P_missing_state_gap", "subsection_id": "S01"},
            {"engine": "reader-check", "template_id": "E_purpose_stated_before", "subsection_id": "S01"},
            {"engine": "section-check", "template_id": "R_supports_claim", "subsection_id": "S01"},
        ]
        self.assertEqual(reducer.classify_repair_tier(local_defects), "patch_local")

    def test_structural_blindspot_templates_and_local_block_concentration_route_to_architect_rewrite(self) -> None:
        # (a) P_missing_justification and P_transition_motivation route to expand_structure (ARCHITECT_REWRITE)
        for tid in ("P_missing_justification", "P_transition_motivation"):
            self.assertIn(tid, reducer.STRUCTURAL_EXPANSION_TEMPLATES)
            defect = {
                "engine": "section-check",
                "template_id": tid,
                "subsection_id": "S01",
                "block_id": "P22",
                "line_start": 201,
                "line_end": 206,
            }
            self.assertEqual(reducer.classify_repair_tier([defect]), "expand_structure")
            dec = reducer.reduce_gate_outcome(
                passed=False,
                gate_phase="single",
                failed_stage="section-check",
                semantic_skipped=False,
                defects=[defect],
                subsection_id="S01",
                max_retries=2,
            )
            self.assertEqual(dec.next_state, "ARCHITECT_REWRITE")
            self.assertEqual(dec.repair_tier, "expand_structure")

            # Consolidated repair_target with template_ids also routes to expand_structure
            self.assertEqual(
                reducer.classify_repair_tier(
                    [{"engine": "section-check", "template_ids": [tid], "subsection_id": "S01", "block_id": "P22"}]
                ),
                "expand_structure",
            )

        # Stage-1 typst-lint still takes priority over P_missing_justification / local concentration
        self.assertEqual(
            reducer.classify_repair_tier(
                [
                    {"engine": "typst-lint", "template_id": "authoring.require-paragraph-tab", "subsection_id": "S01"},
                    {"engine": "section-check", "template_id": "P_missing_justification", "subsection_id": "S01"},
                ],
                subsection_result={
                    "stages": {"section_check": {"gate_verdict": {"local_block_concentration_passed": False}}}
                },
            ),
            "patch_local",
        )

        # (b1) local_block_concentration_passed == False via public stage summary gate_verdict -> expand_structure
        sub_res_conc_fail = {
            "subsection_id": "S01",
            "stages": {
                "section_check": {
                    "passed": False,
                    "gate_verdict": {
                        "local_block_concentration_passed": False,
                        "concentrated_defect_blocks": [{"block_id": "P22", "line_start": 201, "line_end": 206}],
                    },
                }
            },
        }
        single_local = [
            {
                "engine": "section-check",
                "template_id": "P_verbal_algebra",
                "subsection_id": "S01",
                "block_id": "P22",
                "line_start": 201,
                "line_end": 206,
            }
        ]
        self.assertEqual(
            reducer.classify_repair_tier(single_local, subsection_result=sub_res_conc_fail),
            "expand_structure",
        )
        dec_conc = reducer.reduce_gate_outcome(
            passed=False,
            gate_phase="single",
            failed_stage="section-check",
            defects=single_local,
            subsection_id="S01",
            subsection_result=sub_res_conc_fail,
            max_retries=2,
        )
        self.assertEqual(dec_conc.next_state, "ARCHITECT_REWRITE")
        self.assertEqual(dec_conc.repair_tier, "expand_structure")

        # Scoped gate_verdict overrides top-level concentration flag in --lines mode
        sub_res_scoped_fail = {
            "subsection_id": "S01",
            "stages": {
                "section_check": {
                    "gate_verdict": {
                        "local_block_concentration_passed": True,
                        "scoped": {"local_block_concentration_passed": False},
                    }
                }
            },
        }
        sub_res_scoped_ok = {
            "subsection_id": "S01",
            "stages": {
                "section_check": {
                    "gate_verdict": {
                        "local_block_concentration_passed": False,
                        "scoped": {"local_block_concentration_passed": True},
                    }
                }
            },
        }
        self.assertEqual(
            reducer.classify_repair_tier(single_local, subsection_result=sub_res_scoped_fail),
            "expand_structure",
        )
        self.assertEqual(
            reducer.classify_repair_tier(single_local, subsection_result=sub_res_scoped_ok),
            "patch_local",
        )

        # (b2) >= 3 distinct non-Stage-1 defects on the same block_id or paragraph window -> expand_structure
        same_window_defects = [
            {
                "engine": "section-check",
                "template_id": "P_verbal_algebra",
                "subsection_id": "S01",
                "block_id": "P22",
                "line_start": 201,
                "line_end": 206,
            },
            {
                "engine": "reader-check",
                "template_id": "P_missing_state_gap",
                "subsection_id": "S01",
                "block_id": "P22",
                "line_start": 201,
                "line_end": 206,
            },
            {
                "engine": "reader-check",
                "template_id": "E_purpose_stated_before",
                "subsection_id": "S01",
                "block_id": "E23",
                "line_start": 202,
                "line_end": 205,
            },
        ]
        self.assertEqual(reducer.classify_repair_tier(same_window_defects), "expand_structure")

        # 3 distinct defects spread across 3 separate paragraphs stay patch_local
        spread_defects = [
            {"engine": "section-check", "template_id": "P_verbal_algebra", "subsection_id": "S01", "block_id": "P01", "line_start": 15, "line_end": 20},
            {"engine": "reader-check", "template_id": "P_missing_state_gap", "subsection_id": "S01", "block_id": "P02", "line_start": 40, "line_end": 46},
            {"engine": "reader-check", "template_id": "E_purpose_stated_before", "subsection_id": "S01", "block_id": "E03", "line_start": 70, "line_end": 72},
        ]
        self.assertEqual(reducer.classify_repair_tier(spread_defects), "patch_local")

    def test_compute_allowed_aci_spans_post_proof_prose_in_scoped_lines_never_leaks_backward(self) -> None:
        # Construct an S01 (L10-206) where a `#proposition` + `#proof[...]` starts at L146 and closes
        # at L198, followed by `#paragraph_tab` at L200 and post-proof duality prose `P22` at L201-206.
        doc_lines: list[str] = [
            '#import "../Styles/styles.typ": *',
            "",
            "#local-tag-scope(s => [",
            "== Sobolev spaces",
            "",
            "#paragraph_tab",
            "Introductory motivation for Sobolev spaces.",
            "",
            "",
            "=== Basic definitions and Hilbert space structure",  # L10
        ]
        while len(doc_lines) < 139:
            doc_lines.append(f"Approved exposition line {len(doc_lines) + 1} before proposition.")
        doc_lines.extend([
            "#proposition(title: [Hilbert space structure of Sobolev spaces])[",  # L140
            "  For every $s in RR$, $H^(s)(RR^(n))$ is a Hilbert space with $cal(S)$ dense.",
            "  Line 142.",
            "  Line 143.",
            "  Line 144.",
            "]",  # L145
            "#proof[",  # L146
        ])
        while len(doc_lines) < 185:
            doc_lines.append(f"  Approved proof line {len(doc_lines) + 1}.")
        doc_lines.append("  #paragraph_tab")  # L186
        while len(doc_lines) < 197:
            doc_lines.append(f"  Density sub-proof line {len(doc_lines) + 1}.")
        doc_lines.append("]")  # L198
        doc_lines.append("")  # L199
        doc_lines.append("#paragraph_tab")  # L200
        doc_lines.extend([
            "For $u in H^(s)$ and $v in H^(-s)$, define the pairing:",  # L201
            "$",  # L202
            "  angle.l u, v angle.r := integral hat(u) overline(hat(v)) dif xi .",  # L203
            "$",  # L204
            "By Cauchy-Schwarz this is bounded, and by Riesz representation the dual is $H^(-s)$.",  # L205
            "Closing duality sentence.",  # L206
            "",  # L207
            "=== Next subsection",  # L208
            "",  # L209
            "#paragraph_tab",  # L210
            "Second subsection body.",  # L211
            "])",  # L212
        ])
        text = "\n".join(doc_lines) + "\n"
        self.assertEqual(doc_lines[145], "#proof[")
        self.assertEqual(doc_lines[197], "]")
        self.assertEqual(doc_lines[199], "#paragraph_tab")
        self.assertIn("Closing duality sentence.", doc_lines[205])

        # 1) P22 (L201-206) inside --lines 186:206 MUST NOT expand backward into L10-185 (or L146)
        spans = reducer.compute_allowed_aci_spans(
            text,
            repair_tier="expand_structure",
            subsection_id="S01",
            scope_lines=(186, 206),
            repair_targets=[
                {
                    "subsection_id": "S01",
                    "block_id": "P22",
                    "line_start": 201,
                    "line_end": 206,
                    "template_ids": ["P_missing_justification", "P_transition_motivation"],
                }
            ],
        )
        self.assertEqual(spans, [(199, 206)])
        self.assertGreaterEqual(spans[0][0], 186)
        self.assertLessEqual(spans[0][1], 206)

        # 2) Even if a subsection-wide S01 target coexists with concrete P22, still stays clamped >= 186!
        spans_mixed = reducer.compute_allowed_aci_spans(
            text,
            repair_tier="expand_structure",
            subsection_id="S01",
            scope_lines=(186, 206),
            repair_targets=[
                {
                    "subsection_id": "S01",
                    "block_id": "S01",
                    "line_start": 10,
                    "line_end": 206,
                    "template_ids": ["S_exposition_density"],
                },
                {
                    "subsection_id": "S01",
                    "block_id": "P22",
                    "line_start": 201,
                    "line_end": 206,
                    "template_ids": ["P_missing_justification"],
                },
            ],
        )
        self.assertEqual(spans_mixed, [(199, 206)])
        self.assertGreaterEqual(spans_mixed[0][0], 186)

        # 3) If target is strictly inside the `#proof[...]` tail (L187-197), it still expands to full proof L146-198
        spans_in_proof = reducer.compute_allowed_aci_spans(
            text,
            repair_tier="expand_structure",
            subsection_id="S01",
            scope_lines=(186, 206),
            repair_targets=[
                {
                    "subsection_id": "S01",
                    "block_id": "P21",
                    "line_start": 187,
                    "line_end": 197,
                    "template_ids": ["B_logical_granularity"],
                }
            ],
        )
        self.assertEqual(spans_in_proof, [(146, 206)])

    def test_gate_forwards_gate_verdict_and_collects_local_block_concentration_defects(self) -> None:
        from dataclasses import replace as dc_replace

        from math_runner import gate
        from math_runner.config import MathRunnerConfig

        repo_dir = self.case_dir / "repo_conc"
        repo_dir.mkdir(parents=True, exist_ok=True)
        (repo_dir / "main.typ").write_text("// stub\n", encoding="utf-8")
        target = repo_dir / "sec.typ"
        target.write_text(
            "== Sobolev spaces\n\n"
            "=== Basic definitions\n\n"
            "#paragraph_tab\n"
            "Motivation paragraph.\n\n"
            "#proposition(title: [Hilbert structure])[\n"
            "  Statement.\n"
            "]\n"
            "#proof[\n"
            "  Proof body.\n"
            "]\n\n"
            "#paragraph_tab\n"
            "Unwrapped duality paragraph with compressed Riesz claim.\n",
            encoding="utf-8",
        )

        # Case 1: section-check fails SOLELY due to local_block_concentration_passed == False
        # with empty raw `scoped_defects` -> gate.py MUST still surface P22's defects in repair_targets
        # AND forward gate_verdict into public stage summaries.
        s2_verdict = {
            "architecture": "conjunctive_v1",
            "core_defects_passed": True,
            "local_block_concentration_passed": False,
            "concentrated_defect_blocks": [
                {
                    "block_id": "P22",
                    "subsection_id": "S01",
                    "line_start": 15,
                    "line_end": 16,
                    "defect_count": 3,
                    "template_ids": ["P_verbal_algebra", "P_missing_state_gap", "E_purpose_stated_before"],
                }
            ],
            "scoped": {
                "passed": False,
                "core_defects_passed": True,
                "local_block_concentration_passed": False,
                "concentrated_defect_blocks": [
                    {
                        "block_id": "P22",
                        "subsection_id": "S01",
                        "line_start": 15,
                        "line_end": 16,
                        "defect_count": 3,
                        "template_ids": ["P_verbal_algebra", "P_missing_state_gap", "E_purpose_stated_before"],
                    }
                ],
            },
        }
        s3_verdict = {"architecture": "conjunctive_v1", "reader_paragraphs_passed": True}
        s4_verdict = {"architecture": "conjunctive_v1", "local_block_concentration_passed": True}

        def fake_run_json(argv: list[str], *, cwd=None, timeout_sec: int = 360):
            if "check-authoring" in argv:
                return 0, {"passed": True, "parse_failures": [], "configuration_failures": [], "diagnostics": []}, "{}", ""
            if "section-check" in argv:
                return (
                    1,
                    {
                        "mode": "section-check",
                        "overall_score": 0.84,
                        "passed": False,
                        "tier1_math_gate_passed": True,
                        "defects": [],
                        "scoped_score": 0.82,
                        "scoped_passed": False,
                        "scoped_defects": [],
                        "gate_verdict": s2_verdict,
                        "raw_answers": {"Q1": {}},
                    },
                    "{}",
                    "",
                )
            if "reader-check" in argv:
                return (
                    0,
                    {
                        "mode": "reader-check",
                        "overall_score": 0.92,
                        "passed": True,
                        "defects": [],
                        "scoped_score": 0.92,
                        "scoped_passed": True,
                        "scoped_defects": [],
                        "reader_paragraphs": [{"block_id": "P22", "line_start": 15, "line_end": 16, "passed": True, "score": 0.92}],
                        "gate_verdict": s3_verdict,
                        "raw_answers": {"Q1": {}},
                    },
                    "{}",
                    "",
                )
            return (
                0,
                {
                    "mode": "document-check",
                    "overall_score": 0.91,
                    "passed": True,
                    "tier1_math_gate_passed": True,
                    "defects": [],
                    "gate_verdict": s4_verdict,
                    "raw_answers": {"Q1": {}},
                },
                "{}",
                "",
            )

        cfg = dc_replace(
            MathRunnerConfig.from_env(state_dir=self.case_dir / "st", db_path=self.db_path),
            typst_lint_bin="mock-typst-lint",
            math_agent_linter_bin="mock-math-linter",
        )
        with mock.patch.object(gate, "_run_json_command", side_effect=fake_run_json):
            report = gate.run_gate(cfg, target, lines_arg="11:16", repo_root_arg=repo_dir)

        self.assertFalse(report["passed"])
        self.assertEqual(report["failed_stage"], "section-check")
        sub_res = report["subsection_results"][0]
        self.assertEqual(sub_res["stages"]["section_check"]["gate_verdict"], s2_verdict)
        self.assertEqual(sub_res["stages"]["reader_check"]["gate_verdict"], s3_verdict)
        self.assertTrue(report["repair_targets"])
        p22_target = next(rt for rt in report["repair_targets"] if rt["block_id"] == "P22")
        self.assertEqual(
            set(p22_target["template_ids"]),
            {"P_verbal_algebra", "P_missing_state_gap", "E_purpose_stated_before"},
        )
        self.assertEqual((p22_target["line_start"], p22_target["line_end"]), (15, 16))
        self.assertEqual(
            reducer.classify_repair_tier(report["defects"], subsection_result=sub_res),
            "expand_structure",
        )

        # Case 2: Passing section + document-check forwards s4_summary["gate_verdict"] into document_result
        def fake_run_json_pass(argv: list[str], *, cwd=None, timeout_sec: int = 360):
            if "section-check" in argv:
                return (
                    0,
                    {
                        "mode": "section-check",
                        "overall_score": 0.94,
                        "passed": True,
                        "tier1_math_gate_passed": True,
                        "defects": [],
                        "gate_verdict": {"local_block_concentration_passed": True},
                        "raw_answers": {"Q1": {}},
                    },
                    "{}",
                    "",
                )
            return fake_run_json(argv, cwd=cwd, timeout_sec=timeout_sec)

        with mock.patch.object(gate, "_run_json_command", side_effect=fake_run_json_pass):
            doc_report = gate.run_gate(cfg, target, section_flag=True, repo_root_arg=repo_dir)
        self.assertTrue(doc_report["passed"])
        self.assertEqual(doc_report["document_result"]["gate_verdict"], s4_verdict)

    def test_compute_allowed_aci_spans_expand_structure_and_patch_local_macro_balance(self) -> None:
        lines = SAMPLE_TYPST_DOC.splitlines()
        total = len(lines)
        self.assertEqual(lines[-1].strip(), "])")

        # 1) Full subsection expand_structure on S02 excludes trailing `])` of #local-tag-scope
        s02_spans = reducer.compute_allowed_aci_spans(
            SAMPLE_TYPST_DOC,
            repair_tier="expand_structure",
            subsection_id="S02",
            scope_lines=None,
            repair_targets=[
                {
                    "subsection_id": "S02",
                    "block_id": "S02",
                    "line_start": 29,
                    "line_end": total,
                    "template_ids": ["S_exposition_density"],
                }
            ],
        )
        self.assertEqual(len(s02_spans), 1)
        s02_lo, s02_hi = s02_spans[0]
        self.assertTrue(lines[s02_lo - 1].startswith("=== Compressed trace subsection"))
        self.assertEqual(lines[s02_hi - 1].strip(), "]")
        self.assertLess(s02_hi, total)  # `])` on final line is preserved outside editable span!

        # 2) Narrow `--lines` overlapping only the `#proof[...]` of the second proposition in S01:
        #    expands to cover the full enclosing `#proof[...]` so the proof isn't sliced mid-macro,
        #    WITHOUT dragging in the untitled out-of-scope `#proposition[` at lines 8-10!
        proof_open_line = next(i for i, ln in enumerate(lines, 1) if "Opening proof line before line 22." in ln) - 1
        scoped_tail_start = next(i for i, ln in enumerate(lines, 1) if "Scoped tail proof line 22" in ln)
        proof_close_line = next(
            i for i in range(scoped_tail_start, total + 1) if lines[i - 1].strip() == "]"
        )
        untitled_prop_line = next(i for i, ln in enumerate(lines, 1) if ln.strip() == "#proposition[")

        s01_clipped = reducer.compute_allowed_aci_spans(
            SAMPLE_TYPST_DOC,
            repair_tier="expand_structure",
            subsection_id="S01",
            scope_lines=(scoped_tail_start, total),
            repair_targets=[
                {
                    "subsection_id": "S01",
                    "block_id": "P02",
                    "line_start": scoped_tail_start,
                    "line_end": proof_close_line,
                    "template_ids": ["B_logical_granularity"],
                }
            ],
        )
        self.assertEqual(s01_clipped, [(proof_open_line, proof_close_line)])
        self.assertGreater(s01_clipped[0][0], untitled_prop_line + 3)

        # 3) `patch_local` inside `#proof[...]` stays strictly inside proof body (doesn't clobber `#proof[` or `]`)
        eq_mid_line = next(i for i, ln in enumerate(lines, 1) if "norm(u)_(H^s)^2" in ln)
        local_spans = reducer.compute_allowed_aci_spans(
            SAMPLE_TYPST_DOC,
            repair_tier="patch_local",
            subsection_id="S01",
            scope_lines=None,
            repair_targets=[
                {
                    "subsection_id": "S01",
                    "block_id": "E01",
                    "line_start": eq_mid_line,
                    "line_end": eq_mid_line,
                    "template_ids": ["E_purpose_stated_before"],
                }
            ],
        )
        self.assertEqual(len(local_spans), 1)
        p_lo, p_hi = local_spans[0]
        self.assertGreater(p_lo, proof_open_line)
        self.assertLess(p_hi, proof_close_line)
        # Multi-line `$ ... $` display math block is kept intact inside `[p_lo, p_hi]`
        excerpt = "\n".join(lines[p_lo - 1 : p_hi])
        self.assertEqual(excerpt.count("$") % 2, 0)

    def test_pure_reduce_gate_and_repair_outcomes(self) -> None:
        # Stage 1 fail-fast -> SCOPED_FIX_LOOP, increments stage1 retry only
        d_s1 = reducer.reduce_gate_outcome(
            passed=False,
            gate_phase="subsection",
            failed_stage="typst-lint",
            semantic_skipped=True,
            defects=[{"engine": "typst-lint", "template_id": "authoring.require-block-title", "subsection_id": "S01"}],
            subsection_id="S01",
            stage1_retries_used=0,
            semantic_retries_used=0,
            semantic_already_ran=False,
            max_retries=2,
        )
        self.assertEqual(d_s1.next_state, "SCOPED_FIX_LOOP")
        self.assertEqual(d_s1.repair_tier, "patch_local")
        self.assertTrue(d_s1.increment_stage1_retry)
        self.assertFalse(d_s1.increment_semantic_retry)

        # Structural semantic failure -> ARCHITECT_REWRITE, increments semantic retry
        d_arch = reducer.reduce_gate_outcome(
            passed=False,
            gate_phase="subsection",
            failed_stage="section-check",
            semantic_skipped=False,
            defects=[{"engine": "section-check", "template_id": "S_exposition_density", "subsection_id": "S02"}],
            subsection_id="S02",
            stage1_retries_used=1,
            semantic_retries_used=0,
            semantic_already_ran=False,
            max_retries=2,
        )
        self.assertEqual(d_arch.next_state, "ARCHITECT_REWRITE")
        self.assertEqual(d_arch.repair_tier, "expand_structure")
        self.assertTrue(d_arch.increment_semantic_retry)
        self.assertTrue(d_arch.mark_semantic_ran)

        # ARCHITECT_REWRITE completion -> GATING with reset_recheck_window=True (no narrow recheck)
        r_arch_ok = reducer.reduce_repair_outcome(
            current_state="ARCHITECT_REWRITE",
            cli_status="ok",
            applied=True,
            preflight_stage1_passed=True,
            scope_mode="section",
            step_subsection="S02",
            prev_semantic_skipped=False,
            repair_targets=[{"subsection_id": "S02", "line_start": 30, "line_end": 45}],
            new_total_lines=70,
            line_delta=25,
        )
        self.assertEqual(r_arch_ok.next_state, "GATING")
        self.assertTrue(r_arch_ok.reset_recheck_window)
        self.assertIsNone(r_arch_ok.pending_recheck_lines)

        # Stage-1 preflight rejection -> stays in ARCHITECT_REWRITE with use_preflight_feedback=True, then BLOCKED
        r_pf_retry = reducer.reduce_repair_outcome(
            current_state="ARCHITECT_REWRITE",
            cli_status="ok",
            applied=False,
            preflight_stage1_passed=False,
            rejection_reason="stage1_preflight_failed",
            preflight_retries_used=0,
            max_preflight_retries=2,
            step_subsection="S02",
        )
        self.assertEqual(r_pf_retry.next_state, "ARCHITECT_REWRITE")
        self.assertTrue(r_pf_retry.use_preflight_feedback)

        r_pf_exhausted = reducer.reduce_repair_outcome(
            current_state="ARCHITECT_REWRITE",
            cli_status="ok",
            applied=False,
            preflight_stage1_passed=False,
            rejection_reason="stage1_preflight_failed",
            preflight_retries_used=2,
            max_preflight_retries=2,
            step_subsection="S02",
        )
        self.assertEqual(r_pf_exhausted.next_state, "BLOCKED")


class TwoTierArchitectAndScopedFixIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.case_dir = make_case_dir("two-tier-e2e")
        self.state_dir = self.case_dir / "state"
        self.bin_dir = self.case_dir / "bin"
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        self.repo_dir = self.case_dir / "repo"
        self.repo_dir.mkdir(parents=True, exist_ok=True)
        (self.repo_dir / "main.typ").write_text("// Stub root\n", encoding="utf-8")

    def tearDown(self) -> None:
        cleanup_tree_with_unlink(self.case_dir)

    def _invoke_cli(
        self,
        argv: list[str],
        *,
        extra_env: dict[str, str] | None = None,
        now_fn=None,
    ) -> tuple[int, str, str]:
        env = {
            **os.environ,
            "MATH_RUNNER_STATE_DIR": str(self.state_dir),
            "MATH_RUNNER_DB": str(self.state_dir / "math_runner.sqlite3"),
            "MATH_RUNNER_DEFAULT_READINESS": str(self.case_dir / "default_readiness.json"),
        }
        if extra_env:
            env.update(extra_env)
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False), mock.patch("sys.stdout", out_buf), mock.patch(
            "sys.stderr", err_buf
        ):
            kwargs = {"now_fn": now_fn} if now_fn is not None else {}
            code = cli_main(argv, **kwargs)
        return code, out_buf.getvalue(), err_buf.getvalue()

    def test_e2e_two_tier_architect_rewrite_preflight_feedback_and_scoped_fix_via_aci(self) -> None:
        """Full state machine traversal using real read-only Span-Splicing ACI (`patches` JSON):
        1. Stage 1 dirty title -> SCOPED_FIX_LOOP (`scoped_fix:S01`, `patch_local`)
        2. Stage 2 `S_exposition_density` -> ARCHITECT_REWRITE (`architect_rewrite:S01`, `expand_structure`)
           - Attempt #1 proposes a bullet list `- Bad list` inside `#proof[...]`: caught in 50ms Stage-1
             preflight WITHOUT modifying `<file.typ>` on disk, retried with `preflight_feedback`!
           - Attempt #2 sees `preflight_feedback` and expands into valid multi-paragraph `#paragraph_tab` prose.
        3. Stage 3 `P_repeated_tool_no_contrast` -> SCOPED_FIX_LOOP (`scoped_fix:S01`, `patch_local`)
        4. Fresh GATING + Stage 4 light/dark PDFs -> DONE (`exit 0`, `target_sha256 == verified_gate_sha256`).
        """
        initial_typst = (
            '#import "../Styles/styles.typ": *\n\n'
            "#local-tag-scope(s => [\n"
            "== Trace theory on Sobolev spaces\n\n"
            "=== Trace theorem and boundary restriction\n\n"
            "#proposition(title: [Trace theorem; Taylor 1.6])[\n"
            "  For $s > 1 / 2$, restriction to $x_n = 0$ extends continuously from $H^s(RR^n)$ to $H^(s - 1/2)(RR^(n-1))$.\n"
            "]\n"
            "#proof[\n"
            "  COMPRESSED_TRACE_PROOF\n"
            "]\n"
            "])\n"
        )
        target = self.repo_dir / "4.1.typ"
        target.write_text(initial_typst, encoding="utf-8")

        mock_linter = _write_executable(
            self.bin_dir / "two-tier-linter",
            textwrap.dedent(
                """\
                #!/usr/bin/env python3
                import argparse
                import json
                from pathlib import Path
                import sys

                p = argparse.ArgumentParser()
                sub = p.add_subparsers(dest="mode", required=True)
                for name in ("section-check", "reader-check", "document-check"):
                    sp = sub.add_parser(name)
                    sp.add_argument("file")
                    sp.add_argument("--subsection", default="S01")
                    sp.add_argument("--lines", default=None)
                    sp.add_argument("--repo-root", default=None)
                    sp.add_argument("--glossary", default=None)
                    sp.add_argument("--all-proof-paragraphs", action="store_true")
                    sp.add_argument("--replace-in-repo", default=None)
                    sp.add_argument("--output-pdf", default=None)
                    sp.add_argument("--output-dark-pdf", default=None)
                    sp.add_argument("--theme", default="both")
                    sp.add_argument("--dry-run", action="store_true")
                    sp.add_argument("--json", action="store_true")
                args = p.parse_args()
                text = Path(args.file).read_text(encoding="utf-8")
                lines = text.splitlines()
                lr = [int(x) for x in args.lines.split(":", 1)] if args.lines else [1, len(lines)]

                if args.mode == "document-check":
                    if args.output_pdf:
                        lp = Path(args.output_pdf)
                        lp.parent.mkdir(parents=True, exist_ok=True)
                        lp.write_bytes(b"%PDF-1.4 light\\n")
                    if args.output_dark_pdf:
                        dp = Path(args.output_dark_pdf)
                        dp.parent.mkdir(parents=True, exist_ok=True)
                        dp.write_bytes(b"%PDF-1.4 dark\\n")
                    else:
                        lp = Path(args.output_pdf)
                        lp.with_name(f"{lp.stem}_dark.pdf").write_bytes(b"%PDF-1.4 dark\\n")
                    print(json.dumps({
                        "mode": "document-check",
                        "overall_score": 0.94,
                        "passed": True,
                        "tier1_math_gate_passed": True,
                        "subsection_scores": {"S01": 0.94},
                        "quantitative_signals": {"tail_collapse_warning": False},
                        "defects": [],
                        "raw_answers": {"Q1": {}},
                    }))
                    sys.exit(0)

                if args.mode == "section-check":
                    if "COMPRESSED_TRACE_PROOF" in text:
                        defects = [{
                            "subsection_id": "S01",
                            "block_id": "S01",
                            "line_start": 6,
                            "line_end": len(lines) - 1,
                            "template_id": "S_exposition_density",
                            "severity": "major",
                            "defect_probability": 0.92,
                            "confidence": 0.95,
                            "prescription": "Expand compressed trace subsection with motivation and intermediate Fourier steps.",
                        }]
                        passed = False
                    else:
                        defects = []
                        passed = True
                    print(json.dumps({
                        "mode": "section-check",
                        "overall_score": 0.93 if passed else 0.42,
                        "passed": passed,
                        "tier1_math_gate_passed": True,
                        "defects": defects,
                        "raw_answers": {"Q1": {}},
                        "scoped_score": (0.93 if passed else 0.42) if args.lines else None,
                        "scoped_passed": passed if args.lines else None,
                        "scoped_defects": defects if args.lines else [],
                    }))
                    sys.exit(0 if passed else 1)

                # reader-check
                defects = []
                for idx, ln in enumerate(lines, start=1):
                    if lr[0] <= idx <= lr[1] and "NEEDS_ISOMETRY_CONTRAST" in ln:
                        defects.append({
                            "subsection_id": "S01",
                            "block_id": "P02",
                            "line_start": idx,
                            "line_end": idx,
                            "template_id": "P_repeated_tool_no_contrast",
                            "severity": "major",
                            "defect_probability": 0.86,
                            "confidence": 0.91,
                            "prescription": "Contrast forward Fourier Plancherel transfer with inverse synthesis.",
                        })
                passed = len(defects) == 0
                print(json.dumps({
                    "mode": "reader-check",
                    "overall_score": 0.95 if passed else 0.68,
                    "passed": passed,
                    "defects": defects,
                    "raw_answers": {"Q1": {}},
                    "scoped_score": (0.95 if passed else 0.68) if args.lines else None,
                    "scoped_passed": passed if args.lines else None,
                    "scoped_defects": defects if args.lines else [],
                    "reader_paragraphs": [{"block_id": "P02", "line_start": lr[0], "line_end": lr[1], "passed": passed, "score": 0.95 if passed else 0.68}],
                }))
                sys.exit(0 if passed else 1)
                """
            ),
        )

        cli_calls_path = self.case_dir / "aci_cli_calls.json"
        cli_calls_path.write_text("[]", encoding="utf-8")

        aci_codex = _write_executable(
            self.bin_dir / "aci-codex",
            textwrap.dedent(
                f"""\
                #!/usr/bin/env python3
                import json
                from pathlib import Path
                import sys

                prompt = sys.stdin.read()
                tpath = Path({str(target)!r})
                disk_text = tpath.read_text(encoding="utf-8")
                disk_lines = disk_text.splitlines()

                # Verify read-only sandbox flag is passed by Span-Splicing ACI!
                assert 'sandbox_mode="read-only"' in sys.argv, f"Expected read-only codex call: {{sys.argv}}"

                log_p = Path({str(cli_calls_path)!r})
                calls = json.loads(log_p.read_text(encoding="utf-8"))
                call_no = len(calls) + 1
                calls.append({{"call_no": call_no, "prompt": prompt, "disk_sha_len": len(disk_text)}})
                log_p.write_text(json.dumps(calls), encoding="utf-8")

                if call_no == 1:
                    # Step 1: SCOPED_FIX_LOOP (`patch_local`) fixing Stage 1 dirty block title
                    assert "Surgical Editor" in prompt
                    title_ln = next(i for i, ln in enumerate(disk_lines, 1) if "Taylor 1.6" in ln)
                    payload = {{
                        "status": "completed",
                        "summary": "Cleaned block title.",
                        "question": None,
                        "patches": [{{
                            "line_start": title_ln,
                            "line_end": title_ln,
                            "replacement_text": "#proposition(title: [Sobolev trace theorem])[",
                        }}],
                    }}
                elif call_no == 2:
                    # Step 2 (Attempt #1): ARCHITECT_REWRITE (`expand_structure`) emits an illegal bullet list in #proof!
                    assert "Architect Rewriter" in prompt
                    s01_lo = next(i for i, ln in enumerate(disk_lines, 1) if ln.startswith("=== Trace theorem"))
                    s01_hi = len(disk_lines) - 1
                    payload = {{
                        "status": "completed",
                        "summary": "Expanded subsection (with accidental bullet list).",
                        "question": None,
                        "patches": [{{
                            "line_start": s01_lo,
                            "line_end": s01_hi,
                            "replacement_text": (
                                "=== Trace theorem and boundary restriction\\n\\n"
                                "#proposition(title: [Sobolev trace theorem])[\\n"
                                "  For $s > 1 / 2$, restriction extends continuously.\\n"
                                "]\\n"
                                "#proof[\\n"
                                "  - Illegal bullet item inside proof.\\n"
                                "]"
                            ),
                        }}],
                    }}
                elif call_no == 3:
                    # Step 2 (Attempt #2): Target file on disk MUST still have COMPRESSED_TRACE_PROOF untouched!
                    assert "COMPRESSED_TRACE_PROOF" in disk_text, "Failed Stage-1 preflight corrupted target_file on disk!"
                    assert "PREVIOUS PATCH REJECTED BY 50ms STAGE-1" in prompt
                    assert "authoring.no-list-in-proof" in prompt
                    s01_lo = next(i for i, ln in enumerate(disk_lines, 1) if ln.startswith("=== Trace theorem"))
                    s01_hi = len(disk_lines) - 1
                    payload = {{
                        "status": "completed",
                        "summary": "Expanded trace subsection cleanly with continuous prose and sub-proof roadmap.",
                        "question": None,
                        "patches": [{{
                            "line_start": s01_lo,
                            "line_end": s01_hi,
                            "replacement_text": (
                                "=== Trace theorem and boundary restriction\\n\\n"
                                "#paragraph_tab\\n"
                                "For smooth functions restriction to a hyperplane is pointwise, whereas general $L^2$ functions lack boundary values; we bridge this gap when $s > 1 / 2$ via integrable normal Fourierslices.\\n\\n"
                                "#proposition(title: [Sobolev trace theorem])[\\n"
                                "  For $s > 1 / 2$, restriction to $x_n = 0$ extends continuously from $H^s(RR^n)$ to $H^(s - 1/2)(RR^(n-1))$.\\n"
                                "]\\n"
                                "#proof[\\n"
                                "  We first establish the trace inequality on Schwartz functions via Cauchy-Schwarz in the normal frequency variable and then extend by density.\\n"
                                "  $ abs(hat(u)(xi', 0))^2 <= C_s integral_(RR) (1 + abs(xi')^2 + xi_n^2)^s abs(hat(u)(xi', xi_n))^2 dif xi_n . $\\n\\n"
                                "  #paragraph_tab\\n"
                                "  NEEDS_ISOMETRY_CONTRAST\\n"
                                "]"
                            ),
                        }}],
                    }}
                else:
                    # Step 3: SCOPED_FIX_LOOP (`patch_local`) fixing local reader-check contrast defect
                    assert "Surgical Editor" in prompt
                    p_ln = next(i for i, ln in enumerate(disk_lines, 1) if "NEEDS_ISOMETRY_CONTRAST" in ln)
                    payload = {{
                        "status": "completed",
                        "summary": "Added explicit Plancherel forward/inverse role contrast.",
                        "question": None,
                        "patches": [{{
                            "line_start": p_ln,
                            "line_end": p_ln,
                            "replacement_text": "  Whereas Plancherel earlier converted the spatial $H^s$ norm into frequency weights, we now apply Plancherel in the tangential variables $xi'$ in reverse to recover the $H^(s - 1/2)(RR^(n-1))$ norm of the boundary trace.",
                        }}],
                    }}

                out_idx = sys.argv.index("-o") + 1
                Path(sys.argv[out_idx]).write_text(json.dumps(payload), encoding="utf-8")
                print(json.dumps({{"session_id": f"aci-sess-{{call_no}}"}}))
                sys.exit(0)
                """
            ),
        )

        rc, out, err = self._invoke_cli(
            [
                "run",
                str(target),
                "--section",
                "--repo-root",
                str(self.repo_dir),
                "--cli",
                "codex",
                "--max-retries",
                "3",
                "--run-id",
                "mrun-two-tier-01",
                "--authorize",
                "--json",
            ],
            extra_env={
                "MATH_RUNNER_MATH_LINTER_BIN": str(mock_linter),
                "MATH_RUNNER_CODEX_BIN": str(aci_codex),
            },
        )
        self.assertEqual(rc, 0, err)
        summary = json.loads(out)
        self.assertEqual(summary["state"], "DONE")
        self.assertEqual(summary["target_sha256"], summary["verified_gate_sha256"])
        self.assertIsNone(summary["boundary_violation"])
        self.assertTrue(Path(summary["output_pdfs"]["light"]).is_file())
        self.assertTrue(Path(summary["output_pdfs"]["dark"]).is_file())

        # Inspect full SQLite history: verify both ARCHITECT_REWRITE and SCOPED_FIX_LOOP checkpoints & attempts
        rc_h, out_h, _ = self._invoke_cli(["status", "--run-id", "mrun-two-tier-01", "--history", "--json"])
        self.assertEqual(rc_h, 0)
        hist = json.loads(out_h)

        states = [t["to_state"] for t in hist["transitions"]]
        self.assertIn("SCOPED_FIX_LOOP", states)
        self.assertIn("ARCHITECT_REWRITE", states)
        self.assertEqual(hist["transitions"][-1]["from_state"], "GATING")
        self.assertEqual(hist["transitions"][-1]["to_state"], "DONE")

        attempts = hist["step_attempts"]
        arch_attempts = [a for a in attempts if a["step_name"] == "architect_rewrite:S01"]
        scoped_attempts = [a for a in attempts if a["step_name"] == "scoped_fix:S01"]
        self.assertEqual(len(arch_attempts), 2)
        self.assertEqual(arch_attempts[0]["status"], "preflight_rejected")
        self.assertEqual(arch_attempts[1]["status"], "ok")
        self.assertEqual(len(scoped_attempts), 2)

        # Confirm outer `#local-tag-scope` closing `])` remained intact and final file passes Typst structure
        final_text = target.read_text(encoding="utf-8")
        self.assertTrue(final_text.rstrip().endswith("])"))
        self.assertNotIn("Illegal bullet item", final_text)
        self.assertIn("Plancherel in the tangential variables", final_text)

    def test_architect_rewrite_quota_pause_and_resume_preserves_tier(self) -> None:
        target = self.repo_dir / "sec.typ"
        target.write_text(
            "== Main\n\n=== Topic\n\n#proposition(title: [Clean title])[\n  Claim.\n]\n#proof[\n  STUB_DENSITY\n]\n",
            encoding="utf-8",
        )

        mock_linter = _write_executable(
            self.bin_dir / "density-linter",
            textwrap.dedent(
                """\
                #!/usr/bin/env python3
                import argparse, json
                from pathlib import Path
                import sys

                p = argparse.ArgumentParser()
                sub = p.add_subparsers(dest="mode", required=True)
                for name in ("section-check", "reader-check"):
                    sp = sub.add_parser(name)
                    sp.add_argument("file")
                    sp.add_argument("--subsection", default="S01")
                    sp.add_argument("--lines", default=None)
                    sp.add_argument("--repo-root", default=None)
                    sp.add_argument("--glossary", default=None)
                    sp.add_argument("--all-proof-paragraphs", action="store_true")
                    sp.add_argument("--dry-run", action="store_true")
                    sp.add_argument("--json", action="store_true")
                args = p.parse_args()
                txt = Path(args.file).read_text(encoding="utf-8")
                if args.mode == "section-check" and "STUB_DENSITY" in txt:
                    print(json.dumps({
                        "mode": "section-check",
                        "overall_score": 0.40,
                        "passed": False,
                        "tier1_math_gate_passed": True,
                        "defects": [{
                            "subsection_id": "S01",
                            "block_id": "S01",
                            "line_start": 3,
                            "line_end": 10,
                            "template_id": "B_unstructured_multi_check",
                            "severity": "major",
                            "defect_probability": 0.90,
                            "confidence": 0.92,
                            "prescription": "Decompose unstructured proof into explicit sub-proof paragraphs.",
                        }],
                        "raw_answers": {"Q1": {}},
                    }))
                    sys.exit(1)
                print(json.dumps({
                    "mode": args.mode,
                    "overall_score": 0.95,
                    "passed": True,
                    "tier1_math_gate_passed": True,
                    "defects": [],
                    "raw_answers": {"Q1": {}},
                    "reader_paragraphs": [{"block_id": "P01", "line_start": 8, "line_end": 10, "passed": True, "score": 0.95}] if args.mode == "reader-check" else [],
                }))
                sys.exit(0)
                """
            ),
        )

        codex_429 = _write_executable(
            self.bin_dir / "codex-429",
            "#!/usr/bin/env python3\nimport sys\nsys.stderr.write('429 rate limit retry-after: 60s\\n')\nsys.exit(1)\n",
        )
        codex_ok = _write_executable(
            self.bin_dir / "codex-ok",
            textwrap.dedent(
                """\
                #!/usr/bin/env python3
                import json
                from pathlib import Path
                import sys
                prompt = sys.stdin.read()
                assert "Architect Rewriter" in prompt
                out_idx = sys.argv.index("-o") + 1
                Path(sys.argv[out_idx]).write_text(json.dumps({
                    "status": "completed",
                    "summary": "Expanded structured proof.",
                    "question": None,
                    "patches": [{
                        "line_start": 8,
                        "line_end": 10,
                        "replacement_text": "#proof[\\n  Expanded structured proof paragraph with full justification.\\n]",
                    }],
                }), encoding="utf-8")
                print(json.dumps({"session_id": "arch-resumed"}))
                sys.exit(0)
                """
            ),
        )

        clock = [1_700_000_000]
        rc_q, out_q, _ = self._invoke_cli(
            [
                "run",
                str(target),
                "--subsection",
                "S01",
                "--repo-root",
                str(self.repo_dir),
                "--cli",
                "codex",
                "--run-id",
                "mrun-arch-quota",
                "--authorize",
                "--json",
            ],
            extra_env={
                "MATH_RUNNER_MATH_LINTER_BIN": str(mock_linter),
                "MATH_RUNNER_CODEX_BIN": str(codex_429),
            },
            now_fn=lambda: clock[0],
        )
        self.assertEqual(rc_q, 10)
        self.assertEqual(json.loads(out_q)["state"], "PAUSED_QUOTA")

        clock[0] = 1_700_000_120
        rc_res, out_res, err_res = self._invoke_cli(
            ["resume", "--run-id", "mrun-arch-quota", "--json"],
            extra_env={
                "MATH_RUNNER_MATH_LINTER_BIN": str(mock_linter),
                "MATH_RUNNER_CODEX_BIN": str(codex_ok),
            },
            now_fn=lambda: clock[0],
        )
        self.assertEqual(rc_res, 0, err_res)
        res_sum = json.loads(out_res)
        self.assertEqual(res_sum["state"], "DONE")
        arch_steps = [a for a in res_sum["attempts"] if a["step_name"] == "architect_rewrite:S01"]
        self.assertEqual(len(arch_steps), 2)
        self.assertEqual([a["status"] for a in arch_steps], ["quota_429", "ok"])



E2E_WIDEHAT_STDERR_TEMPLATE = (
    "Error rendering section excerpt: typst compile failed (exit 1) for "
    "/private/var/folders/n3/T/math_agent_linter_fork_ddalvhv_/fork/main.typ: error: unknown variable: widehat\n"
    "    \u250c\u2500 ../../../../private/var/folders/n3/T/math_agent_linter_fork_ddalvhv_/fork/{rel}:{ln}:{col}\n"
    "    \u2502\n"
    "{ln} \u2502  widehat(tau_(y)u)(xi)=e^(i y dot xi)hat(u)(xi),\n"
    "    \u2502  ^^^^^^^\n"
    "    \u2502\n"
    "    = hint: if you meant to display multiple letters as is, try adding spaces between each letter: `w i d e h a t`\n"
)


def _write_compile_error_linter(path: Path, mode: str) -> Path:
    """Mock `math-agent-linter` whose `document-check` fails in a configurable way (`mode`)."""
    return _write_executable(
        path,
        textwrap.dedent(
            f"""\
            #!/usr/bin/env python3
            import json
            import sys

            MODE = {mode!r}
            STDERR_TEMPLATE = {E2E_WIDEHAT_STDERR_TEMPLATE!r}
            if MODE == "compile":
                msg = STDERR_TEMPLATE.format(rel="chapter 4/4.1.typ", ln=175, col=1)
                sys.stderr.write(msg)
                print(json.dumps({{"error": msg, "mode": "document-check", "passed": False, "exit_code": 2}}))
                sys.exit(2)
            if MODE == "quota":
                sys.stderr.write("google.genai.errors.ClientError: 429 RESOURCE_EXHAUSTED quota exceeded\\n")
                sys.exit(2)
            sys.stderr.write("math-agent-linter: error: unrecognized arguments: --bogus-flag\\n")
            sys.exit(2)
            """
        ),
    )


class Stage4TypstCompileErrorRepairTests(unittest.TestCase):
    def setUp(self) -> None:
        self.case_dir = make_case_dir("compile-err")
        self.state_dir = self.case_dir / "state"
        self.bin_dir = self.case_dir / "bin"
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        self.repo_dir = self.case_dir / "repo"
        self.repo_dir.mkdir(parents=True, exist_ok=True)
        (self.repo_dir / "main.typ").write_text("// Stub root\n", encoding="utf-8")

    def tearDown(self) -> None:
        cleanup_tree_with_unlink(self.case_dir)

    def _invoke_cli(self, argv: list[str], *, extra_env: dict[str, str] | None = None) -> tuple[int, str, str]:
        env = {
            **os.environ,
            "MATH_RUNNER_STATE_DIR": str(self.state_dir),
            "MATH_RUNNER_DB": str(self.state_dir / "math_runner.sqlite3"),
            "MATH_RUNNER_DEFAULT_READINESS": str(self.case_dir / "default_readiness.json"),
        }
        if extra_env:
            env.update(extra_env)
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False), mock.patch("sys.stdout", out_buf), mock.patch(
            "sys.stderr", err_buf
        ):
            code = cli_main(argv)
        return code, out_buf.getvalue(), err_buf.getvalue()

    def test_stage4_compile_error_becomes_repairable_defect_and_env_errors_still_raise(self) -> None:
        from dataclasses import replace as dc_replace

        from math_runner import gate
        from math_runner.config import MathRunnerConfig
        from math_runner.typst_scope import extract_structure

        target = self.repo_dir / "chapter 4" / "4.1.typ"
        target.parent.mkdir(parents=True, exist_ok=True)
        body = ["== Fourier analysis", "", "=== Schwartz functions", ""]
        body += [f"Filler prose line {i} in S01." for i in range(5, 101)]
        body += ["=== Translations and the Fourier transform", ""]
        body += [f"Filler prose line {i} in S02." for i in range(103, 174)]
        body += ["$", "widehat(tau_(y)u)(xi)=e^(i y dot xi)hat(u)(xi),", "$"]
        body += [f"Tail prose line {i} in S02." for i in range(177, 186)]
        text = "\n".join(body) + "\n"
        target.write_text(text, encoding="utf-8")
        self.assertIn("widehat", text.splitlines()[174])
        subs, _ = extract_structure(text)

        base_cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        cfg = dc_replace(
            base_cfg,
            math_agent_linter_bin=str(_write_compile_error_linter(self.bin_dir / "compile-linter", "compile")),
        )
        summary, defects, pdfs, api_called = gate.run_stage4_document_check(
            cfg,
            target,
            repo_root=self.repo_dir,
            output_pdf=self.case_dir / "pdfs" / "light.pdf",
            all_subsections=subs,
        )
        self.assertFalse(summary["passed"])
        self.assertEqual(summary["status"], "failed")
        self.assertTrue(summary["compile_error"])
        self.assertEqual(summary["defect_count"], len(defects))
        self.assertFalse(api_called)
        self.assertEqual(pdfs, {"light": None, "dark": None})
        self.assertEqual(len(defects), 1)
        d = defects[0]
        self.assertEqual(d["engine"], "typst-compile")
        self.assertEqual(d["template_id"], "typst.compile_error")
        self.assertEqual(d["severity"], "critical")
        self.assertEqual((d["line_start"], d["line_end"]), (175, 175))
        self.assertEqual(d["subsection_id"], "S02")
        self.assertIn("unknown variable: widehat", d["prescription"])
        self.assertIn("`hat(...)`", d["prescription"])
        self.assertIn("hint:", d["prescription"])

        # Compile errors route to patch_local -> SCOPED_FIX_LOOP, through the pre-semantic budget
        self.assertEqual(reducer.classify_repair_tier(defects, document_result=summary), "patch_local")
        dec = reducer.reduce_gate_outcome(
            passed=False,
            gate_phase="document",
            failed_stage="typst-compile",
            semantic_skipped=True,
            defects=defects,
            subsection_id="DOC",
            document_stage=True,
            max_retries=3,
            document_result={**summary, "quantitative_signals": {"tail_collapse_warning": True}},
        )
        self.assertEqual(dec.next_state, "SCOPED_FIX_LOOP")
        self.assertEqual(dec.repair_tier, "patch_local")
        self.assertTrue(dec.increment_stage1_retry)
        self.assertFalse(dec.increment_semantic_retry)

        # The patch_local ACI window covers line 175 and keeps the display math `$ ... $` balanced
        spans = reducer.compute_allowed_aci_spans(
            text,
            repair_tier="patch_local",
            subsection_id="DOC",
            scope_lines=(86, 185),
            repair_targets=[{**d, "template_ids": [d["template_id"]]}],
        )
        self.assertTrue(any(lo <= 174 and 176 <= hi for lo, hi in spans), spans)

        # Quota and true environment/CLI errors still raise
        with self.assertRaises(gate.GateQuotaError):
            gate.run_stage4_document_check(
                dc_replace(base_cfg, math_agent_linter_bin=str(_write_compile_error_linter(self.bin_dir / "q", "quota"))),
                target,
                repo_root=self.repo_dir,
            )
        with self.assertRaises(gate.GateInputError):
            gate.run_stage4_document_check(
                dc_replace(base_cfg, math_agent_linter_bin=str(_write_compile_error_linter(self.bin_dir / "f", "flag"))),
                target,
                repo_root=self.repo_dir,
            )
        with self.assertRaises(gate.GateInputError):
            gate.run_stage4_document_check(
                dc_replace(base_cfg, math_agent_linter_bin=str(self.bin_dir / "missing-linter")),
                target,
                repo_root=self.repo_dir,
            )

    def test_stage4_document_check_uses_generous_timeout_at_least_900s(self) -> None:
        from dataclasses import replace as dc_replace

        from math_runner import gate
        from math_runner.config import MathRunnerConfig

        target = self.repo_dir / "doc.typ"
        target.write_text("== Title\n\n=== Sub\n\nBody.\n", encoding="utf-8")
        base_cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        seen_timeouts: list[int] = []

        def fake_run_json(argv: list[str], *, cwd=None, timeout_sec: int = 360):
            seen_timeouts.append(timeout_sec)
            return (
                0,
                {
                    "mode": "document-check",
                    "passed": True,
                    "overall_score": 0.95,
                    "tier1_math_gate_passed": True,
                    "defects": [],
                    "raw_answers": {"Q1": {}},
                },
                "{}",
                "",
            )

        with mock.patch.object(gate, "_run_json_command", side_effect=fake_run_json):
            gate.run_stage4_document_check(base_cfg, target, repo_root=self.repo_dir)
            gate.run_stage4_document_check(
                dc_replace(base_cfg, default_gate_timeout_sec=1200),
                target,
                repo_root=self.repo_dir,
            )

        self.assertEqual(len(seen_timeouts), 2)
        self.assertGreaterEqual(seen_timeouts[0], 900)
        self.assertEqual(seen_timeouts[1], 1200)

    def test_e2e_stage4_widehat_compile_error_repaired_by_scoped_fix_to_done(self) -> None:
        target = self.repo_dir / "sec.typ"
        target.write_text(
            "== Fourier analysis\n\n"
            "=== Translations and the Fourier transform\n\n"
            "#proposition(title: [Translation and modulation])[\n"
            "  For $u in cal(S)(RR^n)$ and $y in RR^n$, translation becomes modulation on the Fourier side.\n"
            "]\n"
            "#proof[\n"
            "  To compare both sides we change variables in the defining integral, which gives\n"
            "  $\n"
            "    widehat(tau_(y) u)(xi) = e^(i y dot xi) hat(u)(xi) .\n"
            "  $\n"
            "]\n",
            encoding="utf-8",
        )

        mock_linter = _write_executable(
            self.bin_dir / "widehat-linter",
            textwrap.dedent(
                f"""\
                #!/usr/bin/env python3
                import argparse
                import json
                from pathlib import Path
                import sys

                STDERR_TEMPLATE = {E2E_WIDEHAT_STDERR_TEMPLATE!r}
                p = argparse.ArgumentParser()
                sub = p.add_subparsers(dest="mode", required=True)
                for name in ("section-check", "reader-check", "document-check"):
                    sp = sub.add_parser(name)
                    sp.add_argument("file")
                    sp.add_argument("--subsection", default="S01")
                    sp.add_argument("--lines", default=None)
                    sp.add_argument("--repo-root", default=None)
                    sp.add_argument("--glossary", default=None)
                    sp.add_argument("--all-proof-paragraphs", action="store_true")
                    sp.add_argument("--replace-in-repo", default=None)
                    sp.add_argument("--output-pdf", default=None)
                    sp.add_argument("--output-dark-pdf", default=None)
                    sp.add_argument("--theme", default="both")
                    sp.add_argument("--dry-run", action="store_true")
                    sp.add_argument("--json", action="store_true")
                args = p.parse_args()
                text = Path(args.file).read_text(encoding="utf-8")
                lines = text.splitlines()

                if args.mode == "document-check":
                    bad = [i for i, ln in enumerate(lines, 1) if "widehat" in ln]
                    if bad:
                        msg = STDERR_TEMPLATE.format(rel="sec.typ", ln=bad[0], col=5)
                        sys.stderr.write(msg)
                        print(json.dumps({{"error": msg, "mode": "document-check", "passed": False, "exit_code": 2}}))
                        sys.exit(2)
                    lp = Path(args.output_pdf)
                    lp.parent.mkdir(parents=True, exist_ok=True)
                    lp.write_bytes(b"%PDF-1.4 light\\n")
                    dp = Path(args.output_dark_pdf) if args.output_dark_pdf else lp.with_name(f"{{lp.stem}}_dark.pdf")
                    dp.write_bytes(b"%PDF-1.4 dark\\n")
                    print(json.dumps({{
                        "mode": "document-check", "overall_score": 0.93, "passed": True,
                        "tier1_math_gate_passed": True, "subsection_scores": {{"S01": 0.93}},
                        "quantitative_signals": {{"tail_collapse_warning": False}},
                        "defects": [], "raw_answers": {{"Q1": {{}}}},
                    }}))
                    sys.exit(0)

                print(json.dumps({{
                    "mode": args.mode, "overall_score": 0.93, "passed": True,
                    "tier1_math_gate_passed": True, "defects": [], "raw_answers": {{"Q1": {{}}}},
                    "scoped_score": 0.93 if args.lines else None,
                    "scoped_passed": True if args.lines else None,
                    "scoped_defects": [],
                    "reader_paragraphs": [{{"block_id": "P01", "line_start": 9, "line_end": 12, "passed": True, "score": 0.93}}] if args.mode == "reader-check" else [],
                }}))
                sys.exit(0)
                """
            ),
        )

        prompts_path = self.case_dir / "compile_fix_prompts.json"
        prompts_path.write_text("[]", encoding="utf-8")
        fix_codex = _write_executable(
            self.bin_dir / "compile-fix-codex",
            textwrap.dedent(
                f"""\
                #!/usr/bin/env python3
                import json
                from pathlib import Path
                import sys

                prompt = sys.stdin.read()
                assert 'sandbox_mode="read-only"' in sys.argv, sys.argv
                log = Path({str(prompts_path)!r})
                arr = json.loads(log.read_text(encoding="utf-8"))
                arr.append(prompt)
                log.write_text(json.dumps(arr), encoding="utf-8")

                lines = Path({str(target)!r}).read_text(encoding="utf-8").splitlines()
                ln = next(i for i, l in enumerate(lines, 1) if "widehat" in l)
                payload = {{
                    "status": "completed",
                    "summary": "Replaced LaTeX-only widehat with Typst hat.",
                    "question": None,
                    "patches": [{{"line_start": ln, "line_end": ln, "replacement_text": lines[ln - 1].replace("widehat(", "hat(")}}],
                }}
                out_idx = sys.argv.index("-o") + 1
                Path(sys.argv[out_idx]).write_text(json.dumps(payload), encoding="utf-8")
                print(json.dumps({{"session_id": "compile-fix"}}))
                sys.exit(0)
                """
            ),
        )

        rc, out, err = self._invoke_cli(
            [
                "run", str(target), "--section", "--repo-root", str(self.repo_dir),
                "--cli", "codex", "--max-retries", "3", "--run-id", "mrun-compile-fix", "--authorize", "--json",
            ],
            extra_env={
                "MATH_RUNNER_MATH_LINTER_BIN": str(mock_linter),
                "MATH_RUNNER_CODEX_BIN": str(fix_codex),
            },
        )
        self.assertEqual(rc, 0, out + err)
        summary = json.loads(out)
        self.assertEqual(summary["state"], "DONE")
        self.assertEqual(summary["target_sha256"], summary["verified_gate_sha256"])
        self.assertTrue(Path(summary["output_pdfs"]["light"]).is_file())
        self.assertTrue(Path(summary["output_pdfs"]["dark"]).is_file())

        final_text = target.read_text(encoding="utf-8")
        self.assertNotIn("widehat", final_text)
        self.assertIn("hat(tau_(y) u)(xi)", final_text)

        prompts = json.loads(prompts_path.read_text(encoding="utf-8"))
        self.assertEqual(len(prompts), 1)
        self.assertIn("typst.compile_error", prompts[0])
        self.assertIn("unknown variable: widehat", prompts[0])
        self.assertIn("Surgical Editor", prompts[0])

        rc_h, out_h, _ = self._invoke_cli(["status", "--run-id", "mrun-compile-fix", "--history", "--json"])
        self.assertEqual(rc_h, 0)
        hist = json.loads(out_h)
        trans = [(t["from_state"], t["to_state"], t["reason"]) for t in hist["transitions"]]
        self.assertIn(("GATING", "SCOPED_FIX_LOOP", "document_gate_failed_typst-compile"), trans)
        self.assertNotIn("FAILED", [t[1] for t in trans])
        self.assertNotIn("ARCHITECT_REWRITE", [t[1] for t in trans])
        self.assertEqual(trans[-1][:2], ("GATING", "DONE"))
        steps = [a["step_name"] for a in hist["step_attempts"]]
        self.assertIn("scoped_fix:DOC", steps)
        self.assertGreaterEqual(steps.count("gate:document"), 2)


if __name__ == "__main__":
    unittest.main()
