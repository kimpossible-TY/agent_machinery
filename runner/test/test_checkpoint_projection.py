"""SQLite regressions for checkpoint evidence projected into work-item results."""

from contextlib import closing
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from runner_test_case import IsolatedRunnerTestCase

from omb_runner import state_machine, store, work_items
from omb_runner.config import RunnerConfig
from omb_runner.review_scope import (
    MALFORMED_LEASE_PREFIX,
    MALFORMED_VERIFICATION_PREFIX,
)

A = "a" * 40
B = "b" * 40
C = "c" * 40


class CheckpointProjectionTestCase(IsolatedRunnerTestCase):
    def _setup_verifying(
        self,
        tmp,
        ctx,
        *,
        run_id="run-projection",
        item="item-projection",
        roles=("code",),
        work_item_id=None,
    ):
        config = RunnerConfig(state_dir=Path(tmp) / "state", db_path=Path(tmp) / "state" / "db.sqlite3")
        conn = store.connect(config.db_path)
        if work_item_id is not None:
            store.register_work_item(
                conn, work_item_id=work_item_id, project_id="proj", title="Projection",
                acceptance=["candidate passes"], now=1,
            )
            work_items.select_candidate(
                conn, work_item_id, A, list(roles), "pm", "initial", 2,
            )
        store.create_run(
            conn, run_id=run_id, plan_id="plan", task_id="task",
            repo_root=str(tmp), base_sha=A, context=ctx,
            work_item_id=work_item_id, authorized=True, now=100,
        )
        run = store.load_run(conn, run_id)
        for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "VERIFYING"):
            run = store.commit_step(
                conn, run_id, next_state=state, reason="setup",
                context=dict(run["context"]), current_sha=A, now=101,
            )
        return config, conn, run

    def _task(self, **extra):
        task = {
            "task_id": "task", "goal": "verify", "acceptance": ["check the diff"],
            "write_paths": [], "resources": [],
        }
        task.update(extra)
        return task

    def _clean_ctx(self, **extra):
        ctx = {
            "task_snapshot": self._task(),
            "verification_specs": [],
            "verification_results": {},
            "gate_summary": None,
        }
        ctx.update(extra)
        return ctx

    def _assert_item_untouched(self, conn, item):
        events = work_items.history(conn, item)
        self.assertEqual([e["type"] for e in events], ["work_item.started"])
        status = work_items.status(conn, item, 300)
        self.assertEqual(status["state"], "in_progress")
        self.assertIsNone(status["last_reached"])
        self.assertEqual(
            [check["status"] for check in status["checks"]],
            ["no_evidence"] * len(status["checks"]),
        )

    def _assert_terminal_cleanup(self, conn, run_id):
        row = conn.execute(
            "SELECT state,pause_reason,resume_after,owner_pid,heartbeat_at "
            "FROM runs WHERE run_id=?", (run_id,),
        ).fetchone()
        self.assertEqual(row["state"], "BLOCKED")
        self.assertIsNone(row["pause_reason"])
        self.assertIsNone(row["resume_after"])
        self.assertIsNone(row["owner_pid"])
        self.assertIsNone(row["heartbeat_at"])
        leases = conn.execute(
            "SELECT COUNT(*) FROM resource_leases WHERE run_id=?", (run_id,),
        ).fetchone()[0]
        self.assertEqual(leases, 0)


class CompoundMalformedCheckpointTests(CheckpointProjectionTestCase):
    def test_verifying_blocks_malformed_verification_and_truthy_results_atomically(self):
        cases = (
            ("verification", MALFORMED_VERIFICATION_PREFIX,
             lambda task: task.update(verification="malformed")),
            ("resources", MALFORMED_LEASE_PREFIX,
             lambda task: task.update(resources="malformed")),
        )
        for label, expected_reason, corrupt_task in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                task = self._task()
                corrupt_task(task)
                ctx = self._clean_ctx(
                    task_snapshot=task,
                    verification_results="malformed-results",
                    pending_approval_step="VERIFYING",
                    pending_spec_approval={"paths": ["spec.md"]},
                    question="awaiting approval",
                    paused_from_state="MODEL_SELECTED",
                )
                config, conn, run = self._setup_verifying(
                    tmp, ctx, work_item_id="item-compound",
                )
                try:
                    store.acquire_leases(
                        conn, run_id=run["run_id"], owner_step="verify",
                        resource_keys=["res:shared"], now=102,
                    )
                    store.claim_run_owner(conn, run["run_id"], pid=999999, now=102)
                    before = store.list_transition_events(conn, run["run_id"])
                    forbidden = mock.Mock(side_effect=AssertionError("must not run downstream or CLI"))
                    with mock.patch.object(state_machine, "run_cli", forbidden), \
                            mock.patch.object(state_machine, "_verification_preflight", forbidden), \
                            mock.patch.object(state_machine, "_policy_snapshot", forbidden), \
                            mock.patch.object(state_machine.integrations, "repo_status", forbidden), \
                            mock.patch.object(
                                state_machine.integrations, "run_verification_command", forbidden,
                            ):
                        out = state_machine._handle_verifying(
                            conn, config, run, now_fn=lambda: 200,
                        )
                    forbidden.assert_not_called()
                    self.assertEqual(out["state"], "BLOCKED", out)
                finally:
                    conn.close()

                with closing(store.connect(config.db_path)) as verify:
                    persisted = store.load_run(verify, run["run_id"])
                    events = store.list_transition_events(verify, run["run_id"])
                    self.assertEqual(persisted["state"], "BLOCKED")
                    self.assertEqual(len(events), len(before) + 1, events)
                    self.assertEqual(
                        (events[-1]["from_state"], events[-1]["to_state"], events[-1]["reason"]),
                        ("VERIFYING", "BLOCKED", expected_reason),
                    )
                    saved_ctx = persisted["context"]
                    self.assertEqual(saved_ctx["task_snapshot"], task)
                    self.assertEqual(saved_ctx["verification_results"], "malformed-results")
                    self.assertIsNone(saved_ctx["pending_approval_step"])
                    self.assertIsNone(saved_ctx["pending_spec_approval"])
                    self.assertIsNone(saved_ctx["question"])
                    self.assertIsNone(saved_ctx["paused_from_state"])
                    self._assert_terminal_cleanup(verify, run["run_id"])
                    self._assert_item_untouched(verify, "item-compound")


class EvidenceContainerValidationTests(CheckpointProjectionTestCase):
    def test_commit_step_rejects_truthy_wrong_result_containers_without_crash(self):
        for label, bad in (
            ("string", "malformed-results"),
            ("list", ["malformed-results"]),
            ("int", 7),
            ("bool", True),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                ctx = self._clean_ctx(
                    verification_results=bad,
                    pending_approval_step="VERIFYING",
                    question="awaiting approval",
                )
                config, conn, run = self._setup_verifying(
                    tmp, ctx, work_item_id="item-container",
                )
                try:
                    store.acquire_leases(
                        conn, run_id=run["run_id"], owner_step="verify",
                        resource_keys=["res:shared"], now=102,
                    )
                    saved = store.commit_step(
                        conn, run["run_id"], next_state="BLOCKED",
                        reason="malformed_checkpoint_evidence",
                        context=dict(run["context"]), now=200,
                    )
                    self.assertEqual(saved["state"], "BLOCKED")
                finally:
                    conn.close()
                with closing(store.connect(config.db_path)) as verify:
                    persisted = store.load_run(verify, run["run_id"])
                    self.assertEqual(persisted["state"], "BLOCKED")
                    self.assertEqual(persisted["context"]["verification_results"], bad)
                    events = store.list_transition_events(verify, run["run_id"])
                    self.assertEqual(
                        [(e["from_state"], e["to_state"]) for e in events[-1:]],
                        [("VERIFYING", "BLOCKED")],
                    )
                    self._assert_terminal_cleanup(verify, run["run_id"])
                    self._assert_item_untouched(verify, "item-container")

    def test_commit_step_rejects_wrong_role_checkout_proof_without_crash_or_pass(self):
        for label, proofs in (
            ("string", "malformed-proof"),
            ("list", ["code"]),
            ("int", 7),
            ("bool", True),
            ("wrong_sha", {"code": B}),
            ("null_proof", {"code": None}),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                ctx = self._clean_ctx()
                config, conn, run = self._setup_verifying(
                    tmp, ctx, work_item_id="item-proof",
                )
                try:
                    next_ctx = dict(run["context"])
                    next_ctx["verification_results"] = {
                        "code": {"checked_sha": A, "verdict": "pass"},
                    }
                    next_ctx["work_item_role_checkouts"] = proofs
                    record = store.AttemptRecord("verify:code", 1, "ok", 10, 11, exit_code=0)
                    saved = store.commit_step(
                        conn, run["run_id"], next_state="GATING",
                        reason="verifying_complete", context=next_ctx,
                        attempt_record=record, now=200,
                    )
                    self.assertEqual(saved["state"], "GATING", saved)
                finally:
                    conn.close()
                with closing(store.connect(config.db_path)) as verify:
                    persisted = store.load_run(verify, run["run_id"])
                    self.assertEqual(persisted["state"], "GATING")
                    self._assert_item_untouched(verify, "item-proof")

    def test_commit_step_tolerates_malformed_prior_container_and_keeps_failing_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._clean_ctx(verification_results="malformed-prior")
            config, conn, run = self._setup_verifying(tmp, ctx, work_item_id="item-prior")
            try:
                prior = conn.execute(
                    "SELECT context_json FROM runs WHERE run_id=?", (run["run_id"],),
                ).fetchone()
                self.assertIn("malformed-prior", prior["context_json"])
                next_ctx = dict(run["context"])
                next_ctx["verification_results"] = {
                    "code": {
                        "checked_sha": A, "verdict": "fail",
                        "findings": ["SHOULD_FIX: preserved defect"],
                    },
                }
                next_ctx["work_item_role_checkouts"] = {"code": A}
                saved = store.commit_step(
                    conn, run["run_id"], next_state="GATING",
                    reason="verifying_complete", context=next_ctx, now=200,
                )
                self.assertEqual(saved["state"], "GATING")
            finally:
                conn.close()
            with closing(store.connect(config.db_path)) as verify:
                status = work_items.status(verify, "item-prior", 300)
                checks = {c["criterion"]: c for c in status["checks"]}
                self.assertEqual(checks["code"]["status"], "fail")
                self.assertEqual(
                    checks["code"]["evidence"][0]["verdict"], "fail",
                )
                self.assertNotEqual(status["state"], "reached")
                self.assertEqual(
                    [e["type"] for e in work_items.history(verify, "item-prior")],
                    ["work_item.started", "work_item.checked"],
                )

    def test_wrong_sibling_proof_does_not_drop_healthy_failing_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._clean_ctx()
            config, conn, run = self._setup_verifying(
                tmp, ctx, item="item-mixed", work_item_id="item-mixed",
                roles=("code", "gui"),
            )
            try:
                next_ctx = dict(run["context"])
                next_ctx["verification_results"] = {
                    "code": {
                        "checked_sha": A, "verdict": "fail",
                        "findings": ["SHOULD_FIX: genuine failure"],
                    },
                    "gui": {"checked_sha": A, "verdict": "pass"},
                }
                next_ctx["work_item_role_checkouts"] = {"code": A, "gui": B}
                store.commit_step(
                    conn, run["run_id"], next_state="GATING",
                    reason="verifying_complete", context=next_ctx, now=200,
                )
            finally:
                conn.close()
            with closing(store.connect(config.db_path)) as verify:
                status = work_items.status(verify, "item-mixed", 300)
                checks = {c["criterion"]: c for c in status["checks"]}
                self.assertEqual(checks["code"]["status"], "fail")
                self.assertEqual(checks["gui"]["status"], "no_evidence")
                self.assertNotEqual(status["state"], "reached")

    def test_valid_linked_work_item_control_records_exactly_one_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._clean_ctx()
            config, conn, run = self._setup_verifying(tmp, ctx, work_item_id="item-valid")
            try:
                next_ctx = dict(run["context"])
                next_ctx["verification_results"] = {
                    "code": {"checked_sha": A, "verdict": "pass"},
                }
                next_ctx["work_item_role_checkouts"] = {"code": A}
                record = store.AttemptRecord("verify:code", 1, "ok", 10, 11, exit_code=0)
                saved = store.commit_step(
                    conn, run["run_id"], next_state="GATING",
                    reason="verifying_complete", context=next_ctx,
                    attempt_record=record, now=200,
                )
                self.assertEqual(saved["state"], "GATING")
            finally:
                conn.close()
            with closing(store.connect(config.db_path)) as verify:
                status = work_items.status(verify, "item-valid", 300)
                self.assertEqual(status["state"], "reached")
                self.assertEqual([c["status"] for c in status["checks"]], ["pass"])
                evidence = status["checks"][0]["evidence"][0]
                self.assertEqual(evidence["run_id"], run["run_id"])
                self.assertEqual(evidence["step_name"], "verify:code")
                self.assertEqual(evidence["attempt"], 1)
                events = work_items.history(verify, "item-valid")
                self.assertEqual(
                    [e["type"] for e in events],
                    ["work_item.started", "work_item.checked", "work_item.goal_reached"],
                )


class EligibleResultsProjectionTests(unittest.TestCase):
    def test_live_and_replay_reject_wrong_containers_and_preserve_valid_records(self):
        result = {"code": {"checked_sha": A, "verdict": "fail"}}
        valid = {
            "verification_results": result,
            "verification_preflight": {"candidate_sha": A, "dirty": False},
            "work_item_role_checkouts": {"code": A},
        }
        self.assertEqual(work_items.eligible_results(valid, A), result)
        self.assertEqual(work_items.eligible_results(valid, A, replay=True), result)

        wrong_containers = ("malformed", ["malformed"], 7, True)
        for bad in wrong_containers:
            with self.subTest(field="verification_results", bad=bad):
                ctx = {**valid, "verification_results": bad}
                self.assertEqual(work_items.eligible_results(ctx, A), {})
                self.assertEqual(work_items.eligible_results(ctx, A, replay=True), {})
            with self.subTest(field="work_item_role_checkouts", bad=bad):
                ctx = {**valid, "work_item_role_checkouts": bad}
                self.assertEqual(work_items.eligible_results(ctx, A), {})
                self.assertEqual(work_items.eligible_results(ctx, A, replay=True), {})
            with self.subTest(field="verification_preflight", bad=bad):
                ctx = {**valid, "verification_preflight": bad}
                self.assertEqual(work_items.eligible_results(ctx, A, replay=True), {})
            with self.subTest(field="gate_summary", bad=bad):
                ctx = {**valid, "gate_summary": bad}
                self.assertEqual(work_items.eligible_results(ctx, A, replay=True), {})
            with self.subTest(field="gate_checks", bad=bad):
                ctx = {**valid, "gate_summary": {"checks": bad}}
                self.assertEqual(work_items.eligible_results(ctx, A, replay=True), {})
            with self.subTest(field="gate_repo_status", bad=bad):
                ctx = {**valid, "gate_summary": {"checks": {"repo_status": bad}}}
                self.assertEqual(work_items.eligible_results(ctx, A, replay=True), {})

        for bad in (None, False, "", []):
            with self.subTest(field="nested_gate_checks", bad=bad):
                ctx = {**valid, "gate_summary": {"checks": bad}}
                self.assertEqual(work_items.eligible_results(ctx, A, replay=True), {})
            with self.subTest(field="nested_gate_repo_status", bad=bad):
                ctx = {**valid, "gate_summary": {"checks": {"repo_status": bad}}}
                self.assertEqual(work_items.eligible_results(ctx, A, replay=True), {})

        wrong_proof = {**valid, "work_item_role_checkouts": {"code": B}}
        self.assertEqual(work_items.eligible_results(wrong_proof, A), {})
        self.assertEqual(work_items.eligible_results(wrong_proof, A, replay=True), {})

        legacy = {
            "verification_results": result,
            "verification_preflight": {"candidate_sha": A, "dirty": False},
        }
        self.assertEqual(work_items.eligible_results(legacy, A, replay=True), result)
        self.assertEqual(
            work_items.eligible_results(
                {**legacy, "work_item_verified_checkout": B}, A, replay=True,
            ),
            {},
        )

    def test_replay_valid_gate_and_mismatched_gate_semantics(self):
        result = {"code": {"checked_sha": A, "verdict": "pass"}}
        ctx = {
            "verification_results": result,
            "verification_preflight": {"candidate_sha": A, "dirty": False},
            "work_item_role_checkouts": {"code": A},
            "gate_summary": {"checks": {"repo_status": {"head": A, "dirty": False}}},
        }
        self.assertEqual(work_items.eligible_results(ctx, A, replay=True), result)
        for gate in (
            {"head": B, "dirty": False},
            {"head": A, "dirty": True},
        ):
            bad = {**ctx, "gate_summary": {"checks": {"repo_status": gate}}}
            self.assertEqual(work_items.eligible_results(bad, A, replay=True), {})

    def test_record_results_rejects_non_mapping_containers(self):
        class DummyConn:
            def execute(self, *args, **kwargs):
                raise AssertionError("malformed containers must not touch the database")

        work_items.record_results(
            DummyConn(), "run", A, [], "malformed", "malformed-prior", 1,
        )


if __name__ == "__main__":
    unittest.main()
