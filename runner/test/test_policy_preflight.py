from contextlib import closing, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from omb_runner import cli, state_machine, store, verifiers
from omb_runner.adapters import CliResult
from omb_runner.config import RunnerConfig


class PolicyPreflightTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.state = self.root / "state"
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Runner Tests")
        self.git("config", "user.email", "tests@example.com")
        source = self.repo / "code.py"
        source.write_text("value = 1\n", encoding="utf-8")
        self.git("add", "code.py")
        self.git("commit", "-qm", "Initial")
        self.git("checkout", "-qb", "feature")
        source.write_text("value = 2\n", encoding="utf-8")
        self.git("commit", "-qam", "Change code")
        self.catalog = self.root / "catalog.json"
        self.catalog.write_text(json.dumps({"profiles": [{
            "id": "test-profile", "executor": "codex", "model": "test",
            "effort": "high", "quota_group": "test", "environment": "local",
            "availability": "available", "tools": ["repository", "shell"],
        }]}), encoding="utf-8")
        status = patch.object(state_machine.integrations, "repo_status", side_effect=self.repo_status)
        status.start()
        self.addCleanup(status.stop)
        # Omit readiness resolution so only the test fixture catalog is used.
        selector = patch.object(
            state_machine, "_resolve_selector_paths",
            return_value=(str(self.catalog), None, str(self.root / "selector.db")),
        )
        selector.start()
        self.addCleanup(selector.stop)

    def git(self, *args):
        return subprocess.run(
            ["git", "--no-optional-locks", *args],
            cwd=self.repo, check=True, capture_output=True, text=True,
        ).stdout.strip()

    def repo_status(self, config, repo, **kwargs):
        self.assertEqual(Path(repo).resolve(), self.repo.resolve())
        return 0, {"status": "ok", "result": {
            "head": self.git("rev-parse", "HEAD"),
            "dirty": bool(self.git("status", "--porcelain")),
            "changes": [],
        }}, ""

    def set_policy(self, *, pr_commands=(), slice_policy=None):
        profile = self.state / "repo-profiles" / "repo.json"
        profile.parent.mkdir(parents=True, exist_ok=True)
        profile.write_text(json.dumps({
            "branch_base_ref": "main",
            "verification_policy": {
                "version": 1,
                "merge_review_profile": "test-profile",
                "stages": {
                    "slice": slice_policy or {},
                    "pr": {"test_commands": list(pr_commands)},
                    "merge": {"test_commands": ["true"]},
                },
            },
        }), encoding="utf-8")

    def review(self, *args):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            status = cli.main([
                "--state-dir", str(self.state), "review",
                "--repo", str(self.repo), "--stage", "pr", *args,
            ])
        return status, json.loads(stdout.getvalue())

    def test_failed_policy_command_blocks_before_required_model_verification(self):
        self.set_policy(pr_commands=["false"])
        verify_spec = self.root / "verify.json"
        verify_spec.write_text(json.dumps([{
            "role": "code-reviewer", "strategy": "code-review-deep",
            "profile": "test-profile", "required": True,
        }]), encoding="utf-8")
        with patch.object(state_machine, "run_cli", side_effect=AssertionError("called model")), patch.object(
            verifiers, "run_cli", side_effect=AssertionError("called verifier model"),
        ), patch.object(
            state_machine.integrations, "run_verification_command",
            wraps=state_machine.integrations.run_verification_command,
        ) as run_command:
            rc, result = self.review("--verify-spec", str(verify_spec))
        self.assertEqual(rc, 1, result)
        self.assertEqual(result["state"], "BLOCKED")
        run_command.assert_called_once()
        self.assertEqual(run_command.call_args.args[0], "false")
        self.assertFalse(result["gate_summary"]["passed"])

    def test_passing_policy_command_runs_once_and_persists_evidence(self):
        self.set_policy(pr_commands=["echo matched-pr"])
        with patch.object(state_machine, "run_cli", side_effect=AssertionError("called model")), patch.object(
            state_machine.integrations, "run_verification_command",
            wraps=state_machine.integrations.run_verification_command,
        ) as run_command:
            rc, result = self.review()
        self.assertEqual(rc, 0, result)
        self.assertEqual(result["state"], "DONE")
        run_command.assert_called_once()
        evidence, = result["gate_summary"]["checks"]["verification"]
        self.assertEqual(evidence["command"], "echo matched-pr")
        self.assertEqual(evidence["exit_code"], 0)
        self.assertIn("matched-pr", Path(evidence["log_path"]).read_text(encoding="utf-8"))

    def test_selector_quota_exhaustion_never_launches_premium(self):
        self.set_policy(pr_commands=["true"])
        catalog_path = Path(__file__).resolve().parents[2] / "model-selector/config/catalog.local.json"
        catalog = json.loads(catalog_path.read_text())
        for profile in catalog["profiles"]:
            profile["availability"] = "available"
        self.catalog.write_text(json.dumps(catalog))
        spec = self.root / "tester.json"
        spec.write_text(json.dumps([{
            "role": "code-tester", "selection": {"required_tools": ["shell"], "allowed_tiers": [2]},
        }]))
        limited = CliResult(status="quota_429", exit_code=1, session_id=None, stdout_log_path=None,
                            stderr_log_path=None, error_detail="quota", retry_after_sec=300, structured_output=None)
        with patch.object(state_machine, "run_cli", return_value=limited) as model:
            code, result = self.review("--verify-spec", str(spec))
        self.assertEqual(code, 10, result)
        self.assertEqual(result["state"], "PAUSED_QUOTA")
        model.assert_called_once()
        self.assertEqual(model.call_args.args[0].quota_group, "opengateway")

        for profile in catalog["profiles"]:
            if profile["capability_tier"] == 2:
                profile["availability"] = "unavailable"
        self.catalog.write_text(json.dumps(catalog))
        with patch.object(state_machine, "run_cli", side_effect=AssertionError("unexpected premium call")):
            code, result = self.review("--verify-spec", str(spec))
        self.assertEqual(code, 1, result)
        self.assertEqual(result["state"], "BLOCKED")

    def test_worker_completion_uses_actual_paths_and_runs_overlapping_commands_once(self):
        command = "echo auth-tests"
        self.set_policy(slice_policy={"rules": [{
            "name": "auth-tests",
            "when_paths": ["src/auth.py"],
            "test_commands": [command],
        }]})
        plan_path = self.root / "plan.json"
        plan_path.write_text(json.dumps({
            "plan_id": "worker-scope",
            "project_root": str(self.repo),
            "goal": "Change a file under src",
            "tasks": [{
                "task_id": "T1",
                "title": "Update implementation",
                "goal": "Add source",
                "acceptance": ["Source tests pass"],
                "write_paths": ["src"],
                "read_paths": [],
                "required_tools": ["repository", "shell"],
                "verification": [command],
            }],
        }), encoding="utf-8")
        candidate = {
            "id": "test-profile", "executor": "codex", "model": "test",
            "effort": "high", "quota_group": "test", "environment": "local",
        }
        config = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")

        def worker(request, config):
            self.assertEqual(request.step_name, "exec")
            source = self.repo / "src" / "auth.py"
            source.parent.mkdir()
            source.write_text("enabled = True\n", encoding="utf-8")
            self.git("add", "src/auth.py")
            self.git("commit", "-qm", "Add auth implementation")
            return CliResult(
                status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                stderr_log_path=None, error_detail=None, retry_after_sec=None,
                structured_output={
                    "status": "completed", "changed_files": ["src/auth.py"],
                    "commit_sha": None, "test_summary": "", "remaining_issues": [],
                    "question": None,
                },
            )

        now = 1700000000
        with closing(store.connect(config.db_path)) as conn:
            # Seed the execution phase without invoking the external planner or selector.
            with patch.object(state_machine, "drive"):
                state_machine.start_run(
                    conn, config, run_id="worker-scope", plan_path=str(plan_path),
                    task_id="T1", stage="slice", authorized=True, now_fn=lambda: now,
                )
            context = store.load_run(conn, "worker-scope")["context"]
            self.assertEqual(context["verification_plan"]["matched_rules"], [])
            context["candidates"] = [candidate]
            for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING"):
                store.commit_step(
                    conn, "worker-scope", next_state=state, reason="test_fixture",
                    context=context, now=now,
                )
            with patch.object(state_machine, "run_cli", side_effect=worker), patch.object(
                state_machine.integrations, "check_candidates", return_value=(
                    0, {"candidates": [candidate]}, "",
                ),
            ), patch.object(
                state_machine.integrations, "run_verification_command",
                wraps=state_machine.integrations.run_verification_command,
            ) as run_command:
                result = state_machine.drive(conn, config, "worker-scope", now_fn=lambda: now)
        self.assertEqual(result["state"], "DONE", result)
        self.assertEqual(result["verification_plan"]["matched_rules"], ["auth-tests"])
        self.assertIn("src/auth.py", result["verification_plan"]["changed_paths"])
        run_command.assert_called_once()
        self.assertEqual(run_command.call_args.args[0], command)
