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
