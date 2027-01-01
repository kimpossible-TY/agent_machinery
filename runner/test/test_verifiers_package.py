"""Tests for the refactored omb_runner.verifiers package structure, re-exports, and mock.patch compatibility."""
import importlib
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from runner_test_case import IsolatedRunnerTestCase
from unittest import mock

from omb_runner import verifiers
from omb_runner.config import RunnerConfig


class VerifiersPackageTest(IsolatedRunnerTestCase):
    def test_dashboard_copy_failure_preserves_verifier_outcome(self):
        outcome = ([object()], "done", None)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "code-test-report.md").write_text("evidence")
            with (mock.patch.object(verifiers, "_run_code_test_isolated", return_value=outcome),
                  mock.patch.object(verifiers, "report_directory", return_value=root),
                  mock.patch.object(verifiers, "write_bytes_atomic", side_effect=OSError("read only")),
                  self.assertLogs(verifiers.__name__, level="WARNING")):
                actual = verifiers.run_specialized_verifier(
                    None, SimpleNamespace(state_dir=root), {"run_id": "test"}, {},
                    {"strategy": "code-test-isolated", "role": "code-tester"},
                    pick_candidate_fn=None, next_attempt_fn=None, now_fn=None)
            self.assertIs(actual, outcome)

    def test_package_layout_and_submodules(self):
        self.assertTrue(hasattr(verifiers, "__path__"))
        pkg_dir = Path(verifiers.__file__).resolve().parent
        self.assertEqual(pkg_dir.name, "verifiers")

        expected_submodules = (
            "specs",
            "common",
            "code_review",
            "code_test",
            "egm_docs",
            "gui",
            "gui_design",
        )
        for sub in expected_submodules:
            self.assertTrue((pkg_dir / f"{sub}.py").is_file(), f"missing submodule file: {sub}.py")
            mod = importlib.import_module(f"omb_runner.verifiers.{sub}")
            self.assertIsNotNone(mod)

    def test_public_and_test_referenced_reexports(self):
        required_symbols = (
            "VALID_STRATEGIES",
            "DEFAULT_TEST_PATHS",
            "EGM_PRESETS",
            "EGM_LENS_MAP",
            "IMPLEMENTER_REVIEW_CRITERIA",
            "MAX_FULL_DIFF_BYTES",
            "MAX_INLINE_DIFF_BYTES",
            "MAX_UNTRACKED_FILE_BYTES",
            "WORKTREE_IGNORED_DIR_NAMES",
            "WORKTREE_IGNORED_FILE_NAMES",
            "WORKTREE_IGNORED_COPY_PATTERNS",
            "MAX_DESIGN_SKILL_CHARS",
            "MAX_DESIGN_SKILLS_TOTAL_CHARS",
            "VerifierSpecError",
            "normalize_verification_specs",
            "resolve_effective_test_paths",
            "run_specialized_verifier",
            "run_cli",
            "_capture_diff_bundle",
            "_cleanup_isolated_worktree",
            "_is_allowed_test_path",
            "_snapshot_worktree_files",
            "_scope_unittest_discover_commands",
            "_run_fresh_verifier_cli",
            "_run_isolated_tester_cli",
            "_run_code_review_deep",
            "_run_code_test_isolated",
            "_run_egm_docs",
            "_run_gui_verify",
            "_run_gui_external",
            "_run_gui_design",
            "_resolve_design_skill_docs",
        )
        for name in required_symbols:
            self.assertTrue(hasattr(verifiers, name), f"omb_runner.verifiers missing re-export: {name}")

    def test_mock_patch_run_cli_propagates_to_submodules(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = RunnerConfig(state_dir=root / "state")
            run = {"run_id": "run-patch-test", "repo_root": str(root)}
            cand = {
                "executor": "codex",
                "model": "gpt-test",
                "effort": "low",
                "quota_group": "codex:default",
            }
            sentinel = SimpleNamespace(status="ok", session_id="s1")

            with mock.patch("omb_runner.verifiers.run_cli", return_value=sentinel) as patched_cli:
                started, finished, res = verifiers._run_fresh_verifier_cli(
                    cfg, run, "verify:test", cand, "prompt", 1, lambda: 100
                )
                self.assertEqual((started, finished), (100, 100))
                self.assertIs(res, sentinel)
                self.assertEqual(patched_cli.call_count, 1)

                started2, finished2, res2 = verifiers._run_isolated_tester_cli(
                    cfg, run, root, "verify:code-tester", cand, "prompt", 2, lambda: 200
                )
                self.assertEqual((started2, finished2), (200, 200))
                self.assertIs(res2, sentinel)
                self.assertEqual(patched_cli.call_count, 2)

    def test_auth_error_records_writer_committed_sequence(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = RunnerConfig(state_dir=Path(tmp) / "state")
            cand = {"id": "p1", "quota_group": "codex:default"}
            res = SimpleNamespace(status="auth_error")
            committed = {"updated_at": 1100, "availability_seq": 7, "applied": True, "stale": False}
            ctx = {"readiness_path": str(Path(tmp) / "readiness.json")}
            with mock.patch.object(verifiers.integrations, "update_readiness",
                                   return_value=(0, committed, "")):
                verifiers._record_quota_or_auth(cfg, "run-1", ctx, cand, res, 1100)
            self.assertEqual(ctx["auth_failed_seq"]["p1"], 7)
            # A delayed event superseded by a newer verification must not
            # bind the verification's sequence as the failure sequence.
            stale = {"updated_at": 1200, "availability_seq": 8, "applied": False, "stale": True}
            ctx2 = {"readiness_path": str(Path(tmp) / "readiness.json")}
            with mock.patch.object(verifiers.integrations, "update_readiness",
                                   return_value=(0, stale, "")):
                verifiers._record_quota_or_auth(cfg, "run-2", ctx2, cand, res, 1000)
            self.assertNotIn("p1", ctx2.get("auth_failed_seq", {}))

    def test_record_readiness_event_returns_writer_result_and_none_on_failure(self):
        from omb_runner.readiness_recovery import record_readiness_event
        ctx = {}
        committed = {"updated_at": 100, "availability_seq": 3, "applied": True, "stale": False}
        result = record_readiness_event(
            ctx, lambda _config, **_event: (0, committed, ""), None,
            event="auth_error", profile_id="p1", now=100)
        self.assertEqual(result, committed)
        self.assertNotIn("readiness_write_failures", ctx)
        failed = record_readiness_event(
            ctx, lambda _config, **_event: (1, {"reason_codes": ["readiness_lock_timeout"]}, ""), None,
            event="auth_error", profile_id="p1", now=100)
        self.assertIsNone(failed)
        self.assertEqual(ctx["readiness_write_failures"][0]["event"], "auth_error")

    def test_mock_patch_integrations_propagates_to_common(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = RunnerConfig(state_dir=Path(tmp) / "state")
            ctx = {"readiness_path": str(Path(tmp) / "readiness.json")}
            cand = {"id": "p1", "quota_group": "codex:default"}
            res = SimpleNamespace(status="quota_429", retry_after_sec=60)

            with mock.patch.object(verifiers.integrations, "update_readiness", return_value=(0, {}, "")) as patched_upd:
                verifiers._record_quota_or_auth(cfg, "run-1", ctx, cand, res, 1000)
                patched_upd.assert_called_once()
                self.assertIn("codex:default", ctx["blocked_quota_groups"])
                self.assertEqual(ctx["quota_resets"], [1060])
                patched_upd.reset_mock()
                patched_upd.return_value = (1, {"reason_codes": ["readiness_lock_timeout"]}, "")
                verifiers._record_quota_or_auth(cfg, "run-1", ctx, cand, res, 1001)
                self.assertEqual(patched_upd.call_count, 2)
                self.assertEqual(ctx["readiness_write_failures"][0]["blocked_until"], 1061)
                self.assertEqual(ctx["runtime_cooldowns"]["codex:default"], 1061)


if __name__ == "__main__":
    unittest.main()
