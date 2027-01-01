import json
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from runner_test_case import IsolatedRunnerTestCase

from omb_runner import remote_vm as vm, verifiers
from omb_runner.remote_vm import RemoteVmConfig
from omb_runner.verifiers import common as verifier_common


class VmReviewContractTests(IsolatedRunnerTestCase):
    def setUp(self) -> None:
        self.cfg = RemoteVmConfig(enabled=True, project="test")

    def _make_repo(self, root: Path):
        repo = root / "repo"
        repo.mkdir()

        def git(*args):
            return subprocess.check_output(
                ["git", "-C", str(repo), *args],
                env=vm.repo_profile.clean_git_env(),
            )

        git("init", "-q", "-b", "main")
        git("config", "user.email", "t@example.org")
        git("config", "user.name", "T")
        (repo / "a.txt").write_text("base\n")
        (repo / ".omb-runner.json").write_text(json.dumps({
            "verification_policy": {"version": 1, "merge_review_profile": "p",
                                    "stages": {s: {"test_commands": ["true"]}
                                               for s in ("slice", "pr", "merge")}},
        }))
        git("add", ".")
        git("commit", "-qm", "base")
        git("remote", "add", "origin", "https://example.invalid/team/project.git")
        return repo, git

    def _diverged_repo(self, root: Path):
        repo, git = self._make_repo(root)
        merge_base = git("rev-parse", "HEAD").decode().strip()
        git("checkout", "-qb", "base-branch")
        (repo / "base.txt").write_text("base tip\n")
        git("add", "base.txt")
        git("commit", "-qm", "advance base-branch")
        base_tip = git("rev-parse", "HEAD").decode().strip()
        git("checkout", "-q", "-b", "feature", merge_base)
        (repo / "feat.txt").write_text("feature\n")
        git("add", "feat.txt")
        git("commit", "-qm", "feature commit")
        feature_head = git("rev-parse", "HEAD").decode().strip()
        return repo, git, merge_base, base_tip, feature_head

    @staticmethod
    def _stage_remote(_cfg, _ip, command, data=None, timeout=120):
        if data is None:
            name = re.search(r"omb-vm-stage-[A-Za-z0-9_-]+", command).group()
            return f"/home/fixture/.cache/omb-staged/{name}"
        return ""

    def _run_prepared(self, prepared):
        captured = {}

        def fake_run(argv, **_kwargs):
            captured["cmd"] = argv[-1]
            return subprocess.CompletedProcess(argv, 0)

        staged = []
        stage_remote = self._stage_remote

        def recording_stage(cfg, ip, command, data=None, timeout=120):
            result = stage_remote(cfg, ip, command, data=data, timeout=timeout)
            if data is not None:
                staged.append((command, data))
            return result

        with (
            patch.object(vm, "ensure_vm_running", return_value="192.0.2.1"),
            patch.object(vm, "sync_repo_to_vm", return_value="/work/current"),
            patch.object(vm, "_remote_checked", side_effect=recording_stage),
            patch.object(vm, "_ssh_base_args", return_value=["ssh"]),
            patch.object(vm, "pull_mirror", return_value=0),
            patch.object(vm.subprocess, "run", side_effect=fake_run),
        ):
            vm._run_prepared_remote_omb(self.cfg, prepared)
        return captured["cmd"], staged

    def test_verification_base_ref_tip_is_preserved_and_merge_scope_matches_local(self):
        for subcmd in ("start", "review"):
            with self.subTest(subcmd=subcmd), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                repo, git, merge_base, base_tip, feature_head = self._diverged_repo(root)
                spec_file = root / "spec.json"
                spec_file.write_text(json.dumps([{
                    "role": "reviewer", "strategy": "code-review-deep",
                    "review_base": "base-branch", "required": True,
                }]))
                args = [subcmd, "--repo", str(repo)]
                if subcmd == "start":
                    args.extend(["--stage", "pr", "--review-base", "base-branch"])
                    base_flag = "--review-base"
                else:
                    args.extend(["--base", "base-branch"])
                    base_flag = "--base"
                args.extend(["--verify-spec", str(spec_file)])

                prepared = {}
                inputs = vm._upload_arguments(args)
                vm._validate_local_inputs(inputs, prepared=prepared, cfg=self.cfg)
                self.assertEqual(prepared["data"]["protected_base"], merge_base)
                self.assertEqual(prepared["refs"]["base-branch"], base_tip)
                self.assertEqual(prepared["spec_base_map"]["base-branch"], base_tip)

                cmd, staged = self._run_prepared(prepared)
                tokens = shlex.split(cmd)
                self.assertEqual(vm._extract_opt_value(tokens, base_flag), base_tip)
                self.assertIn("--verify-spec", tokens)
                uploaded_specs = [json.loads(data) for _command, data in staged]
                self.assertEqual(len(uploaded_specs), 1)
                uploaded_spec = uploaded_specs[0][0]
                self.assertEqual(uploaded_spec["review_base"], base_tip)
                self.assertEqual(
                    vm.repo_profile.resolve_merge_base(repo, base_tip, feature_head),
                    merge_base,
                )

                # A worker merging base-branch produces a candidate whose
                # merge-base with base-branch moved to base_tip. Verification
                # must diff from base_tip (as local does), not the old
                # start-time policy merge-base.
                git("merge", "--no-ff", "-qm", "merge base branch", "base-branch")
                candidate = git("rev-parse", "HEAD").decode().strip()
                self.assertNotEqual(
                    vm.repo_profile.resolve_merge_base(repo, base_tip, candidate),
                    merge_base,
                )
                run = {"repo_root": str(repo), "base_sha": merge_base, "current_sha": candidate}
                local_base, _, local_err = verifiers._resolve_effective_review_base(
                    run,
                    {"review_base_ref": "base-branch"},
                    {"review_base": "base-branch"},
                    None,
                )
                remote_base, _, remote_err = verifiers._resolve_effective_review_base(
                    run,
                    {"review_base_ref": vm._extract_opt_value(tokens, base_flag)},
                    uploaded_spec,
                    None,
                )
                self.assertIsNone(local_err)
                self.assertIsNone(remote_err)
                self.assertEqual(remote_base, local_base)
                self.assertEqual(remote_base, base_tip)
                local_paths = verifier_common.collect_changed_paths(repo, local_base, candidate)
                remote_paths = verifier_common.collect_changed_paths(repo, remote_base, candidate)
                self.assertEqual(remote_paths, local_paths)
                self.assertNotIn("base.txt", remote_paths)
                self.assertIn("feat.txt", remote_paths)

    def test_preflight_matches_runner_for_explicit_spec_cli_roles_gui_and_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, _git, merge_base, base_tip, _head = self._diverged_repo(root)
            spec_file = root / "spec.json"
            spec_file.write_text(json.dumps([{
                "role": "code-tester", "strategy": "code-test-isolated",
                "test_commands": ["python3 -m unittest"], "required": True,
            }]))
            base_args = [
                "start", "--repo", str(repo), "--stage", "pr",
                "--review-base", "base-branch", "--verify-spec", str(spec_file),
                "--verify-gui-background",
            ]

            rejected = [*base_args, "--verify-role", "code-tester"]
            reason = vm._dispatch_blocker_reason(rejected)
            self.assertIsNotNone(reason)
            self.assertIn("duplicate_verifier_role:code-tester", reason)
            with (
                patch.object(vm, "ensure_vm_running",
                             side_effect=AssertionError("VM must not start")) as start_vm,
                patch.object(vm, "sync_repo_to_vm",
                             side_effect=AssertionError("VM must not sync")) as sync_vm,
            ):
                with self.assertRaisesRegex(ValueError, "duplicate_verifier_role:code-tester"):
                    vm.run_remote_omb(self.cfg, rejected)
                start_vm.assert_not_called()
                sync_vm.assert_not_called()

            # The same effective option set rejects via Runner's normalizer.
            with self.assertRaises(ValueError) as runner_error:
                verifiers.normalize_verification_specs(
                    ["code-tester"],
                    str(spec_file),
                    verify_gui_background=True,
                    review_base="base-branch",
                )
            self.assertIn("duplicate_verifier_role:code-tester", str(runner_error.exception))

            accepted = [*base_args, "--verify-role", "reviewer", "--verify-code-test"]
            reason = vm._dispatch_blocker_reason(accepted)
            self.assertIsNone(reason)
            prepared = {}
            inputs = vm._upload_arguments(accepted)
            vm._validate_local_inputs(inputs, prepared=prepared, cfg=self.cfg)
            self.assertEqual(prepared["data"]["protected_base"], merge_base)
            self.assertEqual(prepared["refs"]["base-branch"], base_tip)
            self.assertEqual(prepared["spec_base_map"]["base-branch"], base_tip)
            cmd, _staged = self._run_prepared(prepared)
            tokens = shlex.split(cmd)
            self.assertEqual(vm._extract_opt_value(tokens, "--review-base"), base_tip)
            self.assertEqual(vm._extract_all_opt_values(tokens, "--verify-role"),
                             ["reviewer"])
            self.assertTrue(vm._has_cli_flag(tokens, "--verify-gui-background"))
            self.assertTrue(vm._has_cli_flag(tokens, "--verify-code-test"))

            # Repeated CLI roles without a spec were previously not screened
            # by host preflight even though Runner rejects them.
            duplicate_roles = ["review", "--repo", str(repo),
                               "--verify-role", "code-tester", "--verify-role", "code-tester"]
            reason = vm._dispatch_blocker_reason(duplicate_roles)
            self.assertIsNotNone(reason)
            self.assertIn("duplicate_verifier_role:code-tester", reason)


if __name__ == "__main__":
    unittest.main()
