import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from runner_test_case import IsolatedRunnerTestCase
from contextlib import closing, redirect_stdout

from omb_runner import cli as runner_cli
from omb_runner import dashboard
from omb_runner.config import RunnerConfig
from omb_runner import store


class DashboardTests(IsolatedRunnerTestCase):
    def _seed_db(self, root: Path) -> tuple[Path, Path]:
        sdir = root / "rstate"
        db_path = sdir / "runner.sqlite3"
        with closing(store.connect(db_path)) as conn:
            # 1. Active VERIFYING run
            ctx_a = {
                "verification_specs": [
                    {"role": "code-reviewer", "strategy": "code-review-deep", "required": True},
                    {"role": "code-tester", "strategy": "code-test-isolated", "required": True},
                ],
                "verification_results": {
                    "code-reviewer": {"role": "code-reviewer", "verdict": "pass", "findings": ["NIT: style"]},
                },
            }
            store.create_run(
                conn,
                run_id="run-active-1",
                plan_id="plan-a",
                task_id="task-a",
                repo_root="/tmp/demo-repo",
                base_sha="aaa111",
                context=ctx_a,
                authorized=True,
                now=1000,
            )
            store.commit_step(conn, "run-active-1", next_state="PLAN_VALIDATED", reason="ok", context=ctx_a, now=1001)
            store.commit_step(conn, "run-active-1", next_state="MODEL_SELECTED", reason="ok", context=ctx_a, now=1002)
            store.commit_step(conn, "run-active-1", next_state="EXECUTING", reason="ok", context=ctx_a, now=1003)
            store.commit_step(
                conn,
                "run-active-1",
                next_state="VERIFYING",
                reason="worker_completed",
                context=ctx_a,
                attempt_record=store.AttemptRecord(
                    step_name="exec",
                    attempt=1,
                    executor="agy",
                    profile_id="agy-neon-high",
                    status="ok",
                    exit_code=0,
                    started_at=1003,
                    finished_at=1063,
                ),
                now=1063,
            )

            # 2. Paused quota run
            store.create_run(
                conn,
                run_id="run-paused-1",
                plan_id="plan-b",
                task_id="task-b",
                repo_root="/tmp/repo-b",
                base_sha="bbb222",
                context={},
                authorized=True,
                now=900,
            )
            store.commit_step(conn, "run-paused-1", next_state="PLAN_VALIDATED", reason="ok", context={}, now=901)
            store.commit_step(conn, "run-paused-1", next_state="MODEL_SELECTED", reason="ok", context={}, now=902)
            store.commit_step(conn, "run-paused-1", next_state="EXECUTING", reason="ok", context={}, now=903)
            store.commit_step(
                conn,
                "run-paused-1",
                next_state="PAUSED_QUOTA",
                reason="quota_exhausted",
                context={},
                pause_reason="quota_exhausted",
                resume_after=1500,
                now=910,
            )

            # 3. Completed DONE run
            store.create_run(
                conn,
                run_id="run-done-1",
                plan_id="plan-c",
                task_id="task-c",
                repo_root="/tmp/repo-c",
                base_sha="ccc333",
                context={},
                authorized=True,
                now=800,
            )
            store.commit_step(conn, "run-done-1", next_state="PLAN_VALIDATED", reason="ok", context={}, now=801)
            store.commit_step(conn, "run-done-1", next_state="MODEL_SELECTED", reason="ok", context={}, now=802)
            store.commit_step(conn, "run-done-1", next_state="EXECUTING", reason="ok", context={}, now=803)
            store.commit_step(conn, "run-done-1", next_state="GATING", reason="ok", context={}, now=820)
            store.commit_step(conn, "run-done-1", next_state="DONE", reason="all_gates_passed", context={}, now=830)

        rep_dir = sdir / "runs" / "run-active-1" / "reports"
        rep_dir.mkdir(parents=True, exist_ok=True)
        (rep_dir / "code-review-deep.md").write_text("verdict=pass\n", encoding="utf-8")
        log_dir = sdir / "runs" / "run-active-1" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "verify_code-tester.stdout.log").write_text("running isolated tests\nall ok\n", encoding="utf-8")
        return sdir, db_path

    def test_inspection_never_creates_or_migrates_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "shared" / "기록 ?#.db"
            args = ["--state-dir", str(root / "state"), "--db", str(db)]
            for cmd, rc in ((["status", "--run-id", "x"], 2), (["list"], 0)):
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(runner_cli.main(args + cmd), rc)
                self.assertFalse(db.parent.exists())
            db.parent.mkdir()
            db.parent.chmod(0o750)
            _, seeded = self._seed_db(root)
            seeded.rename(db)
            with closing(store.connect(db)) as conn:
                conn.execute("DROP TABLE harness_events")
            self.assertEqual(db.parent.stat().st_mode & 0o777, 0o750)
            db.chmod(0o400)
            before = db.read_bytes()
            for cmd in (["status", "--run-id", "run-active-1", "--history"], ["list"]):
                with redirect_stdout(io.StringIO()) as out:
                    rc = runner_cli.main(args + cmd)
                self.assertEqual(rc, 0, out.getvalue())
                self.assertIn("run-active-1", out.getvalue())
                self.assertEqual(db.read_bytes(), before)
                self.assertEqual(db.parent.stat().st_mode & 0o777, 0o750)
                self.assertEqual(list(db.parent.iterdir()), [db])
            db.chmod(0o600)
            with closing(store.connect(db)) as writer:
                writer.execute("PRAGMA wal_autocheckpoint=0")
                writer.execute("UPDATE runs SET updated_at=54321 WHERE run_id='run-active-1'")
                # A copied WAL may hold newer committed rows than the main file.
                copy = db.with_name("archive.db")
                copy.write_bytes(db.read_bytes())
                wal = Path(str(copy) + "-wal")
                wal.write_bytes(Path(str(db) + "-wal").read_bytes())
            copy.chmod(0o400)
            with closing(store.connect(copy, read_only=True)) as reader:
                self.assertEqual(reader.execute(
                    "SELECT updated_at FROM runs WHERE run_id='run-active-1'").fetchone()[0], 54321)
            self.assertFalse(Path(str(copy) + "-shm").exists())
            copy.chmod(0o600)
            with closing(store.connect(copy)) as writer:
                writer.execute("UPDATE runs SET updated_at=54322 WHERE run_id='run-active-1'")

    def test_snapshot_sorting_active_filter_and_verifier_inference(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdir, db_path = self._seed_db(root)
            cfg = RunnerConfig(state_dir=sdir, db_path=db_path)

            snap_all = dashboard.collect_runs_snapshot(cfg, active_only=False, now=1200)
            self.assertTrue(snap_all["db_exists"])
            self.assertEqual(snap_all["counts"], {"active": 1, "paused": 1, "done": 1, "blocked": 0, "total": 3})
            self.assertEqual([r["run_id"] for r in snap_all["runs"]], ["run-active-1", "run-paused-1", "run-done-1"])

            active_run = snap_all["runs"][0]
            self.assertEqual(active_run["elapsed_sec"], 200)
            self.assertEqual(active_run["current_step"], "code-tester (code-test-isolated)")
            self.assertEqual(active_run["verifications_done"], 1)
            self.assertEqual(active_run["verifications_total"], 2)
            self.assertEqual(active_run["verifiers"][0]["status"], "pass")
            self.assertEqual(active_run["verifiers"][1]["status"], "running")

            paused_run = snap_all["runs"][1]
            self.assertIn("quota (5m 00s left)", paused_run["current_step"])

            snap_active = dashboard.collect_runs_snapshot(cfg, active_only=True, now=1200)
            self.assertEqual([r["run_id"] for r in snap_active["runs"]], ["run-active-1", "run-paused-1"])

    def test_snapshot_history_respects_the_sql_variable_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            sdir, db = self._seed_db(Path(directory))
            cfg = RunnerConfig(state_dir=sdir, db_path=db)
            connect = dashboard._connect_ro

            def limited(path):
                conn = connect(path)
                conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 1)
                return conn

            for filters in ({}, {"active_only": True}, {"state_filter": "DONE", "active_only": True}):
                expected = dashboard.collect_runs_snapshot(cfg, now=1200, **filters)
                with self.subTest(filters=filters), patch.object(dashboard, "_connect_ro", limited):
                    observed = dashboard.collect_runs_snapshot(cfg, now=1200, **filters)
                    self.assertEqual(observed, expected)

    def test_cli_list_active_and_watch_once_list_and_detail(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdir, db_path = self._seed_db(root)

            # 1. Enriched JSON `omb-runner list --active`
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = runner_cli.main(
                    ["--db", str(db_path), "--state-dir", str(sdir), "list", "--active"],
                    now_fn=lambda: 1200,
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["count"], 2)
            self.assertEqual(payload["runs"][0]["run_id"], "run-active-1")
            self.assertEqual(payload["runs"][0]["current_step"], "code-tester (code-test-isolated)")
            self.assertEqual(payload["runs"][0]["elapsed_sec"], 200)

            # 2. `omb-runner list --watch --once`
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = runner_cli.main(
                    ["--db", str(db_path), "--state-dir", str(sdir), "list", "--watch", "--once"],
                    now_fn=lambda: 1200,
                )
            self.assertEqual(rc2, 0)
            out2 = buf2.getvalue()
            self.assertIn("run-active-1", out2)
            self.assertIn("code-tester (code-test-iso", out2)
            self.assertIn("3m 20s", out2)

            # 3. `omb-runner watch --run-id run-active-1 --once`
            buf3 = io.StringIO()
            with redirect_stdout(buf3):
                rc3 = runner_cli.main(
                    ["--db", str(db_path), "--state-dir", str(sdir), "watch", "--run-id", "run-active-1", "--once"],
                    now_fn=lambda: 1200,
                )
            self.assertEqual(rc3, 0)
            out3 = buf3.getvalue()
            self.assertIn("Run Detail: run-active-1", out3)
            self.assertIn("[● VERIFY]", out3)
            self.assertIn("code-review-deep.md", out3)
            self.assertIn("running isolated tests", out3)

    def test_watch_once_uses_the_same_state_filter_as_list(self):
        with tempfile.TemporaryDirectory() as directory:
            sdir, db_path = self._seed_db(Path(directory))
            base = ["--db", str(db_path), "--state-dir", str(sdir), "list", "--state", "DONE"]
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(runner_cli.main([*base, "--watch", "--once"], now_fn=lambda: 1200), 0)
            rendered = output.getvalue()
            self.assertIn("run-done-1", rendered)
            self.assertNotIn("run-active-1", rendered)
            self.assertNotIn("run-paused-1", rendered)
            self.assertNotIn("ALL RUNS", rendered)

    def test_completed_pipeline_marks_only_visited_stages(self):
        steps = ("INIT", "PLAN_VALIDATED", "MODEL_SELECTED", "VERIFYING", "GATING", "DONE")
        transitions = [dict(from_state=a, to_state=b) for a, b in zip(steps, steps[1:])]
        line = dashboard._pipeline_strip(dict(state="DONE", transitions=transitions))
        self.assertIn("[○ EXEC]", line)
        self.assertIn("[✓ VERIFY]", line)
        self.assertIn("[✓ DONE]", line)

    def test_watch_detail_survives_concurrent_log_cleanup(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as directory:
            sdir, db_path = self._seed_db(Path(directory))
            logs = sdir / "runs" / "run-done-1" / "logs"
            logs.mkdir(parents=True, exist_ok=True)
            older, latest = logs / "first", logs / "last"
            older.write_text("previous log")
            latest.write_text("just cleaned")
            stat = Path.stat

            def cleaned(path, *args, **kwargs):
                info = stat(path, *args, **kwargs)
                if path == latest:
                    latest.unlink()
                return info

            cfg = RunnerConfig(state_dir=sdir, db_path=db_path)
            with patch.object(Path, "stat", cleaned):
                snap = dashboard.collect_runs_snapshot(cfg, run_id="run-done-1", include_log_tail=True, now=1200)
            self.assertIn("previous log", str(snap["runs"][0]))
            self.assertFalse(latest.exists())

    def test_missing_db_gracefully_renders_empty_dashboard(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = runner_cli.main(
                    ["--db", str(root / "missing.sqlite3"), "--state-dir", str(root / "rstate"), "watch", "--once"],
                    now_fn=lambda: 1200,
                )
            self.assertEqual(rc, 0)
            self.assertIn("runner DB not initialized yet", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
