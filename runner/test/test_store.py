from contextlib import closing
from pathlib import Path
import sqlite3
import stat
import tempfile
import threading
import unittest
from unittest import mock
from runner_test_case import IsolatedRunnerTestCase

from omb_runner import store


class StoreTests(IsolatedRunnerTestCase):
    def test_simultaneous_initial_connections_share_the_new_database(self):
        from concurrent.futures import ThreadPoolExecutor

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

    def test_math_and_unrelated_databases_are_unchanged(self):
        with tempfile.TemporaryDirectory() as root:
            for index, schema in enumerate((
                "CREATE TABLE runs (run_id TEXT, target_file TEXT, current_sha256 TEXT)",
                "CREATE TABLE assignments (task_id TEXT PRIMARY KEY)",
            )):
                db = Path(root) / f"archive-{index}.db"
                with closing(sqlite3.connect(db)) as conn:
                    conn.execute(schema)
                before = db.read_bytes()
                for read_only in (True, False):
                    with self.assertRaisesRegex(store.StoreError, "not an OMB Runner"):
                        with closing(store.connect(db, read_only=read_only)):
                            pass
                    self.assertEqual(db.read_bytes(), before)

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

    def test_directory_and_child_claims_conflict_in_either_order_without_partial_leases(self):
        with tempfile.TemporaryDirectory() as root, closing(store.connect(Path(root) / "state.db")) as conn:
            for rid in ("a", "b"):
                store.create_run(conn, run_id=rid, plan_id="p", task_id=rid, repo_root=root,
                                 base_sha="abc", context={}, authorized=True, now=100)

            def claim(rid, paths, resources=(), now=100):
                keys = store.build_resource_keys(root, paths, list(resources))
                return store.acquire_leases(conn, run_id=rid, owner_step="EXECUTING",
                                            resource_keys=keys, now=now, ttl_sec=50)

            for parent, child in [
                ("runner", "runner/src/store.py"),
                ("runner/src/store.py", "runner/src/"),
                ("run%_/.", "run%_/file"),
                (".", "runner/README.md"),
            ]:
                with self.subTest(held=parent, requested=child):
                    store.release_run_leases(conn, "a")
                    store.release_run_leases(conn, "b")
                    self.assertTrue(claim("a", [parent])[0])
                    ok, blocked = claim("b", [child, "other"], ["gui"])
                    self.assertFalse(ok)
                    self.assertEqual([r["run_id"] for r in blocked], ["a"])
                    self.assertIsNone(conn.execute(
                        "SELECT 1 FROM resource_leases WHERE run_id='b'"
                    ).fetchone())
                    self.assertTrue(claim("a", [child])[0])
                    self.assertTrue(claim("b", [parent], now=150)[0])

            store.release_run_leases(conn, "b")
            self.assertTrue(claim("a", ["src/a", "other"], ["device"])[0])
            self.assertTrue(claim("b", ["src/alpha", "other-2"], ["device/1"])[0])
            self.assertFalse(claim("b", ["src/a/file"])[0])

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

    def _create_paused_quota(self, conn, directory, run_id, *, now=1000):
        ctx = {"paused_from_state": "EXECUTING", "task_snapshot": {"write_paths": ["a.py", "b.py"], "resources": []}}
        store.create_run(
            conn, run_id=run_id, plan_id="p", task_id=run_id,
            repo_root=directory, base_sha="sha", context=ctx, authorized=True, now=now,
        )
        return store.commit_step(
            conn, run_id, next_state="PAUSED_QUOTA", reason="429",
            context=ctx, pause_reason="quota_exhausted", resume_after=now, now=now,
        )

    def test_stale_cancel_cannot_erase_concurrent_approval_and_owner(self):
        from omb_runner import state_machine
        with tempfile.TemporaryDirectory() as root:
            db = Path(root) / "runner.sqlite3"
            with closing(store.connect(db)) as conn, closing(store.connect(db)) as peer:
                queued = self._create_paused_quota(conn, root, "shared")
                paused = store.commit_step(
                    conn, "shared", next_state="PAUSED_APPROVAL", reason="approval",
                    context=queued["context"], now=1001, pause_reason="permission",
                )
                keys = store.build_resource_keys(root, ["a.py"], [])
                commit = store.commit_step

                def approve_before_cancel(connection, run_id, **kwargs):
                    if connection is conn and kwargs["next_state"] == "CANCELLED":
                        _, resumed, _ = store.resume_with_leases(
                            peer, run_id, expected_run=paused, next_state="EXECUTING",
                            reason="approved", context=dict(paused["context"], approval_note="continue"),
                            resource_keys=keys, ttl_sec=30, now=1002,
                        )
                        self.assertTrue(resumed)
                        store.claim_run_owner(peer, run_id, pid=4321, now=1002)
                    return commit(connection, run_id, **kwargs)

                with mock.patch.object(store, "commit_step", side_effect=approve_before_cancel):
                    with self.assertRaisesRegex(state_machine.RunnerError, "cancel_state_changed:EXECUTING"):
                        state_machine.cancel_run(conn, "shared", reason="cancel", now_fn=lambda: 1002)
                saved = store.load_run(conn, "shared")
                self.assertEqual((saved["state"], saved["owner_pid"]), ("EXECUTING", 4321))
                self.assertEqual(saved["context"]["approval_note"], "continue")
                held = conn.execute("SELECT resource_key FROM resource_leases WHERE run_id='shared'")
                self.assertEqual([row[0] for row in held], keys)
                self.assertFalse(conn.execute(
                    "SELECT 1 FROM transition_events WHERE run_id='shared' AND to_state='CANCELLED'"
                ).fetchone())

    def test_resume_with_leases_atomic_rollback_conflict_and_single_winner(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "runner.sqlite3"
            with closing(store.connect(db_path)) as conn:
                # 1. Injected EXECUTING transition failure rolls back all acquired leases.
                snap = self._create_paused_quota(conn, directory, "rollback-run", now=1000)
                keys = store.build_resource_keys(directory, ["a.py", "b.py"], [])
                conn.execute(
                    """
                    CREATE TRIGGER fail_executing BEFORE UPDATE ON runs
                    WHEN NEW.run_id = 'rollback-run' AND NEW.state = 'EXECUTING'
                    BEGIN
                      SELECT RAISE(ABORT, 'injected_transition_failure');
                    END
                    """
                )
                with self.assertRaises(sqlite3.IntegrityError):
                    store.resume_with_leases(
                        conn, "rollback-run", expected_run=snap, next_state="EXECUTING",
                        reason="resume", context=dict(snap["context"]), resource_keys=keys,
                        ttl_sec=100, now=1010,
                    )
                conn.execute("DROP TRIGGER fail_executing")
                self.assertEqual(store.load_run(conn, "rollback-run")["state"], "PAUSED_QUOTA")
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM resource_leases").fetchone()[0], 0)

                # 2. Normal resume transitions and acquires all leases atomically.
                resumed, did_transition, conflicts = store.resume_with_leases(
                    conn, "rollback-run", expected_run=snap, next_state="EXECUTING",
                    reason="resume", context=dict(snap["context"]), resource_keys=keys,
                    ttl_sec=100, now=1010,
                )
                self.assertTrue(did_transition)
                self.assertEqual(conflicts, [])
                self.assertEqual(resumed["state"], "EXECUTING")
                leases = conn.execute(
                    "SELECT resource_key, run_id FROM resource_leases ORDER BY resource_key"
                ).fetchall()
                self.assertEqual([(r["resource_key"], r["run_id"]) for r in leases], [(k, "rollback-run") for k in keys])

                # 3. Conflict leaves other owner's lease untouched and acquires no partial leases.
                other_snap = self._create_paused_quota(conn, directory, "conflict-run", now=1000)
                other_keys = store.build_resource_keys(directory, ["b.py", "c.py"], [])
                paused, other_did, other_conflicts = store.resume_with_leases(
                    conn, "conflict-run", expected_run=other_snap, next_state="EXECUTING",
                    reason="resume", context=dict(other_snap["context"]), resource_keys=other_keys,
                    ttl_sec=100, conflict_pending_step="MODEL_SELECTED", now=1020,
                )
                self.assertFalse(other_did)
                self.assertEqual(len(other_conflicts), 1)
                self.assertEqual(paused["state"], "PAUSED_APPROVAL")
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM resource_leases WHERE run_id='conflict-run'").fetchone()[0], 0
                )
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM resource_leases WHERE run_id='rollback-run'").fetchone()[0], 2
                )

                # 4. Cancelled before resume writes zero leases and returns CANCELLED.
                cancel_snap = self._create_paused_quota(conn, directory, "cancel-run", now=1000)
                cancel_keys = store.build_resource_keys(directory, ["x.py", "y.py"], [])
                with closing(store.connect(db_path)) as other:
                    store.commit_step(
                        other, "cancel-run", next_state="CANCELLED", reason="operator_cancel",
                        context=dict(cancel_snap["context"]), pause_reason=None, resume_after=None, now=1030,
                    )
                after_cancel, cancel_did, cancel_conflicts = store.resume_with_leases(
                    conn, "cancel-run", expected_run=cancel_snap, next_state="EXECUTING",
                    reason="resume", context=dict(cancel_snap["context"]), resource_keys=cancel_keys,
                    ttl_sec=100, now=1031,
                )
                self.assertFalse(cancel_did)
                self.assertEqual(cancel_conflicts, [])
                self.assertEqual(after_cancel["state"], "CANCELLED")
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM resource_leases WHERE run_id='cancel-run'").fetchone()[0], 0
                )

                # 5. Concurrent resume from two separate connections grants exactly one winner.
                race_snap = self._create_paused_quota(conn, directory, "race-run", now=1000)
                race_keys = store.build_resource_keys(directory, ["r1.py", "r2.py"], [])

            barrier = threading.Barrier(2)
            outcomes = []

            def worker():
                with closing(store.connect(db_path)) as wconn:
                    barrier.wait()
                    res = store.resume_with_leases(
                        wconn, "race-run", expected_run=race_snap, next_state="EXECUTING",
                        reason="resume", context=dict(race_snap["context"]), resource_keys=race_keys,
                        ttl_sec=100, now=1040,
                    )
                    outcomes.append(res)

            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=worker)
            t1.start()
            t2.start()
            t1.join(timeout=10)
            t2.join(timeout=10)
            self.assertEqual(len(outcomes), 2)
            self.assertEqual(sum(1 for _r, won, _c in outcomes if won), 1)
            self.assertTrue(all(r["state"] == "EXECUTING" for r, _won, _c in outcomes))
            with closing(store.connect(db_path)) as conn:
                events = store.list_transition_events(conn, "race-run")
                self.assertEqual([e["to_state"] for e in events], ["PAUSED_QUOTA", "EXECUTING"])
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM resource_leases WHERE run_id='race-run'").fetchone()[0], 2
                )


if __name__ == "__main__":
    unittest.main()
