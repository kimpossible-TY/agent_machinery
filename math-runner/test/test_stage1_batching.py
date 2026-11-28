"""Unit and end-to-end tests for upfront whole-scope Stage 1 batching, effort tiering, and `--compile-mode`."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import stat
import textwrap
from unittest import mock
import unittest

from math_runner import gate, reducer
from math_runner.cli import main as cli_main
from math_runner.config import MathRunnerConfig
from math_runner.typst_scope import resolve_scope
from math_runner.workspace_guard import sha256_file

from helpers import cleanup_tree_with_unlink, make_case_dir


def _write_executable(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


BATCH_MULTI_SUB_SAMPLE = """\
#import "../Styles/styles.typ": *

#local-tag-scope(s => [
== Sobolev spaces and traces

#definition(title: [Introductory notation; Taylor 1.0])[
  Section-level definition in S00 with dirty citation title.
]

=== Hilbert space structure

#proposition[
  Untitled proposition in S01 triggering require-block-title.
]
#proof[
  Proof body in S01.
]

=== Difference quotients

#proposition(title: [Difference quotients; Taylor 1.1])[
  Statement in S02 with dirty citation title.
]
#proof[
  Proof body in S02.
]

=== Trace theorem

#proposition(title: [Sobolev trace theorem])[
  Statement in S03.
]
#proof[
  - Forbidden bullet list inside S03 proof.
]
])
"""


class Stage1BatchingAndEffortTieringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.case_dir = make_case_dir("s1-batch")
        self.state_dir = self.case_dir / "state"
        self.bin_dir = self.case_dir / "bin"
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        self.repo_dir = self.case_dir / "repo"
        self.repo_dir.mkdir(parents=True, exist_ok=True)
        (self.repo_dir / "main.typ").write_text("// Stub book root\n", encoding="utf-8")

    def tearDown(self) -> None:
        cleanup_tree_with_unlink(self.case_dir)

    def _make_config(self, **overrides) -> MathRunnerConfig:
        base = MathRunnerConfig.from_env(
            state_dir=self.state_dir,
            db_path=self.state_dir / "math_runner.sqlite3",
        )
        data = {f: getattr(base, f) for f in base.__dataclass_fields__}
        data.update(overrides)
        return MathRunnerConfig(**data)

    def _invoke_cli(
        self,
        argv: list[str],
        *,
        extra_env: dict[str, str] | None = None,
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
            code = cli_main(argv)
        return code, out_buf.getvalue(), err_buf.getvalue()

    def test_run_scope_stage1_preflight_maps_all_subsections_and_respects_document_stage(self) -> None:
        target = self.repo_dir / "4.1.typ"
        target.write_text(BATCH_MULTI_SUB_SAMPLE, encoding="utf-8")
        cfg = self._make_config()
        reports_dir = self.case_dir / "reports"

        # 1) --section (document_stage=True) scans whole file and maps S00, S01, S02, S03 in 1 call
        sec_scope = resolve_scope(target, section_flag=True)
        passed, defects, targets, summary = gate.run_scope_stage1_preflight(
            cfg, target, scope=sec_scope, reports_dir=reports_dir
        )
        self.assertFalse(passed)
        self.assertIsNone(summary["scan_lines"])
        self.assertTrue((reports_dir / "typst-lint-stage1-batch.json").is_file())
        self.assertEqual(set(summary["affected_subsections"]), {"S00", "S01", "S02", "S03"})
        self.assertEqual({rt["subsection_id"] for rt in targets}, {"S00", "S01", "S02", "S03"})
        self.assertEqual(len(defects), summary["defect_count"])

        # 2) --lines spanning S02..S03 without --document scans ONLY scope.lines (excludes S00 & S01)
        lines = BATCH_MULTI_SUB_SAMPLE.splitlines()
        s02_start = next(i for i, ln in enumerate(lines, 1) if ln.startswith("=== Difference quotients"))
        lines_scope = resolve_scope(target, lines_arg=f"{s02_start}:{len(lines)}", document_flag=False)
        passed_ln, _, targets_ln, summary_ln = gate.run_scope_stage1_preflight(cfg, target, scope=lines_scope)
        self.assertFalse(passed_ln)
        self.assertEqual(summary_ln["scan_lines"], [s02_start, len(lines)])
        self.assertEqual({rt["subsection_id"] for rt in targets_ln}, {"S02", "S03"})

        # 3) Clean file passes cleanly
        cleaned = (
            BATCH_MULTI_SUB_SAMPLE
            .replace("Introductory notation; Taylor 1.0", "Introductory notation")
            .replace("#proposition[", "#proposition(title: [Hilbert space structure])[")
            .replace("Difference quotients; Taylor 1.1", "Difference quotients")
            .replace("  - Forbidden bullet list inside S03 proof.", "  Continuous proof prose in S03.")
        )
        target.write_text(cleaned, encoding="utf-8")
        ok_clean, defs_clean, targs_clean, sum_clean = gate.run_scope_stage1_preflight(cfg, target, scope=sec_scope)
        self.assertTrue(ok_clean)
        self.assertEqual(defs_clean, [])
        self.assertEqual(targs_clean, [])
        self.assertTrue(sum_clean["passed"])

    def test_reducer_stage1_batch_spans_transitions_and_recheck_exclusion(self) -> None:
        lines = BATCH_MULTI_SUB_SAMPLE.splitlines()
        l_s00 = next(i for i, ln in enumerate(lines, 1) if "Taylor 1.0" in ln)
        l_s01 = next(i for i, ln in enumerate(lines, 1) if ln.strip() == "#proposition[")
        l_s02 = next(i for i, ln in enumerate(lines, 1) if "Taylor 1.1" in ln)
        l_s03 = next(i for i, ln in enumerate(lines, 1) if "Forbidden bullet" in ln)

        rtargets = [
            {"subsection_id": "S00", "block_id": f"L{l_s00:04d}", "line_start": l_s00, "line_end": l_s00, "engine": "typst-lint", "template_ids": ["authoring.clean-block-title"]},
            {"subsection_id": "S01", "block_id": f"L{l_s01:04d}", "line_start": l_s01, "line_end": l_s01, "engine": "typst-lint", "template_ids": ["authoring.require-block-title"]},
            {"subsection_id": "S02", "block_id": f"L{l_s02:04d}", "line_start": l_s02, "line_end": l_s02, "engine": "typst-lint", "template_ids": ["authoring.clean-block-title"]},
            {"subsection_id": "S03", "block_id": f"L{l_s03:04d}", "line_start": l_s03, "line_end": l_s03, "engine": "typst-lint", "template_ids": ["authoring.no-list-in-proof"]},
        ]

        # Even with narrow scope_lines starting at S02, STAGE1_BATCH does NOT clamp out-of-scope S00/S01 targets!
        spans = reducer.compute_allowed_aci_spans(
            BATCH_MULTI_SUB_SAMPLE,
            repair_tier="patch_local",
            subsection_id="STAGE1_BATCH",
            scope_lines=(l_s02, len(lines)),
            repair_targets=rtargets,
        )
        for target_ln in (l_s00, l_s01, l_s02, l_s03):
            self.assertTrue(
                any(lo <= target_ln <= hi for lo, hi in spans),
                f"Expected target line {target_ln} inside STAGE1_BATCH spans {spans}",
            )

        # reduce_gate_outcome for stage1_batch -> SCOPED_FIX_LOOP without touching semantic budget
        d_fail = reducer.reduce_gate_outcome(
            passed=False,
            gate_phase="stage1_batch",
            failed_stage="typst-lint",
            semantic_skipped=True,
            defects=rtargets,
            subsection_id="STAGE1_BATCH",
            scope_mode="section",
            document_stage=True,
            stage1_retries_used=0,
            semantic_retries_used=0,
            semantic_already_ran=False,
            max_retries=2,
        )
        self.assertEqual(d_fail.next_state, "SCOPED_FIX_LOOP")
        self.assertEqual(d_fail.repair_tier, "patch_local")
        self.assertEqual(d_fail.target_subsection, "STAGE1_BATCH")
        self.assertTrue(d_fail.increment_stage1_retry)
        self.assertFalse(d_fail.increment_semantic_retry)
        self.assertFalse(d_fail.mark_semantic_ran)

        # Exhausted stage1_batch retries -> BLOCKED
        d_blk = reducer.reduce_gate_outcome(
            passed=False,
            gate_phase="stage1_batch",
            failed_stage="typst-lint",
            semantic_skipped=True,
            defects=rtargets,
            subsection_id="STAGE1_BATCH",
            stage1_retries_used=2,
            max_retries=2,
        )
        self.assertEqual(d_blk.next_state, "BLOCKED")
        self.assertEqual(d_blk.reason, "stage1_batch_max_retries_exhausted")
        self.assertEqual(d_blk.target_subsection, "STAGE1_BATCH")

        # reduce_repair_outcome for STAGE1_BATCH NEVER schedules narrow pending_recheck_lines
        r_done = reducer.reduce_repair_outcome(
            current_state="SCOPED_FIX_LOOP",
            cli_status="ok",
            applied=True,
            preflight_stage1_passed=True,
            scope_mode="section",
            step_subsection="STAGE1_BATCH",
            prev_semantic_skipped=False,
            repair_targets=rtargets,
            new_total_lines=len(lines),
            line_delta=0,
        )
        self.assertEqual(r_done.next_state, "GATING")
        self.assertIsNone(r_done.pending_recheck_lines)
        self.assertTrue(r_done.reset_recheck_window)

    def _build_pass_linter(self, *, calls_log: Path | None = None) -> Path:
        log_path_lit = repr(str(calls_log)) if calls_log is not None else "None"
        return _write_executable(
            self.bin_dir / "pass-linter",
            textwrap.dedent(
                f"""\
                #!/opt/homebrew/bin/python3 -B
                import argparse
                import json
                from pathlib import Path
                import sys

                LOG_PATH = {log_path_lit}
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
                    sp.add_argument("--compile-mode", default=None)
                    sp.add_argument("--dry-run", action="store_true")
                    sp.add_argument("--json", action="store_true")
                args = p.parse_args()
                if LOG_PATH is not None:
                    with Path(LOG_PATH).open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({{"mode": args.mode, "subsection": args.subsection, "compile_mode": args.compile_mode}}) + "\\n")
                if args.mode == "document-check" and args.output_pdf:
                    lp = Path(args.output_pdf)
                    lp.parent.mkdir(parents=True, exist_ok=True)
                    lp.write_bytes(b"%PDF-1.4 light\\n")
                    dp = Path(args.output_dark_pdf) if args.output_dark_pdf else lp.with_name(f"{{lp.stem}}_dark.pdf")
                    dp.write_bytes(b"%PDF-1.4 dark\\n")

                print(json.dumps({{
                    "mode": args.mode,
                    "overall_score": 0.94,
                    "passed": True,
                    "tier1_math_gate_passed": True,
                    "subsection_scores": {{"S01": 0.94, "S02": 0.94, "S03": 0.94}},
                    "defects": [],
                    "raw_answers": {{"Q1": {{}}}},
                    "scoped_score": 0.94 if args.lines else None,
                    "scoped_passed": True if args.lines else None,
                    "scoped_defects": [],
                    "reader_paragraphs": [{{"block_id": "P01", "line_start": 1, "line_end": 40, "passed": True, "score": 0.94}}] if args.mode == "reader-check" else [],
                }}))
                sys.exit(0)
                """
            ),
        )

    def test_e2e_single_stage1_batch_repairs_s00_s01_s02_s03_at_low_effort(self) -> None:
        target = self.repo_dir / "4.1.typ"
        target.write_text(BATCH_MULTI_SUB_SAMPLE, encoding="utf-8")
        mock_linter = self._build_pass_linter()
        codex_log = self.case_dir / "codex_calls.json"
        codex_log.write_text("[]", encoding="utf-8")

        batch_codex = _write_executable(
            self.bin_dir / "batch-codex",
            textwrap.dedent(
                f"""\
                #!/opt/homebrew/bin/python3 -B
                import json
                from pathlib import Path
                import sys

                prompt = sys.stdin.read()
                argv = list(sys.argv[1:])
                log_p = Path({str(codex_log)!r})
                arr = json.loads(log_p.read_text(encoding="utf-8"))
                arr.append({{"argv": argv, "prompt_has_all": all(k in prompt for k in ("Taylor 1.0", "require-block-title", "Taylor 1.1", "no-list-in-proof"))}})
                log_p.write_text(json.dumps(arr), encoding="utf-8")

                lines = Path({str(target)!r}).read_text(encoding="utf-8").splitlines()
                l_s00 = next(i for i, ln in enumerate(lines, 1) if "Taylor 1.0" in ln)
                l_s01 = next(i for i, ln in enumerate(lines, 1) if ln.strip() == "#proposition[")
                l_s02 = next(i for i, ln in enumerate(lines, 1) if "Taylor 1.1" in ln)
                l_s03 = next(i for i, ln in enumerate(lines, 1) if "Forbidden bullet" in ln)

                payload = {{
                    "status": "completed",
                    "summary": "Fixed all 4 Stage 1 defects across S00, S01, S02, S03 in one shot.",
                    "question": None,
                    "patches": [
                        {{"line_start": l_s00, "line_end": l_s00, "replacement_text": "#definition(title: [Introductory notation])["}},
                        {{"line_start": l_s01, "line_end": l_s01, "replacement_text": "#proposition(title: [Hilbert space structure])["}},
                        {{"line_start": l_s02, "line_end": l_s02, "replacement_text": "#proposition(title: [Difference quotients])["}},
                        {{"line_start": l_s03, "line_end": l_s03, "replacement_text": "  Continuous prose proof in S03."}},
                    ],
                }}
                out_idx = sys.argv.index("-o") + 1
                Path(sys.argv[out_idx]).write_text(json.dumps(payload), encoding="utf-8")
                print(json.dumps({{"thread_id": "th-batch-1"}}))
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
                "2",
                "--run-id",
                "mrun-s1-batch-01",
                "--authorize",
                "--json",
            ],
            extra_env={
                "MATH_RUNNER_MATH_LINTER_BIN": str(mock_linter),
                "MATH_RUNNER_CODEX_BIN": str(batch_codex),
            },
        )
        self.assertEqual(rc, 0, out + err)
        summary = json.loads(out)
        self.assertEqual(summary["state"], "DONE")
        self.assertEqual(summary["target_sha256"], summary["verified_gate_sha256"])
        self.assertEqual(summary["completed_subsections"], ["S01", "S02", "S03"])

        # Only ONE codex call ran for all 4 subsections!
        calls = json.loads(codex_log.read_text(encoding="utf-8"))
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0]["prompt_has_all"])
        self.assertIn('model_reasoning_effort="low"', calls[0]["argv"])

        # Verify SQLite history records gate:stage1_batch -> scoped_fix:STAGE1_BATCH with effective_effort="low"
        rc_h, out_h, _ = self._invoke_cli(["status", "--run-id", "mrun-s1-batch-01", "--history", "--json"])
        self.assertEqual(rc_h, 0)
        hist = json.loads(out_h)
        step_names = [a["step_name"] for a in hist["step_attempts"]]
        self.assertEqual(step_names.count("gate:stage1_batch"), 1)
        self.assertEqual(step_names.count("scoped_fix:STAGE1_BATCH"), 1)
        self.assertNotIn("scoped_fix:S01", step_names)
        self.assertNotIn("scoped_fix:S02", step_names)
        self.assertNotIn("scoped_fix:S03", step_names)
        self.assertNotIn("scoped_fix:DOC", step_names)

        batch_fix_att = next(a for a in hist["step_attempts"] if a["step_name"] == "scoped_fix:STAGE1_BATCH")
        self.assertEqual(batch_fix_att["result"]["effective_effort"], "low")
        self.assertEqual(batch_fix_att["result"]["aci"]["effective_effort"], "low")

    def test_e2e_stage1_batch_preserves_semantic_retry_budget_and_exhaustion_blocks(self) -> None:
        # Part 1: 1 stage1_batch retry + 2 semantic retries on S01 with --max-retries 2 MUST still reach DONE!
        target = self.repo_dir / "budget.typ"
        target.write_text(
            "== Section\n\n"
            "#definition(title: [Intro; Taylor 1.0])[\n  S00 body.\n]\n\n"
            "=== First\n\n"
            "#proposition(title: [First claim])[\n  Claim 1.\n]\n"
            "#proof[\n  SEM_BUG_A and SEM_BUG_B.\n]\n\n"
            "=== Second\n\n"
            "#proposition(title: [Second; Taylor 1.2])[\n  Claim 2.\n]\n"
            "#proof[\n  Clean proof 2.\n]\n",
            encoding="utf-8",
        )

        sem_linter = _write_executable(
            self.bin_dir / "budget-linter",
            textwrap.dedent(
                """\
                #!/opt/homebrew/bin/python3 -B
                import argparse, json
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
                lines = Path(args.file).read_text(encoding="utf-8").splitlines()
                if args.mode == "document-check" and args.output_pdf:
                    lp = Path(args.output_pdf)
                    lp.parent.mkdir(parents=True, exist_ok=True)
                    lp.write_bytes(b"%PDF-1.4 light\\n")
                    lp.with_name(f"{lp.stem}_dark.pdf").write_bytes(b"%PDF-1.4 dark\\n")
                defects = []
                if args.mode == "reader-check" and args.subsection == "S01":
                    for i, ln in enumerate(lines, 1):
                        if "SEM_BUG_A" in ln:
                            defects.append({
                                "block_id": "P01", "line_start": i, "line_end": i,
                                "template_id": "P_missing_state_gap", "severity": "major",
                                "defect_probability": 0.90, "confidence": 0.95,
                                "prescription": "Fix SEM_BUG_A.",
                            })
                        elif "SEM_BUG_B" in ln:
                            defects.append({
                                "block_id": "P01", "line_start": i, "line_end": i,
                                "template_id": "P_repeated_tool_no_contrast", "severity": "major",
                                "defect_probability": 0.85, "confidence": 0.95,
                                "prescription": "Fix SEM_BUG_B.",
                            })
                passed = len(defects) == 0
                print(json.dumps({
                    "mode": args.mode, "overall_score": 0.94 if passed else 0.60, "passed": passed,
                    "tier1_math_gate_passed": True, "subsection_scores": {"S01": 0.94, "S02": 0.94},
                    "defects": defects, "raw_answers": {"Q1": {}},
                    "scoped_score": (0.94 if passed else 0.60) if args.lines else None,
                    "scoped_passed": passed if args.lines else None,
                    "scoped_defects": defects if args.lines else [],
                    "reader_paragraphs": [{"block_id": "P01", "line_start": 10, "line_end": 13, "passed": passed, "score": 0.94 if passed else 0.60}] if args.mode == "reader-check" else [],
                }))
                sys.exit(0 if passed else 1)
                """
            ),
        )

        budget_codex = _write_executable(
            self.bin_dir / "budget-codex",
            textwrap.dedent(
                f"""\
                #!/opt/homebrew/bin/python3 -B
                import json
                from pathlib import Path
                import sys

                prompt = sys.stdin.read()
                lines = Path({str(target)!r}).read_text(encoding="utf-8").splitlines()
                patches = []
                if "Taylor 1.0" in prompt or "Taylor 1.2" in prompt:
                    for i, ln in enumerate(lines, 1):
                        if "Taylor 1.0" in ln:
                            patches.append({{"line_start": i, "line_end": i, "replacement_text": "#definition(title: [Intro])["}})
                        if "Taylor 1.2" in ln:
                            patches.append({{"line_start": i, "line_end": i, "replacement_text": "#proposition(title: [Second])["}})
                elif "SEM_BUG_A" in prompt:
                    i = next(idx for idx, ln in enumerate(lines, 1) if "SEM_BUG_A" in ln)
                    patches.append({{"line_start": i, "line_end": i, "replacement_text": lines[i - 1].replace("SEM_BUG_A", "FIXED_A")}})
                else:
                    i = next(idx for idx, ln in enumerate(lines, 1) if "SEM_BUG_B" in ln)
                    patches.append({{"line_start": i, "line_end": i, "replacement_text": lines[i - 1].replace("SEM_BUG_B", "FIXED_B")}})

                out_idx = sys.argv.index("-o") + 1
                Path(sys.argv[out_idx]).write_text(json.dumps({{
                    "status": "completed", "summary": "Applied patch.", "question": None, "patches": patches,
                }}), encoding="utf-8")
                print(json.dumps({{"thread_id": "th-budget"}}))
                sys.exit(0)
                """
            ),
        )

        rc, out, err = self._invoke_cli(
            [
                "run", str(target), "--section", "--repo-root", str(self.repo_dir),
                "--cli", "codex", "--max-retries", "2", "--run-id", "mrun-budget-ok", "--authorize", "--json",
            ],
            extra_env={
                "MATH_RUNNER_MATH_LINTER_BIN": str(sem_linter),
                "MATH_RUNNER_CODEX_BIN": str(budget_codex),
            },
        )
        self.assertEqual(rc, 0, out + err)
        sum_ok = json.loads(out)
        self.assertEqual(sum_ok["state"], "DONE")
        self.assertEqual(sum_ok["retry_count"], 3)  # 1 stage1_batch + 2 semantic S01 retries (all within max_retries=2 each!)

        # Part 2: Exhausting stage1_batch retries transitions to BLOCKED with 0 Gemini calls
        stuck = self.repo_dir / "stuck_batch.typ"
        stuck.write_text(BATCH_MULTI_SUB_SAMPLE, encoding="utf-8")
        poison_marker = self.case_dir / "poison_hit.txt"
        poison_linter = _write_executable(
            self.bin_dir / "poison-linter",
            f"#!/opt/homebrew/bin/python3 -B\nfrom pathlib import Path\nimport sys\nPath({str(poison_marker)!r}).write_text('HIT')\nsys.exit(99)\n",
        )
        noop_codex = _write_executable(
            self.bin_dir / "noop-batch-codex",
            textwrap.dedent(
                """\
                #!/opt/homebrew/bin/python3 -B
                import json
                from pathlib import Path
                import sys
                _ = sys.stdin.read()
                out_idx = sys.argv.index("-o") + 1
                Path(sys.argv[out_idx]).write_text(json.dumps({
                    "status": "completed", "changed_files": [], "summary": "No-op.",
                    "remaining_issues": [], "question": None,
                }), encoding="utf-8")
                print(json.dumps({"thread_id": "th-noop"}))
                sys.exit(0)
                """
            ),
        )
        rc_blk, out_blk, _ = self._invoke_cli(
            [
                "run", str(stuck), "--section", "--repo-root", str(self.repo_dir),
                "--cli", "codex", "--max-retries", "2", "--run-id", "mrun-batch-blk", "--authorize", "--json",
            ],
            extra_env={
                "MATH_RUNNER_MATH_LINTER_BIN": str(poison_linter),
                "MATH_RUNNER_CODEX_BIN": str(noop_codex),
            },
        )
        self.assertEqual(rc_blk, 1)
        sum_blk = json.loads(out_blk)
        self.assertEqual(sum_blk["state"], "BLOCKED")
        self.assertEqual(sum_blk["retry_count"], 2)
        self.assertFalse(poison_marker.exists(), "Gemini linter must NOT run when stage1_batch exhausts retries")

        rc_bh, out_bh, _ = self._invoke_cli(["status", "--run-id", "mrun-batch-blk", "--history", "--json"])
        self.assertEqual(rc_bh, 0)
        b_hist = json.loads(out_bh)
        self.assertEqual(b_hist["transitions"][-1]["reason"], "stage1_batch_max_retries_exhausted")

    def test_e2e_effort_tiering_low_medium_high_and_explicit_effort_override(self) -> None:
        sample = (
            "== Section\n\n"
            "=== First subsection\n\n"
            "#proposition(title: [First; Taylor 1.1])[\n"
            "  Claim 1.\n"
            "]\n"
            "#proof[\n"
            "  COMPRESSED_STRUCTURAL_PROOF\n"
            "]\n\n"
            "=== Second subsection\n\n"
            "#proposition(title: [Second; Taylor 1.2])[\n"
            "  Claim 2.\n"
            "]\n"
            "#proof[\n"
            "  LOCAL_SEMANTIC_DEFECT\n"
            "]\n"
        )

        tier_linter = _write_executable(
            self.bin_dir / "tier-linter",
            textwrap.dedent(
                """\
                #!/opt/homebrew/bin/python3 -B
                import argparse, json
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
                lines = Path(args.file).read_text(encoding="utf-8").splitlines()
                if args.mode == "document-check" and args.output_pdf:
                    lp = Path(args.output_pdf)
                    lp.parent.mkdir(parents=True, exist_ok=True)
                    lp.write_bytes(b"%PDF-1.4 light\\n")
                    lp.with_name(f"{lp.stem}_dark.pdf").write_bytes(b"%PDF-1.4 dark\\n")

                defects = []
                if args.mode == "section-check" and args.subsection == "S01":
                    for i, ln in enumerate(lines, 1):
                        if "COMPRESSED_STRUCTURAL_PROOF" in ln:
                            defects.append({
                                "block_id": "S01", "line_start": i, "line_end": i,
                                "template_id": "S_exposition_density", "severity": "major",
                                "defect_probability": 0.92, "confidence": 0.95,
                                "prescription": "Structurally expand compressed S01 proof.",
                            })
                if args.mode == "reader-check" and args.subsection == "S02":
                    for i, ln in enumerate(lines, 1):
                        if "LOCAL_SEMANTIC_DEFECT" in ln:
                            defects.append({
                                "block_id": "P02", "line_start": i, "line_end": i,
                                "template_id": "P_missing_state_gap", "severity": "major",
                                "defect_probability": 0.85, "confidence": 0.92,
                                "prescription": "Add state-gap roadmap in S02.",
                            })
                passed = len(defects) == 0
                print(json.dumps({
                    "mode": args.mode, "overall_score": 0.94 if passed else 0.50, "passed": passed,
                    "tier1_math_gate_passed": True, "subsection_scores": {"S01": 0.94, "S02": 0.94},
                    "defects": defects, "raw_answers": {"Q1": {}},
                    "scoped_score": (0.94 if passed else 0.50) if args.lines else None,
                    "scoped_passed": passed if args.lines else None,
                    "scoped_defects": defects if args.lines else [],
                    "reader_paragraphs": [{"block_id": "P02", "line_start": 1, "line_end": len(lines), "passed": passed, "score": 0.94 if passed else 0.50}] if args.mode == "reader-check" else [],
                }))
                sys.exit(0 if passed else 1)
                """
            ),
        )

        def _run_scenario(run_id: str, extra_args: list[str]) -> tuple[list[str], dict[str, str]]:
            target = self.repo_dir / f"{run_id}.typ"
            target.write_text(sample, encoding="utf-8")
            efforts_log = self.case_dir / f"{run_id}_efforts.json"
            efforts_log.write_text("[]", encoding="utf-8")

            tier_codex = _write_executable(
                self.bin_dir / f"{run_id}-codex",
                textwrap.dedent(
                    f"""\
                    #!/opt/homebrew/bin/python3 -B
                    import json
                    from pathlib import Path
                    import sys

                    prompt = sys.stdin.read()
                    argv = list(sys.argv[1:])
                    eff = next((a.split("=", 1)[1].strip('"') for a in argv if a.startswith("model_reasoning_effort=")), None)
                    ep = Path({str(efforts_log)!r})
                    arr = json.loads(ep.read_text(encoding="utf-8"))
                    arr.append(eff)
                    ep.write_text(json.dumps(arr), encoding="utf-8")

                    lines = Path({str(target)!r}).read_text(encoding="utf-8").splitlines()
                    patches = []
                    if "Taylor 1.1" in prompt or "Taylor 1.2" in prompt:
                        for i, ln in enumerate(lines, 1):
                            if "Taylor 1.1" in ln:
                                patches.append({{"line_start": i, "line_end": i, "replacement_text": "#proposition(title: [First])["}})
                            if "Taylor 1.2" in ln:
                                patches.append({{"line_start": i, "line_end": i, "replacement_text": "#proposition(title: [Second])["}})
                    elif "COMPRESSED_STRUCTURAL_PROOF" in prompt:
                        i = next(idx for idx, ln in enumerate(lines, 1) if "COMPRESSED_STRUCTURAL_PROOF" in ln)
                        patches.append({{"line_start": i, "line_end": i, "replacement_text": "  Expanded structural exposition for S01."}})
                    else:
                        i = next(idx for idx, ln in enumerate(lines, 1) if "LOCAL_SEMANTIC_DEFECT" in ln)
                        patches.append({{"line_start": i, "line_end": i, "replacement_text": "  Motivated local roadmap for S02."}})

                    out_idx = sys.argv.index("-o") + 1
                    Path(sys.argv[out_idx]).write_text(json.dumps({{
                        "status": "completed", "summary": "Fixed.", "question": None, "patches": patches,
                    }}), encoding="utf-8")
                    print(json.dumps({{"thread_id": "th-tier"}}))
                    sys.exit(0)
                    """
                ),
            )

            rc, out, err = self._invoke_cli(
                [
                    "run", str(target), "--section", "--repo-root", str(self.repo_dir),
                    "--cli", "codex", "--max-retries", "2", "--run-id", run_id, "--authorize", "--json",
                    *extra_args,
                ],
                extra_env={
                    "MATH_RUNNER_MATH_LINTER_BIN": str(tier_linter),
                    "MATH_RUNNER_CODEX_BIN": str(tier_codex),
                },
            )
            self.assertEqual(rc, 0, out + err)
            self.assertEqual(json.loads(out)["state"], "DONE")
            rc_h, out_h, _ = self._invoke_cli(["status", "--run-id", run_id, "--history", "--json"])
            self.assertEqual(rc_h, 0)
            hist = json.loads(out_h)
            step_efforts = {
                a["step_name"]: a["result"]["effective_effort"]
                for a in hist["step_attempts"]
                if a["step_name"].startswith(("scoped_fix:", "architect_rewrite:"))
            }
            return json.loads(efforts_log.read_text(encoding="utf-8")), step_efforts

        # 1) Default automatic tiering: STAGE1_BATCH -> low, ARCHITECT_REWRITE -> high, SCOPED_FIX_LOOP semantic -> medium
        cli_efforts_auto, db_efforts_auto = _run_scenario("mrun-effort-auto", [])
        self.assertEqual(cli_efforts_auto, ["low", "high", "medium"])
        self.assertEqual(
            db_efforts_auto,
            {
                "scoped_fix:STAGE1_BATCH": "low",
                "architect_rewrite:S01": "high",
                "scoped_fix:S02": "medium",
            },
        )

        # 2) Explicit --effort xhigh overrides ALL tiers
        cli_efforts_explicit, db_efforts_explicit = _run_scenario("mrun-effort-explicit", ["--effort", "xhigh"])
        self.assertEqual(cli_efforts_explicit, ["xhigh", "xhigh", "xhigh"])
        self.assertEqual(
            db_efforts_explicit,
            {
                "scoped_fix:STAGE1_BATCH": "xhigh",
                "architect_rewrite:S01": "xhigh",
                "scoped_fix:S02": "xhigh",
            },
        )

    def test_compile_mode_optional_forwarding_in_gate_and_run(self) -> None:
        target = self.repo_dir / "clean_cm.typ"
        target.write_text(
            "== Main\n\n=== First\n\n#proposition(title: [Clean])[\n  Statement.\n]\n#proof[\n  Proof body.\n]\n",
            encoding="utf-8",
        )
        calls_log = self.case_dir / "cm_calls.jsonl"
        rec_linter = self._build_pass_linter(calls_log=calls_log)

        # 1) Default gate (no --compile-mode) -> compile_mode omitted (None)
        rc1, out1, err1 = self._invoke_cli(
            ["gate", str(target), "--section", "--repo-root", str(self.repo_dir), "--json"],
            extra_env={"MATH_RUNNER_MATH_LINTER_BIN": str(rec_linter)},
        )
        self.assertEqual(rc1, 0, out1 + err1)

        # 2) Explicit gate --compile-mode section -> forwarded
        rc2, out2, err2 = self._invoke_cli(
            ["gate", str(target), "--section", "--repo-root", str(self.repo_dir), "--compile-mode", "section", "--json"],
            extra_env={"MATH_RUNNER_MATH_LINTER_BIN": str(rec_linter)},
        )
        self.assertEqual(rc2, 0, out2 + err2)

        # 3) Explicit run --compile-mode book -> forwarded
        rc3, out3, err3 = self._invoke_cli(
            [
                "run", str(target), "--section", "--repo-root", str(self.repo_dir),
                "--cli", "codex", "--compile-mode", "book", "--authorize", "--json",
            ],
            extra_env={"MATH_RUNNER_MATH_LINTER_BIN": str(rec_linter)},
        )
        self.assertEqual(rc3, 0, out3 + err3)

        doc_calls = [
            json.loads(ln)["compile_mode"]
            for ln in calls_log.read_text(encoding="utf-8").splitlines()
            if json.loads(ln)["mode"] == "document-check"
        ]
        self.assertEqual(doc_calls, [None, "section", "book"])


if __name__ == "__main__":
    unittest.main()
