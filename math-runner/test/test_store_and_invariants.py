"""Unit tests for SQLite WAL store, transition invariants, and target resource leases."""
from __future__ import annotations

from contextlib import closing
import os
import sqlite3
import unittest

from math_runner import store

from helpers import cleanup_tree_with_unlink, make_case_dir


class StoreAndInvariantsTests(unittest.TestCase):
    def test_overlapping_rollback_snapshots_cannot_claim_different_files(self):
        with closing(store.connect(self.db_path)) as conn:
            def claim(rid, repo, filename, when):
                file = str(self.case_dir / repo / filename)
                store.create_run(conn, run_id=rid, target_file=file, repo_root=str(self.case_dir / repo),
                                 scope_mode="section", base_sha256="abc", context={}, authorized=True, now=when)
                return store.acquire_leases(conn, run_id=rid, owner_step="EXECUTION",
                                            resource_keys=store.build_target_lease_keys(file),
                                            now=when, ttl_sec=60)
            self.assertTrue(claim("a", "repo", "a.typ", 100)[0])
            self.assertTrue(claim("x", "other", "b.typ", 101)[0])
            for rid, repo in (("b", "repo"), ("c", "repo/sub")):
                ok, conflicts = claim(rid, repo, "b.typ", 102)
                self.assertFalse(ok)
                self.assertEqual([r["run_id"] for r in conflicts], ["a"])
            self.assertTrue(claim("d", "repo", "b.typ", 161)[0])

    def setUp(self) -> None:
        self.case_dir = make_case_dir("store")
        self.db_path = self.case_dir / "state" / "math_runner.sqlite3"

    def tearDown(self) -> None:
        cleanup_tree_with_unlink(self.case_dir)

    def test_omb_and_unrelated_databases_are_unchanged(self):
        for index, schema in enumerate((
            "CREATE TABLE runs (run_id TEXT, task_id TEXT, current_sha TEXT)",
            "CREATE TABLE assignments (task_id TEXT PRIMARY KEY)",
        )):
            db = self.case_dir / f"archive-{index}.db"
            with closing(sqlite3.connect(db)) as conn:
                conn.execute(schema)
            before = db.read_bytes()
            for read_only in (True, False):
                with self.assertRaisesRegex(store.StoreError, "not a Math Runner"):
                    with closing(store.connect(db, read_only=read_only)):
                        pass
                self.assertEqual(db.read_bytes(), before)

    def test_stale_pause_cannot_claim_a_lease_or_replace_a_newer_approval(self):
        with closing(store.connect(self.db_path)) as first, closing(store.connect(self.db_path)) as second:
            store.create_run(first, run_id="p", target_file="/repo/sec.typ", repo_root="/repo",
                             scope_mode="subsection", base_sha256="a", context={}, now=100)
            for state in ("SCOPE_VALIDATED", "MODEL_SELECTED", "PAUSED_APPROVAL"):
                store.commit_step(first, "p", next_state=state, reason="test", context={}, now=101)
            paused = store.load_run(first, "p")
            store.commit_step(second, "p", next_state="PAUSED_APPROVAL", reason="approved_by_operator",
                              pause_reason="approved_pending_execution", context={"answer": "yes"},
                              authorized=True, expected_run=paused, now=101)
            history = store.list_transition_events(second, "p")
            with self.assertRaises(store.StaleRunError):
                store.commit_step(first, "p", next_state="AUTHORING", reason="stale",
                                  context={"answer": "no"}, expected_run=paused,
                                  resume_lease=("RESUME", 60), now=101)
            self.assertEqual(store.load_run(second, "p")["context"], {"answer": "yes"})
            self.assertEqual(store.list_transition_events(second, "p"), history)
            self.assertIsNone(second.execute("SELECT 1 FROM resource_leases").fetchone())

    def test_authoring_architect_rewrite_and_scoped_fix_cannot_transition_directly_to_done(self) -> None:
        self.assertIn("ARCHITECT_REWRITE", store.ALL_STATES)
        self.assertIn(("ARCHITECT_REWRITE", "DONE"), store.FORBIDDEN_SKIP_TRANSITIONS)
        self.assertIn(("SCOPED_FIX_LOOP", "DONE"), store.FORBIDDEN_SKIP_TRANSITIONS)
        self.assertIn(("AUTHORING", "DONE"), store.FORBIDDEN_SKIP_TRANSITIONS)
        self.assertIn("ARCHITECT_REWRITE", store.VALID_TRANSITIONS["GATING"])

        with closing(store.connect(self.db_path)) as conn:
            store.create_run(
                conn,
                run_id="r-inv-1",
                target_file="/repo/sec.typ",
                repo_root="/repo",
                scope_mode="subsection",
                base_sha256="sha-0",
                context={"scope": {"mode": "subsection", "subsection_ids": ["S01"]}},
                authorized=True,
                now=100,
            )
            store.commit_step(conn, "r-inv-1", next_state="SCOPE_VALIDATED", reason="ok", context={}, now=101)
            store.commit_step(conn, "r-inv-1", next_state="MODEL_SELECTED", reason="ok", context={}, now=102)
            store.commit_step(conn, "r-inv-1", next_state="AUTHORING", reason="ok", context={}, now=103)

            # AUTHORING -> DONE is strictly forbidden
            with self.assertRaises(store.InvalidTransitionError):
                store.commit_step(
                    conn,
                    "r-inv-1",
                    next_state="DONE",
                    reason="illegal_skip_gate",
                    context={},
                    current_sha256="sha-1",
                    verified_gate_sha256="sha-1",
                    now=104,
                )

            # Move AUTHORING -> GATING -> ARCHITECT_REWRITE
            store.commit_step(
                conn,
                "r-inv-1",
                next_state="GATING",
                reason="authored",
                context={},
                current_sha256="sha-1",
                verified_gate_sha256=None,
                now=105,
            )
            # GATING -> DONE without matching verified_gate_sha256 is also forbidden
            with self.assertRaises(store.InvalidTransitionError):
                store.commit_step(
                    conn,
                    "r-inv-1",
                    next_state="DONE",
                    reason="unverified_sha",
                    context={},
                    current_sha256="sha-1",
                    verified_gate_sha256=None,
                    now=106,
                )

            store.commit_step(
                conn,
                "r-inv-1",
                next_state="ARCHITECT_REWRITE",
                reason="gate_failed_density",
                context={},
                now=106,
            )
            # ARCHITECT_REWRITE -> DONE is strictly forbidden
            with self.assertRaises(store.InvalidTransitionError):
                store.commit_step(
                    conn,
                    "r-inv-1",
                    next_state="DONE",
                    reason="illegal_architect_skip_gate",
                    context={},
                    current_sha256="sha-1b",
                    verified_gate_sha256="sha-1b",
                    now=106,
                )

            store.commit_step(
                conn,
                "r-inv-1",
                next_state="GATING",
                reason="architect_rewritten",
                context={},
                current_sha256="sha-1b",
                verified_gate_sha256=None,
                now=106,
            )

            store.commit_step(
                conn,
                "r-inv-1",
                next_state="SCOPED_FIX_LOOP",
                reason="gate_failed",
                context={},
                now=107,
            )
            # SCOPED_FIX_LOOP -> DONE is strictly forbidden
            with self.assertRaises(store.InvalidTransitionError):
                store.commit_step(
                    conn,
                    "r-inv-1",
                    next_state="DONE",
                    reason="illegal_fix_skip_gate",
                    context={},
                    current_sha256="sha-2",
                    verified_gate_sha256="sha-2",
                    now=108,
                )

            # Fresh GATING after SCOPED_FIX_LOOP with matching SHA reaches DONE
            store.commit_step(
                conn,
                "r-inv-1",
                next_state="GATING",
                reason="fixed",
                context={},
                current_sha256="sha-2",
                verified_gate_sha256=None,
                now=109,
            )
            final = store.commit_step(
                conn,
                "r-inv-1",
                next_state="DONE",
                reason="gate_passed",
                context={},
                current_sha256="sha-2",
                verified_gate_sha256="sha-2",
                now=110,
            )
            self.assertEqual(final["state"], "DONE")
            self.assertEqual(final["verified_gate_sha256"], "sha-2")

    def test_refuses_symlink_db_and_manages_target_leases(self) -> None:
        real_db = self.case_dir / "real.sqlite3"
        real_db.write_bytes(b"")
        sym_db = self.case_dir / "sym.sqlite3"
        os.symlink(real_db, sym_db)
        with self.assertRaises(store.StoreError):
            store.connect(sym_db)

        with closing(store.connect(self.db_path)) as conn:
            for rid in ("run-a", "run-b"):
                store.create_run(
                    conn,
                    run_id=rid,
                    target_file="/repo/ch4.typ",
                    repo_root="/repo",
                    scope_mode="section",
                    base_sha256="abc",
                    context={},
                    authorized=True,
                    now=200,
                )
            keys = store.build_target_lease_keys("/repo/ch4.typ")
            ok_a, conf_a = store.acquire_leases(conn, run_id="run-a", owner_step="EXEC", resource_keys=keys, now=200, ttl_sec=60)
            self.assertTrue(ok_a)
            self.assertEqual(conf_a, [])

            ok_b, conf_b = store.acquire_leases(conn, run_id="run-b", owner_step="EXEC", resource_keys=keys, now=210, ttl_sec=60)
            self.assertFalse(ok_b)
            self.assertEqual(len(conf_b), 1)
            self.assertEqual(conf_b[0]["run_id"], "run-a")

            # Lease expires after ttl_sec
            ok_b2, _ = store.acquire_leases(conn, run_id="run-b", owner_step="EXEC", resource_keys=keys, now=270, ttl_sec=60)
            self.assertTrue(ok_b2)


if __name__ == "__main__":
    unittest.main()
