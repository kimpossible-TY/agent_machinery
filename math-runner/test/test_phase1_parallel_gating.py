"""Unit & E2E tests for Phase 1 parallelism in `math-runner` (Stage 2+3 & multi-subsection gating)."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sys
import textwrap
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import cleanup_tree_with_unlink, make_case_dir, write_executable as make_executable  # noqa: E402

from math_runner import gate, state_machine as sm, store  # noqa: E402
from math_runner.config import MathRunnerConfig  # noqa: E402


def make_config(
    root: Path,
    *,
    math_agent_linter_bin: str,
    codex_bin: str | None = None,
    max_gate_workers: int = 4,
) -> MathRunnerConfig:
    base = MathRunnerConfig()
    state_dir = root / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    return MathRunnerConfig(
        state_dir=state_dir,
        db_path=state_dir / "math_runner.sqlite3",
        typst_lint_bin=os.environ.get("MATH_RUNNER_TYPST_LINT_BIN", base.typst_lint_bin),
        math_agent_linter_bin=math_agent_linter_bin,
        codex_bin=codex_bin or base.codex_bin,
        max_gate_workers=max_gate_workers,
    )


MULTI_SUB_CLEAN_TYP = """== Parallel Gating Section

=== First Subsection

#definition(title: [First Setup])[
  Statement in S01.
]

#proof[
  Opening proof paragraph in S01.

  #paragraph_tab
  Continuation proof paragraph in S01.
]

=== Second Subsection

#proposition(title: [Second Result])[
  Statement in S02.
]

#proof[
  Opening proof paragraph in S02.

  #paragraph_tab
  Continuation proof paragraph in S02.
]

=== Third Subsection

#lemma(title: [Third Lemma])[
  Statement in S03.
]

#proof[
  Opening proof paragraph in S03.

  #paragraph_tab
  Continuation proof paragraph in S03.
]
"""


def _write_sleep_logging_linter(
    script_path: Path,
    log_path: Path,
    *,
    delay_sec: float = 0.30,
    concurrent_calls: int = 1,
    fail_sub_until_token: tuple[str, str] | None = None,
    quota_on_sub: str | None = None,
) -> Path:
    body = textwrap.dedent(
        f"""\
        #!/usr/bin/env python3
        import argparse, json, sys, time
        from pathlib import Path

        p = argparse.ArgumentParser()
        p.add_argument("mode")
        p.add_argument("file")
        p.add_argument("--subsection", default=None)
        p.add_argument("--repo-root", default=None)
        p.add_argument("--lines", default=None)
        p.add_argument("--glossary", default=None)
        p.add_argument("--theme", default=None)
        p.add_argument("--compile-mode", default=None)
        p.add_argument("--replace-in-repo", default=None)
        p.add_argument("--output-pdf", default=None)
        p.add_argument("--output-dark-pdf", default=None)
        p.add_argument("--all-proof-paragraphs", action="store_true")
        p.add_argument("--dry-run", action="store_true")
        p.add_argument("--json", action="store_true")
        args = p.parse_args()

        t_start = time.monotonic()
        if {concurrent_calls} > 1 and args.mode in ("section-check", "reader-check"):
            # A bounded rendezvous lets a slow process join without imposing a speed ratio.
            root = Path({str(log_path.parent)!r})
            (root / ("started-" + args.mode + "-" + str(args.subsection))).touch()
            while len(list(root.glob("started-*"))) < {concurrent_calls}:
                if time.monotonic() - t_start > 10:
                    sys.exit("Expected {concurrent_calls} concurrent checks")
                time.sleep(0.01)
        time.sleep({delay_sec!r})
        t_end = time.monotonic()

        with open({str(log_path)!r}, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({{"mode": args.mode, "sub": args.subsection, "start": t_start, "end": t_end}}) + "\\n")

        if {quota_on_sub!r} and args.subsection == {quota_on_sub!r} and args.mode == "reader-check":
            sys.stderr.write("429 RESOURCE_EXHAUSTED quota exceeded\\n")
            sys.exit(2)

        text = Path(args.file).read_text(encoding="utf-8")
        fail_cfg = {fail_sub_until_token!r}

        if args.mode == "section-check":
            if fail_cfg and args.subsection == fail_cfg[0] and fail_cfg[1] not in text:
                lines = text.splitlines()
                ln = next((i for i, l in enumerate(lines, 1) if "Continuation proof paragraph in S02." in l), 20)
                print(json.dumps({{
                    "mode": "section-check",
                    "passed": False,
                    "overall_score": 0.68,
                    "tier1_math_gate_passed": True,
                    "raw_answers": {{"P01__P_transition_motivation": {{"type": "noul", "noul": 0.85}}}},
                    "defects": [{{
                        "block_id": "P02",
                        "line_start": ln,
                        "line_end": ln,
                        "template_id": "E_purpose_stated_before",
                        "severity": "major",
                        "defect_probability": 0.85,
                        "confidence": 0.9,
                        "prescription": "State purpose before step in S02.",
                    }}],
                }}))
                sys.exit(1)
            print(json.dumps({{
                "mode": "section-check",
                "passed": True,
                "overall_score": 0.93,
                "tier1_math_gate_passed": True,
                "raw_answers": {{"S01__ok": {{"type": "noul", "noul": 0.05}}}},
                "defects": [],
            }}))
            sys.exit(0)

        if args.mode == "reader-check":
            print(json.dumps({{
                "mode": "reader-check",
                "passed": True,
                "overall_score": 0.94,
                "raw_answers": {{"P01__P_missing_state_gap": {{"type": "noul", "noul": 0.05}}}},
                "reader_paragraphs": [{{"block_id": "P01", "passed": True, "score": 0.94, "line_start": 10, "line_end": 12}}],
                "defects": [],
            }}))
            sys.exit(0)

        if args.mode == "document-check":
            if args.output_pdf:
                Path(args.output_pdf).write_bytes(b"%PDF-1.4 light")
                dark = Path(args.output_pdf).with_name(Path(args.output_pdf).stem + "_dark.pdf")
                dark.write_bytes(b"%PDF-1.4 dark")
            print(json.dumps({{
                "mode": "document-check",
                "passed": True,
                "overall_score": 0.93,
                "tier1_math_gate_passed": True,
                "raw_answers": {{"DOC__ok": {{"type": "noul", "noul": 0.05}}}},
                "subsection_scores": {{"S01": 0.93, "S02": 0.93, "S03": 0.93}},
                "defects": [],
            }}))
            sys.exit(0)
        """
    )
    return make_executable(script_path, body)


def _write_s02_aci_fixer(script_path: Path, token: str) -> Path:
    body = textwrap.dedent(
        f"""\
        #!/usr/bin/env python3
        import json, sys
        from pathlib import Path

        out_path = None
        for i, a in enumerate(sys.argv):
            if a == "-o" and i + 1 < len(sys.argv):
                out_path = Path(sys.argv[i + 1])
        prompt = sys.stdin.read()
        target_line = None
        for ln in prompt.splitlines():
            if ln.startswith("Target File: "):
                target_line = Path(ln.split("Target File: ", 1)[1].strip())
                break
        lines = target_line.read_text(encoding="utf-8").splitlines()
        hit = next(i for i, l in enumerate(lines, 1) if "Continuation proof paragraph in S02." in l)
        payload = {{
            "status": "completed",
            "summary": "Fixed S02.",
            "question": None,
            "patches": [{{
                "line_start": hit,
                "line_end": hit,
                "replacement_text": "  {token} in S02.",
            }}],
        }}
        if out_path is not None:
            out_path.write_text(json.dumps(payload), encoding="utf-8")
        print(json.dumps({{"session_id": "sess-par-s02", "structured_output": payload}}))
        """
    )
    return make_executable(script_path, body)


def _peak_calls(records: list[dict]) -> int:
    return max(
        sum(other["start"] <= rec["start"] < other["end"] for other in records)
        for rec in records
    )


class TestPhase1ParallelGating(unittest.TestCase):
    def setUp(self) -> None:
        self._case_dirs: list[Path] = []

    def tearDown(self) -> None:
        for d in self._case_dirs:
            cleanup_tree_with_unlink(d)

    def _new_case_dir(self, prefix: str) -> Path:
        d = make_case_dir(prefix)
        self._case_dirs.append(d)
        return d

    def test_parallel_config_honors_the_typst_lint_override(self) -> None:
        root = self._new_case_dir("par-config")
        override = str(root / "custom-typst-lint")
        with patch.dict(os.environ, MATH_RUNNER_TYPST_LINT_BIN=override):
            cfg = make_config(root, math_agent_linter_bin=str(root / "fake-linter"))
        self.assertEqual(cfg.typst_lint_bin, override)

    def test_single_subsection_runs_stage2_and_stage3_concurrently(self) -> None:
        root = self._new_case_dir("par-s2s3")
        repo = root / "repo"
        repo.mkdir()
        target = repo / "sec.typ"
        target.write_text(MULTI_SUB_CLEAN_TYP, encoding="utf-8")
        log_path = root / "calls.jsonl"
        fake_linter = _write_sleep_logging_linter(
            root / "fake-linter", log_path, delay_sec=0.02, concurrent_calls=2,
        )
        cfg = make_config(root, math_agent_linter_bin=str(fake_linter), max_gate_workers=4)

        rep = gate.run_gate(cfg, target, subsection_id="S01", repo_root_arg=repo)

        self.assertTrue(rep["passed"])
        recs = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertCountEqual(
            [(r["mode"], r["sub"]) for r in recs],
            [("section-check", "S01"), ("reader-check", "S01")],
        )
        self.assertEqual(_peak_calls(recs), 2, recs)

    def test_multi_subsection_run_gate_parallel_and_deterministic_order(self) -> None:
        root = self._new_case_dir("par-multi")
        repo = root / "repo"
        repo.mkdir()
        target = repo / "sec.typ"
        target.write_text(MULTI_SUB_CLEAN_TYP, encoding="utf-8")
        log_path = root / "calls.jsonl"
        fake_linter = _write_sleep_logging_linter(
            root / "fake-linter", log_path, delay_sec=0.02, concurrent_calls=4,
        )
        cfg = make_config(root, math_agent_linter_bin=str(fake_linter), max_gate_workers=4)

        rep = gate.run_gate(cfg, target, section_flag=True, repo_root_arg=repo)

        self.assertTrue(rep["passed"])
        self.assertEqual([r["subsection_id"] for r in rep["subsection_results"]], ["S01", "S02", "S03"])
        recs = [
            json.loads(ln)
            for ln in log_path.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        sub_recs = [r for r in recs if r["mode"] in ("section-check", "reader-check")]
        self.assertCountEqual(
            [(r["mode"], r["sub"]) for r in sub_recs],
            [(mode, sub) for mode in ("section-check", "reader-check") for sub in ("S01", "S02", "S03")],
        )
        self.assertEqual(_peak_calls(sub_recs), 4, sub_recs)

    def test_state_machine_parallel_initial_scan_skips_rechecking_already_passed_subsections(self) -> None:
        root = self._new_case_dir("par-sm-scan")
        repo = root / "repo"
        repo.mkdir()
        target = repo / "sec.typ"
        target.write_text(MULTI_SUB_CLEAN_TYP, encoding="utf-8")
        log_path = root / "calls.jsonl"
        token = "Motivated purpose stated clearly"
        fake_linter = _write_sleep_logging_linter(
            root / "fake-linter",
            log_path,
            delay_sec=0.15,
            fail_sub_until_token=("S02", token),
        )
        fake_codex = _write_s02_aci_fixer(root / "fake-codex", token)
        cfg = make_config(
            root,
            math_agent_linter_bin=str(fake_linter),
            codex_bin=str(fake_codex),
            max_gate_workers=4,
        )

        with closing(store.connect(cfg.db_path)) as conn:
            summary = sm.start_run(
                conn,
                cfg,
                run_id="mrun-par-scan-s02",
                target_file=str(target),
                section_flag=True,
                repo_root=str(repo),
                cli="codex",
                max_retries=2,
                authorized=True,
            )
            hist = sm.build_summary(conn, cfg, "mrun-par-scan-s02", include_history=True)

        self.assertEqual(summary["state"], "DONE")
        self.assertEqual(summary["completed_subsections"], ["S01", "S02", "S03"])

        recs = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        s01_sec = [r for r in recs if r["mode"] == "section-check" and r["sub"] == "S01"]
        s03_sec = [r for r in recs if r["mode"] == "section-check" and r["sub"] == "S03"]
        s02_sec = [r for r in recs if r["mode"] == "section-check" and r["sub"] == "S02"]
        # S01 and S03 passed in the parallel initial scan and were untouched by S02's repair,
        # so neither S01 nor S03 should be redundantly re-gated!
        self.assertEqual(len(s01_sec), 1)
        self.assertEqual(len(s03_sec), 1)
        self.assertGreaterEqual(len(s02_sec), 2)

        step_names = [a["step_name"] for a in hist["step_attempts"]]
        self.assertIn("gate:subsection:S01", step_names)
        self.assertIn("gate:subsection:S03", step_names)
        self.assertIn("gate:subsection:S02", step_names)
        self.assertIn("scoped_fix:S02", step_names)
        self.assertEqual(step_names[-1], "gate:document")

    def test_parallel_gating_propagates_quota_error_cleanly(self) -> None:
        root = self._new_case_dir("par-quota")
        repo = root / "repo"
        repo.mkdir()
        target = repo / "sec.typ"
        target.write_text(MULTI_SUB_CLEAN_TYP, encoding="utf-8")
        log_path = root / "calls.jsonl"
        fake_linter = _write_sleep_logging_linter(
            root / "fake-linter",
            log_path,
            delay_sec=0.05,
            quota_on_sub="S02",
        )
        cfg = make_config(root, math_agent_linter_bin=str(fake_linter), max_gate_workers=4)

        with closing(store.connect(cfg.db_path)) as conn:
            summary = sm.start_run(
                conn,
                cfg,
                run_id="mrun-par-quota",
                target_file=str(target),
                section_flag=True,
                repo_root=str(repo),
                cli="codex",
                authorized=True,
            )

        self.assertEqual(summary["state"], "PAUSED_QUOTA")
        self.assertEqual(summary["pause_reason"], "quota_exhausted")

    def test_max_gate_workers_one_disables_parallelism(self) -> None:
        root = self._new_case_dir("par-serial")
        repo = root / "repo"
        repo.mkdir()
        target = repo / "sec.typ"
        target.write_text(MULTI_SUB_CLEAN_TYP, encoding="utf-8")
        log_path = root / "calls.jsonl"
        fake_linter = _write_sleep_logging_linter(root / "fake-linter", log_path, delay_sec=0.10)
        cfg = make_config(root, math_agent_linter_bin=str(fake_linter), max_gate_workers=1)

        rep = gate.run_gate(cfg, target, subsection_id="S01", repo_root_arg=repo)
        self.assertTrue(rep["passed"])
        recs = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(recs), 2)
        self.assertEqual(_peak_calls(recs), 1, recs)


if __name__ == "__main__":
    unittest.main()
