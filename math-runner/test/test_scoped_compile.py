"""Actual Typst checks for scoped drafts and project-relative diagnostic ownership."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from math_runner.config import MathRunnerConfig
from math_runner.gate import GateInputError, run_gate


class ScopedCompileTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name).resolve()
        self.target = self.repo / "source.typ"
        self.cfg = MathRunnerConfig.from_env()

    def gate(self):
        return run_gate(self.cfg, self.target, repo_root_arg=self.repo,
                        subsection_id="S01", check_compile=True, dry_run=True)

    def test_unknown_symbol_is_repairable_before_api_calls(self):
        self.target.write_text("== Notes\n=== Torus\n$ dif x wedge dif y $\n")
        report = self.gate()
        self.assertFalse(report["gemini_api_called"])
        self.assertFalse(report["passed"])
        self.assertEqual(report["failed_stage"], "typst-compile")
        self.assertEqual(report["repair_targets"][0]["line_start"], 3)
        self.assertEqual(report["repair_targets"][0]["template_ids"], ["typst.compile_error"])
        self.target.write_text(self.target.read_text().replace(" wedge ", " and "))
        self.assertTrue(self.gate()["compile_check"]["passed"])

    def test_other_subsection_is_not_a_repair_target(self):
        self.target.write_text("== Notes\n=== One\n$ x $\n=== Two\n$ unknownsymbol $\n")
        with self.assertRaisesRegex(GateInputError, "outside the repair scope"):
            self.gate()

    def test_book_must_compile_the_candidate_with_matching_heading(self):
        (self.repo / "main.typ").write_text('#include "original.typ"\n')
        (self.repo / "original.typ").write_text("== Notes\n=== One\n$ x $\n")
        self.target.write_text("== Notes\n=== One\n$ unknownsymbol $\n")
        # Force full-book mode to verify an unrelated matching heading cannot prove inclusion.
        with self.assertRaisesRegex(GateInputError, "did not include the target"):
            run_gate(self.cfg, self.target, repo_root_arg=self.repo, compile_mode="book",
                     subsection_id="S01", check_compile=True, dry_run=True)
        report = run_gate(self.cfg, self.target, repo_root_arg=self.repo,
                          replace_in_repo="original.typ", compile_mode="book",
                          subsection_id="S01", check_compile=True, dry_run=True)
        self.assertEqual(report["failed_stage"], "typst-compile")
        self.assertEqual(report["repair_targets"][0]["line_start"], 3)

    def test_repaired_lines_compile_before_semantic_checks(self):
        from dataclasses import replace
        from unittest.mock import patch
        from math_runner import gate, state_machine as sm

        self.target.write_text("== Notes\n=== One\n$ unknownsymbol $\n")
        cfg = replace(self.cfg, state_dir=self.repo / "state")
        for policy in ({"check_compile": True}, {"authoring_prompt": "Write the proof"}):
            run = dict(run_id="recheck", target_file=str(self.target), repo_root=str(self.repo),
                       max_retries=1, retry_count=0, context={
                           "scope": {"mode": "subsection"},
                           "pending_recheck_lines": dict(subsection_id="S01", line_start=3, line_end=3),
                           **policy})
            with (self.subTest(policy=policy),
                  patch.object(sm.store, "next_attempt_number", return_value=1),
                  patch.object(sm.store, "commit_step") as commit,
                  patch.object(gate, "_run_subsections_stage2_stage3_parallel",
                               side_effect=AssertionError("semantic check ran before compile"))):
                sm._handle_gating(None, cfg, run, lambda: 10)
                result = commit.call_args.kwargs["attempt_record"].result_json
                self.assertEqual(result["failed_stage"], "typst-compile")
                self.assertFalse(result["compile_check"]["passed"])

    def test_advisory_timeout_records_call_even_without_scored_prose(self):
        from unittest.mock import patch
        from math_runner import gate

        for attempted in (True, False):
            payload = {"reader_tool_advisory": {"error": "TimeoutError", "request_attempted": attempted,
                                               "cache_stats": {"misses": 0}}}
            with patch.object(gate, "_run_json_command", return_value=(0, payload, "", "")):
                report, defects, called = gate.run_stage3_reader_check(
                    self.cfg, self.target, subsection_id="S01", repo_root=self.repo)
                self.assertTrue(report["passed"])
                self.assertFalse(defects)
                self.assertEqual(called, attempted)
