from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from runner_test_case import IsolatedRunnerTestCase
from unittest.mock import patch

from omb_runner import cli, state_machine, store


class PolicyEntryPointTests(IsolatedRunnerTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.state = self.root / "state"
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Runner Tests")
        self.git("config", "user.email", "tests@example.com")
        for path in ("src/old.py", "src/deleted.py", "docs/readme.md"):
            self.write_repo_file(path, f"# {path}\n")
        self.git("add", ".")
        self.git("commit", "-qm", "Seed repo")
        self.plan = self.root / "plan.json"
        self.plan.write_text(json.dumps({
            "plan_id": "policy-integration",
            "project_root": str(self.repo),
            "goal": "Test CLI policy integration",
            "tasks": [{
                "task_id": "T1",
                "goal": "Update core",
                "acceptance": ["Core passes tests"],
                "required_tools": ["shell"],
                "write_paths": ["src/core.py"],
            }],
        }), encoding="utf-8")
        self.profile = {
            "branch_base_ref": "main",
            "verification_policy": {
                "version": 1,
                "merge_review_profile": "codex-sol",
                "documentation_paths": ["docs/**"],
                "stages": {
                    "slice": {
                        "test_commands": ["true"],
                        "rules": [{
                            "name": "core-tests",
                            "when_paths": ["src/core.py"],
                            "test_commands": ["echo slice-core"],
                        }],
                    },
                    "pr": {"test_commands": ["echo pr"]},
                    "merge": {"test_commands": ["echo merge"]},
                },
            },
        }
        self.set_profile(self.profile)
        # Use real git for scope and merge base discovery. Keep the test portable
        # across machines without a local omb-common installation.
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

    def repo_status(self, config, repo):
        self.assertEqual(Path(repo).resolve(), self.repo.resolve())
        return 0, {"status": "ok", "result": {
            "head": self.git("rev-parse", "HEAD"),
            "dirty": bool(self.git("status", "--porcelain")),
        }}, ""

    def write_repo_file(self, rel, content):
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def set_profile(self, profile):
        path = self.state / "repo-profiles" / "repo.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(profile), encoding="utf-8")

    def run_cli(self, command, *options):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            rc = cli.main([
                "--state-dir", str(self.state), command, "--repo", str(self.repo),
                *options,
            ], now_fn=lambda: 1700000000)
        return rc, json.loads(stdout.getvalue())

    def preview(self, command, *options):
        with patch.object(store, "connect", side_effect=AssertionError("preview opened run DB")):
            return self.run_cli(command, "--preview-policy", *options)

    def captured_run(self, conn, config, run_id, **kwargs):
        return {"state": "DONE", "context": store.load_run(conn, run_id)["context"]}

    def test_start_preview_defaults_to_slice_and_uses_declared_write_paths(self):
        self.write_repo_file("src/core.py", "x = 1\n")
        before = self.git("status", "--porcelain")
        rc, result = self.preview("start", "--plan", str(self.plan), "--task-id", "T1")
        self.assertEqual(rc, 0, result)
        selected = result["verification_plan"]
        self.assertEqual(selected["stage"], "slice")
        self.assertEqual(selected["changed_paths"], ["src/core.py"])
        self.assertEqual(selected["test_commands"], ["true", "echo slice-core"])
        self.assertEqual(selected["verification_specs"], [])
        self.assertEqual(self.git("status", "--porcelain"), before)

    def test_start_preview_rejects_malformed_task_verification(self):
        plan = json.loads(self.plan.read_text())
        for value, reason in (
            (None, "not_a_list"),
            ("pytest", "not_a_list"),
            ([{}], "item[0]"),
            ([" "], "item[0]"),
        ):
            for options in ((), ("--spot-checks", "normal")):
                with self.subTest(value=value, options=options):
                    plan["tasks"][0]["verification"] = value
                    self.plan.write_text(json.dumps(plan))
                    rc, result = self.preview("start", "--plan", str(self.plan), "--task-id", "T1", *options)
                    self.assertEqual(rc, 2, result)
                    self.assertEqual(result["status"], "error")
                    self.assertEqual(result["error"], f"malformed_verification:{reason}")

    def test_start_preview_rejects_invalid_write_paths(self):
        plan = json.loads(self.plan.read_text())
        cases = (
            (None, "malformed_lease_inputs:write_paths:not_a_list"),
            ("src/core.py", "malformed_lease_inputs:write_paths:not_a_list"),
            ([""], "malformed_lease_inputs:write_paths:item[0]"),
            (["   "], "malformed_lease_inputs:write_paths:item[0]"),
            ([None], "malformed_lease_inputs:write_paths:item[0]"),
            (["src\0core.py"], "malformed_lease_inputs:write_paths:item[0]"),
            (["/etc/passwd"], "write_paths must contain repository-relative paths"),
            (["../outside"], "write_paths must contain repository-relative paths"),
            (["src/../outside"], "write_paths must contain repository-relative paths"),
        )
        for value, expected_error in cases:
            with self.subTest(write_paths=value):
                plan["tasks"][0]["write_paths"] = value
                self.plan.write_text(json.dumps(plan))
                rc, result = self.preview("start", "--plan", str(self.plan), "--task-id", "T1")
                self.assertEqual(rc, 2, result)
                self.assertEqual(result["status"], "error")
                self.assertEqual(result["error"], expected_error)

    def test_start_defers_directory_scope_verifier_conflicts_until_actual_diff(self):
        stages = self.profile["verification_policy"]["stages"]
        rules = [
            {"name": name, "when_paths": [path], "test_commands": [command],
             "verifiers": [{"role": "code-reviewer", "profile": profile}]}
            for name, path, command, profile in (
                ("old", "src/old.py", "echo old", "codex-sol"),
                ("deleted", "src/deleted.py", "echo deleted", "agy-neon-high"),
            )
        ]
        for stage in ("slice", "pr"):
            stages[stage]["rules"] = rules
        self.set_profile(self.profile)
        plan = json.loads(self.plan.read_text())
        plan["tasks"][0]["write_paths"] = ["src"]
        self.plan.write_text(json.dumps(plan))
        args = ("--plan", str(self.plan), "--task-id", "T1")

        rc, preview = self.preview("start", *args)
        self.assertEqual(rc, 0, preview)
        self.assertEqual(preview["verification_plan"]["test_commands"], ["true", "echo old", "echo deleted"])
        self.assertEqual(preview["verification_plan"]["deferred_verifier_roles"], ["code-reviewer"])
        self.assertEqual(preview["verification_plan"]["verification_specs"], [])
        with patch.object(state_machine, "drive", side_effect=self.captured_run):
            rc, started = self.run_cli("start", *args)
        self.assertEqual(rc, 0, started)
        self.assertEqual(started["context"]["verification_plan"]["deferred_verifier_roles"], ["code-reviewer"])

        spec = self.root / "explicit-verifier.json"
        spec.write_text(json.dumps([{"role": "code-reviewer", "profile": "agy-neon-high"}]))
        plan["tasks"][0]["write_paths"] = ["src/old.py"]
        self.plan.write_text(json.dumps(plan))
        rc, preview = self.preview("start", *args, "--verify-spec", str(spec))
        self.assertEqual(rc, 0, preview)
        self.assertEqual(preview["verification_plan"]["deferred_verifier_roles"], ["code-reviewer"])
        self.assertEqual(preview["verification_plan"]["verification_specs"], [])

        self.git("checkout", "-qb", "feature")
        self.write_repo_file("src/old.py", "updated\n")
        self.git("commit", "-qam", "Update one file")
        rc, review = self.preview("review")
        self.assertEqual(rc, 0, review)
        self.assertEqual([spec["profile"] for spec in review["verification_plan"]["verification_specs"]], ["codex-sol"])
        self.assertNotIn("deferred_verifier_roles", review["verification_plan"])
        rc, error = self.preview("review", "--verify-spec", str(spec))
        self.assertEqual(rc, 2, error)
        self.assertIn("explicit_verifier_conflicts_with_policy:code-reviewer", error["error"])
        self.write_repo_file("src/deleted.py", "updated too\n")
        self.git("commit", "-qam", "Update both files")
        rc, error = self.preview("review")
        self.assertEqual(rc, 2, error)
        self.assertIn("conflicting verification policy specs for role: code-reviewer", error["error"])

    def test_review_preview_uses_cumulative_paths_including_both_sides_of_rename(self):
        self.git("checkout", "-qb", "feature")
        self.git("mv", "src/old.py", "docs/moved.md")
        self.git("commit", "-qm", "Rename source")
        self.git("rm", "src/deleted.py")
        self.git("commit", "-qm", "Delete source in later commit")
        rc, result = self.preview("review")
        self.assertEqual(rc, 0, result)
        selected = result["verification_plan"]
        self.assertEqual(selected["stage"], "pr")
        self.assertEqual(selected["changed_paths"], [
            "docs/moved.md", "src/deleted.py", "src/old.py",
        ])
        self.assertEqual(selected["test_commands"], ["echo pr"])
        self.assertEqual(selected["verification_specs"], [])

    def test_merge_preview_retains_policy_review_and_adds_explicit_role(self):
        self.git("checkout", "-qb", "feature")
        self.write_repo_file("src/old.py", "x = 1\n")
        self.git("commit", "-qam", "Change code")
        rc, result = self.preview("review", "--stage", "merge", "--verify-role", "docs-auditor")
        self.assertEqual(rc, 0, result)
        specs = {spec["role"]: spec for spec in result["verification_plan"]["verification_specs"]}
        self.assertEqual(set(specs), {"code-reviewer", "docs-auditor"})
        self.assertEqual(specs["code-reviewer"]["strategy"], "code-review-deep")
        self.assertEqual(specs["code-reviewer"]["profile"], "codex-sol")
        self.assertTrue(specs["code-reviewer"]["required"])

        rc, result = self.preview("review", "--stage", "merge", "--verify-role", "code-reviewer")
        self.assertNotEqual(rc, 0, result)
        self.assertIn("code-reviewer", result["error"])

    def test_review_without_policy_keeps_default_deep_review(self):
        self.set_profile({"branch_base_ref": "main"})
        with patch.object(state_machine, "drive", side_effect=self.captured_run):
            rc, result = self.run_cli("review")
        self.assertEqual(rc, 0, result)
        specs = result["context"]["verification_specs"]
        self.assertEqual([(spec["role"], spec["strategy"]) for spec in specs], [
            ("code-reviewer", "code-review-deep"),
        ])
        rc, result = self.preview("review", "--stage", "pr")
        self.assertNotEqual(rc, 0, result)
        self.assertIn("policy", result["error"])
