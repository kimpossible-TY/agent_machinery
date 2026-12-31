from contextlib import closing
from pathlib import Path
import sqlite3
import stat
import tempfile
import unittest
from runner_test_case import IsolatedRunnerTestCase

from omb_runner import store


class StoreTests(IsolatedRunnerTestCase):
    def test_non_utf8_git_path_survives_sqlite_checkpoint(self):
        import os

        bad = os.fsdecode(b"bad-\xff.py")
        context = {"verifier_substeps": {"code-review-deep": {
            "review_identity": ["base", "head", bad]}}}
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "state" / "runner.sqlite3"
            with closing(store.connect(db_path)) as conn:
                store.create_run(
                    conn, run_id="run-bad", plan_id="plan-1", task_id="t1",
                    repo_root=directory, base_sha="abc123", context=context,
                    authorized=True, now=1000,
                )
                store.commit_step(conn, "run-bad", next_state="PLAN_VALIDATED",
                                  reason="ok", context=context, now=1002)
                loaded = store.load_run(conn, "run-bad")
                identity = loaded["context"]["verifier_substeps"]["code-review-deep"]["review_identity"]
                self.assertEqual(identity[2], bad)
                self.assertEqual(os.fsencode(identity[2]), b"bad-\xff.py")

    def test_db_permissions_and_atomic_transitions(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "state" / "runner.sqlite3"
            with closing(store.connect(db_path)) as conn:
                mode = stat.S_IMODE(db_path.stat().st_mode)
                self.assertEqual(mode, 0o600)

                run = store.create_run(
                    conn,
                    run_id="run-1",
                    plan_id="plan-1",
                    task_id="t1",
                    repo_root=directory,
                    base_sha="abc123",
                    context={"k": "v"},
                    authorized=True,
                    now=1000,
                )
                self.assertEqual(run["state"], "INIT")

                # Illegal direct jump INIT -> DONE must fail.
                with self.assertRaises(store.InvalidTransitionError):
                    store.commit_step(conn, "run-1", next_state="DONE", reason="illegal", context=run["context"], now=1001)

                store.commit_step(conn, "run-1", next_state="PLAN_VALIDATED", reason="ok", context=run["context"], now=1002)
                store.commit_step(conn, "run-1", next_state="MODEL_SELECTED", reason="ok", context=run["context"], now=1003)
                store.commit_step(conn, "run-1", next_state="EXECUTING", reason="ok", context=run["context"], now=1004)

                # EXECUTING -> DONE directly is forbidden; must pass GATING.
                with self.assertRaises(store.InvalidTransitionError):
                    store.commit_step(conn, "run-1", next_state="DONE", reason="bypass_gate", context=run["context"], now=1005)

                events = store.list_transition_events(conn, "run-1")
                self.assertEqual([e["to_state"] for e in events], ["PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING"])

    def test_work_item_upgrade_and_optional_links(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "runner.sqlite3"
            args = dict(plan_id="plan", task_id="task", repo_root=directory, base_sha="abc", context={})
            with closing(store.connect(path)) as conn:
                # Reproduce the previous schema and an existing run with history.
                conn.execute("DROP TABLE work_item_runs")
                conn.execute("DROP TABLE work_items")
                store.create_run(conn, run_id="old", **args)
                store.commit_step(conn, "old", next_state="PLAN_VALIDATED", reason="ok", context={})
                old = store.load_run(conn, "old")
                history = store.list_transition_events(conn, "old")

            with closing(store.connect(path)) as conn:
                self.assertEqual(store.load_run(conn, "old"), old)
                self.assertEqual(store.list_transition_events(conn, "old"), history)
                store.create_run(conn, run_id="unlinked", **args)
                metadata = dict(project_id="reader", title="Studio", acceptance=["GUI passes"])
                for item in ("W1", "W2", "W1"):
                    store.register_work_item(conn, work_item_id=item, **metadata)
                with self.assertRaises(store.StoreError):
                    store.register_work_item(conn, work_item_id="W1", **{**metadata, "title": "Other"})
                with self.assertRaises(sqlite3.IntegrityError):
                    store.create_run(conn, run_id="invalid", work_item_id="unknown", **args)
                with self.assertRaises(store.RunNotFoundError):
                    store.load_run(conn, "invalid")
                store.create_run(conn, run_id="shared", work_item_id="W1", **args)
                store.link_work_item(conn, "W2", "shared")
                store.link_work_item(conn, "W2", "shared")

            with closing(store.connect(path)) as conn:
                rows = conn.execute("SELECT work_item_id, run_id FROM work_item_runs ORDER BY work_item_id")
                self.assertEqual([tuple(row) for row in rows], [("W1", "shared"), ("W2", "shared")])
                self.assertEqual({r["run_id"] for r in store.list_runs(conn)}, {"old", "unlinked", "shared"})
                self.assertEqual(store.load_run(conn, "old"), old)

    def test_writer_upgrade_tracks_deletion_of_an_existing_event(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "runner.sqlite3"
            with closing(store.connect(path)) as conn:
                conn.execute("DROP TRIGGER mark_transition_deletion")
                conn.execute("DROP TABLE transition_retention")
                store.create_run(conn, run_id="legacy", plan_id="p", task_id="t",
                                 repo_root=directory, base_sha="abc", context={},
                                 authorized=True, now=1000)
                store.commit_step(conn, "legacy", next_state="PLAN_VALIDATED",
                                  reason="ok", context={}, now=1001)
            with closing(store.connect(path)) as conn:
                self.assertEqual(len(store.list_transition_events(conn, "legacy")), 1)
                conn.execute("DELETE FROM transition_events WHERE run_id='legacy'")
                marker = conn.execute("SELECT * FROM transition_retention").fetchone()
                self.assertEqual(marker["canonical"], 1)
                self.assertEqual(marker["project_root"], str(Path(directory).resolve()))
                self.assertEqual(len(marker["marker"]), 32)

    def test_leases_conflict_expiry_and_release_on_pause_or_done(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "runner.sqlite3"
            with closing(store.connect(db_path)) as conn:
                for rid in ("run-a", "run-b"):
                    store.create_run(
                        conn, run_id=rid, plan_id="p", task_id=rid,
                        repo_root=directory, base_sha="sha", context={}, authorized=True, now=1000,
                    )
                    store.commit_step(conn, rid, next_state="PLAN_VALIDATED", reason="ok", context={}, now=1001)
                    store.commit_step(conn, rid, next_state="MODEL_SELECTED", reason="ok", context={}, now=1002)

                keys = store.build_resource_keys(directory, ["src/a.py"], ["safari:window:1"])
                ok_a, conflicts_a = store.acquire_leases(conn, run_id="run-a", owner_step="EXECUTING", resource_keys=keys, now=1010, ttl_sec=100)
                self.assertTrue(ok_a)
                self.assertEqual(conflicts_a, [])

                # run-b collides on shared write path / resource before expiry
                ok_b, conflicts_b = store.acquire_leases(conn, run_id="run-b", owner_step="EXECUTING", resource_keys=keys, now=1020, ttl_sec=100)
                self.assertFalse(ok_b)
                self.assertEqual(len(conflicts_b), 2)

                # Different resource keys succeed concurrently (no global GUI lock!)
                other_keys = store.build_resource_keys(directory, ["src/b.py"], ["safari:window:2"])
                ok_other, _ = store.acquire_leases(conn, run_id="run-b", owner_step="EXECUTING", resource_keys=other_keys, now=1020, ttl_sec=100)
                self.assertTrue(ok_other)

                # Pausing run-a for quota automatically releases run-a's leases.
                store.commit_step(conn, "run-a", next_state="EXECUTING", reason="go", context={}, now=1025)
                store.commit_step(conn, "run-a", next_state="PAUSED_QUOTA", reason="429", context={}, pause_reason="quota_exhausted", resume_after=2000, now=1026)

                ok_b_after, _ = store.acquire_leases(conn, run_id="run-b", owner_step="EXECUTING", resource_keys=keys, now=1030, ttl_sec=50)
                self.assertTrue(ok_b_after)

                # Expired lease (1030 + 50 = 1080) is garbage-collected on next acquire at now=1080.
                ok_a_after_exp, _ = store.acquire_leases(conn, run_id="run-a", owner_step="EXECUTING", resource_keys=keys, now=1080, ttl_sec=100)
                self.assertTrue(ok_a_after_exp)


if __name__ == "__main__":
    unittest.main()
