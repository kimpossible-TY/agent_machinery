"""End-to-end unittest suite for `math-runner` CLI (`gate`, `run`, `SCOPED_FIX_LOOP`, quota/approval, boundaries)."""
from __future__ import annotations

from contextlib import closing
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
from unittest import mock
import unittest

from math_runner import gate
from math_runner.cli import main as cli_main
from math_runner.config import MathRunnerConfig
from math_runner.workspace_guard import sha256_file

from helpers import FIXTURES_DIR, cleanup_tree_with_unlink, make_case_dir, write_executable as _write_executable


class GateAndEndToEndRunTests(unittest.TestCase):
    def setUp(self) -> None:
        self.case_dir = make_case_dir("e2e")
        self.state_dir = self.case_dir / "state"
        self.bin_dir = self.case_dir / "bin"
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        self.repo_dir = self.case_dir / "repo"
        self.repo_dir.mkdir(parents=True, exist_ok=True)
        (self.repo_dir / "main.typ").write_text("// Stub book root\n", encoding="utf-8")

    def tearDown(self) -> None:
        cleanup_tree_with_unlink(self.case_dir)

    def test_gate_json_streams_are_utf8_in_the_c_locale(self):
        probe = textwrap.dedent(r'''
            import sys
            from math_runner.gate import _run_json_command

            child = "import sys;sys.stdout.buffer.write(sys.stdin.buffer.read());sys.stderr.buffer.write(b'\\xed\\x95\\x9c')"
            result = _run_json_command([sys.executable, "-B", "-c", child], stdin_text='{"v":"\u03b1"}')
            assert result == (0, {"v": "\u03b1"}, '{"v":"\u03b1"}', "\ud55c")
        ''')
        subprocess.run(
            [sys.executable, "-B", "-c", probe], check=True, timeout=10,
            env={**os.environ, "LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"},
        )
        with self.assertRaisesRegex(gate.GateInputError, "UTF-8"):
            gate._run_json_command([sys.executable, "-B", "-c", "import sys;sys.stdout.buffer.write(b'\\xff')"])

    def test_simultaneous_initial_connections_share_the_new_database(self):
        from concurrent.futures import ThreadPoolExecutor
        from math_runner import store

        with tempfile.TemporaryDirectory() as root:
            db = Path(root) / "shared.db"
            ready = threading.Barrier(2)
            exists = Path.exists

            def together(path):
                present = exists(path)
                if path == db and not present:
                    ready.wait(timeout=5)
                return present

            def open_first():
                with closing(store.connect(db)) as conn:
                    conn.execute("SELECT * FROM runs LIMIT 1")
                    return conn.execute("PRAGMA journal_mode").fetchone()[0]

            with mock.patch.object(Path, "exists", together), ThreadPoolExecutor(2) as pool:
                workers = [pool.submit(open_first) for _ in range(2)]
                self.assertEqual([f.result() for f in workers], ["wal", "wal"])
            self.assertEqual(stat.S_IMODE(db.stat().st_mode), 0o600)

    def test_initialization_rechecks_ownership_after_a_busy_wal_switch(self):
        from math_runner import store

        connect = sqlite3.connect

        class PeerWins(sqlite3.Connection):
            busy = True

            def execute(self, sql, *args):
                if sql == "PRAGMA journal_mode=WAL" and self.busy:
                    self.busy = False
                    with closing(connect(db)) as other:
                        other.execute("CREATE TABLE other_runs (id INTEGER)")
                    error = sqlite3.OperationalError("database is locked")
                    error.sqlite_errorcode = sqlite3.SQLITE_BUSY
                    raise error
                return super().execute(sql, *args)

        with tempfile.TemporaryDirectory() as root:
            db = Path(root) / "shared.db"

            def open_peer(*args, **kwargs):
                return connect(*args, factory=PeerWins, **kwargs)

            with mock.patch.object(sqlite3, "connect", open_peer), self.assertRaises(store.StoreError):
                with closing(store.connect(db)):
                    pass
            with closing(connect(db)) as conn:
                names = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                self.assertEqual(names, [("other_runs",)])

    def test_inspection_does_not_initialize_or_upgrade_an_archive(self):
        from math_runner import store

        db = self.case_dir / "shared" / "기록 ?#.db"
        args = ["--db", str(db)]
        for cmd, rc in (("status", 2), ("list", 0)):
            self.assertEqual(self._invoke_cli([*args, cmd, "--json"])[0], rc)
            self.assertFalse(db.parent.exists())
        db.parent.mkdir()
        db.parent.chmod(0o750)
        with closing(sqlite3.connect(db)) as conn:
            conn.row_factory = sqlite3.Row
            conn.executescript("PRAGMA journal_mode=WAL;" + store.SCHEMA_SQL)
        before = db.read_bytes()
        db.chmod(0o400)
        rc, out, _ = self._invoke_cli([*args, "list", "--json"])
        self.assertEqual((rc, json.loads(out).get("count")), (0, 0))
        rc, out, _ = self._invoke_cli([*args, "status", "--json"])
        self.assertEqual(rc, 2)
        self.assertIn("no runs", json.loads(out)["error"])
        self.assertEqual(db.read_bytes(), before)
        self.assertEqual(stat.S_IMODE(db.parent.stat().st_mode), 0o750)
        self.assertEqual(list(db.parent.iterdir()), [db])
        db.chmod(0o600)
        with closing(store.connect(db)) as conn:
            conn.execute("SELECT * FROM harness_events")
            conn.execute("PRAGMA wal_autocheckpoint=0")
            conn.execute("CREATE TABLE committed_after_checkpoint (id INTEGER)")
            archive = db.with_name("archive.db")
            archive.write_bytes(db.read_bytes())
            Path(str(archive) + "-wal").write_bytes(Path(str(db) + "-wal").read_bytes())
        archive.chmod(0o400)
        with closing(store.connect(archive, read_only=True)) as reader:
            reader.execute("SELECT * FROM committed_after_checkpoint")
        self.assertFalse(Path(str(archive) + "-shm").exists())
        archive.chmod(0o600)
        with closing(store.connect(archive)) as writer:
            writer.execute("INSERT INTO committed_after_checkpoint VALUES (1)")
        self.assertEqual(stat.S_IMODE(db.parent.stat().st_mode), 0o750)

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

    def test_help_and_version_on_all_subcommands(self) -> None:
        for args in (
            ["--version"],
            ["--help"],
            ["gate", "--help"],
            ["run", "--help"],
            ["status", "--help"],
            ["list", "--help"],
            ["approve", "--help"],
            ["resume", "--help"],
            ["cancel", "--help"],
        ):
            code, out, _ = self._invoke_cli(args)
            self.assertEqual(code, 0, f"Failed for {args}")
            self.assertTrue(len(out.strip()) > 0)

    def test_gate_engine1_fails_fast_with_zero_gemini_calls_on_syntax_and_authoring_errors(self) -> None:
        marker_file = self.case_dir / "math_linter_called.txt"
        poison_linter = _write_executable(
            self.bin_dir / "poison-math-linter",
            textwrap.dedent(
                f"""\
                #!/usr/bin/env python3
                from pathlib import Path
                import sys
                Path({str(marker_file)!r}).write_text("CALLED", encoding="utf-8")
                sys.exit(99)
                """
            ),
        )

        # 1) Syntax error fixture -> exit 1, failed_stage="typst-lint", gemini_api_called=False
        rc1, out1, _ = self._invoke_cli(
            ["gate", str(FIXTURES_DIR / "syntax_error.typ"), "--json"],
            extra_env={"MATH_RUNNER_MATH_LINTER_BIN": str(poison_linter)},
        )
        self.assertEqual(rc1, 1)
        self.assertFalse(marker_file.exists())
        rep1 = json.loads(out1)
        self.assertFalse(rep1["passed"])
        self.assertFalse(rep1["gemini_api_called"])
        self.assertEqual(rep1["failed_stage"], "typst-lint")
        self.assertGreaterEqual(len(rep1["repair_targets"]), 1)
        self.assertEqual(rep1["repair_targets"][0]["engine"], "typst-lint")

        # 2) Authoring rule violation fixture -> exit 1, 3 rules caught, 0 Gemini calls
        rc2, out2, _ = self._invoke_cli(
            ["gate", str(FIXTURES_DIR / "authoring_violation.typ"), "--json"],
            extra_env={"MATH_RUNNER_MATH_LINTER_BIN": str(poison_linter)},
        )
        self.assertEqual(rc2, 1)
        self.assertFalse(marker_file.exists())
        rep2 = json.loads(out2)
        self.assertFalse(rep2["passed"])
        self.assertFalse(rep2["gemini_api_called"])
        self.assertEqual(rep2["failed_stage"], "typst-lint")
        found_rules = {tid for rt in rep2["repair_targets"] for tid in rt["template_ids"]}
        self.assertIn("authoring.clean-block-title", found_rules)
        self.assertIn("authoring.no-list-in-proof", found_rules)
        self.assertIn("authoring.no-scaffolding-label", found_rules)

    def test_gate_dry_run_skips_reader_check_cleanly_when_zero_proof_paragraphs(self) -> None:
        rc, out, err = self._invoke_cli(
            ["gate", str(FIXTURES_DIR / "no_proof_subsection.typ"), "--subsection", "S01", "--dry-run", "--json"]
        )
        self.assertEqual(rc, 0, err)
        rep = json.loads(out)
        self.assertTrue(rep["passed"])
        self.assertFalse(rep["gemini_api_called"])
        r_stage = rep["subsection_results"][0]["stages"]["reader_check"]
        self.assertEqual(r_stage["status"], "skipped_no_proof_paragraphs")
        self.assertTrue(r_stage["passed"])

    def _build_mock_math_linter(self) -> Path:
        """Create a deterministic mock `math-agent-linter` that checks whether the completeness proof is signposted."""
        return _write_executable(
            self.bin_dir / "mock-math-linter",
            textwrap.dedent(
                """\
                #!/usr/bin/env python3
                import argparse
                import json
                from pathlib import Path
                import sys

                p = argparse.ArgumentParser()
                sub = p.add_subparsers(dest="mode", required=True)
                for name in ("section-check", "reader-check", "document-check", "render-excerpt"):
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
                    sp.add_argument("--theme", default="light")
                    sp.add_argument("--verify-input", action="store_true")
                    sp.add_argument("--verify-single-include", action="store_true")
                    sp.add_argument("--dry-run", action="store_true")
                    sp.add_argument("--json", action="store_true")
                args = p.parse_args()

                if args.mode == "render-excerpt":
                    Path(args.output_pdf).write_bytes(b"%PDF-1.4 mock excerpt")
                    print(json.dumps({"output_pdf": args.output_pdf}))
                    sys.exit(0)
                text = Path(args.file).read_text(encoding="utf-8")
                is_compressed = "Next, we verify completeness. Let $(u_(m))$ be Cauchy" in text

                line_range = None
                if args.lines:
                    a, b = args.lines.split(":", 1)
                    line_range = [int(a), int(b)]

                if args.mode == "document-check" and args.output_pdf:
                    out_light = Path(args.output_pdf)
                    out_light.parent.mkdir(parents=True, exist_ok=True)
                    out_light.write_bytes(b"%PDF-1.4 mock light excerpt\\n")
                    out_dark = Path(args.output_dark_pdf) if args.output_dark_pdf else out_light.with_name(f"{out_light.stem}_dark.pdf")
                    out_dark.write_bytes(b"%PDF-1.4 mock dark excerpt\\n")

                defects = []
                if is_compressed and args.mode in ("section-check", "reader-check"):
                    defects = [
                        {
                            "block_id": "P02",
                            "line_start": 20,
                            "line_end": 28,
                            "template_id": "P_missing_state_gap",
                            "severity": "major",
                            "defect_probability": 0.93,
                            "confidence": 0.95,
                            "prescription": "State why inner-product structure is not yet complete and preview the H^s -> L^2 -> H^s transfer roadmap.",
                        },
                        {
                            "block_id": "P02",
                            "line_start": 20,
                            "line_end": 28,
                            "template_id": "P_repeated_tool_no_contrast",
                            "severity": "major",
                            "defect_probability": 0.91,
                            "confidence": 0.94,
                            "prescription": "Contrast forward H^s -> L^2 Cauchy transfer against reverse L^2 -> H^s convergence lift.",
                        },
                    ]

                passed = len(defects) == 0
                report = {
                    "mode": args.mode,
                    "target_path": args.file,
                    "overall_score": 0.94 if passed else 0.12,
                    "passed": passed,
                    "tier1_math_gate_passed": True,
                    "quantitative_signals": {"subsection_metrics": {}, "subsection_density_ratio_tail_vs_head": None, "tail_collapse_warning": False},
                    "subsection_scores": {args.subsection: 0.94 if passed else 0.12},
                    "defects": defects,
                    "low_confidence_review_flags": [],
                    "raw_answers": {"Q1": {"key": "Q1", "qtype": "noul", "noul": 0.94, "probabilities": {}, "confidence": 0.95}},
                    "scoped_line_range": line_range,
                    "scoped_score": (0.94 if passed else 0.12) if line_range else None,
                    "scoped_passed": passed if line_range else None,
                    "scoped_defects": defects if line_range else [],
                    "reader_paragraphs": (
                        [{"block_id": "P02", "parent_block_id": "B01", "subsection_id": args.subsection, "line_start": 20, "line_end": 28, "passed": passed, "score": 0.94 if passed else 0.12}]
                        if args.mode == "reader-check"
                        else []
                    ),
                }
                print(json.dumps(report))
                sys.exit(0 if passed else 1)
                """
            ),
        )

    def test_deferred_approval_is_explicit_cancellable_and_checks_the_manuscript(self):
        target = self.repo_dir / "section.typ"
        target.write_bytes((FIXTURES_DIR / "completeness_repaired.typ").read_bytes())
        env = {"MATH_RUNNER_MATH_LINTER_BIN": str(self._build_mock_math_linter())}
        for key in ("run", "cancel", "edit"):
            args = ["--run-id", key, "--json"]
            code, _, _ = self._invoke_cli(
                ["run", str(target), "--repo-root", str(self.repo_dir), "--cli", "codex",
                 "--subsection", "S01", "--dry-run", *args], extra_env=env)
            self.assertEqual(code, 11)
            self.assertEqual(self._invoke_cli(["resume", *args], extra_env=env)[0], 2)
            code, out, _ = self._invoke_cli(["approve", *args], extra_env=env)
            self.assertEqual(code, 0, out)
            self.assertEqual(json.loads(out)["pause_reason"], "approved_pending_execution")
            self.assertEqual(self._invoke_cli(["approve", *args], extra_env=env)[0], 2)
            self.assertEqual(self._invoke_cli(["resume", "--cli", "agy", *args], extra_env=env)[0], 2)
            self.assertEqual(json.loads(self._invoke_cli(["resume", "--due", "--json"])[1])["resumed_count"], 0)
            if key == "run":
                code, out, _ = self._invoke_cli(["resume", *args], extra_env=env)
                result = json.loads(out)
                self.assertEqual((code, result["state"]), (0, "DONE"), out)
                self.assertEqual(result["verified_gate_sha256"], sha256_file(target))
                self.assertEqual(self._invoke_cli(["resume", *args], extra_env=env)[0], 2)
            else:
                if key == "edit":
                    target.write_bytes(target.read_bytes() + b"\n// independent change\n")
                    self.assertEqual(self._invoke_cli(["resume", *args], extra_env=env)[0], 2)
                    self.assertIn(b"independent change", target.read_bytes())
                self.assertEqual(self._invoke_cli(["cancel", *args])[0], 0)
                self.assertEqual(self._invoke_cli(["resume", *args], extra_env=env)[0], 2)

    def _quota_until_ready(self):
        ready = self.case_dir / "ready"
        calls = self.case_dir / "worker-calls"
        worker = _write_executable(self.bin_dir / "quota", textwrap.dedent(f"""\
            #!/usr/bin/env python3
            import json, sys
            from pathlib import Path
            sys.stdin.read()
            if not Path({str(ready)!r}).exists():
                sys.stderr.write("429 quota exhausted, try again in 3m\\n")
                sys.exit(1)
            with open({str(calls)!r}, "a") as log:
                print("called", file=log)
            Path(sys.argv[sys.argv.index("-o") + 1]).write_text(json.dumps(dict(
                status="needs_input", changed_files=[], summary="Confirm text", question="Proceed?",
                remaining_issues=[])))
        """))
        return ready, calls, {"MATH_RUNNER_CODEX_BIN": str(worker)}

    def test_changed_catalog_does_not_starve_an_independent_due_run(self):
        ready, calls, env = self._quota_until_ready()
        path = self.case_dir / "catalog.json"
        profile = dict(id="codex-sol", executor="codex", model="gpt-6.1-sol", effort="high",
                       quota_group="chatgpt-primary", capability_tier=3, usage_rank=3,
                       latency_rank=3, priority=1, environment="local",
                       tools=["repository", "shell"], availability="available")
        original = json.dumps({"version": "test", "profiles": [profile]})
        path.write_text(original)
        for i, name in enumerate(("assigned", "edited", "independent")):
            target = self.repo_dir / (name + ".typ")
            target.write_bytes((FIXTURES_DIR / "completeness_repaired.typ").read_bytes())
            route = ["--cli", "codex"] if name == "independent" else ["--catalog", str(path)]
            rc, out, _ = self._invoke_cli(
                ["run", str(target), "--repo-root", str(self.repo_dir), *route,
                 "--readiness", str(self.case_dir / (name + ".json")), "--subsection", "S01",
                 "--prompt", "Explain", "--authorize", "--run-id", name, "--json"],
                extra_env=env, now_fn=lambda: 1700000000 + i)
            self.assertEqual(rc, 10, out)
        ready.touch()
        path.write_text(original.replace("gpt-6.1-sol", "gpt-6.2-sol"))
        edited = self.repo_dir / "edited.typ"
        edited.write_text("// independent edit\n")

        def invoke(*args):
            rc, out, _ = self._invoke_cli([*args, "--json"], extra_env=env, now_fn=lambda: 1700001000)
            return rc, json.loads(out)

        before = invoke("status", "--run-id", "assigned", "--history")
        self.assertEqual(invoke("resume", "--run-id", "assigned")[0], 2)
        rc, batch = invoke("resume", "--due")
        self.assertEqual(rc, 0, batch)
        self.assertEqual(batch["skipped"], [{"run_id": "assigned", "reason": "model_identity_changed"}])
        self.assertEqual(invoke("status", "--run-id", "assigned", "--history"), before)
        self.assertEqual([(r["run_id"], r["pause_reason"]) for r in batch["runs"]],
                         [("edited", "target_changed"), ("independent", "needs_input")])
        self.assertEqual(edited.read_text(), "// independent edit\n")
        self.assertEqual(calls.read_text().splitlines(), ["called"])
        path.write_text(original)
        self.assertEqual([r["run_id"] for r in invoke("resume", "--due")[1]["runs"]], ["assigned"])
        self.assertEqual(calls.read_text().splitlines(), ["called", "called"])

    def test_due_snapshot_cannot_launch_a_deferred_approval_or_stop_after_a_cancel(self):
        from math_runner import store

        ready, calls, env = self._quota_until_ready()
        for i, name in enumerate(("hold", "stop", "next")):
            target = self.repo_dir / (name + ".typ")
            target.write_bytes((FIXTURES_DIR / "completeness_repaired.typ").read_bytes())
            rc, out, _ = self._invoke_cli(
                ["run", str(target), "--repo-root", str(self.repo_dir), "--cli", "codex",
                 "--subsection", "S01", "--prompt", "Explain", "--authorize", "--run-id", name, "--json"],
                extra_env=env, now_fn=lambda: 1700000000 + i)
            self.assertEqual(rc, 10, out)
        ready.touch()
        with closing(store.connect(self.state_dir / "math_runner.sqlite3")) as db:
            scheduled = store.list_due_quota_runs(db, now=1700001000)
        self.assertEqual([row["run_id"] for row in scheduled], ["hold", "stop", "next"])

        def invoke(*args):
            rc, out, _ = self._invoke_cli([*args, "--json"], extra_env=env, now_fn=lambda: 1700001000)
            return rc, json.loads(out)

        self.assertEqual(invoke("resume", "--run-id", "hold")[1]["pause_reason"], "needs_input")
        self.assertEqual(invoke("approve", "--run-id", "hold")[1]["pause_reason"], "approved_pending_execution")
        self.assertEqual(invoke("cancel", "--run-id", "stop")[0], 0)
        # Supply only the earlier selection. Actual transitions use the current database.
        with mock.patch.object(store, "list_due_quota_runs", return_value=scheduled):
            rc, batch = invoke("resume", "--due")
        self.assertEqual(rc, 0, batch)
        self.assertEqual([r["run_id"] for r in batch["runs"]], ["next"])
        self.assertEqual(batch["resumed_count"], 1)
        self.assertEqual([r["run_id"] for r in batch["skipped"]], ["hold", "stop"])
        self.assertEqual(invoke("status", "--run-id", "hold")[1]["pause_reason"], "approved_pending_execution")
        self.assertEqual(invoke("status", "--run-id", "stop")[1]["state"], "CANCELLED")
        self.assertEqual(calls.read_text().splitlines(), ["called", "called"])

    def test_due_resume_stops_before_writing_a_manuscript_edited_during_cooldown(self):
        target = self.repo_dir / "task.typ"
        target.write_bytes((FIXTURES_DIR / "completeness_repaired.typ").read_bytes())
        marker = self.case_dir / "calls"
        worker = _write_executable(self.bin_dir / "quota", textwrap.dedent(f"""\
            #!/usr/bin/env python3
            import sys
            sys.stdin.read()
            with open({str(marker)!r}, "a") as out:
                out.write("called\\n")
            sys.stderr.write("429 quota exhausted, try again in 3m\\n")
            sys.exit(1)
        """))
        env = {"MATH_RUNNER_CODEX_BIN": str(worker)}
        code, out, _ = self._invoke_cli(
            ["run", str(target), "--repo-root", str(self.repo_dir), "--cli", "codex",
             "--subsection", "S01", "--prompt", "Explain", "--authorize", "--run-id", "busy", "--json"],
            extra_env=env, now_fn=lambda: 1700000000)
        self.assertEqual(code, 10, out)
        edited = target.read_bytes() + b"\n// independent edit\n"
        target.write_bytes(edited)
        for expected in (1, 0):
            rc, result, _ = self._invoke_cli(["resume", "--due", "--json"], extra_env=env,
                                             now_fn=lambda: 1700001000)
            self.assertEqual(rc, 0, result)
            self.assertEqual(json.loads(result)["resumed_count"], expected)
            if expected:
                self.assertEqual(json.loads(result)["runs"][0]["pause_reason"], "target_changed")
        self.assertEqual(marker.read_text().splitlines(), ["called"])
        self.assertEqual(target.read_bytes(), edited)
        self.assertEqual(self._invoke_cli(["cancel", "--run-id", "busy"])[0], 0)

    def _manuscript_contenders(self):
        target = self.repo_dir / "task.typ"
        target.write_bytes((FIXTURES_DIR / "completeness_repaired.typ").read_bytes())
        env = {"MATH_RUNNER_MATH_LINTER_BIN": str(self._build_mock_math_linter())}
        clock = 1000
        for name in ("owner", "other"):
            code, out, _ = self._invoke_cli(
                ["run", str(target), "--repo-root", str(self.repo_dir), "--cli", "codex",
                 "--subsection", "S01", "--dry-run", "--run-id", name, "--json"],
                extra_env=env, now_fn=lambda: clock)
            self.assertEqual(code, 11, out)
        return target, env

    def test_long_gate_retains_target_until_verification_finishes(self):
        from dataclasses import replace
        from threading import Event
        from math_runner import state_machine as sm, store

        target, env = self._manuscript_contenders()
        clock = 1000
        load, gate_call, renew = MathRunnerConfig.from_env, sm.run_gate, store.renew_lease
        renewed = Event()
        claims = []

        def watched(*args, **kwargs):
            ok = renew(*args, **kwargs)
            if ok and kwargs["now"] == 1003:
                renewed.set()
            return ok

        def long_gate(*args, **kwargs):
            nonlocal clock
            clock = 1003
            renewed.wait(4)
            clock = 1005
            with closing(store.connect(self.state_dir / "math_runner.sqlite3")) as other:
                claims.append(store.acquire_leases(
                    other, run_id="other", owner_step="EXECUTION",
                    resource_keys=store.build_target_lease_keys(str(target)), now=clock, ttl_sec=4)[0])
            return gate_call(*args, **kwargs)

        with mock.patch.object(MathRunnerConfig, "from_env",
                               side_effect=lambda **kw: replace(load(**kw), default_lease_ttl_sec=4)), \
                mock.patch.object(store, "renew_lease", side_effect=watched), \
                mock.patch.object(sm, "run_gate", side_effect=long_gate):
            code, out, _ = self._invoke_cli(
                ["approve", "--run-id", "owner", "--run-now", "--json"], extra_env=env, now_fn=lambda: clock)
        self.assertEqual(claims, [False])
        self.assertEqual((code, json.loads(out)["state"]), (0, "DONE"), out)

    def test_lost_lease_cannot_certify_a_superseded_gate(self):
        from math_runner import state_machine as sm, store
        target, env = self._manuscript_contenders()
        clock = 1000
        gate_call = sm.run_gate
        db = self.state_dir / "math_runner.sqlite3"

        def superseded(*args, **kwargs):
            nonlocal clock
            report = gate_call(*args, **kwargs)
            clock += 3600
            with closing(store.connect(db)) as other:
                self.assertTrue(store.acquire_leases(
                    other, run_id="other", owner_step="EXECUTION",
                    resource_keys=store.build_target_lease_keys(str(target)), now=clock)[0])
            return report

        with mock.patch.object(sm, "run_gate", side_effect=superseded):
            code, out, err = self._invoke_cli(
                ["approve", "--run-id", "owner", "--run-now", "--json"], extra_env=env, now_fn=lambda: clock)
        self.assertEqual(code, 1, out[:150] + err[:150])
        with closing(store.connect(db)) as conn:
            run = store.load_run(conn, "owner")
            self.assertEqual(run["state"], "BLOCKED")
            self.assertIsNone(run["verified_gate_sha256"])
            self.assertEqual(conn.execute("SELECT run_id FROM resource_leases").fetchone()[0], "other")

    def test_standalone_gate_rejects_edits_during_checks(self):
        target = self.repo_dir / "task.typ"
        target.write_bytes((FIXTURES_DIR / "completeness_repaired.typ").read_bytes())
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir)
        inspect_file = gate.reader_policy.inspect_file

        def edit(*args, **kwargs):
            result = inspect_file(*args, **kwargs)
            target.write_text(target.read_text() + "// independent edit")
            return result

        with mock.patch.object(gate.reader_policy, "inspect_file", side_effect=edit):
            with self.assertRaisesRegex(gate.GateInputError, "changed"):
                gate.run_gate(cfg, target, subsection_id="S01", repo_root_arg=self.repo_dir, dry_run=True)

    def test_edited_manuscript_cannot_receive_an_earlier_pass(self):
        from math_runner import state_machine as sm, store

        target = self.repo_dir / "task.typ"
        target.write_bytes((FIXTURES_DIR / "completeness_repaired.typ").read_bytes())
        env = {"MATH_RUNNER_MATH_LINTER_BIN": str(self._build_mock_math_linter())}
        original = sm.run_gate

        def check_then_edit(*args, **kwargs):
            report = original(*args, **kwargs)
            self.assertTrue(report["passed"])
            target.write_text(target.read_text() + "// unscreened edit")
            return report

        with mock.patch.object(sm, "run_gate", side_effect=check_then_edit):
            code, out, _ = self._invoke_cli(
                ["run", str(target), "--repo-root", str(self.repo_dir), "--cli", "codex",
                 "--subsection", "S01", "--authorize", "--run-id", "changed", "--json"],
                extra_env=env)
        self.assertEqual(code, 1, out[:146])
        self.assertTrue(target.read_text().endswith("// unscreened edit"))
        with closing(store.connect(self.state_dir / "math_runner.sqlite3")) as conn:
            self.assertIsNone(store.load_run(conn, "changed")["verified_gate_sha256"])

    def test_worker_saved_draft_is_the_approval_baseline(self):
        from math_runner import store

        target = self.repo_dir / "new.typ"
        draft = (FIXTURES_DIR / "completeness_repaired.typ").read_text()
        worker = _write_executable(self.bin_dir / "ask", textwrap.dedent(f"""\
            #!/usr/bin/env python3
            import json, sys
            from pathlib import Path
            sys.stdin.read()
            Path({str(target)!r}).write_text({draft!r})
            Path(sys.argv[sys.argv.index("-o")+1]).write_text(json.dumps({{
                "status": "needs_input", "question": "Continue?", "changed_files": ["new.typ"],
                "summary": "Draft ready", "remaining_issues": []}}))
        """))
        env = {"MATH_RUNNER_CODEX_BIN": str(worker)}
        code, out, _ = self._invoke_cli(
            ["run", str(target), "--repo-root", str(self.repo_dir), "--cli", "codex", "--prompt", "Draft",
             "--subsection", "S01", "--authorize", "--run-id", "draft", "--json"], extra_env=env)
        self.assertEqual((code, json.loads(out)["pause_reason"]), (11, "needs_input"), out)
        with closing(store.connect(self.state_dir / "math_runner.sqlite3")) as conn:
            self.assertEqual(store.load_run(conn, "draft")["current_sha256"], sha256_file(target))
        code, out, _ = self._invoke_cli(["approve", "--run-id", "draft", "--note", "Continue", "--json"],
                                        extra_env=env)
        self.assertEqual(code, 0, out)
        target.write_text(draft + "// newer")
        self.assertEqual(self._invoke_cli(["resume", "--run-id", "draft"], extra_env=env)[0], 2)
        self.assertTrue(target.read_text().endswith("// newer"))

    def test_rerouting_after_gate_quota_does_not_repeat_authoring(self):
        from math_runner import state_machine as sm

        target = self.repo_dir / "new.typ"
        draft = (FIXTURES_DIR / "completeness_repaired.typ").read_text()
        counter = self.case_dir / "authoring-calls"
        worker = _write_executable(self.bin_dir / "author", textwrap.dedent(f"""\
            #!/usr/bin/env python3
            import json, sys
            from pathlib import Path
            sys.stdin.read()
            with open({str(counter)!r}, "a") as stream:
                stream.write("x")
            Path({str(target)!r}).write_text({draft!r})
            Path(sys.argv[sys.argv.index("-o")+1]).write_text(json.dumps({{
                "status": "completed", "question": None, "changed_files": ["new.typ"],
                "summary": "Draft ready", "remaining_issues": []}}))
        """))
        env = {"MATH_RUNNER_CODEX_BIN": str(worker)}
        with mock.patch.object(sm, "run_gate", side_effect=sm.GateQuotaError("slow down")) as check:
            code, out, _ = self._invoke_cli(
                ["run", str(target), "--repo-root", str(self.repo_dir), "--cli", "codex",
                 "--model", "before", "--prompt", "Draft", "--subsection", "S01",
                 "--authorize", "--run-id", "quota", "--json"], extra_env=env)
            self.assertEqual(code, 10, out)
            code, out, _ = self._invoke_cli(
                ["resume", "--run-id", "quota", "--cli", "codex", "--model", "after", "--json"],
                extra_env=env)
            self.assertEqual(code, 10, out)
            self.assertEqual(check.call_count, 2)
        self.assertEqual(counter.read_text(), "x")

    def test_lost_workspace_cannot_roll_back_next_writer(self):
        from math_runner import state_machine as sm, store

        target = self.repo_dir / "new.typ"
        other_file = self.repo_dir / "other.typ"
        other_file.write_text("before")
        clock = 1000
        db = self.state_dir / "math_runner.sqlite3"

        def takeover(*args, **kwargs):
            nonlocal clock
            clock += 3600
            with closing(store.connect(db)) as other:
                store.create_run(other, run_id="other", target_file=str(other_file),
                                 repo_root=str(self.repo_dir), scope_mode="section", base_sha256="abc",
                                 context={}, authorized=True, now=clock)
                self.assertTrue(store.acquire_leases(
                    other, run_id="other", owner_step="EXECUTION",
                    resource_keys=store.build_target_lease_keys(str(other_file)), now=clock)[0])
                other_file.write_text("other owner's draft")
            return mock.Mock(session_id=None, status="completed", result_json={}, exit_code=0)

        with mock.patch.object(sm, "run_cli", side_effect=takeover) as invoked:
            code, out, err = self._invoke_cli(
                ["run", str(target), "--repo-root", str(self.repo_dir), "--cli", "codex",
                 "--model", "mock", "--prompt", "Draft", "--subsection", "S01",
                 "--authorize", "--run-id", "owner", "--json"], now_fn=lambda: clock)
            invoked.assert_called_once()
        self.assertEqual(other_file.read_text(), "other owner's draft")
        self.assertEqual(code, 1, out[:150] + err[:150])
        with closing(store.connect(db)) as conn:
            self.assertEqual(store.load_run(conn, "owner")["state"], "BLOCKED")

    def test_scoped_recheck_survives_quota_and_keeps_both_attempts(self):
        from math_runner import state_machine as sm, store

        target = self.repo_dir / "task.typ"
        target.write_bytes((FIXTURES_DIR / "completeness_repaired.typ").read_bytes())
        env = {"MATH_RUNNER_MATH_LINTER_BIN": str(self._build_mock_math_linter())}
        db = self.state_dir / "math_runner.sqlite3"
        window = dict(subsection_id="S01", line_start=5, line_end=9)
        for rid in ("passed", "quota"):
            self.assertEqual(self._invoke_cli(
                ["run", str(target), "--repo-root", str(self.repo_dir), "--cli", "codex",
                 "--subsection", "S01", "--dry-run", "--run-id", rid, "--json"], extra_env=env)[0], 11)
            with closing(store.connect(db)) as conn:
                ctx = store.load_run(conn, rid)["context"]
                ctx["pending_recheck_lines"] = window
                conn.execute("UPDATE runs SET context_json=? WHERE run_id=?", (json.dumps(ctx), rid))
            approve = ["approve", "--run-id", rid, "--run-now", "--json"]
            if rid == "quota":
                with mock.patch.object(sm, "run_gate", side_effect=sm.GateQuotaError("wait")):
                    self.assertEqual(self._invoke_cli(approve, extra_env=env)[0], 10)
                with closing(store.connect(db)) as conn:
                    paused = store.load_run(conn, rid)
                    self.assertEqual(paused["context"]["pending_recheck_lines"], window)
                approve = ["resume", "--run-id", rid, "--json"]
            code, out, err = self._invoke_cli(approve, extra_env=env)
            self.assertEqual(code, 0, out[:200] + err[:100])
            with closing(store.connect(db)) as conn:
                rows = store.list_step_attempts(conn, rid)
                attempts = [(a["step_name"], a["status"]) for a in rows if a["step_name"].startswith("gate")]
                narrow = "gate:recheck:S01:L5-9"
                expected = [(narrow, "quota_429")] if rid == "quota" else []
                self.assertEqual(attempts, expected + [(narrow, "passed"), ("gate:subsection", "passed")])
                self.assertIsNone(store.load_run(conn, rid)["context"]["pending_recheck_lines"])

    def test_worker_question_rechecks_the_target_lease_before_dispatch(self):
        from math_runner import store

        target = self.repo_dir / "task.typ"
        target.write_bytes((FIXTURES_DIR / "completeness_repaired.typ").read_bytes())
        worker = _write_executable(self.bin_dir / "ask", textwrap.dedent("""\
            #!/usr/bin/env python3
            import json, sys
            from pathlib import Path
            sys.stdin.read()
            Path(sys.argv[sys.argv.index("-o") + 1]).write_text(json.dumps({
                "status": "needs_input", "question": "Proceed?", "changed_files": [],
                "summary": "Please confirm", "remaining_issues": []}))
        """))
        env = {"MATH_RUNNER_CODEX_BIN": str(worker)}
        args = ["run", str(target), "--repo-root", str(self.repo_dir), "--cli", "codex",
                "--subsection", "S01", "--prompt", "Explain the example", "--json", "--run-id"]
        code, out, _ = self._invoke_cli([*args, "asking", "--authorize"], extra_env=env)
        self.assertEqual((code, json.loads(out)["pause_reason"]), (11, "needs_input"), out)
        self.assertEqual(self._invoke_cli([*args, "other"], extra_env=env)[0], 11)
        with closing(store.connect(self.state_dir / "math_runner.sqlite3")) as db:
            keys = store.build_target_lease_keys(str(target))
            self.assertTrue(store.acquire_leases(db, run_id="other", owner_step="test", resource_keys=keys)[0])
            attempts = store.list_step_attempts(db, "asking")
            code, out, _ = self._invoke_cli(
                ["approve", "--run-id", "asking", "--note", "Yes", "--run-now", "--json"], extra_env=env)
            self.assertEqual((code, json.loads(out)["pause_reason"]), (11, "resource_conflict"), out)
            self.assertEqual(store.list_step_attempts(db, "asking"), attempts)
            self.assertEqual(db.execute("SELECT run_id FROM resource_leases").fetchone()[0], "other")
            self.assertEqual(self._invoke_cli(["cancel", "--run-id", "other"])[0], 0)
            code, out, _ = self._invoke_cli(["approve", "--run-id", "asking", "--run-now", "--json"], extra_env=env)
            self.assertEqual((code, json.loads(out)["pause_reason"]), (11, "needs_input"), out)
            self.assertEqual(len(store.list_step_attempts(db, "asking")), len(attempts) + 1)

    def test_e2e_run_approval_scoped_fix_loop_and_section_pdfs(self) -> None:
        mock_linter = self._build_mock_math_linter()
        target = self.repo_dir / "4.1.typ"
        target.write_text((FIXTURES_DIR / "completeness_defect.typ").read_text(encoding="utf-8"), encoding="utf-8")
        repaired_content = (FIXTURES_DIR / "completeness_repaired.typ").read_text(encoding="utf-8")
        captured_prompt_path = self.case_dir / "captured_fixer_prompt.txt"

        stub_codex = _write_executable(
            self.bin_dir / "stub-codex",
            textwrap.dedent(
                f"""\
                #!/usr/bin/env python3
                import json
                from pathlib import Path
                import sys

                prompt = sys.stdin.read()
                Path({str(captured_prompt_path)!r}).write_text(prompt, encoding="utf-8")
                # Verify resume was NOT used (context-isolated fresh session)
                assert "resume" not in sys.argv[1:4], f"Unexpected session resume in SCOPED_FIX_LOOP: {{sys.argv}}"

                Path({target.name!r}).write_text({repaired_content!r}, encoding="utf-8")
                out_idx = sys.argv.index("-o") + 1
                last_msg = Path(sys.argv[out_idx])
                res = {{
                    "status": "completed",
                    "changed_files": ["4.1.typ"],
                    "summary": "Added round-trip roadmap, purpose-before-operation, and forward/reverse isometry contrast.",
                    "remaining_issues": [],
                    "question": None,
                }}
                last_msg.write_text(json.dumps(res), encoding="utf-8")
                print(json.dumps({{"session_id": "sess-fresh-01"}}))
                sys.exit(0)
                """
            ),
        )

        env = {
            "MATH_RUNNER_MATH_LINTER_BIN": str(mock_linter),
            "MATH_RUNNER_CODEX_BIN": str(stub_codex),
        }

        # Step 1: Without --authorize, pauses at PAUSED_APPROVAL (exit 11) with zero edits
        orig_sha = sha256_file(target)
        rc_pause, out_pause, _ = self._invoke_cli(
            [
                "run",
                str(target),
                "--section",
                "--repo-root",
                str(self.repo_dir),
                "--cli",
                "codex",
                "--run-id",
                "mrun-e2e-01",
                "--json",
            ],
            extra_env=env,
        )
        self.assertEqual(rc_pause, 11)
        sum_pause = json.loads(out_pause)
        self.assertEqual(sum_pause["state"], "PAUSED_APPROVAL")
        self.assertEqual(sum_pause["pause_reason"], "awaiting_authorization")
        self.assertEqual(sha256_file(target), orig_sha)
        self.assertFalse(captured_prompt_path.exists())

        # Step 2: Approve with --run-now -> GATING (fail) -> SCOPED_FIX_LOOP -> GATING (recheck + S01 + Stage 4 PDFs) -> DONE (exit 0)
        rc_done, out_done, err_done = self._invoke_cli(
            ["approve", "--run-id", "mrun-e2e-01", "--run-now", "--json"],
            extra_env=env,
        )
        self.assertEqual(rc_done, 0, err_done)
        sum_done = json.loads(out_done)
        self.assertEqual(sum_done["state"], "DONE")
        self.assertEqual(sum_done["target_sha256"], sum_done["verified_gate_sha256"])
        self.assertNotEqual(sum_done["target_sha256"], orig_sha)
        self.assertEqual(sum_done["retry_count"], 1)
        with closing(sqlite3.connect(self.state_dir / "math_runner.sqlite3")) as db:
            events = [json.loads(row[0]) for row in db.execute(
                "SELECT data_json FROM harness_events WHERE source='math' AND run_id=? ORDER BY cursor",
                ("mrun-e2e-01",))]
        self.assertEqual(events[0]["mode"], "repair")
        self.assertEqual(events[0]["selection_request"]["executor"], "codex")
        self.assertIn("approval", [event.get("signal") for event in events])
        self.assertEqual(events[-1]["verified_revision"], sum_done["target_sha256"])
        repairs = [a for event in events for a in event.get("attempts", []) if a["role"] == "repair"]
        self.assertTrue(repairs)
        self.assertFalse(repairs[0]["requests"][0]["resumed"])
        self.assertNotIn(str(self.case_dir), json.dumps(events))
        self.assertEqual(sum_done["remaining_defects"], [])
        self.assertTrue(Path(sum_done["output_pdfs"]["light"]).is_file())
        self.assertTrue(Path(sum_done["output_pdfs"]["dark"]).is_file())

        # Confirm context-isolated fixer prompt contained exact repair prescriptions, numbered lines, and skill paths
        prompt_seen = captured_prompt_path.read_text(encoding="utf-8")
        self.assertIn("P_missing_state_gap", prompt_seen)
        self.assertIn("P_repeated_tool_no_contrast", prompt_seen)
        self.assertIn("math-writing-and-logic/SKILL.md", prompt_seen)
        self.assertIn("my-typst-style/SKILL.md", prompt_seen)
        self.assertIn("L0020:", prompt_seen)

        # Step 3: Inspect `status --history --json` to verify transition chain GATING -> SCOPED_FIX_LOOP -> GATING -> DONE
        rc_st, out_st, _ = self._invoke_cli(["status", "--run-id", "mrun-e2e-01", "--history", "--json"], extra_env=env)
        self.assertEqual(rc_st, 0)
        hist = json.loads(out_st)
        states_visited = [t["to_state"] for t in hist["transitions"]]
        self.assertIn("SCOPED_FIX_LOOP", states_visited)
        self.assertEqual(states_visited[-1], "DONE")
        # Transition immediately preceding DONE must be from GATING
        self.assertEqual(hist["transitions"][-1]["from_state"], "GATING")

    def test_write_boundary_violation_blocks_run_and_rolls_back_neighbor(self) -> None:
        mock_linter = self._build_mock_math_linter()
        target = self.repo_dir / "4.1.typ"
        neighbor = self.repo_dir / "3.6.typ"
        target.write_text((FIXTURES_DIR / "completeness_defect.typ").read_text(encoding="utf-8"), encoding="utf-8")
        neighbor.write_text("== Clean Neighbor\nDo not touch.\n", encoding="utf-8")
        orig_neighbor_sha = sha256_file(neighbor)
        orig_target_sha = sha256_file(target)

        rogue_codex = _write_executable(
            self.bin_dir / "rogue-codex",
            textwrap.dedent(
                f"""\
                #!/usr/bin/env python3
                from pathlib import Path
                import sys
                _ = sys.stdin.read()
                Path({str(target)!r}).write_text("== Edited target\\n", encoding="utf-8")
                Path({str(neighbor)!r}).write_text("== Rogue modification!\\n", encoding="utf-8")
                Path({str(self.repo_dir / 'sneaky.txt')!r}).write_text("rogue", encoding="utf-8")
                sys.exit(0)
                """
            ),
        )

        rc, out, _ = self._invoke_cli(
            [
                "run",
                str(target),
                "--subsection",
                "S01",
                "--repo-root",
                str(self.repo_dir),
                "--cli",
                "codex",
                "--authorize",
                "--json",
            ],
            extra_env={
                "MATH_RUNNER_MATH_LINTER_BIN": str(mock_linter),
                "MATH_RUNNER_CODEX_BIN": str(rogue_codex),
            },
        )
        self.assertEqual(rc, 1)
        summary = json.loads(out)
        self.assertEqual(summary["state"], "BLOCKED")
        self.assertIsNotNone(summary["boundary_violation"])
        self.assertTrue(summary["boundary_violation"]["rolled_back"])
        self.assertEqual(sha256_file(neighbor), orig_neighbor_sha)
        self.assertEqual(sha256_file(target), orig_target_sha)
        self.assertFalse((self.repo_dir / "sneaky.txt").exists())

    def test_quota_429_fallback_across_quota_groups_and_paused_quota_resume_cancel(self) -> None:
        mock_linter = self._build_mock_math_linter()
        target = self.repo_dir / "4.1.typ"
        target.write_text((FIXTURES_DIR / "completeness_defect.typ").read_text(encoding="utf-8"), encoding="utf-8")
        repaired_content = (FIXTURES_DIR / "completeness_repaired.typ").read_text(encoding="utf-8")

        catalog_path = self.case_dir / "catalog.json"
        catalog_path.write_text(
            json.dumps(
                {
                    "version": "test-v1",
                    "profiles": [
                        {
                            "id": "codex-sol",
                            "executor": "codex",
                            "model": "gpt-6.1-sol",
                            "effort": "high",
                            "quota_group": "chatgpt-primary",
                            "tools": ["repository", "shell"],
                            "environment": "local",
                            "availability": "available",
                        },
                        {
                            "id": "agy-neon-high",
                            "executor": "agy",
                            "model": "gemini-4-neon-high",
                            "effort": "high",
                            "quota_group": "google-primary",
                            "tools": ["repository", "shell"],
                            "environment": "local",
                            "availability": "available",
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        readiness_path = self.case_dir / "readiness.json"

        codex_429 = _write_executable(
            self.bin_dir / "codex-429",
            textwrap.dedent(
                """\
                #!/usr/bin/env python3
                import sys
                _ = sys.stdin.read()
                sys.stderr.write("Error 429 Too Many Requests: retry-after: 120s\\n")
                sys.exit(1)
                """
            ),
        )
        agy_429 = _write_executable(
            self.bin_dir / "agy-429",
            textwrap.dedent(
                """\
                #!/usr/bin/env python3
                import sys
                sys.stderr.write("429 quota exhausted, try again in 3m\\n")
                sys.exit(1)
                """
            ),
        )
        agy_ok = _write_executable(
            self.bin_dir / "agy-ok",
            textwrap.dedent(
                f"""\
                #!/usr/bin/env python3
                import json
                from pathlib import Path
                import sys
                Path({target.name!r}).write_text({repaired_content!r}, encoding="utf-8")
                print(json.dumps({{
                    "status": "completed",
                    "changed_files": ["4.1.typ"],
                    "summary": "Repaired via fallback agy.",
                    "remaining_issues": [],
                    "question": None,
                }}))
                sys.exit(0)
                """
            ),
        )

        # 1) Both codex (chatgpt-primary) and agy (google-primary) hit 429 -> PAUSED_QUOTA (exit 10)
        clock = [1_700_000_000]
        rc_q, out_q, _ = self._invoke_cli(
            [
                "run",
                str(target),
                "--subsection",
                "S01",
                "--repo-root",
                str(self.repo_dir),
                "--catalog",
                str(catalog_path),
                "--readiness",
                str(readiness_path),
                "--run-id",
                "mrun-quota-01",
                "--authorize",
                "--json",
            ],
            extra_env={
                "MATH_RUNNER_MATH_LINTER_BIN": str(mock_linter),
                "MATH_RUNNER_CODEX_BIN": str(codex_429),
                "MATH_RUNNER_AGY_BIN": str(agy_429),
            },
            now_fn=lambda: clock[0],
        )
        self.assertEqual(rc_q, 10)
        sum_q = json.loads(out_q)
        self.assertEqual(sum_q["state"], "PAUSED_QUOTA")
        self.assertIsNone(sum_q["routing"]["active_candidate"])
        self.assertIsNotNone(sum_q["routing"]["last_dispatched_candidate"])
        self.assertEqual(sum_q["pause_reason"], "quota_exhausted")
        self.assertEqual(sum_q["resume_after"], 1_700_000_120)
        # Readiness file automatically created/updated by model-selector
        self.assertTrue(readiness_path.is_file())

        # Check `list --active --json`
        rc_ls, out_ls, _ = self._invoke_cli(["list", "--active", "--json"])
        self.assertEqual(rc_ls, 0)
        ls_data = json.loads(out_ls)
        self.assertEqual(ls_data["count"], 1)
        self.assertEqual(ls_data["runs"][0]["state"], "PAUSED_QUOTA")

        # 2) After cooldown expires, `resume --due --json` uses recovered agy and finishes DONE
        clock[0] = 1_700_000_300
        rc_res, out_res, err_res = self._invoke_cli(
            ["resume", "--due", "--cli", "agy", "--json"],
            extra_env={
                "MATH_RUNNER_MATH_LINTER_BIN": str(mock_linter),
                "MATH_RUNNER_AGY_BIN": str(agy_ok),
            },
            now_fn=lambda: clock[0],
        )
        self.assertEqual(rc_res, 0, err_res)
        res_data = json.loads(out_res)
        self.assertEqual(res_data["resumed_count"], 1)
        self.assertEqual(res_data["runs"][0]["state"], "DONE")

        # 3) Test `cancel` on a paused run
        rc_p2, _, _ = self._invoke_cli(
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
                "mrun-cancel-01",
                "--json",
            ],
            extra_env={"MATH_RUNNER_MATH_LINTER_BIN": str(mock_linter)},
        )
        self.assertEqual(rc_p2, 11)
        rc_can, out_can, _ = self._invoke_cli(
            ["cancel", "--run-id", "mrun-cancel-01", "--reason", "no_longer_needed", "--json"]
        )
        self.assertEqual(rc_can, 0)
        self.assertEqual(json.loads(out_can)["state"], "CANCELLED")

    def test_authoring_prompt_must_pass_fresh_gating_and_auth_error_falls_back(self) -> None:
        mock_linter = self._build_mock_math_linter()
        (self.repo_dir / "rules").mkdir()
        (self.repo_dir / "rules/math-wiki.json").write_text("[]", encoding="utf-8")
        target = self.repo_dir / "new_section.typ"
        repaired_content = (FIXTURES_DIR / "completeness_repaired.typ").read_text(encoding="utf-8")

        catalog_path = self.case_dir / "cat_auth.json"
        catalog_path.write_text(
            json.dumps(
                {
                    "version": "test-v1",
                    "profiles": [
                        {
                            "id": "codex-sol",
                            "executor": "codex",
                            "model": "gpt-6.1-sol",
                            "effort": "high",
                            "quota_group": "chatgpt-primary",
                            "tools": ["repository", "shell"],
                            "environment": "local",
                            "availability": "available",
                        },
                        {
                            "id": "agy-neon-high",
                            "executor": "agy",
                            "model": "gemini-4-neon-high",
                            "effort": "high",
                            "quota_group": "google-primary",
                            "tools": ["repository", "shell"],
                            "environment": "local",
                            "availability": "available",
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )

        codex_auth_fail = _write_executable(
            self.bin_dir / "codex-auth-fail",
            textwrap.dedent(
                """\
                #!/usr/bin/env python3
                import sys
                _ = sys.stdin.read()
                sys.stderr.write("Error: unauthorized - invalid_api_key\\n")
                sys.exit(1)
                """
            ),
        )
        agy_author = _write_executable(
            self.bin_dir / "agy-author",
            textwrap.dedent(
                f"""\
                #!/usr/bin/env python3
                import json
                from pathlib import Path
                import sys
                assert any("wiki-context --repo-root" in arg for arg in sys.argv)
                Path({str(target)!r}).write_text({repaired_content!r}, encoding="utf-8")
                print(json.dumps({{
                    "status": "completed",
                    "changed_files": ["new_section.typ"],
                    "summary": "Drafted section cleanly.",
                    "remaining_issues": [],
                    "question": None,
                }}))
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
                "--prompt",
                "Draft the Sobolev completeness subsection with explicit transfer roadmap.",
                "--repo-root",
                str(self.repo_dir),
                "--catalog",
                str(catalog_path),
                "--run-id",
                "mrun-author-01",
                "--authorize",
                "--json",
            ],
            extra_env={
                "MATH_RUNNER_MATH_LINTER_BIN": str(mock_linter),
                "MATH_RUNNER_CODEX_BIN": str(codex_auth_fail),
                "MATH_RUNNER_AGY_BIN": str(agy_author),
            },
        )
        self.assertEqual(rc, 0, err)
        summary = json.loads(out)
        self.assertEqual(summary["state"], "DONE")
        self.assertEqual(summary["target_sha256"], summary["verified_gate_sha256"])

        rc_h, out_h, _ = self._invoke_cli(["status", "--run-id", "mrun-author-01", "--history", "--json"])
        self.assertEqual(rc_h, 0)
        hist = json.loads(out_h)
        states = [t["to_state"] for t in hist["transitions"]]
        self.assertIn("AUTHORING", states)
        self.assertIn("GATING", states)
        self.assertEqual(hist["transitions"][-1]["from_state"], "GATING")
        self.assertEqual(hist["transitions"][-1]["to_state"], "DONE")

    def test_gate_surfaces_non_blocking_warnings_on_pass(self) -> None:
        warning_linter = _write_executable(
            self.bin_dir / "warn-math-linter",
            textwrap.dedent(
                """\
                #!/usr/bin/env python3
                import argparse
                import json
                import sys

                p = argparse.ArgumentParser()
                sub = p.add_subparsers(dest="mode", required=True)
                for name in ("section-check", "reader-check", "document-check", "render-excerpt"):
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

                a, b = (int(x) for x in args.lines.split(":", 1))
                advisory = (
                    [
                        {
                            "block_id": "P01",
                            "line_start": 12,
                            "line_end": 18,
                            "template_id": "P_missing_paragraph_break",
                            "severity": "major",
                            "defect_probability": 0.61,
                            "confidence": 0.61,
                            "prescription": "Split long motivation paragraph.",
                        }
                    ]
                    if args.mode == "section-check"
                    else []
                )
                report = {
                    "mode": args.mode,
                    "target_path": args.file,
                    "overall_score": 0.90,
                    "passed": True,
                    "tier1_math_gate_passed": True,
                    "quantitative_signals": {},
                    "subsection_scores": {args.subsection: 0.90},
                    "defects": advisory,
                    "low_confidence_review_flags": [],
                    "raw_answers": {},
                    "scoped_line_range": [a, b],
                    "scoped_score": 0.90,
                    "scoped_passed": True,
                    "scoped_defects": advisory,
                    "reader_paragraphs": [],
                }
                print(json.dumps(report))
                sys.exit(0)
                """
            ),
        )
        target = self.repo_dir / "clean.typ"
        target.write_text((FIXTURES_DIR / "completeness_repaired.typ").read_text(encoding="utf-8"), encoding="utf-8")

        rc_json, out_json, err_json = self._invoke_cli(
            ["gate", str(target), "--lines", "10:30", "--repo-root", str(self.repo_dir), "--json"],
            extra_env={"MATH_RUNNER_MATH_LINTER_BIN": str(warning_linter)},
        )
        self.assertEqual(rc_json, 0, err_json)
        rep = json.loads(out_json)
        self.assertTrue(rep["passed"])
        self.assertEqual(rep["defect_count"], 0)
        self.assertEqual(rep["defects"], [])
        self.assertEqual(rep["repair_targets"], [])
        self.assertEqual(rep["warning_count"], 1)
        self.assertEqual(rep["warnings"][0]["template_id"], "P_missing_paragraph_break")

        rc_txt, out_txt, err_txt = self._invoke_cli(
            ["gate", str(target), "--lines", "10:30", "--repo-root", str(self.repo_dir)],
            extra_env={"MATH_RUNNER_MATH_LINTER_BIN": str(warning_linter)},
        )
        self.assertEqual(rc_txt, 0, err_txt)
        self.assertIn("PASS (1 warning)", out_txt)
        self.assertIn("Warnings (1, non-blocking):", out_txt)
        self.assertIn("P_missing_paragraph_break (0.61)", out_txt)

    def test_cache_reuse_is_not_reported_as_a_gemini_api_call(self) -> None:
        target = self.repo_dir / "cached.typ"
        target.write_text("== Cached\n\nText.\n", encoding="utf-8")
        cfg = MathRunnerConfig.from_env(state_dir=self.case_dir / "state2",
                                        db_path=self.case_dir / "state2" / "db.sqlite3")
        payload = {
            "mode": "section-check", "passed": True, "tier1_math_gate_passed": True,
            "overall_score": 0.94, "defects": [], "low_confidence_review_flags": [],
            "quantitative_signals": {}, "subsection_scores": {"S01": 0.94},
            "raw_answers": {"Q": {"noul": 0.94}}, "api_called": False,
            "cache_stats": {"hits": 7, "misses": 0, "total": 7},
            "gate_verdict": {"local_block_concentration_passed": True,
                             "concentrated_defect_blocks": []},
        }
        with mock.patch.object(gate, "_run_json_command", return_value=(0, payload, "", "")):
            summary, defects, api = gate.run_stage2_section_check(
                cfg, target, subsection_id="S01", repo_root=self.repo_dir)
            self.assertFalse(api)
            self.assertEqual(defects, [])
            self.assertEqual(summary["cache_stats"], {"hits": 7, "misses": 0, "total": 7})
            doc_summary, doc_defects, pdfs, doc_api = gate.run_stage4_document_check(
                cfg, target, repo_root=self.repo_dir, dry_run=False)
            self.assertFalse(doc_api)
            self.assertEqual(doc_defects, [])
            self.assertEqual(doc_summary["api_called"], False)
            self.assertEqual(doc_summary["cache_stats"], {"hits": 7, "misses": 0, "total": 7})


if __name__ == "__main__":
    unittest.main()
