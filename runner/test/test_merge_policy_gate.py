from contextlib import closing, redirect_stdout
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from omb_runner import cli, state_machine, store, verifiers
from omb_runner.adapters import CliResult


class MergePolicyGateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        self.state = root / "state"
        self.test_marker = root / "merge-test-executions"
        self.test_command = f"printf x >> {shlex.quote(str(self.test_marker))}"
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Runner Test")
        self.git("config", "user.email", "runner@example.test")
        self.base_sha = self.commit(".omb-runner.json", json.dumps(self.profile()))
        self.git("switch", "-q", "-c", "candidate")

    def git(self, *args):
        return subprocess.run(
            ["git", *args], cwd=self.repo, capture_output=True, text=True, check=True,
        ).stdout.strip()

    def commit(self, path, text):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        self.git("add", "--", path)
        self.git("commit", "-q", "-m", f"update {path}")
        return self.git("rev-parse", "HEAD")

    def profile(self):
        return {
            "branch_base_ref": "main",
            "verification_policy": {
                "version": 1,
                "merge_review_profile": "codex-sol",
                "documentation_paths": ["docs/**"],
                "stages": {
                    "slice": {},
                    "pr": {},
                    "merge": {"test_commands": [self.test_command]},
                },
            },
        }

    def runner(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            code = cli.main(["--state-dir", str(self.state), "--db", str(self.state / "runner.sqlite3"), *args])
        return code, json.loads(output.getvalue())

    def merge_review(self, candidate, *args, base=None):
        return self.runner(
            "review", "--repo", str(self.repo), "--stage", "merge",
            "--base", base or self.base_sha, "--candidate-sha", candidate, *args,
        )

    def test_candidate_cannot_write_its_own_merge_policy(self):
        tampered = self.profile()
        policy = tampered["verification_policy"]
        policy["merge_review_profile"] = "candidate-selected-reviewer"
        policy["stages"]["merge"]["test_commands"] = ["true"]
        candidate = self.commit(".omb-runner.json", json.dumps(tampered))

        code, out = self.merge_review(candidate, "--preview-policy")
        self.assertEqual(code, 0, out)
        plan = out["verification_plan"]
        self.assertEqual(plan["test_commands"], [self.test_command])
        self.assertEqual([spec["profile"] for spec in plan["verification_specs"]], ["codex-sol"])
        self.assertFalse(self.test_marker.exists())

    def test_base_must_be_ancestor_of_exact_clean_candidate(self):
        candidate = self.commit("docs/README.md", "# Candidate")
        with self.subTest(condition="different candidate"):
            code, out = self.merge_review(self.base_sha, "--preview-policy")
            self.assertEqual(code, 2, out)
        with self.subTest(condition="dirty candidate"):
            (self.repo / "docs" / "README.md").write_text("# Dirty", encoding="utf-8")
            code, out = self.merge_review(candidate, "--preview-policy")
            self.assertEqual(code, 2, out)
            self.git("restore", "docs/README.md")
        with self.subTest(condition="advanced base"):
            self.git("switch", "-q", "main")
            advanced_base = self.commit("other.py", "value = 42")
            self.git("switch", "-q", "candidate")
            code, out = self.merge_review(candidate, "--preview-policy", base=advanced_base)
            self.assertEqual(code, 2, out)

    def test_exact_merge_evidence_is_reused_without_running_tests_again(self):
        candidate = self.commit("docs/README.md", "# Candidate")
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("no model for prose-only diff")):
            first_code, first = self.merge_review(candidate)
            second_code, second = self.merge_review(candidate)

        self.assertEqual(first_code, 0, first)
        self.assertEqual(second_code, 0, second)
        self.assertEqual(first["state"], "DONE")
        self.assertEqual(second["run_id"], first["run_id"])
        self.assertEqual(self.test_marker.read_text(encoding="utf-8"), "x")
        self.assertEqual(first["merge_candidate"]["base_sha"], self.base_sha)
        self.assertEqual(first["merge_candidate"]["candidate_sha"], candidate)
        self.assertRegex(first["merge_candidate"]["policy_sha256"], r"^[a-f0-9]{64}$")
        self.assertEqual(second["merge_candidate"], first["merge_candidate"])

    def test_shared_merge_review_links_registered_items_on_reuse(self):
        candidate = self.commit("docs/README.md", "# Candidate")
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            for item in ("reader", "undo"):
                store.register_work_item(conn, work_item_id=item, project_id="studio",
                                         title=item, acceptance=["Review passes"])
            first_code, first = self.merge_review(candidate, "--work-item-id", "reader")
            second_code, second = self.merge_review(candidate, "--work-item-id", "undo")
            self.assertEqual(first_code, 0, first)
            self.assertEqual(second_code, 0, second)
            self.assertEqual(first["run_id"], second["run_id"])
            self.assertEqual(self.merge_review(candidate, "--work-item-id", "unknown")[0], 2)
            rows = conn.execute("SELECT work_item_id, run_id FROM work_item_runs ORDER BY work_item_id")
            self.assertEqual([tuple(r) for r in rows], [("reader", first["run_id"]), ("undo", first["run_id"])])
            self.assertEqual(self.test_marker.read_text(), "x")

    def test_duplicate_merge_while_initial_run_active_returns_non_success(self):
        candidate = self.commit("docs/README.md", "# Candidate")
        with patch.object(
            state_machine, "drive",
            side_effect=lambda conn, config, run_id, **kwargs: state_machine.build_summary(conn, run_id),
        ) as drive:
            _, first = self.merge_review(candidate)
            code, duplicate = self.merge_review(candidate)

        self.assertNotEqual(duplicate["state"], "DONE")
        self.assertNotEqual(code, 0, duplicate)
        self.assertEqual(first["run_id"], duplicate["run_id"])
        drive.assert_called_once()
        self.assertFalse(self.test_marker.exists())

    def test_pr_done_does_not_satisfy_same_candidate_merge_requirements(self):
        candidate = self.commit("docs/README.md", "# Candidate")
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("no model for prose-only diff")):
            pr_code, pr = self.runner(
                "review", "--repo", str(self.repo), "--stage", "pr", "--base", self.base_sha,
            )
            self.assertFalse(self.test_marker.exists())
            merge_code, merge = self.merge_review(candidate)

        self.assertEqual(pr_code, 0, pr)
        self.assertEqual(pr["state"], "DONE")
        self.assertEqual(merge_code, 0, merge)
        self.assertNotEqual(merge["run_id"], pr["run_id"])
        self.assertEqual(merge["merge_candidate"]["candidate_sha"], candidate)
        self.assertEqual(self.test_marker.read_text(encoding="utf-8"), "x")

    def test_failed_base_policy_test_does_not_start_deep_review(self):
        self.git("switch", "-q", "main")
        policy = self.profile()
        policy["verification_policy"]["stages"]["merge"]["test_commands"] = ["exit 7"]
        base = self.commit(".omb-runner.json", json.dumps(policy))
        self.git("switch", "-q", "-C", "candidate")
        candidate = self.commit("src/changed.py", "value = 1")

        with patch.object(verifiers, "run_cli", side_effect=AssertionError("test failure should block the reviewer")):
            code, out = self.merge_review(candidate, base=base)
        self.assertEqual(code, 1, out)
        self.assertEqual(out["state"], "BLOCKED")
        self.assertEqual(out["merge_candidate"]["candidate_sha"], candidate)

    def test_different_trusted_base_gets_distinct_evidence_for_same_candidate(self):
        self.git("switch", "-q", "main")
        newer_base = self.commit("docs/notes.md", "# Main advanced")
        self.git("switch", "-q", "-C", "candidate")
        candidate = self.commit("docs/README.md", "# Candidate")
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("no model for prose-only diff")):
            first_code, first = self.merge_review(candidate)
            second_code, second = self.merge_review(candidate, base=newer_base)

        self.assertEqual(first_code, 0, first)
        self.assertEqual(second_code, 0, second)
        self.assertNotEqual(second["run_id"], first["run_id"])
        self.assertEqual(second["merge_candidate"]["base_sha"], newer_base)
        self.assertEqual(self.test_marker.read_text(encoding="utf-8"), "xx")

    def test_merge_finders_must_identify_the_candidate(self):
        from omb_runner.verifiers.code_review import _matches_revision
        run = {"current_sha": "candidate"}
        ctx = {"merge_candidate": {"candidate_sha": "candidate"}}
        for report in ({}, {"checked_sha": None}, {"checked_sha": "base"}):
            self.assertFalse(_matches_revision(report, run, ctx))
        self.assertTrue(_matches_revision({"checked_sha": "candidate"}, run, ctx))

    def test_passing_code_candidate_runs_one_deep_review_set(self):
        candidate = self.commit("src/changed.py", "value = 1")
        catalog = self.state.parent / "catalog.json"
        catalog.write_text(json.dumps({"profiles": [{
            "id": "codex-sol",
            "executor": "codex",
            "model": "test-premium-model",
            "tools": ["repository", "shell"],
            "effort": "high",
            "environment": "local",
            "quota_group": "test-premium",
            "availability": "available",
        }]}), encoding="utf-8")

        def fake_cli(request, config):
            self.assertEqual(self.test_marker.read_text(encoding="utf-8"), "x")
            self.assertEqual(request.model, "test-premium-model")
            self.assertIn("동일 기준·후보 SHA에서 runner가 직접 통과시킨 검사", request.prompt)
            self.assertIn(self.test_command, request.prompt)
            self.assertIn("policy-preflight-1-0.log", request.prompt)
            return CliResult(
                status="ok",
                exit_code=0,
                session_id=None,
                stdout_log_path=None,
                stderr_log_path=None,
                error_detail=None,
                retry_after_sec=None,
                structured_output={
                    "role": "code-reviewer",
                    "verdict": "pass",
                    "findings": [],
                    "checked_sha": candidate,
                    "evidence": ["reviewed candidate"],
                    "unverified_items": [],
                    "next_action": None,
                },
            )

        # The fixture catalog must not inherit this machine's provider cooldowns.
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(self.state / "readiness.json")}), patch.object(
            verifiers, "run_cli", side_effect=fake_cli,
        ) as verifier:
            first_code, first = self.merge_review(candidate, "--catalog", str(catalog))
            second_code, second = self.merge_review(candidate, "--catalog", str(catalog))

        self.assertEqual(first_code, 0, first)
        self.assertEqual(second_code, 0, second)
        self.assertEqual(first["run_id"], second["run_id"])
        self.assertEqual(first["verification_results"]["code-reviewer"]["review_base_sha"], self.base_sha)
        self.assertCountEqual(
            [args[0].step_name.rsplit(":", 1)[-1] for args, _ in verifier.call_args_list],
            ["finder1", "finder2"],
        )

    def test_merge_uses_two_specialties_from_trusted_tier_three_pool(self):
        profile = self.profile()
        policy = profile["verification_policy"]
        del policy["merge_review_profile"]
        policy["merge_review_selection"] = {"allowed_tiers": [3], "required_tools": ["shell", "repository"]}
        base = self.commit(".omb-runner.json", json.dumps(profile))
        candidate = self.commit("src/changed.py", "value = 2")
        source = Path(__file__).resolve().parents[2] / "model-selector/config/catalog.local.json"
        catalog = json.loads(source.read_text())
        for item in catalog["profiles"]:
            item["availability"] = "available"
        path = self.state.parent / "catalog.json"
        path.write_text(json.dumps(catalog))

        def verify(request, config):
            self.assertEqual(self.test_marker.read_text(), "x")
            self.assertTrue(request.read_only)
            return CliResult("ok", 0, None, {
                "role": "code-reviewer", "verdict": "pass", "findings": [],
                "checked_sha": candidate, "evidence": ["src/changed.py:1"],
                "unverified_items": [], "next_action": None,
            }, "", "", None, None)

        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(self.state / "unused")}), patch.object(
            verifiers, "run_cli", side_effect=verify,
        ) as launch:
            code, _ = self.merge_review(candidate, "--routing-intent", "routine", base=base)
            self.assertEqual(code, 2)
            launch.assert_not_called()
            code, result = self.merge_review(candidate, "--catalog", str(path),
                                             "--goal", "Analyze the repository", base=base)
        self.assertEqual(code, 0, result)
        self.assertNotIn("routing_intent", result["verifier_selections"]["code-reviewer"])
        self.assertCountEqual([(call.args[0].step_name, call.args[0].model) for call in launch.call_args_list], [
            ("verify:code-reviewer:finder1", "gpt-6.2-sol"),
            ("verify:code-reviewer:finder2", "gemini-4-neon-xhigh"),
        ])
        self.assertTrue(result["verification_results"]["code-reviewer"]["synthesizer_skipped"])

    def test_candidate_mutation_by_a_passing_test_blocks_before_model(self):
        self.git("switch", "-q", "main")
        profile = self.profile()
        profile["verification_policy"]["stages"]["merge"]["test_commands"] = [
            "echo 'mutated = True' >> src/changed.py",
        ]
        base = self.commit(".omb-runner.json", json.dumps(profile))
        self.git("switch", "-q", "-C", "candidate")
        candidate = self.commit("src/changed.py", "value = 1")

        with patch.object(verifiers, "run_cli", side_effect=AssertionError("mutated candidate must block")):
            code, out = self.merge_review(candidate, base=base)
        self.assertEqual(code, 1, out)
        self.assertEqual(out["state"], "BLOCKED")
        self.assertIn("policy_candidate_changed", [item.get("reason") for item in out["gate_summary"]["failures"]])

    def test_later_candidate_gets_distinct_evidence(self):
        first_candidate = self.commit("docs/README.md", "# First")
        second_candidate = self.commit("docs/README.md", "# Second")
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("no model for prose-only diff")):
            self.git("switch", "-q", "--detach", first_candidate)
            first_code, first = self.merge_review(first_candidate)
            self.git("switch", "-q", "--detach", second_candidate)
            second_code, second = self.merge_review(second_candidate)

        self.assertEqual(first_code, 0, first)
        self.assertEqual(second_code, 0, second)
        self.assertNotEqual(second["run_id"], first["run_id"])
        self.assertEqual(second["merge_candidate"]["candidate_sha"], second_candidate)
        self.assertEqual(self.test_marker.read_text(encoding="utf-8"), "xx")


if __name__ == "__main__":
    unittest.main()
