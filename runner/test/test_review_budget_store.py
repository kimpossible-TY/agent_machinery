import sqlite3
import tempfile
import unittest
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from omb_runner import review_budget_store as rbs
from omb_runner import store


REPO = "owner/repo"
PR = 14

RESERVE = dict(
    repo_id=REPO,
    pr_number=PR,
    run_id="run-1",
    request_id="delivery-1",
    pr_request_id="repair-1",
    base_sha="base-1",
    head_sha="head-1",
    policy_id="policy-1",
    authorized=True,
)


class ReviewBudgetStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "runner.sqlite3"
        self.conn = store.connect(self.db_path)
        self.addCleanup(self.conn.close)
        self.addCleanup(self.tmp.cleanup)

    def init_pr(self, conn=None, limit=2, **kw):
        conn = conn or self.conn
        return rbs.initialize_pr_budget(
            conn, repo_id=kw.pop("repo_id", REPO), pr_number=kw.pop("pr_number", PR),
            pr_limit=limit, authorized=kw.pop("authorized", True), **kw,
        )

    def bind(self, conn=None, run_id="run-1", limit=2, **kw):
        conn = conn or self.conn
        return rbs.initialize_run_budget(
            conn, repo_id=kw.pop("repo_id", REPO), pr_number=kw.pop("pr_number", PR),
            run_id=run_id, run_limit=limit, authorized=kw.pop("authorized", True), **kw,
        )

    def setup_budget(self, pr_limit=2, run_limit=2, run_id="run-1"):
        self.init_pr(limit=pr_limit)
        return self.bind(run_id=run_id, limit=run_limit)

    def reserve(self, conn=None, **over):
        args = {**RESERVE, **over}
        return rbs.reserve(conn or self.conn, **args)

    def snapshot(self, conn=None, run_id="run-1", **kw):
        return rbs.get_budget(
            conn or self.conn,
            repo_id=kw.pop("repo_id", REPO), pr_number=kw.pop("pr_number", PR), run_id=run_id,
        )

    # --- initialization / scope binding -----------------------------------

    def test_explicit_init_and_no_implicit_authorization(self):
        with self.assertRaises(rbs.UnauthorizedError):
            self.init_pr(authorized=False)
        with self.assertRaises(rbs.BudgetNotInitializedError):
            self.snapshot()
        for bad_auth in (1, "true", None):
            with self.assertRaises(rbs.UnauthorizedError):
                self.init_pr(authorized=bad_auth)
        snap = self.init_pr(limit=2)
        self.assertEqual((snap.pr_remaining, snap.pr_version), (2, 1))
        # run binding requires init + explicit authorization
        with self.assertRaises(rbs.UnauthorizedError):
            self.bind(authorized=False)
        self.assertRaises(rbs.UnboundRunError, self.snapshot)

    def test_reinit_same_scope_never_reopens_pr(self):
        self.setup_budget(pr_limit=2, run_limit=2)
        self.reserve()
        again = self.init_pr(limit=2)
        self.assertEqual(again.pr_remaining, 1)  # spent credit not restored
        with self.assertRaises(rbs.ScopeConflictError):
            self.init_pr(limit=3)
        self.assertEqual(self.snapshot().pr_remaining, 1)

    def test_run_binding_immutable_and_other_run_does_not_reopen_pr(self):
        self.setup_budget(pr_limit=2, run_limit=2)
        self.reserve()
        resumed = self.bind(limit=2)  # same run resume: no reset
        self.assertEqual(resumed.run_remaining, 1)
        with self.assertRaises(rbs.ScopeConflictError):
            self.bind(limit=9)
        with self.assertRaises(rbs.ScopeConflictError):
            self.bind(policy_id="other-policy")
        # a genuinely new run gets its own run credit, PR stays spent
        new_run = self.bind(run_id="run-2", limit=5)
        self.assertEqual((new_run.run_remaining, new_run.pr_remaining), (5, 1))

    def test_scope_identity_validation(self):
        for bad_repo in ("", "  repo ", 1, None, True):
            with self.assertRaises(rbs.ReviewBudgetError):
                rbs.initialize_pr_budget(self.conn, repo_id=bad_repo, pr_number=1, pr_limit=1, authorized=True)
        for bad_pr in (0, -1, True, 1.0, "14", None, 2**63):
            with self.assertRaises(rbs.ReviewBudgetError):
                rbs.initialize_pr_budget(self.conn, repo_id=REPO, pr_number=bad_pr, pr_limit=1, authorized=True)
        scope = rbs.SqliteScope(REPO, PR)
        self.init_pr()
        # scope-object form works and is fixed at initialization
        snap = rbs.initialize_run_budget(
            self.conn, scope=scope, run_id="run-1", run_limit=1, authorized=True
        )
        self.assertEqual(snap.run_remaining, 1)
        with self.assertRaises(rbs.ReviewBudgetError):
            rbs.get_budget(self.conn, scope=scope, repo_id=REPO, pr_number=PR, run_id="run-1")

    # --- reserve: both counters, duplicate, conflict -----------------------

    def test_reserve_spends_both_counters_exactly_once_and_audits(self):
        self.setup_budget(pr_limit=2, run_limit=3)
        result = self.reserve()
        self.assertEqual(result.status, rbs.ReservationStatus.RESERVED)
        self.assertEqual((result.snapshot.run_remaining, result.snapshot.pr_remaining), (2, 1))
        self.assertEqual((result.snapshot.run_version, result.snapshot.pr_version), (2, 2))
        history = rbs.list_reservations(self.conn, repo_id=REPO, pr_number=PR)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["pr_request_id"], "repair-1")
        self.assertEqual(history[0]["run_id"], "run-1")
        self.assertEqual((history[0]["run_remaining_after"], history[0]["pr_remaining_after"]), (2, 1))

    def test_duplicate_retransmission_never_recharges_even_when_exhausted_or_stale(self):
        self.setup_budget(pr_limit=1, run_limit=1)
        self.reserve()
        dup = self.reserve()  # budget now exhausted, versions advanced
        self.assertTrue(dup.duplicate)
        self.assertEqual((dup.snapshot.run_remaining, dup.snapshot.pr_remaining), (0, 0))
        # even with a stale expected version
        dup = self.reserve(expected_pr_version=1, expected_run_version=1)
        self.assertTrue(dup.duplicate)
        # and with a per-delivery reissued request_id in a new run (same repair)
        self.bind(run_id="run-2", limit=4)
        dup = self.reserve(run_id="run-2", request_id="delivery-reissued")
        self.assertTrue(dup.duplicate)
        self.assertEqual((dup.snapshot.run_remaining, dup.snapshot.pr_remaining), (4, 0))
        self.assertEqual(len(rbs.list_reservations(self.conn, repo_id=REPO, pr_number=PR)), 1)

    def test_identifier_reuse_with_different_inputs_is_rejected(self):
        self.setup_budget()
        self.reserve()
        for over in (
            dict(head_sha="head-2"),
            dict(base_sha="base-2"),
            dict(policy_id="policy-2"),
        ):
            with self.assertRaises(rbs.ConflictError):
                self.reserve(**over)
        # delivery id reused for a different repair
        with self.assertRaises(rbs.ConflictError):
            self.reserve(pr_request_id="repair-2")
        self.assertEqual(self.snapshot().reservations, ("repair-1",))
        self.assertEqual((self.snapshot().run_remaining, self.snapshot().pr_remaining), (1, 1))

    def test_distinct_repair_in_new_run_is_a_new_charge_against_pr(self):
        self.setup_budget(pr_limit=2, run_limit=1)
        self.reserve()
        self.bind(run_id="run-2", limit=1)
        result = self.reserve(run_id="run-2", request_id="d2", pr_request_id="repair-2", head_sha="head-2")
        self.assertEqual(result.status, rbs.ReservationStatus.RESERVED)
        self.assertEqual((result.snapshot.run_remaining, result.snapshot.pr_remaining), (0, 0))

    def test_exhaustion_blocks_new_but_zero_snapshot_still_readable(self):
        self.setup_budget(pr_limit=1, run_limit=5)
        self.reserve()
        with self.assertRaises(rbs.BudgetExhaustedError):
            self.reserve(request_id="d2", pr_request_id="repair-2", head_sha="head-2")
        snap = self.snapshot()  # last review of the existing candidate stays possible
        self.assertEqual(snap.pr_remaining, 0)

    def test_run_exhaustion_blocks_even_with_pr_credit(self):
        self.setup_budget(pr_limit=5, run_limit=1)
        self.reserve()
        with self.assertRaises(rbs.BudgetExhaustedError):
            self.reserve(request_id="d2", pr_request_id="repair-2", head_sha="head-2")
        self.assertEqual(self.snapshot().pr_remaining, 4)

    def test_limit_zero_pr_and_run(self):
        self.setup_budget(pr_limit=0, run_limit=0)
        with self.assertRaises(rbs.BudgetExhaustedError):
            self.reserve()
        self.assertEqual(self.snapshot().pr_remaining, 0)

    def test_unbound_run_and_wrong_scope_are_rejected(self):
        self.init_pr(limit=2)
        self.bind(run_id="run-1", limit=2)
        with self.assertRaises(rbs.UnboundRunError):
            self.reserve(run_id="run-other")
        # a run bound to PR 14 is unknown in PR 15's scope
        self.init_pr(pr_number=15, limit=2)
        with self.assertRaises(rbs.UnboundRunError):
            self.reserve(pr_number=15)
        # a different repository identity is an independent, uninitialized scope
        with self.assertRaises(rbs.BudgetNotInitializedError):
            self.reserve(repo_id="owner/other")
        with self.assertRaises(rbs.BudgetNotInitializedError):
            self.reserve(pr_number=99)

    def test_unauthorized_reserve_charges_nothing(self):
        self.setup_budget()
        for bad in (False, 1, None, "yes"):
            with self.assertRaises(rbs.UnauthorizedError):
                self.reserve(authorized=bad)
        self.assertEqual((self.snapshot().run_remaining, self.snapshot().pr_remaining), (2, 2))

    def test_stale_versions_reject_new_reservation(self):
        self.setup_budget()
        with self.assertRaises(rbs.StaleVersionError):
            self.reserve(expected_pr_version=99)
        with self.assertRaises(rbs.StaleVersionError):
            self.reserve(expected_run_version=99)
        ok = self.reserve(expected_pr_version=1, expected_run_version=1)
        self.assertEqual(ok.status, rbs.ReservationStatus.RESERVED)
        with self.assertRaises(rbs.StaleVersionError):
            self.reserve(request_id="d2", pr_request_id="repair-2", head_sha="h2",
                         expected_pr_version=1)

    # --- amend --------------------------------------------------------------

    def test_amend_is_explicit_version_bound_and_idempotent(self):
        self.setup_budget(pr_limit=2, run_limit=5)
        self.reserve()
        snap = self.snapshot()
        with self.assertRaises(rbs.UnauthorizedError):
            rbs.amend_pr_limit(self.conn, repo_id=REPO, pr_number=PR, change_id="c1",
                               pr_remaining=3, authorized=False, expected_pr_version=snap.pr_version)
        with self.assertRaises(rbs.StaleVersionError):
            rbs.amend_pr_limit(self.conn, repo_id=REPO, pr_number=PR, change_id="c1",
                               pr_remaining=3, authorized=True, expected_pr_version=99)
        applied = rbs.amend_pr_limit(self.conn, repo_id=REPO, pr_number=PR, change_id="c1",
                                     pr_remaining=3, authorized=True, expected_pr_version=snap.pr_version)
        self.assertEqual(applied.status, rbs.AmendmentStatus.APPLIED)
        self.assertEqual(applied.snapshot.pr_remaining, 3)
        self.assertEqual(self.snapshot().run_remaining, 4)  # amend never touches run credit
        # replay after a further reservation: still a no-op duplicate
        self.reserve(request_id="d2", pr_request_id="repair-2", head_sha="h2")
        dup = rbs.amend_pr_limit(self.conn, repo_id=REPO, pr_number=PR, change_id="c1",
                                 pr_remaining=3, authorized=True, expected_pr_version=1)
        self.assertTrue(dup.duplicate)
        self.assertEqual(dup.snapshot.pr_remaining, 2)
        with self.assertRaises(rbs.ConflictError):
            rbs.amend_pr_limit(self.conn, repo_id=REPO, pr_number=PR, change_id="c1",
                               pr_remaining=9, authorized=True, expected_pr_version=dup.snapshot.pr_version)
        # reservation history untouched by amendments
        self.assertEqual(self.snapshot().reservations, ("repair-1", "repair-2"))
        self.assertEqual(self.snapshot().amendments, (("c1", 3),))

    # --- validation of integers / keys --------------------------------------

    def test_integer_validation_bool_float_negative_and_overflow(self):
        for bad in (True, False, 1.0, -1, "2", None, 2**63, 2**64):
            with self.assertRaises(rbs.ReviewBudgetError):
                self.init_pr(limit=bad)
        self.init_pr(limit=2**63 - 1)  # SQLite max is accepted
        for bad in (True, 2.5, -1, 2**63):
            with self.assertRaises(rbs.ReviewBudgetError):
                self.bind(limit=bad)
        for bad_key in ("", "  x", "x ", 1, True, None):
            with self.assertRaises(rbs.ReviewBudgetError):
                self.reserve(request_id=bad_key)
            with self.assertRaises(rbs.ReviewBudgetError):
                self.reserve(pr_request_id=bad_key)
            with self.assertRaises(rbs.ReviewBudgetError):
                self.reserve(run_id=bad_key)
        with self.assertRaises(rbs.ReviewBudgetError):
            rbs.amend_pr_limit(self.conn, repo_id=REPO, pr_number=PR, change_id="c",
                               pr_remaining=True, authorized=True, expected_pr_version=1)

    def test_corrupt_stored_values_are_not_promoted(self):
        self.setup_budget()
        self.conn.execute(
            "UPDATE review_budget_runs SET run_remaining = 99 WHERE repo_id = ? AND pr_number = ?",
            (REPO, PR),
        )
        with self.assertRaises(rbs.CorruptStateError):
            self.snapshot()
        with self.assertRaises(rbs.CorruptStateError):
            self.reserve()
        self.conn.execute(
            "UPDATE review_budget_runs SET run_remaining = 2 WHERE repo_id = ? AND pr_number = ?",
            (REPO, PR),
        )
        self.conn.execute("UPDATE review_budget_prs SET pr_remaining = 'corrupt'")
        with self.assertRaises(rbs.CorruptStateError):
            self.snapshot()

    # --- transactions ---------------------------------------------------------

    def test_participates_in_caller_transaction_and_rolls_back_with_it(self):
        self.setup_budget()
        with self.assertRaises(RuntimeError):
            with store.transaction(self.conn):
                self.reserve()
                raise RuntimeError("caller aborts")
        snap = self.snapshot()
        self.assertEqual((snap.run_remaining, snap.pr_remaining, snap.reservations), (2, 2, ()))
        with store.transaction(self.conn):
            self.reserve()
        snap = self.snapshot()
        self.assertEqual((snap.run_remaining, snap.pr_remaining), (1, 1))

    def test_failure_inside_caller_transaction_leaves_no_partial_write(self):
        self.setup_budget(pr_limit=1, run_limit=1)
        self.reserve()
        with store.transaction(self.conn):
            with self.assertRaises(rbs.BudgetExhaustedError):
                self.reserve(request_id="d2", pr_request_id="repair-2", head_sha="h2")
            # caller transaction still usable and commits nothing new
        snap = self.snapshot()
        self.assertEqual(snap.reservations, ("repair-1",))
        self.assertEqual((snap.run_remaining, snap.pr_remaining), (0, 0))

    def test_reserve_inside_commit_step_style_transaction(self):
        # Mirror store.commit_step's transaction body: reserve participates
        # in the same BEGIN IMMEDIATE transaction as the run-state update.
        run = store.create_run(
            self.conn, run_id="run-1", plan_id="p", task_id="t",
            repo_root=self.tmp.name, base_sha="base-1", context={}, authorized=True, now=1000,
        )
        self.setup_budget()
        with store.transaction(self.conn):
            result = self.reserve()
            self.assertTrue(result.status is rbs.ReservationStatus.RESERVED)
            self.conn.execute("UPDATE runs SET state = 'PLAN_VALIDATED' WHERE run_id = 'run-1'")
        self.assertEqual(store.load_run(self.conn, "run-1")["state"], "PLAN_VALIDATED")
        self.assertEqual(self.snapshot().pr_remaining, 1)
        self.assertEqual(run["state"], "INIT")

    def test_restart_persistence_across_connections(self):
        self.setup_budget()
        self.reserve()
        self.conn.close()
        with closing(store.connect(self.db_path)) as conn:
            snap = self.snapshot(conn)
            self.assertEqual((snap.run_remaining, snap.pr_remaining), (1, 1))
            dup = rbs.reserve(conn, **{**RESERVE, "request_id": "redelivered"})
            self.assertTrue(dup.duplicate)

    # --- concurrency ----------------------------------------------------------

    def test_concurrent_last_credit_exactly_one_wins(self):
        self.init_pr(limit=1)
        runs = [f"run-{i}" for i in range(6)]
        for rid in runs:
            self.bind(run_id=rid, limit=3)

        def attempt(i):
            with closing(store.connect(self.db_path)) as conn:
                try:
                    rbs.reserve(
                        conn, repo_id=REPO, pr_number=PR, run_id=runs[i],
                        request_id=f"d-{i}", pr_request_id=f"repair-{i}",
                        base_sha="b", head_sha=f"h-{i}", policy_id="p", authorized=True,
                    )
                    return "reserved"
                except rbs.BudgetExhaustedError:
                    return "exhausted"

        with ThreadPoolExecutor(max_workers=6) as pool:
            outcomes = list(pool.map(attempt, range(6)))
        self.assertEqual(outcomes.count("reserved"), 1)
        self.assertEqual(outcomes.count("exhausted"), 5)
        self.assertEqual(len(rbs.list_reservations(self.conn, repo_id=REPO, pr_number=PR)), 1)

    def test_concurrent_same_key_retransmission_charges_once(self):
        self.setup_budget(pr_limit=3, run_limit=3)

        def attempt(_i):
            with closing(store.connect(self.db_path)) as conn:
                return rbs.reserve(conn, **RESERVE).status

        with ThreadPoolExecutor(max_workers=6) as pool:
            outcomes = list(pool.map(attempt, range(6)))
        self.assertEqual(outcomes.count(rbs.ReservationStatus.RESERVED), 1)
        self.assertEqual(outcomes.count(rbs.ReservationStatus.DUPLICATE), 5)
        snap = self.snapshot()
        self.assertEqual((snap.run_remaining, snap.pr_remaining), (2, 2))

    def test_different_prs_have_independent_budgets(self):
        for pr_no in (14, 15):
            self.init_pr(pr_number=pr_no, limit=1)
            self.bind(pr_number=pr_no, run_id="run-1", limit=1)
            args = {**RESERVE, "pr_number": pr_no}
            result = rbs.reserve(self.conn, **args)
            self.assertEqual(result.status, rbs.ReservationStatus.RESERVED)
        self.assertEqual(self.snapshot(pr_number=14).pr_remaining, 0)
        self.assertEqual(self.snapshot(pr_number=15).pr_remaining, 0)

    def test_partially_missing_schema_is_corruption_not_fresh_budget(self):
        self.setup_budget()
        self.reserve()
        self.conn.execute("DROP TABLE review_budget_amendments")
        with self.assertRaises(rbs.CorruptStateError):
            self.reserve(request_id="d2", pr_request_id="repair-2", head_sha="h2")
        with self.assertRaises(rbs.CorruptStateError):
            rbs.ensure_schema(self.conn)

    def test_plain_sqlite3_connection_without_store_connect(self):
        plain = sqlite3.connect(self.db_path)
        try:
            self.init_pr(conn=plain, limit=1)
            self.bind(conn=plain, limit=1)
            result = rbs.reserve(plain, **RESERVE)
            self.assertEqual(result.status, rbs.ReservationStatus.RESERVED)
            self.assertEqual(self.snapshot(plain).pr_remaining, 0)
        finally:
            plain.close()

    def test_conservation_one_segment_used_plus_remaining(self):
        # Without amendments: initial == used (reservations) + remaining, both counters.
        self.setup_budget(pr_limit=3, run_limit=2)
        self.reserve()
        self.reserve(request_id="d2", pr_request_id="repair-2", head_sha="h2")
        snap = self.snapshot()
        self.assertEqual(3 - snap.pr_remaining, 2)
        self.assertEqual(2 - snap.run_remaining, 2)
        self.assertEqual(len(snap.reservations), 2)
        self.assertEqual(3 - snap.pr_remaining, len(snap.reservations))

    # --- commit failure / rollback -------------------------------------------

    def test_commit_failure_rolls_back_and_connection_is_reusable(self):
        self.setup_budget(pr_limit=2, run_limit=2)
        repo_literal = REPO.replace("'", "''")
        self.conn.execute(
            "CREATE TRIGGER inject_deferred_fk_failure "
            "AFTER INSERT ON review_budget_reservations BEGIN "
            "INSERT INTO review_budget_amendments "
            "(repo_id, pr_number, change_id, pr_remaining_before, pr_remaining_after, "
            "pr_version_before, pr_version_after, created_at) "
            f"VALUES ('{repo_literal}', 999, 'orphan', 0, 0, 1, 1, 0); END"
        )
        self.conn.execute("PRAGMA defer_foreign_keys=ON")
        self.assertEqual(self.conn.execute("PRAGMA defer_foreign_keys").fetchone()[0], 1)
        with self.assertRaises(rbs.ReviewBudgetError):
            self.reserve()
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.conn.execute("PRAGMA defer_foreign_keys").fetchone()[0], 0)
        snap = self.snapshot()
        self.assertEqual((snap.pr_remaining, snap.run_remaining), (2, 2))
        self.assertEqual((snap.pr_version, snap.run_version), (1, 1))
        self.assertEqual(snap.reservations, ())
        self.assertEqual(snap.amendments, ())

        self.conn.execute("DROP TRIGGER inject_deferred_fk_failure")
        first = self.reserve()
        self.assertEqual(first.status, rbs.ReservationStatus.RESERVED)
        self.assertEqual((first.snapshot.pr_remaining, first.snapshot.run_remaining), (1, 1))
        dup = self.reserve()
        self.assertTrue(dup.duplicate)
        self.assertEqual((dup.snapshot.pr_remaining, dup.snapshot.run_remaining), (1, 1))
        self.assertEqual(len(rbs.list_reservations(self.conn, repo_id=REPO, pr_number=PR)), 1)

    # --- delivery aliases / cross-owner collisions ---------------------------

    def test_duplicate_delivery_ownership_and_reissued_alias_across_reopen(self):
        self.setup_budget(pr_limit=4, run_limit=10)
        self.reserve(request_id="d1", pr_request_id="A", head_sha="hA")
        self.reserve(request_id="d2", pr_request_id="B", head_sha="hB")
        with self.assertRaises(rbs.ConflictError):
            self.reserve(request_id="d2", pr_request_id="A", head_sha="hA")
        with self.assertRaises(rbs.ConflictError):
            self.reserve(request_id="d1", pr_request_id="C", head_sha="hC")
        snap = self.snapshot()
        self.assertEqual((snap.pr_remaining, snap.run_remaining), (2, 8))
        self.assertEqual(snap.reservations, ("A", "B"))

        self.conn.close()
        self.conn = store.connect(self.db_path)
        self.addCleanup(self.conn.close)
        dup = self.reserve(request_id="d3", pr_request_id="A", head_sha="hA")
        self.assertTrue(dup.duplicate)
        self.assertEqual((dup.snapshot.pr_remaining, dup.snapshot.run_remaining), (2, 8))

        self.conn.close()
        self.conn = store.connect(self.db_path)
        self.addCleanup(self.conn.close)
        with self.assertRaises(rbs.ConflictError):
            self.reserve(request_id="d3", pr_request_id="C", head_sha="hC")
        with self.assertRaises(rbs.ConflictError):
            self.reserve(request_id="d2", pr_request_id="A", head_sha="hA")
        dup_again = self.reserve(request_id="d3", pr_request_id="A", head_sha="hA")
        self.assertTrue(dup_again.duplicate)
        final = self.snapshot()
        self.assertEqual((final.pr_remaining, final.run_remaining), (2, 8))
        self.assertEqual(final.reservations, ("A", "B"))
        self.assertEqual(len(rbs.list_reservations(self.conn, repo_id=REPO, pr_number=PR)), 2)

    def test_four_table_database_reopens_and_adds_delivery_bindings(self):
        self.setup_budget(pr_limit=3, run_limit=3)
        self.reserve()
        self.conn.execute("DROP TABLE review_budget_deliveries")
        self.conn.close()
        with closing(store.connect(self.db_path)) as reopened:
            snap = rbs.get_budget(reopened, repo_id=REPO, pr_number=PR, run_id="run-1")
            self.assertEqual((snap.pr_remaining, snap.run_remaining), (2, 2))
            self.assertEqual(snap.reservations, ("repair-1",))
            listing = rbs.list_reservations(reopened, repo_id=REPO, pr_number=PR)
            self.assertEqual([row["request_id"] for row in listing], ["delivery-1"])
            dup = rbs.reserve(reopened, **{**RESERVE, "request_id": "delivery-reissued"})
            self.assertTrue(dup.duplicate)
        with closing(store.connect(self.db_path)) as reopened_again:
            with self.assertRaises(rbs.ConflictError):
                rbs.reserve(
                    reopened_again,
                    **{
                        **RESERVE,
                        "request_id": "delivery-reissued",
                        "pr_request_id": "repair-2",
                        "head_sha": "head-2",
                    },
                )
            snap = rbs.get_budget(reopened_again, repo_id=REPO, pr_number=PR, run_id="run-1")
            self.assertEqual((snap.pr_remaining, snap.run_remaining), (2, 2))

    # --- consistent reads ----------------------------------------------------

    def test_get_budget_uses_single_wal_read_snapshot(self):
        self.init_pr(limit=1)
        self.bind(run_id="run-1", limit=2)
        with closing(store.connect(self.db_path)) as other:
            fired = []
            outcomes = []

            def interleave(sql):
                if not fired and "FROM review_budget_runs" in sql:
                    fired.append(sql)
                    outcomes.append(
                        rbs.reserve(
                            other,
                            repo_id=REPO,
                            pr_number=PR,
                            run_id="run-1",
                            request_id="d-other",
                            pr_request_id="repair-other",
                            base_sha="base-1",
                            head_sha="head-other",
                            policy_id="policy-1",
                            authorized=True,
                        ).status
                    )

            self.conn.set_trace_callback(interleave)
            try:
                snap = self.snapshot()
            finally:
                self.conn.set_trace_callback(None)
        self.assertEqual(len(fired), 1)
        self.assertEqual(outcomes, [rbs.ReservationStatus.RESERVED])
        self.assertEqual(
            (
                snap.pr_remaining,
                snap.pr_version,
                snap.run_remaining,
                snap.run_version,
                snap.reservations,
                snap.exhausted,
            ),
            (1, 1, 2, 1, (), False),
        )
        after = self.snapshot()
        self.assertEqual(
            (
                after.pr_remaining,
                after.pr_version,
                after.run_remaining,
                after.run_version,
                after.reservations,
                after.exhausted,
            ),
            (0, 2, 1, 2, ("repair-other",), True),
        )

    # --- persisted history corruption ----------------------------------------

    def test_corrupt_pr_request_id_cannot_reopen_spent_repair(self):
        self.setup_budget(pr_limit=3, run_limit=3)
        self.reserve()
        self.conn.execute(
            "UPDATE review_budget_reservations SET pr_request_id = '' "
            "WHERE repo_id = ? AND pr_number = ?",
            (REPO, PR),
        )
        with self.assertRaises(rbs.CorruptStateError):
            self.reserve(request_id="d2")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM review_budget_reservations").fetchone()[0], 1
        )
        pr_row = tuple(
            self.conn.execute(
                "SELECT pr_remaining, state_version FROM review_budget_prs "
                "WHERE repo_id = ? AND pr_number = ?",
                (REPO, PR),
            ).fetchone()
        )
        run_row = tuple(
            self.conn.execute(
                "SELECT run_remaining, state_version FROM review_budget_runs "
                "WHERE repo_id = ? AND pr_number = ? AND run_id = ?",
                (REPO, PR, "run-1"),
            ).fetchone()
        )
        self.assertEqual((pr_row, run_row), ((2, 2), (2, 2)))

    def test_corrupt_reservation_history_rejected_before_charge_or_listing(self):
        self.setup_budget(pr_limit=4, run_limit=4)
        self.reserve()
        columns = (
            "seq", "repo_id", "pr_number", "run_id", "request_id", "pr_request_id",
            "base_sha", "head_sha", "policy_id", "run_remaining_after",
            "pr_remaining_after", "run_version_after", "pr_version_after", "created_at",
        )
        original = tuple(
            self.conn.execute(
                "SELECT seq, repo_id, pr_number, run_id, request_id, pr_request_id, base_sha, head_sha, "
                "policy_id, run_remaining_after, pr_remaining_after, run_version_after, "
                "pr_version_after, created_at FROM review_budget_reservations WHERE seq = 1"
            ).fetchone()
        )
        corruptions = (
            ("seq", -1),
            ("run_id", ""),
            ("request_id", ""),
            ("pr_request_id", ""),
            ("base_sha", ""),
            ("head_sha", ""),
            ("policy_id", ""),
            ("run_remaining_after", "corrupt"),
            ("pr_remaining_after", "corrupt"),
            ("run_version_after", "corrupt"),
            ("pr_version_after", "corrupt"),
            ("created_at", "corrupt"),
        )

        def force_update(column, value):
            self.conn.execute("PRAGMA foreign_keys=OFF")
            try:
                self.conn.execute(
                    f"UPDATE review_budget_reservations SET {column} = ? "
                    "WHERE repo_id = ? AND pr_number = ?",
                    (value, REPO, PR),
                )
            finally:
                self.conn.execute("PRAGMA foreign_keys=ON")

        for index, (column, bad) in enumerate(corruptions):
            with self.subTest(column=column):
                force_update(column, bad)
                try:
                    with self.assertRaises(rbs.CorruptStateError):
                        rbs.list_reservations(self.conn, repo_id=REPO, pr_number=PR)
                    with self.assertRaises(rbs.CorruptStateError):
                        self.snapshot()
                    with self.assertRaises(rbs.CorruptStateError):
                        self.reserve(
                            request_id=f"d-new-{index}",
                            pr_request_id=f"repair-new-{index}",
                            head_sha=f"head-new-{index}",
                        )
                    self.assertEqual(
                        self.conn.execute("SELECT COUNT(*) FROM review_budget_reservations").fetchone()[0],
                        1,
                    )
                    pr_row = tuple(
                        self.conn.execute(
                            "SELECT pr_remaining, state_version FROM review_budget_prs "
                            "WHERE repo_id = ? AND pr_number = ?",
                            (REPO, PR),
                        ).fetchone()
                    )
                    run_row = tuple(
                        self.conn.execute(
                            "SELECT run_remaining, state_version FROM review_budget_runs "
                            "WHERE repo_id = ? AND pr_number = ? AND run_id = ?",
                            (REPO, PR, "run-1"),
                        ).fetchone()
                    )
                    self.assertEqual((pr_row, run_row), ((3, 2), (3, 2)))
                finally:
                    force_update(column, original[columns.index(column)])

    def test_corrupt_amendment_history_rejected_before_charge_or_snapshot(self):
        self.setup_budget(pr_limit=4, run_limit=4)
        self.reserve()
        applied = rbs.amend_pr_limit(
            self.conn,
            repo_id=REPO,
            pr_number=PR,
            change_id="c1",
            pr_remaining=3,
            authorized=True,
            expected_pr_version=2,
        )
        self.assertEqual(applied.status, rbs.AmendmentStatus.APPLIED)
        columns = (
            "seq", "repo_id", "pr_number", "change_id", "pr_remaining_before",
            "pr_remaining_after", "pr_version_before", "pr_version_after", "created_at",
        )
        original = tuple(
            self.conn.execute(
                "SELECT seq, repo_id, pr_number, change_id, pr_remaining_before, pr_remaining_after, "
                "pr_version_before, pr_version_after, created_at "
                "FROM review_budget_amendments WHERE seq = 1"
            ).fetchone()
        )
        corruptions = (
            ("seq", -1),
            ("change_id", ""),
            ("pr_remaining_before", "corrupt"),
            ("pr_remaining_after", "corrupt"),
            ("pr_version_before", "corrupt"),
            ("pr_version_after", "corrupt"),
            ("created_at", "corrupt"),
        )
        for index, (column, bad) in enumerate(corruptions):
            with self.subTest(column=column):
                self.conn.execute(
                    f"UPDATE review_budget_amendments SET {column} = ? "
                    "WHERE repo_id = ? AND pr_number = ?",
                    (bad, REPO, PR),
                )
                try:
                    with self.assertRaises(rbs.CorruptStateError):
                        rbs.list_reservations(self.conn, repo_id=REPO, pr_number=PR)
                    with self.assertRaises(rbs.CorruptStateError):
                        self.snapshot()
                    with self.assertRaises(rbs.CorruptStateError):
                        self.reserve(
                            request_id=f"d-new-{index}",
                            pr_request_id=f"repair-new-{index}",
                            head_sha=f"head-new-{index}",
                        )
                    self.assertEqual(
                        self.conn.execute("SELECT COUNT(*) FROM review_budget_reservations").fetchone()[0],
                        1,
                    )
                    self.assertEqual(
                        self.conn.execute("SELECT COUNT(*) FROM review_budget_amendments").fetchone()[0],
                        1,
                    )
                    pr_row = tuple(
                        self.conn.execute(
                            "SELECT pr_remaining, state_version FROM review_budget_prs "
                            "WHERE repo_id = ? AND pr_number = ?",
                            (REPO, PR),
                        ).fetchone()
                    )
                    run_row = tuple(
                        self.conn.execute(
                            "SELECT run_remaining, state_version FROM review_budget_runs "
                            "WHERE repo_id = ? AND pr_number = ? AND run_id = ?",
                            (REPO, PR, "run-1"),
                        ).fetchone()
                    )
                    self.assertEqual((pr_row, run_row), ((3, 3), (3, 2)))
                finally:
                    self.conn.execute(
                        f"UPDATE review_budget_amendments SET {column} = ? "
                        "WHERE repo_id = ? AND pr_number = ?",
                        (original[columns.index(column)], REPO, PR),
                    )


if __name__ == "__main__":
    unittest.main()
