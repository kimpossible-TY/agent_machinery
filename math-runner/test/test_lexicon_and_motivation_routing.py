"""Unit tests for `math-runner` lexicon preflight, prompt injection, and repair-tier routing."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import textwrap
from unittest import mock
import unittest

from math_runner.aci import _run_stage1_preflight_on_candidate, build_aci_repair_prompt
from math_runner.config import MathRunnerConfig
from math_runner.gate import run_gate
from math_runner.reducer import classify_repair_tier

from helpers import cleanup_tree_with_unlink, make_case_dir


def _write_executable(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class LexiconAndMotivationRoutingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.case_dir = make_case_dir("lexicon-route")
        self.bin_dir = self.case_dir / "bin"
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        self.repo_dir = self.case_dir / "repo"
        (self.repo_dir / "rules").mkdir(parents=True, exist_ok=True)
        (self.repo_dir / "chapter 1").mkdir(parents=True, exist_ok=True)
        (self.repo_dir / "main.typ").write_text('#include "chapter 1/sec.typ"\n', encoding="utf-8")
        self.lex_file = self.repo_dir / "rules" / "lexicon.yaml"
        self.lex_file.write_text(
            textwrap.dedent(
                """\
                avoid_terms:
                  - pattern: "on the Fourier side"
                    prefer: ["under the Fourier transform"]
                """
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        cleanup_tree_with_unlink(self.case_dir)

    def test_classify_repair_tier_for_lexicon_register_and_definition_rationale(self) -> None:
        self.assertEqual(
            classify_repair_tier(
                [{"engine": "math-lexicon", "template_id": "L_avoided_register_term"}]
            ),
            "patch_local",
        )
        self.assertEqual(
            classify_repair_tier(
                [{"engine": "section-check", "template_id": "P_register_shorthand"}]
            ),
            "patch_local",
        )
        self.assertEqual(
            classify_repair_tier(
                [{"engine": "section-check", "template_id": "B_definition_rationale"}]
            ),
            "expand_structure",
        )
        self.assertEqual(
            classify_repair_tier(
                [{"engine": "section-check", "template_id": "B_proof_arc_coherence"}]
            ),
            "expand_structure",
        )
        self.assertEqual(
            classify_repair_tier(
                [{"engine": "reader-check", "template_id": "P_transition_motivation"}]
            ),
            "expand_structure",
        )
        self.assertEqual(
            classify_repair_tier(
                [{"engine": "section-check", "template_id": "L_formulaic_purpose_staccato"}]
            ),
            "expand_structure",
        )

    def test_gate_and_aci_preflight_catch_lexicon_with_zero_api_calls(self) -> None:
        real_math_linter = MathRunnerConfig.from_env().math_agent_linter_bin
        called_modes: list[str] = []
        wrapper = _write_executable(
            self.bin_dir / "wrap-math-linter",
            textwrap.dedent(
                f"""\
                #!/opt/homebrew/bin/python3 -B
                import json, subprocess, sys
                from pathlib import Path
                log = Path({str(self.case_dir / "calls.log")!r})
                with log.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(sys.argv[1:]) + "\\n")
                if sys.argv[1] == "lexicon-check":
                    res = subprocess.run([{real_math_linter!r}, *sys.argv[1:]], check=False)
                    sys.exit(res.returncode)
                raise RuntimeError(f"Unexpected semantic call during lexicon fail-fast: {{sys.argv[1:]}}")
                """
            ),
        )
        cfg = MathRunnerConfig.from_env(state_dir=self.case_dir / "state")
        cfg = MathRunnerConfig(
            **{**cfg.__dict__, "math_agent_linter_bin": str(wrapper)}
        )

        target = self.repo_dir / "chapter 1" / "sec.typ"
        target.write_text(
            "== Demo\n\n=== Setup\n\n"
            "#paragraph_tab\n"
            "On the Fourier side, differentiation multiplies by a polynomial.\n",
            encoding="utf-8",
        )

        report = run_gate(cfg, target, subsection_id="S01", repo_root_arg=self.repo_dir)
        self.assertFalse(report["passed"])
        self.assertFalse(report["gemini_api_called"])
        self.assertEqual(report["failed_stage"], "math-lexicon")
        self.assertEqual(report["repair_targets"][0]["engine"], "math-lexicon")
        self.assertIn("L_avoided_register_term", report["repair_targets"][0]["template_ids"])
        logged = (self.case_dir / "calls.log").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(logged), 1)
        self.assertEqual(json.loads(logged[0])[0], "lexicon-check")

        # Verify ACI preflight also rejects a candidate patch containing an avoided lexicon phrase
        ok, pre_defects, reason = _run_stage1_preflight_on_candidate(
            cfg,
            candidate_text=target.read_text(encoding="utf-8"),
            spliced_spans=[(5, 6)],
            subsection_id="S01",
            scratch_dir=self.case_dir / "scratch",
            step_name="scoped_fix:S01",
            attempt=1,
            repo_root=self.repo_dir,
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "stage1_preflight_failed")
        self.assertTrue(any(d["template_id"] == "L_avoided_register_term" for d in pre_defects))

    def test_aci_prompt_includes_lexicon_and_no_motivation_by_assertion_rules(self) -> None:
        prompt = build_aci_repair_prompt(
            mode="expand_structure",
            target_file=self.repo_dir / "chapter 1" / "sec.typ",
            text="== Demo\n\n=== Setup\n\n#paragraph_tab\nBody.\n",
            scope_info={
                "mode": "subsection",
                "subsection_ids": ["S01"],
                "lexicon_guidance": "avoid_terms: 'on the Fourier side'",
            },
            allowed_spans=[(5, 6)],
            repair_targets=[
                {
                    "subsection_id": "S01",
                    "block_id": "P01",
                    "line_start": 5,
                    "line_end": 6,
                    "engine": "reader-check",
                    "severity": "major",
                    "template_ids": ["P_transition_motivation"],
                    "prescriptions": ["Ground the transition."],
                }
            ],
        )
        self.assertIn("Project Lexicon & Register Rules", prompt)
        self.assertIn("on the Fourier side", prompt)
        self.assertIn("No Motivation-by-Assertion & Definition Rationale", prompt)
