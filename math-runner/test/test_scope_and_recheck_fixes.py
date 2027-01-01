"""Regression unit tests for Bug #1 (synthesized repair targets), Bug #2 (multi-subsection `--lines`),
and Bug #3 (Stage 1 fail-fast skipping narrow recheck & preserving semantic retry budget).
"""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import stat
import textwrap
from unittest import mock
import unittest

from math_runner.cli import main as cli_main
from math_runner.state_machine import _remap_line_range_after_edit
from math_runner.typst_scope import resolve_scope
from math_runner.workspace_guard import sha256_file

from helpers import cleanup_tree_with_unlink, make_case_dir


def _write_executable(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


MULTI_SUBSECTION_SAMPLE = """\
#import "../Styles/styles.typ": *

#local-tag-scope(s => [
== Sobolev spaces on Euclidean space

#paragraph_tab
Introductory section prose motivating Sobolev regularity across real orders.

=== From integer derivatives to real orders

#definition(title: [Early dirty title; Taylor 1.0])[
  Out-of-scope definition above line 25.
]

#paragraph_tab
Tail prose of S01 starting around line 17.
#proposition(title: [Isometric isomorphism])[
  Statement of S01 tail proposition.
]
#proof[
  Compressed S01 tail proof paragraph.
]

=== Derivatives and difference quotients

#proposition(title: [Difference quotients; Taylor 1.1])[
  Statement in S02.
]
#proof[
  Proof body in S02.
]

=== From integral regularity to classical continuity

#proposition(title: [Sobolev embedding])[
  Statement in S03.
]
#proof[
  Proof body in S03.
]

=== Traces and the loss of half an order

#proposition(title: [Trace theorem; Taylor 1.6])[
  Statement in S04.
]
#proof[
  First proof paragraph in S04.
]

#proposition(title: [Extension; Taylor 1.7])[
  Second statement in S04.
]
#proof[
  Second proof paragraph in S04 with late display equation.
]
])
"""


class ScopeGateAndRecheckFixTests(unittest.TestCase):
    def setUp(self) -> None:
        self.case_dir = make_case_dir("fixes")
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

    def test_resolve_scope_multi_subsection_lines_and_line_remapping(self) -> None:
        target = self.repo_dir / "4.1.typ"
        target.write_text(MULTI_SUBSECTION_SAMPLE, encoding="utf-8")
        total_lines = len(MULTI_SUBSECTION_SAMPLE.splitlines())

        # 1) --lines spanning tail of S01 through end of S04 resolves ["S01", "S02", "S03", "S04"]
        sc_tail = resolve_scope(target, lines_arg=f"17:{total_lines}")
        self.assertEqual(sc_tail.mode, "lines")
        self.assertEqual(sc_tail.subsection_ids, ["S01", "S02", "S03", "S04"])

        # 2) --lines including S00 intro + S01 + S02 keeps S00 and S01+
        sc_with_s00 = resolve_scope(target, lines_arg="5:30")
        self.assertEqual(sc_with_s00.subsection_ids, ["S00", "S01", "S02"])

        # 3) --lines with explicit --subsection restricts to that single subsection
        sc_explicit = resolve_scope(target, lines_arg="17:35", subsection_id="S02")
        self.assertEqual(sc_explicit.subsection_ids, ["S02"])

        # 4) Verify _remap_line_range_after_edit tracks proof expansions and pre-window insertions
        expanded = MULTI_SUBSECTION_SAMPLE.replace(
            "  Proof body in S02.\n",
            "  Expanded line 1 in S02.\n  Expanded line 2 in S02.\n  Expanded line 3 in S02.\n  Expanded line 4 in S02.\n",
        )
        remapped_eof = _remap_line_range_after_edit(MULTI_SUBSECTION_SAMPLE, expanded, (17, total_lines))
        self.assertEqual(remapped_eof, (17, total_lines + 3))

        pre_inserted = "#let helper = 1\n#let helper2 = 2\n" + expanded
        remapped_shifted = _remap_line_range_after_edit(expanded, pre_inserted, remapped_eof)
        self.assertEqual(remapped_shifted, (19, total_lines + 5))

    def test_gate_synthesizes_repair_targets_when_reader_section_or_document_defects_empty(self) -> None:
        target = self.repo_dir / "clean.typ"
        target.write_text(
            "== Main Section\n\n"
            "=== First Subsection\n\n"
            "#proposition(title: [Density])[\n"
            "  Statement.\n"
            "]\n"
            "#proof[\n"
            "  Opening paragraph in S01.\n\n"
            "  #paragraph_tab\n"
            "  Second paragraph P08 in S01.\n"
            "]\n\n"
            "=== Second Subsection\n\n"
            "#proposition(title: [Boundedness])[\n"
            "  Statement in S02.\n"
            "]\n"
            "#proof[\n"
            "  Proof paragraph in S02.\n"
            "]\n",
            encoding="utf-8",
        )

        # Mock linter controlled by env scenario:
        #   - "reader_empty": reproduces exact S01 P08 failure (score=0.7191 < 0.75, defects=[], checks={...})
        #   - "reader_partial": P01 covered by E01 defect, P02 uncovered failing paragraph -> only P02 synthesized
        #   - "section_empty": section-check fails (passed=False, score=0.71, defects=[])
        #   - "document_empty": subsections pass, document-check fails (passed=False, score=0.70, defects=[], S02=0.66)
        mock_linter = _write_executable(
            self.bin_dir / "synth-linter",
            textwrap.dedent(
                """\
                #!/opt/homebrew/bin/python3 -B
                import argparse
                import json
                import os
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
                scenario = os.environ["TEST_SYNTH_SCENARIO"]
                lr = [int(x) for x in args.lines.split(":", 1)] if args.lines else None

                if scenario == "reader_empty":
                    if args.mode == "section-check":
                        rep = {
                            "mode": "section-check",
                            "overall_score": 0.82,
                            "passed": True,
                            "tier1_math_gate_passed": True,
                            "defects": [],
                            "raw_answers": {"Q1": {"noul": 0.9}},
                            "scoped_score": 0.82 if lr else None,
                            "scoped_passed": True if lr else None,
                            "scoped_defects": [],
                        }
                        print(json.dumps(rep))
                        sys.exit(0)
                    if args.mode == "reader-check":
                        rep = {
                            "mode": "reader-check",
                            "overall_score": 0.7191,
                            "passed": False,
                            "tier1_math_gate_passed": True,
                            "defects": [],
                            "raw_answers": {"P08__P_missing_state_gap": {"noul": 0.41}},
                            "scoped_line_range": lr,
                            "scoped_score": 0.7191 if lr else None,
                            "scoped_passed": False if lr else None,
                            "scoped_defects": [],
                            "reader_paragraphs": [
                                {
                                    "block_id": "P08",
                                    "parent_block_id": "B01",
                                    "subsection_id": args.subsection,
                                    "line_start": 11,
                                    "line_end": 12,
                                    "equation_ids": ["E08"],
                                    "score": 0.7191,
                                    "passed": False,
                                    "defect_count": 0,
                                    "checks": {
                                        "opening_roadmap": 0.6277,
                                        "purpose_before_operation": 0.7173,
                                        "repeated_tool_contrast": 0.8124,
                                    },
                                }
                            ],
                        }
                        print(json.dumps(rep))
                        sys.exit(1)

                if scenario == "reader_partial":
                    if args.mode == "section-check":
                        print(json.dumps({"mode": "section-check", "overall_score": 0.88, "passed": True, "tier1_math_gate_passed": True, "defects": [], "raw_answers": {"Q1": {}}}))
                        sys.exit(0)
                    if args.mode == "reader-check":
                        emitted = [{
                            "block_id": "E01",
                            "line_start": 9,
                            "line_end": 9,
                            "template_id": "E_purpose_stated_before",
                            "severity": "major",
                            "defect_probability": 0.82,
                            "confidence": 0.85,
                            "prescription": "State purpose before E01.",
                        }]
                        rep = {
                            "mode": "reader-check",
                            "overall_score": 0.65,
                            "passed": False,
                            "defects": emitted,
                            "raw_answers": {"Q1": {}},
                            "reader_paragraphs": [
                                {
                                    "block_id": "P01",
                                    "subsection_id": args.subsection,
                                    "line_start": 8,
                                    "line_end": 9,
                                    "equation_ids": ["E01"],
                                    "score": 0.60,
                                    "passed": False,
                                    "defect_count": 1,
                                    "checks": {"opening_roadmap": 0.70, "purpose_before_operation": 0.30},
                                },
                                {
                                    "block_id": "P02",
                                    "subsection_id": args.subsection,
                                    "line_start": 11,
                                    "line_end": 12,
                                    "equation_ids": [],
                                    "score": 0.72,
                                    "passed": False,
                                    "defect_count": 0,
                                    "checks": {"opening_roadmap": 0.90, "repeated_tool_contrast": 0.68},
                                },
                            ],
                        }
                        print(json.dumps(rep))
                        sys.exit(1)

                if scenario == "section_empty":
                    if args.mode == "section-check":
                        rep = {
                            "mode": "section-check",
                            "overall_score": 0.71,
                            "passed": False,
                            "tier1_math_gate_passed": True,
                            "defects": [],
                            "raw_answers": {"Q1": {}},
                        }
                        print(json.dumps(rep))
                        sys.exit(1)
                    print(json.dumps({"mode": "reader-check", "overall_score": 0.92, "passed": True, "defects": [], "raw_answers": {"Q1": {}}, "reader_paragraphs": [{"block_id": "P01", "line_start": 8, "line_end": 12, "passed": True, "score": 0.92}]}))
                    sys.exit(0)

                if scenario == "document_empty":
                    if args.mode in ("section-check", "reader-check"):
                        print(json.dumps({"mode": args.mode, "overall_score": 0.90, "passed": True, "tier1_math_gate_passed": True, "defects": [], "raw_answers": {"Q1": {}}, "reader_paragraphs": [{"block_id": "P01", "line_start": 8, "line_end": 12, "passed": True, "score": 0.90}]}))
                        sys.exit(0)
                    rep = {
                        "mode": "document-check",
                        "overall_score": 0.70,
                        "passed": False,
                        "tier1_math_gate_passed": True,
                        "subsection_scores": {"S01": 0.89, "S02": 0.66},
                        "defects": [],
                        "raw_answers": {"Q1": {}},
                    }
                    print(json.dumps(rep))
                    sys.exit(1)
                """
            ),
        )

        # Case A: reader-check fails with raw_defects=[] -> synthesizes P_missing_state_gap & E_purpose_stated_before on P08
        rc_a, out_a, err_a = self._invoke_cli(
            ["gate", str(target), "--lines", "12:13", "--subsection", "S01", "--json"],
            extra_env={
                "MATH_RUNNER_MATH_LINTER_BIN": str(mock_linter),
                "TEST_SYNTH_SCENARIO": "reader_empty",
            },
        )
        self.assertEqual(rc_a, 1, err_a)
        rep_a = json.loads(out_a)
        self.assertFalse(rep_a["passed"])
        self.assertEqual(rep_a["failed_stage"], "reader-check")
        self.assertEqual(len(rep_a["repair_targets"]), 1)
        rt_a = rep_a["repair_targets"][0]
        self.assertEqual(rt_a["block_id"], "P08")
        self.assertEqual((rt_a["line_start"], rt_a["line_end"]), (11, 12))
        self.assertEqual(rt_a["template_ids"], ["P_missing_state_gap", "E_purpose_stated_before"])
        self.assertNotIn("P_repeated_tool_no_contrast", rt_a["template_ids"])
        self.assertEqual(len(rt_a["prescriptions"]), 2)

        # Case B: P01 already covered by E01, P02 uncovered -> P02 synthesized with P_repeated_tool_no_contrast only
        rc_b, out_b, _ = self._invoke_cli(
            ["gate", str(target), "--subsection", "S01", "--json"],
            extra_env={
                "MATH_RUNNER_MATH_LINTER_BIN": str(mock_linter),
                "TEST_SYNTH_SCENARIO": "reader_partial",
            },
        )
        self.assertEqual(rc_b, 1)
        rep_b = json.loads(out_b)
        by_block = {rt["block_id"]: rt for rt in rep_b["repair_targets"]}
        self.assertEqual(set(by_block.keys()), {"E01", "P02"})
        self.assertEqual(by_block["P02"]["template_ids"], ["P_repeated_tool_no_contrast"])

        # Case C: section-check fails with defects=[] -> synthesizes subsection repair target
        rc_c, out_c, _ = self._invoke_cli(
            ["gate", str(target), "--subsection", "S01", "--json"],
            extra_env={
                "MATH_RUNNER_MATH_LINTER_BIN": str(mock_linter),
                "TEST_SYNTH_SCENARIO": "section_empty",
            },
        )
        self.assertEqual(rc_c, 1)
        rep_c = json.loads(out_c)
        self.assertFalse(rep_c["passed"])
        self.assertGreaterEqual(len(rep_c["repair_targets"]), 1)
        self.assertEqual(rep_c["repair_targets"][0]["engine"], "section-check")
        self.assertEqual(rep_c["repair_targets"][0]["subsection_id"], "S01")

        # Case D: document-check fails with defects=[] -> synthesizes repair target on worst subsection S02
        rc_d, out_d, _ = self._invoke_cli(
            ["gate", str(target), "--section", "--json"],
            extra_env={
                "MATH_RUNNER_MATH_LINTER_BIN": str(mock_linter),
                "TEST_SYNTH_SCENARIO": "document_empty",
            },
        )
        self.assertEqual(rc_d, 1)
        rep_d = json.loads(out_d)
        self.assertFalse(rep_d["passed"])
        self.assertEqual(rep_d["failed_stage"], "document-check")
        self.assertEqual(len(rep_d["repair_targets"]), 1)
        self.assertEqual(rep_d["repair_targets"][0]["subsection_id"], "S02")
        self.assertEqual(rep_d["repair_targets"][0]["engine"], "document-check")

    def test_gate_multi_subsection_lines_stage1_fail_fast_and_clipped_ranges(self) -> None:
        target = self.repo_dir / "4.1.typ"
        target.write_text(MULTI_SUBSECTION_SAMPLE, encoding="utf-8")
        total_lines = len(MULTI_SUBSECTION_SAMPLE.splitlines())
        calls_log = self.case_dir / "linter_calls.jsonl"

        recording_linter = _write_executable(
            self.bin_dir / "rec-linter",
            textwrap.dedent(
                f"""\
                #!/opt/homebrew/bin/python3 -B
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
                with Path({str(calls_log)!r}).open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({{"mode": args.mode, "subsection": args.subsection, "lines": args.lines}}) + "\\n")
                rep = {{
                    "mode": args.mode,
                    "overall_score": 0.93,
                    "passed": True,
                    "tier1_math_gate_passed": True,
                    "defects": [],
                    "raw_answers": {{"Q1": {{"noul": 0.93}}}},
                    "scoped_score": 0.93 if args.lines else None,
                    "scoped_passed": True if args.lines else None,
                    "scoped_defects": [],
                    "reader_paragraphs": [{{"block_id": "P01", "line_start": 1, "line_end": 60, "passed": True, "score": 0.93}}] if args.mode == "reader-check" else [],
                }}
                print(json.dumps(rep))
                sys.exit(0)
                """
            ),
        )

        # 1) S01 is clean in 17:total_lines (dirty title at L11 is outside 17:total_lines!), while S02 and S04 have dirty titles:
        #    Stage 1 must fail fast with 0 Gemini calls and report BOTH S02 and S04 Stage 1 defects (not L11!).
        rc1, out1, _ = self._invoke_cli(
            ["gate", str(target), "--lines", f"17:{total_lines}", "--json"],
            extra_env={"MATH_RUNNER_MATH_LINTER_BIN": str(recording_linter)},
        )
        self.assertEqual(rc1, 1)
        self.assertFalse(calls_log.exists(), "Gemini linter must NOT be called when any scoped subsection fails Stage 1")
        rep1 = json.loads(out1)
        self.assertEqual(rep1["scope"]["subsection_ids"], ["S01", "S02", "S03", "S04"])
        self.assertEqual(rep1["failed_stage"], "typst-lint")
        flagged_subs = {rt["subsection_id"] for rt in rep1["repair_targets"]}
        self.assertEqual(flagged_subs, {"S02", "S04"})

        # 2) Clean the Stage 1 titles in S02 and S04 (leaving L11 dirty outside 17:total_lines) ->
        #    Gate passes `--lines 17:total_lines` and passes per-subsection clipped `--lines` to Stage 2 & Stage 3!
        cleaned_in_scope = (
            MULTI_SUBSECTION_SAMPLE.replace("Difference quotients; Taylor 1.1", "Difference quotients")
            .replace("Trace theorem; Taylor 1.6", "Trace theorem")
            .replace("Extension; Taylor 1.7", "Extension of boundary data")
        )
        target.write_text(cleaned_in_scope, encoding="utf-8")
        rc2, out2, err2 = self._invoke_cli(
            ["gate", str(target), "--lines", f"17:{total_lines}", "--json"],
            extra_env={"MATH_RUNNER_MATH_LINTER_BIN": str(recording_linter)},
        )
        self.assertEqual(rc2, 0, err2)
        rep2 = json.loads(out2)
        self.assertTrue(rep2["passed"])

        recorded = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        sec_calls = {c["subsection"]: c["lines"] for c in recorded if c["mode"] == "section-check"}
        rdr_calls = {c["subsection"]: c["lines"] for c in recorded if c["mode"] == "reader-check"}
        self.assertEqual(set(sec_calls.keys()), {"S01", "S02", "S03", "S04"})
        self.assertEqual(sec_calls, rdr_calls)
        # S01 starts before line 17, so S01's clipped start must be 17 and end <= 24; S02 starts after 24!
        s01_lo, s01_hi = (int(x) for x in sec_calls["S01"].split(":"))
        s02_lo, _ = (int(x) for x in sec_calls["S02"].split(":"))
        self.assertEqual(s01_lo, 17)
        self.assertLess(s01_hi, s02_lo)

    def test_stage1_fail_fast_skips_narrow_recheck_and_preserves_semantic_retries(self) -> None:
        """Reproduce the exact S04 BLOCKED bug: Stage 1 fails on early lines, semantic defects sit at both early & late lines."""
        s04_initial = (
            "== Section\n\n"
            "=== Traces and the loss of half an order\n\n"
            "#proposition(title: [Trace theorem; Taylor 1.6])[\n"
            "  First statement.\n"
            "]\n"
            "#proof[\n"
            "  UNMOTIVATED_EARLY_EQ\n"
            "]\n\n"
            "#proposition(title: [Extension; Taylor 1.7])[\n"
            "  Second statement.\n"
            "]\n"
            "#proof[\n"
            "  Padding prose line 1.\n"
            "  Padding prose line 2.\n"
            "  Padding prose line 3.\n"
            "  UNMOTIVATED_LATE_E26\n"
            "]\n"
        )
        target = self.repo_dir / "s04.typ"
        target.write_text(s04_initial, encoding="utf-8")

        mock_linter = _write_executable(
            self.bin_dir / "s04-linter",
            textwrap.dedent(
                """\
                #!/opt/homebrew/bin/python3 -B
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
                lines = Path(args.file).read_text(encoding="utf-8").splitlines()
                lr = [int(x) for x in args.lines.split(":", 1)] if args.lines else [1, len(lines)]

                if args.mode == "section-check":
                    print(json.dumps({
                        "mode": "section-check",
                        "overall_score": 0.88,
                        "passed": True,
                        "tier1_math_gate_passed": True,
                        "defects": [],
                        "raw_answers": {"Q1": {}},
                        "scoped_score": 0.88 if args.lines else None,
                        "scoped_passed": True if args.lines else None,
                        "scoped_defects": [],
                    }))
                    sys.exit(0)

                defects = []
                for idx, ln in enumerate(lines, start=1):
                    if not (lr[0] <= idx <= lr[1]):
                        continue
                    if "UNMOTIVATED_EARLY_EQ" in ln:
                        defects.append({
                            "block_id": "E22",
                            "line_start": idx,
                            "line_end": idx,
                            "template_id": "E_purpose_stated_before",
                            "severity": "major",
                            "defect_probability": 0.84,
                            "confidence": 0.84,
                            "prescription": "Motivate early equation E22.",
                        })
                    if "UNMOTIVATED_LATE_E26" in ln:
                        defects.append({
                            "block_id": "E26",
                            "line_start": idx,
                            "line_end": idx,
                            "template_id": "E_purpose_stated_before",
                            "severity": "major",
                            "defect_probability": 0.78,
                            "confidence": 0.78,
                            "prescription": "Motivate late equation E26.",
                        })
                passed = len(defects) == 0
                print(json.dumps({
                    "mode": "reader-check",
                    "overall_score": 0.92 if passed else 0.62,
                    "passed": passed,
                    "defects": defects,
                    "raw_answers": {"Q1": {}},
                    "scoped_score": (0.92 if passed else 0.62) if args.lines else None,
                    "scoped_passed": passed if args.lines else None,
                    "scoped_defects": defects if args.lines else [],
                    "reader_paragraphs": [{"block_id": "P23", "line_start": 8, "line_end": len(lines), "passed": passed, "score": 0.92 if passed else 0.62}],
                }))
                sys.exit(0 if passed else 1)
                """
            ),
        )

        # Worker takes 3 steps with --max-retries 2:
        #   Fix #1: fixes Stage 1 titles ONLY
        #   Fix #2: sees BOTH E22 and E26 from full gate (proving no narrow recheck hid E26!), fixes E22 first
        #   Fix #3: fixes E26 using the 2nd semantic retry (proving Stage 1 pass did NOT consume semantic budget!)
        seen_prompts_file = self.case_dir / "s04_prompts.json"
        seen_prompts_file.write_text("[]", encoding="utf-8")

        stub_codex = _write_executable(
            self.bin_dir / "s04-codex",
            textwrap.dedent(
                f"""\
                #!/opt/homebrew/bin/python3 -B
                import json
                from pathlib import Path
                import sys

                prompt = sys.stdin.read()
                p_log = Path({str(seen_prompts_file)!r})
                arr = json.loads(p_log.read_text(encoding="utf-8"))
                arr.append(prompt)
                p_log.write_text(json.dumps(arr), encoding="utf-8")

                tpath = Path({str(target)!r})
                txt = tpath.read_text(encoding="utf-8")
                if len(arr) == 1:
                    txt = txt.replace("Trace theorem; Taylor 1.6", "Trace theorem").replace("Extension; Taylor 1.7", "Extension of boundary data")
                elif len(arr) == 2:
                    assert "E22" in prompt and "E26" in prompt, f"Expected full subsection gate to expose both E22 and E26: {{prompt}}"
                    txt = txt.replace("UNMOTIVATED_EARLY_EQ", "To transfer the trace bound, we compute the normal Fourier integral.")
                else:
                    txt = txt.replace("UNMOTIVATED_LATE_E26", "To pass the trace identity to Sobolev limits, we approximate by Schwartz functions.")
                tpath.write_text(txt, encoding="utf-8")

                out_idx = sys.argv.index("-o") + 1
                Path(sys.argv[out_idx]).write_text(json.dumps({{
                    "status": "completed",
                    "changed_files": ["s04.typ"],
                    "summary": f"Step {{len(arr)}} repair.",
                    "remaining_issues": [],
                    "question": None,
                }}), encoding="utf-8")
                print(json.dumps({{"session_id": f"sess-{{len(arr)}}"}}))
                sys.exit(0)
                """
            ),
        )

        rc, out, err = self._invoke_cli(
            [
                "run",
                str(target),
                "--subsection",
                "S01",
                "--repo-root",
                str(self.repo_dir),
                "--cli",
                "codex",
                "--max-retries",
                "2",
                "--run-id",
                "mrun-s04-bug",
                "--authorize",
                "--json",
            ],
            extra_env={
                "MATH_RUNNER_MATH_LINTER_BIN": str(mock_linter),
                "MATH_RUNNER_CODEX_BIN": str(stub_codex),
            },
        )
        self.assertEqual(rc, 0, err)
        summary = json.loads(out)
        self.assertEqual(summary["state"], "DONE")
        self.assertEqual(summary["target_sha256"], summary["verified_gate_sha256"])

        step_names = [a["step_name"] for a in summary["attempts"]]
        # Immediately after scoped_fix:S01 #1 (which repaired Stage 1), the next gate MUST be gate:subsection, NOT gate:recheck!
        first_fix_idx = step_names.index("scoped_fix:S01")
        self.assertEqual(step_names[first_fix_idx + 1], "gate:subsection")

        # Also verify Stage 1 infinite loop is strictly bounded by --max-retries
        broken_target = self.repo_dir / "stuck_s1.typ"
        broken_target.write_text(s04_initial, encoding="utf-8")
        noop_codex = _write_executable(
            self.bin_dir / "noop-codex",
            textwrap.dedent(
                """\
                #!/opt/homebrew/bin/python3 -B
                import json
                from pathlib import Path
                import sys
                _ = sys.stdin.read()
                out_idx = sys.argv.index("-o") + 1
                Path(sys.argv[out_idx]).write_text(json.dumps({
                    "status": "completed",
                    "changed_files": [],
                    "summary": "No-op.",
                    "remaining_issues": [],
                    "question": None,
                }), encoding="utf-8")
                print(json.dumps({"session_id": "noop"}))
                sys.exit(0)
                """
            ),
        )
        rc_blk, out_blk, _ = self._invoke_cli(
            [
                "run",
                str(broken_target),
                "--subsection",
                "S01",
                "--repo-root",
                str(self.repo_dir),
                "--cli",
                "codex",
                "--max-retries",
                "2",
                "--authorize",
                "--json",
            ],
            extra_env={
                "MATH_RUNNER_MATH_LINTER_BIN": str(mock_linter),
                "MATH_RUNNER_CODEX_BIN": str(noop_codex),
            },
        )
        self.assertEqual(rc_blk, 1)
        sum_blk = json.loads(out_blk)
        self.assertEqual(sum_blk["state"], "BLOCKED")
        self.assertEqual(sum_blk["retry_count"], 2)

    def test_multi_subsection_lines_run_with_line_growth_and_document_stage_repair(self) -> None:
        target = self.repo_dir / "4.1.typ"
        target.write_text(MULTI_SUBSECTION_SAMPLE, encoding="utf-8")
        total_lines = len(MULTI_SUBSECTION_SAMPLE.splitlines())
        out_light = self.case_dir / "pdfs" / "light.pdf"
        out_dark = self.case_dir / "pdfs" / "dark.pdf"

        mock_linter = _write_executable(
            self.bin_dir / "multi-lines-linter",
            textwrap.dedent(
                """\
                #!/opt/homebrew/bin/python3 -B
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
                lines = Path(args.file).read_text(encoding="utf-8").splitlines()
                lr = [int(x) for x in args.lines.split(":", 1)] if args.lines else [1, len(lines)]
                window_text = "\\n".join(lines[lr[0] - 1 : lr[1]])

                if args.mode == "document-check":
                    if args.output_pdf:
                        lp = Path(args.output_pdf)
                        lp.parent.mkdir(parents=True, exist_ok=True)
                        lp.write_bytes(b"%PDF-1.4 light\\n")
                    if args.output_dark_pdf:
                        dp = Path(args.output_dark_pdf)
                        dp.parent.mkdir(parents=True, exist_ok=True)
                        dp.write_bytes(b"%PDF-1.4 dark\\n")
                    print(json.dumps({
                        "mode": "document-check",
                        "overall_score": 0.91,
                        "passed": True,
                        "tier1_math_gate_passed": True,
                        "subsection_scores": {"S01": 0.91, "S02": 0.90, "S03": 0.92, "S04": 0.91},
                        "defects": [],
                        "raw_answers": {"Q1": {}},
                    }))
                    sys.exit(0)

                defects = []
                if args.subsection == "S01" and "Compressed S01 tail proof paragraph." in window_text:
                    defects.append({
                        "block_id": "P08",
                        "line_start": lr[0],
                        "line_end": lr[1],
                        "template_id": "P_missing_state_gap",
                        "severity": "major",
                        "defect_probability": 0.85,
                        "confidence": 0.90,
                        "prescription": "Expand S01 tail proof with roadmap.",
                    })
                if args.subsection == "S03" and "Proof body in S03." in window_text:
                    defects.append({
                        "block_id": "P15",
                        "line_start": lr[0],
                        "line_end": lr[1],
                        "template_id": "P_verbal_algebra",
                        "severity": "major",
                        "defect_probability": 0.81,
                        "confidence": 0.88,
                        "prescription": "Expand S03 proof symbolically.",
                    })
                passed = len(defects) == 0
                print(json.dumps({
                    "mode": args.mode,
                    "overall_score": 0.93 if passed else 0.65,
                    "passed": passed,
                    "tier1_math_gate_passed": True,
                    "defects": defects,
                    "raw_answers": {"Q1": {}},
                    "scoped_score": (0.93 if passed else 0.65) if args.lines else None,
                    "scoped_passed": passed if args.lines else None,
                    "scoped_defects": defects if args.lines else [],
                    "reader_paragraphs": [{"block_id": "P01", "line_start": lr[0], "line_end": lr[1], "passed": passed, "score": 0.93 if passed else 0.65}] if args.mode == "reader-check" else [],
                }))
                sys.exit(0 if passed else 1)
                """
            ),
        )

        fixer_codex = _write_executable(
            self.bin_dir / "multi-lines-codex",
            textwrap.dedent(
                f"""\
                #!/opt/homebrew/bin/python3 -B
                import json
                from pathlib import Path
                import sys

                prompt = sys.stdin.read()
                tpath = Path({str(target)!r})
                txt = tpath.read_text(encoding="utf-8")

                # The context window includes neighboring lines for orientation.
                # Simulate a worker that edits only the ranges it was assigned.
                import re
                header = next(line for line in prompt.splitlines() if line.startswith("Allowed Editable Line Spans"))
                spans = re.findall(r"L([0-9]+)-L([0-9]+)", header)
                assert spans
                editable = "\\n".join(row for lo,hi in spans for row in txt.splitlines()[int(lo)-1:int(hi)])
                def requested(fragment):
                    return fragment in prompt and fragment in editable

                if requested("Early dirty title; Taylor 1.0"):
                    # Document-stage file-wide Stage 1 repair above line 17!
                    txt = txt.replace("Early dirty title; Taylor 1.0", "Early clean definition")
                else:
                    if requested("Compressed S01 tail proof paragraph."):
                        txt = txt.replace(
                            "  Compressed S01 tail proof paragraph.",
                            "  Expanded S01 roadmap line 1.\\n  Expanded S01 roadmap line 2.\\n  Expanded S01 roadmap line 3.\\n  Expanded S01 roadmap line 4.",
                        )
                    if requested("Difference quotients; Taylor 1.1"):
                        txt = txt.replace("Difference quotients; Taylor 1.1", "Difference quotients")
                    if requested("Proof body in S03."):
                        txt = txt.replace(
                            "  Proof body in S03.",
                            "  Symbolic S03 line 1.\\n  Symbolic S03 line 2.\\n  Symbolic S03 line 3.\\n  Symbolic S03 line 4.\\n  Symbolic S03 line 5.",
                        )
                    if requested("Trace theorem; Taylor 1.6"):
                        txt = txt.replace("Trace theorem; Taylor 1.6", "Trace theorem")
                    if requested("Extension; Taylor 1.7"):
                        txt = txt.replace("Extension; Taylor 1.7", "Extension of boundary data")

                tpath.write_text(txt, encoding="utf-8")
                out_idx = sys.argv.index("-o") + 1
                Path(sys.argv[out_idx]).write_text(json.dumps({{
                    "status": "completed",
                    "changed_files": ["4.1.typ"],
                    "summary": "Surgical scoped repair.",
                    "remaining_issues": [],
                    "question": None,
                }}), encoding="utf-8")
                print(json.dumps({{"session_id": "sess-multi"}}))
                sys.exit(0)
                """
            ),
        )

        rc, out, err = self._invoke_cli(
            [
                "run",
                str(target),
                "--lines",
                f"17:{total_lines}",
                "--document",
                "--repo-root",
                str(self.repo_dir),
                "--cli",
                "codex",
                "--max-retries",
                "2",
                "--output-pdf",
                str(out_light),
                "--output-dark-pdf",
                str(out_dark),
                "--authorize",
                "--json",
            ],
            extra_env={
                "MATH_RUNNER_MATH_LINTER_BIN": str(mock_linter),
                "MATH_RUNNER_CODEX_BIN": str(fixer_codex),
            },
        )
        self.assertEqual(rc, 0, err)
        summary = json.loads(out)
        self.assertEqual(summary["state"], "DONE")
        self.assertEqual(summary["scope"]["subsection_ids"], ["S01", "S02", "S03", "S04"])
        self.assertEqual(summary["completed_subsections"], ["S01", "S02", "S03", "S04"])
        self.assertEqual(summary["target_sha256"], summary["verified_gate_sha256"])
        self.assertTrue(out_light.is_file())
        self.assertTrue(out_dark.is_file())
        final_text = target.read_text(encoding="utf-8")
        self.assertIn("Early clean definition", final_text)
        self.assertIn("Expanded S01 roadmap line 4.", final_text)
        self.assertIn("Symbolic S03 line 5.", final_text)
        self.assertGreater(len(final_text.splitlines()), total_lines + 5)

    def test_local_tag_scope_preserves_subsections_after_half_open_math_interval(self) -> None:
        sample = textwrap.dedent(
            """\
            #local-tag-scope(s => [
            == Main section

            === First subsection

            #paragraph_tab
            The integral over $[2,infinity)$ is finite, and $alpha in (0,1]$.

            === Second subsection

            #paragraph_tab
            This subsection must not be swallowed by half-open math intervals.
            ])
            """
        )
        target = self.repo_dir / "interval_scope.typ"
        target.write_text(sample, encoding="utf-8")
        sc = resolve_scope(target, lines_arg="4:13", document_flag=True)
        self.assertEqual(sc.subsection_ids, ["S01", "S02"])
        self.assertEqual([(s.subsection_id, s.title) for s in sc.all_subsections], [
            ("S01", "First subsection"),
            ("S02", "Second subsection"),
        ])


if __name__ == "__main__":
    unittest.main()
