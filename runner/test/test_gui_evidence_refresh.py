"""Regression tests coupling GUI caches to verification evidence invalidation."""
from contextlib import closing
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from runner_test_case import IsolatedRunnerTestCase

from omb_runner import state_machine, store
from omb_runner.config import RunnerConfig


class GuiEvidenceRefreshTests(IsolatedRunnerTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.state = self.root / "state"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Runner Tests")
        self.git("config", "user.email", "tests@example.com")
        (self.repo / "code.py").write_text("value = 1\n", encoding="utf-8")
        self.git("add", "code.py")
        self.git("commit", "-qm", "Initial")
        self.git("checkout", "-qb", "feature")
        (self.repo / "code.py").write_text("value = 2\n", encoding="utf-8")
        self.git("commit", "-qam", "Change")
        self.head = self.git("rev-parse", "HEAD")
        self.config = RunnerConfig(
            state_dir=self.state, db_path=self.state / "runner.sqlite3",
        )
        status = patch.object(
            state_machine.integrations, "repo_status", side_effect=self.repo_status,
        )
        status.start()
        self.addCleanup(status.stop)

    def git(self, *args):
        return subprocess.run(
            ["git", "--no-optional-locks", *args],
            cwd=self.repo, check=True, capture_output=True, text=True,
        ).stdout.strip()

    def repo_status(self, config, repo, **kwargs):
        return 0, {"status": "ok", "result": {
            "head": self.git("rev-parse", "HEAD"),
            "dirty": bool(self.git("status", "--porcelain")),
            "changes": [],
        }}, ""

    def stale_gui_context(self):
        return {
            "gui_results_submitted": True,
            "gui_background_completed": True,
            "gui_background_failed": True,
            "gui_background_results_path": str(self.root / "old-results.json"),
            "gui_passed_cases": {
                "case-a": {"id": "case-a", "status": "passed"},
            },
            "gui_deferred_cases": ["case-b"],
            "gui_built_sha": self.head,
            "gui_built_cmd_sha256": "a" * 64,
            "gui_bound_acceptance_plan_path": str(self.root / "old-bound.json"),
            "gui_bound_plan_sha": self.head,
        }

    def assert_gui_evidence_cleared(self, ctx):
        self.assertFalse(ctx.get("gui_results_submitted"))
        self.assertFalse(ctx.get("gui_background_completed"))
        self.assertFalse(ctx.get("gui_background_failed"))
        self.assertIsNone(ctx.get("gui_background_results_path"))
        self.assertEqual(ctx.get("gui_passed_cases"), {})
        self.assertEqual(ctx.get("gui_deferred_cases"), [])
        self.assertIsNone(ctx.get("gui_built_sha"))
        self.assertIsNone(ctx.get("gui_built_cmd_sha256"))
        self.assertIsNone(ctx.get("gui_bound_acceptance_plan_path"))
        self.assertIsNone(ctx.get("gui_bound_plan_sha"))

    def legacy_preflight(self):
        return {
            "base_sha": self.head,
            "candidate_sha": self.head,
            "dirty": False,
            "fingerprint": "legacy-format-hash",
            "results": [],
            "failures": [],
            "invariant_results": [],
            "warnings": [],
        }

    def create_run(self, run_id, context, state_path=("VERIFYING",)):
        with closing(store.connect(self.config.db_path)) as conn:
            run = store.create_run(
                conn, run_id=run_id, plan_id="p", task_id="t",
                repo_root=str(self.repo), base_sha=self.head, context=context,
                max_retries=0, now=1, authorized=True,
            )
            for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", *state_path):
                run = store.commit_step(
                    conn, run["run_id"], next_state=state, reason="fixture",
                    current_sha=self.head, context=context, now=1,
                )
            return run

    def test_verifying_preflight_refresh_clears_gui_build_plan_and_passed_cases(self):
        ctx = {
            "task_snapshot": {
                "goal": "refresh GUI evidence", "acceptance": ["fresh GUI evidence"],
                "verification": ["true"], "write_paths": [],
            },
            "verification_roles": [], "verification_specs": [],
            "verification_results": {"gui-background": {"verdict": "pass"}},
            "review_only": True,
            "verification_preflight": self.legacy_preflight(),
            **self.stale_gui_context(),
        }
        run = self.create_run("verify-refresh-gui", ctx)
        with closing(store.connect(self.config.db_path)) as conn:
            updated = state_machine._handle_verifying(
                conn, self.config, run, lambda: 2,
            )
        self.assertIn(updated["state"], ("VERIFYING", "GATING"), updated)
        updated_ctx = updated["context"]
        self.assertNotIn("verification_results", updated_ctx)
        self.assert_gui_evidence_cleared(updated_ctx)
        self.assertEqual(
            updated_ctx["verification_preflight"].get("snapshot_version"),
            state_machine.integrations.POLICY_SNAPSHOT_VERSION,
        )

    def test_gating_missing_preflight_refresh_clears_gui_state(self):
        policy = {
            "version": 1,
            "merge_review_profile": "test-profile",
            "stages": {
                "slice": {}, "pr": {"test_commands": ["true"]},
                "merge": {"test_commands": ["true"]},
            },
        }
        plan = state_machine._verification_plan(
            policy, "pr", ["code.py"], [], self.head,
        )
        ctx = {
            "task_snapshot": {
                "goal": "gate refresh", "acceptance": ["fresh gate"],
                "verification": [], "write_paths": [],
            },
            "review_only": True,
            "verification_policy": policy,
            "verification_plan": plan,
            "explicit_verification_specs": [],
            "verification_specs": plan["verification_specs"],
            "verification_roles": [s["role"] for s in plan["verification_specs"]],
            "verification_results": {"gui-background": {"verdict": "pass"}},
            **self.stale_gui_context(),
        }
        run = self.create_run("gate-policy-refresh-gui", ctx, ("VERIFYING", "GATING"))
        with closing(store.connect(self.config.db_path)) as conn:
            updated = state_machine._handle_gating(conn, self.config, run, lambda: 2)
        self.assertEqual(updated["state"], "VERIFYING", updated)
        self.assertNotIn("verification_results", updated["context"])
        self.assert_gui_evidence_cleared(updated["context"])

    def test_gating_legacy_preflight_refresh_clears_gui_state(self):
        spec = {
            "role": "code-reviewer", "strategy": "standard", "read_only": True,
            "resources": [], "profile": "test-profile", "required": True,
        }
        stale_result = {
            "role": "code-reviewer", "verdict": "pass", "findings": [],
            "checked_sha": self.head, "evidence": ["old"], "unverified_items": [],
            "next_action": None,
        }
        ctx = {
            "task_snapshot": {
                "goal": "legacy gate refresh", "acceptance": ["fresh gate"],
                "verification": ["true"], "write_paths": [],
            },
            "review_only": True,
            "verification_roles": ["code-reviewer"],
            "verification_specs": [spec],
            "verification_results": {"code-reviewer": stale_result},
            "verification_preflight": self.legacy_preflight(),
            **self.stale_gui_context(),
        }
        run = self.create_run(
            "gate-legacy-refresh-gui", ctx, ("VERIFYING", "GATING"),
        )
        with closing(store.connect(self.config.db_path)) as conn:
            updated = state_machine._handle_gating(conn, self.config, run, lambda: 2)
        self.assertEqual(updated["state"], "VERIFYING", updated)
        self.assertNotIn("verification_results", updated["context"])
        self.assert_gui_evidence_cleared(updated["context"])

    def test_same_input_verification_resume_preserves_gui_caches(self):
        spec = {
            "role": "gui-background", "strategy": "gui-background",
            "read_only": False, "resources": [], "profile": "test-profile",
            "required": True,
        }
        gui_result = {
            "role": "gui-background", "verdict": "pass", "findings": [],
            "checked_sha": self.head, "evidence": ["old"], "unverified_items": [],
            "next_action": None,
        }
        preflight = {
            "base_sha": self.head,
            "candidate_sha": self.head,
            "dirty": False,
            "fingerprint": state_machine._policy_snapshot(str(self.repo), self.head),
            "snapshot_version": state_machine.integrations.POLICY_SNAPSHOT_VERSION,
            "results": [], "failures": [], "invariant_results": [], "warnings": [],
        }
        gui_state = self.stale_gui_context()
        ctx = {
            "task_snapshot": {
                "goal": "same input resume", "acceptance": ["preserve GUI cache"],
                "verification": [], "write_paths": [],
            },
            "review_only": True,
            "verification_roles": ["gui-background"],
            "verification_specs": [spec],
            "verification_results": {"gui-background": gui_result},
            "verification_preflight": preflight,
            **gui_state,
        }
        run = self.create_run("verify-same-input-gui", ctx)
        with closing(store.connect(self.config.db_path)) as conn, patch.object(
            state_machine, "_verification_preflight",
            side_effect=AssertionError("same-input resume must not refresh preflight"),
        ):
            updated = state_machine._handle_verifying(
                conn, self.config, run, lambda: 2,
            )
        self.assertEqual(updated["state"], "GATING", updated)
        for key, expected in gui_state.items():
            self.assertEqual(updated["context"].get(key), expected, key)

    def test_fix_loop_resets_same_gui_evidence_set(self):
        ctx = {
            "task_snapshot": {
                "goal": "fix loop reset", "acceptance": ["clear GUI cache"],
                "verification": [], "write_paths": [],
            },
            "candidates": [],
            "verification_results": {"gui-background": {"verdict": "pass"}},
            "verifier_substeps": {"gui-background": {"finders": {}}},
            "fix_feedback": {"failures": [{"gate": "verifying", "reason": "stale"}]},
            **self.stale_gui_context(),
        }
        run = self.create_run("fix-loop-gui-reset", ctx, (
            "VERIFYING", "GATING", "FIX_LOOP",
        ))
        with closing(store.connect(self.config.db_path)) as conn:
            updated = state_machine._handle_fix_loop(
                conn, self.config, run, lambda: 2,
            )
        self.assertEqual(updated["context"]["verification_results"], {})
        self.assert_gui_evidence_cleared(updated["context"])


if __name__ == "__main__":
    unittest.main()
