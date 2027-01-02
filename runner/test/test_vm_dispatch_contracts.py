"""Regression contracts for VM preflight and canonical local input handling."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from runner_test_case import IsolatedRunnerTestCase

from omb_runner import integrations, remote_vm as vm, repo_profile, verifiers
from omb_runner.config import RunnerConfig
from omb_runner.remote_vm import RemoteVmConfig, decide_dispatch


class VmDispatchContractTests(IsolatedRunnerTestCase):
    def setUp(self):
        self.cfg = RemoteVmConfig(enabled=True, project="test")

    def _git(self, repo: Path, *args: str, env=None) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True, text=True, check=True,
            env=env or repo_profile.clean_git_env(), timeout=30,
        ).stdout

    def _make_repo(self, root: Path, *, policy=None) -> tuple[Path, str, str]:
        repo = root / "repo"
        repo.mkdir()
        self._git(repo, "init", "-q", "-b", "main")
        self._git(repo, "config", "user.email", "test@example.org")
        self._git(repo, "config", "user.name", "Test User")
        (repo / "a.txt").write_text("base\n", encoding="utf-8")
        if policy is not None:
            (repo / ".omb-runner.json").write_text(
                json.dumps(policy), encoding="utf-8",
            )
        self._git(repo, "add", ".")
        self._git(repo, "commit", "-qm", "base")
        base = self._git(repo, "rev-parse", "HEAD").strip()
        self._git(repo, "remote", "add", "origin",
                  "https://example.invalid/team/project.git")
        return repo, base, self._git(repo, "rev-parse", "HEAD").strip()

    def _policy(self) -> dict:
        return {
            "verification_policy": {
                "version": 1,
                "merge_review_profile": "p",
                "stages": {
                    "slice": {"test_commands": ["true"]},
                    "pr": {"test_commands": ["true"]},
                    "merge": {"test_commands": ["true"]},
                },
            },
        }

    def _plan(self, root: Path, repo: Path) -> Path:
        plan = root / "plan.json"
        plan.write_text(json.dumps({
            "plan_id": "p", "project_root": str(repo), "goal": "g",
            "tasks": [{
                "task_id": "T1", "goal": "g", "acceptance": ["a"],
                "required_tools": ["shell"], "write_paths": ["a.txt"],
                "verification": ["true"],
            }],
        }), encoding="utf-8")
        return plan

    def test_local_runner_stage_and_base_rejections_happen_before_vm_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, base_sha, head = self._make_repo(root, policy=self._policy())
            self.assertEqual(base_sha, head)
            plan = self._plan(root, repo)
            invalid = (
                ("merge_stage_requires_review", [
                    "start", "--repo", str(repo), "--plan", str(plan),
                    "--task-id", "T1", "--stage", "merge",
                ]),
                ("review_base_required", [
                    "review", "--repo", str(repo),
                ]),
                ("merge_requires_candidate_sha", [
                    "review", "--repo", str(repo), "--stage", "merge",
                ]),
                ("review_base_required", [
                    "start", "--repo", str(repo), "--plan", str(plan),
                    "--task-id", "T1", "--stage", "pr",
                ]),
            )
            for expected, argv in invalid:
                with self.subTest(argv=argv):
                    reason = vm._dispatch_blocker_reason(argv)
                    self.assertIsNotNone(reason)
                    self.assertIn(expected, reason)
                    target, _ = decide_dispatch(
                        argv, remote_cfg=self.cfg,
                        local_db=root / "local.sqlite3",
                        mirror_db=root / "mirror.sqlite3", env={},
                        repo_has_remote_fn=lambda _: True,
                    )
                    self.assertEqual(target, "local")
                    with patch.object(
                        vm, "ensure_vm_running",
                        side_effect=AssertionError("VM must not start"),
                    ) as start:
                        with self.assertRaisesRegex(ValueError, expected):
                            vm.run_remote_omb(self.cfg, argv)
                    start.assert_not_called()

            profile = dict(self._policy(), branch_base_ref="main")
            (repo / ".omb-runner.json").write_text(
                json.dumps(profile), encoding="utf-8",
            )
            self._git(repo, "commit", "-qam", "branch base")
            head = self._git(repo, "rev-parse", "HEAD").strip()
            for argv in (
                ["review", "--repo", str(repo)],
                ["start", "--repo", str(repo), "--plan", str(plan),
                 "--task-id", "T1", "--stage", "pr"],
            ):
                with self.subTest(valid=argv):
                    self.assertIsNone(vm._dispatch_blocker_reason(argv))
                    target, _ = decide_dispatch(
                        argv, remote_cfg=self.cfg,
                        local_db=root / "local.sqlite3",
                        mirror_db=root / "mirror.sqlite3", env={},
                        repo_has_remote_fn=lambda _: True,
                    )
                    self.assertEqual(target, "vm")

            merge = [
                "review", "--repo", str(repo), "--stage", "merge",
                "--base", head, "--candidate-sha", head,
            ]
            self.assertIsNone(vm._dispatch_blocker_reason(merge))

    def test_absent_origin_and_untracked_symlink_loop_fail_controlled(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, _base, _head = self._make_repo(root)
            self._git(repo, "remote", "remove", "origin")
            with patch.object(
                vm, "ensure_vm_running",
                side_effect=AssertionError("VM must not start"),
            ) as start:
                with self.assertRaisesRegex(ValueError, "origin"):
                    vm.run_remote_omb(self.cfg, ["review", "--base", _base, "--repo", str(repo)])
            start.assert_not_called()
            with (patch.object(vm, "load_remote_config", return_value=self.cfg),
                  patch.object(
                      vm, "ensure_vm_running",
                      side_effect=AssertionError("VM must not start"),
                  ) as start):
                with self.assertRaisesRegex(ValueError, "origin"):
                    vm.main(["sync-repo", str(repo)])
            start.assert_not_called()

            self._git(repo, "remote", "add", "origin",
                      "https://example.invalid/team/project.git")
            (repo / "loop").symlink_to("loop")
            with patch.object(
                vm, "ensure_vm_running",
                side_effect=AssertionError("VM must not start"),
            ) as start:
                with self.assertRaisesRegex(ValueError, "untracked input"):
                    vm.run_remote_omb(self.cfg, ["review", "--base", _base, "--repo", str(repo)])
            start.assert_not_called()
            target, _ = decide_dispatch(
                ["review", "--base", _base, "--repo", str(repo)],
                remote_cfg=self.cfg, local_db=root / "local.sqlite3",
                mirror_db=root / "mirror.sqlite3", env={},
                repo_has_remote_fn=lambda _: True,
            )
            self.assertEqual(target, "local")

    def test_ambient_git_config_is_removed_from_canonical_input_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, base_sha, _head = self._make_repo(root)
            (repo / "a.txt").write_text("changed\n", encoding="utf-8")
            (repo / "secret.py").write_text("UNTRACKED = 1\n", encoding="utf-8")
            exclude = root / "ambient-exclude"
            exclude.write_text("secret.py\n", encoding="utf-8")
            poisoned = {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "core.excludesFile",
                "GIT_CONFIG_VALUE_0": str(exclude),
            }
            with patch.dict(os.environ, poisoned, clear=False):
                canonical = integrations.review_patch_env(
                    repo_profile.clean_git_env(),
                )
                for key in (
                    "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0",
                ):
                    self.assertNotIn(key, canonical)
                self.assertIn("secret.py", verifiers._collect_untracked_files(repo))
                cfg = RunnerConfig(
                    state_dir=root / "state",
                    db_path=root / "state" / "runner.sqlite3",
                )
                run = {
                    "run_id": "ambient-contract",
                    "repo_root": str(repo),
                    "base_sha": base_sha,
                    "current_sha": base_sha,
                    "context": {"task_snapshot": {"write_paths": []}},
                }
                bundle = verifiers._capture_diff_bundle(
                    cfg, run, {"use_jscpd": False},
                    root / "state" / "runs" / "ambient-contract",
                )
                self.assertIn("secret.py", bundle["changed_files"])
                self.assertIn(
                    "UNTRACKED = 1",
                    Path(bundle["diff_path"]).read_text(encoding="utf-8"),
                )


if __name__ == "__main__":
    unittest.main()
