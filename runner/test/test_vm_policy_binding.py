"""Regression tests binding VM merge execution plans to the trusted base profile."""
from contextlib import closing, redirect_stdout
import copy
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from runner_test_case import IsolatedRunnerTestCase

from omb_runner import cli, path_remap, repo_profile, state_machine, store, vm_context


class VmPolicyBindingTests(IsolatedRunnerTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        temp_root = Path(tmp.name)
        fixture = temp_root / "fixture"
        fixture.mkdir()
        fixture_alias = temp_root / "fixture-alias"
        fixture_alias.symlink_to(fixture, target_is_directory=True)
        # The VM checkout is a resolved destination. Host aliases are map inputs.
        self.root = fixture_alias.resolve()
        self.repo = self.root / "repo"
        self.state = self.root / "state"
        self.workspaces = self.root / "workspaces"
        self.workspaces.mkdir()
        self.host_prefix = self.root / "host-prefix"
        self.repo.mkdir()
        self.repo_alias = fixture_alias / self.repo.name
        self.repo_aliases = path_remap.repo_path_aliases(self.repo_alias)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Runner Tests")
        self.git("config", "user.email", "tests@example.com")
        self.executed = self.workspaces / "merge-executed"
        self.base_profile = {
            "branch_base_ref": "main",
            "verification_policy": {
                "version": 1,
                "merge_review_profile": "test-profile",
                "documentation_paths": ["docs/**"],
                "stages": {
                    "slice": {},
                    "pr": {"test_commands": ["true"]},
                    "merge": {
                        "test_commands": [
                            f"printf x >> {shlex.quote(str(self.host_prefix / 'merge-executed'))}"
                        ],
                    },
                },
            },
            "gui_test": {
                "artifact_path": f"{self.host_prefix}/app.bin",
                "build_cmd": f"make -C {shlex.quote(str(self.host_prefix))}",
            },
            "invariant_rules": [{
                "name": "threshold-rule", "when_paths": ["src/**"],
                "commands": ["true"], "scope": "push", "timeout_sec": 5,
            }],
        }
        (self.repo / ".omb-runner.json").write_text(
            json.dumps(self.base_profile), encoding="utf-8",
        )
        self.git("add", ".omb-runner.json")
        self.git("commit", "-qm", "base policy")
        self.base_sha = self.git("rev-parse", "HEAD")
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "README.md").write_text("# Candidate\n", encoding="utf-8")
        self.git("add", "docs/README.md")
        self.git("commit", "-qm", "documentation change")
        self.candidate = self.git("rev-parse", "HEAD")

        status = patch.object(
            state_machine.integrations, "repo_status", side_effect=self.repo_status,
        )
        self.repo_status_patch = status.start()
        self.addCleanup(status.stop)

    def git(self, *args):
        return subprocess.run(
            ["git", "--no-optional-locks", *args],
            cwd=self.repo, check=True, capture_output=True, text=True,
        ).stdout.strip()

    def repo_status(self, config, repo, **kwargs):
        dirty = bool(self.git("status", "--porcelain"))
        return 0, {"status": "ok", "result": {
            "head": self.git("rev-parse", "HEAD"),
            "dirty": dirty,
            "changes": [],
        }}, ""

    def path_map(self):
        return {
            **dict.fromkeys(self.repo_aliases, str(self.repo)),
            str(self.host_prefix): str(self.workspaces),
        }

    def handoff(self, profile):
        return {
            "repo": str(self.repo),
            "head": self.candidate,
            "profile": profile,
            "protected_base": self.base_sha,
            "operator_profile": {},
            "base_refs": {},
            "path_map": self.path_map(),
            "repo_aliases": self.repo_aliases,
            "workspaces": str(self.workspaces),
            "merge_policy_commit": self.base_sha,
            "merge_profile_digest": vm_context.digest(self.base_profile),
        }

    def review(self, handoff, *args, run_id="vm-binding", repo=None):
        output = io.StringIO()
        with patch.dict(
            os.environ, {vm_context.ENV: vm_context.encode(handoff)}, clear=False,
        ), redirect_stdout(output):
            code = cli.main([
                "--state-dir", str(self.state),
                "--db", str(self.state / "runner.sqlite3"),
                "review", "--repo", str(repo or self.repo), "--stage", "merge",
                "--base", self.base_sha, "--candidate-sha", self.candidate,
                "--run-id", run_id, *args,
            ])
        return code, json.loads(output.getvalue())

    def test_legal_path_remap_is_kept_and_used_for_execution_plan(self):
        remapped = repo_profile._validate_profile_dict(
            copy.deepcopy(self.base_profile), self.repo / ".omb-runner.json",
        )
        remapped = path_remap.remap_profile_paths(remapped, self.path_map())
        handoff = self.handoff(remapped)

        code, result = self.review(handoff)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["state"], "DONE")
        self.assertEqual(
            result["verification_plan"]["test_commands"],
            [f"printf x >> {shlex.quote(str(self.executed))}"],
        )
        self.assertEqual(self.executed.read_text(encoding="utf-8"), "x")
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            run = store.load_run(conn, result["run_id"])
            self.assertEqual(run["context"]["verification_repo_profile"], remapped)
            self.assertEqual(run["context"]["vm_inputs"]["profile"], remapped)
            self.assertEqual(
                run["context"]["verification_repo_profile"]["gui_test"]["artifact_path"],
                f"{self.workspaces}/app.bin",
            )

    def test_symlink_repo_alias_preserves_policy_binding(self):
        valid = path_remap.remap_profile_paths(self.base_profile, self.path_map())
        code, result = self.review(
            self.handoff(valid), "--preview-policy", repo=self.repo_alias,
        )
        self.assertEqual(code, 0, result)
        self.assertEqual(result["status"], "preview")

        tampered = copy.deepcopy(valid)
        tampered["verification_policy"]["merge_review_profile"] = "other-profile"
        code, result = self.review(
            self.handoff(tampered), "--preview-policy", repo=self.repo_alias,
        )
        self.assertEqual(code, 2, result)
        self.assertEqual(result["error"], "changed_vm_merge_policy")

    def test_tampered_vm_merge_profile_blocks_before_plan_or_execution(self):
        valid = path_remap.remap_profile_paths(
            copy.deepcopy(self.base_profile), self.path_map(),
        )
        variants = {}
        changed_tests = copy.deepcopy(valid)
        changed_tests["verification_policy"]["stages"]["merge"]["test_commands"] = [
            f"printf tampered >> {shlex.quote(str(self.workspaces / 'tampered'))}",
        ]
        variants["tests"] = changed_tests
        changed_roles = copy.deepcopy(valid)
        changed_roles["verification_policy"]["merge_review_profile"] = "other-profile"
        variants["roles"] = changed_roles
        changed_threshold = copy.deepcopy(valid)
        changed_threshold["invariant_rules"][0]["timeout_sec"] = 1
        variants["threshold"] = changed_threshold
        changed_scope = copy.deepcopy(valid)
        changed_scope["invariant_rules"][0]["scope"] = "gating"
        changed_scope["verification_policy"]["documentation_paths"] = ["src/**"]
        variants["scope"] = changed_scope
        changed_extra = copy.deepcopy(valid)
        changed_extra["unexpected_field"] = "drop-me"
        variants["extra_field"] = changed_extra

        for name, profile in variants.items():
            with self.subTest(tamper=name):
                handoff = self.handoff(profile)
                with self.assertRaises(ValueError) as caught:
                    vm_context.validate(handoff, self.repo, self.candidate)
                self.assertIn("changed_vm_merge_policy", str(caught.exception))

        tampered = variants["tests"]
        handoff = self.handoff(tampered)
        code, result = self.review(handoff)
        self.assertEqual(code, 2, result)
        self.assertIn("changed_vm_merge_policy", result.get("error", ""))
        self.assertFalse((self.workspaces / "tampered").exists())
        self.assertFalse(self.executed.exists())
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            with self.assertRaises(store.RunNotFoundError):
                store.load_run(conn, "vm-binding")

    def test_tampered_profile_blocks_even_when_handoff_digest_matches_tamper(self):
        tampered = copy.deepcopy(self.base_profile)
        tampered["verification_policy"]["stages"]["merge"]["test_commands"] = [
            f"printf tampered >> {shlex.quote(str(self.workspaces / 'tampered'))}",
        ]
        handoff = self.handoff(tampered)
        handoff["merge_profile_digest"] = vm_context.digest(tampered)
        code, result = self.review(handoff, "--preview-policy")
        self.assertEqual(code, 2, result)
        self.assertIn("changed_vm_merge_policy", result.get("error", ""))

    def test_identity_builder_rejects_forged_vm_profile_directly(self):
        tampered = copy.deepcopy(self.base_profile)
        tampered["verification_policy"]["stages"]["merge"]["test_commands"] = ["true"]
        vm = self.handoff(tampered)
        with patch.object(
            state_machine.merge_gui, "policy_commit", return_value=self.base_sha,
        ):
            with self.assertRaises(state_machine.RunnerError) as caught:
                state_machine._merge_review_identity(
                    None, str(self.repo), self.base_sha, self.candidate, vm=vm,
                )
        self.assertEqual(str(caught.exception), "changed_vm_merge_policy")


    def test_home_relative_merge_profile_is_accepted_across_home_environments(self):
        profile = copy.deepcopy(self.base_profile)
        profile["gui_test"]["artifact_path"] = "~/host-prefix/app.bin"
        profile["gui_test"]["isolated_env"] = {
            "CACHE": "$HOME/host-prefix/cache",
        }
        (self.repo / ".omb-runner.json").write_text(
            json.dumps(profile), encoding="utf-8",
        )
        self.git("add", ".omb-runner.json")
        self.git("commit", "-qm", "home relative policy")
        sha = self.git("rev-parse", "HEAD")
        self.base_profile = profile
        self.base_sha = sha
        self.candidate = sha

        remapped = path_remap.remap_profile_paths(profile, self.path_map())
        self.assertEqual(
            remapped["gui_test"]["artifact_path"], f"{self.workspaces}/app.bin",
        )
        self.assertEqual(
            remapped["gui_test"]["isolated_env"]["CACHE"],
            f"{self.workspaces}/cache",
        )
        handoff = self.handoff(remapped)
        vm_home = self.root / "vm-home"
        with patch.dict(os.environ, {"HOME": str(vm_home)}):
            self.assertEqual(
                vm_context.validate(handoff, self.repo, self.candidate)["profile"],
                remapped,
            )
            code, result = self.review(handoff)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["state"], "DONE")
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            run = store.load_run(conn, result["run_id"])
            self.assertEqual(
                run["context"]["verification_repo_profile"]["gui_test"]["artifact_path"],
                f"{self.workspaces}/app.bin",
            )
            self.assertEqual(
                run["context"]["verification_repo_profile"]["gui_test"]["isolated_env"]["CACHE"],
                f"{self.workspaces}/cache",
            )

        for name, changed in (
            ("unrelated", "/outside/checkout/app.bin"),
            ("other_checkout", f"{self.root}/other/app.bin"),
        ):
            with self.subTest(tamper=name):
                tampered = copy.deepcopy(remapped)
                tampered["gui_test"]["artifact_path"] = changed
                handoff = self.handoff(tampered)
                with patch.dict(os.environ, {"HOME": str(vm_home)}):
                    with self.assertRaises(ValueError) as caught:
                        vm_context.validate(handoff, self.repo, self.candidate)
                self.assertIn("changed_vm_merge_policy", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
