import unittest
from runner_test_case import IsolatedRunnerTestCase

from omb_runner.repo_profile import match_posix_glob, may_match_posix_glob_under
from omb_runner.verification_policy import build_plan, validate_policy


def make_policy():
    return {
        "version": 1,
        "merge_review_profile": "codex-sol",
        "documentation_paths": ["docs/**", "README.md"],
        "stages": {
            "slice": {"test_commands": ["lint"]},
            "pr": {
                "test_commands": ["lint"],
                "rules": [
                    {
                        "name": "docs",
                        "when_paths": ["docs/**"],
                        "test_commands": ["check-docs", "lint"],
                    },
                    {
                        "name": "contract",
                        "when_paths": ["runner/**"],
                        "test_commands": ["check-contract"],
                        "verifiers": [{"role": "contract-reviewer", "profile": "opencode-ergo"}],
                    },
                ],
            },
            "merge": {
                "test_commands": ["full-regression"],
                "rules": [
                    {
                        "name": "isolated-recovery-test",
                        "when_paths": ["runner/**/state_machine.py"],
                        "verifiers": [
                            {
                                "role": "code-tester",
                                "strategy": "code-test-isolated",
                                "profile": "codex-sol",
                            },
                        ],
                    },
                ],
            },
        },
    }


class VerificationPolicyTest(IsolatedRunnerTestCase):
    def test_wildcard_directory_glob_ignores_the_relative_root_sentinel(self):
        for path, pattern in (("src/main.py", ".*/"), ("README.md", "?/"), ("a/b.py", "[!a]/")):
            with self.subTest(path=path, pattern=pattern):
                self.assertFalse(match_posix_glob(path, [pattern]))
        for path, pattern in ((".config/main.py", ".*/"), ("x/main.py", "?/"), ("b/main.py", "[!a]/")):
            with self.subTest(path=path, pattern=pattern):
                self.assertTrue(match_posix_glob(path, [pattern]))

    def test_directory_globs_do_not_classify_files_as_documentation(self):
        for path, pattern in (
            ("docs_builder.py", "docs*/"),
            ("a/docs_builder.py", "**/docs*/"),
            ("docs_builder.py", "**/docs*/"),
            ("docs", "docs/"),
            (".env", ".*/"),
            ("docs1", "docs[0-9]/"),
            ("a/b", "a/**/b/"),
        ):
            with self.subTest(file=path, pattern=pattern):
                self.assertFalse(match_posix_glob(path, [pattern]))
        for path, pattern in (
            ("docs_v2/guide.md", "docs*/"),
            ("a/docs_v2/guide.md", "**/docs*/"),
            ("docs/guide.md", "docs/"),
            ("docs1/guide.md", "docs[0-9]/"),
            ("a/b/guide.md", "a/**/b/"),
        ):
            with self.subTest(child=path, pattern=pattern):
                self.assertTrue(match_posix_glob(path, [pattern]))
        for directory, pattern in (
            ("docs_v2", "docs*/"),
            ("docs", "docs/"),
            ("docs1", "docs[0-9]/"),
            ("a/b", "a/**/b/"),
        ):
            with self.subTest(directory=directory, pattern=pattern):
                self.assertTrue(may_match_posix_glob_under(directory, [pattern]))

        policy = make_policy()
        policy["documentation_paths"] = ["docs*/", "docs/"]
        policy["stages"]["merge"]["documentation_test_commands"] = ["check-links"]
        for changed in (["docs_builder.py"], ["docs"]):
            with self.subTest(changed=changed):
                plan = build_plan(policy, stage="merge", changed_paths=changed)
                self.assertEqual(plan["test_commands"], ["full-regression"])
                self.assertNotIn("documentation_only", plan["reasons"])
                self.assertEqual(
                    [(spec["role"], spec["strategy"], spec["required"]) for spec in plan["verification_specs"]],
                    [("code-reviewer", "code-review-deep", True)],
                )

    def test_write_directory_rules_normalize_posix_paths(self):
        policy = make_policy()
        policy["stages"]["pr"]["rules"][1]["when_paths"] = ["runner/foo.py"]
        for directory, matched in (
            ("runner/", ["contract"]), ("./runner", ["contract"]), ("./", ["docs", "contract"]),
            ("other/runner", []),
        ):
            with self.subTest(directory=directory):
                plan = build_plan(policy, stage="pr", changed_paths=[], write_dirs=[directory])
                self.assertEqual(plan["matched_rules"], matched)
                self.assertEqual(bool(matched), may_match_posix_glob_under(directory, [None, "runner/foo.py"]))

    def test_invalid_write_directories_cannot_silently_skip_required_rules(self):
        for directories in ("runner", [None], [""], ["runner/../elsewhere"], ["/runner"], ["runner\0dir"]):
            with self.subTest(directories=directories):
                with self.assertRaisesRegex(ValueError, "write_dirs"):
                    build_plan(make_policy(), stage="pr", changed_paths=[], write_dirs=directories)

    def test_slice_uses_direct_tests_without_model(self):
        plan = build_plan(make_policy(), stage="slice", changed_paths=["runner/src/foo.py"])
        self.assertEqual(plan["test_commands"], ["lint"])
        self.assertEqual(plan["verification_specs"], [])

    def test_rules_consume_both_paths_from_rename_and_deduplicate_commands(self):
        old_path, new_path = "docs/contract.md", "runner/src/contract.py"
        plan = build_plan(make_policy(), stage="pr", changed_paths=[old_path, new_path, old_path])
        reversed_plan = build_plan(make_policy(), stage="pr", changed_paths=[new_path, old_path])
        self.assertEqual(plan, reversed_plan)
        self.assertEqual(plan["matched_rules"], ["docs", "contract"])
        self.assertEqual(plan["test_commands"], ["lint", "check-docs", "check-contract"])
        self.assertEqual([spec["profile"] for spec in plan["verification_specs"]], ["opencode-ergo"])

    def test_docs_only_and_empty_merge_still_run_baseline_tests(self):
        for paths, reason in [(["docs/README.md"], "documentation_only"), ([], "empty_diff")]:
            with self.subTest(paths=paths):
                plan = build_plan(make_policy(), stage="merge", changed_paths=paths)
                self.assertEqual(plan["test_commands"], ["full-regression"])
                self.assertEqual(plan["verification_specs"], [])
                self.assertIn(reason, plan["reasons"])

    def test_docs_only_can_use_a_cheaper_baseline(self):
        policy = make_policy()
        policy["stages"]["merge"]["documentation_test_commands"] = ["check-links"]
        for paths, commands in [
            (["docs/README.md"], ["check-links"]),
            (["docs/README.md", "src/cli.py"], ["full-regression"]),
            (None, ["full-regression"]),
        ]:
            with self.subTest(paths=paths):
                plan = build_plan(policy, stage="merge", changed_paths=paths)
                self.assertEqual(plan["test_commands"], commands)

    def test_policy_model_requires_a_profile(self):
        policy = make_policy()
        policy["stages"]["pr"]["verifiers"] = [{"role": "contract-reviewer"}]
        with self.assertRaisesRegex(ValueError, "requires a pinned profile"):
            validate_policy(policy)

    def test_missing_scope_does_not_use_docs_shortcut_or_skip_rule_actions(self):
        plan = build_plan(make_policy(), stage="merge", changed_paths=None, review_base="base-sha")
        self.assertFalse(plan["scope_known"])
        self.assertIn("unknown_change_scope", plan["reasons"])
        self.assertEqual(plan["test_commands"], ["full-regression"])
        self.assertEqual(plan["matched_rules"], ["isolated-recovery-test"])
        specs = {spec["role"]: spec for spec in plan["verification_specs"]}
        self.assertEqual(set(specs), {"code-reviewer", "code-tester"})
        self.assertTrue(specs["code-reviewer"]["required"])
        self.assertEqual(specs["code-reviewer"]["profile"], "codex-sol")
        self.assertEqual(specs["code-reviewer"]["review_base"], "base-sha")

    def test_code_merge_runs_one_deep_review_and_only_matching_test_roles(self):
        plan = build_plan(make_policy(), stage="merge", changed_paths=["runner/test/foo.py"])
        self.assertEqual([spec["strategy"] for spec in plan["verification_specs"]], ["code-review-deep"])
        plan = build_plan(make_policy(), stage="merge", changed_paths=["runner/src/state_machine.py"])
        self.assertEqual(
            {spec["strategy"] for spec in plan["verification_specs"]},
            {"code-review-deep", "code-test-isolated"},
        )

    def test_conflicting_rule_roles_cannot_shadow_a_selected_spec(self):
        policy = make_policy()
        policy["stages"]["pr"]["verifiers"] = [{"role": "contract-reviewer", "profile": "another-profile"}]
        with self.assertRaisesRegex(ValueError, "conflicting verification policy specs"):
            build_plan(policy, stage="pr", changed_paths=["runner/contract.py"])

    def test_merge_cannot_override_implicit_reviewer(self):
        for spec in [
            {"role": "code-reviewer", "required": False},
            {"role": "duplicate", "strategy": "code-review-deep"},
        ]:
            with self.subTest(spec=spec):
                policy = make_policy()
                policy["stages"]["merge"]["verifiers"] = [spec]
                with self.assertRaisesRegex(ValueError, "defined by merge_review_profile"):
                    validate_policy(policy)

    def test_rejects_malformed_policy(self):
        policies = [
            dict(make_policy(), version=True),
            dict(make_policy(), merge_review_profile="   "),
            dict(make_policy(), documentation_paths=["/absolute/**"]),
            dict(make_policy(), stages={"slice": {}, "pr": {}, "merge": {}}),
            dict(make_policy(), stages={"slice": {}, "merge": {"test_commands": ["full"]}}),
            dict(make_policy(), accidental_key=True),
        ]
        policy = make_policy()
        policy["stages"]["slice"]["verifiers"] = [{"role": "docs", "strategy": ["egm-docs"]}]
        policies.append(policy)
        policy = make_policy()
        policy["stages"]["slice"]["verifiers"] = [{"role": "docs", "profil": "typo"}]
        policies.append(policy)
        for policy in policies:
            with self.subTest(policy=policy), self.assertRaises(ValueError):
                validate_policy(policy)

    def test_rejects_nonrepository_change_scope(self):
        for paths in ["/string", ["/absolute"], ["a/../b"], ["a//b"]]:
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                build_plan(make_policy(), stage="merge", changed_paths=paths)


if __name__ == "__main__":
    unittest.main()
