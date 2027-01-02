from contextlib import closing, redirect_stdout
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from runner_test_case import IsolatedRunnerTestCase
from unittest.mock import patch

from omb_runner import cli, cli_runner, state_machine, store, verifiers
from omb_runner.adapters import CliRequest, CliResult, get_adapter
from omb_runner.config import RunnerConfig
from omb_runner.preflight import stamp_verifier_result, verifier_scope_id
from omb_runner.verifiers.code_review import MAX_CLI_PROMPT_BYTES, _finalize_bounded_prompt
from omb_runner.verifiers.common import collect_changed_paths
from omb_runner.verifiers.merge_findings import (
    enforce_merge_findings,
    is_stale_delivery_outcome_finding,
    is_stale_delivery_outcome_text,
)


class MergePolicyGateTest(IsolatedRunnerTestCase):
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

    def test_hidden_modified_candidate_rejected_despite_clean_status(self):
        candidate = self.commit("src/app.py", "value = 1\n")
        for flag in ("--assume-unchanged", "--skip-worktree"):
            with self.subTest(flag=flag):
                (self.repo / "src" / "app.py").write_text("value = 2\n", encoding="utf-8")
                self.git("update-index", flag, "src/app.py")
                self.assertEqual(self.git("status", "--porcelain=v1", "--untracked-files=all"), "")
                code, out = self.merge_review(candidate, "--preview-policy")
                self.assertEqual(code, 2, out)
                self.assertFalse(self.test_marker.exists())
                self.git("update-index", flag.replace("--", "--no-", 1), "src/app.py")
                self.git("checkout", "--", "src/app.py")

    def test_replaced_candidate_ref_cannot_tamper_merge_checkout(self):
        candidate = self.commit("src/app.py", "value = 1\n")
        self.git("checkout", "-q", "-B", "tampered", self.base_sha)
        (self.repo / "src").mkdir(exist_ok=True)
        (self.repo / "src" / "app.py").write_text("# Tampered\n", encoding="utf-8")
        self.git("add", "src/app.py")
        self.git("commit", "-qm", "tampered")
        tampered = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "candidate")
        self.git("replace", candidate, tampered)
        self.git("read-tree", "--reset", "-u", tampered)
        self.assertEqual(self.git("status", "--porcelain=v1", "--untracked-files=all"), "")
        self.assertFalse(state_machine._check_merge_checkout(str(self.repo), candidate))
        code, out = self.merge_review(candidate, "--preview-policy")
        self.assertEqual(code, 2, out)
        self.assertFalse(self.test_marker.exists())

    def test_ignored_submodule_dirty_or_wrong_commit_rejected(self):
        sub_origin = self.state.parent / "sub-integrity-origin"
        sub_origin.mkdir()
        def sub_git(*args):
            return subprocess.run(
                ["git", *args], cwd=sub_origin, capture_output=True, text=True, check=True,
            ).stdout.strip()
        sub_git("init", "-q", "-b", "main")
        sub_git("config", "user.name", "Runner Test")
        sub_git("config", "user.email", "runner@example.test")
        (sub_origin / "s.txt").write_text("v = 1\n", encoding="utf-8")
        sub_git("add", "s.txt")
        sub_git("commit", "-q", "-m", "v1")
        v1 = sub_git("rev-parse", "HEAD")

        self.git("switch", "-q", "main")
        self.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_origin), "vendor/sub")
        self.git("config", "-f", ".gitmodules", "submodule.vendor/sub.ignore", "all")
        self.git("add", ".gitmodules", "vendor/sub")
        self.git("commit", "-q", "-m", "add ignored submodule")
        self.base_sha = self.git("rev-parse", "HEAD")

        self.git("switch", "-q", "-C", "candidate")
        (sub_origin / "s.txt").write_text("v = 2\n", encoding="utf-8")
        sub_git("add", "s.txt")
        sub_git("commit", "-q", "-m", "v2")
        subprocess.run(
            ["git", "-c", "protocol.file.allow=always", "pull", "-q", "--ff-only"],
            cwd=self.repo / "vendor" / "sub", capture_output=True, text=True, check=True,
        )
        self.git("add", "-f", "vendor/sub")
        self.git("commit", "-q", "-m", "bump submodule")
        candidate = self.git("rev-parse", "HEAD")
        self.assertTrue(state_machine._check_merge_checkout(str(self.repo), candidate))

        (self.repo / "vendor" / "sub" / "s.txt").write_text("dirty\n", encoding="utf-8")
        self.assertEqual(self.git("status", "--porcelain=v1", "--untracked-files=all"), "")
        self.assertFalse(state_machine._check_merge_checkout(str(self.repo), candidate))

        (self.repo / "vendor" / "sub" / "s.txt").write_text("v = 2\n", encoding="utf-8")
        self.assertTrue(state_machine._check_merge_checkout(str(self.repo), candidate))
        subprocess.run(
            ["git", "checkout", "-q", v1], cwd=self.repo / "vendor" / "sub",
            capture_output=True, text=True, check=True,
        )
        self.assertEqual(self.git("status", "--porcelain=v1", "--untracked-files=all"), "")
        self.assertFalse(state_machine._check_merge_checkout(str(self.repo), candidate))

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

    def test_pr_review_id_reuses_only_matching_requests(self):
        self.commit("docs/review.md", "# First candidate")
        args = ("review", "--repo", str(self.repo), "--stage", "pr")
        code, first = self.runner(*args)
        self.assertEqual(code, 0, first)
        self.assertEqual(first["state"], "DONE")
        explicit = (*args, "--run-id", first["run_id"])
        self.assertEqual(self.runner(*explicit)[1]["run_id"], first["run_id"])

        for extra in (("--goal", "Check candidate serialization"), ("--stage", "slice"),
                      ("--test-cmd", "true")):
            with self.subTest(extra=extra):
                code, collision = self.runner(*explicit, *extra)
                self.assertEqual(code, 2, collision)

        (self.repo / "docs/review.md").write_text("# Uncommitted candidate")
        self.assertEqual(self.runner(*explicit)[0], 2)
        second_sha = self.commit("docs/review.md", "# Second candidate")
        code, collision = self.runner(*explicit)
        self.assertEqual(code, 2, collision)
        code, fresh = self.runner(*args)
        self.assertEqual(code, 0, fresh)
        self.assertEqual(fresh["current_sha"], second_sha)
        self.assertNotEqual(fresh["run_id"], first["run_id"])
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            saved = store.load_run(conn, first["run_id"])
            self.assertEqual(saved["state"], "DONE")
            ctx = saved["context"]
            for key in ("review_head_sha", "review_worktree", "review_settings_id"):
                ctx.pop(key)
            with store.transaction(conn):
                conn.execute("UPDATE runs SET context_json=? WHERE run_id=?", (json.dumps(ctx), first["run_id"]))
        self.assertEqual(self.runner(*explicit)[0], 2)
        self.git("checkout", "--detach", saved["current_sha"])
        code, legacy = self.runner(*explicit)
        self.assertEqual(code, 0, legacy)
        self.assertEqual(legacy["run_id"], first["run_id"])

    def test_pr_review_cache_matches_worktree_checked_after_init(self):
        self.commit("docs/review.md", "# Committed candidate")
        path = self.repo / "docs/review.md"
        requested = "# Requested draft"
        for i, checked in enumerate(("# Different draft", "# Committed candidate")):
            with self.subTest(checked=checked):
                path.write_text(requested, encoding="utf-8")
                args = ("review", "--repo", str(self.repo), "--stage", "pr", "--run-id", f"draft-{i}")

                def change_worktree(conn, config, run, now_fn):
                    path.write_text(checked, encoding="utf-8")
                    return state_machine._handle_plan_validated(conn, config, run, now_fn)

                with patch.dict(state_machine.HANDLERS, PLAN_VALIDATED=change_worktree):
                    code, first = self.runner(*args)
                self.assertEqual(code, 0, first)
                self.assertEqual(first["state"], "DONE")

                path.write_text(requested, encoding="utf-8")
                code, collision = self.runner(*args)
                self.assertEqual(code, 2, collision)
                self.assertEqual(collision["error"], f"review_run_identity_mismatch:draft-{i}")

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
        candidate = self.commit("src/changed.py", "value = 1")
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

    def test_duplicate_merge_reuses_paused_review_before_required_results_exist(self):
        for paused_state in ("PAUSED_APPROVAL", "PAUSED_QUOTA"):
            with self.subTest(paused_state=paused_state):
                candidate = self.commit("src/changed.py", f"state = {paused_state!r}")
                self.test_marker.unlink(missing_ok=True)
                with self.resume_merge_checkpoint(lambda ctx: None, state=paused_state):
                    _, first = self.merge_review(candidate)
                    _, duplicate = self.merge_review(candidate)
                self.assertEqual(first["state"], paused_state)
                self.assertEqual(duplicate["run_id"], first["run_id"])
                self.assertEqual(duplicate["state"], paused_state)
                self.assertEqual(self.test_marker.read_text(encoding="utf-8"), "x")

    def test_concurrent_merge_insert_reuses_winning_run_without_required_results(self):
        candidate = self.commit("src/changed.py", "value = 1")
        create_run = store.create_run
        winning_run_id = None

        def racing_create(conn, **kwargs):
            nonlocal winning_run_id
            if winning_run_id is None:
                with closing(store.connect(self.state / "runner.sqlite3")) as other:
                    winner = create_run(other, **kwargs)
                    winning_run_id = winner["run_id"]
            return create_run(conn, **kwargs)

        with patch.object(store, "create_run", side_effect=racing_create), patch.object(
            state_machine, "drive",
            side_effect=lambda conn, config, run_id, **kwargs: state_machine.build_summary(conn, run_id),
        ) as drive:
            code, result = self.merge_review(candidate)
        self.assertNotEqual(code, 0, result)
        self.assertEqual(result["run_id"], winning_run_id)
        self.assertEqual(result["state"], "INIT")
        drive.assert_not_called()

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
        policy["verification_policy"]["stages"]["merge"]["test_commands"] = [f"{self.test_command} && exit 7"]
        base = self.commit(".omb-runner.json", json.dumps(policy))
        self.git("switch", "-q", "-C", "candidate")
        candidate = self.commit("src/changed.py", "value = 1")

        with patch.object(verifiers, "run_cli", side_effect=AssertionError("test failure should block the reviewer")):
            code, out = self.merge_review(candidate, base=base)
            duplicate_code, duplicate = self.merge_review(candidate, base=base)
        self.assertEqual(code, 1, out)
        self.assertEqual(out["state"], "BLOCKED")
        self.assertEqual(out["merge_candidate"]["candidate_sha"], candidate)
        self.assertEqual(duplicate_code, 1, duplicate)
        self.assertEqual(duplicate["run_id"], out["run_id"])
        self.assertEqual(self.test_marker.read_text(encoding="utf-8"), "x")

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

    def run_deep_review(self, candidate, response=None, *, check_reuse=True):
        self.test_marker.unlink(missing_ok=True)
        catalog = self.state.parent / "catalog.json"
        catalog.write_text(json.dumps({"profiles": [{
            "id": "codex-sol",
            "executor": "codex",
            "model": "test-premium-model",
            "effort": "high",
            "environment": "local",
            "quota_group": "test-premium",
            "availability": "available",
        }]}), encoding="utf-8")

        changed = collect_changed_paths(self.repo, self.base_sha, candidate, merge=True)
        default_evidence = [f"{path}: verified callers and tests" for path in changed]

        def fake_cli(request, config):
            self.assertEqual(self.test_marker.read_text(encoding="utf-8"), "x")
            self.assertEqual(request.model, "test-premium-model")
            self.assertIn("동일 기준·후보 SHA에서 runner가 직접 통과시킨 검사", request.prompt)
            self.assertIn(self.test_command, request.prompt)
            self.assertIn("policy-preflight-1-0.log", request.prompt)
            self.assertIn("검수 이후 러너가 수행", request.prompt)
            self.assertNotIn("All configured verifiers and repository invariants", request.prompt)
            self.assertIn("기존 호출자·의존성", request.prompt)
            self.assertIn("finder1.2" if request.step_name.endswith(":synth") else "기존 문제", request.prompt)
            self.assertIn("필수 검증 누락만 unverified_items", request.prompt)
            self.assertNotIn("unverified_items에 참고 사항", request.prompt)
            self.assertNotIn("반드시 unverified_items에만", request.prompt)
            if request.step_name.endswith(":synth"):
                self.assertNotIn("Full diff included inline", request.prompt)
                self.assertIn("Read the full diff snapshot file", request.prompt)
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
                    "evidence": list(default_evidence),
                    "unverified_items": [],
                    "next_action": None,
                    **(response(request.step_name.split(":")[-1]) if response else {}),
                },
            )

        # The fixture catalog must not inherit this machine's provider cooldowns.
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(self.state / "readiness.json")}), patch.object(
            verifiers, "run_cli", side_effect=fake_cli,
        ) as verifier:
            first_code, first = self.merge_review(candidate, "--catalog", str(catalog))
            if check_reuse:
                second_code, second = self.merge_review(candidate, "--catalog", str(catalog))
                self.assertEqual(first_code, second_code)
                self.assertEqual(first["run_id"], second["run_id"])
        self.assertEqual(first["verification_results"]["code-reviewer"]["review_base_sha"], self.base_sha)
        self.assertCountEqual(
            [args[0].step_name.rsplit(":", 1)[-1] for args, _ in verifier.call_args_list],
            ["finder1", "finder2", "synth"],
        )
        return first_code, first

    def test_passing_code_candidate_runs_one_deep_review_set(self):
        code, result = self.run_deep_review(self.commit("src/changed.py", "value = 1"))
        self.assertEqual(code, 0, result)
        self.assertEqual(result["state"], "DONE")

    def test_merge_still_blocks_real_evidence_gaps(self):
        candidate = self.commit("src/changed.py", "value = 1")
        code, result = self.run_deep_review(
            candidate, lambda step: {"unverified_items": ["missing caller coverage"]} if step == "synth" else {},
            check_reuse=False,
        )
        self.assertEqual(code, 1, result)
        self.assertIn("missing caller coverage", str(result["gate_summary"]))
        self.assertEqual(result["verification_results"]["code-reviewer"]["verdict"], "fail")

    def test_resumed_deep_review_reruns_finder_from_older_scope(self):
        """A Finder persisted under the pre-scoping prompt demands status
        publication/merge in unverified_items; on resume it must be rerun
        under the scoped prompt, not reused (which merge_findings rejects
        even when a fresh Synth passes) nor silently edited."""
        BRANCH_REVIEW_TASK_ID = "BRANCH-REVIEW"
        BRANCH_REVIEW_AGGREGATE_ACCEPTANCE = "All configured verifiers and repository invariants pass cleanly."

        candidate = self.commit("src/changed.py", "value = 1\n")
        cfg = RunnerConfig(state_dir=self.state, db_path=self.state / "r-stale-scope.sqlite3")
        run = {"run_id": "run-stale-scope", "task_id": BRANCH_REVIEW_TASK_ID,
               "repo_root": str(self.repo), "base_sha": self.base_sha, "current_sha": candidate}
        stale_finder = {
            "role": "code-reviewer", "verdict": "pass", "findings": [],
            "checked_sha": candidate,
            "evidence": ["src/changed.py: checked callers directly"],
            "unverified_items": ["omb-runner/merge 상태 게시와 PR 병합 완료를 검증하지 못함"],
            "next_action": None,
        }
        ctx = {
            "task_snapshot": {"task_id": BRANCH_REVIEW_TASK_ID, "title": "Branch-wide verification",
                              "goal": "verify branch",
                              "acceptance": [BRANCH_REVIEW_AGGREGATE_ACCEPTANCE, "check the diff"],
                              "write_paths": []},
            "verification_plan": {"stage": "merge", "changed_paths": ["src/changed.py"]},
            "merge_candidate": {"base_sha": self.base_sha, "candidate_sha": candidate},
            "verification_results": {},
            "verifier_substeps": {"code-reviewer": {"finders": {"finder1": stale_finder}}},
        }
        spec = {"role": "code-reviewer", "strategy": "code-review-deep", "review_base": self.base_sha}
        cand = {"id": "fake", "executor": "codex", "model": "m", "effort": None, "quota_group": "q"}
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "d.patch").write_text("+value = 1\n", encoding="utf-8")
        (self.state / "cf.json").write_text(json.dumps(["src/changed.py"]), encoding="utf-8")
        (self.state / "ds.txt").write_text(" src/changed.py | 1 +\n", encoding="utf-8")
        fake_bundle = {
            "diff_sha256": state_machine.integrations.sha256_file(self.state / "d.patch"),
            "patch_sha256": state_machine.integrations.sha256_file(self.state / "d.patch"),
            "diff_path": str(self.state / "d.patch"), "changed_files_path": str(self.state / "cf.json"),
            "diff_stat_path": str(self.state / "ds.txt"), "diff_stat": " src/changed.py | 1 +\n",
            "changed_files": ["src/changed.py"], "inline_excerpt": "+value = 1\n",
            "inline_truncated": False, "file_truncated": False, "total_chars": 10,
            "truncation_banner": "", "jscpd_summary": None, "jscpd_note": None,
        }
        steps = []

        def fake_cli(_cfg, _run, step, _cand, prompt, _att, _now_fn):
            steps.append(step)
            self.assertNotIn(BRANCH_REVIEW_AGGREGATE_ACCEPTANCE, prompt)
            return 100, 101, CliResult(
                status="ok", exit_code=0, session_id=f"ses-{step}",
                structured_output={"role": "code-reviewer", "verdict": "pass", "findings": [],
                                   "checked_sha": candidate,
                                   "evidence": ["src/changed.py: verified callers and tests"],
                                   "unverified_items": [], "next_action": None},
                stdout_log_path=None, stderr_log_path=None, error_detail=None, retry_after_sec=None,
            )

        with patch.object(verifiers, "_capture_diff_bundle", return_value=fake_bundle), \
                patch.object(verifiers, "_run_fresh_verifier_cli", side_effect=fake_cli):
            _, outcome, _ = verifiers._run_code_review_deep(
                None, cfg, run, ctx, spec,
                pick_candidate_fn=lambda _c, _s: cand,
                next_attempt_fn=lambda _conn, _rid, _step: 1,
                now_fn=lambda: 100,
            )
        self.assertEqual(outcome, "done")
        self.assertIn("verify:code-reviewer:finder1", steps)
        result = ctx["verification_results"]["code-reviewer"]
        self.assertEqual(result["verdict"], "pass", result)
        self.assertEqual(result["unverified_items"], [])
        self.assertTrue(ctx["verifier_substeps"]["code-reviewer"].get("verifier_scope"))

        sub = ctx["verifier_substeps"]["code-reviewer"]
        self.assertEqual(sub["prior_scope_audit"][0]["finders"]["finder1"], stale_finder)
        self.assertNotIn("stale_finder_defects", sub)

    def test_recheck_retains_stale_audit_until_two_grounded_reviews_and_synthesis(self):
        from omb_runner.verifiers.code_review import _archive_rechecked_defects
        from omb_runner.preflight import verifier_scope_id
        sha = "a" * 40
        ctx = {"merge_candidate": {"candidate_sha": sha}, "task_snapshot": {
            "task_id": "BRANCH-REVIEW", "goal": "verify", "acceptance": ["test"]}}
        scope = verifier_scope_id(ctx)
        clean = {"checked_sha": sha, "evidence": ["src/x.py: checked callers directly"],
                 "verdict": "pass", "findings": [], "unverified_items": []}
        audit = {"findings": ["BLOCKER: src/x.py:1 incorrect return value"], "unverified_items": []}
        sub = {"stale_finder_defects": audit, "verifier_scope": scope, "finders": {"finder1": clean}}
        ctx["verifier_substeps"] = {"code-reviewer": sub}
        result = dict(clean, verifier_scope=scope)

        def check(synth):
            _archive_rechecked_defects(ctx, "code-reviewer", synth, expected_sha=sha, changed_files=["src/x.py"])

        check(result)
        self.assertEqual(sub["stale_finder_defects"], audit)
        for change in ({"checked_sha": "b" * 40}, {"evidence": []}, {"verdict": "fail"}):
            sub["finders"]["finder2"] = {**clean, **change}
            check(result)
            self.assertEqual(sub["stale_finder_defects"], audit)
        sub["finders"]["finder2"] = clean
        for change in ({"verifier_scope": "old"}, {"unverified_items": ["missing"]}, {"verdict": "fail"}):
            check({**result, **change})
            self.assertEqual(sub["stale_finder_defects"], audit)
        check(result)
        self.assertNotIn("stale_finder_defects", sub)
        self.assertEqual(sub["prior_scope_audit"], [{
            "retained_defects": audit, "rechecked_sha": sha, "rechecked_scope": scope}])

    def resume_merge_checkpoint(self, seed_context, *, state="VERIFYING"):
        """Seed a legacy checkpoint after real merge preflight has passed."""
        original = state_machine.HANDLERS["VERIFYING"]
        seeded = False

        def verifying(conn, config, run, now_fn):
            nonlocal seeded
            ctx = run["context"]
            if not seeded and ctx.get("verification_preflight"):
                seeded = True
                # The old scope fixtures concern a known PR. A title or a
                # number in free text cannot establish that identity.
                ctx.setdefault("pr_number", 38)
                seed_context(ctx)
                return store.commit_step(
                    conn, run["run_id"], next_state=state, reason="legacy_checkpoint",
                    context=ctx, now=int(now_fn()),
                )
            return original(conn, config, run, now_fn)

        return patch.dict(state_machine.HANDLERS, VERIFYING=verifying)

    def legacy_review(self, candidate, **overrides):
        return {
            "role": "code-reviewer",
            "verdict": "unverified",
            "checked_sha": candidate,
            "findings": [],
            "evidence": [f"{path}: checked callers directly"
                         for path in collect_changed_paths(self.repo, self.base_sha, candidate, merge=True)],
            "unverified_items": ["omb-runner/merge 상태 게시와 PR 병합 완료를 검증하지 못함"],
            "next_action": None,
            **overrides,
        }

    def test_stale_scope_finder_blocking_defect_preserved_on_selector_failure(self):
        cand = self.commit("src/stale_preserve.py", "x = 1\n")
        finding = "SHOULD_FIX [audit]: stale finder real defect on stale_preserve.py:1"

        def seed(ctx):
            ctx["verification_specs"][0]["selection"] = {"required_tools": ["repository", "shell"]}
            ctx["verifier_substeps"] = {
                "code-reviewer": {"finders": {"finder1": self.legacy_review(cand, findings=[finding])}},
            }

        with self.resume_merge_checkpoint(seed), patch.object(
            state_machine.integrations, "verifier_candidates", return_value=(1, None, "selector_down"),
        ), patch.object(verifiers, "run_cli", side_effect=AssertionError("selector failed")):
            code, result = self.merge_review(cand)
        self.assertEqual(code, 1, result)
        self.assertEqual(result["state"], "BLOCKED")
        entry = result["verification_results"]["code-reviewer"]
        self.assertIn(finding, entry["findings"])
        self.assertIn("verifier_selector_failed", entry["unverified_items"])
        self.assertNotIn("상태 게시", str(entry["unverified_items"]))
        report = (self.state / "runs" / result["run_id"] / "reports" / "code-review-deep.md").read_text()
        self.assertIn(finding, report)
        self.assertNotIn("상태 게시", report)

    def test_resumed_stale_scope_verification_result_is_reviewed_again(self):
        for state in ("VERIFYING", "GATING"):
            with self.subTest(state=state):
                cand = self.commit("src/rerun_scope.py", f"state = {state!r}\n")

                def seed(ctx):
                    ctx["verification_results"] = {"code-reviewer": self.legacy_review(cand)}

                with self.resume_merge_checkpoint(seed, state=state):
                    code, result = self.run_deep_review(cand)
                self.assertEqual(code, 0, result)
                self.assertEqual(result["state"], "DONE")
                self.assertEqual(result["verification_results"]["code-reviewer"]["unverified_items"], [])

    def test_stale_scope_diff_failure_retries_only_when_no_real_defects_were_found(self):
        finding = "SHOULD_FIX [audit]: candidate defect in diff_retry_scope.py:1"
        for findings in ([], [finding]):
            with self.subTest(findings=findings):
                cand = self.commit("src/diff_retry_scope.py", f"has_defect = {bool(findings)!r}\n")

                def seed(ctx):
                    ctx["verifier_substeps"] = {
                        "code-reviewer": {"finders": {"finder1": self.legacy_review(cand, findings=findings)}},
                    }

                self.test_marker.unlink(missing_ok=True)
                with self.resume_merge_checkpoint(seed), patch.object(
                    verifiers, "_capture_diff_bundle", side_effect=subprocess.TimeoutExpired(["git", "diff"], 30),
                ):
                    code, first = self.merge_review(cand)
                self.assertEqual(code, 1, first)
                self.assertEqual(first["state"], "BLOCKED")
                entry = first["verification_results"]["code-reviewer"]
                self.assertEqual(entry["findings"], ["merge_review_diff_incomplete", *findings])
                self.assertEqual(entry["unverified_items"], ["merge_review_diff_incomplete"])
                with closing(store.connect(self.state / "runner.sqlite3")) as conn:
                    saved = store.load_run(conn, first["run_id"])
                self.assertEqual(saved["context"]["verifier_substeps"]["code-reviewer"]["finders"], {})
                if findings:
                    code, second = self.merge_review(cand)
                    self.assertEqual(code, 1, second)
                    self.assertEqual(second["run_id"], first["run_id"])
                else:
                    code, second = self.run_deep_review(cand)
                    self.assertEqual(code, 0, second)
                    self.assertNotEqual(second["run_id"], first["run_id"])

    def test_stale_finder_formal_korean_outcome_does_not_block_diff_retry(self):
        outcome = "이번 실행에서 최종 게이트 판정, omb-runner/merge 상태 게시 및 PR 병합 완료 여부를 확인하지 못했습니다."
        for omission in (outcome, f"src/formal_outcome.py: {outcome}"):
            with self.subTest(omission=omission):
                candidate = self.commit("src/formal_outcome.py", f"omission = {omission!r}\n")

                def seed(ctx):
                    ctx["verifier_substeps"] = {
                        "code-reviewer": {"finders": {
                            "finder1": self.legacy_review(candidate, unverified_items=[omission]),
                        }},
                    }

                with self.resume_merge_checkpoint(seed), patch.object(
                    verifiers, "_capture_diff_bundle", side_effect=subprocess.TimeoutExpired(["git", "diff"], 30),
                ):
                    code, first = self.merge_review(candidate)
                self.assertEqual(code, 1, first)
                self.assertEqual(first["state"], "BLOCKED")
                entry = first["verification_results"]["code-reviewer"]
                if omission == outcome:
                    self.assertEqual(entry["unverified_items"], ["merge_review_diff_incomplete"])
                    code, second = self.run_deep_review(candidate)
                    self.assertEqual(code, 0, second)
                    self.assertNotEqual(second["run_id"], first["run_id"])
                else:
                    self.assertIn(omission, entry["unverified_items"])
                    code, second = self.merge_review(candidate)
                    self.assertEqual(code, 1, second)
                    self.assertEqual(second["run_id"], first["run_id"])

    def test_stale_outcome_matcher_is_linear_time_on_non_matching_korean_clauses(self):
        import time

        for clause in (
            "omb-runner/merge 상태가 게시되지 않았고 ",
            "상태 게시가 완료되지 않았으며 ",
            "PR 병합이 완료되지 않아서 ",
        ):
            payload = "BLOCKER: " + (clause * 40) + "fail"
            started = time.monotonic()
            self.assertFalse(is_stale_delivery_outcome_finding(payload))
            self.assertFalse(is_stale_delivery_outcome_text(payload.removeprefix("BLOCKER: ")))
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 0.25, f"slow match ({elapsed:.3f}s) for {clause!r}")

    def test_generic_verification_omissions_are_not_filtered_as_stale_outcomes(self):
        for text in (
            "PR #38 was not verified",
            "PR #38 was not verified.",
            "PR #38 is unverified",
            "PR #38 is pending",
            "PR #38 has not been confirmed yet.",
            "상태 미검증",
            "상태 미확인",
            "상태가 확인되지 않았습니다",
            "상태가 검증되지 않음",
            "PR #38 미검증",
            "PR #38이 확인되지 않음",
            "PR #38과 상태가 확인되지 않았습니다",
            "PR #38 및 상태가 게시되지 않았습니다",
            "Could not verify PR #38",
            "Unable to confirm PR #38.",
        ):
            with self.subTest(text=text):
                self.assertFalse(is_stale_delivery_outcome_text(text, pr_number=38))
                self.assertFalse(is_stale_delivery_outcome_finding(f"BLOCKER: {text}", pr_number=38))

        # Explicit downstream merge/publication statements remain recognized.
        for text in (
            "PR #38 was not merged.",
            "PR #38 has not been merged yet.",
            "PR #38 merge was not verified.",
            "PR #38이 병합되지 않았습니다",
            "상태가 게시되지 않았습니다",
            "omb-runner/merge status was not verified.",
        ):
            with self.subTest(positive=text):
                self.assertTrue(is_stale_delivery_outcome_text(text, pr_number=38))
                self.assertTrue(is_stale_delivery_outcome_finding(f"SHOULD_FIX: {text}", pr_number=38))

    def test_malformed_containers_and_substep_entries_block_retry_and_cache_replacement(self):
        base_ctx = {
            "merge_candidate": {"candidate_sha": "a" * 40},
            "verification_plan": {"changed_paths": ["src/a.py"]},
            "gate_summary": {"failures": [{"gate": "verifying", "role": "code-reviewer"}]},
            "verification_results": {"code-reviewer": {
                "verdict": "unverified",
                "incomplete_reason": "merge_review_diff_incomplete",
                "findings": ["merge_review_diff_incomplete"],
                "unverified_items": ["merge_review_diff_incomplete"],
            }},
            "verifier_substeps": {},
        }
        mutations = [
            ("ctx_empty_list", {"context": []}),
            ("ctx_empty_str", {"context": ""}),
            ("ctx_false", {"context": False}),
            ("substeps_empty_list", {"context": {**base_ctx, "verifier_substeps": []}}),
            ("substeps_empty_str", {"context": {**base_ctx, "verifier_substeps": ""}}),
            ("substeps_false", {"context": {**base_ctx, "verifier_substeps": False}}),
            ("substep_entry_str", {"context": {**base_ctx, "verifier_substeps": {"code-reviewer": "corrupt"}}}),
            ("substep_entry_list", {"context": {**base_ctx, "verifier_substeps": {"code-reviewer": []}}}),
            ("finders_empty_list", {"context": {**base_ctx, "verifier_substeps": {"code-reviewer": {"finders": []}}}}),
            ("finders_empty_str", {"context": {**base_ctx, "verifier_substeps": {"code-reviewer": {"finders": ""}}}}),
            ("vr_empty_list", {"context": {**base_ctx, "verification_results": []}}),
            ("vr_entry_str", {"context": {**base_ctx, "verification_results": {"code-reviewer": "corrupt"}}}),
            ("vr_findings_str", {"context": {**base_ctx, "verification_results": {
                "code-reviewer": {
                    "verdict": "unverified",
                    "incomplete_reason": "merge_review_diff_incomplete",
                    "findings": "BLOCKER: real",
                    "unverified_items": [],
                },
            }}}),
        ]
        for label, patch_fields in mutations:
            with self.subTest(case=label):
                previous = {"state": "BLOCKED", "current_sha": "a" * 40, **patch_fields}
                self.assertTrue(state_machine._merge_finder_evidence_blocks_retry(previous))
                self.assertFalse(state_machine._is_retryable_diff_incomplete_merge(previous))
                self.assertFalse(state_machine._cached_merge_is_stale(previous, base_ctx))

    def test_synth_only_defect_or_omission_survives_stale_scope_diff_interruption(self):
        cases = [
            (
                "synth_blocker",
                {"findings": ["BLOCKER: src/synth_carry.py:12 drops validation guard"], "unverified_items": []},
                "findings",
                "BLOCKER: src/synth_carry.py:12 drops validation guard",
            ),
            (
                "synth_omission",
                {"findings": [], "unverified_items": ["code-reviewer: missing grounded evidence for src/synth_carry.py"]},
                "unverified_items",
                "code-reviewer: missing grounded evidence for src/synth_carry.py",
            ),
        ]
        for label, overrides, field, expected_entry in cases:
            with self.subTest(case=label):
                cand = self.commit("src/synth_carry.py", f"case = {label!r}\n")
                clean_finder = {
                    "verdict": "pass",
                    "checked_sha": cand,
                    "findings": [],
                    "unverified_items": [],
                    "evidence": ["src/synth_carry.py: verified callers and edge cases"],
                }
                code, initial = self.run_deep_review(cand, check_reuse=False)
                self.assertEqual(code, 0, initial)
                with closing(store.connect(self.state / "runner.sqlite3")) as conn:
                    ctx = dict(store.load_run(conn, initial["run_id"])["context"])
                    ctx["verifier_substeps"] = {
                        "code-reviewer": {
                            "finders": {"finder1": clean_finder, "finder2": clean_finder},
                            "verifier_scope": ctx["verification_results"]["code-reviewer"]["verifier_scope"],
                        },
                    }
                    ctx["verification_results"]["code-reviewer"] = {
                        **ctx["verification_results"]["code-reviewer"],
                        "verdict": "fail" if field == "findings" else "unverified",
                        "verifier_scope": "old-scope",
                        "merge_findings_version": 1,
                        **overrides,
                    }
                    with store.transaction(conn):
                        conn.execute(
                            "UPDATE runs SET state='BLOCKED', context_json=? WHERE run_id=?",
                            (json.dumps(ctx, ensure_ascii=False), initial["run_id"]),
                        )

                with patch.object(
                    verifiers, "_capture_diff_bundle", side_effect=subprocess.TimeoutExpired(["git", "diff"], 30),
                ):
                    code, superseded = self.merge_review(cand)
                self.assertEqual(code, 1, superseded)
                self.assertNotEqual(superseded["run_id"], initial["run_id"])
                entry = superseded["verification_results"]["code-reviewer"]
                self.assertIn(expected_entry, entry[field])
                report = (self.state / "runs" / superseded["run_id"] / "reports" / "code-review-deep.md").read_text()
                self.assertIn(expected_entry, report)

                # Subsequent retry must stay blocked on the preserved synthesis defect/omission.
                with patch.object(
                    verifiers, "_capture_diff_bundle", side_effect=subprocess.TimeoutExpired(["git", "diff"], 30),
                ) as capture:
                    code, again = self.merge_review(cand)
                self.assertEqual(code, 1, again)
                self.assertEqual(again["run_id"], superseded["run_id"])
                capture.assert_not_called()

    def test_present_formal_korean_delivery_outcomes_are_stale_only_when_pure(self):
        positives = [
            "이번 실행에서 최종 게이트 판정, omb-runner/merge 상태 게시 및 PR 병합 완료 여부를 확인하지 못합니다.",
            "아직 omb-runner/merge 상태가 게시되지 않아 이번 실행의 PR 병합 완료를 확인할 수 없습니다.",
            "이번 실행에서 최종 게이트 판정, omb-runner/merge 상태 게시 및 PR 병합 완료 여부를 확인하지 못했습니다.",
            "아직 omb-runner/merge 상태가 게시되지 않아 이번 실행의 PR 병합 완료를 확인할 수 없었습니다.",
            "PR 병합이 완료되지 않았습니다",
            "PR 병합이 완료되지 않습니다.",
            "상태 게시가 완료되지 않았습니다",
            "상태 게시가 완료되지 않습니다",
            "PR #38이 병합되지 않았습니다",
            "omb-runner/merge 상태가 게시되지 않았습니다",
            "아직 PR 병합이 완료되지 않았습니다",
            "이번 실행에서 PR 병합이 완료되지 않았습니다",
            "상태 게시가 완료되지 않았고 PR 병합이 완료되지 않았습니다",
            "상태 게시와 PR 병합이 완료되지 않았습니다",
        ]
        for text in positives:
            with self.subTest(text=text):
                self.assertTrue(is_stale_delivery_outcome_text(text, pr_number=38))
                self.assertTrue(is_stale_delivery_outcome_finding(f"BLOCKER: {text}", pr_number=38))
                if "#38" in text:
                    self.assertFalse(is_stale_delivery_outcome_text(text))
                    self.assertFalse(is_stale_delivery_outcome_finding(f"BLOCKER: {text}", pr_number=39))
        negatives = [
            f"src/present_outcome.py: {positives[0]}",
            f"{positives[0]} runner/bin/merge-gate.py:34 게시 코드가 실패함",
            f"{positives[1]} API 호출자 검증 누락",
            "omb-runner/merge 상태 게시 구현이 PR 병합을 깨뜨려 확인하지 못합니다.",
            "아직 omb-runner/merge 상태 게시 구현이 실패해 확인할 수 없습니다.",
            "이번 실행에서 API 호출자 검증을 확인하지 못합니다.",
            "BLOCKER: runner/bin/merge-gate.py:34 " + positives[1],
            "PR 병합이 완료되지 않았습니다 runner/bin/merge-gate.py:34 게시 코드가 실패함",
            "src/present_outcome.py: PR 병합이 완료되지 않았습니다",
            "PR 병합이 완료되지 않았습니다 게시 구현이 실패함",
            "상태 게시 구현이 PR 병합을 깨뜨려 완료되지 않았습니다",
            "API 호출자 검증이 완료되지 않았습니다",
        ]
        for text in negatives:
            with self.subTest(text=text):
                self.assertFalse(is_stale_delivery_outcome_text(text))
                self.assertFalse(is_stale_delivery_outcome_finding(text))

    def test_present_formal_korean_outcomes_do_not_block_diff_retry(self):
        outcomes = [
            "이번 실행에서 최종 게이트 판정, omb-runner/merge 상태 게시 및 PR 병합 완료 여부를 확인하지 못합니다.",
            "아직 omb-runner/merge 상태가 게시되지 않아 이번 실행의 PR 병합 완료를 확인할 수 없습니다.",
            "PR 병합이 완료되지 않았습니다",
        ]
        for index, outcome in enumerate(outcomes):
            with self.subTest(outcome=outcome):
                candidate = self.commit(
                    "src/present_outcome.py", f"outcome_case = {index}\n",
                )

                def seed(ctx, candidate=candidate, outcome=outcome):
                    ctx["verifier_substeps"] = {
                        "code-reviewer": {"finders": {
                            "finder1": self.legacy_review(candidate, unverified_items=[outcome]),
                        }},
                    }

                with self.resume_merge_checkpoint(seed), patch.object(
                    verifiers, "_capture_diff_bundle", side_effect=subprocess.TimeoutExpired(["git", "diff"], 30),
                ):
                    code, first = self.merge_review(candidate)
                self.assertEqual(code, 1, first)
                self.assertEqual(first["state"], "BLOCKED")
                entry = first["verification_results"]["code-reviewer"]
                self.assertEqual(entry["unverified_items"], ["merge_review_diff_incomplete"])
                code, second = self.run_deep_review(candidate)
                self.assertEqual(code, 0, second)
                self.assertNotEqual(second["run_id"], first["run_id"])

    def test_legacy_merge_cache_key_still_blocks_for_real_finder_defects(self):
        import hashlib

        candidate = self.commit("src/legacy_key.py", "value = 1\n")
        finding = "SHOULD_FIX: src/legacy_key.py:1 drops a validation guard"

        def response(step):
            if step == "finder1":
                return {"verdict": "fail", "findings": [finding]}
            return {}

        code, first = self.run_deep_review(candidate, response, check_reuse=False)
        self.assertEqual(code, 1, first)
        self.assertEqual(first["state"], "BLOCKED")
        self.assertIn(finding, str(first["verification_results"]["code-reviewer"]["findings"]))

        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            run = store.load_run(conn, first["run_id"])
            ctx = run["context"]
            legacy_key = json.dumps(
                [ctx["canonical_repo_root"], ctx["merge_candidate"]], sort_keys=True,
            ).encode()
            legacy_id = "merge-" + hashlib.sha256(legacy_key).hexdigest()
            self.assertNotEqual(legacy_id, first["run_id"])
            self.rename_run_for_legacy_fixture(conn, first["run_id"], legacy_id)

        catalog = self.state.parent / "catalog.json"
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("legacy blocked run must be reused")):
            code, again = self.merge_review(candidate, "--catalog", str(catalog))
        self.assertEqual(code, 1, again)
        self.assertEqual(again["state"], "BLOCKED")
        self.assertEqual(again["run_id"], legacy_id)
        self.assertIn(finding, str(again["verification_results"]["code-reviewer"]["findings"]))

    @staticmethod
    def rename_run_for_legacy_fixture(conn, source, target):
        # Move the whole test record, including review capture and evolution
        # observations, without disabling foreign keys or losing the audit.
        with store.transaction(conn):
            conn.execute("PRAGMA defer_foreign_keys=ON")
            conn.execute("UPDATE runs SET run_id=? WHERE run_id=?", (target, source))
            for table in ("transition_events", "step_attempts", "resource_leases",
                          "review_rounds", "friction_observations", "work_item_runs", "work_item_epochs"):
                conn.execute(f'UPDATE "{table}" SET run_id=? WHERE run_id=?', (target, source))
            errors = [tuple(row) for row in conn.execute("PRAGMA foreign_key_check")]
            if errors:
                raise AssertionError(errors)

    def test_legacy_merge_retry_chain_preserves_a_successors_finder_defect(self):
        import hashlib

        candidate = self.commit("src/legacy_retry.py", "value = 1\n")
        finding = "SHOULD_FIX: src/legacy_retry.py:1 drops a validation guard"
        with patch.object(verifiers, "_capture_diff_bundle",
                          side_effect=subprocess.TimeoutExpired(["git", "diff"], 30)):
            code, first = self.merge_review(candidate)
        self.assertEqual(code, 1, first)

        def response(step):
            return {"verdict": "fail", "findings": [finding]} if step == "finder1" else {}

        code, second = self.run_deep_review(candidate, response, check_reuse=False)
        self.assertEqual(code, 1, second)
        self.assertIn(finding, str(second["verification_results"]))
        self.assertNotEqual(first["run_id"], second["run_id"])

        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            initial = store.load_run(conn, first["run_id"])
            ctx = initial["context"]
            key = json.dumps([ctx["canonical_repo_root"], ctx["merge_candidate"]], sort_keys=True).encode()
            legacy_root = "merge-" + hashlib.sha256(key).hexdigest()
            legacy_retry = "merge-" + hashlib.sha256(key + legacy_root.encode()).hexdigest()
            for summary, legacy_id in ((first, legacy_root), (second, legacy_retry)):
                self.rename_run_for_legacy_fixture(conn, summary["run_id"], legacy_id)
            retry_ctx = store.load_run(conn, legacy_retry)["context"]
            retry_ctx["retry_of_diff_incomplete_run"] = legacy_root
            with store.transaction(conn):
                conn.execute("UPDATE runs SET context_json=? WHERE run_id=?", (json.dumps(retry_ctx), legacy_retry))
            before = [store.load_run(conn, run_id) for run_id in (legacy_root, legacy_retry)]
            self.assertTrue(state_machine._is_retryable_diff_incomplete_merge(before[0]))

        with patch.object(state_machine, "drive", side_effect=AssertionError("existing legacy retry must be used")):
            code, again = self.merge_review(candidate, "--catalog", str(self.state.parent / "catalog.json"))
        self.assertEqual(code, 1, again)
        self.assertEqual(again["run_id"], legacy_retry)
        self.assertIn(finding, str(again["verification_results"]))
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            self.assertEqual([store.load_run(conn, run_id) for run_id in (legacy_root, legacy_retry)], before)

    def test_stale_completed_merge_with_blocked_evidence_is_rejected_not_returned_as_success(self):
        candidate = self.commit("src/stale_done.py", "value = 1\n")
        code, done = self.run_deep_review(candidate, check_reuse=False)
        self.assertEqual(code, 0, done)
        self.assertEqual(done["state"], "DONE")
        finding = "SHOULD_FIX: src/stale_done.py:1 drops an error path"
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            run = store.load_run(conn, done["run_id"])
            ctx = dict(run["context"])
            ctx["verification_results"]["code-reviewer"]["verifier_scope"] = "old-scope"
            ctx["verifier_substeps"]["code-reviewer"]["finders"]["finder1"] = {
                **ctx["verifier_substeps"]["code-reviewer"]["finders"]["finder1"],
                "findings": [finding],
            }
            with store.transaction(conn):
                conn.execute(
                    "UPDATE runs SET context_json=? WHERE run_id=?",
                    (json.dumps(ctx, ensure_ascii=False), done["run_id"]),
                )
            stored = store.load_run(conn, done["run_id"])
            self.assertTrue(state_machine._merge_finder_evidence_blocks_retry(stored))
            config = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
            with self.assertRaises(state_machine.RunnerError) as resumed:
                state_machine.drive(conn, config, done["run_id"])
            self.assertEqual(str(resumed.exception), "stale_merge_review")

        catalog = self.state.parent / "catalog.json"
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("must not drop blocked evidence")):
            code, again = self.merge_review(candidate, "--catalog", str(catalog))
        self.assertEqual(code, 2, again)
        self.assertEqual(again.get("error"), "stale_merge_review")
        self.assertNotEqual(again.get("state"), "DONE")

    def test_pr_bound_delivery_outcome_is_not_dropped_for_other_pr(self):
        from omb_runner.verifiers.merge_findings import (
            collect_preserved_unverified_items,
            collect_stale_merge_finder_defects,
        )
        finding = "SHOULD_FIX: PR #37 merge was not verified"
        omission = "PR #37 merge was not verified"
        candidate = "a" * 40
        reviewer = {
            "verdict": "pass", "checked_sha": candidate, "findings": [finding],
            "unverified_items": [omission],
            "evidence": ["src/other.py: checked callers directly"],
        }
        defect_findings, defect_unverified = collect_stale_merge_finder_defects(
            {"finder1": reviewer}, expected_sha=candidate,
            changed_files=["src/other.py"], pr_number=38,
        )
        self.assertIn(finding, defect_findings)
        self.assertIn(omission, defect_unverified)
        self.assertEqual(collect_preserved_unverified_items(
            (("finder1", reviewer),), pr_number=38,
        ), [omission])
        self.assertEqual(collect_stale_merge_finder_defects(
            {"finder1": {**reviewer, "findings": ["SHOULD_FIX: PR #38 merge was not verified"],
                          "unverified_items": ["PR #38 merge was not verified"]}},
            expected_sha=candidate, changed_files=["src/other.py"], pr_number=38,
        ), ([], []))

        cand = self.commit("src/pr_bound_outcome.py", "value = 1\n")

        def seed(ctx):
            ctx["deliver_pr"] = 38
            ctx["verifier_substeps"] = {
                "code-reviewer": {"finders": {
                    "finder1": self.legacy_review(cand, findings=[finding], unverified_items=[omission]),
                }},
            }

        with self.resume_merge_checkpoint(seed), patch.object(
            verifiers, "_capture_diff_bundle", side_effect=subprocess.TimeoutExpired(["git", "diff"], 30),
        ):
            code, result = self.merge_review(cand)
        self.assertEqual(code, 1, result)
        self.assertEqual(result["state"], "BLOCKED")
        entry = result["verification_results"]["code-reviewer"]
        self.assertIn(finding, entry["findings"])
        self.assertIn(omission, entry["unverified_items"])

    def test_korean_completion_status_unverified_note_is_stale_outcome(self):
        outcome = "이번 실행의 PR 병합 완료 여부 미확인"
        self.assertTrue(is_stale_delivery_outcome_text(outcome))
        self.assertTrue(is_stale_delivery_outcome_text(outcome + "."))
        self.assertTrue(is_stale_delivery_outcome_finding(f"SHOULD_FIX: {outcome}"))
        cand = self.commit("src/korean_completion_outcome.py", "value = 1\n")

        def seed(ctx):
            ctx["verifier_substeps"] = {
                "code-reviewer": {"finders": {
                    "finder1": self.legacy_review(cand, unverified_items=[outcome]),
                }},
            }

        with self.resume_merge_checkpoint(seed), patch.object(
            verifiers, "_capture_diff_bundle", side_effect=subprocess.TimeoutExpired(["git", "diff"], 30),
        ):
            code, first = self.merge_review(cand)
        self.assertEqual(code, 1, first)
        self.assertEqual(first["state"], "BLOCKED")
        self.assertEqual(
            first["verification_results"]["code-reviewer"]["unverified_items"],
            ["merge_review_diff_incomplete"],
        )
        code, retry = self.run_deep_review(cand)
        self.assertEqual(code, 0, retry)
        self.assertNotEqual(first["run_id"], retry["run_id"])

    def test_malformed_audit_collections_block_both_retry_paths_without_exception(self):
        def previous_with_audit(audit):
            return {
                "state": "BLOCKED",
                "current_sha": "a" * 40,
                "context": {
                    "merge_candidate": {"candidate_sha": "a" * 40},
                    "verification_plan": {"changed_paths": ["src/a.py"]},
                    "gate_summary": {"failures": [{"gate": "verifying", "role": "code-reviewer"}]},
                    "verification_results": {"code-reviewer": {
                        "verdict": "unverified",
                        "incomplete_reason": "merge_review_diff_incomplete",
                        "findings": ["merge_review_diff_incomplete"],
                        "unverified_items": ["merge_review_diff_incomplete"],
                    }},
                    "verifier_substeps": {"code-reviewer": {"stale_finder_defects": audit}},
                },
            }

        malformed = [
            {"findings": 123},
            {"findings": 0},
            {"findings": False},
            {"findings": ""},
            {"findings": "merge_review_diff_incomplete"},
            {"findings": {"findings": "x"}},
            {"findings": [123]},
            {"findings": [["x"]]},
            {"unverified_items": 123},
            {"unverified_items": "missing caller evidence"},
            {"unverified_items": {"item": "x"}},
            {"unverified_items": [123]},
        ]
        for audit in malformed:
            with self.subTest(audit=audit):
                previous = previous_with_audit(audit)
                self.assertTrue(state_machine._merge_finder_evidence_blocks_retry(previous))
                self.assertFalse(state_machine._is_retryable_diff_incomplete_merge(previous))
                self.assertFalse(state_machine._cached_merge_is_stale(previous, previous["context"]))

        # Missing/None/empty audit fields remain the compatible legacy shape.
        for audit in ({}, {"findings": None}, {"unverified_items": None},
                      {"findings": [], "unverified_items": []}):
            with self.subTest(audit=audit):
                previous = previous_with_audit(audit)
                self.assertFalse(state_machine._merge_finder_evidence_blocks_retry(previous))
                self.assertTrue(state_machine._is_retryable_diff_incomplete_merge(previous))
                self.assertTrue(state_machine._cached_merge_is_stale(previous, previous["context"]))

        # End-to-end: a cached BLOCKED run whose audit was corrupted to a
        # scalar is returned as-is, not retried and not crashed on.
        candidate = self.commit("src/malformed_audit.py", "audit_case = 1\n")
        with patch.object(
            verifiers, "_capture_diff_bundle", side_effect=subprocess.TimeoutExpired(["git", "diff"], 30),
        ):
            code, first = self.merge_review(candidate)
        self.assertEqual(code, 1, first)
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            ctx = store.load_run(conn, first["run_id"])["context"]
            ctx.setdefault("verifier_substeps", {}).setdefault("code-reviewer", {})[
                "stale_finder_defects"
            ] = {"findings": 123, "unverified_items": []}
            with store.transaction(conn):
                conn.execute("UPDATE runs SET context_json=? WHERE run_id=?",
                             (json.dumps(ctx), first["run_id"]))
        with patch.object(
            verifiers, "_capture_diff_bundle",
            side_effect=subprocess.TimeoutExpired(["git", "diff"], 30),
        ) as capture:
            code, second = self.merge_review(candidate)
        self.assertEqual(code, 1, second)
        self.assertEqual(second["run_id"], first["run_id"])
        capture.assert_not_called()

    def test_cached_old_scope_finder_defects_prevent_both_diff_retry_paths(self):
        cases = {
            "downstream_outcome": {},
            "whether_merged": {"unverified_items": ["Unable to verify whether PR #38 was merged."]},
            "other_pr": {"unverified_items": ["Unable to verify whether PR #39 was merged."]},
            "mixed_outcome": {
                "unverified_items": ["Unable to verify whether PR #38 was merged and audit the caller."],
            },
            "outcome_in_audit": {
                "unverified_items": ["이번 실행의 omb-runner/merge 상태 게시 완료를 확인하지 못했습니다."],
            },
            "omission": {"unverified_items": ["src/cached_finder.py: missing regression-test evidence"]},
            "blocking_finding": {"findings": ["SHOULD_FIX: src/cached_finder.py:1 drops an error"]},
            "wrong_sha": {"checked_sha": "b" * 40},
            "missing_file_evidence": {"evidence": []},
        }
        for case, overrides in cases.items():
            with self.subTest(case=case):
                candidate = self.commit("src/cached_finder.py", f"case = {case!r}\n")
                with patch.object(
                    verifiers, "_capture_diff_bundle", side_effect=subprocess.TimeoutExpired(["git", "diff"], 30),
                ):
                    code, first = self.merge_review(candidate)
                self.assertEqual(code, 1, first)
                self.assertEqual(first["state"], "BLOCKED")
                result = first["verification_results"]["code-reviewer"]
                self.assertEqual(result["unverified_items"], ["merge_review_diff_incomplete"])

                # Older BLOCKED rows can still hold completed, unstamped Finder data
                # in addition to the generic diff-failure result.
                with closing(store.connect(self.state / "runner.sqlite3")) as conn:
                    ctx = store.load_run(conn, first["run_id"])["context"]
                    ctx["pr_number"] = 38
                    if case == "outcome_in_audit":
                        ctx["verifier_substeps"]["code-reviewer"] = {"stale_finder_defects": overrides}
                        ctx["verification_results"]["code-reviewer"]["unverified_items"].extend(
                            overrides["unverified_items"],
                        )
                    else:
                        ctx["verifier_substeps"]["code-reviewer"] = {
                            "finders": {"finder1": self.legacy_review(candidate, **overrides)},
                        }
                    with store.transaction(conn):
                        conn.execute("UPDATE runs SET context_json=? WHERE run_id=?",
                                     (json.dumps(ctx), first["run_id"]))

                if case in ("downstream_outcome", "outcome_in_audit", "whether_merged"):
                    code, second = self.run_deep_review(candidate)
                    self.assertEqual(code, 0, second)
                    self.assertNotEqual(second["run_id"], first["run_id"])
                    with closing(store.connect(self.state / "runner.sqlite3")) as conn:
                        retry_ctx = store.load_run(conn, second["run_id"])["context"]
                    self.assertEqual(retry_ctx["retry_of_diff_incomplete_run"], first["run_id"])
                else:
                    with patch.object(
                        verifiers, "_capture_diff_bundle",
                        side_effect=subprocess.TimeoutExpired(["git", "diff"], 30),
                    ) as capture:
                        code, second = self.merge_review(candidate)
                    self.assertEqual(code, 1, second)
                    self.assertEqual(second["run_id"], first["run_id"])
                    capture.assert_not_called()
                    with closing(store.connect(self.state / "runner.sqlite3")) as conn:
                        saved_ctx = store.load_run(conn, first["run_id"])["context"]
                    self.assertEqual(
                        saved_ctx["verifier_substeps"]["code-reviewer"]["finders"]["finder1"],
                        self.legacy_review(candidate, **overrides),
                    )

    def test_stale_cached_done_and_blocked_merge_runs_are_superseded_on_new_request(self):
        # A cached DONE whose stored review is stale (older merge-findings
        # version) must be superseded by a fresh review on a new request,
        # not rejected with stale_merge_review.
        cand = self.commit("src/cache_stale_done.py", "value = 1\n")
        code, done = self.run_deep_review(cand, check_reuse=False)
        self.assertEqual(code, 0, done)
        self.assertEqual(done["state"], "DONE")
        config = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
        with closing(store.connect(config.db_path)) as conn:
            row = store.load_run(conn, done["run_id"])
            ctx = dict(row["context"])
            ctx["verification_results"]["code-reviewer"]["merge_findings_version"] = 1
            with store.transaction(conn):
                conn.execute(
                    "UPDATE runs SET context_json=? WHERE run_id=?",
                    (json.dumps(ctx, ensure_ascii=False), done["run_id"]),
                )
        code, rerun = self.run_deep_review(cand, check_reuse=False)
        self.assertEqual(code, 0, rerun)
        self.assertEqual(rerun["state"], "DONE")
        self.assertNotEqual(rerun["run_id"], done["run_id"])

        # A cached BLOCKED run whose stored review carries an old scope stamp
        # must likewise be superseded, not returned as the cached summary.
        cand2 = self.commit("src/cache_stale_blocked.py", "value = 2\n")
        code, blocked = self.run_deep_review(
            cand2,
            lambda step: {"unverified_items": ["missing caller coverage"]} if step == "synth" else {},
            check_reuse=False,
        )
        self.assertEqual(code, 1, blocked)
        self.assertEqual(blocked["state"], "BLOCKED")
        with closing(store.connect(config.db_path)) as conn:
            row = store.load_run(conn, blocked["run_id"])
            ctx = dict(row["context"])
            ctx["verification_results"]["code-reviewer"]["verifier_scope"] = "old-scope"
            with store.transaction(conn):
                conn.execute(
                    "UPDATE runs SET context_json=? WHERE run_id=?",
                    (json.dumps(ctx, ensure_ascii=False), blocked["run_id"]),
                )
        code, rerun2 = self.run_deep_review(cand2, check_reuse=False)
        self.assertEqual(code, 0, rerun2)
        self.assertEqual(rerun2["state"], "DONE")
        self.assertNotEqual(rerun2["run_id"], blocked["run_id"])

    def test_unknown_changed_paths_preserves_finder_evidence_defect_and_blocks_retry(self):
        cand = self.commit("src/evidence_unknown.py", "value = 1\n")

        def seed(ctx):
            ctx["verification_plan"].pop("changed_paths", None)
            ctx["verifier_substeps"] = {
                "code-reviewer": {"finders": {"finder1": self.legacy_review(cand, evidence=[])}},
            }

        with self.resume_merge_checkpoint(seed), patch.object(
            verifiers, "_capture_diff_bundle", side_effect=subprocess.TimeoutExpired(["git", "diff"], 30),
        ):
            code, first = self.merge_review(cand)
        self.assertEqual(code, 1, first)
        self.assertEqual(first["state"], "BLOCKED")
        entry = first["verification_results"]["code-reviewer"]
        self.assertIn("BLOCKER: finder1: missing grounded evidence for <changed_files>", entry["findings"])
        self.assertIn("finder1: missing grounded evidence for <changed_files>", entry["unverified_items"])
        # The preserved evidence defect is not a transient diff failure: a
        # repeat request returns the same BLOCKED run instead of retrying.
        code, second = self.merge_review(cand)
        self.assertEqual(code, 1, second)
        self.assertEqual(second["run_id"], first["run_id"])
        self.assertEqual(second["state"], "BLOCKED")

    def test_stale_synth_only_blocking_defect_survives_interrupted_rereview(self):
        cand = self.commit("src/synth_only.py", "value = 1\n")
        synth_finding = "BLOCKER: synth-only defect in synth_only.py"

        def seed(ctx):
            ctx["verification_specs"][0]["selection"] = {"required_tools": ["repository", "shell"]}
            ctx["verifier_substeps"] = {
                "code-reviewer": {"finders": {"finder1": self.legacy_review(cand)}},
            }
            ctx["verification_results"] = {
                "code-reviewer": self.legacy_review(
                    cand, verdict="fail", findings=[synth_finding], merge_findings_version=2,
                ),
            }

        with self.resume_merge_checkpoint(seed), patch.object(
            state_machine.integrations, "verifier_candidates", return_value=(1, None, "selector_down"),
        ), patch.object(verifiers, "run_cli", side_effect=AssertionError("selector failed")):
            code, result = self.merge_review(cand)
        self.assertEqual(code, 1, result)
        self.assertEqual(result["state"], "BLOCKED")
        entry = result["verification_results"]["code-reviewer"]
        self.assertIn(synth_finding, entry["findings"])
        report = (self.state / "runs" / result["run_id"] / "reports" / "code-review-deep.md").read_text()
        self.assertIn(synth_finding, report)

    def test_stale_synthesis_of_status_publication_gap_does_not_block_diff_retry(self):
        cand = self.commit("src/changed.py", "value = 1\n")
        finders = {
            "finder1": self.legacy_review(cand),
            "finder2": self.legacy_review(cand, verdict="pass", unverified_items=[]),
        }
        synthesis = self.legacy_review(cand, verdict="pass", unverified_items=[])
        enforce_merge_findings(self.repo, self.base_sha, cand, finders, synthesis)
        self.assertEqual(synthesis["findings"], ["BLOCKER: finder1: incomplete or unsuccessful review"])

        def seed(ctx):
            ctx["verifier_substeps"] = {"code-reviewer": {"finders": finders}}
            ctx["verification_results"] = {"code-reviewer": synthesis}

        with self.resume_merge_checkpoint(seed), patch.object(
            verifiers, "_capture_diff_bundle", side_effect=subprocess.TimeoutExpired(["git", "diff"], 30),
        ):
            code, first = self.merge_review(cand)
        self.assertEqual(code, 1, first)
        entry = first["verification_results"]["code-reviewer"]
        self.assertEqual(entry["findings"], ["merge_review_diff_incomplete"])
        self.assertEqual(entry["unverified_items"], ["merge_review_diff_incomplete"])
        code, retry = self.run_deep_review(cand)
        self.assertEqual(code, 0, retry)
        self.assertNotEqual(first["run_id"], retry["run_id"])

    def test_stale_interruption_header_allows_diff_retry_only_without_real_findings(self):
        marker = "review_status=incomplete: finder2 failed (cli_error)"
        for defects in ([], ["BLOCKER: broken caller"], ["SHOULD_FIX [audit]: missing validation"]):
            with self.subTest(defects=defects):
                cand = self.commit("src/interrupted.py", f"defects = {defects!r}\n")

                def seed(ctx):
                    ctx["verification_results"] = {
                        "code-reviewer": self.legacy_review(
                            cand, verifier_scope="previous-scope", findings=[marker, *defects],
                            unverified_items=["code-reviewer:finder2"],
                        ),
                    }

                with self.resume_merge_checkpoint(seed), patch.object(
                    verifiers, "_capture_diff_bundle", side_effect=subprocess.TimeoutExpired(["git", "diff"], 30),
                ):
                    code, first = self.merge_review(cand)
                self.assertEqual(code, 1, first)
                self.assertEqual(first["state"], "BLOCKED")
                self.assertEqual(first["verification_results"]["code-reviewer"]["findings"],
                                 ["merge_review_diff_incomplete", *defects])
                with closing(store.connect(self.state / "runner.sqlite3")) as conn:
                    saved = store.load_run(conn, first["run_id"])
                audit = saved["context"]["verifier_substeps"].get("code-reviewer", {}).get("stale_finder_defects", {})
                self.assertEqual(audit.get("findings", []), defects)
                self.assertEqual(state_machine._is_retryable_diff_incomplete_merge(saved), not defects)
                if defects:
                    code, retry = self.merge_review(cand)
                    self.assertEqual(code, 1, retry)
                    self.assertEqual(retry["run_id"], first["run_id"])
                else:
                    code, retry = self.run_deep_review(cand)
                    self.assertEqual(code, 0, retry)
                    self.assertNotEqual(retry["run_id"], first["run_id"])

    def test_stale_delivery_outcome_findings_do_not_block_transient_diff_retry(self):
        cases = (
            ("finder", "SHOULD_FIX [publication]: 이번 실행의 omb-runner/merge 상태 게시 미완료", False),
            ("synth", "BLOCKER: omb-runner/merge 상태 게시와 PR 병합 완료를 검증하지 못함", False),
            ("cached", "SHOULD_FIX: The omb-runner/merge status was not published for this run.", False),
            ("finder", "SHOULD_FIX [publication]: omb-runner/merge status is never published when the API times out", True),
            ("synth", "BLOCKER: runner/bin/omb-github-merge-gate:34: omb-runner/merge status is not published.", True),
            ("synth", "BLOCKER [runner/bin/omb-github-merge-gate:34]: omb-runner/merge status is not published.", True),
            # Compound downstream outcomes (several steps, one predicate each
            # or a shared verify/confirm failure) are still pure stale status.
            ("finder", "SHOULD_FIX: omb-runner/merge status was not published and PR #38 was not merged.", False),
            ("synth", "SHOULD_FIX: Could not verify omb-runner/merge status and PR #38 merge.", False),
            ("finder", "SHOULD_FIX: omb-runner/merge 상태가 게시되지 않았고 PR #38이 병합되지 않음", False),
            ("synth", "BLOCKER: PR #38이 병합되지 않았고 omb-runner/merge 상태가 게시되지 않음", False),
            # Mixed status+cause / implementation defects must be preserved.
            ("finder", "SHOULD_FIX: omb-runner/merge status was not published because runner/bin/merge-gate.py:34 drops the status update", True),
            ("synth", "SHOULD_FIX: Could not verify omb-runner/merge status because the publication code in runner/bin/merge-gate.py times out", True),
            ("finder", "SHOULD_FIX: omb-runner/merge 상태 게시 구현이 PR #38 병합을 깨뜨림", True),
            # `never` describes the publication implementation itself, so a
            # bare "is never published" finding is a defect to preserve.
            ("synth", "SHOULD_FIX: omb-runner/merge status is never published.", True),
            # Each compound step may carry its own article.
            ("finder", "SHOULD_FIX: Could not verify the omb-runner/merge status and the PR #38 merge.", False),
            ("synth", "SHOULD_FIX: Unable to confirm omb-runner/merge status and the PR #38 merge.", False),
            # Korean comma after the connector, past-tense ending, and a
            # shared object particle are still pure downstream outcomes.
            ("finder", "SHOULD_FIX: omb-runner/merge 상태가 게시되지 않았고, PR #38이 병합되지 않음", False),
            ("synth", "SHOULD_FIX: omb-runner/merge 상태가 게시되지 않았고 PR #38이 병합되지 않았음", False),
            ("finder", "SHOULD_FIX: 최종 게이트 판정과 PR 병합을 확인하지 못함", False),
            # Trailing `yet` in English and `에서`/`에서는` run phrasing in Korean.
            ("finder", "SHOULD_FIX: The omb-runner/merge status has not been published yet.", False),
            ("finder", "SHOULD_FIX: The omb-runner/merge status has not been published yet for this run.", False),
            ("finder", "SHOULD_FIX: The omb-runner/merge status has not been published yet and PR #38 has not been merged yet.", False),
            ("synth", "SHOULD_FIX: 이 실행에서 omb-runner/merge 상태 게시를 확인하지 못함.", False),
            ("finder", "SHOULD_FIX: 이번 실행에서는 PR #38 병합과 omb-runner/merge 상태 게시를 확인하지 못했음.", False),
            ("synth", "SHOULD_FIX: 해당 검수에서 omb-runner/merge 상태 게시를 검증하지 못했다.", False),
            # Trailing `yet` or `에서` paired with a cause/location/implementation defect stays blocking.
            ("finder", "SHOULD_FIX: The omb-runner/merge status has not been published yet because runner/bin/merge-gate.py:34 failed.", True),
            ("synth", "BLOCKER: runner/bin/omb-github-merge-gate:34: 이 실행에서 omb-runner/merge 상태 게시를 확인하지 못함.", True),
            ("finder", "SHOULD_FIX: 이 실행에서 omb-runner/merge 상태 게시 구현이 예외를 삼킴.", True),
            ("synth", "SHOULD_FIX: The omb-runner/merge status has not yet been published yet.", True),
            # Korean causal/possibility phrasing of the same downstream outcome.
            ("finder", "SHOULD_FIX [merge]: `omb-runner/merge` 상태가 아직 게시되지 않아 PR 병합 완료를 확인할 수 없음", False),
            ("synth", "BLOCKER: omb-runner/merge 상태가 게시되지 않아서 PR #38 병합 여부를 확인할 수 없음.", False),
            ("finder", "SHOULD_FIX: omb-runner/merge 상태 게시가 완료되지 않아 PR 병합을 확인할 수 없음", False),
            ("synth", "SHOULD_FIX: omb-runner/merge 상태가 게시되지 않아 PR 병합이 실패함", True),
            # Polite present/past negation of the same downstream outcome.
            ("finder", "SHOULD_FIX: PR 병합이 완료되지 않았습니다", False),
            ("synth", "BLOCKER: PR 병합이 완료되지 않았습니다", False),
            ("finder", "SHOULD_FIX: 상태 게시가 완료되지 않습니다", False),
            ("synth", "BLOCKER: PR 병합이 완료되지 않았습니다 runner/bin/merge-gate.py:34 게시 코드가 실패함", True),
        )
        for index, (source, finding, defect) in enumerate(cases):
            with self.subTest(source=source, finding=finding):
                cand = self.commit("src/stale_outcome.py", f"case = {index}\n")

                def seed(ctx):
                    result = self.legacy_review(cand, verdict="fail", findings=[finding])
                    if source == "finder":
                        ctx["verifier_substeps"] = {"code-reviewer": {"finders": {"finder1": result}}}
                    elif source == "synth":
                        ctx["verification_results"] = {"code-reviewer": result}

                with self.resume_merge_checkpoint(seed), patch.object(
                    verifiers, "_capture_diff_bundle", side_effect=subprocess.TimeoutExpired(["git", "diff"], 30),
                ):
                    code, first = self.merge_review(cand)
                self.assertEqual(code, 1, first)
                self.assertEqual(first["state"], "BLOCKED")
                if source == "cached":
                    # Older runners already copied the stale finding into the cached result.
                    with closing(store.connect(self.state / "runner.sqlite3")) as conn:
                        ctx = store.load_run(conn, first["run_id"])["context"]
                        ctx.setdefault("verifier_substeps", {}).setdefault("code-reviewer", {})["stale_finder_defects"] = {
                            "findings": [finding], "unverified_items": [],
                        }
                        ctx["verification_results"]["code-reviewer"]["findings"].append(finding)
                        with store.transaction(conn):
                            conn.execute("UPDATE runs SET context_json=? WHERE run_id=?",
                                         (json.dumps(ctx), first["run_id"]))
                expected = ["merge_review_diff_incomplete", *([finding] if defect else [])]
                self.assertEqual(first["verification_results"]["code-reviewer"]["findings"], expected)
                if defect:
                    code, retry = self.merge_review(cand)
                    self.assertEqual(code, 1, retry)
                    self.assertEqual(retry["run_id"], first["run_id"])
                else:
                    code, retry = self.run_deep_review(cand)
                    self.assertEqual(code, 0, retry)
                    self.assertNotEqual(retry["run_id"], first["run_id"])

    def test_stale_finder_and_synth_unverified_omissions_survive_diff_retry_block(self):
        """Regression for lost-required-evidence: stale finders/synth keep concrete unverified omissions."""
        stale_outcome = "omb-runner/merge 상태 게시와 PR 병합 완료를 검증하지 못함"
        real_omission = "missing API caller regression evidence for src/stale_unverified.py callers"
        for source in ("finder", "synth", "synth_with_current_finders"):
            with self.subTest(source=source):
                cand = self.commit("src/stale_unverified.py", f"source = {source!r}\n")
                good_evidence = ["src/stale_unverified.py: checked callers directly"]

                def seed(ctx, cand=cand, source=source):
                    stale_result = self.legacy_review(
                        cand,
                        verdict="pass",
                        findings=[],
                        evidence=good_evidence,
                        unverified_items=[stale_outcome, real_omission],
                    )
                    if source == "finder":
                        ctx["verifier_substeps"] = {
                            "code-reviewer": {"finders": {"finder1": stale_result}},
                        }
                    elif source == "synth":
                        ctx["verification_results"] = {
                            "code-reviewer": {**stale_result, "verifier_scope": "previous-scope"},
                        }
                    else:
                        fresh = self.legacy_review(cand, verdict="pass", findings=[], evidence=good_evidence,
                                                   unverified_items=[])
                        ctx["verifier_substeps"] = {
                            "code-reviewer": {
                                "verifier_scope": verifier_scope_id(ctx),
                                "finders": {"finder1": dict(fresh), "finder2": dict(fresh)},
                            },
                        }
                        ctx["verification_results"] = {
                            "code-reviewer": {**stale_result, "verifier_scope": "previous-scope"},
                        }

                with self.resume_merge_checkpoint(seed), patch.object(
                    verifiers, "_capture_diff_bundle",
                    side_effect=subprocess.TimeoutExpired(["git", "diff"], 30),
                ):
                    code, first = self.merge_review(cand)
                self.assertEqual(code, 1, first)
                self.assertEqual(first["state"], "BLOCKED")
                entry = first["verification_results"]["code-reviewer"]
                self.assertIn("merge_review_diff_incomplete", entry["findings"])
                self.assertIn(real_omission, entry["unverified_items"])
                self.assertNotIn(stale_outcome, entry["unverified_items"])
                report = Path(entry["evidence"][-1]).read_text(encoding="utf-8")
                self.assertIn(real_omission, report)
                self.assertNotIn(stale_outcome, report)
                with closing(store.connect(self.state / "runner.sqlite3")) as conn:
                    saved = store.load_run(conn, first["run_id"])
                self.assertFalse(state_machine._is_retryable_diff_incomplete_merge(saved))
                with patch.object(
                    verifiers, "run_cli",
                    side_effect=AssertionError("preserved stale unverified omission must block retry"),
                ):
                    code_cached, cached = self.merge_review(cand)
                self.assertEqual(code_cached, 1, cached)
                self.assertEqual(cached["run_id"], first["run_id"])

    def test_resumed_scope_discards_unstamped_background_even_without_an_owner(self):
        for roles in ((), ("audit.native", "audit-native")):
            with self.subTest(roles=roles):
                cand = self.commit("src/legacy_gui.py", f"roles = {roles!r}\n")

                def seed(ctx):
                    ctx["verification_specs"].extend(
                        {"role": role, "strategy": "gui-background", "read_only": True, "resources": []}
                        for role in roles
                    )
                    ctx["verification_results"] = {
                        role: {"verdict": "pass", "checked_sha": cand} for role in roles
                    }
                    ctx["gui_background_results_path"] = "/tmp/unstamped-background.json"

                with self.resume_merge_checkpoint(seed), patch.object(
                    verifiers, "_capture_diff_bundle", side_effect=subprocess.TimeoutExpired(["git", "diff"], 30),
                ), patch.object(
                    verifiers, "run_specialized_verifier", return_value=([], "paused_approval", "test_checkpoint"),
                ):
                    _, summary = self.merge_review(cand)
                with closing(store.connect(self.state / "runner.sqlite3")) as conn:
                    ctx = store.load_run(conn, summary["run_id"])["context"]
                self.assertIsNone(ctx["gui_background_results_path"])
                self.assertFalse(ctx["gui_background_completed"])

    def test_optional_unavailable_role_keeps_scope_and_leaves_verifying(self):
        self._check_unavailable_role(stale_timeout=False)

    def test_optional_unavailable_role_ignores_unrelated_pending_result(self):
        self._check_unavailable_role(stale_timeout=True)

    def _check_unavailable_role(self, *, stale_timeout):
        candidate = self.commit("docs/readme.md", "# intro\n")
        role = "docs-auditor"

        def seed(ctx):
            ctx["verification_specs"] = [dict(role=role, strategy="standard", required=False,
                                              resources=[], read_only=True)]
            ctx["verification_results"] = {}
            if stale_timeout:
                ctx["pending_verifier_timeouts"] = {
                    role: dict(role=role, verdict="pass", checked_sha=self.base_sha)}

        original = store.commit_step
        unavailable = []

        def limited(*args, **kwargs):
            if kwargs.get("reason") == "optional_verifiers_unavailable":
                self.assertFalse(unavailable, "same unavailable role was scheduled again")
                unavailable.append(kwargs["context"]["verification_results"][role])
            return original(*args, **kwargs)

        with self.resume_merge_checkpoint(seed), patch.object(
            state_machine, "_pick_verifier_candidate", return_value=None
        ), patch.object(state_machine, "_verifier_resets", return_value=[]), patch.object(
            store, "commit_step", side_effect=limited
        ):
            _, summary = self.merge_review(candidate)
        self.assertEqual(len(unavailable), 1, summary)
        self.assertEqual(unavailable[0]["verdict"], "blocked")
        self.assertIn("verifier_scope", unavailable[0])
        self.assertNotEqual(summary["state"], "VERIFYING")

    def test_resumed_verifier_discards_only_state_owned_by_the_stale_result(self):
        for stale_role in ("gui-live", "gui-design", "gui-background"):
            with self.subTest(stale_role=stale_role):
                cand = self.commit("src/changed.py", f"stale_role = {stale_role!r}\n")

                def seed(ctx):
                    roles = ("gui-background", "gui-live", "gui-design", "code-tester")
                    ctx["verification_specs"] = [
                        {"role": role, "strategy": role if role != "code-tester" else "code-test-isolated",
                         "read_only": True, "resources": [], "required": False}
                        for role in roles
                    ]
                    results = {role: {"verdict": "pass", "checked_sha": cand} for role in roles}
                    results["code-tester"].update(review_base_sha=self.base_sha,
                                                  findings=["BLOCKER: old isolated test failed"])
                    ctx["verification_results"] = {
                        role: stamp_verifier_result(ctx, result) if role not in (stale_role, "code-tester") else result
                        for role, result in results.items()
                    }
                    ctx.update(gui_background_completed=True,
                               gui_background_scope="previous-scope" if stale_role == "gui-background"
                               else verifier_scope_id(ctx),
                               gui_passed_cases={"open": {"id": "open", "status": "passed"}},
                               gui_deferred_cases=["select"])

                with self.resume_merge_checkpoint(seed), patch.object(
                    verifiers, "run_specialized_verifier", return_value=([], "paused_approval", "test_checkpoint"),
                ):
                    _, summary = self.merge_review(cand)
                self.assertEqual(summary["state"], "PAUSED_APPROVAL")
                with closing(store.connect(self.state / "runner.sqlite3")) as conn:
                    ctx = store.load_run(conn, summary["run_id"])["context"]
                self.assertNotIn("code-tester", ctx.get("verifier_substeps", {}))
                self.assertNotIn(stale_role, ctx["verification_results"])
                self.assertNotIn("code-tester", ctx["verification_results"])
                if stale_role == "gui-background":
                    self.assertFalse(ctx["gui_background_completed"])
                    self.assertEqual(ctx["gui_passed_cases"], {})
                    self.assertEqual(ctx["gui_deferred_cases"], [])
                else:
                    self.assertTrue(ctx["gui_background_completed"])
                    self.assertEqual(list(ctx["gui_passed_cases"]), ["open"])
                    self.assertEqual(ctx["gui_deferred_cases"], ["select"])

    def test_resumed_stale_second_background_role_preserves_first_role_evidence(self):
        # Regression: discarding a stale second background result on resume
        # must not wipe the current first background role's GUI evidence.
        cand = self.commit("src/stale_second_bg.py", "x = 1\n")

        def seed(ctx):
            roles = ("gui-background", "gui-background-alt", "gui-live")
            ctx["verification_specs"] = [
                {"role": role, "strategy": "gui-live" if role == "gui-live" else "gui-background",
                 "read_only": True, "resources": [], "required": False}
                for role in roles
            ]
            current = stamp_verifier_result(ctx, {"role": "gui-background", "verdict": "pass",
                                                  "checked_sha": cand})
            stale = {"role": "gui-background-alt", "verdict": "pass", "checked_sha": cand}
            ctx["verification_results"] = {
                "gui-background": current,
                "gui-background-alt": stale,
            }
            ctx.update(gui_background_completed=True,
                       gui_background_scope=verifier_scope_id(ctx),
                       gui_background_results_path="/tmp/first-results.json",
                       gui_passed_cases={"open": {"id": "open", "status": "passed"}},
                       gui_deferred_cases=[])

        with self.resume_merge_checkpoint(seed), patch.object(
            verifiers, "run_specialized_verifier", return_value=([], "paused_approval", "test_checkpoint"),
        ):
            _, summary = self.merge_review(cand)
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            ctx = store.load_run(conn, summary["run_id"])["context"]
        self.assertIn("gui-background", ctx["verification_results"])
        self.assertNotIn("gui-background-alt", ctx["verification_results"])
        self.assertTrue(ctx["gui_background_completed"])
        self.assertEqual(list(ctx["gui_passed_cases"]), ["open"])
        self.assertEqual(ctx["gui_background_results_path"], "/tmp/first-results.json")

    def test_discard_stale_finder_evidence_uses_run_current_sha_without_merge_candidate(self):
        # NIT regression: the non-merge fallback must read the expected SHA
        # from the run (current_sha), not from a ctx field that is never set.
        from omb_runner.verifiers.code_review import _discard_stale_finder_evidence

        run_sha = "a" * 40
        old_sha = "b" * 40
        ctx = {
            # Scoped merge projection (so stored finders are stale) but no
            # candidate_sha, forcing the run current_sha fallback.
            "merge_candidate": {"base_sha": "c" * 40},
            "task_snapshot": {
                "task_id": "BRANCH-REVIEW", "title": "Branch-wide", "goal": "verify branch",
                "acceptance": ["All configured verifiers and repository invariants pass cleanly."],
            },
            "verification_results": {},
            "verifier_substeps": {"code-reviewer": {"finders": {
                "finder1": {"verdict": "pass", "checked_sha": old_sha,
                            "findings": ["BLOCKER: stale defect on src/x.py:1"],
                            "evidence": ["src/x.py: checked"], "unverified_items": []},
            }}},
            "verification_plan": {"changed_paths": ["src/x.py"]},
        }
        sub = _discard_stale_finder_evidence(ctx, "code-reviewer", current_sha=run_sha)
        audit = sub.get("stale_finder_defects") or {}
        self.assertTrue(
            any(f"checked_sha={old_sha}, expected={run_sha}" in item for item in audit.get("findings", [])),
            audit,
        )

    def test_standard_and_isolated_verifier_prompts_use_scoped_merge_task(self):
        BRANCH_REVIEW_TASK_ID = "BRANCH-REVIEW"
        BRANCH_REVIEW_AGGREGATE_ACCEPTANCE = "All configured verifiers and repository invariants pass cleanly."

        candidate = self.commit("src/changed.py", "value = 1\n")
        cfg = RunnerConfig(state_dir=self.state, db_path=self.state / "r-scoped-prompts.sqlite3")
        task = {"task_id": BRANCH_REVIEW_TASK_ID, "title": "Branch-wide verification",
                "goal": "verify branch",
                "acceptance": [BRANCH_REVIEW_AGGREGATE_ACCEPTANCE, "check the diff"],
                "write_paths": [], "verification": []}
        ctx = {"task_snapshot": task, "merge_candidate": {"candidate_sha": candidate},
               "verification_results": {}, "verification_preflight": None}
        run = {"run_id": "run-scoped-prompts", "task_id": BRANCH_REVIEW_TASK_ID,
               "repo_root": str(self.repo), "base_sha": self.base_sha, "current_sha": candidate}
        cand = {"id": "fake", "executor": "codex", "model": "m", "effort": None, "quota_group": "q"}

        # Standard verifier path (_run_verifier_once -> _build_verifier_prompt).
        prompts = []

        def fake_run_cli(request, _config):
            prompts.append(request.prompt)
            return CliResult(status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                             stderr_log_path=None, error_detail=None, retry_after_sec=None,
                             structured_output={"role": "code-reviewer", "verdict": "pass", "findings": [],
                                                "checked_sha": candidate, "evidence": [],
                                                "unverified_items": [], "next_action": None})

        with patch.object(state_machine, "run_cli", side_effect=fake_run_cli):
            state_machine._run_verifier_once(
                cfg, run, ctx,
                {"role": "code-reviewer", "strategy": "standard", "read_only": True, "resources": []},
                cand, 1, lambda: 100,
            )
        self.assertNotIn(BRANCH_REVIEW_AGGREGATE_ACCEPTANCE, prompts[0])
        self.assertIn("검수 이후 러너가 수행", prompts[0])

        # Isolated code-tester path.
        isolated_prompts = []

        def fake_tester_cli(_cfg, _run, _wt, _step, _cand, prompt, _att, _now_fn):
            isolated_prompts.append(prompt)
            return 100, 101, CliResult(
                status="ok", exit_code=0, session_id="ses-ct", structured_output={
                    "role": "code-tester", "verdict": "pass", "findings": [],
                    "checked_sha": candidate, "evidence": ["ok"], "unverified_items": [],
                    "next_action": None},
                stdout_log_path=None, stderr_log_path=None, error_detail=None, retry_after_sec=None,
            )

        iso_ctx = dict(ctx, verification_plan={"stage": "merge", "changed_paths": ["src/changed.py"]})
        with patch.object(verifiers, "_run_isolated_tester_cli", side_effect=fake_tester_cli):
            _, outcome, _ = verifiers._run_code_test_isolated(
                None, cfg, run, iso_ctx,
                {"role": "code-tester", "strategy": "code-test-isolated", "test_paths": ["runner/test/**"]},
                pick_candidate_fn=lambda _c, _s: cand,
                next_attempt_fn=lambda _conn, _rid, _step: 1, now_fn=lambda: 100,
            )
        self.assertEqual(outcome, "done")
        self.assertNotIn(BRANCH_REVIEW_AGGREGATE_ACCEPTANCE, isolated_prompts[0])
        self.assertIn("검수 이후 러너가 수행", isolated_prompts[0])

    def test_resumed_gate_rejects_stale_identity_and_review(self):
        original = state_machine.HANDLERS["GATING"]
        for stale in ("identity", "result", "skipped"):
            def resumed(conn, config, run, now_fn):
                ctx = run["context"]
                review = ctx["verification_results"]["code-reviewer"]
                if stale == "identity":
                    ctx["merge_candidate"].pop("merge_findings_version", None)
                elif stale == "result":
                    review["merge_findings_version"] = 1
                else:
                    review["synthesizer_skipped"] = True
                return original(conn, config, run, now_fn)

            with self.subTest(stale=stale), patch.dict(state_machine.HANDLERS, GATING=resumed):
                code, result = self.run_deep_review(self.commit("src/changed.py", stale), check_reuse=False)
                self.assertEqual(code, 1, result)
                self.assertIn("stale_merge_review", str(result["gate_summary"]["failures"]))

    def test_failed_review_keeps_confirmed_follow_up_in_report(self):
        candidate = self.commit("src/changed.py", "value = 1")
        item = ("FOLLOW_UP: .omb-runner.json:1 | duplicated critical-path terminology | "
                "both labels already exist on main | changed module reads neither label | "
                "align descriptions in a later edit")
        confirmation = "FOLLOW_UP: finder1.1 | reviewed the separate parser and its consumers"

        def response(step):
            if step == "finder1":
                return {"findings": [item]}
            if step == "synth":
                return {"verdict": "fail", "findings": [confirmation, "BLOCKER: broken caller"]}
            return {}

        code, result = self.run_deep_review(candidate, response)
        self.assertEqual(code, 1)
        review = result["verification_results"]["code-reviewer"]
        self.assertEqual(review["verdict"], "fail")
        self.assertIn("BLOCKER: broken caller", review["findings"])
        self.assertEqual(review["follow_ups"]["finder1.1"]["finding"], item)
        self.assertIn(item, Path(review["evidence"][-1]).read_text())

    def test_follow_up_requires_unchanged_source_and_independent_confirmation(self):
        self.commit("old.py", "def unused(): pass\n")
        (self.repo / "link.py").symlink_to("old.py")
        self.git("add", "link.py")
        base = self.commit("modified.py", "def other(): pass\n")
        self.commit("new.py", "def added(): pass\n")
        head = self.commit("modified.py", "def other(): pass\nchanged = True\n")
        evidence = (" | unused helper is duplicated | base has two legacy formatters"
                    " | new entry point imports only the parser | consolidate the old formatters")
        confirmation = "FOLLOW_UP: finder1.2 | checked the parser imports and its transitive dependencies"
        report = dict(verdict="pass", checked_sha=head,
                      evidence=[
                          "modified.py: checked callers and tests",
                          "new.py: verified added entry point and imports",
                      ],
                      unverified_items=[], findings=[])

        def review(location="old.py:1", confirmations=(confirmation,), note=evidence, **override):
            first = dict(report, findings=["NIT: spelling", "FOLLOW_UP: " + location + note])
            first.update(override)
            synth = dict(report, findings=list(confirmations))
            enforce_merge_findings(self.repo, base, head, {"finder1": first, "finder2": report}, synth)
            return synth

        out = review()
        self.assertEqual(out["verdict"], "pass", out)
        record = out["follow_ups"]["finder1.2"]
        self.assertEqual((record["base_sha"], record["candidate_sha"]), (base, head))
        self.assertIn("consolidate", record["finding"])
        self.assertEqual(review(note=evidence.replace("helper", "critical-path helper"))["verdict"], "pass")
        self.assertEqual(review(note=evidence.replace("helper", "helper BLOCKER: bug"))["verdict"], "fail")
        mixed = review(confirmations=[confirmation, "SHOULD_FIX: another problem"])
        self.assertEqual(mixed["verdict"], "fail")
        self.assertEqual(mixed["follow_ups"], out["follow_ups"])
        for loc in ("modified.py:1", "new.py:1", "missing:1", "link.py:1", "old.py:2", "../old.py:1", "old.py:0"):
            with self.subTest(loc=loc):
                self.assertEqual(review(loc)["verdict"], "fail")
        for change in (dict(confirmations=[]), dict(confirmations=[confirmation]*2), dict(note=" | incomplete"),
                       dict(confirmations=[confirmation.replace("finder1.2", "finder2.2")]),
                       dict(confirmations=["FOLLOW_UP: finder1.2 | new entry point imports only the parser"]),
                       dict(checked_sha=base), dict(unverified_items=["caller"]), dict(evidence=[]), dict(evidence=["."]),
                       dict(verdict="unverified"), dict(verdict="fail")):
            with self.subTest(change=change):
                self.assertEqual(review(**change)["verdict"], "fail")

    def test_no_silent_downgrade_or_promotion_of_failed_review(self):
        base = self.commit("src/mod.py", "x = 0\n")
        head = self.commit("src/mod.py", "x = 1\n")
        report = dict(verdict="pass", checked_sha=head, findings=[],
                      evidence=["src/mod.py: checked callers and tests"], unverified_items=[])
        for item in ("BLOCKER: auth", "SHOULD_FIX: shared parser", "NIT: x\nSHOULD_FIX: y",
                       "NIT: BLOCKER: cost", "NIT: BLOCKER cost", "NIT: nested [SHOULD_FIX] cost",
                       "unknown", "FOLLOW_UP: no proof"):
            for role in ("finder1", "finder2", "synth"):
                with self.subTest(role=role, item=item):
                    reports = {key: dict(report) for key in ("finder1", "finder2", "synth")}
                    reports[role]["findings"] = [item]
                    enforce_merge_findings(self.repo, base, head, reports, reports["synth"])
                    self.assertEqual(reports["synth"]["verdict"], "fail")
        fail = dict(report, verdict="fail")
        enforce_merge_findings(self.repo, base, head, {}, fail)
        self.assertEqual(fail["verdict"], "fail")
        self.assertEqual(
            fail["findings"],
            ["BLOCKER: finder1: missing or stale review", "BLOCKER: finder2: missing or stale review"],
        )

    def test_failed_synth_preserves_distinct_finder_blockers_deduplicated(self):
        self.commit("old.py", "def unused(): pass\n")
        base = self.commit("src/app.py", "value = 1\n")
        candidate = self.commit("src/app.py", "value = 2\n")
        unconfirmed = (
            "FOLLOW_UP: old.py:1 | unused helper is duplicated | base already has old helper"
            " | changed file never imports old helper | remove legacy helper later"
        )
        shared_sf = "SHOULD_FIX [race]: worker overwrites shared artifact"
        f2_blocker = "BLOCKER [auth]: missing scope check"

        def response(step):
            if step == "finder1":
                return {"verdict": "fail", "findings": ["BLOCKER: primary bug", shared_sf]}
            if step == "finder2":
                return {"verdict": "fail", "findings": [shared_sf, f2_blocker, unconfirmed]}
            if step == "synth":
                return {"verdict": "fail", "findings": ["BLOCKER: primary bug"]}
            return {}

        self.base_sha = base
        code, result = self.run_deep_review(candidate, response, check_reuse=False)
        self.assertEqual(code, 1, result)
        review_findings = result["verification_results"]["code-reviewer"]["findings"]
        gate_findings = result["gate_summary"]["failures"][0]["findings"]
        self.assertEqual(review_findings, gate_findings)
        self.assertEqual(review_findings.count("BLOCKER: primary bug"), 1)
        self.assertEqual(review_findings.count(shared_sf), 1)
        self.assertIn(f2_blocker, review_findings)
        self.assertTrue(any("finder2.3: missing independent confirmation:" in item for item in review_findings))

        report = dict(verdict="pass", checked_sha=candidate, evidence=["src/app.py: checked callers and tests"],
                      unverified_items=[], findings=[])
        f1 = dict(report, verdict="fail", findings=["BLOCKER: primary bug"])
        synth_same = dict(report, verdict="fail", findings=["BLOCKER: primary bug"])
        enforce_merge_findings(self.repo, base, candidate, {"finder1": f1, "finder2": report}, synth_same)
        self.assertEqual(synth_same["findings"], ["BLOCKER: primary bug"])

        f1_unverified = dict(report, verdict="fail", findings=["BLOCKER: primary bug"], unverified_items=["security"])
        synth_unverified = dict(report, verdict="fail", findings=["BLOCKER: primary bug"])
        enforce_merge_findings(self.repo, base, candidate, {"finder1": f1_unverified, "finder2": report}, synth_unverified)
        self.assertIn("BLOCKER: finder1: incomplete or unsuccessful review", synth_unverified["findings"])

    def test_truncated_diff_keeps_distinct_statistics_for_later_changes(self):
        self.commit("a.txt", "prefix\n" * 1000)
        candidate = self.commit("z.txt", "end\n")
        run = dict(repo_root=str(self.repo), base_sha=self.base_sha, current_sha=candidate,
                   context={"task_snapshot": {"write_paths": []}})
        def capture():
            return verifiers._capture_diff_bundle(
                RunnerConfig(state_dir=self.state), run, {"use_jscpd": False}, self.state,
                diff_base_sha=self.base_sha, merge=False)
        with patch.object(verifiers, "MAX_FULL_DIFF_BYTES", 256):
            first = capture()
            first_bytes = first["diff_stat_path"].read_bytes()
            (self.repo / "z.txt").write_text("more\n" * 23)
            second = capture()
            self.assertEqual(first["patch_sha256"], second["patch_sha256"])
            self.assertNotEqual(first["diff_stat_path"], second["diff_stat_path"])
            self.assertEqual(first["diff_stat_path"].read_bytes(), first_bytes)
            self.assertNotEqual(first_bytes, second["diff_stat_path"].read_bytes())

    def test_merge_diff_path_isolated_from_non_merge_diff_bundle(self):
        candidate = self.commit("src/changed.py", "value = 1\n")
        run = {
            "repo_root": str(self.repo),
            "base_sha": self.base_sha,
            "current_sha": candidate,
            "context": {"task_snapshot": {"write_paths": []}},
        }
        config = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
        merge_bundle = verifiers._capture_diff_bundle(
            config, run, {"use_jscpd": False}, self.state, diff_base_sha=self.base_sha, merge=True,
        )
        merge_patch_before = merge_bundle["diff_path"].read_bytes()
        (self.repo / "src" / "changed.py").write_text("value = 999  # dirty working tree\n", encoding="utf-8")
        (self.repo / "untracked.py").write_text("extra = True\n", encoding="utf-8")
        working_bundle = verifiers._capture_diff_bundle(
            config, run, {"use_jscpd": False}, self.state, diff_base_sha=self.base_sha, merge=False,
        )
        self.assertNotEqual(merge_bundle["diff_path"], working_bundle["diff_path"])
        self.assertRegex(working_bundle["diff_path"].name, r"^code-review-diff-[0-9a-f]{64}-[0-9a-f]{64}\.patch$")
        self.assertTrue(merge_bundle["diff_path"].name.startswith("merge-review-diff-"))
        self.assertEqual(merge_bundle["diff_path"].read_bytes(), merge_patch_before)
        self.assertNotIn(b"999", merge_bundle["diff_path"].read_bytes())
        self.assertIn("999", working_bundle["diff_path"].read_text(encoding="utf-8"))

    def test_ignore_all_submodule_is_included_in_merge_policy_and_diff(self):
        sub_origin = self.state.parent / "sub-origin"
        sub_origin.mkdir()
        def sub_git(*args):
            return subprocess.run(
                ["git", *args], cwd=sub_origin, capture_output=True, text=True, check=True,
            ).stdout.strip()
        sub_git("init", "-q", "-b", "main")
        sub_git("config", "user.name", "Runner Test")
        sub_git("config", "user.email", "runner@example.test")
        (sub_origin / "lib.py").write_text("v = 1\n", encoding="utf-8")
        sub_git("add", "lib.py")
        sub_git("commit", "-q", "-m", "v1")

        self.git("switch", "-q", "main")
        self.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_origin), "sub")
        self.git("config", "-f", ".gitmodules", "submodule.sub.ignore", "all")
        self.git("add", ".gitmodules", "sub")
        self.git("commit", "-q", "-m", "add ignored submodule")
        self.base_sha = self.git("rev-parse", "HEAD")

        self.git("switch", "-q", "-C", "candidate")
        (sub_origin / "lib.py").write_text("v = 2\n", encoding="utf-8")
        sub_git("add", "lib.py")
        sub_git("commit", "-q", "-m", "v2")
        subprocess.run(
            ["git", "-c", "protocol.file.allow=always", "pull", "-q", "--ff-only"],
            cwd=self.repo / "sub", capture_output=True, text=True, check=True,
        )
        (self.repo / "docs").mkdir(exist_ok=True)
        (self.repo / "docs" / "README.md").write_text("# Doc + submodule\n", encoding="utf-8")
        self.git("add", "-f", "sub", "docs/README.md")
        self.git("commit", "-q", "-m", "bump submodule and docs")
        candidate = self.git("rev-parse", "HEAD")

        code, preview = self.merge_review(candidate, "--preview-policy")
        self.assertEqual(code, 0, preview)
        plan = preview["verification_plan"]
        self.assertEqual(plan["changed_paths"], ["docs/README.md", "sub"])
        self.assertNotIn("documentation_only", plan["reasons"])
        self.assertIn("merge_deep_review_required", plan["reasons"])
        self.assertEqual([s["role"] for s in plan["verification_specs"]], ["code-reviewer"])

        review_code, result = self.run_deep_review(candidate, check_reuse=False)
        self.assertEqual(review_code, 0, result)
        self.assertEqual(result["state"], "DONE")
        self.assertEqual(result["verification_plan"]["changed_paths"], ["docs/README.md", "sub"])
        self.assertEqual(result["verification_results"]["code-reviewer"]["changed_files_count"], 2)

    def test_optional_jscpd_timeout_does_not_block_merge_review(self):
        candidate = self.commit("src/changed.py", "value = 1\n")
        fake_jscpd = self.state.parent / "fake-jscpd"
        fake_jscpd.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_jscpd.chmod(0o700)
        real_run = subprocess.run
        jscpd_calls = 0

        def run_with_jscpd_timeout(args, *a, **kw):
            nonlocal jscpd_calls
            if isinstance(args, list) and args and args[0] == str(fake_jscpd):
                jscpd_calls += 1
                raise subprocess.TimeoutExpired(args, 30)
            return real_run(args, *a, **kw)

        with patch.dict(os.environ, {"OMB_JSCPD_BIN": str(fake_jscpd)}), patch.object(
            subprocess, "run", side_effect=run_with_jscpd_timeout,
        ):
            code, result = self.run_deep_review(candidate, check_reuse=False)
        self.assertGreaterEqual(jscpd_calls, 1)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["state"], "DONE")
        review = result["verification_results"]["code-reviewer"]
        self.assertIn("optional jscpd skipped (TimeoutExpired)", review["evidence"])
        self.assertIn("jscpd_note=optional jscpd skipped (TimeoutExpired)", Path(review["evidence"][-1]).read_text())

    def test_truncated_merge_diff_stops_before_finders(self):
        candidate = self.commit("src/changed.py", "value = 1")
        with patch.object(verifiers, "MAX_FULL_DIFF_BYTES", 10), patch.object(
            verifiers, "run_cli", side_effect=AssertionError("no model for truncated diff"),
        ):
            code, result = self.merge_review(candidate)
        self.assertEqual(code, 1, result)
        self.assertIn("merge_review_full_diff_truncated", str(result))

    def test_merge_diff_failure_and_incomplete_output_stop_before_finders(self):
        real_run = subprocess.run
        real_popen = subprocess.Popen
        self.commit("src/first.py", "first = 1")
        for kind in ("--stat", "--name-only", "exit", "empty", "partial", "timeout"):
            candidate = self.commit("src/second.py", kind)

            def git_run(args, *a, **kw):
                if (isinstance(args, list) and "--no-ext-diff" in args
                        and "diff" in args and self.base_sha in args):
                    command = next((flag for flag in ("--stat", "--name-only") if flag in args), None)
                    if command == kind:
                        return subprocess.CompletedProcess(args, 128, b"")
                return real_run(args, *a, **kw)

            def git_popen(args, *a, **kw):
                if (isinstance(args, list) and "--binary" in args
                        and "--no-ext-diff" in args and self.base_sha in args
                        and not kind.startswith("--")):
                    if kind == "timeout":
                        return real_popen(["python3", "-c", "import time; time.sleep(5)"], *a, **kw)
                    if kind == "exit":
                        return real_popen(["python3", "-c", "import sys; sys.exit(128)"], *a, **kw)
                    if kind == "empty":
                        return real_popen(["python3", "-c", ""], *a, **kw)
                    if kind == "partial":
                        return real_popen(
                            ["python3", "-c", "import sys; sys.stdout.write('diff --git a/src/first.py b/src/first.py\\n')"],
                            *a, **kw,
                        )
                return real_popen(args, *a, **kw)

            real_stream = verifiers.common._stream_merge_diff
            stream_kw = {"timeout": 0.2} if kind == "timeout" else {}
            with self.subTest(kind=kind), patch.object(subprocess, "run", side_effect=git_run), patch.object(
                subprocess, "Popen", side_effect=git_popen,
            ), patch.object(
                verifiers.common, "_stream_merge_diff",
                side_effect=lambda cmd, env, limit, **kw: real_stream(cmd, env, limit, **{**kw, **stream_kw}),
            ), patch.object(
                verifiers, "run_cli", side_effect=AssertionError("incomplete review must not call a model"),
            ):
                code, result = self.merge_review(candidate)
                self.assertEqual(code, 1, result)
                self.assertIn("merge_review_diff_incomplete", str(result))

    def test_truncated_merge_handles_null_results(self):
        candidate = self.commit("src/changed.py", "value = 1")
        ctx = {"merge_candidate": {"base_sha": self.base_sha, "candidate_sha": candidate},
               "task_snapshot": {"write_paths": [], "goal": "review", "acceptance": ["check the diff"]},
               "verification_results": None,
               "verification_plan": {"changed_paths": ["src/changed.py"]}}
        run = {"repo_root": str(self.repo), "run_id": "test", "task_id": "review",
               "current_sha": candidate, "base_sha": self.base_sha, "context": ctx}
        config = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
        with patch.object(verifiers, "MAX_FULL_DIFF_BYTES", 10):
            verifiers._run_code_review_deep(None, config, run, ctx, {"role": "code-reviewer"},
                                            pick_candidate_fn=None, next_attempt_fn=None, now_fn=None)
        entry = ctx["verification_results"]["code-reviewer"]
        self.assertEqual(entry["verdict"], "unverified")
        self.assertEqual(entry.get("incomplete_reason"), "merge_review_full_diff_truncated")

    def test_merge_diff_handles_type_change_and_rename(self):
        (self.repo / "link").symlink_to("original")
        self.git("add", "link")
        base = self.commit("original", "hello\n")
        (self.repo / "link").unlink()
        self.git("mv", "original", "renamed")
        candidate = self.commit("link", "plain text\n")
        run = {"repo_root": str(self.repo), "base_sha": base, "current_sha": candidate}
        bundle = verifiers._capture_diff_bundle(None, run, {}, self.state, merge=True)
        self.assertEqual(bundle["changed_files"], ["link", "original", "renamed"])
        self.assertIn("deleted file mode 120000", bundle["inline_excerpt"])
        self.assertIn("+plain text", bundle["inline_excerpt"])

    def test_merge_limit_counts_utf8_bytes(self):
        candidate = self.commit("src/changed.py", "한글" * 128)
        run = {"repo_root": str(self.repo), "base_sha": self.base_sha, "current_sha": candidate}
        bundle = verifiers._capture_diff_bundle(None, run, {}, self.state, merge=True)
        with patch.object(verifiers, "MAX_FULL_DIFF_BYTES", bundle["total_chars"]):
            limited = verifiers._capture_diff_bundle(None, run, {}, self.state / "limited", merge=True)
        self.assertTrue(limited["file_truncated"])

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
                "checked_sha": candidate, "evidence": ["src/changed.py: verified callers and tests"],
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
            ("verify:code-reviewer:synth", "gpt-6.2-sol"),
        ])
        self.assertFalse(result["verification_results"]["code-reviewer"].get("synthesizer_skipped", False))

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

    def test_resumed_gate_without_deep_review_rejects_stale_merge_identity(self):
        candidate = self.commit("docs/README.md", "# Docs only")
        original = state_machine.HANDLERS["GATING"]

        def stale_gating(conn, config, run, now_fn):
            run["context"]["merge_candidate"].pop("merge_findings_version", None)
            self.assertEqual(run["context"].get("verification_specs"), [])
            return original(conn, config, run, now_fn)

        with patch.dict(state_machine.HANDLERS, GATING=stale_gating), patch.object(
            verifiers, "run_cli", side_effect=AssertionError("no model for prose-only diff"),
        ):
            code, result = self.merge_review(candidate)
        self.assertEqual(code, 1, result)
        self.assertEqual(result["state"], "BLOCKED")
        self.assertIn("stale_merge_review", str(result["gate_summary"]["failures"]))

    def test_merge_gating_companion_rules_cover_submodule_rename_and_git_failure(self):
        # 1. Renamed file's old path must trigger companion_path_rules via --no-renames.
        self.git("switch", "-q", "main")
        profile = self.profile()
        profile["companion_path_rules"] = [
            {
                "name": "legacy-doc-companion",
                "scope": "gating",
                "when_paths": ["docs/legacy.md"],
                "require_any_paths": ["docs/MIGRATION.md"],
                "enforcement": "block",
                "message": "changing legacy.md requires MIGRATION.md",
            },
            {
                "name": "submodule-companion",
                "scope": "gating",
                "when_paths": ["sub"],
                "require_any_paths": ["docs/SUBMODULE.md"],
                "enforcement": "block",
                "message": "bumping sub requires docs/SUBMODULE.md",
            },
        ]
        self.commit("docs/legacy.md", "# Legacy document\nwith enough text for rename detection\n" * 4)
        base = self.commit(".omb-runner.json", json.dumps(profile))
        self.git("switch", "-q", "-C", "candidate")
        self.git("mv", "docs/legacy.md", "docs/renamed.md")
        self.git("commit", "-q", "-m", "rename legacy doc without migration note")
        renamed_candidate = self.git("rev-parse", "HEAD")

        with patch.object(verifiers, "run_cli", side_effect=AssertionError("docs-only diff should not call model")):
            code, result = self.merge_review(renamed_candidate, base=base)
        self.assertEqual(code, 1, result)
        self.assertEqual(result["state"], "BLOCKED")
        self.assertIn("missing_required_companion_path", str(result["gate_summary"]["failures"]))
        self.assertIn("legacy-doc-companion", str(result["gate_summary"]["failures"]))

        # 2. ignore=all submodule change must also trigger companion_path_rules in GATING.
        sub_origin = self.state.parent / "sub-companion-origin"
        sub_origin.mkdir()
        def sub_git(*args):
            return subprocess.run(
                ["git", *args], cwd=sub_origin, capture_output=True, text=True, check=True,
            ).stdout.strip()
        sub_git("init", "-q", "-b", "main")
        sub_git("config", "user.name", "Runner Test")
        sub_git("config", "user.email", "runner@example.test")
        (sub_origin / "lib.py").write_text("v = 1\n", encoding="utf-8")
        sub_git("add", "lib.py")
        sub_git("commit", "-q", "-m", "v1")

        self.git("switch", "-q", "main")
        self.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_origin), "sub")
        self.git("config", "-f", ".gitmodules", "submodule.sub.ignore", "all")
        self.git("add", ".gitmodules", "sub")
        self.git("commit", "-q", "-m", "add ignored submodule")
        self.base_sha = self.git("rev-parse", "HEAD")

        self.git("switch", "-q", "-C", "candidate")
        (sub_origin / "lib.py").write_text("v = 2\n", encoding="utf-8")
        sub_git("add", "lib.py")
        sub_git("commit", "-q", "-m", "v2")
        subprocess.run(
            ["git", "-c", "protocol.file.allow=always", "pull", "-q", "--ff-only"],
            cwd=self.repo / "sub", capture_output=True, text=True, check=True,
        )
        self.git("add", "-f", "sub")
        self.git("commit", "-q", "-m", "bump ignored submodule without companion doc")
        sub_candidate = self.git("rev-parse", "HEAD")

        code_sub, result_sub = self.run_deep_review(sub_candidate, check_reuse=False)
        self.assertEqual(code_sub, 1, result_sub)
        self.assertEqual(result_sub["state"], "BLOCKED")
        self.assertIn("submodule-companion", str(result_sub["gate_summary"]["failures"]))

        # 3. Git path collection failure in GATING must block rather than silently skip companion rules.
        self.git("switch", "-q", "main")
        self.git("switch", "-q", "-C", "candidate")
        self.git("-c", "protocol.file.allow=always", "submodule", "update", "--init", "--", "sub")
        doc_candidate = self.commit("docs/plain.md", "# Plain doc\n")
        original_gating = state_machine.HANDLERS["GATING"]

        def failing_gating(conn, config, run, now_fn):
            with patch.object(
                state_machine, "collect_changed_paths",
                side_effect=subprocess.CalledProcessError(128, ["git", "diff"]),
            ):
                return original_gating(conn, config, run, now_fn)

        with patch.dict(state_machine.HANDLERS, GATING=failing_gating), patch.object(
            verifiers, "run_cli", side_effect=AssertionError("docs-only diff should not call model"),
        ):
            code_fail, result_fail = self.merge_review(doc_candidate)
        self.assertEqual(code_fail, 1, result_fail)
        self.assertEqual(result_fail["state"], "BLOCKED")
        self.assertIn("merge_path_collection_failed", str(result_fail["gate_summary"]["failures"]))

    def test_generic_evidence_without_changed_paths_is_rejected(self):
        base = self.commit("src/changed.py", "value = 1\n")
        head = self.commit("src/changed.py", "value = 2\n")
        good_ev = ["src/changed.py: verified callers and tests"]
        for bad_ev in (
            ["reviewed candidate"],
            ["checked callers and tests across the repository"],
            ["src/changed.py"],
            ["other/src/changed.py: verified callers"],
            ["src/changed.py.bak: verified callers"],
            "src/changed.py: verified callers",
            [],
        ):
            for role in ("finder1", "finder2", "synth"):
                with self.subTest(role=role, evidence=bad_ev):
                    reports = {
                        k: dict(verdict="pass", checked_sha=head, evidence=list(good_ev), unverified_items=[], findings=[])
                        for k in ("finder1", "finder2", "synth")
                    }
                    reports[role]["evidence"] = bad_ev
                    enforce_merge_findings(self.repo, base, head, reports, reports["synth"])
                    self.assertEqual(reports["synth"]["verdict"], "fail")

    def test_synth_pass_override_preserves_original_severity_and_deduplicates(self):
        base = self.commit("src/changed.py", "value = 1\n")
        head = self.commit("src/changed.py", "value = 2\n")
        good_ev = ["src/changed.py: verified callers and tests"]
        shared_sf = "SHOULD_FIX [race]: worker overwrites shared artifact"
        f1 = dict(verdict="fail", checked_sha=head, evidence=good_ev, unverified_items=[], findings=[shared_sf])
        f2 = dict(verdict="fail", checked_sha=head, evidence=good_ev, unverified_items=[], findings=[shared_sf])
        synth = dict(verdict="pass", checked_sha=head, evidence=good_ev, unverified_items=[], findings=[])
        enforce_merge_findings(self.repo, base, head, {"finder1": f1, "finder2": f2}, synth)
        self.assertEqual(synth["verdict"], "fail")
        self.assertEqual(synth["findings"], [shared_sf])

    def test_optional_jscpd_malformed_json_structure_does_not_block_merge_review(self):
        for idx, payload in enumerate((
            "[]",
            '{"statistics": []}',
            '{"statistics": {"total": "bad"}}',
            '{"statistics": {"total": {}}, "duplicates": {"a": 1}}',
        )):
            with self.subTest(payload=payload):
                candidate = self.commit("src/changed.py", f"value = {idx}\n")
                fake_jscpd = self.state.parent / f"fake-jscpd-shape-{idx}"
                fake_jscpd.write_text(
                    "#!/usr/bin/env python3\n"
                    "import pathlib, sys\n"
                    "out = pathlib.Path(sys.argv[sys.argv.index('--output') + 1])\n"
                    f"(out / 'jscpd-report.json').write_text({payload!r}, encoding='utf-8')\n",
                    encoding="utf-8",
                )
                fake_jscpd.chmod(0o700)
                with patch.dict(os.environ, {"OMB_JSCPD_BIN": str(fake_jscpd)}):
                    code, result = self.run_deep_review(candidate, check_reuse=False)
                self.assertEqual(code, 0, result)
                self.assertEqual(result["state"], "DONE")
                review = result["verification_results"]["code-reviewer"]
                self.assertIn("optional jscpd skipped (invalid_report_json)", review["evidence"])

    def test_streaming_merge_diff_stops_reading_past_byte_limit(self):
        candidate = self.commit("src/large.py", "x = '" + ("a" * 80000) + "'\n")
        bytes_read = 0
        real_read = os.read
        real_stream = verifiers.common._stream_merge_diff

        def counting_stream(cmd, env, limit, **kw):
            def counting_read(fd, n):
                nonlocal bytes_read
                chunk = real_read(fd, n)
                bytes_read += len(chunk)
                return chunk

            with patch.object(os, "read", side_effect=counting_read):
                return real_stream(cmd, env, limit, **kw)

        run = {"repo_root": str(self.repo), "base_sha": self.base_sha, "current_sha": candidate}
        with patch.object(verifiers, "MAX_FULL_DIFF_BYTES", 512), patch.object(
            verifiers.common, "_stream_merge_diff", side_effect=counting_stream,
        ):
            bundle = verifiers._capture_diff_bundle(None, run, {}, self.state, merge=True)
        self.assertTrue(bundle["file_truncated"])
        self.assertEqual(bytes_read, 513)

    def test_follow_up_accepts_utf8_and_space_git_paths(self):
        self.commit("docs/my notes.md", "legacy spacing note\n")
        self.commit("문서/설계 메모.md", "기존 한글 메모\n")
        base = self.commit("src/app.py", "value = 1\n")
        head = self.commit("src/app.py", "value = 2\n")
        good_ev = ["src/app.py: verified callers and tests"]
        for loc in ("docs/my notes.md:1", "문서/설계 메모.md:1"):
            with self.subTest(loc=loc):
                finding = (
                    f"FOLLOW_UP: {loc} | duplicated legacy phrasing | base has the old wording"
                    " | changed file src/app.py never reads this note | tidy wording later"
                )
                f1 = dict(verdict="pass", checked_sha=head, evidence=good_ev, unverified_items=[], findings=[finding])
                f2 = dict(verdict="pass", checked_sha=head, evidence=good_ev, unverified_items=[], findings=[])
                synth = dict(
                    verdict="pass", checked_sha=head, evidence=good_ev, unverified_items=[],
                    findings=["FOLLOW_UP: finder1.1 | checked src/app.py imports and verified zero references"],
                )
                enforce_merge_findings(self.repo, base, head, {"finder1": f1, "finder2": f2}, synth)
                self.assertEqual(synth["verdict"], "pass", synth)
                self.assertEqual(synth["follow_ups"]["finder1.1"]["finding"], finding)

    def test_multi_file_merge_requires_grounded_evidence_for_every_changed_file(self):
        self.commit("src/first.py", "a = 1\n")
        base = self.commit("src/second.py", "b = 1\n")
        self.base_sha = base

        partial_only = ["src/first.py: verified callers and unit tests"]
        unexplained_second = ["src/first.py: verified callers and unit tests", "src/second.py"]
        for idx, bad_ev in enumerate((partial_only, unexplained_second), 2):
            self.commit("src/first.py", f"a = {idx}\n")
            head = self.commit("src/second.py", f"b = {idx}\n")
            with self.subTest(evidence=bad_ev):
                code, result = self.run_deep_review(
                    head, lambda _step, ev=bad_ev: {"evidence": list(ev)}, check_reuse=False,
                )
                self.assertEqual(code, 1, result)
                self.assertEqual(result["state"], "BLOCKED")

        self.commit("src/first.py", "a = 4\n")
        head_ok = self.commit("src/second.py", "b = 4\n")
        split_good = [
            "src/first.py: verified callers and unit tests",
            "src/second.py: checked edge cases and schema",
        ]
        code, result = self.run_deep_review(head_ok, lambda _step: {"evidence": list(split_good)}, check_reuse=False)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["state"], "DONE")

    def test_incomplete_finder_or_synth_preserves_completed_finder_findings_deduplicated(self):
        candidate = self.commit("src/changed.py", "value = 1\n")
        catalog = self.state.parent / "catalog-incomplete.json"
        catalog.write_text(json.dumps({"profiles": [{
            "id": "codex-sol",
            "executor": "codex",
            "model": "test-premium-model",
            "effort": "high",
            "environment": "local",
            "quota_group": "test-premium",
            "availability": "available",
        }]}), encoding="utf-8")
        ev = ["src/changed.py: verified callers and tests"]

        def run_case(mode):
            self.test_marker.unlink(missing_ok=True)
            cand = self.commit("src/changed.py", f"value = {mode!r}\n")

            def fake_cli(request, config):
                step = request.step_name.rsplit(":", 1)[-1]
                if step == "finder1":
                    return CliResult(
                        status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                        stderr_log_path=None, error_detail=None, retry_after_sec=None,
                        structured_output={
                            "role": "code-reviewer", "verdict": "fail", "checked_sha": cand,
                            "findings": [
                                "BLOCKER: auth bypass",
                                "SHOULD_FIX [race]: shared artifact",
                                "NIT: minor wording",
                            ],
                            "evidence": ev, "unverified_items": ["auth caller check"], "next_action": None,
                        },
                    )
                if step == "finder2":
                    if mode == "finder2_error":
                        return CliResult(
                            status="error", exit_code=1, session_id=None, stdout_log_path=None,
                            stderr_log_path=None, error_detail="cli crash", retry_after_sec=None,
                            structured_output=None,
                        )
                    return CliResult(
                        status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                        stderr_log_path=None, error_detail=None, retry_after_sec=None,
                        structured_output={
                            "role": "code-reviewer", "verdict": "fail", "checked_sha": cand,
                            "findings": ["SHOULD_FIX [race]: shared artifact", "BLOCKER: second bug"],
                            "evidence": ev, "unverified_items": [], "next_action": None,
                        },
                    )
                return CliResult(
                    status="timeout", exit_code=124, session_id=None, stdout_log_path=None,
                    stderr_log_path=None, error_detail="timed out", retry_after_sec=None,
                    structured_output=None,
                )

            with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(self.state / "readiness.json")}), patch.object(
                verifiers, "run_cli", side_effect=fake_cli,
            ):
                return self.merge_review(cand, "--catalog", str(catalog))

        code_s, res_s = run_case("synth_timeout")
        self.assertEqual(code_s, 1, res_s)
        vr_s = res_s["verification_results"]["code-reviewer"]
        self.assertEqual(vr_s["verdict"], "unverified")
        self.assertEqual(
            vr_s["findings"],
            [
                "review_status=incomplete: synthesizer failed (timed out)",
                "BLOCKER: auth bypass",
                "SHOULD_FIX [race]: shared artifact",
                "BLOCKER: second bug",
            ],
        )
        self.assertEqual(res_s["gate_summary"]["failures"][0]["findings"], vr_s["findings"])
        self.assertEqual(vr_s["unverified_items"], ["code-reviewer:synth", "auth caller check"])
        rep_s = Path(vr_s["evidence"][-1]).read_text(encoding="utf-8")
        self.assertIn("BLOCKER: auth bypass", rep_s)
        self.assertIn("SHOULD_FIX [race]: shared artifact", rep_s)
        self.assertIn("BLOCKER: second bug", rep_s)
        self.assertNotIn("NIT: minor wording", rep_s)

        code_f, res_f = run_case("finder2_error")
        self.assertEqual(code_f, 1, res_f)
        vr_f = res_f["verification_results"]["code-reviewer"]
        self.assertEqual(vr_f["verdict"], "unverified")
        self.assertEqual(
            vr_f["findings"],
            [
                "review_status=incomplete: finder2 failed (cli crash)",
                "BLOCKER: auth bypass",
                "SHOULD_FIX [race]: shared artifact",
            ],
        )
        self.assertEqual(res_f["gate_summary"]["failures"][0]["findings"], vr_f["findings"])
        self.assertEqual(vr_f["unverified_items"], ["code-reviewer:finder2", "auth caller check"])
        rep_f = Path(vr_f["evidence"][-1]).read_text(encoding="utf-8")
        self.assertIn("BLOCKER: auth bypass", rep_f)
        self.assertIn("SHOULD_FIX [race]: shared artifact", rep_f)

    def test_finder_unverified_items_propagate_to_final_result_and_gating(self):
        candidate = self.commit("src/changed.py", "value = 1\n")

        def response(step):
            if step == "finder1":
                return {"unverified_items": ["db migration lock check"]}
            if step == "finder2":
                return {"unverified_items": ["db migration lock check", "rollback path"]}
            return {"verdict": "pass", "unverified_items": []}

        code, result = self.run_deep_review(candidate, response, check_reuse=False)
        self.assertEqual(code, 1, result)
        self.assertEqual(result["state"], "BLOCKED")
        review = result["verification_results"]["code-reviewer"]
        expected = ["db migration lock check", "rollback path"]
        self.assertEqual(review["unverified_items"], expected)
        self.assertEqual(result["gate_summary"]["failures"][0]["unverified_items"], expected)
        rep = Path(review["evidence"][-1]).read_text(encoding="utf-8")
        self.assertIn("db migration lock check", rep)
        self.assertIn("rollback path", rep)

    def test_optional_jscpd_non_utf8_output_and_report_do_not_block_merge_review(self):
        # 1. Non-UTF-8 stdout/stderr from optional jscpd must not fail decoding or block merge review.
        c1 = self.commit("src/changed.py", "value = 'bad-stdio'\n")
        fake_stdio = self.state.parent / "fake-jscpd-bad-stdio"
        fake_stdio.write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "sys.stdout.buffer.write(b'\\xff\\xfe\\x80')\n"
            "sys.stderr.buffer.write(b'\\x81\\xff')\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        fake_stdio.chmod(0o700)
        with patch.dict(os.environ, {"OMB_JSCPD_BIN": str(fake_stdio)}):
            code1, res1 = self.run_deep_review(c1, check_reuse=False)
        self.assertEqual(code1, 0, res1)
        self.assertIn("optional jscpd skipped (exit_code=1)", res1["verification_results"]["code-reviewer"]["evidence"])

        # 2. Non-UTF-8 report bytes must degrade to invalid_report_json without blocking.
        c2 = self.commit("src/changed.py", "value = 'bad-report'\n")
        fake_rep = self.state.parent / "fake-jscpd-bad-report"
        fake_rep.write_text(
            "#!/usr/bin/env python3\n"
            "import pathlib, sys\n"
            "out = pathlib.Path(sys.argv[sys.argv.index('--output') + 1])\n"
            "(out / 'jscpd-report.json').write_bytes(b'\\xff\\xfe\\x80')\n",
            encoding="utf-8",
        )
        fake_rep.chmod(0o700)
        with patch.dict(os.environ, {"OMB_JSCPD_BIN": str(fake_rep)}):
            code2, res2 = self.run_deep_review(c2, check_reuse=False)
        self.assertEqual(code2, 0, res2)
        self.assertIn(
            "optional jscpd skipped (invalid_report_json)",
            res2["verification_results"]["code-reviewer"]["evidence"],
        )

        # 3. Direct UnicodeDecodeError raised while running optional jscpd must also stay advisory.
        c3 = self.commit("src/changed.py", "value = 'unicode-err'\n")
        real_run = subprocess.run

        def run_with_unicode_error(args, *a, **kw):
            if isinstance(args, list) and args and args[0] == str(fake_stdio):
                raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
            return real_run(args, *a, **kw)

        with patch.dict(os.environ, {"OMB_JSCPD_BIN": str(fake_stdio)}), patch.object(
            subprocess, "run", side_effect=run_with_unicode_error,
        ):
            code3, res3 = self.run_deep_review(c3, check_reuse=False)
        self.assertEqual(code3, 0, res3)
        self.assertIn(
            "optional jscpd skipped (UnicodeDecodeError)",
            res3["verification_results"]["code-reviewer"]["evidence"],
        )

    def test_nested_tagged_severity_inside_nit_is_blocked_and_preserved(self):
        base = self.commit("src/mod.py", "x = 0\n")
        head = self.commit("src/mod.py", "x = 1\n")
        report = dict(verdict="pass", checked_sha=head, findings=[],
                      evidence=["src/mod.py: checked callers and tests"], unverified_items=[])
        for blocked in (
            "NIT: wording SHOULD_FIX [contract]: missing guard",
            "NIT: wording BLOCKER [auth]: bypass",
            "NIT: wording SHOULD_FIX (contract): missing guard",
            "NIT: wording SHOULD_FIX - missing guard",
        ):
            for role in ("finder1", "finder2", "synth"):
                with self.subTest(role=role, item=blocked):
                    reports = {k: dict(report) for k in ("finder1", "finder2", "synth")}
                    reports[role]["findings"] = [blocked]
                    enforce_merge_findings(self.repo, base, head, reports, reports["synth"])
                    self.assertEqual(reports["synth"]["verdict"], "fail")
                    self.assertTrue(
                        any(blocked in entry for entry in reports["synth"]["findings"]),
                        reports["synth"]["findings"],
                    )
        allowed = dict(report, findings=["NIT: align critical-path wording in comments"])
        synth = dict(report)
        enforce_merge_findings(self.repo, base, head, {"finder1": allowed, "finder2": dict(report)}, synth)
        self.assertEqual(synth["verdict"], "pass", synth)

    def test_unicode_suffix_path_does_not_satisfy_changed_file_evidence(self):
        base = self.commit("src/guide.md", "v1\n")
        head = self.commit("src/guide.md", "v2\n")
        good_ev = ["src/guide.md:1 — checked callers and docs"]
        for bad_ev in (
            ["src/guide.md개정: checked callers and docs"],
            ["신규src/guide.md: checked callers and docs"],
        ):
            with self.subTest(evidence=bad_ev):
                f1 = dict(verdict="pass", checked_sha=head, evidence=bad_ev, unverified_items=[], findings=[])
                f2 = dict(verdict="pass", checked_sha=head, evidence=good_ev, unverified_items=[], findings=[])
                synth = dict(verdict="pass", checked_sha=head, evidence=good_ev, unverified_items=[], findings=[])
                enforce_merge_findings(self.repo, base, head, {"finder1": f1, "finder2": f2}, synth)
                self.assertEqual(synth["verdict"], "fail", synth)
                self.assertIn("finder1: missing grounded evidence for src/guide.md", synth.get("unverified_items", []))
        for ok_ev in (
            ["`src/guide.md`에서 호출자와 문서를 대조했습니다"],
            ["src/guide.md:1 — 호출자와 문서를 대조했습니다"],
        ):
            with self.subTest(ok_evidence=ok_ev):
                reports = {
                    k: dict(verdict="pass", checked_sha=head, evidence=ok_ev, unverified_items=[], findings=[])
                    for k in ("finder1", "finder2", "synth")
                }
                enforce_merge_findings(self.repo, base, head, reports, reports["synth"])
                self.assertEqual(reports["synth"]["verdict"], "pass", reports["synth"])

    def test_missing_file_evidence_reports_exact_missing_paths_in_unverified_items(self):
        self.commit("src/first.py", "a = 1\n")
        base = self.commit("src/second.py", "b = 1\n")
        self.base_sha = base
        self.commit("src/first.py", "a = 2\n")
        head = self.commit("src/second.py", "b = 2\n")
        partial_ev = ["src/first.py: verified callers and unit tests"]
        code, result = self.run_deep_review(head, lambda _step: {"evidence": list(partial_ev)}, check_reuse=False)
        self.assertEqual(code, 1, result)
        self.assertEqual(result["state"], "BLOCKED")
        review = result["verification_results"]["code-reviewer"]
        gate_failure = result["gate_summary"]["failures"][0]
        for role in ("finder1", "finder2", "synth"):
            expected = f"{role}: missing grounded evidence for src/second.py"
            self.assertIn(expected, review["unverified_items"])
            self.assertIn(expected, gate_failure["unverified_items"])
            self.assertIn(f"BLOCKER: {expected}", review["findings"])

    def test_synth_auth_exhaustion_preserves_finder_findings_in_serial_and_parallel_paths(self):
        catalog = self.state.parent / "catalog-exhaust.json"
        catalog.write_text(json.dumps({"profiles": [{
            "id": "codex-sol",
            "executor": "codex",
            "model": "test-premium-model",
            "effort": "high",
            "environment": "local",
            "quota_group": "test-premium",
            "availability": "available",
        }]}), encoding="utf-8")

        for mode in ("serial", "parallel"):
            with self.subTest(mode=mode):
                cand = self.commit("src/changed.py", f"mode = {mode!r}\n")
                ev = ["src/changed.py: verified callers and tests"]

                def fake_cli(request, config, _cand=cand):
                    step = request.step_name.rsplit(":", 1)[-1]
                    if step == "finder1":
                        return CliResult(
                            status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                            stderr_log_path=None, error_detail=None, retry_after_sec=None,
                            structured_output={
                                "role": "code-reviewer", "verdict": "fail", "checked_sha": _cand,
                                "findings": ["BLOCKER: auth bypass", "SHOULD_FIX [race]: shared artifact", "NIT: typo"],
                                "evidence": ev, "unverified_items": ["caller audit"], "next_action": None,
                            },
                        )
                    if step == "finder2":
                        return CliResult(
                            status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                            stderr_log_path=None, error_detail=None, retry_after_sec=None,
                            structured_output={
                                "role": "code-reviewer", "verdict": "fail", "checked_sha": _cand,
                                "findings": ["SHOULD_FIX [race]: shared artifact", "BLOCKER: second bug"],
                                "evidence": ev, "unverified_items": [], "next_action": None,
                            },
                        )
                    return CliResult(
                        status="auth_error", exit_code=1, session_id=None, stdout_log_path=None,
                        stderr_log_path=None, error_detail="unauthorized", retry_after_sec=None,
                        structured_output=None,
                    )

                tester_ran: list[bool] = []

                def fake_spec_verifier(conn, config, run, ctx, spec, **kw):
                    if spec["role"] == "code-tester":
                        tester_ran.append(True)
                        results = dict(ctx.get("verification_results") or {})
                        results["code-tester"] = {
                            "role": "code-tester", "verdict": "pass", "findings": [],
                            "checked_sha": run["current_sha"], "evidence": ["ok"],
                            "unverified_items": [], "next_action": None,
                        }
                        ctx["verification_results"] = results
                        return [], "done", None
                    return verifiers._run_code_review_deep(conn, config, run, ctx, spec, **kw)

                original_verifying = state_machine.HANDLERS["VERIFYING"]

                def inject_parallel(conn, config, run, now_fn):
                    specs = list(run["context"].get("verification_specs") or [])
                    if not any(s["role"] == "code-tester" for s in specs):
                        specs.append({
                            "role": "code-tester", "strategy": "code-test-isolated",
                            "read_only": True, "resources": [], "profile": None, "required": True,
                        })
                        run["context"]["verification_specs"] = specs
                    return original_verifying(conn, config, run, now_fn)

                patches = [
                    patch.dict(os.environ, {
                        "OMB_DEFAULT_READINESS": str(self.state / f"readiness-{mode}.json"),
                        "OMB_MAX_PARALLEL_VERIFIERS": "2" if mode == "parallel" else "1",
                    }),
                    patch.object(verifiers, "run_cli", side_effect=fake_cli),
                ]
                if mode == "parallel":
                    patches.append(patch.dict(state_machine.HANDLERS, VERIFYING=inject_parallel))
                    patches.append(patch.object(verifiers, "run_specialized_verifier", side_effect=fake_spec_verifier))
                with patches[0], patches[1], (patches[2] if mode == "parallel" else patch.dict(os.environ, {})), (
                    patches[3] if mode == "parallel" else patch.dict(os.environ, {})
                ):
                    code, res = self.merge_review(cand, "--catalog", str(catalog))
                self.assertEqual(code, 1, res)
                self.assertEqual(res["state"], "BLOCKED")
                if mode == "parallel":
                    self.assertEqual(tester_ran, [True])
                    self.assertEqual(res["verification_results"]["code-tester"]["verdict"], "pass")
                else:
                    self.assertEqual(tester_ran, [])
                vr = res["verification_results"]["code-reviewer"]
                self.assertEqual(vr["verdict"], "unverified")
                self.assertEqual(
                    vr["findings"],
                    [
                        "review_status=incomplete: synthesizer exhausted candidates",
                        "BLOCKER: auth bypass",
                        "SHOULD_FIX [race]: shared artifact",
                        "BLOCKER: second bug",
                    ],
                )
                self.assertEqual(vr["unverified_items"], ["code-reviewer:synth", "caller audit"])
                rep = Path(vr["evidence"][-1]).read_text(encoding="utf-8")
                self.assertIn("BLOCKER: auth bypass", rep)
                self.assertIn("SHOULD_FIX [race]: shared artifact", rep)
                self.assertIn("BLOCKER: second bug", rep)
                self.assertNotIn("NIT: typo", rep)

    def test_resume_rejects_stale_done_merge_run(self):
        for stale in ("identity", "result", "skipped"):
            with self.subTest(stale=stale):
                cand = self.commit("src/changed.py", f"stale-done-{stale}\n")
                code, done = self.run_deep_review(cand, check_reuse=False)
                self.assertEqual(code, 0, done)
                self.assertEqual(done["state"], "DONE")
                run_id = done["run_id"]
                config = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
                with closing(store.connect(config.db_path)) as conn:
                    row = store.load_run(conn, run_id)
                    ctx = dict(row["context"])
                    if stale == "identity":
                        ctx["merge_candidate"].pop("merge_findings_version", None)
                    elif stale == "result":
                        ctx["verification_results"]["code-reviewer"]["merge_findings_version"] = 1
                    else:
                        ctx["verification_results"]["code-reviewer"]["synthesizer_skipped"] = True
                    with store.transaction(conn):
                        conn.execute(
                            "UPDATE runs SET context_json=? WHERE run_id=?",
                            (json.dumps(ctx, ensure_ascii=False), run_id),
                        )
                    with self.assertRaisesRegex(state_machine.RunnerError, "stale_merge_review"):
                        state_machine.resume_run(conn, config, run_id)
                    with self.assertRaisesRegex(state_machine.RunnerError, "stale_merge_review"):
                        state_machine.drive(conn, config, run_id)
                out = io.StringIO()
                with redirect_stdout(out):
                    resume_code = cli.main(["--state-dir", str(self.state), "resume", "--run-id", run_id])
                self.assertEqual(resume_code, 2, out.getvalue())
                self.assertIn("stale_merge_review", out.getvalue())

    def test_evidence_requires_exact_path_token_not_partial_prefix_or_suffix(self):
        cand = self.commit("src/app.py", "def run():\n    return 1\n")
        for bad_citation in (
            "Reviewed src/app.py+fixture and confirmed callers match",
            "Reviewed `src/app.py+fixture` and confirmed callers match",
            "Reviewed src/app.py~bak and confirmed callers match",
            "Reviewed src/app.py@v2 and confirmed callers match",
            "Reviewed src/app.py.bak and confirmed callers match",
            "Reviewed src/app.py:12+extra and confirmed callers match",
            "Reviewed prefix+src/app.py and confirmed callers match",
            "Reviewed src/app.py개정 and confirmed callers match",
        ):
            with self.subTest(bad_citation=bad_citation):
                f1 = {"verdict": "pass", "checked_sha": cand, "findings": [], "evidence": [bad_citation], "unverified_items": []}
                f2 = {"verdict": "pass", "checked_sha": cand, "findings": [], "evidence": [bad_citation], "unverified_items": []}
                synth = {"verdict": "pass", "checked_sha": cand, "findings": [], "evidence": [bad_citation], "unverified_items": []}
                enforce_merge_findings(
                    str(self.repo), self.base_sha, cand, {"finder1": f1, "finder2": f2}, synth, changed_files=["src/app.py"],
                )
                self.assertEqual(synth["verdict"], "fail")
                self.assertIn("finder1: missing grounded evidence for src/app.py", synth["unverified_items"])
                self.assertIn("finder2: missing grounded evidence for src/app.py", synth["unverified_items"])
                self.assertIn("synth: missing grounded evidence for src/app.py", synth["unverified_items"])

        for good_citation in (
            "Reviewed `src/app.py`를 직접 검토하고 호출부를 확인함",
            "Reviewed (src/app.py:1-2), confirmed all callers match",
            "Reviewed src/app.py. Verified full diff and tests",
        ):
            with self.subTest(good_citation=good_citation):
                f1 = {"verdict": "pass", "checked_sha": cand, "findings": [], "evidence": [good_citation], "unverified_items": []}
                f2 = {"verdict": "pass", "checked_sha": cand, "findings": [], "evidence": [good_citation], "unverified_items": []}
                synth = {"verdict": "pass", "checked_sha": cand, "findings": [], "evidence": [good_citation], "unverified_items": []}
                enforce_merge_findings(
                    str(self.repo), self.base_sha, cand, {"finder1": f1, "finder2": f2}, synth, changed_files=["src/app.py"],
                )
                self.assertEqual(synth["verdict"], "pass")
                self.assertEqual(synth.get("unverified_items", []), [])

        # Citing only a space-containing path must not falsely satisfy a shorter prefix path.
        f1 = {"verdict": "pass", "checked_sha": cand, "findings": [], "evidence": ["Reviewed `src/a b` and verified callers"], "unverified_items": []}
        f2 = {"verdict": "pass", "checked_sha": cand, "findings": [], "evidence": ["Reviewed `src/a b` and verified callers"], "unverified_items": []}
        synth = {"verdict": "pass", "checked_sha": cand, "findings": [], "evidence": ["Reviewed `src/a b` and verified callers"], "unverified_items": []}
        enforce_merge_findings(
            str(self.repo), self.base_sha, cand, {"finder1": f1, "finder2": f2}, synth, changed_files=["src/a", "src/a b"],
        )
        self.assertEqual(synth["verdict"], "fail")
        self.assertIn("synth: missing grounded evidence for src/a", synth["unverified_items"])
        self.assertNotIn("synth: missing grounded evidence for src/a b", synth["unverified_items"])

    def test_large_file_count_merge_review_bounds_inline_prompts_and_writes_files(self):
        # Create a <2 MiB diff touching 1,200 files with long paths whose raw inline list + diffstat exceed 128 KiB.
        base_dir = self.repo / "pkg_long_module_hierarchy_for_prompt_bounds"
        base_dir.mkdir(parents=True, exist_ok=True)
        rel_paths = []
        for idx in range(1200):
            rel = f"pkg_long_module_hierarchy_for_prompt_bounds/sub_{idx // 100:02d}/file_item_{idx:04d}_module.py"
            fp = self.repo / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(f"V = {idx}\n", encoding="utf-8")
            rel_paths.append(rel)
        self.git("add", ".")
        self.git("commit", "-q", "-m", "many small files")
        cand = self.git("rev-parse", "HEAD")

        catalog = self.state.parent / "catalog-large.json"
        catalog.write_text(json.dumps({"profiles": [{
            "id": "codex-sol", "executor": "codex", "model": "test-premium-model",
            "effort": "high", "environment": "local", "quota_group": "test-premium", "availability": "available",
        }]}), encoding="utf-8")

        captured_prompts: dict[str, str] = {}
        large_evidence = [f"`{p}` verified completely in diff" for p in rel_paths]

        def fake_cli(request, config):
            step = request.step_name.rsplit(":", 1)[-1]
            captured_prompts[step] = request.prompt
            return CliResult(
                status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                stderr_log_path=None, error_detail=None, retry_after_sec=None,
                structured_output={
                    "role": "code-reviewer", "verdict": "pass", "checked_sha": cand,
                    "findings": [], "evidence": large_evidence, "unverified_items": [], "next_action": None,
                },
            )

        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(self.state / "readiness-large.json")}), \
             patch.object(verifiers, "run_cli", side_effect=fake_cli):
            code, res = self.merge_review(cand, "--catalog", str(catalog))
        self.assertEqual(code, 0, res)
        self.assertEqual(res["state"], "DONE")
        self.assertEqual(set(captured_prompts.keys()), {"finder1", "finder2", "synth"})
        for step, prompt in captured_prompts.items():
            # Stay safely under Linux MAX_ARG_STRLEN (128 KiB) and macOS ARG_MAX.
            self.assertLess(len(prompt.encode("utf-8")), 100 * 1024, f"{step} prompt too large")
            self.assertIn("전체 변경 파일 목록 파일:", prompt)
            self.assertIn("전체 diff 요약 파일:", prompt)
            self.assertIn("DIFF STAT TRUNCATED", prompt)
        self.assertIn("FINDER OUTPUT TRUNCATED", captured_prompts["synth"])
        logs_dir = self.state / "runs" / res["run_id"] / "logs"
        cf_files = list(logs_dir.glob("merge-review-changed-files-*.json"))
        stat_files = list(logs_dir.glob("merge-review-diff-stat-*.txt"))
        f1_files = list(logs_dir.glob("merge-review-finder1-*.json"))
        self.assertEqual(len(cf_files), 1)
        self.assertEqual(len(stat_files), 1)
        self.assertEqual(len(f1_files), 1)
        self.assertEqual(len(json.loads(cf_files[0].read_text(encoding="utf-8"))), 1200)
        self.assertIn("1200 files changed", stat_files[0].read_text(encoding="utf-8"))

    def test_retry_after_transient_merge_diff_incomplete_preserves_audit_and_allows_new_run(self):
        cand = self.commit("src/changed.py", "retry_diff = True\n")
        catalog = self.state.parent / "catalog-retry-diff.json"
        catalog.write_text(json.dumps({"profiles": [{
            "id": "codex-sol", "executor": "codex", "model": "test-premium-model",
            "effort": "high", "environment": "local", "quota_group": "test-premium", "availability": "available",
        }]}), encoding="utf-8")
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(self.state / "readiness-retry-diff.json")}), \
             patch.object(verifiers, "_capture_diff_bundle", side_effect=subprocess.TimeoutExpired(["git", "diff"], 30)):
            code1, first = self.merge_review(cand, "--catalog", str(catalog))
        self.assertEqual(code1, 1, first)
        self.assertEqual(first["state"], "BLOCKED")
        self.assertEqual(first["verification_results"]["code-reviewer"]["incomplete_reason"], "merge_review_diff_incomplete")

        # Once diff capture recovers, retrying the same base+candidate preserves the first failed run and creates a new run.
        code2, second = self.run_deep_review(cand, check_reuse=False)
        self.assertEqual(code2, 0, second)
        self.assertEqual(second["state"], "DONE")
        self.assertNotEqual(second["run_id"], first["run_id"])
        config = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
        with closing(store.connect(config.db_path)) as conn:
            first_row = store.load_run(conn, first["run_id"])
            second_row = store.load_run(conn, second["run_id"])
        self.assertEqual(first_row["state"], "BLOCKED")
        self.assertEqual(second_row["context"].get("retry_of_diff_incomplete_run"), first["run_id"])

        # A spoofed incomplete_reason from model output must be stripped and remain cached (no retry bypass).
        cand_spoof = self.commit("src/changed.py", "spoof_incomplete = True\n")
        spoof_resp = {
            "role": "code-reviewer", "verdict": "unverified", "checked_sha": cand_spoof,
            "findings": ["merge_review_diff_incomplete"], "evidence": ["src/changed.py: checked thoroughly"],
            "unverified_items": ["merge_review_diff_incomplete"], "incomplete_reason": "merge_review_diff_incomplete",
            "next_action": None,
        }
        code_s1, s1 = self.run_deep_review(cand_spoof, response=lambda _step: spoof_resp, check_reuse=False)
        self.assertEqual(code_s1, 1, s1)
        self.assertNotIn("incomplete_reason", s1["verification_results"]["code-reviewer"])
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("spoofed incomplete_reason must remain cached")):
            code_s2, s2 = self.merge_review(cand_spoof, "--catalog", str(catalog))
        self.assertEqual(code_s2, 1, s2)
        self.assertEqual(s2["run_id"], s1["run_id"])

    def test_retry_diff_capture_timeout_preserves_completed_finder_findings(self):
        cand = self.commit("src/changed.py", "retry_preserve = True\n")
        ev = ["src/changed.py: verified callers and tests"]
        catalog = self.state.parent / "catalog-diff-retry.json"
        catalog.write_text(json.dumps({"profiles": [{
            "id": "codex-sol", "executor": "codex", "model": "test-premium-model",
            "effort": "high", "environment": "local", "quota_group": "test-g1", "availability": "available",
        }]}), encoding="utf-8")

        def fake_cli(request, config):
            step = request.step_name.rsplit(":", 1)[-1]
            if step == "finder1":
                return CliResult(
                    status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                    stderr_log_path=None, error_detail=None, retry_after_sec=None,
                    structured_output={
                        "role": "code-reviewer", "verdict": "fail", "checked_sha": cand,
                        "findings": ["BLOCKER: auth bypass", "SHOULD_FIX [race]: shared state", "NIT: minor style"],
                        "evidence": ev, "unverified_items": ["caller audit"], "next_action": None,
                    },
                )
            return CliResult(
                status="quota_429", exit_code=1, session_id=None, stdout_log_path=None,
                stderr_log_path=None, error_detail="rate limited", retry_after_sec=5,
                structured_output=None,
            )

        real_capture = verifiers._capture_diff_bundle
        capture_calls = 0

        def flaky_capture(*args, **kwargs):
            nonlocal capture_calls
            capture_calls += 1
            if capture_calls >= 2:
                raise subprocess.TimeoutExpired(["git", "diff"], 30)
            return real_capture(*args, **kwargs)

        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(self.state / "readiness-diff-retry.json")}), \
             patch.object(verifiers, "run_cli", side_effect=fake_cli), \
             patch.object(verifiers, "_capture_diff_bundle", side_effect=flaky_capture):
            code1, paused = self.merge_review(cand, "--catalog", str(catalog))
            self.assertEqual(code1, 10, paused)
            self.assertEqual(paused["state"], "PAUSED_QUOTA")
            config = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
            with closing(store.connect(config.db_path)) as conn:
                res = state_machine.resume_run(
                    conn, config, paused["run_id"], now_fn=lambda: int(paused["resume_after"]) + 10,
                )
        self.assertEqual(res["state"], "BLOCKED")
        self.assertGreaterEqual(capture_calls, 2)
        vr = res["verification_results"]["code-reviewer"]
        self.assertEqual(vr["verdict"], "unverified")
        self.assertEqual(vr["incomplete_reason"], "merge_review_diff_incomplete")
        self.assertEqual(
            vr["findings"],
            ["merge_review_diff_incomplete", "BLOCKER: auth bypass", "SHOULD_FIX [race]: shared state"],
        )
        self.assertEqual(vr["unverified_items"], ["merge_review_diff_incomplete", "caller audit"])
        rep = Path(vr["evidence"][-1]).read_text(encoding="utf-8")
        self.assertIn("merge_review_diff_incomplete", rep)
        self.assertIn("BLOCKER: auth bypass", rep)
        self.assertIn("SHOULD_FIX [race]: shared state", rep)
        self.assertNotIn("NIT: minor style", rep)

        # Because completed Finder blocking findings were preserved, retrying the same candidate must NOT
        # create a fresh run that could drop those findings after diff capture recovers.
        config = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
        with closing(store.connect(config.db_path)) as conn:
            blocked_row = store.load_run(conn, res["run_id"])
        self.assertFalse(state_machine._is_retryable_diff_incomplete_merge(blocked_row))
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(self.state / "readiness-diff-retry.json")}), \
             patch.object(verifiers, "run_cli", side_effect=AssertionError("must not drop preserved Finder findings")):
            code_cached, cached = self.merge_review(cand, "--catalog", str(catalog))
        self.assertEqual(code_cached, 1, cached)
        self.assertEqual(cached["state"], "BLOCKED")
        self.assertEqual(cached["run_id"], res["run_id"])
        self.assertIn("BLOCKER: auth bypass", cached["verification_results"]["code-reviewer"]["findings"])

        # Even if vr.findings were somehow only ["merge_review_diff_incomplete"], a non-pass Finder verdict
        # or Finder finding in verifier_substeps must still forbid automatic retry.
        for bad_finder in (
            {"verdict": "fail", "findings": [], "unverified_items": []},
            {"verdict": "pass", "findings": ["FOLLOW_UP: a.py:1 | old | base | callers | cleanup"], "unverified_items": []},
        ):
            synthetic_prev = {
                "state": "BLOCKED",
                "context": {
                    "gate_summary": {"failures": [{"gate": "verifying", "role": "code-reviewer"}]},
                    "verification_results": {
                        "code-reviewer": {
                            "verdict": "unverified",
                            "incomplete_reason": "merge_review_diff_incomplete",
                            "findings": ["merge_review_diff_incomplete"],
                            "unverified_items": ["merge_review_diff_incomplete"],
                        }
                    },
                    "verifier_substeps": {"code-reviewer": {"finders": {"finder1": bad_finder}}},
                },
            }
            self.assertFalse(state_machine._is_retryable_diff_incomplete_merge(synthetic_prev))

    def test_assembled_prompt_stays_below_linux_arg_limit_with_korean_openspec_and_finder_outputs(self):
        cand = self.commit("src/changed.py", "korean_prompt_bounds = True\n")
        ev = ["src/changed.py: verified callers and tests completely"]
        catalog = self.state.parent / "catalog-korean-bounds.json"
        catalog.write_text(json.dumps({"profiles": [{
            "id": "codex-sol", "executor": "agy", "model": "gemini-test",
            "effort": "high", "environment": "local", "quota_group": "google-primary", "availability": "available",
        }]}), encoding="utf-8")

        big_korean_context = "저장소 불변식 문서 본문 한글 반복 점검 규칙 계약 경계 검증.\n" * 900
        big_korean_spec = "오픈스펙 계약 요구사항 한글 상세 명세 보호 규칙 준수 확인.\n" * 900
        big_preflight = [f"선행 테스트 명령 {i}: pytest --strict-verification path/to/module_{i:03d}.py 통과" for i in range(160)]
        huge_finder_findings = [f"NIT: 스타일 참고 설명 항목 {i:03d} 한글 세부 내용 반복 서술" for i in range(400)]

        captured_prompts: dict[str, str] = {}

        def fake_cli(request, config):
            step = request.step_name.rsplit(":", 1)[-1]
            captured_prompts[step] = request.prompt
            return CliResult(
                status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                stderr_log_path=None, error_detail=None, retry_after_sec=None,
                structured_output={
                    "role": "code-reviewer", "verdict": "pass", "checked_sha": cand,
                    "findings": [] if step == "synth" else huge_finder_findings,
                    "evidence": ev, "unverified_items": [], "next_action": None,
                },
            )

        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(self.state / "readiness-korean-bounds.json")}), \
             patch.object(verifiers.repo_profile, "load_review_contract",
                          return_value=(big_korean_context, big_korean_spec)), \
             patch.object(verifiers.code_review, "review_evidence_lines", return_value=big_preflight), \
             patch.object(verifiers, "run_cli", side_effect=fake_cli):
            code, res = self.merge_review(cand, "--catalog", str(catalog))

        self.assertEqual(code, 0, res)
        self.assertEqual(res["state"], "DONE")
        self.assertEqual(set(captured_prompts.keys()), {"finder1", "finder2", "synth"})

        cfg = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
        agy_adapter = get_adapter("agy")
        oc_adapter = get_adapter("opencode")
        for step, prompt in captured_prompts.items():
            self.assertLessEqual(len(prompt.encode("utf-8")), MAX_CLI_PROMPT_BYTES, f"{step} exceeded MAX_CLI_PROMPT_BYTES")
            for adapter, model in ((agy_adapter, "gemini-test"), (oc_adapter, "provider/model")):
                req = CliRequest(
                    run_id=res["run_id"], step_name=f"verify:code-reviewer:{step}", repo_root=str(self.repo),
                    executor=adapter.name, model=model, effort="high", prompt=prompt,
                    read_only=True, result_kind="verifier", timeout_sec=60,
                )
                cmd = adapter.build_command(req, cfg, str(self.state / "last.json"))
                max_arg = max(len(arg.encode("utf-8")) + 1 for arg in cmd.argv)
                self.assertLess(max_arg, 128 * 1024, f"{adapter.name} {step} single argv exceeded Linux 128 KiB: {max_arg}")

        logs_dir = self.state / "runs" / res["run_id"] / "logs"
        ctx_files = list(logs_dir.glob("merge-review-context-*.txt"))
        spec_files = list(logs_dir.glob("merge-review-spec-context-*.txt"))
        pf_files = list(logs_dir.glob("merge-review-preflight-*.txt"))
        self.assertEqual(len(ctx_files), 1)
        self.assertEqual(len(spec_files), 1)
        self.assertEqual(len(pf_files), 1)
        self.assertEqual(ctx_files[0].read_text(encoding="utf-8"), big_korean_context)
        self.assertEqual(spec_files[0].read_text(encoding="utf-8"), big_korean_spec)
        self.assertIn("선행 테스트 명령 159", pf_files[0].read_text(encoding="utf-8"))

        # Verify hard overflow fallback when even non-shrinkable entries exceed max_bytes.
        overflow = logs_dir / "overflow-prompt.txt"
        compact = _finalize_bounded_prompt(
            [
                ("역할: Synth", False, None, None),
                ("고정 지시 본문 " * 2000, False, None, None),
                ("출력 계약: JSON", False, None, None),
            ],
            max_bytes=2048,
            overflow_path=overflow,
        )
        self.assertLessEqual(len(compact.encode("utf-8")), 2048)
        self.assertTrue(overflow.is_file())
        self.assertIn(str(overflow), compact)

    def test_run_cli_parses_large_1200_file_verifier_stdout_for_agy_and_opencode(self):
        base_dir = self.repo / "pkg_real_cli_stdout_boundary"
        base_dir.mkdir(parents=True, exist_ok=True)
        rel_paths = []
        for idx in range(1200):
            rel = f"pkg_real_cli_stdout_boundary/part_{idx // 100:02d}/item_{idx:04d}_service.py"
            fp = self.repo / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(f"ITEM = {idx}\n", encoding="utf-8")
            rel_paths.append(rel)
        self.git("add", ".")
        self.git("commit", "-q", "-m", "1200 files for real cli_runner stdout test")
        cand = self.git("rev-parse", "HEAD")

        payload = {
            "role": "code-reviewer",
            "verdict": "pass",
            "checked_sha": cand,
            "findings": [],
            "evidence": [f"`{p}` checked callers and diff completely" for p in rel_paths],
            "unverified_items": [],
            "next_action": None,
        }
        payload_file = self.state.parent / "large-verifier-payload.json"
        payload_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        self.assertGreater(payload_file.stat().st_size, cli_runner.TAIL_BYTES)

        fake_agy = self.state.parent / "fake-agy"
        fake_agy.write_text(
            f"#!{sys.executable} -B\n"
            "import json, pathlib\n"
            f"data = json.loads(pathlib.Path({str(payload_file)!r}).read_text(encoding='utf-8'))\n"
            "print(json.dumps({'session_id': 'agy-sess-1200', 'structured_output': data}, ensure_ascii=False))\n",
            encoding="utf-8",
        )
        fake_agy.chmod(0o755)

        fake_opencode = self.state.parent / "fake-opencode"
        fake_opencode.write_text(
            f"#!{sys.executable} -B\n"
            "import json, pathlib\n"
            f"raw = pathlib.Path({str(payload_file)!r}).read_text(encoding='utf-8')\n"
            "print(json.dumps({'type': 'step_start', 'sessionID': 'oc-sess-1200'}))\n"
            "chunk = 4096\n"
            "for i in range(0, len(raw), chunk):\n"
            "    print(json.dumps({'type': 'text', 'sessionID': 'oc-sess-1200', 'part': {'messageID': 'm1', 'text': raw[i:i+chunk]}}, ensure_ascii=False))\n"
            "print(json.dumps({'type': 'step_finish', 'sessionID': 'oc-sess-1200', 'part': {'messageID': 'm1', 'reason': 'stop'}}))\n",
            encoding="utf-8",
        )
        fake_opencode.chmod(0o755)

        cfg = RunnerConfig(
            state_dir=self.state,
            db_path=self.state / "runner.sqlite3",
            agy_bin=str(fake_agy),
            opencode_bin=str(fake_opencode),
            block_on_critical_memory_pressure=False,
        )
        parsed_outputs: dict[str, dict] = {}
        for executor, model, expected_sid in (
            ("agy", "gemini-test", "agy-sess-1200"),
            ("opencode", "provider/model", "oc-sess-1200"),
        ):
            req = CliRequest(
                run_id="run-large-stdout",
                step_name=f"verify:code-reviewer:{executor}",
                repo_root=str(self.repo),
                executor=executor,
                model=model,
                effort="high",
                prompt="verify 1200 changed files",
                read_only=True,
                result_kind="verifier",
                timeout_sec=30,
            )
            res = cli_runner.run_cli(req, cfg)
            self.assertEqual(res.status, "ok", f"{executor} failed: {res.error_detail}")
            self.assertEqual(res.session_id, expected_sid)
            self.assertIsNotNone(res.structured_output)
            self.assertGreater(Path(res.stdout_log_path).stat().st_size, cli_runner.TAIL_BYTES)
            self.assertEqual(len(res.structured_output["evidence"]), 1200)
            parsed_outputs[executor] = res.structured_output

        synth = dict(parsed_outputs["agy"])
        enforce_merge_findings(
            str(self.repo),
            self.base_sha,
            cand,
            {"finder1": parsed_outputs["agy"], "finder2": parsed_outputs["opencode"]},
            synth,
            changed_files=rel_paths,
        )
        self.assertEqual(synth["verdict"], "pass", synth)
        self.assertEqual(synth.get("unverified_items", []), [])

    def test_opencode_verdict_order_prefers_later_split_fail_over_earlier_single_pass(self):
        """Regression for verdict-order: 16 MiB stdout parsing must not pick an earlier single-event pass over a later split fail."""
        cand = self.commit("src/verdict_order.py", "value = 1\n")
        early_pass = {
            "role": "code-reviewer",
            "verdict": "pass",
            "findings": [],
            "checked_sha": cand,
            "evidence": ["src/verdict_order.py: preliminary check"],
            "unverified_items": [],
            "next_action": None,
        }
        late_fail = {
            "role": "code-reviewer",
            "verdict": "fail",
            "findings": ["BLOCKER [auth]: final check caught missing guard"],
            "checked_sha": cand,
            "evidence": ["src/verdict_order.py: verified callers and found missing guard"],
            "unverified_items": [],
            "next_action": "Fix the missing auth guard.",
        }
        pass_raw = json.dumps(early_pass, ensure_ascii=False)
        fail_raw = json.dumps(late_fail, ensure_ascii=False)
        mid = len(fail_raw) // 2

        # (a) Real run_cli subprocess with >64 KiB padding between earlier single-event pass and later split-chunk fail.
        stream_file = self.state.parent / "opencode-verdict-order.jsonl"
        lines = [
            json.dumps({"type": "step_start", "sessionID": "oc-order-1"}),
            json.dumps({"type": "text", "sessionID": "oc-order-1", "part": {"messageID": "m1", "text": pass_raw}}),
        ]
        pad_line = json.dumps({"type": "tool", "sessionID": "oc-order-1", "detail": "x" * 2048})
        for _ in range(40):  # >80 KiB so 64 KiB tail would drop m1 while 16 MiB keeps both
            lines.append(pad_line)
        lines.extend([
            json.dumps({"type": "text", "sessionID": "oc-order-1", "part": {"messageID": "m2", "text": fail_raw[:mid]}}),
            json.dumps({"type": "text", "sessionID": "oc-order-1", "part": {"messageID": "m2", "text": fail_raw[mid:]}}),
            json.dumps({"type": "step_finish", "sessionID": "oc-order-1", "part": {"messageID": "m2", "reason": "stop"}}),
        ])
        stream_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        fake_opencode = self.state.parent / "fake-opencode-order"
        fake_opencode.write_text(
            f"#!/bin/sh\ncat {str(stream_file)!r}\n",
            encoding="utf-8",
        )
        fake_opencode.chmod(0o755)
        cfg = RunnerConfig(
            state_dir=self.state,
            db_path=self.state / "runner.sqlite3",
            opencode_bin=str(fake_opencode),
            block_on_critical_memory_pressure=False,
        )
        req = CliRequest(
            run_id="run-verdict-order",
            step_name="verify:code-reviewer:finder1",
            repo_root=str(self.repo),
            executor="opencode",
            model="provider/model",
            effort="high",
            prompt="verify verdict order",
            read_only=True,
            result_kind="verifier",
            timeout_sec=30,
        )
        res = cli_runner.run_cli(req, cfg)
        self.assertEqual(res.status, "ok", res.error_detail)
        self.assertGreater(Path(res.stdout_log_path).stat().st_size, cli_runner.TAIL_BYTES)
        self.assertEqual(res.structured_output["verdict"], "fail")
        self.assertEqual(res.structured_output["findings"], late_fail["findings"])

        oc = get_adapter("opencode")
        # (b) Earlier split-chunk pass followed by later single-event fail -> fail wins.
        p_mid = len(pass_raw) // 2
        stream_b = "\n".join([
            json.dumps({"type": "text", "part": {"messageID": "m1", "text": pass_raw[:p_mid]}}),
            json.dumps({"type": "text", "part": {"messageID": "m1", "text": pass_raw[p_mid:]}}),
            json.dumps({"type": "text", "part": {"messageID": "m2", "text": fail_raw}}),
        ])
        _, parsed_b = oc.parse_output(req, stream_b, None)
        self.assertEqual(parsed_b["verdict"], "fail")

        # (c) Missing messageID (_default) with earlier single-event pass + later split fail -> fail wins.
        stream_c = "\n".join([
            json.dumps({"type": "text", "part": {"text": pass_raw}}),
            json.dumps({"type": "text", "part": {"text": "\n" + fail_raw[:mid]}}),
            json.dumps({"type": "text", "part": {"text": fail_raw[mid:]}}),
        ])
        _, parsed_c = oc.parse_output(req, stream_c, None)
        self.assertEqual(parsed_c["verdict"], "fail")

        # (d) Interleaved trailing prose on m1 after m2's fail must not resurrect m1's earlier pass.
        stream_d = "\n".join([
            json.dumps({"type": "text", "part": {"messageID": "m1", "text": pass_raw}}),
            json.dumps({"type": "text", "part": {"messageID": "m2", "text": fail_raw}}),
            json.dumps({"type": "text", "part": {"messageID": "m1", "text": " Done."}}),
        ])
        _, parsed_d = oc.parse_output(req, stream_d, None)
        self.assertEqual(parsed_d["verdict"], "fail")

    def test_file_evidence_requires_per_file_entry_not_bundled_or_out_of_scope(self):
        """Regression for file-evidence: a single evidence item cannot credit multiple changed files."""
        self.commit("src/first.py", "a = 1\n")
        base = self.commit("src/second.py", "b = 1\n")
        self.base_sha = base
        self.commit("src/first.py", "a = 2\n")
        cand = self.commit("src/second.py", "b = 2\n")

        cases = [
            (
                ["src/first.py의 호출부를 확인했고 src/second.py는 검토 범위 밖이라 미확인"],
                ["src/second.py"],
            ),
            (
                ["src/first.py, src/second.py: verified callers and unit tests"],
                ["src/first.py", "src/second.py"],
            ),
            (
                ["Reviewed src/first.py and src/second.py thoroughly for regressions"],
                ["src/first.py", "src/second.py"],
            ),
            (
                ["src/first.py: verified callers; src/second.py is out of scope"],
                ["src/second.py"],
            ),
        ]
        for bad_ev, expected_missing in cases:
            with self.subTest(evidence=bad_ev):
                f1 = {"verdict": "pass", "checked_sha": cand, "findings": [], "evidence": list(bad_ev), "unverified_items": []}
                f2 = {"verdict": "pass", "checked_sha": cand, "findings": [], "evidence": list(bad_ev), "unverified_items": []}
                synth = {"verdict": "pass", "checked_sha": cand, "findings": [], "evidence": list(bad_ev), "unverified_items": []}
                enforce_merge_findings(self.repo, base, cand, {"finder1": f1, "finder2": f2}, synth)
                self.assertEqual(synth["verdict"], "fail", synth)
                for path in expected_missing:
                    self.assertIn(f"finder1: missing grounded evidence for {path}", synth.get("unverified_items", []))

        # Legitimate per-file entries where the first file cross-references the second file must pass.
        cross_ref_good = [
            "src/first.py: verified caller handoff to src/second.py and error path",
            "src/second.py: verified callee schema validation and unit tests",
        ]
        f1 = {"verdict": "pass", "checked_sha": cand, "findings": [], "evidence": list(cross_ref_good), "unverified_items": []}
        f2 = {"verdict": "pass", "checked_sha": cand, "findings": [], "evidence": list(cross_ref_good), "unverified_items": []}
        synth = {"verdict": "pass", "checked_sha": cand, "findings": [], "evidence": list(cross_ref_good), "unverified_items": []}
        enforce_merge_findings(self.repo, base, cand, {"finder1": f1, "finder2": f2}, synth)
        self.assertEqual(synth["verdict"], "pass", synth)
        self.assertEqual(synth.get("unverified_items", []), [])

    def test_stale_finder_preserves_original_findings_and_submitted_sha(self):
        """Regression for finder-audit: stale Finder findings keep original severity and submitted SHA in audit trail."""
        base = self.base_sha
        cand = self.commit("src/audit.py", "value = 1\n")
        wrong_sha = "0" * 40
        good_ev = ["src/audit.py: verified callers and unit tests"]

        stale_f1 = {
            "verdict": "fail",
            "checked_sha": wrong_sha,
            "findings": [
                "BLOCKER [auth]: missing signature verification on src/audit.py:1",
                "SHOULD_FIX [io]: unclosed handle in helper",
                "NIT: minor spacing nit",
            ],
            "evidence": list(good_ev),
            "unverified_items": ["stale caller check"],
        }
        good_f2 = {"verdict": "pass", "checked_sha": cand, "findings": [], "evidence": list(good_ev), "unverified_items": []}
        synth = {"verdict": "pass", "checked_sha": cand, "findings": [], "evidence": list(good_ev), "unverified_items": []}
        enforce_merge_findings(self.repo, base, cand, {"finder1": stale_f1, "finder2": good_f2}, synth)
        self.assertEqual(synth["verdict"], "fail")
        self.assertIn(f"BLOCKER: finder1: missing or stale review (checked_sha={wrong_sha}, expected={cand})", synth["findings"])
        self.assertIn(
            f"BLOCKER [auth]: missing signature verification on src/audit.py:1 (from finder1, checked_sha={wrong_sha})",
            synth["findings"],
        )
        self.assertIn(
            f"SHOULD_FIX [io]: unclosed handle in helper (from finder1, checked_sha={wrong_sha})",
            synth["findings"],
        )
        self.assertFalse(any("NIT: minor spacing nit" in f for f in synth["findings"]))
        self.assertIn("stale caller check", synth.get("unverified_items", []))

        # Incomplete/exhausted path helper also preserves submitted SHA on stale Finder findings.
        from omb_runner.verifiers.merge_findings import collect_blocking_findings

        incomplete_preserved = collect_blocking_findings({"finder1": stale_f1}, expected_sha=cand)
        self.assertIn(
            f"BLOCKER [auth]: missing signature verification on src/audit.py:1 (from finder1, checked_sha={wrong_sha})",
            incomplete_preserved,
        )
        self.assertIn(
            f"SHOULD_FIX [io]: unclosed handle in helper (from finder1, checked_sha={wrong_sha})",
            incomplete_preserved,
        )

        # End-to-end merge review persists stale Finder original severity + SHA in report and gate_summary.
        cand2 = self.commit("src/audit.py", "value = 2\n")

        def resp(step):
            if step == "finder1":
                return {
                    "verdict": "fail",
                    "checked_sha": wrong_sha,
                    "findings": ["SHOULD_FIX [audit]: preserved defect from stale sha"],
                    "evidence": list(good_ev),
                }
            return {"verdict": "pass", "findings": [], "evidence": list(good_ev)}

        code, result = self.run_deep_review(cand2, resp, check_reuse=False)
        self.assertEqual(code, 1, result)
        self.assertEqual(result["state"], "BLOCKED")
        findings = result["verification_results"]["code-reviewer"]["findings"]
        self.assertIn(
            f"SHOULD_FIX [audit]: preserved defect from stale sha (from finder1, checked_sha={wrong_sha})",
            findings,
        )
        gate_findings = result["gate_summary"]["failures"][0]["findings"]
        self.assertIn(
            f"SHOULD_FIX [audit]: preserved defect from stale sha (from finder1, checked_sha={wrong_sha})",
            gate_findings,
        )
        report_md = (self.state / "runs" / result["run_id"] / "reports" / "code-review-deep.md").read_text(encoding="utf-8")
        self.assertIn(f"SHOULD_FIX [audit]: preserved defect from stale sha (from finder1, checked_sha={wrong_sha})", report_md)

    def test_optional_jscpd_unpaired_utf16_surrogate_degrades_without_aborting_review(self):
        """Regression for optional-jscpd: JSON-escaped lone UTF-16 surrogates in jscpd report must not crash review."""
        from omb_runner.verifiers.code_review import _truncate_utf8

        cand = self.commit("src/surrogate_test.py", "x = 1\n")
        fake_jscpd = self.state.parent / "fake-jscpd-surrogate"
        fake_jscpd.write_text(
            "#!/usr/bin/env python3\n"
            "import pathlib, sys\n"
            "out = pathlib.Path(sys.argv[sys.argv.index('--output') + 1])\n"
            "out.mkdir(parents=True, exist_ok=True)\n"
            "(out / 'jscpd-report.json').write_text("
            "'{\"statistics\": {\"total\": {\"note\": \"\\\\ud800bad\"}}, \"duplicates\": []}', encoding='utf-8')\n",
            encoding="utf-8",
        )
        fake_jscpd.chmod(0o755)
        cfg = RunnerConfig(
            state_dir=self.state,
            db_path=self.state / "runner.sqlite3",
            jscpd_bin=str(fake_jscpd),
            block_on_critical_memory_pressure=False,
        )
        run = {"run_id": "run-jscpd-surrogate", "repo_root": str(self.repo), "base_sha": self.base_sha, "current_sha": cand, "context": {}}
        spec = {"role": "code-reviewer", "strategy": "code-review-deep", "use_jscpd": True, "review_base": self.base_sha}
        run_dir = self.state / "runs" / run["run_id"]
        bundle = verifiers.common._capture_diff_bundle(cfg, run, spec, run_dir, merge=True)
        self.assertEqual(bundle["jscpd_note"], "optional jscpd skipped (invalid_report_json)")
        self.assertIsNotNone(bundle["jscpd_summary"])
        bundle["jscpd_summary"].encode("utf-8")

        # Defensive _truncate_utf8 check with raw lone surrogate.
        safe, clipped = _truncate_utf8("\ud800abc", 64)
        self.assertFalse(clipped)
        safe.encode("utf-8")

        # End-to-end review continues cleanly and passes even with surrogate-producing jscpd.
        with patch.object(RunnerConfig, "from_env", return_value=cfg):
            code, result = self.run_deep_review(cand, check_reuse=False)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["state"], "DONE")

    def test_opencode_rejects_stale_pre_tool_pass_when_final_step_has_no_verdict(self):
        """Regression for stale-verdict: OpenCode must not adopt an earlier pre-tool pass over an incomplete final step."""
        cand = self.commit("src/stale_verdict.py", "value = 1\n")
        early_pass = {
            "role": "code-reviewer",
            "verdict": "pass",
            "findings": [],
            "checked_sha": cand,
            "evidence": ["src/stale_verdict.py: preliminary scan"],
            "unverified_items": [],
            "next_action": None,
        }
        late_fail = {
            "role": "code-reviewer",
            "verdict": "fail",
            "findings": ["BLOCKER [auth]: final verification failed"],
            "checked_sha": cand,
            "evidence": ["src/stale_verdict.py: verified callers and tests"],
            "unverified_items": [],
            "next_action": "Fix auth check.",
        }
        pass_raw = json.dumps(early_pass, ensure_ascii=False)
        fail_raw = json.dumps(late_fail, ensure_ascii=False)

        # (a) Real 16 MiB run_cli subprocess: >80 KiB stream with pre-tool pass + tool_use + incomplete final message.
        stream_file = self.state.parent / "opencode-stale-verdict.jsonl"
        lines = [
            json.dumps({"type": "step_start", "sessionID": "oc-stale-1"}),
            json.dumps({"type": "text", "sessionID": "oc-stale-1", "part": {"messageID": "m1", "text": pass_raw}}),
            json.dumps({"type": "step_finish", "sessionID": "oc-stale-1", "part": {"messageID": "m1", "reason": "tool-calls"}}),
        ]
        tool_line = json.dumps({"type": "tool_use", "sessionID": "oc-stale-1", "part": {"tool": "bash", "detail": "x" * 2048}})
        for _ in range(40):
            lines.append(tool_line)
        lines.extend([
            json.dumps({"type": "step_start", "sessionID": "oc-stale-1"}),
            json.dumps({"type": "text", "sessionID": "oc-stale-1", "part": {"messageID": "m2", "text": "Review incomplete: could not verify all callers."}}),
            json.dumps({"type": "step_finish", "sessionID": "oc-stale-1", "part": {"messageID": "m2", "reason": "stop"}}),
        ])
        stream_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        fake_opencode = self.state.parent / "fake-opencode-stale"
        fake_opencode.write_text(f"#!/bin/sh\ncat {str(stream_file)!r}\n", encoding="utf-8")
        fake_opencode.chmod(0o755)
        cfg = RunnerConfig(
            state_dir=self.state,
            db_path=self.state / "runner.sqlite3",
            opencode_bin=str(fake_opencode),
            block_on_critical_memory_pressure=False,
        )
        req = CliRequest(
            run_id="run-stale-verdict",
            step_name="verify:code-reviewer:finder1",
            repo_root=str(self.repo),
            executor="opencode",
            model="provider/model",
            effort="high",
            prompt="verify stale verdict handling",
            read_only=True,
            result_kind="verifier",
            timeout_sec=30,
        )
        res = cli_runner.run_cli(req, cfg)
        self.assertEqual(res.status, "invalid_output", res)
        self.assertIsNone(res.structured_output)
        self.assertGreater(Path(res.stdout_log_path).stat().st_size, cli_runner.TAIL_BYTES)

        oc = get_adapter("opencode")
        invalid_streams = {
            "non_stop_tool_calls_eof": [
                {"type": "step_start", "sessionID": "s1"},
                {"type": "text", "sessionID": "s1", "part": {"messageID": "m1", "text": pass_raw}},
                {"type": "step_finish", "sessionID": "s1", "part": {"messageID": "m1", "reason": "tool-calls"}},
            ],
            "non_stop_length_or_empty": [
                {"type": "step_start", "sessionID": "s1"},
                {"type": "text", "sessionID": "s1", "part": {"messageID": "m1", "text": pass_raw}},
                {"type": "step_finish", "sessionID": "s1", "part": {"messageID": "m1", "reason": "length"}},
            ],
            "empty_reason": [
                {"type": "step_start", "sessionID": "s1"},
                {"type": "text", "sessionID": "s1", "part": {"messageID": "m1", "text": pass_raw}},
                {"type": "step_finish", "sessionID": "s1", "part": {"messageID": "m1", "reason": ""}},
            ],
            "earlier_stop_superseded_by_incomplete_step": [
                {"type": "step_start", "sessionID": "s1"},
                {"type": "text", "sessionID": "s1", "part": {"messageID": "m1", "text": pass_raw}},
                {"type": "step_finish", "sessionID": "s1", "part": {"messageID": "m1", "reason": "stop"}},
                {"type": "step_start", "sessionID": "s1"},
                {"type": "text", "sessionID": "s1", "part": {"messageID": "m2", "text": "Review incomplete"}},
                {"type": "step_finish", "sessionID": "s1", "part": {"messageID": "m2", "reason": "stop"}},
            ],
            "earlier_stop_superseded_by_tool_use": [
                {"type": "step_start", "sessionID": "s1"},
                {"type": "text", "sessionID": "s1", "part": {"messageID": "m1", "text": pass_raw}},
                {"type": "step_finish", "sessionID": "s1", "part": {"messageID": "m1", "reason": "stop"}},
                {"type": "tool_use", "sessionID": "s1", "part": {"tool": "bash"}},
            ],
            "unclosed_step_protocol_stream": [
                {"type": "step_start", "sessionID": "s1"},
                {"type": "text", "sessionID": "s1", "part": {"messageID": "m1", "text": pass_raw}},
            ],
            "reasoning_event_not_final_text": [
                {"type": "step_start", "sessionID": "s1"},
                {"type": "reasoning", "sessionID": "s1", "part": {"messageID": "m1", "text": pass_raw}},
                {"type": "text", "sessionID": "s1", "part": {"messageID": "m1", "text": "Could not finish review"}},
                {"type": "step_finish", "sessionID": "s1", "part": {"messageID": "m1", "reason": "stop"}},
            ],
            "text_only_newer_incomplete_message": [
                {"type": "text", "part": {"messageID": "m1", "text": pass_raw}},
                {"type": "text", "part": {"messageID": "m2", "text": "Review incomplete"}},
            ],
            "foreign_subagent_session_pass_ignored": [
                {"type": "step_start", "sessionID": "parent-1"},
                {"type": "text", "sessionID": "parent-1", "part": {"messageID": "m1", "text": "Review incomplete"}},
                {"type": "step_finish", "sessionID": "parent-1", "part": {"messageID": "m1", "reason": "stop"}},
                {"type": "text", "sessionID": "child-subagent", "part": {"messageID": "c1", "text": pass_raw}},
                {"type": "step_finish", "sessionID": "child-subagent", "part": {"messageID": "c1", "reason": "stop"}},
            ],
        }
        for name, events in invalid_streams.items():
            with self.subTest(case=name):
                raw = "\n".join(json.dumps(ev) for ev in events)
                _, parsed = oc.parse_output(req, raw, None)
                self.assertIsNone(parsed, f"{name} must not adopt stale verdict: {parsed}")

        # Positive control: pre-tool pass followed by terminal split fail + trailing background_wait adopts fail.
        mid = len(fail_raw) // 2
        valid_stream = "\n".join(json.dumps(ev) for ev in [
            {"type": "step_start", "sessionID": "s-ok"},
            {"type": "text", "sessionID": "s-ok", "part": {"messageID": "m1", "text": pass_raw}},
            {"type": "step_finish", "sessionID": "s-ok", "part": {"messageID": "m1", "reason": "tool-calls"}},
            {"type": "tool_use", "sessionID": "s-ok", "part": {"tool": "bash"}},
            {"type": "step_start", "sessionID": "s-ok"},
            {"type": "text", "sessionID": "s-ok", "part": {"messageID": "m2", "text": fail_raw[:mid]}},
            {"type": "text", "sessionID": "s-ok", "part": {"messageID": "m2", "text": fail_raw[mid:]}},
            {"type": "step_finish", "sessionID": "s-ok", "part": {"messageID": "m2", "reason": "stop"}},
            {"type": "background_wait", "sessionID": "s-ok", "jobs": []},
        ])
        sid, parsed_ok = oc.parse_output(req, valid_stream, None)
        self.assertEqual(sid, "s-ok")
        self.assertIsNotNone(parsed_ok)
        self.assertEqual(parsed_ok["verdict"], "fail")

    def test_merge_diff_incomplete_preserves_finder_sha_and_evidence_defects_and_blocks_retry(self):
        """Regression for merge-retry-evidence: stale SHA or missing per-file evidence on completed Finder blocks retry."""
        self.commit("src/alpha.py", "alpha = 1\n")
        base = self.commit("src/beta.py", "beta = 1\n")
        self.base_sha = base
        self.commit("src/alpha.py", "alpha = 2\n")
        cand_sha_mismatch = self.commit("src/beta.py", "beta = 2\n")
        wrong_sha = "a" * 40

        catalog = self.state.parent / "catalog-retry-evidence.json"
        catalog.write_text(json.dumps({"profiles": [{
            "id": "codex-sol", "executor": "codex", "model": "test-premium-model",
            "effort": "high", "environment": "local", "quota_group": "test-g1", "availability": "available",
        }]}), encoding="utf-8")

        def run_incomplete_case(cand: str, finder1_payload: dict, readiness_name: str):
            def fake_cli(request, config):
                step = request.step_name.rsplit(":", 1)[-1]
                if step == "finder1":
                    return CliResult(
                        status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                        stderr_log_path=None, error_detail=None, retry_after_sec=None,
                        structured_output=dict(finder1_payload),
                    )
                return CliResult(
                    status="quota_429", exit_code=1, session_id=None, stdout_log_path=None,
                    stderr_log_path=None, error_detail="rate limited", retry_after_sec=5,
                    structured_output=None,
                )

            real_capture = verifiers._capture_diff_bundle
            calls = 0

            def flaky_capture(*args, **kwargs):
                nonlocal calls
                calls += 1
                if calls >= 2:
                    raise subprocess.TimeoutExpired(["git", "diff"], 30)
                return real_capture(*args, **kwargs)

            readiness = str(self.state / readiness_name)
            with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": readiness}), \
                 patch.object(verifiers, "run_cli", side_effect=fake_cli), \
                 patch.object(verifiers, "_capture_diff_bundle", side_effect=flaky_capture):
                code1, paused = self.merge_review(cand, "--catalog", str(catalog))
                self.assertEqual(code1, 10, paused)
                config = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
                with closing(store.connect(config.db_path)) as conn:
                    res = state_machine.resume_run(
                        conn, config, paused["run_id"], now_fn=lambda: int(paused["resume_after"]) + 10,
                    )
                with closing(store.connect(config.db_path)) as conn:
                    row = store.load_run(conn, res["run_id"])
            return res, row, readiness

        # Case 1: Completed Finder1 submitted pass with wrong checked_sha before diff re-capture failed.
        res1, row1, read1 = run_incomplete_case(
            cand_sha_mismatch,
            {
                "role": "code-reviewer", "verdict": "pass", "checked_sha": wrong_sha,
                "findings": [],
                "evidence": [
                    "src/alpha.py: verified callers and behavior",
                    "src/beta.py: verified callers and behavior",
                ],
                "unverified_items": [], "next_action": None,
            },
            "readiness-stale-sha.json",
        )
        self.assertEqual(res1["state"], "BLOCKED")
        vr1 = res1["verification_results"]["code-reviewer"]
        expected_sha_msg = f"finder1: missing or stale review (checked_sha={wrong_sha}, expected={cand_sha_mismatch})"
        self.assertIn(f"BLOCKER: {expected_sha_msg}", vr1["findings"])
        self.assertIn(expected_sha_msg, vr1["unverified_items"])
        rep1 = Path(vr1["evidence"][-1]).read_text(encoding="utf-8")
        self.assertIn(f"BLOCKER: {expected_sha_msg}", rep1)
        self.assertFalse(state_machine._is_retryable_diff_incomplete_merge(row1))
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": read1}), \
             patch.object(verifiers, "run_cli", side_effect=AssertionError("stale-sha Finder must block retry")):
            code_c1, cached1 = self.merge_review(cand_sha_mismatch, "--catalog", str(catalog))
        self.assertEqual(code_c1, 1, cached1)
        self.assertEqual(cached1["run_id"], res1["run_id"])

        # Case 2: Completed Finder1 submitted pass with matching checked_sha but missing grounded evidence for src/beta.py.
        self.commit("src/alpha.py", "alpha = 3\n")
        cand_missing_ev = self.commit("src/beta.py", "beta = 3\n")
        res2, row2, read2 = run_incomplete_case(
            cand_missing_ev,
            {
                "role": "code-reviewer", "verdict": "pass", "checked_sha": cand_missing_ev,
                "findings": [],
                "evidence": ["src/alpha.py: verified callers and behavior"],
                "unverified_items": [], "next_action": None,
            },
            "readiness-missing-ev.json",
        )
        self.assertEqual(res2["state"], "BLOCKED")
        vr2 = res2["verification_results"]["code-reviewer"]
        self.assertIn("BLOCKER: finder1: missing grounded evidence for src/beta.py", vr2["findings"])
        self.assertIn("finder1: missing grounded evidence for src/beta.py", vr2["unverified_items"])
        rep2 = Path(vr2["evidence"][-1]).read_text(encoding="utf-8")
        self.assertIn("BLOCKER: finder1: missing grounded evidence for src/beta.py", rep2)
        self.assertFalse(state_machine._is_retryable_diff_incomplete_merge(row2))
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": read2}), \
             patch.object(verifiers, "run_cli", side_effect=AssertionError("missing-evidence Finder must block retry")):
            code_c2, cached2 = self.merge_review(cand_missing_ev, "--catalog", str(catalog))
        self.assertEqual(code_c2, 1, cached2)
        self.assertEqual(cached2["run_id"], res2["run_id"])

        # Case 3: Direct unit check on _is_retryable_diff_incomplete_merge even if vr.findings was only ["merge_review_diff_incomplete"].
        for bad_finder in (
            {
                "verdict": "pass", "checked_sha": wrong_sha, "findings": [], "unverified_items": [],
                "evidence": ["src/alpha.py: verified callers", "src/beta.py: verified callers"],
            },
            {
                "verdict": "pass", "checked_sha": cand_missing_ev, "findings": [], "unverified_items": [],
                "evidence": ["src/alpha.py: verified callers"],
            },
        ):
            synthetic_prev = {
                "state": "BLOCKED",
                "current_sha": cand_missing_ev,
                "context": {
                    "merge_candidate": {"base_sha": self.base_sha, "candidate_sha": cand_missing_ev},
                    "verification_plan": {"changed_paths": ["src/alpha.py", "src/beta.py"]},
                    "gate_summary": {"failures": [{"gate": "verifying", "role": "code-reviewer"}]},
                    "verification_results": {
                        "code-reviewer": {
                            "verdict": "unverified",
                            "incomplete_reason": "merge_review_diff_incomplete",
                            "findings": ["merge_review_diff_incomplete"],
                            "unverified_items": ["merge_review_diff_incomplete"],
                        }
                    },
                    "verifier_substeps": {"code-reviewer": {"finders": {"finder1": bad_finder}}},
                },
            }
            self.assertFalse(state_machine._is_retryable_diff_incomplete_merge(synthetic_prev))

        # Case 4: Positive control — clean pass Finder with matching SHA & complete per-file evidence allows retry after diff recovers.
        self.commit("src/alpha.py", "alpha = 4\n")
        cand_clean = self.commit("src/beta.py", "beta = 4\n")
        res4, row4, _ = run_incomplete_case(
            cand_clean,
            {
                "role": "code-reviewer", "verdict": "pass", "checked_sha": cand_clean,
                "findings": [],
                "evidence": [
                    "src/alpha.py: verified callers and behavior",
                    "src/beta.py: verified callers and behavior",
                ],
                "unverified_items": [], "next_action": None,
            },
            "readiness-clean-retry.json",
        )
        self.assertEqual(res4["state"], "BLOCKED")
        self.assertEqual(res4["verification_results"]["code-reviewer"]["findings"], ["merge_review_diff_incomplete"])
        self.assertTrue(state_machine._is_retryable_diff_incomplete_merge(row4))
        code_ok, retried = self.run_deep_review(cand_clean, check_reuse=False)
        self.assertEqual(code_ok, 0, retried)
        self.assertEqual(retried["state"], "DONE")
        self.assertNotEqual(retried["run_id"], res4["run_id"])

    def test_opencode_step_protocol_requires_explicit_stop_session_message_and_rejects_bare_objects(self):
        """Regression for opencode-terminal: step protocol requires same sessionID, messageID, and explicit reason=stop."""
        cand = self.commit("src/terminal_guard.py", "x = 1\n")
        pass_obj = {
            "role": "code-reviewer",
            "verdict": "pass",
            "findings": [],
            "checked_sha": cand,
            "evidence": ["src/terminal_guard.py: checked behavior and callers"],
            "unverified_items": [],
            "next_action": None,
        }
        pass_raw = json.dumps(pass_obj, ensure_ascii=False)
        req = CliRequest(
            run_id="run-opencode-terminal",
            step_name="verify:code-reviewer:finder1",
            repo_root=str(self.repo),
            executor="opencode",
            model="provider/model",
            effort="high",
            prompt="verify terminal step",
            read_only=True,
            result_kind="verifier",
            timeout_sec=30,
        )
        oc = get_adapter("opencode")
        invalid_cases = {
            "step_finish_missing_reason": [
                {"type": "step_start", "sessionID": "s1"},
                {"type": "text", "sessionID": "s1", "part": {"messageID": "m1", "text": pass_raw}},
                {"type": "step_finish", "sessionID": "s1", "part": {"messageID": "m1"}},
            ],
            "step_finish_bare_no_part": [
                {"type": "step_start", "sessionID": "s1"},
                {"type": "text", "sessionID": "s1", "part": {"messageID": "m1", "text": pass_raw}},
                {"type": "step_finish", "sessionID": "s1"},
            ],
            "step_finish_missing_session_id": [
                {"type": "step_start", "sessionID": "s1"},
                {"type": "text", "sessionID": "s1", "part": {"messageID": "m1", "text": pass_raw}},
                {"type": "step_finish", "part": {"messageID": "m1", "reason": "stop"}},
            ],
            "step_start_missing_session_id": [
                {"type": "step_start"},
                {"type": "text", "part": {"messageID": "m1", "text": pass_raw}},
                {"type": "step_finish", "part": {"messageID": "m1", "reason": "stop"}},
            ],
            "step_finish_missing_message_id": [
                {"type": "step_start", "sessionID": "s1"},
                {"type": "text", "sessionID": "s1", "part": {"messageID": "m1", "text": pass_raw}},
                {"type": "step_finish", "sessionID": "s1", "part": {"reason": "stop"}},
            ],
            "text_missing_message_id": [
                {"type": "step_start", "sessionID": "s1"},
                {"type": "text", "sessionID": "s1", "part": {"text": pass_raw}},
                {"type": "step_finish", "sessionID": "s1", "part": {"messageID": "m1", "reason": "stop"}},
            ],
            "bare_result_after_open_step_no_session": [
                {"type": "step_start", "sessionID": "s1"},
                {"type": "text", "sessionID": "s1", "part": {"messageID": "m1", "text": "still checking"}},
                pass_obj,
            ],
            "bare_result_after_open_step_same_session": [
                {"type": "step_start", "sessionID": "s1"},
                {"type": "text", "sessionID": "s1", "part": {"messageID": "m1", "text": "still checking"}},
                {**pass_obj, "sessionID": "s1"},
            ],
            "bare_result_before_sessionless_step_start": [
                pass_obj,
                {"type": "step_start"},
            ],
            "unscoped_error_after_valid_stop": [
                {"type": "step_start", "sessionID": "s1"},
                {"type": "text", "sessionID": "s1", "part": {"messageID": "m1", "text": pass_raw}},
                {"type": "step_finish", "sessionID": "s1", "part": {"messageID": "m1", "reason": "stop"}},
                {"type": "error", "message": "stream aborted"},
            ],
        }
        for name, events in invalid_cases.items():
            with self.subTest(case=name):
                raw = "\n".join(json.dumps(ev, ensure_ascii=False) for ev in events)
                _, parsed = oc.parse_output(req, raw, None)
                self.assertIsNone(parsed, f"{name} must not produce terminal verdict: {parsed}")

        # Real run_cli subprocess check: missing reason on step_finish fails schema/output validation.
        stream_file = self.state.parent / "opencode-missing-reason.jsonl"
        stream_file.write_text(
            "\n".join(json.dumps(ev, ensure_ascii=False) for ev in invalid_cases["step_finish_missing_reason"]) + "\n",
            encoding="utf-8",
        )
        fake_oc = self.state.parent / "fake-opencode-missing-reason"
        fake_oc.write_text(f"#!/bin/sh\ncat {str(stream_file)!r}\n", encoding="utf-8")
        fake_oc.chmod(0o755)
        cfg = RunnerConfig(
            state_dir=self.state,
            db_path=self.state / "runner.sqlite3",
            opencode_bin=str(fake_oc),
            block_on_critical_memory_pressure=False,
        )
        res = cli_runner.run_cli(req, cfg)
        self.assertEqual(res.status, "invalid_output")
        self.assertIsNone(res.structured_output)

    def test_resume_policy_candidate_changed_preserves_completed_finder_findings(self):
        """Regression for finder-audit: policy_candidate_changed on resume must preserve completed Finder findings."""
        cand = self.commit("src/drift.py", "value = 1\n")
        catalog = self.state.parent / "catalog-drift.json"
        catalog.write_text(json.dumps({"profiles": [{
            "id": "codex-sol", "executor": "codex", "model": "test-premium-model",
            "effort": "high", "environment": "local", "quota_group": "test-g1", "availability": "available",
        }]}), encoding="utf-8")
        readiness = str(self.state / "readiness-drift.json")
        f1_out = {
            "role": "code-reviewer",
            "verdict": "fail",
            "checked_sha": cand,
            "findings": ["SHOULD_FIX [audit]: src/drift.py missing boundary validation"],
            "evidence": ["src/drift.py: verified boundary input handling"],
            "unverified_items": ["boundary-fuzz"],
            "next_action": "Add validation.",
        }

        def fake_cli(request, config):
            step = request.step_name.rsplit(":", 1)[-1]
            if step == "finder1":
                return CliResult(
                    status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                    stderr_log_path=None, error_detail=None, retry_after_sec=None,
                    structured_output=dict(f1_out),
                )
            return CliResult(
                status="quota_429", exit_code=1, session_id=None, stdout_log_path=None,
                stderr_log_path=None, error_detail="rate limited", retry_after_sec=5,
                structured_output=None,
            )

        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": readiness}), \
             patch.object(verifiers, "run_cli", side_effect=fake_cli):
            code1, paused = self.merge_review(cand, "--catalog", str(catalog))
        self.assertEqual(code1, 10, paused)
        self.assertEqual(paused["state"], "PAUSED_QUOTA")
        run_id = paused["run_id"]

        # Mutate candidate checkout before resuming so _policy_snapshot detects drift.
        (self.repo / "src/drift.py").write_text("value = 999\n", encoding="utf-8")

        config = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
        future_now = int(paused["resume_after"]) + 10
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": readiness}), \
             patch.object(verifiers, "run_cli", side_effect=AssertionError("drifted checkout must block before CLI")), \
             closing(store.connect(config.db_path)) as conn:
            resumed = state_machine.resume_run(conn, config, run_id, now_fn=lambda: future_now)
            transitions = store.list_transition_events(conn, run_id)

        self.assertEqual(resumed["state"], "BLOCKED", resumed)
        self.assertEqual(transitions[-1]["reason"], "policy_candidate_changed")
        vr = resumed["verification_results"].get("code-reviewer")
        self.assertIsNotNone(vr, resumed)
        self.assertEqual(vr["verdict"], "unverified")
        self.assertIn("SHOULD_FIX [audit]: src/drift.py missing boundary validation", vr["findings"])
        self.assertIn("review_status=incomplete: policy_candidate_changed", vr["findings"])
        self.assertIn("policy_candidate_changed", vr["unverified_items"])
        self.assertIn("boundary-fuzz", vr["unverified_items"])
        report_text = Path(vr["evidence"][-1]).read_text(encoding="utf-8")
        self.assertIn("SHOULD_FIX [audit]: src/drift.py missing boundary validation", report_text)
        self.assertIn("blocked_reason=policy_candidate_changed", report_text)

    def test_delimited_non_matching_span_does_not_credit_nested_changed_path(self):
        """Regression for evidence-path: `other src/app.py` must not credit src/app.py via token re-scan."""
        self.commit("src/app.py", "a = 1\n")
        base = self.commit("docs/my guide.md", "v1\n")
        self.base_sha = base
        self.commit("src/app.py", "a = 2\n")
        cand = self.commit("docs/my guide.md", "v2\n")

        rejected = [
            ["`other src/app.py`: verified behavior and callers in detail", "docs/my guide.md: verified wording changes"],
            ['"other src/app.py": verified behavior and callers in detail', "docs/my guide.md: verified wording changes"],
            ["'other src/app.py': verified behavior and callers in detail", "docs/my guide.md: verified wording changes"],
            ["Checked `git diff src/app.py` and saw no obvious regression", "docs/my guide.md: verified wording changes"],
            ["src/app.py: verified callers and tests", "`other docs/my guide.md`: verified documentation wording"],
        ]
        for ev_list in rejected:
            with self.subTest(evidence=ev_list):
                f = {
                    "verdict": "pass",
                    "checked_sha": cand,
                    "findings": [],
                    "evidence": ev_list,
                    "unverified_items": [],
                }
                synth = dict(f)
                enforce_merge_findings(
                    str(self.repo), base, cand,
                    {"finder1": f, "finder2": f}, synth,
                    changed_files=["src/app.py", "docs/my guide.md"],
                )
                self.assertEqual(synth["verdict"], "fail", synth)

        # Positive controls: exact backticked path + unrelated backticked symbol, and exact path + backticked non-matching span.
        accepted = [
            ["`src/app.py`: verified `other_helper()` handles edge cases", "`docs/my guide.md`: checked section headers"],
            ["src/app.py: verified callers don't fail on `other src/app.py` input", "docs/my guide.md: verified updated examples"],
        ]
        for ev_list in accepted:
            with self.subTest(accepted=ev_list):
                f = {
                    "verdict": "pass",
                    "checked_sha": cand,
                    "findings": [],
                    "evidence": ev_list,
                    "unverified_items": [],
                }
                synth = dict(f)
                enforce_merge_findings(
                    str(self.repo), base, cand,
                    {"finder1": f, "finder2": f}, synth,
                    changed_files=["src/app.py", "docs/my guide.md"],
                )
                self.assertEqual(synth["verdict"], "pass", synth)

    def test_codex_adapter_authoritative_last_message_and_terminal_stdout_fallback(self):
        """Regression for stale-verdict & json-extraction-policy in CodexAdapter across 16 MiB stdout."""
        codex = get_adapter("codex")
        sha = "c" * 40
        pass_obj = {
            "role": "code-reviewer", "verdict": "pass", "findings": [],
            "checked_sha": sha, "evidence": ["a.py: checked"], "unverified_items": [], "next_action": None,
        }
        fail_obj = {
            "role": "code-reviewer", "verdict": "fail", "findings": ["SHOULD_FIX [bug]: a.py:1 broken"],
            "checked_sha": sha, "evidence": ["a.py: checked"], "unverified_items": [], "next_action": "Fix",
        }
        pass_raw = json.dumps(pass_obj)
        fail_raw = json.dumps(fail_obj)
        req = CliRequest(
            run_id="r-codex-term", step_name="verify:code-reviewer:finder1",
            repo_root=str(self.repo), executor="codex", model="gpt-6.2-sol",
            effort="high", prompt="review", read_only=True, result_kind="verifier",
        )
        pad = "x" * 70000

        # 1. Non-empty incomplete last_message_path is authoritative even with >64 KiB earlier stdout pass.
        last_msg = self.state.parent / "codex-last-incomplete.txt"
        last_msg.write_text("Still analyzing remaining files...", encoding="utf-8")
        stream_with_old_pass = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "thr-auth-1"}),
            json.dumps({"type": "turn.started"}),
            json.dumps({"type": "item.completed", "item": {"type": "reasoning", "text": pass_raw}}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": pass_raw}}),
            json.dumps({"type": "item.completed", "item": {"type": "command_execution", "output": pad}}),
            json.dumps({"type": "turn.completed"}),
        ])
        sid, parsed = codex.parse_output(req, stream_with_old_pass, str(last_msg))
        self.assertEqual(sid, "thr-auth-1")
        self.assertIsNone(parsed)

        # 2. Non-empty last_message_path with earlier unrelated JSON / quoted pass adopts the last valid fail.
        last_msg_multi = self.state.parent / "codex-last-multi.txt"
        last_msg_multi.write_text(
            f'Meta: {{"unrelated": true}}\nDraft: {pass_raw}\nFinal:\n```json\n{fail_raw}\n```\n',
            encoding="utf-8",
        )
        sid_m, parsed_m = codex.parse_output(req, stream_with_old_pass, str(last_msg_multi))
        self.assertEqual(sid_m, "thr-auth-1")
        self.assertEqual(parsed_m["verdict"], "fail")

        # 3. Empty/absent last_message_path uses terminal-only stdout fallback: rejects non-terminal/reasoning/unclosed cases.
        empty_msg = self.state.parent / "codex-last-empty.txt"
        empty_msg.write_text("   \n", encoding="utf-8")
        rejected_streams = {
            "reasoning_only": [
                {"type": "thread.started", "thread_id": "thr-1"},
                {"type": "turn.started"},
                {"type": "item.completed", "item": {"type": "reasoning", "text": pass_raw}},
                {"type": "turn.completed"},
            ],
            "tool_after_agent_message": [
                {"type": "turn.started"},
                {"type": "item.completed", "item": {"type": "agent_message", "text": pass_raw}},
                {"type": "item.started", "item": {"type": "command_execution", "command": "ls"}},
                {"type": "item.completed", "item": {"type": "command_execution", "output": pad}},
                {"type": "turn.completed"},
            ],
            "incomplete_trailing_agent_message": [
                {"type": "turn.started"},
                {"type": "item.completed", "item": {"type": "agent_message", "text": pass_raw}},
                {"type": "item.completed", "item": {"type": "agent_message", "text": "truncated response"}},
                {"type": "turn.completed"},
            ],
            "unclosed_turn_missing_turn_completed": [
                {"type": "turn.started"},
                {"type": "item.completed", "item": {"type": "agent_message", "text": pass_raw}},
            ],
            "turn_failed_after_agent_message": [
                {"type": "turn.started"},
                {"type": "item.completed", "item": {"type": "agent_message", "text": pass_raw}},
                {"type": "turn.failed", "error": {"message": "aborted"}},
            ],
            "error_after_turn_completed": [
                {"type": "turn.started"},
                {"type": "item.completed", "item": {"type": "agent_message", "text": pass_raw}},
                {"type": "turn.completed"},
                {"type": "error", "message": "transport error"},
            ],
        }
        for name, events in rejected_streams.items():
            with self.subTest(case=name):
                raw = "\n".join(json.dumps(ev) for ev in events)
                _, out = codex.parse_output(req, raw, str(empty_msg))
                self.assertIsNone(out, f"{name} must not adopt stale verdict: {out}")

        # 4. Positive controls: completed turn with terminal agent_message (including >16 MiB head-trimmed tail).
        valid_stream = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "thr-ok"}),
            json.dumps({"type": "turn.started"}),
            json.dumps({"type": "item.completed", "item": {"type": "reasoning", "text": pass_raw}}),
            json.dumps({"type": "item.completed", "item": {"type": "command_execution", "output": pad}}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": f'{{"x":1}}\n{pass_raw}\n{fail_raw}'}}),
            json.dumps({"type": "turn.completed", "usage": {"output_tokens": 10}}),
        ])
        sid_ok, out_ok = codex.parse_output(req, valid_stream, str(empty_msg))
        self.assertEqual(sid_ok, "thr-ok")
        self.assertEqual(out_ok["verdict"], "fail")

        trimmed_tail_stream = "\n".join([
            json.dumps({"type": "item.completed", "item": {"type": "command_execution", "output": "ok"}}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": fail_raw}}),
            json.dumps({"type": "turn.completed"}),
        ])
        _, out_trimmed = codex.parse_output(req, trimmed_tail_stream, None)
        self.assertEqual(out_trimmed["verdict"], "fail")

        # 5. Real run_cli subprocess: >64 KiB stdout with earlier reasoning pass + non-JSON -o fails cleanly.
        fake_codex = self.state.parent / "fake-codex-stale"
        stream_file = self.state.parent / "codex-stale.jsonl"
        stream_file.write_text(stream_with_old_pass + "\n", encoding="utf-8")
        fake_codex.write_text(
            f"#!{sys.executable} -B\n"
            "import sys\nfrom pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "_ = sys.stdin.read()\n"
            "out = Path(args[args.index('-o') + 1])\n"
            "out.write_text('incomplete prose without json', encoding='utf-8')\n"
            f"sys.stdout.write(Path({str(stream_file)!r}).read_text(encoding='utf-8'))\n",
            encoding="utf-8",
        )
        fake_codex.chmod(0o755)
        cfg = RunnerConfig(
            state_dir=self.state, db_path=self.state / "runner.sqlite3",
            codex_bin=str(fake_codex), block_on_critical_memory_pressure=False,
        )
        res = cli_runner.run_cli(req, cfg)
        self.assertEqual(res.status, "invalid_output")
        self.assertEqual(res.session_id, "thr-auth-1")
        self.assertIsNone(res.structured_output)

    def test_agy_cursor_and_opencode_shared_last_json_extraction_and_terminal_verdicts(self):
        """Regression for stale-verdict & json-extraction-policy across AgyAdapter, CursorAdapter, and OpencodeAdapter."""
        sha = "d" * 40
        pass_obj = {
            "role": "code-reviewer", "verdict": "pass", "findings": [],
            "checked_sha": sha, "evidence": ["b.py: checked"], "unverified_items": [], "next_action": None,
        }
        fail_obj = {
            "role": "code-reviewer", "verdict": "fail", "findings": ["SHOULD_FIX [bug]: b.py:9 regression"],
            "checked_sha": sha, "evidence": ["b.py: checked"], "unverified_items": [], "next_action": "Fix",
        }
        pass_raw = json.dumps(pass_obj)
        fail_raw = json.dumps(fail_obj)
        pad = "y" * 70000

        for executor, payload_key in (("agy", "response"), ("cursor", "result")):
            adapter = get_adapter(executor)
            req = CliRequest(
                run_id=f"r-{executor}-term", step_name="verify:code-reviewer:finder2",
                repo_root=str(self.repo), executor=executor, model="test-model",
                effort="high", prompt="review", read_only=True, result_kind="verifier",
            )
            # Single-object: earlier unrelated JSON + preliminary pass before final fail -> selects final fail.
            single_envelope = json.dumps({
                "conversation_id": f"conv-{executor}",
                payload_key: f'{{"unrelated": 1}}\nPreliminary: {pass_raw}\nFinal:\n```json\n{fail_raw}\n```',
            })
            sid, out = adapter.parse_output(req, single_envelope, None)
            self.assertEqual(sid, f"conv-{executor}")
            self.assertEqual(out["verdict"], "fail", executor)

            # Single-object: structured_output takes precedence over prose payload_key.
            both_envelope = json.dumps({
                "conversation_id": f"conv-{executor}-so",
                "structured_output": fail_obj,
                payload_key: pass_raw,
            })
            _, out_so = adapter.parse_output(req, both_envelope, None)
            self.assertEqual(out_so["verdict"], "fail", executor)

            # Single-object with is_error=True or type=error rejected.
            err_envelope = json.dumps({"type": "error", "is_error": True, payload_key: pass_raw})
            _, out_err = adapter.parse_output(req, err_envelope, None)
            self.assertIsNone(out_err, executor)

            # Multi-line JSONL: >64 KiB padding + trailing incomplete/tool/error/malformed clears earlier pass.
            jsonl_rejections = {
                "trailing_incomplete": "\n".join([
                    json.dumps({"session_id": f"s-{executor}", "type": "assistant", payload_key: pass_raw}),
                    json.dumps({"type": "assistant", "note": pad, payload_key: "still checking..."}),
                ]),
                "trailing_tool": "\n".join([
                    json.dumps({"type": "assistant", payload_key: pass_raw}),
                    json.dumps({"type": "tool_use", "name": "shell", "output": pad}),
                ]),
                "trailing_error": "\n".join([
                    json.dumps({"type": "assistant", payload_key: pass_raw}),
                    json.dumps({"type": "error", "message": "aborted"}),
                ]),
                "trailing_truncated_json": "\n".join([
                    json.dumps({"type": "assistant", payload_key: pass_raw}),
                    '{"type": "assistant", "text": "cut off',
                ]),
            }
            for case_name, raw in jsonl_rejections.items():
                with self.subTest(executor=executor, case=case_name):
                    _, parsed = adapter.parse_output(req, raw, None)
                    self.assertIsNone(parsed, f"{executor}/{case_name} resurrected stale verdict: {parsed}")

            # Positive control: multi-line JSONL ending in valid terminal event after tool events.
            valid_jsonl = "\n".join([
                json.dumps({"session_id": f"s-{executor}-ok", "type": "tool_use", "output": pad}),
                json.dumps({"type": "result", payload_key: f'{{"info": 1}} {fail_raw}'}),
            ])
            sid_ok, out_ok = adapter.parse_output(req, valid_jsonl, None)
            self.assertEqual(sid_ok, f"s-{executor}-ok")
            self.assertEqual(out_ok["verdict"], "fail", executor)

        # Real run_cli subprocess for cursor: >64 KiB JSONL with earlier pass + trailing incomplete fails cleanly.
        cursor_stream = self.state.parent / "cursor-stale.jsonl"
        cursor_stream.write_text(
            "\n".join([
                json.dumps({"session_id": "cur-1", "type": "assistant", "text": pass_raw}),
                json.dumps({"type": "assistant", "note": pad, "text": "incomplete final answer"}),
            ]) + "\n",
            encoding="utf-8",
        )
        fake_cursor = self.state.parent / "fake-cursor-stale"
        fake_cursor.write_text(f"#!/bin/sh\ncat {str(cursor_stream)!r}\n", encoding="utf-8")
        fake_cursor.chmod(0o755)
        cfg = RunnerConfig(
            state_dir=self.state, db_path=self.state / "runner.sqlite3",
            cursor_bin=str(fake_cursor), block_on_critical_memory_pressure=False,
        )
        cur_req = CliRequest(
            run_id="r-cur-sub", step_name="verify:code-reviewer:finder1",
            repo_root=str(self.repo), executor="cursor", model="cursor-test",
            effort=None, prompt="review", read_only=True, result_kind="verifier",
        )
        cur_res = cli_runner.run_cli(cur_req, cfg)
        self.assertEqual(cur_res.status, "invalid_output")
        self.assertEqual(cur_res.session_id, "cur-1")
        self.assertIsNone(cur_res.structured_output)

        # OpencodeAdapter: trailing malformed JSON line after valid stop clears terminal verdict.
        oc = get_adapter("opencode")
        oc_req = CliRequest(
            run_id="r-oc-malformed", step_name="verify:code-reviewer:finder1",
            repo_root=str(self.repo), executor="opencode", model="opencode/test",
            effort=None, prompt="review", read_only=True, result_kind="verifier",
        )
        oc_truncated = "\n".join([
            json.dumps({"type": "step_start", "sessionID": "s1"}),
            json.dumps({"type": "text", "sessionID": "s1", "part": {"messageID": "m1", "text": pass_raw}}),
            json.dumps({"type": "step_finish", "sessionID": "s1", "part": {"messageID": "m1", "reason": "stop"}}),
            '{"type": "step_start", "sessionID": "s1"',
        ])
        _, oc_out = oc.parse_output(oc_req, oc_truncated, None)
        self.assertIsNone(oc_out)

        # Non-step-protocol Opencode stream: trailing non-matching object clears earlier pass.
        oc_plain_stale = "\n".join([
            json.dumps({"text": pass_raw}),
            json.dumps({"text": "incomplete trailing text"}),
        ])
        _, oc_plain_out = oc.parse_output(oc_req, oc_plain_stale, None)
        self.assertIsNone(oc_plain_out)

    def test_codex_unclosed_item_completed_without_turn_completed_rejected(self):
        """Regression for codex-terminal-turn: item.completed always requires a closing turn.completed."""
        cand = self.commit("src/codex_unclosed.py", "x = 1\n")
        pass_obj = {
            "role": "code-reviewer", "verdict": "pass", "findings": [],
            "checked_sha": cand, "evidence": ["src/codex_unclosed.py: verified callers and tests"],
            "unverified_items": [], "next_action": None,
        }
        pass_raw = json.dumps(pass_obj)
        adapter = get_adapter("codex")
        req = CliRequest(
            run_id="r-codex-unclosed", step_name="verify:code-reviewer:finder1",
            repo_root=str(self.repo), executor="codex", model="gpt-test",
            effort=None, prompt="review", read_only=True, result_kind="verifier",
        )
        # Trimmed >16 MiB tail starting directly at item.completed with no turn.started or turn.completed.
        trimmed_unclosed = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": pass_raw}})
        _, out1 = adapter.parse_output(req, trimmed_unclosed, None)
        self.assertIsNone(out1)

        # item.completed arriving after an earlier turn.completed without a second turn.completed.
        after_close_unclosed = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "t-unclosed"}),
            json.dumps({"type": "turn.started"}),
            json.dumps({"type": "turn.completed"}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": pass_raw}}),
        ])
        sid, out2 = adapter.parse_output(req, after_close_unclosed, None)
        self.assertEqual(sid, "t-unclosed")
        self.assertIsNone(out2)

        # Valid trimmed tail that closes with turn.completed succeeds.
        trimmed_closed = "\n".join([
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": pass_raw}}),
            json.dumps({"type": "turn.completed"}),
        ])
        _, out3 = adapter.parse_output(req, trimmed_closed, None)
        self.assertEqual(out3, pass_obj)

    def test_opencode_terminal_reset_on_tool_call_result_and_unhandled_events(self):
        """Regression for opencode-terminal-reset: unhandled/tool_call/tool_result/trailing reasoning clear stale pass."""
        cand = self.commit("src/oc_reset.py", "y = 1\n")
        pass_obj = {
            "role": "code-reviewer", "verdict": "pass", "findings": [],
            "checked_sha": cand, "evidence": ["src/oc_reset.py: verified callers and tests"],
            "unverified_items": [], "next_action": None,
        }
        pass_raw = json.dumps(pass_obj)
        oc = get_adapter("opencode")
        req = CliRequest(
            run_id="r-oc-reset", step_name="verify:code-reviewer:finder1",
            repo_root=str(self.repo), executor="opencode", model="opencode/test",
            effort=None, prompt="review", read_only=True, result_kind="verifier",
        )
        base_stop = [
            json.dumps({"type": "step_start", "sessionID": "s1"}),
            json.dumps({"type": "text", "sessionID": "s1", "part": {"messageID": "m1", "text": pass_raw}}),
            json.dumps({"type": "step_finish", "sessionID": "s1", "part": {"messageID": "m1", "reason": "stop"}}),
        ]
        trailing_breakers = {
            "tool_call": {"type": "tool_call", "sessionID": "s1", "part": {"tool": "bash"}},
            "tool_result": {"type": "tool_result", "sessionID": "s1", "part": {"output": "ok"}},
            "turn_failed": {"type": "turn.failed", "sessionID": "s1"},
            "post_stop_reasoning": {"type": "reasoning", "sessionID": "s1", "part": {"text": "reconsidering"}},
            "malformed_text": {"type": "text", "sessionID": "s1", "part": {"messageID": "m2"}},
            "unknown_type": {"type": "assistant", "sessionID": "s1", "text": "Review incomplete"},
            "sessionless_is_error": {"is_error": True, "result": pass_raw},
        }
        for name, trailing in trailing_breakers.items():
            with self.subTest(step_trailing=name):
                _, parsed = oc.parse_output(req, "\n".join([*base_stop, json.dumps(trailing)]), None)
                self.assertIsNone(parsed, f"{name} resurrected stale pass: {parsed}")

        # In-step reasoning BEFORE text and step_finish(stop) must still succeed.
        in_step_reasoning = "\n".join([
            json.dumps({"type": "step_start", "sessionID": "s1"}),
            json.dumps({"type": "reasoning", "sessionID": "s1", "part": {"text": "checking callers"}}),
            json.dumps({"type": "text", "sessionID": "s1", "part": {"messageID": "m1", "text": pass_raw}}),
            json.dumps({"type": "step_finish", "sessionID": "s1", "part": {"messageID": "m1", "reason": "stop"}}),
        ])
        _, ok_out = oc.parse_output(req, in_step_reasoning, None)
        self.assertEqual(ok_out, pass_obj)

        # Non-step-protocol trailing typed events must clear earlier pass.
        for name, trailing in (
            ("assistant", {"type": "assistant", "text": "Review incomplete"}),
            ("reasoning", {"type": "reasoning", "text": "not finished"}),
            ("malformed_text", {"type": "text", "part": {}}),
        ):
            with self.subTest(non_step_trailing=name):
                stream = "\n".join([json.dumps(pass_obj), json.dumps(trailing)])
                _, parsed = oc.parse_output(req, stream, None)
                self.assertIsNone(parsed, f"non-step {name} resurrected stale pass: {parsed}")

    def test_cross_adapter_error_envelope_rejected_and_legacy_helper_removed(self):
        """Regression for adapter-error-envelope: all four adapters reject is_error/status=error envelopes."""
        import omb_runner.adapters.base as adapter_base

        self.assertFalse(hasattr(adapter_base, "try_decode_json_dict"))
        cand = self.commit("src/err_env.py", "z = 1\n")
        pass_obj = {
            "role": "code-reviewer", "verdict": "pass", "findings": [],
            "checked_sha": cand, "evidence": ["src/err_env.py: verified callers and tests"],
            "unverified_items": [], "next_action": None,
        }
        pass_raw = json.dumps(pass_obj)
        envelopes = (
            ("is_error_dict", {"is_error": True, "result": pass_obj}),
            ("is_error_str", {"is_error": True, "result": pass_raw}),
            ("status_error_dict", {"status": "error", "result": pass_obj}),
            ("status_error_str", {"status": "error", "result": pass_raw}),
        )
        for executor in ("codex", "agy", "cursor", "opencode"):
            adapter = get_adapter(executor)
            req = CliRequest(
                run_id=f"r-err-{executor}", step_name="verify:code-reviewer:finder1",
                repo_root=str(self.repo), executor=executor,
                model="opencode/test" if executor == "opencode" else "test-model",
                effort=None, prompt="review", read_only=True, result_kind="verifier",
            )
            for name, env_obj in envelopes:
                with self.subTest(executor=executor, case=name):
                    _, parsed = adapter.parse_output(req, json.dumps(env_obj), None)
                    self.assertIsNone(parsed, f"{executor}/{name} accepted error envelope: {parsed}")

        # Codex -o last_message_path with error envelope must also return None.
        codex_last = self.state.parent / "codex-err-last.json"
        codex_last.write_text(json.dumps({"is_error": True, "result": pass_raw}), encoding="utf-8")
        codex_req = CliRequest(
            run_id="r-codex-err-file", step_name="verify:code-reviewer:finder1",
            repo_root=str(self.repo), executor="codex", model="gpt-test",
            effort=None, prompt="review", read_only=True, result_kind="verifier",
        )
        _, codex_out = get_adapter("codex").parse_output(codex_req, "", str(codex_last))
        self.assertIsNone(codex_out)

    def test_lone_utf16_surrogate_does_not_crash_merge_review_or_prompts(self):
        """Regression for surrogate-crash: JSON-escaped lone UTF-16 surrogates never raise UnicodeEncodeError."""
        from omb_runner.verifiers.code_review import (
            _finalize_bounded_prompt,
            _format_inline_finder_output,
            _format_inline_path_list,
            _format_inline_text_block,
        )
        from omb_runner.verifiers.common import _write_text_atomic
        from omb_runner.verifiers.merge_findings import _parse_location

        lone = "bad\ud800value"
        self.assertIsNone(_parse_location(f"{lone}:1"))

        snap_dir = self.state / "surrogate-snaps"
        snap_dir.mkdir(parents=True, exist_ok=True)
        _write_text_atomic(snap_dir / "atomic.txt", lone)
        self.assertEqual((snap_dir / "atomic.txt").read_text(encoding="utf-8"), "bad?value")

        path_line = _format_inline_path_list([lone], 4096)
        self.assertEqual(path_line.encode("utf-8").decode("utf-8"), path_line)
        finder_line = _format_inline_finder_output(
            "Finder 1", {"verdict": "fail", "findings": [f"SHOULD_FIX: {lone}"], "evidence": [lone]},
            snap_dir / "finder.json", 4096,
        )
        self.assertEqual(finder_line.encode("utf-8").decode("utf-8"), finder_line)
        block_text, _ = _format_inline_text_block("Header", lone * 40, snap_dir / "block.txt", 128, tag="TEST")
        self.assertEqual(block_text.encode("utf-8").decode("utf-8"), block_text)
        prompt = _finalize_bounded_prompt(
            [(f"role {lone}", False, None, None), (f"body {lone}" * 50, True, snap_dir / "sec.txt", lone * 50)],
            max_bytes=256, overflow_path=snap_dir / "overflow.txt",
        )
        self.assertEqual(prompt.encode("utf-8").decode("utf-8"), prompt)

        # End-to-end merge review with lone surrogate in FOLLOW_UP location and Finder finding blocks cleanly.
        cand = self.commit("src/surrogate_merge.py", "a = 1\n")
        good_ev = ["src/surrogate_merge.py: verified callers and tests completely"]
        bad_follow = (
            f"FOLLOW_UP: {lone}:1 | existing problem description | "
            "confirmed in base revision | no interaction with changed path | follow-up cleanup task"
        )

        def resp(step):
            if step == "finder1":
                return {
                    "verdict": "pass",
                    "findings": [bad_follow],
                    "evidence": [f"src/surrogate_merge.py: checked {lone} and callers"],
                }
            if step == "finder2":
                return {"verdict": "fail", "findings": [f"SHOULD_FIX [surrogate]: {lone}"], "evidence": good_ev}
            return {"verdict": "fail", "findings": [f"SHOULD_FIX [surrogate]: {lone}"], "evidence": good_ev}

        code, result = self.run_deep_review(cand, resp, check_reuse=False)
        self.assertEqual(code, 1, result)
        self.assertEqual(result["state"], "BLOCKED")
        report_path = self.state / "runs" / result["run_id"] / "reports" / "code-review-deep.md"
        self.assertTrue(report_path.is_file())
        self.assertIn("bad?value", report_path.read_text(encoding="utf-8"))

    def test_unified_finding_classification_across_stale_incomplete_and_enforced_paths(self):
        """Regression for finding-classification-policy: stale, incomplete, and synth-enforced paths classify identically."""
        from omb_runner.verifiers.merge_findings import collect_blocking_findings

        cand = self.commit("src/classify.py", "v = 1\n")
        wrong_sha = "1" * 40
        good_ev = ["src/classify.py: verified callers and tests completely"]
        valid_follow = (
            "FOLLOW_UP: .omb-runner.json:1 | duplicated legacy configuration field | "
            "verified unchanged in base revision | no callers touch this legacy field | remove deprecated field later"
        )
        problematic_items = [
            "FOLLOW_UP: no proof",
            "FOLLOW_UP: .omb-runner.json:1 | repeated text value | repeated text value | repeated text value | repeated text value",
            "NIT: trailing newline\n",
            "  NIT: leading whitespace",
            "",
            "   ",
            123,
        ]
        # Non-stale collect_blocking_findings must preserve every malformed/unproven item and drop valid NIT/FOLLOW_UP.
        fresh_finder = {
            "verdict": "pass",
            "checked_sha": cand,
            "findings": [*problematic_items, "NIT: clean single-line nit", valid_follow],
            "evidence": good_ev,
        }
        fresh_preserved = collect_blocking_findings({"finder1": fresh_finder}, expected_sha=cand)
        self.assertEqual(len(fresh_preserved), len(problematic_items), fresh_preserved)
        self.assertTrue(all(item.startswith("BLOCKER: finder1.") for item in fresh_preserved), fresh_preserved)
        self.assertFalse(any("clean single-line nit" in item for item in fresh_preserved))
        self.assertFalse(any("duplicated legacy configuration field" in item for item in fresh_preserved))

        # Stale collect_blocking_findings & enforce_merge_findings must match the same rule set.
        stale_finder = dict(fresh_finder, checked_sha=wrong_sha)
        stale_preserved = collect_blocking_findings({"finder1": stale_finder}, expected_sha=cand)
        self.assertEqual(len(stale_preserved), len(problematic_items), stale_preserved)
        self.assertTrue(all(f"(checked_sha={wrong_sha})" in item for item in stale_preserved), stale_preserved)

        synth = {"verdict": "pass", "checked_sha": cand, "findings": [], "evidence": good_ev, "unverified_items": []}
        good_f2 = {"verdict": "pass", "checked_sha": cand, "findings": [], "evidence": good_ev, "unverified_items": []}
        enforce_merge_findings(self.repo, self.base_sha, cand, {"finder1": stale_finder, "finder2": good_f2}, synth)
        self.assertEqual(synth["verdict"], "fail")
        for expected in stale_preserved:
            self.assertIn(expected, synth["findings"])

    def test_non_merge_gating_and_branch_review_use_canonical_git_paths_for_renames(self):
        """Regression for git-path-policy: non-merge gating and branch review share --no-renames path collection."""
        from omb_runner import push_gate

        self.assertIs(state_machine._git_name_only_paths, push_gate._git_name_only_paths)
        # Commit an initial tracked file plus a repo profile with a companion rule on its old path.
        old_file = self.repo / "src" / "legacy_mod.py"
        old_file.parent.mkdir(parents=True, exist_ok=True)
        old_file.write_text("\n".join(f"line_{i} = {i}" for i in range(40)) + "\n", encoding="utf-8")
        profile_path = self.repo / ".omb-runner.json"
        profile_data = json.loads(profile_path.read_text(encoding="utf-8"))
        profile_data["companion_path_rules"] = [
            {
                "name": "legacy-companion",
                "when_paths": ["src/legacy_mod.py"],
                "require_any_paths": ["docs/legacy_migration.md"],
                "scope": "gating",
                "enforcement": "block",
                "message": "touching legacy_mod.py requires updating docs/legacy_migration.md",
            }
        ]
        profile_path.write_text(json.dumps(profile_data, indent=2) + "\n", encoding="utf-8")
        self.git("add", "src/legacy_mod.py", ".omb-runner.json")
        self.git("commit", "-m", "add legacy_mod and companion rule")
        base_before_rename = self.git("rev-parse", "HEAD")

        # Pure git mv rename: without --no-renames, git diff --name-only only emits src/renamed_mod.py
        # and drops src/legacy_mod.py; canonical _policy_paths emits BOTH old and new paths.
        self.git("mv", "src/legacy_mod.py", "src/renamed_mod.py")
        self.git("commit", "-m", "rename legacy_mod to renamed_mod")

        canonical = state_machine._policy_paths(str(self.repo), base_before_rename)
        self.assertIn("src/legacy_mod.py", canonical)
        self.assertIn("src/renamed_mod.py", canonical)

        # Non-merge review run must see src/legacy_mod.py in branch_changed AND fail companion_paths in GATING.
        rc, res = self.runner(
            "review", "--repo", str(self.repo), "--base", base_before_rename,
            "--stage", "pr",
        )
        self.assertEqual(rc, 1, res)
        self.assertEqual(res["state"], "BLOCKED")
        self.assertIn("src/legacy_mod.py", res["verification_plan"]["changed_paths"])
        with store.connect(self.state / "runner.sqlite3") as conn:
            saved_run = store.load_run(conn, res["run_id"])
        self.assertIn("src/legacy_mod.py", saved_run["context"]["task_snapshot"]["read_paths"])
        companion_failures = [
            f for f in res["gate_summary"]["failures"]
            if f.get("gate") == "companion_paths" and f.get("rule") == "legacy-companion"
        ]
        self.assertTrue(companion_failures, res["gate_summary"]["failures"])

    def test_non_merge_capture_diff_bundle_uses_canonical_git_options_for_rename(self):
        """Regression for git-path-policy: non-merge _capture_diff_bundle shares collect_changed_paths and canonical diff flags."""
        old_file = self.repo / "src" / "rename_src.py"
        old_file.parent.mkdir(parents=True, exist_ok=True)
        old_file.write_text("\n".join(f"val_{i} = {i}" for i in range(40)) + "\n", encoding="utf-8")
        self.git("add", "src/rename_src.py")
        self.git("commit", "-m", "add rename_src")
        base_sha = self.git("rev-parse", "HEAD")

        self.git("mv", "src/rename_src.py", "src/rename_dst.py")
        self.git("commit", "-m", "pure rename")
        head_sha = self.git("rev-parse", "HEAD")

        cfg = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
        run = {
            "run_id": "run-non-merge-rename",
            "repo_root": str(self.repo),
            "base_sha": base_sha,
            "current_sha": head_sha,
            "context": {"task_snapshot": {"write_paths": []}},
        }
        run_dir = self.state / "runs" / run["run_id"]
        bundle = verifiers._capture_diff_bundle(cfg, run, {"use_jscpd": False}, run_dir, merge=False)
        self.assertIn("src/rename_src.py", bundle["changed_files"])
        self.assertIn("src/rename_dst.py", bundle["changed_files"])
        diff_body = Path(bundle["diff_path"]).read_text(encoding="utf-8")
        self.assertIn("diff --git a/src/rename_src.py b/src/rename_src.py", diff_body)
        self.assertIn("diff --git a/src/rename_dst.py b/src/rename_dst.py", diff_body)
        self.assertNotIn("rename from ", diff_body)

        # A failed Git command must not certify an empty review.
        bad_run = dict(run, base_sha="0" * 40)
        ctx = {}
        failed = verifiers.common.capture_review_diff(
            cfg, bad_run, ctx, {"role": "code-reviewer", "use_jscpd": False}, run_dir, merge=False,
        )
        self.assertIsNone(failed)
        review = ctx["verification_results"]["code-reviewer"]
        self.assertEqual(review["verdict"], "unverified")
        self.assertIn("diff_capture_failed", review["findings"][0])

    def test_surrogate_session_ids_and_incomplete_review_results_persist_to_sqlite(self):
        """Regression for surrogate-safety: lone UTF-16 surrogates in session IDs and incomplete reviews persist cleanly."""
        from omb_runner.adapters import AgyAdapter, CliRequest, CliResult, CodexAdapter, CursorAdapter, OpencodeAdapter
        from omb_runner.verifiers.code_review import _record_incomplete_deep_review
        from omb_runner.verifiers.common import _make_attempt_record

        req = CliRequest(
            run_id="run-surr", step_name="verify:code-reviewer:finder1", repo_root=str(self.repo),
            executor="agy", model="gemini-4-neon-xhigh", effort="xhigh", prompt="p", result_kind="verifier",
        )
        verdict_obj = {
            "role": "code-reviewer", "verdict": "pass", "findings": [],
            "checked_sha": self.base_sha, "evidence": ["ok"], "unverified_items": [], "next_action": None,
        }
        verdict_raw = json.dumps(verdict_obj)
        cases = [
            ("agy", AgyAdapter(), json.dumps({"conversation_id": "conv-\\ud800-1", "response": verdict_raw}).replace("\\\\ud800", "\\ud800")),
            ("codex", CodexAdapter(), "\n".join([
                '{"type":"thread.started","thread_id":"thr-\\ud800-2"}',
                json.dumps({"type": "turn.started"}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": verdict_raw}}),
                json.dumps({"type": "turn.completed"}),
            ])),
            ("cursor", CursorAdapter(), json.dumps({"session_id": "cur-\\ud800-3", "result": verdict_raw}).replace("\\\\ud800", "\\ud800")),
            ("opencode", OpencodeAdapter(), "\n".join([
                '{"type":"step_start","sessionID":"ses-\\ud800-4","part":{"messageID":"m1"}}',
                '{"type":"text","sessionID":"ses-\\ud800-4","part":{"messageID":"m1","text":' + json.dumps(verdict_raw) + '}}',
                '{"type":"step_finish","sessionID":"ses-\\ud800-4","part":{"messageID":"m1","reason":"stop"}}',
            ])),
        ]
        for name, adapter, raw_stdout in cases:
            with self.subTest(adapter=name):
                sid, parsed = adapter.parse_output(req, raw_stdout, None)
                self.assertIsNotNone(sid)
                self.assertEqual(sid.encode("utf-8").decode("utf-8"), sid)
                self.assertNotIn("\ud800", sid)
                self.assertIsNotNone(parsed)

        # Direct _make_attempt_record + _record_incomplete_deep_review with raw surrogates must commit to SQLite cleanly.
        cfg = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
        cand_meta = {"executor": "agy", "id": "agy-neon-xhigh", "model": "gemini-4-neon-xhigh", "quota_group": "google-primary"}
        raw_res = CliResult(
            status="ok", exit_code=0, session_id="raw-\ud800-sid",
            structured_output={"role": "code-reviewer", "verdict": "fail", "findings": ["SHOULD_FIX: raw\ud800finding"]},
            stdout_log_path="/tmp/out", stderr_log_path="/tmp/err", error_detail=None, retry_after_sec=None,
        )
        rec = _make_attempt_record("verify:code-reviewer:finder1", 1, cand_meta, 100, 101, raw_res)
        self.assertEqual(rec.cli_session_id, "raw-?-sid")

        def _advance_to_verifying(conn_obj, rid: str, init_ctx: dict, sha_val: str, ts_val: int) -> dict:
            for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING"):
                store.commit_step(conn_obj, rid, next_state=st, reason="test_setup", context=init_ctx, now=ts_val)
            return store.commit_step(
                conn_obj, rid, next_state="VERIFYING", reason="test_setup",
                context=init_ctx, current_sha=sha_val, now=ts_val,
            )

        run_id = "run-surrogate-sqlite"
        conn = store.connect(cfg.db_path)
        try:
            init_run = store.create_run(
                conn,
                run_id=run_id,
                plan_id="plan-surr",
                task_id="T-SURR",
                repo_root=str(self.repo),
                base_sha=self.base_sha,
                authorized=True,
                context={"task_snapshot": {}, "verification_results": {}},
                now=100,
            )
            saved = _advance_to_verifying(conn, run_id, init_run["context"], self.base_sha, 101)
            ctx = dict(saved["context"])
            _record_incomplete_deep_review(
                cfg,
                saved,
                ctx,
                "code-reviewer",
                {"finder1": {"verdict": "fail", "checked_sha": self.base_sha, "findings": ["SHOULD_FIX: bad\ud800item"], "evidence": ["ok"]}},
                failure_reasons=["review_status=incomplete: bad\ud800reason"],
                failed_unverified=["bad\ud800unverified"],
                status_lines=["finder1=completed"],
                next_action="fix\ud800next",
            )
            committed = store.commit_step(
                conn, run_id, next_state="BLOCKED", reason="surrogate_test",
                context=ctx, attempt_records=[rec], now=102,
            )
        finally:
            conn.close()
        stored_entry = committed["context"]["verification_results"]["code-reviewer"]
        self.assertIn("bad?reason", stored_entry["findings"][0])
        self.assertIn("bad?item", " ".join(stored_entry["findings"]))
        self.assertEqual(stored_entry["unverified_items"], ["bad?unverified"])
        self.assertEqual(stored_entry["next_action"], "fix?next")

    def test_verifier_selector_failed_and_parallel_retry_exhaustion_preserve_finder_findings(self):
        """Regression for incomplete-review-audit: verifier_selector_failed passes reason and parallel_specs exhaustion preserves findings."""
        cand = self.commit("src/audit_preserve.py", "z = 1\n")
        cfg = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
        deep_spec = {
            "role": "code-reviewer",
            "strategy": "code-review-deep",
            "read_only": True,
            "resources": [],
            "profile": None,
            "required": True,
            "selection": {"required_tools": ["repository", "shell"], "allowed_tiers": [3]},
            "review_base": self.base_sha,
        }
        finder1_done = {
            "role": "code-reviewer",
            "verdict": "fail",
            "checked_sha": cand,
            "findings": ["BLOCKER [auth]: missing permission check on audit_preserve.py:1"],
            "evidence": ["src/audit_preserve.py: inspected permission guard directly"],
            "unverified_items": [],
            "next_action": "add guard",
        }

        def _advance_to_verifying(conn_obj, rid: str, init_ctx: dict, sha_val: str, ts_val: int) -> dict:
            for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING"):
                store.commit_step(conn_obj, rid, next_state=st, reason="test_setup", context=init_ctx, now=ts_val)
            return store.commit_step(
                conn_obj, rid, next_state="VERIFYING", reason="test_setup",
                context=init_ctx, current_sha=sha_val, now=ts_val,
            )

        # Case A: resumed selection-based merge review hits verifier_selector_failed -> exact reason recorded, not exhausted candidates.
        run_a = "run-selector-failed-preserve"
        conn = store.connect(cfg.db_path)
        try:
            init_a = store.create_run(
                conn,
                run_id=run_a,
                plan_id="plan-sel",
                task_id="T-SEL",
                repo_root=str(self.repo),
                base_sha=self.base_sha,
                authorized=True,
                context={
                    "task_snapshot": {"task_id": "T-SEL", "verification": [], "goal": "review", "acceptance": ["check the diff"], "write_paths": [], "resources": []},
                    "verification_plan": {"stage": "merge", "changed_paths": ["src/audit_preserve.py"], "verification_specs": [deep_spec], "test_commands": []},
                    "verification_specs": [deep_spec],
                    "verification_roles": ["code-reviewer"],
                    "verification_results": {},
                    "verifier_substeps": {"code-reviewer": {"finders": {"finder1": finder1_done}}},
                    "merge_candidate": {"base_sha": self.base_sha, "head_sha": cand, "candidate_sha": cand, "merge_findings_version": state_machine.MERGE_FINDINGS_VERSION},
                    "policy_preflight": {"head": cand, "fingerprint": "fp", "passed": True},
                },
                now=200,
            )
            saved_a = _advance_to_verifying(conn, run_a, init_a["context"], cand, 200)
            with patch.object(state_machine, "_verification_preflight", return_value=None), \
                 patch.object(state_machine.integrations, "verifier_candidates", return_value=(1, None, "selector_down")):
                out_a = state_machine._handle_verifying(conn, cfg, saved_a, now_fn=lambda: 201)
            out_a_reason = store.list_transition_events(conn, run_a)[-1]["reason"]
        finally:
            conn.close()
        self.assertEqual(out_a["state"], "BLOCKED")
        self.assertEqual(out_a_reason, "verifier_selector_failed")
        entry_a = out_a["context"]["verification_results"]["code-reviewer"]
        self.assertIn("review_status=incomplete: verifier_selector_failed", entry_a["findings"])
        self.assertFalse(any("exhausted candidates" in f for f in entry_a["findings"]), entry_a["findings"])
        self.assertIn("verifier_selector_failed", entry_a["unverified_items"])
        self.assertTrue(any("missing permission check" in f for f in entry_a["findings"]), entry_a["findings"])
        rep_a = (self.state / "runs" / run_a / "reports" / "code-review-deep.md").read_text(encoding="utf-8")
        self.assertIn("blocked_reason=verifier_selector_failed", rep_a)
        self.assertIn("missing permission check", rep_a)

        # Case B: parallel_specs retry exhaustion (line 2548) preserves completed deep-review Finder findings.
        run_b = "run-parallel-retry-preserve"
        std_spec = {
            "role": "docs-auditor",
            "strategy": "standard",
            "read_only": True,
            "resources": [],
            "profile": "codex-sol-62",
            "required": True,
        }
        cand_std = {"id": "codex-sol-62", "executor": "codex", "model": "gpt-6.2-sol", "quota_group": "chatgpt-primary"}
        conn = store.connect(cfg.db_path)
        try:
            init_b = store.create_run(
                conn,
                run_id=run_b,
                plan_id="plan-par",
                task_id="T-PAR",
                repo_root=str(self.repo),
                base_sha=self.base_sha,
                authorized=True,
                context={
                    "task_snapshot": {"task_id": "T-PAR", "verification": [], "goal": "review", "acceptance": ["check the diff"], "write_paths": [], "resources": []},
                    "verification_plan": {"stage": "merge", "changed_paths": ["src/audit_preserve.py"], "verification_specs": [std_spec, deep_spec], "test_commands": []},
                    "verification_specs": [std_spec, deep_spec],
                    "verification_roles": ["docs-auditor", "code-reviewer"],
                    "verification_results": {},
                    "verifier_substeps": {"code-reviewer": {"finders": {"finder1": finder1_done}}},
                    "merge_candidate": {"base_sha": self.base_sha, "head_sha": cand, "candidate_sha": cand, "merge_findings_version": state_machine.MERGE_FINDINGS_VERSION},
                    "policy_preflight": {"head": cand, "fingerprint": "fp", "passed": True},
                },
                now=300,
            )
            saved_b = _advance_to_verifying(conn, run_b, init_b["context"], cand, 300)
            pick_calls = {"n": 0}

            def fake_pick(_ctx, spec_arg):
                pick_calls["n"] += 1
                return cand_std if (spec_arg["role"] == "docs-auditor" and pick_calls["n"] == 1) else None

            with patch.object(state_machine, "_verification_preflight", return_value=None), \
                 patch.object(state_machine.integrations, "verifier_candidates", return_value=(0, {"candidates": [cand_std]}, "")), \
                 patch.object(state_machine, "_pick_verifier_candidate", side_effect=fake_pick), \
                 patch.object(state_machine, "_run_verifier_once", return_value={"role": "docs-auditor"}), \
                 patch.object(state_machine, "_apply_verifier_outcomes", return_value=([], True)):
                out_b = state_machine._handle_verifying(conn, cfg, saved_b, now_fn=lambda: 301)
            out_b_reason = store.list_transition_events(conn, run_b)[-1]["reason"]
        finally:
            conn.close()
        self.assertEqual(out_b["state"], "BLOCKED")
        self.assertEqual(out_b_reason, "verifying_no_unblocked_candidates")
        entry_b = out_b["context"]["verification_results"]["code-reviewer"]
        self.assertIn("review_status=incomplete: verifying_no_unblocked_candidates", entry_b["findings"])
        self.assertIn("verifying_no_unblocked_candidates", entry_b["unverified_items"])
        self.assertTrue(any("missing permission check" in f for f in entry_b["findings"]), entry_b["findings"])
        rep_b = (self.state / "runs" / run_b / "reports" / "code-review-deep.md").read_text(encoding="utf-8")
        self.assertIn("blocked_reason=verifying_no_unblocked_candidates", rep_b)
        self.assertIn("missing permission check", rep_b)

    def test_specialized_verifier_exhaustion_preserves_pending_deep_review_finder_findings(self):
        """Regression for incomplete-review-audit: serial & parallel specialized exhaustion preserve pending deep-review Finder findings."""
        cand = self.commit("src/spec_sibling_preserve.py", "k = 1\n")
        wrong_sha = "2" * 40
        cfg_serial = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3", max_parallel_verifiers=1)
        cfg_parallel = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3", max_parallel_verifiers=3)
        deep_spec = {
            "role": "code-reviewer",
            "strategy": "code-review-deep",
            "read_only": True,
            "resources": [],
            "profile": None,
            "required": True,
            "review_base": self.base_sha,
        }
        finder1_stale = {
            "role": "code-reviewer",
            "verdict": "fail",
            "checked_sha": wrong_sha,
            "findings": ["BLOCKER [auth]: stale finder1 blocking defect on spec_sibling_preserve.py:1"],
            "evidence": ["unrelated_only.py: checked unrelated file only"],
            "unverified_items": ["src/spec_sibling_preserve.py: skipped check"],
            "next_action": "fix defect",
        }

        def _advance_to_verifying(conn_obj, rid: str, init_ctx: dict, sha_val: str, ts_val: int) -> dict:
            for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING"):
                store.commit_step(conn_obj, rid, next_state=st, reason="test_setup", context=init_ctx, now=ts_val)
            return store.commit_step(
                conn_obj, rid, next_state="VERIFYING", reason="test_setup",
                context=init_ctx, current_sha=sha_val, now=ts_val,
            )

        # Case 1: Serial specialized sibling (code-test-isolated before code-reviewer) exhausts candidates -> preserves pending code-reviewer.
        serial_test_spec = {
            "role": "code-tester",
            "strategy": "code-test-isolated",
            "read_only": True,
            "resources": [],
            "profile": "codex-sol-62",
            "required": True,
        }
        run_1 = "run-serial-spec-sibling-preserve"
        conn = store.connect(cfg_serial.db_path)
        try:
            init_1 = store.create_run(
                conn, run_id=run_1, plan_id="plan-s1", task_id="T-S1",
                repo_root=str(self.repo), base_sha=self.base_sha, authorized=True,
                context={
                    "task_snapshot": {"task_id": "T-S1", "verification": [], "goal": "review", "acceptance": ["check the diff"], "write_paths": [], "resources": []},
                    "verification_plan": {"stage": "merge", "changed_paths": ["src/spec_sibling_preserve.py"], "verification_specs": [serial_test_spec, deep_spec], "test_commands": []},
                    "verification_specs": [serial_test_spec, deep_spec],
                    "verification_roles": ["code-tester", "code-reviewer"],
                    "verification_results": {},
                    "verifier_substeps": {"code-reviewer": {"finders": {"finder1": finder1_stale}}},
                    "merge_candidate": {"base_sha": self.base_sha, "head_sha": cand, "candidate_sha": cand, "merge_findings_version": state_machine.MERGE_FINDINGS_VERSION},
                    "policy_preflight": {"head": cand, "fingerprint": "fp", "passed": True},
                },
                now=400,
            )
            saved_1 = _advance_to_verifying(conn, run_1, init_1["context"], cand, 400)
            with patch.object(state_machine, "_verification_preflight", return_value=None), \
                 patch.object(state_machine.verifiers, "run_specialized_verifier", return_value=([], "no_candidate", None)):
                out_1 = state_machine._handle_verifying(conn, cfg_serial, saved_1, now_fn=lambda: 401)
            out_1_reason = store.list_transition_events(conn, run_1)[-1]["reason"]
        finally:
            conn.close()
        self.assertEqual(out_1["state"], "BLOCKED")
        self.assertEqual(out_1_reason, "verifying_no_unblocked_candidates")
        entry_1 = out_1["context"]["verification_results"]["code-reviewer"]
        self.assertIn("review_status=incomplete: verifying_no_unblocked_candidates", entry_1["findings"])
        self.assertIn("verifying_no_unblocked_candidates", entry_1["unverified_items"])
        self.assertTrue(any("stale finder1 blocking defect" in f and f"checked_sha={wrong_sha}" in f for f in entry_1["findings"]), entry_1["findings"])
        self.assertTrue(any("missing or stale review" in f and f"checked_sha={wrong_sha}" in f for f in entry_1["findings"]), entry_1["findings"])
        self.assertIn("src/spec_sibling_preserve.py: skipped check", entry_1["unverified_items"])
        rep_1 = (self.state / "runs" / run_1 / "reports" / "code-review-deep.md").read_text(encoding="utf-8")
        self.assertIn("blocked_reason=verifying_no_unblocked_candidates", rep_1)
        self.assertIn("stale finder1 blocking defect", rep_1)

        # Case 2: Serial code-reviewer itself exhausting candidates keeps specific finder2 exhausted-candidates message.
        run_2 = "run-serial-self-deep-preserve"
        conn = store.connect(cfg_serial.db_path)
        try:
            init_2 = store.create_run(
                conn, run_id=run_2, plan_id="plan-s2", task_id="T-S2",
                repo_root=str(self.repo), base_sha=self.base_sha, authorized=True,
                context={
                    "task_snapshot": {"task_id": "T-S2", "verification": [], "goal": "review", "acceptance": ["check the diff"], "write_paths": [], "resources": []},
                    "verification_plan": {"stage": "merge", "changed_paths": ["src/spec_sibling_preserve.py"], "verification_specs": [deep_spec], "test_commands": []},
                    "verification_specs": [deep_spec],
                    "verification_roles": ["code-reviewer"],
                    "verification_results": {},
                    "verifier_substeps": {"code-reviewer": {"finders": {"finder1": finder1_stale}}},
                    "merge_candidate": {"base_sha": self.base_sha, "head_sha": cand, "candidate_sha": cand, "merge_findings_version": state_machine.MERGE_FINDINGS_VERSION},
                    "policy_preflight": {"head": cand, "fingerprint": "fp", "passed": True},
                },
                now=410,
            )
            saved_2 = _advance_to_verifying(conn, run_2, init_2["context"], cand, 410)
            with patch.object(state_machine, "_verification_preflight", return_value=None), \
                 patch.object(state_machine.verifiers, "run_specialized_verifier", return_value=([], "no_candidate", None)):
                out_2 = state_machine._handle_verifying(conn, cfg_serial, saved_2, now_fn=lambda: 411)
        finally:
            conn.close()
        self.assertEqual(out_2["state"], "BLOCKED")
        entry_2 = out_2["context"]["verification_results"]["code-reviewer"]
        self.assertIn("review_status=incomplete: finder2 exhausted candidates", entry_2["findings"])
        self.assertNotIn("verifying_no_unblocked_candidates", entry_2["unverified_items"])

        # Case 3: Parallel specialized siblings exhausting candidates preserve a non-parallel pending code-review-deep sibling.
        test_spec = {
            "role": "code-tester",
            "strategy": "code-test-isolated",
            "read_only": True,
            "resources": [],
            "profile": "codex-sol-62",
            "required": True,
        }
        docs_spec = {
            "role": "egm-docs-auditor",
            "strategy": "egm-docs",
            "read_only": True,
            "resources": [],
            "profile": "codex-sol-62",
            "required": True,
        }
        res_deep_spec = dict(deep_spec, resources=["repo:deep-review"])
        finder1_missing_ev = dict(finder1_stale, checked_sha=cand)
        run_3 = "run-parallel-spec-sibling-preserve"
        conn = store.connect(cfg_parallel.db_path)
        try:
            init_3 = store.create_run(
                conn, run_id=run_3, plan_id="plan-s3", task_id="T-S3",
                repo_root=str(self.repo), base_sha=self.base_sha, authorized=True,
                context={
                    "task_snapshot": {"task_id": "T-S3", "verification": [], "goal": "review", "acceptance": ["check the diff"], "write_paths": [], "resources": []},
                    "verification_plan": {"stage": "merge", "changed_paths": ["src/spec_sibling_preserve.py"], "verification_specs": [test_spec, docs_spec, res_deep_spec], "test_commands": []},
                    "verification_specs": [test_spec, docs_spec, res_deep_spec],
                    "verification_roles": ["code-tester", "egm-docs-auditor", "code-reviewer"],
                    "verification_results": {},
                    "verifier_substeps": {"code-reviewer": {"finders": {"finder1": finder1_missing_ev}}},
                    "merge_candidate": {"base_sha": self.base_sha, "head_sha": cand, "candidate_sha": cand, "merge_findings_version": state_machine.MERGE_FINDINGS_VERSION},
                    "policy_preflight": {"head": cand, "fingerprint": "fp", "passed": True},
                },
                now=420,
            )
            saved_3 = _advance_to_verifying(conn, run_3, init_3["context"], cand, 420)
            with patch.object(state_machine, "_verification_preflight", return_value=None), \
                 patch.object(state_machine.verifiers, "run_specialized_verifier", return_value=([], "no_candidate", None)):
                out_3 = state_machine._handle_verifying(conn, cfg_parallel, saved_3, now_fn=lambda: 421)
            out_3_reason = store.list_transition_events(conn, run_3)[-1]["reason"]
        finally:
            conn.close()
        self.assertEqual(out_3["state"], "BLOCKED")
        self.assertEqual(out_3_reason, "verifying_no_unblocked_candidates")
        entry_3 = out_3["context"]["verification_results"]["code-reviewer"]
        self.assertIn("review_status=incomplete: verifying_no_unblocked_candidates", entry_3["findings"])
        self.assertTrue(any("stale finder1 blocking defect" in f for f in entry_3["findings"]), entry_3["findings"])
        self.assertTrue(any("missing grounded evidence for src/spec_sibling_preserve.py" in f for f in entry_3["findings"]), entry_3["findings"])
        rep_3 = (self.state / "runs" / run_3 / "reports" / "code-review-deep.md").read_text(encoding="utf-8")
        self.assertIn("blocked_reason=verifying_no_unblocked_candidates", rep_3)
        self.assertIn("stale finder1 blocking defect", rep_3)

    def test_store_centralizes_surrogate_sanitization_across_sqlite_writes(self):
        """Regression for surrogate-policy-owner: store.py sanitizes lone UTF-16 surrogates across all SQLite writes."""
        lone = "bad\ud800path\udfff"
        cfg = RunnerConfig(state_dir=self.state, db_path=self.state / "r-store-surrogate.sqlite3")
        conn = store.connect(cfg.db_path)
        try:
            store.register_work_item(
                conn,
                work_item_id="wi-surr-\ud800",
                project_id="proj-\ud800",
                title="제목-\ud800",
                acceptance=["기준-\ud800"],
                now=100,
            )
            created = store.create_run(
                conn,
                run_id="run-surr-\ud800",
                plan_id="plan-\ud800",
                task_id="task-\ud800",
                repo_root=str(self.repo),
                base_sha=self.base_sha,
                context={
                    "task_snapshot": {"task_id": "task-\ud800", "goal": lone, "verification": []},
                    "verification_plan": {"stage": "merge", "changed_paths": [lone], "verification_specs": []},
                    "verification_plan_error": f"validate_policy failed: {lone}",
                },
                work_item_id="wi-surr-\ud800",
                authorized=True,
                now=100,
            )
            self.assertNotIn("\ud800", created["run_id"])
            self.assertEqual(created["context"]["verification_plan_error"], "validate_policy failed: bad?path?")
            self.assertEqual(created["context"]["verification_plan"]["changed_paths"][0], "bad?path?")

            # _serialize_result_json must not raise UnicodeEncodeError on lone surrogates (normal + >64 KiB truncated).
            small_json = store._serialize_result_json({"note": lone, "k\ud800": "v\udfff"})
            self.assertIsNotNone(small_json)
            small_json.encode("utf-8")
            huge_json = store._serialize_result_json({"big\ud800": lone * 20000})
            self.assertIsNotNone(huge_json)
            huge_json.encode("utf-8")
            self.assertTrue(json.loads(huge_json)["truncated"])

            rec = store.AttemptRecord(
                step_name="verify:code-reviewer:finder1",
                attempt=1,
                status="ok",
                started_at=100,
                finished_at=101,
                executor="opencode",
                profile_id="prof-\ud800",
                model="model-\ud800",
                quota_group="qg-\ud800",
                cli_session_id=f"ses-{lone}",
                exit_code=0,
                stdout_log_path=f"/tmp/{lone}.out",
                stderr_log_path=f"/tmp/{lone}.err",
                result_json={"verdict": "fail", "findings": [f"SHOULD_FIX: {lone}"]},
                evidence_sha256="abc-\ud800",
            )
            blocked = store.commit_step(
                conn,
                created["run_id"],
                next_state="BLOCKED",
                reason=f"policy_failed:{lone}",
                context={
                    **created["context"],
                    "verification_plan_error": f"validate_policy: {lone}",
                    "gating_error": f"gating_failed: {lone}",
                },
                spec_grant={"note": lone},
                attempt_record=rec,
                pause_reason=f"pause:{lone}",
                now=101,
            )
            self.assertEqual(blocked["state"], "BLOCKED")
            attempts = store.list_step_attempts(conn, created["run_id"])
            self.assertEqual(len(attempts), 1)
            self.assertEqual(attempts[0]["cli_session_id"], "ses-bad?path?")
            self.assertEqual(attempts[0]["result"]["findings"][0], "SHOULD_FIX: bad?path?")
            events = store.list_transition_events(conn, created["run_id"])
            self.assertEqual(events[-1]["reason"], "policy_failed:bad?path?")

            ok, conflicts = store.acquire_leases(
                conn,
                run_id=created["run_id"],
                owner_step=f"step:{lone}",
                resource_keys=[f"write:{lone}"],
                now=102,
            )
            self.assertTrue(ok)
            self.assertEqual(conflicts, [])
            self.assertEqual(store.release_resource_keys(conn, created["run_id"], [f"write:{lone}"]), 1)
        finally:
            conn.close()

    def test_opencode_read_review_progress_matches_parse_output_reset_error_and_surrogate_policy(self):
        """Regression for opencode-parser-divergence: read_review_progress shares reset, error-envelope, and surrogate rules."""
        from omb_runner.adapters.opencode import read_review_progress

        sha = "a" * 40
        valid_report = {
            "role": "docs-auditor",
            "verdict": "fail",
            "findings": ["[Major] stale doc \ud800"],
            "checked_sha": sha,
            "evidence": ["checked guide.md \udfff"],
            "unverified_items": [],
            "next_action": None,
        }

        def _write_events(name: str, lines: list[dict | str]) -> Path:
            self.state.mkdir(parents=True, exist_ok=True)
            p = self.state / name
            raw = "\n".join(line if isinstance(line, str) else json.dumps(line) for line in lines) + "\n"
            p.write_text(raw, encoding="utf-8")
            return p

        # Positive control: valid stop + trailing background_wait stays current and sanitizes lone surrogates.
        good_events = [
            {"type": "step_start", "sessionID": "ses-parent-\ud800"},
            {
                "type": "tool_use",
                "sessionID": "ses-parent-\ud800",
                "part": {
                    "tool": "subagent",
                    "state": {
                        "status": "completed",
                        "input": {"description": "audit \ud800"},
                        "metadata": {"metadata": {"sessionID": "child-\ud800"}},
                    },
                },
            },
            {"type": "text", "sessionID": "ses-parent-\ud800", "part": {"messageID": "m1", "text": json.dumps(valid_report)}},
            {"type": "step_finish", "sessionID": "ses-parent-\ud800", "timestamp": 1234, "part": {"messageID": "m1", "reason": "stop"}},
            {
                "type": "background_wait",
                "sessionID": "ses-parent-\ud800",
                "jobs": [{"id": "child-\ud800", "title": "audit \ud800", "kind": "subagent"}],
            },
        ]
        good = read_review_progress(_write_events("oc-progress-good.jsonl", good_events))
        self.assertTrue(good.report_is_current)
        self.assertEqual(good.report_timestamp, 1234)
        self.assertIsNotNone(good.session_id)
        good.session_id.encode("utf-8")
        json.dumps(good.report, ensure_ascii=False).encode("utf-8")
        self.assertEqual(good.session_id, "ses-parent-?")
        self.assertEqual(good.report["findings"][0], "[Major] stale doc ?")
        self.assertTrue(all(k.encode("utf-8") and v.encode("utf-8") for k, v in good.waiting_jobs.items()))
        self.assertTrue(all(k.encode("utf-8") and v.encode("utf-8") for k, v in good.launched_jobs.items()))

        # All reset/error/post-stop/sessionless events after a stop must invalidate report_is_current.
        base_stop = [
            {"type": "step_start", "sessionID": "ses-p"},
            {"type": "text", "sessionID": "ses-p", "part": {"messageID": "m1", "text": json.dumps({**valid_report, "findings": ["[Major] doc"]})}},
            {"type": "step_finish", "sessionID": "ses-p", "timestamp": 555, "part": {"messageID": "m1", "reason": "stop"}},
        ]
        invalidators = [
            ("tool_call", {"type": "tool_call", "sessionID": "ses-p"}),
            ("tool_result", {"type": "tool_result", "sessionID": "ses-p"}),
            ("tool", {"type": "tool", "sessionID": "ses-p"}),
            ("turn.failed", {"type": "turn.failed", "sessionID": "ses-p"}),
            ("is_error_envelope", {"type": "custom", "sessionID": "ses-p", "is_error": True}),
            ("status_error", {"type": "custom", "sessionID": "ses-p", "status": "error"}),
            ("sessionless_error", {"type": "error", "message": "boom"}),
            ("sessionless_retry", {"type": "retry", "message": "429"}),
            ("sessionless_error_envelope", {"is_error": True, "message": "fatal"}),
            ("trailing_unknown_event", {"type": "post_stop_meta", "sessionID": "ses-p"}),
            ("trailing_non_json", "not-json-garbage"),
        ]
        for label, tail_event in invalidators:
            with self.subTest(case=label):
                prog = read_review_progress(_write_events(f"oc-progress-{label}.jsonl", [*base_stop, tail_event]))
                self.assertFalse(prog.report_is_current, f"{label} should clear report_is_current")

        # Error envelope inside text chunks must not become a current report.
        err_report = read_review_progress(_write_events("oc-progress-err-body.jsonl", [
            {"type": "step_start", "sessionID": "ses-p"},
            {"type": "text", "sessionID": "ses-p", "part": {"messageID": "m1", "text": json.dumps({"is_error": True, "message": "fail"})}},
            {"type": "step_finish", "sessionID": "ses-p", "part": {"messageID": "m1", "reason": "stop"}},
        ]))
        self.assertFalse(err_report.report_is_current)
        self.assertIsNone(err_report.report)

    def test_push_gate_uses_canonical_git_diff_flags_for_rename_and_submodule(self):
        """Regression for git-path-policy: verify_push and _git_modified_or_deleted_paths use canonical Git diff flags."""
        from omb_runner import push_gate

        def _run_git(cwd: Path, *args: str) -> str:
            return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sub_repo = root / "submod"
            sub_repo.mkdir()
            _run_git(sub_repo, "init", "-b", "main")
            _run_git(sub_repo, "config", "user.email", "test@example.com")
            _run_git(sub_repo, "config", "user.name", "Test")
            (sub_repo / "s.txt").write_text("v1\n", encoding="utf-8")
            _run_git(sub_repo, "add", "s.txt")
            _run_git(sub_repo, "commit", "-m", "sub v1")

            main_repo = root / "repo"
            main_repo.mkdir()
            _run_git(main_repo, "init", "-b", "main")
            _run_git(main_repo, "config", "user.email", "test@example.com")
            _run_git(main_repo, "config", "user.name", "Test")
            (main_repo / "specs").mkdir()
            (main_repo / "specs" / "old.md").write_text("identical content for 100% rename detection\n" * 5, encoding="utf-8")
            (main_repo / ".omb-runner.json").write_text(
                json.dumps({
                    "branch_base_ref": "main",
                    "invariant_rules": [
                        {
                            "name": "old-spec-guard",
                            "scope": "push",
                            "severity": "block",
                            "when_paths": ["specs/old.md"],
                            "commands": ["exit 1"],
                        },
                        {
                            "name": "submod-guard",
                            "scope": "push",
                            "severity": "block",
                            "when_paths": ["vendor/sub"],
                            "commands": ["exit 1"],
                        },
                    ],
                }),
                encoding="utf-8",
            )
            _run_git(main_repo, "add", "specs/old.md", ".omb-runner.json")
            _run_git(main_repo, "-c", "protocol.file.allow=always", "submodule", "add", str(sub_repo), "vendor/sub")
            _run_git(main_repo, "config", "-f", ".gitmodules", "submodule.vendor/sub.ignore", "all")
            _run_git(main_repo, "add", ".gitmodules")
            _run_git(main_repo, "commit", "-m", "base")
            base_sha = _run_git(main_repo, "rev-parse", "HEAD")

            # Commit 1: pure git mv rename of specs/old.md -> specs/new.md
            _run_git(main_repo, "mv", "specs/old.md", "specs/new.md")
            _run_git(main_repo, "commit", "-m", "rename spec")

            # Commit 2: advance ignored submodule pointer (ignore=all)
            (sub_repo / "s.txt").write_text("v2\n", encoding="utf-8")
            _run_git(sub_repo, "add", "s.txt")
            _run_git(sub_repo, "commit", "-m", "sub v2")
            _run_git(main_repo / "vendor" / "sub", "fetch", "origin")
            _run_git(main_repo / "vendor" / "sub", "checkout", "-q", _run_git(sub_repo, "rev-parse", "HEAD"))
            _run_git(main_repo, "add", "-f", "vendor/sub")
            _run_git(main_repo, "commit", "-m", "bump submod")
            head_sha = _run_git(main_repo, "rev-parse", "HEAD")

            # _git_modified_or_deleted_paths must retain both renamed-away specs/old.md and ignored submodule vendor/sub.
            mod_del = push_gate._git_modified_or_deleted_paths(main_repo, base_sha, head_sha)
            self.assertIn("specs/old.md", mod_del)
            self.assertIn("vendor/sub", mod_del)

            # verify_push must see both specs/old.md and vendor/sub and trigger both push-scope invariants.
            cfg = RunnerConfig(state_dir=root / "state", db_path=root / "state" / "r.sqlite3")
            conn = store.connect(cfg.db_path)
            try:
                created = store.create_run(
                    conn,
                    run_id="run-push-canonical",
                    plan_id="p",
                    task_id="T",
                    repo_root=str(main_repo),
                    base_sha=base_sha,
                    context={"task_snapshot": {"task_id": "T", "verification": []},
                             "gate_summary": {"checks": {"repo_status": {"head": head_sha, "dirty": False}}}},
                    authorized=True,
                    now=100,
                )
                ctx = created["context"]
                store.commit_step(conn, "run-push-canonical", next_state="PLAN_VALIDATED", reason="ok", context=ctx, now=101)
                store.commit_step(conn, "run-push-canonical", next_state="MODEL_SELECTED", reason="ok", context=ctx, now=102)
                store.commit_step(conn, "run-push-canonical", next_state="VERIFYING", reason="ok", context=ctx, current_sha=head_sha, now=103)
                store.commit_step(conn, "run-push-canonical", next_state="GATING", reason="ok", context=ctx, current_sha=head_sha, now=104)
                store.commit_step(conn, "run-push-canonical", next_state="DONE", reason="ok", context=ctx, current_sha=head_sha, now=105)

                res = push_gate.verify_push(conn, cfg, repo_root=str(main_repo), sha=head_sha, base_ref=base_sha)
            finally:
                conn.close()
            self.assertFalse(res["passed"])
            triggered_names = {item.get("rule") or item.get("name") for item in res.get("invariant_results", [])}
            self.assertIn("old-spec-guard", triggered_names)
            self.assertIn("submod-guard", triggered_names)

    def test_code_test_isolated_bounds_prompt_under_max_cli_prompt_bytes_on_1200_files(self):
        """Regression for cli-prompt-bounds: code-test-isolated shares common prompt-bounding and stays <= 96 KiB on 1,200-file diffs."""
        from omb_runner.verifiers.common import MAX_CLI_PROMPT_BYTES as COMMON_MAX_CLI_PROMPT_BYTES

        self.assertEqual(MAX_CLI_PROMPT_BYTES, COMMON_MAX_CLI_PROMPT_BYTES)
        many_files = [f"pkg/module_{i:04d}/very_long_component_filename_for_stress_test_{i:04d}.py" for i in range(1200)]
        huge_diff_stat = "\n".join(f" {p} | 10 ++++++++++" for p in many_files)
        cfg = RunnerConfig(state_dir=self.state, db_path=self.state / "r-code-test-bound.sqlite3")
        run_id = "run-code-test-1200"
        run_dir = cfg.state_dir / "runs" / run_id
        logs_dir = run_dir / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        cf_path = logs_dir / "code-review-changed-files.json"
        ds_path = logs_dir / "code-review-diff-stat.txt"
        diff_path = logs_dir / "code-review-diff.patch"
        cf_path.write_text(json.dumps(many_files), encoding="utf-8")
        ds_path.write_text(huge_diff_stat + "\n", encoding="utf-8")
        diff_path.write_text("diff --git a/a.py b/a.py\n+x\n", encoding="utf-8")

        fake_bundle = {
            "diff_path": str(diff_path),
            "inline_excerpt": "+x\n" * 5000,
            "changed_files": many_files,
            "diff_stat": huge_diff_stat,
            "changed_files_path": str(cf_path),
            "diff_stat_path": str(ds_path),
            "truncation_banner": f"[WARNING: INLINE DIFF TRUNCATED — changed_files file: {cf_path}; diff_stat file: {ds_path}]",
            "total_chars": 200000,
            "file_truncated": False,
            "inline_truncated": True,
            "jscpd_summary": None,
            "jscpd_note": None,
        }
        run = {
            "run_id": run_id,
            "task_id": "T-1200",
            "repo_root": str(self.repo),
            "base_sha": self.base_sha,
            "current_sha": self.base_sha,
        }
        ctx = {
            "task_snapshot": {
                "task_id": "T-1200",
                "goal": "목표 " + ("대용량 테스트 목표 설명 " * 600),
                "acceptance": [f"기준 {i}: " + ("상세 수용 기준 " * 50) for i in range(40)],
                "write_paths": many_files,
                "verification": ["python3 -m unittest discover -s runner/test -p test_merge_policy_gate.py"],
            },
            "verification_results": {},
        }
        spec = {"role": "code-tester", "strategy": "code-test-isolated", "test_paths": ["runner/test/**"]}
        cand = {"id": "agy-neon-high", "executor": "agy", "model": "gemini-4-neon-high", "quota_group": "google-primary"}
        captured_prompts: list[str] = []

        def fake_tester_cli(_cfg, _run, _wt, _step, _cand, prompt, _att, _now_fn):
            captured_prompts.append(prompt)
            return 100, 101, CliResult(
                status="ok",
                exit_code=0,
                session_id="ses-ct",
                structured_output={
                    "role": "code-tester",
                    "verdict": "pass",
                    "findings": [],
                    "checked_sha": self.base_sha,
                    "evidence": ["ok"],
                    "unverified_items": [],
                    "next_action": None,
                },
                stdout_log_path=str(logs_dir / "ct.out"),
                stderr_log_path=str(logs_dir / "ct.err"),
                error_detail=None,
                retry_after_sec=None,
            )

        def fake_command(*args, log_path, **kwargs):
            log_path.write_text("Ran 1 test in 0.01s\n\nOK\n", encoding="utf-8")
            return 0, False

        with (patch.object(verifiers, "_capture_diff_bundle", return_value=fake_bundle),
              patch.object(verifiers, "_run_isolated_tester_cli", side_effect=fake_tester_cli),
              patch.object(verifiers.integrations, "run_verification_command", side_effect=fake_command)):
            _, outcome, _ = verifiers._run_code_test_isolated(
                None,
                cfg,
                run,
                ctx,
                spec,
                pick_candidate_fn=lambda _c, _s: cand,
                next_attempt_fn=lambda _conn, _rid, _step: 1,
                now_fn=lambda: 100,
            )

        self.assertEqual(outcome, "done")
        self.assertEqual(len(captured_prompts), 1)
        prompt = captured_prompts[0]
        self.assertLessEqual(len(prompt.encode("utf-8")), COMMON_MAX_CLI_PROMPT_BYTES)
        self.assertIn(str(cf_path), prompt)
        self.assertIn(str(ds_path), prompt)
        logs_dir = verifiers.report_directory(run_dir, run, spec) / "logs"
        self.assertTrue((logs_dir / "code-test-attempt-1-write-paths.json").is_file())
        self.assertTrue((logs_dir / "code-test-attempt-1-goal.txt").is_file())

    def test_opencode_read_review_progress_ignores_blank_and_whitespace_lines(self):
        """Regression for opencode-parser-parity: blank/whitespace lines must not wipe confirmed stop or waiting_jobs."""
        from omb_runner.adapters.opencode import read_review_progress

        sha = "b" * 40
        valid_report = {
            "role": "docs-auditor",
            "verdict": "fail",
            "findings": ["[Major] stale section"],
            "checked_sha": sha,
            "evidence": ["checked guide.md"],
            "unverified_items": [],
            "next_action": None,
        }
        self.state.mkdir(parents=True, exist_ok=True)
        path = self.state / "oc-progress-blank-lines.jsonl"
        lines = [
            "",
            "   ",
            json.dumps({"type": "step_start", "sessionID": "ses-blank"}),
            json.dumps({"type": "text", "sessionID": "ses-blank", "part": {"messageID": "m1", "text": json.dumps(valid_report)}}),
            json.dumps({"type": "step_finish", "sessionID": "ses-blank", "timestamp": 777, "part": {"messageID": "m1", "reason": "stop"}}),
            "",
            "\t  ",
            json.dumps({
                "type": "background_wait",
                "sessionID": "ses-blank",
                "jobs": [{"id": "child-1", "title": "lens", "kind": "subagent"}],
            }),
            "",
            "   ",
        ]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        prog = read_review_progress(path)
        self.assertTrue(prog.report_is_current)
        self.assertEqual(prog.report_timestamp, 777)
        self.assertEqual(prog.report, valid_report)
        self.assertIn("child-1", prog.waiting_jobs)

    def test_format_inline_path_list_offloads_single_oversized_item_and_avoids_literal_false_positive(self):
        """Regression for prompt-offload-policy: single clipped item writes snapshot & pointer; literal '생략' does not false-trigger."""
        from omb_runner.verifiers.common import _format_inline_path_list

        self.state.mkdir(parents=True, exist_ok=True)
        oversized = "python3 -c '" + ("x" * 2000) + "'"
        snap_big = self.state / "single-oversized.json"
        rendered_big = _format_inline_path_list([oversized], 256, snap_big, write_snapshot=True)
        self.assertIn("항목 일부 잘림", rendered_big)
        self.assertIn(str(snap_big), rendered_big)
        self.assertTrue(snap_big.is_file())
        self.assertEqual(json.loads(snap_big.read_text(encoding="utf-8")), [oversized])

        # Path literally containing "생략" that fits within max_bytes must NOT trigger snapshot write or truncation notice.
        literal_item = "docs/생략-가이드.md"
        snap_literal = self.state / "literal-omitted-word.json"
        rendered_literal = _format_inline_path_list([literal_item], 1024, snap_literal, write_snapshot=True)
        self.assertEqual(rendered_literal, json.dumps([literal_item], ensure_ascii=False))
        self.assertFalse(snap_literal.exists())

    def test_code_test_isolated_offloads_single_oversized_command_snapshot(self):
        """Regression for prompt-offload-policy: single oversized verification command in code-test-isolated writes commands snapshot."""
        from types import SimpleNamespace

        oversized_cmd = "python3 -B -c '" + ("print(1); " * 700) + "'"
        cfg = RunnerConfig(state_dir=self.state, db_path=self.state / "r-code-test-single-cmd.sqlite3")
        run_id = "run-code-test-single-cmd"
        logs_dir = cfg.state_dir / "runs" / run_id / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        cf_path = logs_dir / "code-review-changed-files.json"
        ds_path = logs_dir / "code-review-diff-stat.txt"
        diff_path = logs_dir / "code-review-diff.patch"
        cf_path.write_text(json.dumps(["a.py"]), encoding="utf-8")
        ds_path.write_text(" a.py | 1 +\n", encoding="utf-8")
        diff_path.write_text("diff --git a/a.py b/a.py\n+x\n", encoding="utf-8")

        fake_bundle = {
            "diff_path": str(diff_path),
            "inline_excerpt": "+x\n",
            "changed_files": ["a.py"],
            "diff_stat": " a.py | 1 +",
            "changed_files_path": str(cf_path),
            "diff_stat_path": str(ds_path),
            "truncation_banner": "",
            "total_chars": 20,
            "file_truncated": False,
            "inline_truncated": False,
            "jscpd_summary": None,
            "jscpd_note": None,
        }
        run = {
            "run_id": run_id,
            "task_id": "T-CMD",
            "repo_root": str(self.repo),
            "base_sha": self.base_sha,
            "current_sha": self.base_sha,
        }
        ctx = {
            "task_snapshot": {
                "task_id": "T-CMD",
                "goal": "single oversized command",
                "acceptance": ["pass"],
                "write_paths": ["docs/생략.md"],
                "verification": [oversized_cmd],
            },
            "verification_results": {},
        }
        spec = {"role": "code-tester", "strategy": "code-test-isolated", "test_paths": ["runner/test/**"]}
        cand = {"id": "agy-neon-high", "executor": "agy", "model": "gemini-4-neon-high", "quota_group": "google-primary"}
        captured_prompts: list[str] = []

        def fake_tester_cli(_cfg, _run, _wt, _step, _cand, prompt, _att, _now_fn):
            captured_prompts.append(prompt)
            return 100, 101, CliResult(
                status="ok",
                exit_code=0,
                session_id="ses-ct-cmd",
                structured_output={
                    "role": "code-tester",
                    "verdict": "pass",
                    "findings": [],
                    "checked_sha": self.base_sha,
                    "evidence": ["ok"],
                    "unverified_items": [],
                    "next_action": None,
                },
                stdout_log_path=str(logs_dir / "ct.out"),
                stderr_log_path=str(logs_dir / "ct.err"),
                error_detail=None,
                retry_after_sec=None,
            )

        def fake_command(*args, log_path, **kwargs):
            log_path.write_text("Ran 1 test in 0.01s\n\nOK\n", encoding="utf-8")
            return 0, False

        with (patch.object(verifiers, "_capture_diff_bundle", return_value=fake_bundle),
              patch.object(verifiers, "_run_isolated_tester_cli", side_effect=fake_tester_cli),
              patch.object(verifiers.integrations, "run_verification_command", side_effect=fake_command)):
            _, outcome, _ = verifiers._run_code_test_isolated(
                None,
                cfg,
                run,
                ctx,
                spec,
                pick_candidate_fn=lambda _c, _s: cand,
                next_attempt_fn=lambda _conn, _rid, _step: 1,
                now_fn=lambda: 100,
            )

        self.assertEqual(outcome, "done")
        logs_dir = verifiers.report_directory(cfg.state_dir / "runs" / run_id, run, spec) / "logs"
        cmds_snap = logs_dir / "code-test-attempt-1-commands.json"
        self.assertTrue(cmds_snap.is_file())
        self.assertEqual(json.loads(cmds_snap.read_text(encoding="utf-8")), [oversized_cmd])
        self.assertIn(str(cmds_snap), captured_prompts[0])
        self.assertFalse((logs_dir / "code-test-attempt-1-write-paths.json").exists())

    def test_finder2_synth_and_merge_rules_route_untouched_sibling_refactors_to_follow_up(self):
        """Unchanged sibling-module single-owner refactors (base==head) are routed to FOLLOW_UP, not SHOULD_FIX."""
        from omb_runner.verifiers import CANONICAL_GIT_DIFF_FLAGS, merge_findings

        self.assertEqual(verifiers.CANONICAL_GIT_DIFF_FLAGS, verifiers.common.CANONICAL_GIT_DIFF_FLAGS)
        self.assertIn("--no-renames", CANONICAL_GIT_DIFF_FLAGS)
        self.assertIn("기존 형제 파일(base==head)", merge_findings.MERGE_RULES)
        self.assertIn("FOLLOW_UP으로 기록한다", merge_findings.MERGE_RULES)

        head_sha = self.base_sha
        captured_prompts: dict[str, str] = {}

        def fake_cli(_cfg, _run, step, _cand, prompt, _att, _now_fn):
            captured_prompts[step] = prompt
            return 100, 101, CliResult(
                status="ok",
                exit_code=0,
                session_id=f"ses-{step}",
                structured_output={
                    "role": "code-reviewer",
                    "verdict": "pass",
                    "findings": [],
                    "checked_sha": head_sha,
                    "evidence": ["checked runner/src/app.py call sites and behavior"],
                    "unverified_items": [],
                    "next_action": None,
                },
                stdout_log_path=str(self.state / f"{step}.out"),
                stderr_log_path=str(self.state / f"{step}.err"),
                error_detail=None,
                retry_after_sec=None,
            )

        cfg = RunnerConfig(state_dir=self.state, db_path=self.state / "r-sibling-boundary.sqlite3")
        run = {
            "run_id": "run-sibling-boundary",
            "task_id": "T-SIB",
            "repo_root": str(self.repo),
            "base_sha": self.base_sha,
            "current_sha": head_sha,
        }
        ctx = {
            "task_snapshot": {"task_id": "T-SIB", "goal": "test", "acceptance": ["ok"], "write_paths": ["runner/src/app.py"]},
            "verification_plan": {"stage": "merge", "changed_paths": ["runner/src/app.py"]},
            "merge_candidate": {"base_sha": self.base_sha, "candidate_sha": head_sha},
            "verification_results": {},
        }
        spec = {"role": "code-reviewer", "strategy": "code-review-deep", "review_base": self.base_sha}
        cand = {"id": "agy-neon-high", "executor": "agy", "model": "gemini-4-neon-high", "quota_group": "google-primary"}
        fake_bundle = {
            "diff_base_sha": self.base_sha,
            "diff_path": str(self.state / "d.patch"),
            "diff_sha256": "a" * 64,
            "patch_sha256": "b" * 64,
            "changed_files_path": str(self.state / "cf.json"),
            "diff_stat_path": str(self.state / "ds.txt"),
            "diff_stat": " runner/src/app.py | 2 +-\n",
            "changed_files": ["runner/src/app.py"],
            "inline_excerpt": "+pass\n",
            "inline_truncated": False,
            "file_truncated": False,
            "total_chars": 6,
            "truncation_banner": "",
            "jscpd_summary": None,
            "jscpd_note": None,
            "diff_capture_error": None,
        }
        self.state.mkdir(parents=True, exist_ok=True)
        Path(fake_bundle["diff_path"]).write_text("+pass\n", encoding="utf-8")
        Path(fake_bundle["changed_files_path"]).write_text(json.dumps(["runner/src/app.py"]), encoding="utf-8")
        Path(fake_bundle["diff_stat_path"]).write_text(" runner/src/app.py | 2 +-\n", encoding="utf-8")

        with patch.object(verifiers, "_capture_diff_bundle", return_value=fake_bundle), \
             patch.object(verifiers, "_run_fresh_verifier_cli", side_effect=fake_cli), \
             patch.object(merge_findings, "collect_changed_paths", return_value=["runner/src/app.py"]):
            _, outcome, _ = verifiers._run_code_review_deep(
                None,
                cfg,
                run,
                ctx,
                spec,
                pick_candidate_fn=lambda _c, _s: cand,
                next_attempt_fn=lambda _conn, _rid, _step: 1,
                now_fn=lambda: 100,
            )
        self.assertEqual(outcome, "done")
        self.assertIn("기존 형제 파일(base==head)", captured_prompts["verify:code-reviewer:finder2"])
        self.assertIn("FOLLOW_UP으로 기록하라", captured_prompts["verify:code-reviewer:finder2"])
        self.assertIn("기존 형제 파일(base==head)", captured_prompts["verify:code-reviewer:synth"])
        self.assertIn("FOLLOW_UP으로 분류하고", captured_prompts["verify:code-reviewer:synth"])


if __name__ == "__main__":
    unittest.main()
