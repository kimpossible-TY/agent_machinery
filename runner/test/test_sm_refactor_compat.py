"""Compatibility and lifecycle-hook tests for state_machine modularization."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from runner_test_case import IsolatedRunnerTestCase
from unittest.mock import MagicMock, patch

from omb_runner import prompts, push_gate, state_machine, store
from omb_runner.config import RunnerConfig


SAMPLE_TASK = {
    "task_id": "T-1",
    "goal": "Refactor state machine cleanly",
    "write_paths": ["src/a.py"],
    "acceptance": ["All tests pass"],
    "verification": ["python3 -m unittest"],
    "resources": [],
}


class TestStateMachineRefactorCompat(IsolatedRunnerTestCase):
    def test_prompts_reexports_identity(self):
        self.assertIs(state_machine.FIX_RETRY_GUIDANCE, prompts.FIX_RETRY_GUIDANCE)
        self.assertIs(state_machine._build_worker_prompt, prompts._build_worker_prompt)
        self.assertIs(state_machine._build_verifier_prompt, prompts._build_verifier_prompt)
        self.assertIs(state_machine._review_gate_summary, prompts._review_gate_summary)

    def test_push_gate_reexports_identity(self):
        self.assertIs(state_machine.RunnerError, push_gate.RunnerError)
        self.assertIs(state_machine.verify_push, push_gate.verify_push)
        self.assertIs(state_machine.install_pre_push_hook, push_gate.install_pre_push_hook)
        self.assertIs(state_machine._git_name_only_paths, push_gate._git_name_only_paths)
        self.assertIs(state_machine._git_modified_or_deleted_paths, push_gate._git_modified_or_deleted_paths)
        self.assertIs(state_machine._compute_spec_change_fingerprint, push_gate._compute_spec_change_fingerprint)
        self.assertIs(state_machine._has_valid_spec_change_approval, push_gate._has_valid_spec_change_approval)
        self.assertIs(state_machine._sh_double_quote, push_gate._sh_double_quote)
        self.assertIs(state_machine._is_dirty_review_only_run, push_gate._is_dirty_review_only_run)
        self.assertIs(state_machine._has_passing_branch_deep_review, push_gate._has_passing_branch_deep_review)

    def test_direct_prompt_and_push_gate_helpers(self):
        wp = prompts._build_worker_prompt(
            SAMPLE_TASK,
            review_gate=prompts._review_gate_summary({"verification_roles": ["code-reviewer"]}),
        )
        self.assertIn("Refactor state machine cleanly", wp)
        self.assertIn("BLOCKER", wp)

        vp = prompts._build_verifier_prompt(
            SAMPLE_TASK,
            {"role": "code-reviewer", "read_only": True, "resources": []},
            worker_result={"status": "completed"},
            current_sha="abc123",
        )
        self.assertIn("code-reviewer", vp)
        self.assertIn("abc123", vp)

        self.assertEqual(push_gate._sh_double_quote('a"b$c`d\\e'), '"a\\"b\\$c\\`d\\\\e"')
        self.assertTrue(
            push_gate._has_valid_spec_change_approval(
                {"context": {"spec_change_approval": {"approved": True, "paths": ["s.md"], "fingerprint": "fp", "sha": "abc"}}},
                spec_paths=["s.md"],
                fingerprint="fp",
                sha="abc",
            )
        )

    def test_patch_propagation_through_state_machine(self):
        fake_verifiers = MagicMock()
        fake_verifiers.IMPLEMENTER_REVIEW_CRITERIA = ("CUSTOM_CRITERION_MARKER",)
        with patch.object(state_machine, "verifiers", fake_verifiers):
            prompt = prompts._build_worker_prompt(SAMPLE_TASK)
        self.assertIn("CUSTOM_CRITERION_MARKER", prompt)

        with tempfile.TemporaryDirectory() as tmp:
            fake_proc = MagicMock(returncode=0, stdout="deadbeef\n", stderr="")
            fake_store = MagicMock()
            fake_store.list_runs_for_canonical_repo.return_value = []
            with patch.object(state_machine.subprocess, "run", return_value=fake_proc) as mock_run, \
                 patch.object(state_machine, "store", fake_store):
                res = push_gate.verify_push(None, RunnerConfig(state_dir=Path(tmp) / "state"), repo_root=tmp, sha="HEAD")
            self.assertFalse(res["passed"])
            self.assertEqual(res["reason"], "missing_done_run_for_sha")
            self.assertTrue(mock_run.called)
            fake_store.list_runs_for_canonical_repo.assert_called_once()


class TestDriveOwnerHeartbeatLifecycle(IsolatedRunnerTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = RunnerConfig(state_dir=self.root / "state", db_path=self.root / "state" / "runner.sqlite")
        self.conn = store.connect(self.cfg.db_path)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _create_run(self, run_id: str, state: str = "GATING") -> dict:
        store.create_run(
            self.conn,
            run_id=run_id,
            plan_id="plan-1",
            task_id="T-1",
            repo_root=str(self.root),
            base_sha="aaa111",
            context={"task_snapshot": SAMPLE_TASK},
            authorized=True,
            max_retries=1,
            now=1000,
        )
        if state != "INIT":
            self.conn.execute("UPDATE runs SET state = ? WHERE run_id = ?", (state, run_id))
            self.conn.commit()
        return store.load_run(self.conn, run_id)

    def test_drive_claims_touches_and_clears_owner(self):
        self._create_run("run-lifecycle", state="GATING")
        observed_during_handler: list[tuple[int | None, int | None]] = []
        ticks = iter([2000, 2001, 2002, 2003, 2004])

        def fake_gating(conn, config, run, now_fn):
            loaded = store.load_run(conn, run["run_id"])
            observed_during_handler.append((loaded["owner_pid"], loaded["heartbeat_at"]))
            return store.commit_step(
                conn,
                run["run_id"],
                next_state="DONE",
                reason="test_done",
                context=dict(run["context"]),
                now=int(now_fn()),
            )

        with patch.dict(state_machine.HANDLERS, {"GATING": fake_gating}), \
             patch.object(state_machine.store, "claim_run_owner", wraps=store.claim_run_owner) as mock_claim, \
             patch.object(state_machine.store, "touch_run_heartbeat", wraps=store.touch_run_heartbeat) as mock_touch, \
             patch.object(state_machine.store, "clear_run_owner", wraps=store.clear_run_owner) as mock_clear:
            summary = state_machine.drive(self.conn, self.cfg, "run-lifecycle", now_fn=lambda: next(ticks))

        self.assertEqual(summary["state"], "DONE")
        self.assertEqual(observed_during_handler, [(os.getpid(), 2001)])
        mock_claim.assert_called_once_with(self.conn, "run-lifecycle", pid=os.getpid(), now=2000)
        self.assertEqual(mock_touch.call_count, 2)
        mock_clear.assert_called_once_with(self.conn, "run-lifecycle")

        after = store.load_run(self.conn, "run-lifecycle")
        self.assertIsNone(after["owner_pid"])
        self.assertIsNone(after["heartbeat_at"])

    def test_drive_clears_owner_on_exception_without_masking(self):
        self._create_run("run-boom", state="GATING")

        def boom(conn, config, run, now_fn):
            raise RuntimeError("handler_exploded")

        with patch.dict(state_machine.HANDLERS, {"GATING": boom}), \
             patch.object(state_machine.store, "clear_run_owner", side_effect=RuntimeError("clear_failed")) as mock_clear:
            with self.assertRaisesRegex(RuntimeError, "handler_exploded"):
                state_machine.drive(self.conn, self.cfg, "run-boom", now_fn=lambda: 3000)
        mock_clear.assert_called_once_with(self.conn, "run-boom")

    def test_drive_skips_claim_when_already_terminal(self):
        self._create_run("run-done", state="DONE")
        with patch.object(state_machine.store, "claim_run_owner") as mock_claim:
            summary = state_machine.drive(self.conn, self.cfg, "run-done", now_fn=lambda: 4000)
        self.assertEqual(summary["state"], "DONE")
        mock_claim.assert_not_called()


if __name__ == "__main__":
    unittest.main()
