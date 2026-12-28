import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from runner_test_case import IsolatedRunnerTestCase

from omb_runner import cli, review_cache, state_machine, verifiers


def _ctx(goal="goal", **overrides):
    ctx = {
        "review_only": True,
        "canonical_repo_root": "/repo",
        "verification_policy": {"version": 1},
        "explicit_verification_specs": [{"role": "code-reviewer", "strategy": "code-review-deep"}],
        "verification_specs": [{"role": "code-reviewer", "strategy": "code-review-deep", "required": True}],
        "catalog_path": "/catalog.json",
        "readiness_path": None,
        "selector_state_path": "/state.json",
        "decision_file": None,
        "live_selector": False,
        "strict_unittest_log": False,
        "live_gui_authorized": False,
        "acceptance_plan_path": None,
        "task_snapshot": {"goal": goal, "acceptance": ["ok"], "verification": []},
        "verification_results": {"code-reviewer": {"verdict": "pass"}},
        "gate_summary": None,
    }
    ctx.update(overrides)
    return ctx


def _run(ctx, **overrides):
    run = {
        "run_id": "r1",
        "state": "DONE",
        "repo_root": "/repo",
        "base_sha": "base",
        "current_sha": "head",
        "context": ctx,
    }
    run.update(overrides)
    return run


class ReviewCacheIdentityUnitTest(unittest.TestCase):
    def _mismatch(self, existing, new_ctx, **kw):
        args = dict(
            new_context=new_ctx, target_repo="/repo", review_base_sha="base",
            head_sha="head", worktree=None, existing_dirty=False,
        )
        args.update(kw)
        return review_cache.identity_mismatch(existing, **args)

    def test_same_request_matches(self):
        existing_ctx = _ctx()
        existing_ctx["review_settings_id"] = review_cache.review_settings_id(existing_ctx)
        new_ctx = _ctx()
        new_ctx["review_settings_id"] = review_cache.review_settings_id(new_ctx)
        self.assertFalse(self._mismatch(_run(existing_ctx), new_ctx))

    def test_goal_change_is_mismatch_even_with_unresolved_defects(self):
        # A BLOCKED run carrying real defects must not be skipped by changing
        # only the review goal at the same revision.
        blocked_ctx = _ctx(
            verification_results={"code-reviewer": {
                "verdict": "fail", "findings": ["BLOCKER: defect"], "unverified_items": ["gap"],
            }},
            gate_summary={"failures": [{"gate": "verifying", "role": "code-reviewer"}]},
        )
        blocked_ctx["review_settings_id"] = review_cache.review_settings_id(blocked_ctx)
        new_ctx = _ctx(goal="narrower goal")
        new_ctx["review_settings_id"] = review_cache.review_settings_id(new_ctx)
        self.assertTrue(self._mismatch(_run(blocked_ctx, state="BLOCKED"), new_ctx))

    def test_settings_change_is_mismatch(self):
        existing_ctx = _ctx()
        existing_ctx["review_settings_id"] = review_cache.review_settings_id(existing_ctx)
        new_ctx = _ctx(catalog_path="/other-catalog.json")
        new_ctx["review_settings_id"] = review_cache.review_settings_id(new_ctx)
        self.assertTrue(self._mismatch(_run(existing_ctx), new_ctx))

    def test_done_without_complete_success_is_not_reused(self):
        existing_ctx = _ctx(verification_results={})
        existing_ctx["review_settings_id"] = review_cache.review_settings_id(existing_ctx)
        new_ctx = _ctx()
        new_ctx["review_settings_id"] = review_cache.review_settings_id(new_ctx)
        self.assertTrue(self._mismatch(_run(existing_ctx), new_ctx))

    def test_different_candidate_or_dirty_worktree_is_mismatch(self):
        existing_ctx = _ctx(review_worktree="snap-a")
        existing_ctx["review_settings_id"] = review_cache.review_settings_id(existing_ctx)
        new_ctx = _ctx()
        new_ctx["review_settings_id"] = review_cache.review_settings_id(new_ctx)
        self.assertTrue(self._mismatch(_run(existing_ctx), new_ctx, worktree="snap-b"))
        self.assertTrue(self._mismatch(_run(existing_ctx), new_ctx, head_sha="other", worktree="snap-a"))


class ReviewCacheIdentityIntegrationTest(IsolatedRunnerTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        self.state = root / "state"
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Runner Test")
        self.git("config", "user.email", "runner@example.test")
        self.base_sha = self.commit(".omb-runner.json", json.dumps({
            "branch_base_ref": "main",
            "verification_policy": {
                "version": 1,
                "merge_review_profile": "codex-sol",
                "documentation_paths": ["docs/**"],
                "stages": {"slice": {}, "pr": {}, "merge": {"test_commands": ["true"]}},
            },
        }))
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

    def runner(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            code = cli.main(["--state-dir", str(self.state), "--db", str(self.state / "runner.sqlite3"), *args])
        return code, json.loads(output.getvalue())

    def pr_review(self, run_id, *extra):
        return self.runner(
            "review", "--repo", str(self.repo), "--stage", "pr",
            "--base", self.base_sha, "--run-id", run_id, *extra,
        )

    def test_same_explicit_run_id_same_request_is_reused(self):
        candidate = self.commit("docs/review.md", "# Candidate")
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("no model for prose-only diff")):
            first_code, first = self.pr_review("run-same")
            second_code, second = self.pr_review("run-same")
        self.assertEqual(first_code, 0, first)
        self.assertEqual(second_code, 0, second)
        self.assertEqual(first["state"], "DONE")
        self.assertEqual(first["current_sha"], candidate)
        self.assertEqual(second["run_id"], first["run_id"])

    def test_same_run_id_different_candidate_is_mismatch(self):
        self.commit("docs/review.md", "# Candidate")
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("no model for prose-only diff")):
            code, first = self.pr_review("run-cand")
            self.assertEqual(code, 0, first)
            self.commit("docs/review.md", "# New candidate")
            code, collision = self.pr_review("run-cand")
        self.assertEqual(code, 2, collision)
        self.assertEqual(collision.get("error"), "review_run_identity_mismatch:run-cand")

    def test_same_run_id_different_goal_is_mismatch(self):
        self.commit("docs/review.md", "# Candidate")
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("no model for prose-only diff")):
            code, first = self.pr_review("run-goal")
            self.assertEqual(code, 0, first)
            code, collision = self.pr_review("run-goal", "--goal", "A narrower goal")
        self.assertEqual(code, 2, collision)
        self.assertEqual(collision.get("error"), "review_run_identity_mismatch:run-goal")

    def test_dirty_worktree_checked_after_init_must_match_on_reuse(self):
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

                with patch.object(verifiers, "run_cli", side_effect=AssertionError("no model")), \
                        patch.dict(state_machine.HANDLERS, PLAN_VALIDATED=change_worktree):
                    code, first = self.runner(*args)
                self.assertEqual(code, 0, first)
                self.assertEqual(first["state"], "DONE")

                path.write_text(requested, encoding="utf-8")
                code, collision = self.runner(*args)
                self.assertEqual(code, 2, collision)
                self.assertEqual(collision.get("error"), f"review_run_identity_mismatch:draft-{i}")
                path.write_text("# Committed candidate", encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
