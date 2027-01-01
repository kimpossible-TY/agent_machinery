from contextlib import closing, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from runner_test_case import IsolatedRunnerTestCase
from unittest import mock

from omb_runner import cli as runner_cli
from omb_runner import dashboard
from omb_runner import lifecycle
from omb_runner import store
from omb_runner.config import RunnerConfig


LEGACY_RUNS_SQL = """
CREATE TABLE runs (
  run_id                TEXT PRIMARY KEY,
  plan_id               TEXT NOT NULL,
  task_id               TEXT NOT NULL,
  selector_task_id      TEXT,
  bead_id               TEXT,
  repo_root             TEXT NOT NULL,
  base_sha              TEXT NOT NULL,
  current_sha           TEXT,
  resolved_catalog_sha  TEXT,
  state                 TEXT NOT NULL,
  retry_count           INTEGER NOT NULL DEFAULT 0,
  max_retries           INTEGER NOT NULL DEFAULT 2,
  authorized            INTEGER NOT NULL DEFAULT 0,
  pause_reason          TEXT,
  resume_after          INTEGER,
  context_json          TEXT NOT NULL,
  created_at            INTEGER NOT NULL,
  updated_at            INTEGER NOT NULL
);
"""


class LifecycleAndIndexTests(IsolatedRunnerTestCase):
    def test_legacy_upgrade_rechecks_columns_under_the_write_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "legacy.db"
            with closing(sqlite3.connect(db)) as raw:
                raw.executescript(LEGACY_RUNS_SQL)
            transaction = store.transaction

            def other_writer_first(conn):
                with closing(sqlite3.connect(db)) as peer:
                    peer.execute("ALTER TABLE runs ADD COLUMN canonical_repo_root TEXT")
                return transaction(conn)

            with mock.patch.object(store, "transaction", other_writer_first):
                with closing(store.connect(db)) as conn:
                    columns = {row["name"] for row in conn.execute("PRAGMA table_info(runs)")}
                    self.assertTrue({"canonical_repo_root", "owner_pid", "heartbeat_at"} <= columns)

    def test_maintenance_previews_and_push_checks_do_not_prepare_the_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
                            "commit", "--allow-empty", "-qm", "Base"], cwd=repo, check=True)
            sha = "a" * 40
            pins = ["--run-id", "unknown", "--pr", "1", "--repo-id", "1",
                    "--expected-base", sha, "--expected-head", sha, "--expected-candidate", sha]
            review = pins + ["--expected-generation", "1", "--expected-review", "review",
                             "--expected-log-sha256", "a" * 64]
            for command, rc in (
                (["gc-runs", "--dry-run"], 0), (["recover", "--dry-run"], 0),
                (["verify-push", "--repo", str(repo)], 1),
                (["inspect-prepush", *pins, "--takeover", "1", "--expected-pr-version", "1",
                  "--expected-proposal", sha, "--expected-tree", sha], 2),
                (["inspect-timeout", *review, "--expected-tests", "5"], 2),
                (["inspect-reviewed-failure", *review, "--expected-pr-version", "1",
                  "--expected-review-sha256", "a" * 64], 2),
            ):
                for source in ("missing", "old", "read-only"):
                    with self.subTest(source=source, command=command[0]), redirect_stdout(io.StringIO()) as out:
                        db = root / f"{source}-{command[0]}.sqlite3"
                        opts = ["--state-dir", str(root / "state"), "--db", str(db)]
                        if source != "missing":
                            with closing(sqlite3.connect(db)) as raw:
                                raw.executescript("PRAGMA journal_mode=WAL;" + LEGACY_RUNS_SQL)
                        if source == "read-only":
                            db.chmod(0o400)
                        before = db.read_bytes() if db.exists() else None
                        self.assertEqual(runner_cli.main(opts + command), rc, out.getvalue())
                        result = json.loads(out.getvalue())
                        if command[0] == "verify-push":
                            self.assertEqual(result["reason"], "missing_done_run_for_sha")
                        elif command[0].startswith("inspect-"):
                            self.assertIn("unknown run_id", result["error"])
                        else:
                            self.assertTrue(result["dry_run"])
                        self.assertEqual(db.read_bytes() if db.exists() else None, before)
                        if source == "read-only":
                            for suffix in ("-wal", "-shm"):
                                self.assertFalse(Path(str(db) + suffix).exists())
                            db.chmod(0o600)
                            with closing(sqlite3.connect(db)) as writer:
                                writer.execute("BEGIN IMMEDIATE")
                                writer.execute("DELETE FROM runs")
                                writer.rollback()

    def test_handoff_inspection_reads_new_commits_but_cannot_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sha = "b" * 40

            # Inspectors re-read the source after acquiring the PR driver.
            def inspect(conn, config, args):
                self.assertEqual(conn.execute("SELECT count(*) FROM runs").fetchone()[0], 0)
                with closing(sqlite3.connect(config.db_path)) as writer, writer:
                    writer.execute("INSERT INTO runs (run_id,plan_id,task_id,repo_root,base_sha,"
                                   "state,context_json,created_at,updated_at) VALUES "
                                   "('concurrent','p','t','repo','base','BLOCKED','{}',1,1)")
                self.assertEqual(conn.execute("SELECT count(*) FROM runs").fetchone()[0], 1)
                with self.assertRaises(sqlite3.OperationalError):
                    conn.execute("DELETE FROM runs")
                return {"recorded": False}

            db = root / "concurrent.sqlite3"
            with closing(sqlite3.connect(db)) as writer:
                writer.executescript("PRAGMA journal_mode=WAL;" + LEGACY_RUNS_SQL)
            with mock.patch("omb_runner.delivery_supplement.command", inspect), redirect_stdout(io.StringIO()):
                self.assertEqual(runner_cli.main([
                    "--state-dir", str(root / "state"), "--db", str(db), "inspect-prepush",
                    "--run-id", "unknown", "--pr", "1", "--repo-id", "1",
                    "--expected-base", sha, "--expected-head", sha, "--expected-candidate", sha,
                    "--takeover", "1", "--expected-pr-version", "1", "--expected-proposal", sha,
                    "--expected-tree", sha,
                ]), 0)

    def test_legacy_db_migration_is_idempotent_and_indexed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db_path = root / "state" / "runner.sqlite3"
            db_path.parent.mkdir(parents=True, exist_ok=True)
            repo_a = root / "repo-a"
            repo_b = root / "repo-b"
            repo_a.mkdir()
            repo_b.mkdir()

            # Create legacy DB without canonical_repo_root, owner_pid, heartbeat_at.
            raw = sqlite3.connect(db_path)
            raw.executescript(LEGACY_RUNS_SQL)
            raw.execute(
                """
                INSERT INTO runs (
                  run_id, plan_id, task_id, repo_root, base_sha, current_sha,
                  state, retry_count, max_retries, authorized, context_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 2, 1, ?, 1000, 1005)
                """,
                (
                    "legacy-with-ctx",
                    "plan-1",
                    "t1",
                    str(repo_a / "wt"),
                    "sha1",
                    "sha1",
                    "DONE",
                    json.dumps({"canonical_repo_root": str(repo_a.resolve())}),
                ),
            )
            raw.execute(
                """
                INSERT INTO runs (
                  run_id, plan_id, task_id, repo_root, base_sha, current_sha,
                  state, retry_count, max_retries, authorized, context_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 2, 1, ?, 1000, 1004)
                """,
                (
                    "legacy-null-canon",
                    "plan-1",
                    "t2",
                    str(repo_b),
                    "sha2",
                    "sha2",
                    "DONE",
                    json.dumps({}),
                ),
            )
            raw.commit()
            raw.close()

            # Inspection must also find canonical worktree matches before a writer migrates.
            before = db_path.read_bytes()
            with closing(store.connect(db_path, read_only=True)) as conn:
                hits = store.list_runs_for_canonical_repo(conn, str(repo_a), str(repo_a))
                self.assertEqual([r["run_id"] for r in hits], ["legacy-with-ctx"])
            self.assertEqual(db_path.read_bytes(), before)

            # Connect twice to confirm migration is idempotent.
            with closing(store.connect(db_path)) as conn:
                cols = {r["name"] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
                self.assertTrue({"canonical_repo_root", "owner_pid", "heartbeat_at"}.issubset(cols))
                indexes = {
                    r["name"]
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'runs'"
                    ).fetchall()
                }
                self.assertIn("idx_runs_canon_state_sha", indexes)

                migrated = store.load_run(conn, "legacy-with-ctx")
                self.assertEqual(migrated["canonical_repo_root"], str(repo_a.resolve()))
                null_row = store.load_run(conn, "legacy-null-canon")
                self.assertIsNone(null_row["canonical_repo_root"])

                # Query plan uses idx_runs_canon_state_sha.
                plan_rows = conn.execute(
                    "EXPLAIN QUERY PLAN SELECT * FROM runs WHERE canonical_repo_root = ?",
                    (str(repo_a.resolve()),),
                ).fetchall()
                plan_text = " ".join(str(r["detail"]) for r in plan_rows)
                self.assertIn("idx_runs_canon_state_sha", plan_text)

            with closing(store.connect(db_path)) as conn2:
                # Re-running connect() succeeds cleanly and queries work for both backfilled & NULL rows.
                matches_a = store.list_runs_for_canonical_repo(conn2, str(repo_a), str(repo_a))
                self.assertEqual([r["run_id"] for r in matches_a], ["legacy-with-ctx"])

                matches_b = store.list_runs_for_canonical_repo(conn2, str(repo_b), str(repo_b))
                self.assertEqual([r["run_id"] for r in matches_b], ["legacy-null-canon"])

    def test_create_run_populates_canonical_repo_root_and_indexed_lookup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo_a = root / "repo-a"
            repo_b = root / "repo-b"
            wt_a = root / "repo-a-wt"
            repo_a.mkdir()
            repo_b.mkdir()
            wt_a.mkdir()
            db_path = root / "runner.sqlite3"

            with closing(store.connect(db_path)) as conn:
                r1 = store.create_run(
                    conn,
                    run_id="run-ctx-canon",
                    plan_id="p",
                    task_id="t1",
                    repo_root=str(wt_a),
                    base_sha="s1",
                    context={"canonical_repo_root": str(repo_a.resolve())},
                    now=1000,
                )
                self.assertEqual(r1["canonical_repo_root"], str(repo_a.resolve()))

                r2 = store.create_run(
                    conn,
                    run_id="run-fallback-canon",
                    plan_id="p",
                    task_id="t2",
                    repo_root=str(repo_a),
                    base_sha="s2",
                    context={},
                    now=1001,
                )
                self.assertEqual(r2["canonical_repo_root"], str(repo_a.resolve()))

                store.create_run(
                    conn,
                    run_id="run-other",
                    plan_id="p",
                    task_id="t3",
                    repo_root=str(repo_b),
                    base_sha="s3",
                    context={},
                    now=1002,
                )

                found = store.list_runs_for_canonical_repo(conn, str(repo_a), str(wt_a))
                self.assertEqual([r["run_id"] for r in found], ["run-fallback-canon", "run-ctx-canon"])

    def test_owner_heartbeat_and_stalled_detection(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "runner.sqlite3"
            with closing(store.connect(db_path)) as conn:
                store.create_run(
                    conn,
                    run_id="run-1",
                    plan_id="p",
                    task_id="t1",
                    repo_root=directory,
                    base_sha="s1",
                    context={},
                    now=1000,
                )
                store.commit_step(conn, "run-1", next_state="PLAN_VALIDATED", reason="ok", context={}, now=1001)
                store.commit_step(conn, "run-1", next_state="MODEL_SELECTED", reason="ok", context={}, now=1002)
                store.commit_step(conn, "run-1", next_state="EXECUTING", reason="ok", context={}, now=1003)

                # Fresh active run without owner_pid is not stalled yet.
                run = store.load_run(conn, "run-1")
                self.assertFalse(store.is_run_stalled(run, now=1100, stale_after_sec=300))
                # Past stale_after_sec without owner_pid -> stalled.
                self.assertTrue(store.is_run_stalled(run, now=1303, stale_after_sec=300))

                # Claim with current live PID -> not stalled.
                store.claim_run_owner(conn, "run-1", pid=os.getpid(), now=1305)
                with self.assertRaisesRegex(store.StoreError, "run_already_active"):
                    store.claim_run_owner(conn, "run-1", pid=999999, now=1306)
                run = store.load_run(conn, "run-1")
                self.assertEqual(run["owner_pid"], os.getpid())
                self.assertEqual(run["heartbeat_at"], 1305)
                self.assertFalse(store.is_run_stalled(run, now=1400, stale_after_sec=300))

                # Touch heartbeat updates heartbeat_at.
                store.touch_run_heartbeat(conn, "run-1", pid=os.getpid(), now=1450)
                run = store.load_run(conn, "run-1")
                self.assertEqual(run["heartbeat_at"], 1450)

                # Dead PID -> stalled immediately.
                with mock.patch("omb_runner.store.os.kill", side_effect=ProcessLookupError):
                    self.assertFalse(store.is_pid_alive(999999))
                    self.assertTrue(store.is_run_stalled(run, now=1451, stale_after_sec=300))

                # PermissionError means process exists -> alive.
                with mock.patch("omb_runner.store.os.kill", side_effect=PermissionError):
                    self.assertTrue(store.is_pid_alive(1))

                # Clear owner resets columns.
                store.clear_run_owner(conn, "run-1")
                run = store.load_run(conn, "run-1")
                self.assertIsNone(run["owner_pid"])
                self.assertIsNone(run["heartbeat_at"])

                # Paused/terminal states are never stalled.
                store.commit_step(
                    conn,
                    "run-1",
                    next_state="PAUSED_QUOTA",
                    reason="429",
                    context={},
                    pause_reason="quota",
                    resume_after=2000,
                    now=1460,
                )
                paused = store.load_run(conn, "run-1")
                self.assertFalse(store.is_run_stalled(paused, now=99999, stale_after_sec=10))

    def test_gc_runs_dry_run_keep_reports_gui_only_and_symlink_refusal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdir = root / "state"
            db_path = sdir / "runner.sqlite3"
            cfg = RunnerConfig(state_dir=sdir, db_path=db_path)

            now = 2_000_000
            old_ts = now - 20 * 86400
            recent_ts = now - 2 * 86400

            with closing(store.connect(db_path)) as conn:
                # 1. Old DONE run
                store.create_run(conn, run_id="run-old-done", plan_id="p", task_id="t1", repo_root=directory, base_sha="s1", context={}, now=old_ts)
                store.commit_step(conn, "run-old-done", next_state="PLAN_VALIDATED", reason="ok", context={}, now=old_ts)
                store.commit_step(conn, "run-old-done", next_state="MODEL_SELECTED", reason="ok", context={}, now=old_ts)
                store.commit_step(conn, "run-old-done", next_state="EXECUTING", reason="ok", context={}, now=old_ts)
                store.commit_step(conn, "run-old-done", next_state="GATING", reason="ok", context={}, now=old_ts)
                store.commit_step(conn, "run-old-done", next_state="DONE", reason="ok", context={}, now=old_ts)

                # 2. Recent DONE run with gui-artifacts-*
                store.create_run(conn, run_id="run-recent-done", plan_id="p", task_id="t2", repo_root=directory, base_sha="s2", context={}, now=recent_ts)
                store.commit_step(conn, "run-recent-done", next_state="PLAN_VALIDATED", reason="ok", context={}, now=recent_ts)
                store.commit_step(conn, "run-recent-done", next_state="MODEL_SELECTED", reason="ok", context={}, now=recent_ts)
                store.commit_step(conn, "run-recent-done", next_state="EXECUTING", reason="ok", context={}, now=recent_ts)
                store.commit_step(conn, "run-recent-done", next_state="GATING", reason="ok", context={}, now=recent_ts)
                store.commit_step(conn, "run-recent-done", next_state="DONE", reason="ok", context={}, now=recent_ts)

                # 3. Old DONE run whose directory is a symlink to outside target
                store.create_run(conn, run_id="run-symlink", plan_id="p", task_id="t3", repo_root=directory, base_sha="s3", context={}, now=old_ts)
                store.commit_step(conn, "run-symlink", next_state="PLAN_VALIDATED", reason="ok", context={}, now=old_ts)
                store.commit_step(conn, "run-symlink", next_state="MODEL_SELECTED", reason="ok", context={}, now=old_ts)
                store.commit_step(conn, "run-symlink", next_state="EXECUTING", reason="ok", context={}, now=old_ts)
                store.commit_step(conn, "run-symlink", next_state="GATING", reason="ok", context={}, now=old_ts)
                store.commit_step(conn, "run-symlink", next_state="DONE", reason="ok", context={}, now=old_ts)

                # 4. Active EXECUTING run (must never be pruned)
                store.create_run(conn, run_id="run-active", plan_id="p", task_id="t4", repo_root=directory, base_sha="s4", context={}, now=old_ts)
                store.commit_step(conn, "run-active", next_state="PLAN_VALIDATED", reason="ok", context={}, now=old_ts)
                store.commit_step(conn, "run-active", next_state="MODEL_SELECTED", reason="ok", context={}, now=old_ts)
                store.commit_step(conn, "run-active", next_state="EXECUTING", reason="ok", context={}, now=old_ts)

                # Populate run directories
                runs_root = sdir / "runs"
                for rid in ("run-old-done", "run-recent-done", "run-active"):
                    (runs_root / rid / "reports").mkdir(parents=True, exist_ok=True)
                    (runs_root / rid / "reports" / "summary.md").write_text("report-bytes", encoding="utf-8")
                    (runs_root / rid / "logs").mkdir(parents=True, exist_ok=True)
                    (runs_root / rid / "logs" / "exec.log").write_text("log-data-1234567890", encoding="utf-8")
                    (runs_root / rid / "gui-artifacts-1").mkdir(parents=True, exist_ok=True)
                    (runs_root / rid / "gui-artifacts-1" / "frame.png").write_bytes(b"x" * 2048)
                    role_dir = runs_root / rid / "reports/gui-artifacts/gui-background"
                    role_dir.mkdir(parents=True)
                    (role_dir / "current.png").write_bytes(b"y" * 1024)

                outside_dir = root / "outside-precious"
                outside_dir.mkdir()
                outside_file = outside_dir / "keep.txt"
                outside_file.write_text("do not delete", encoding="utf-8")
                (runs_root / "run-symlink").symlink_to(outside_dir)

                # A. Dry run with keep_reports=True
                dry = lifecycle.gc_runs(conn, cfg, older_than_days=14, keep_reports=True, dry_run=True, now=now)
                self.assertTrue(dry["dry_run"])
                self.assertEqual(dry["pruned_runs"], ["run-old-done"])
                self.assertGreater(dry["reclaimed_bytes"], 2048)
                self.assertTrue((runs_root / "run-old-done" / "logs" / "exec.log").exists())
                self.assertTrue(any(s["run_id"] == "run-symlink" and s["reason"] == "symlink_refused" for s in dry["skipped_runs"]))

                # B. gui-artifacts-only prunes gui-artifacts-* on both old and recent DONE runs, keeps reports/logs and active run
                current = runs_root / "run-old-done/reports/gui-artifacts"
                preview = lifecycle.gc_runs(conn, cfg, prune_gui_artifacts_only=True, dry_run=True, now=now)
                self.assertIn(str(current), preview["pruned_paths"])
                self.assertEqual(preview["reclaimed_bytes"], 2 * (2048 + 1024))
                self.assertTrue((current / "gui-background/current.png").exists())

                # A linked reports directory must never redirect cleanup into another run.
                saved = current.parent.with_name("saved-reports")
                current.parent.rename(saved)
                current.parent.symlink_to(runs_root / "run-active/reports")
                linked = lifecycle.gc_runs(conn, cfg, prune_gui_artifacts_only=True, dry_run=True, now=now)
                self.assertNotIn(str(current), linked["pruned_paths"])
                self.assertTrue(any(s["run_id"] == "run-old-done" and s["reason"] == "symlink_refused"
                                    for s in linked["skipped_runs"]))
                current.parent.unlink()
                saved.rename(current.parent)
                gui_res = lifecycle.gc_runs(conn, cfg, prune_gui_artifacts_only=True, dry_run=False, now=now)
                self.assertEqual(set(gui_res["pruned_runs"]), {"run-old-done", "run-recent-done"})
                self.assertEqual(preview["pruned_paths"], gui_res["pruned_paths"])
                self.assertEqual(preview["reclaimed_bytes"], gui_res["reclaimed_bytes"])
                self.assertFalse(current.exists())
                self.assertFalse((runs_root / "run-recent-done/reports/gui-artifacts").exists())
                self.assertTrue((runs_root / "run-active/reports/gui-artifacts/gui-background/current.png").exists())
                self.assertFalse((runs_root / "run-old-done" / "gui-artifacts-1").exists())
                self.assertFalse((runs_root / "run-recent-done" / "gui-artifacts-1").exists())
                self.assertTrue((runs_root / "run-recent-done" / "logs" / "exec.log").exists())
                self.assertTrue((runs_root / "run-recent-done" / "reports" / "summary.md").exists())
                self.assertTrue((runs_root / "run-active" / "gui-artifacts-1" / "frame.png").exists())

                # C. keep_reports=True prunes logs on old DONE run but retains reports
                keep_res = lifecycle.gc_runs(conn, cfg, older_than_days=14, keep_reports=True, dry_run=False, now=now)
                self.assertEqual(keep_res["pruned_runs"], ["run-old-done"])
                self.assertFalse((runs_root / "run-old-done" / "logs").exists())
                self.assertTrue((runs_root / "run-old-done" / "reports" / "summary.md").exists())

                # D. keep_reports=False removes entire old DONE run dir; symlink target remains untouched
                full_res = lifecycle.gc_runs(conn, cfg, older_than_days=14, keep_reports=False, dry_run=False, now=now)
                self.assertEqual(full_res["pruned_runs"], ["run-old-done"])
                self.assertFalse((runs_root / "run-old-done").exists())
                self.assertTrue(outside_file.exists())
                self.assertTrue((runs_root / "run-symlink").is_symlink())

    def test_recover_does_not_count_another_operators_cancellation(self):
        with tempfile.TemporaryDirectory() as directory:
            sdir = Path(directory) / "state"
            cfg = RunnerConfig(state_dir=sdir, db_path=sdir / "runner.sqlite3")
            with closing(store.connect(cfg.db_path)) as conn, closing(store.connect(cfg.db_path)) as other:
                store.create_run(conn, run_id="busy", plan_id="p", task_id="t", repo_root=directory,
                                 base_sha="s", context={}, now=1000)
                for i, state in enumerate(("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING"), 1):
                    store.commit_step(conn, "busy", next_state=state, reason="fixture", context={}, now=1000+i)
                find = lifecycle.find_stalled_runs
                def cancel_after_find(*args, **kwargs):
                    runs = find(*args, **kwargs)
                    store.commit_step(other, "busy", next_state="CANCELLED", reason="operator_cancelled",
                                      context={}, now=1599)
                    return runs

                with mock.patch.object(lifecycle, "find_stalled_runs", side_effect=cancel_after_find):
                    result = lifecycle.recover_stalled_runs(conn, cfg, action="cancel", dry_run=False, now=1600)
                self.assertEqual(store.list_transition_events(conn, "busy")[-1]["reason"], "operator_cancelled")
                self.assertEqual(result["recovered_count"], 0)
                self.assertEqual(result["skipped"], [
                    {"run_id": "busy", "state": "CANCELLED", "reason": "run_changed"}])

    def test_recover_stalled_runs_cancel_and_mark_blocked_and_cli(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdir = root / "state"
            db_path = sdir / "runner.sqlite3"
            cfg = RunnerConfig(state_dir=sdir, db_path=db_path)

            with closing(store.connect(db_path)) as conn:
                for rid in ("run-stalled-cancel", "run-stalled-block", "run-healthy"):
                    store.create_run(conn, run_id=rid, plan_id="p", task_id=rid, repo_root=directory, base_sha="s", context={}, now=1000)
                    store.commit_step(conn, rid, next_state="PLAN_VALIDATED", reason="ok", context={}, now=1001)
                    store.commit_step(conn, rid, next_state="MODEL_SELECTED", reason="ok", context={}, now=1002)
                    store.commit_step(conn, rid, next_state="EXECUTING", reason="ok", context={}, now=1003)

                # Acquire a lease on run-stalled-cancel so we can verify recovery releases it.
                keys = store.build_resource_keys(directory, ["src/x.py"], [])
                ok, _ = store.acquire_leases(conn, run_id="run-stalled-cancel", owner_step="EXECUTING", resource_keys=keys, now=1005, ttl_sec=3600)
                self.assertTrue(ok)

                # Healthy run owned by current PID.
                store.claim_run_owner(conn, "run-healthy", pid=os.getpid(), now=1500)

                # Stalled runs have no owner_pid and old updated_at (1003 vs now=1600).
                stalled = lifecycle.find_stalled_runs(conn, now=1600, stale_after_sec=300)
                self.assertEqual({r["run_id"] for r in stalled}, {"run-stalled-cancel", "run-stalled-block"})

                # Dry-run recover leaves state intact.
                dry = lifecycle.recover_stalled_runs(conn, cfg, action="cancel", run_id="run-stalled-cancel", stale_after_sec=300, dry_run=True, now=1600)
                self.assertEqual(dry["recovered_count"], 1)
                self.assertEqual(store.load_run(conn, "run-stalled-cancel")["state"], "EXECUTING")

                # CLI recover --action cancel on run-stalled-cancel
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = runner_cli.main(
                        [
                            "--db", str(db_path),
                            "--state-dir", str(sdir),
                            "recover",
                            "--run-id", "run-stalled-cancel",
                            "--action", "cancel",
                            "--stale-after-sec", "300",
                        ],
                        now_fn=lambda: 1600,
                    )
                self.assertEqual(rc, 0)
                payload = json.loads(buf.getvalue())
                self.assertEqual(payload["recovered_count"], 1)
                r_cancelled = store.load_run(conn, "run-stalled-cancel")
                self.assertEqual(r_cancelled["state"], "CANCELLED")
                self.assertIsNone(r_cancelled["owner_pid"])
                self.assertIsNone(r_cancelled["heartbeat_at"])

                # Lease was released by recovery.
                ok_reacq, _ = store.acquire_leases(conn, run_id="run-healthy", owner_step="EXECUTING", resource_keys=keys, now=1601, ttl_sec=60)
                self.assertTrue(ok_reacq)

                # CLI recover --action mark-blocked on remaining stalled runs
                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    rc2 = runner_cli.main(
                        [
                            "--db", str(db_path),
                            "--state-dir", str(sdir),
                            "recover",
                            "--action", "mark-blocked",
                            "--stale-after-sec", "300",
                        ],
                        now_fn=lambda: 1600,
                    )
                self.assertEqual(rc2, 0)
                payload2 = json.loads(buf2.getvalue())
                self.assertEqual(payload2["recovered_count"], 1)
                self.assertEqual(payload2["recovered"][0]["run_id"], "run-stalled-block")
                r_blocked = store.load_run(conn, "run-stalled-block")
                self.assertEqual(r_blocked["state"], "BLOCKED")
                events = store.list_transition_events(conn, "run-stalled-block")
                self.assertEqual(events[-1]["reason"], "stalled_owner_dead")

                # CLI gc-runs dry-run smoke check
                buf3 = io.StringIO()
                with redirect_stdout(buf3):
                    rc3 = runner_cli.main(
                        [
                            "--db", str(db_path),
                            "--state-dir", str(sdir),
                            "gc-runs",
                            "--older-than-days", "14",
                            "--dry-run",
                        ],
                        now_fn=lambda: 1600,
                    )
                self.assertEqual(rc3, 0)
                gc_payload = json.loads(buf3.getvalue())
                self.assertTrue(gc_payload["dry_run"])

    def test_dashboard_surfaces_stalled_flag_and_indicator(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdir = root / "state"
            db_path = sdir / "runner.sqlite3"
            cfg = RunnerConfig(state_dir=sdir, db_path=db_path)

            with closing(store.connect(db_path)) as conn:
                store.create_run(conn, run_id="run-stalled-1", plan_id="p", task_id="t1", repo_root=directory, base_sha="s1", context={}, now=1000)
                store.commit_step(conn, "run-stalled-1", next_state="PLAN_VALIDATED", reason="ok", context={}, now=1001)
                store.commit_step(conn, "run-stalled-1", next_state="MODEL_SELECTED", reason="ok", context={}, now=1002)
                store.commit_step(conn, "run-stalled-1", next_state="EXECUTING", reason="ok", context={}, now=1003)

            snap = dashboard.collect_runs_snapshot(cfg, now=1500)
            self.assertEqual(len(snap["runs"]), 1)
            item = snap["runs"][0]
            self.assertTrue(item["stalled"])

            list_text = "\n".join(dashboard.render_list_lines(snap))
            self.assertIn("[STALLED]", list_text)

            detail_text = "\n".join(dashboard.render_detail_lines(item, now=1500))
            self.assertIn("[STALLED]", detail_text)
            self.assertIn("omb-runner recover --run-id run-stalled-1", detail_text)


if __name__ == "__main__":
    unittest.main()
