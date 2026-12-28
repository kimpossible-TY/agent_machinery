import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from runner_test_case import IsolatedRunnerTestCase

from omb_runner import cli, review_cache, state_machine, store, verifiers
from omb_runner.adapters import CliResult


def _ctx(goal="goal", **overrides):
    ctx = {
        "review_only": True,
        "canonical_repo_root": "/repo",
        "review_base_sha": "base",
        "verification_policy": {"version": 1},
        "verification_plan": {"stage": "pr", "test_commands": []},
        "explicit_verification_specs": [{"role": "code-reviewer", "strategy": "code-review-deep"}],
        "verification_specs": [{"role": "code-reviewer", "strategy": "code-review-deep", "required": True}],
        "catalog_path": "/catalog.json",
        "readiness_path": None,
        "selector_state_path": "/state.json",
        "decision_file": None,
        "live_selector": False,
        "live_egm": False,
        "strict_unittest_log": False,
        "live_gui_authorized": False,
        "acceptance_plan_path": None,
        "acceptance_plan_sha256": None,
        "review_repo_profile_sha256": None,
        "review_ignored_inputs_sha256": None,
        "task_snapshot": {"goal": goal, "acceptance": ["ok"], "verification": []},
        "verification_results": {
            "code-reviewer": {
                "verdict": "pass",
                "review_base_sha": "base",
                "checked_sha": "head",
            }
        },
        "verification_preflight": {
            "base_sha": "base",
            "dirty": False,
            "fingerprint": "clean",
            "ignored_inputs_sha256": None,
        },
        "gate_summary": {
            "passed": True,
            "failures": [],
            "checks": {"repo_status": {"dirty": False, "head": "head"}},
        },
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
            gate_summary={"passed": False, "failures": [{"gate": "verifying", "role": "code-reviewer"}]},
        )
        blocked_ctx["review_settings_id"] = review_cache.review_settings_id(blocked_ctx)
        new_ctx = _ctx(goal="narrower goal")
        new_ctx["review_settings_id"] = review_cache.review_settings_id(new_ctx)
        self.assertTrue(self._mismatch(_run(blocked_ctx, state="BLOCKED"), new_ctx))

    def test_settings_change_is_mismatch(self):
        existing_ctx = _ctx()
        existing_ctx["review_settings_id"] = review_cache.review_settings_id(existing_ctx)
        for overrides in (
            {"catalog_path": "/other-catalog.json"},
            {"verification_plan": {"stage": "slice", "test_commands": []}},
            {"verification_plan": {"stage": "pr", "test_commands": ["pytest"]}},
            {"verification_specs": [
                {"role": "code-reviewer", "strategy": "code-review-deep", "required": True},
                {"role": "docs-auditor", "strategy": "standard", "required": True},
            ]},
            {"live_egm": True},
            {"strict_unittest_log": True},
            {"review_repo_profile_sha256": "prof-b"},
            {"acceptance_plan_sha256": "plan-b"},
            {"review_ignored_inputs_sha256": "ign-b"},
            {"merge_candidate": {"base_sha": "base", "candidate_sha": "head"}},
        ):
            with self.subTest(overrides=overrides):
                new_ctx = _ctx(**overrides)
                new_ctx["review_settings_id"] = review_cache.review_settings_id(new_ctx)
                self.assertTrue(self._mismatch(_run(existing_ctx), new_ctx))

    def test_done_without_complete_success_is_not_reused(self):
        for overrides in (
            {"verification_results": {}},
            {"gate_summary": {"passed": False, "failures": []}},
            {"gate_summary": {"failures": []}},
            {"gate_summary": None},
        ):
            with self.subTest(overrides=overrides):
                existing_ctx = _ctx(**overrides)
                existing_ctx["review_settings_id"] = review_cache.review_settings_id(existing_ctx)
                new_ctx = _ctx()
                new_ctx["review_settings_id"] = review_cache.review_settings_id(new_ctx)
                self.assertFalse(review_cache.is_complete_success(_run(existing_ctx)))
                self.assertTrue(self._mismatch(_run(existing_ctx), new_ctx))

    def test_different_candidate_or_dirty_worktree_is_mismatch(self):
        existing_ctx = _ctx(
            review_worktree="snap-a",
            verification_preflight={"base_sha": "base", "dirty": True, "fingerprint": "snap-a", "ignored_inputs_sha256": None},
            gate_summary={"passed": True, "failures": [], "checks": {"repo_status": {"dirty": True, "head": "head"}}},
        )
        existing_ctx["review_settings_id"] = review_cache.review_settings_id(existing_ctx)
        new_ctx = _ctx()
        new_ctx["review_settings_id"] = review_cache.review_settings_id(new_ctx)
        self.assertTrue(self._mismatch(_run(existing_ctx), new_ctx, worktree="snap-b"))
        self.assertTrue(self._mismatch(_run(existing_ctx), new_ctx, head_sha="other", worktree="snap-a"))
        self.assertFalse(self._mismatch(_run(existing_ctx), new_ctx, worktree="snap-a"))

    def test_done_without_verified_checkout_snapshot_is_rejected(self):
        existing_ctx = _ctx(verification_preflight=None, review_checked_snapshot=None)
        existing_ctx["review_settings_id"] = review_cache.review_settings_id(existing_ctx)
        new_ctx = _ctx()
        new_ctx["review_settings_id"] = review_cache.review_settings_id(new_ctx)
        self.assertTrue(self._mismatch(_run(existing_ctx), new_ctx))

        # Registered dirty, gated clean -> rejected even with dirty request.
        dirty_then_clean = _ctx(
            review_worktree="snap-a",
            verification_preflight=None,
            review_checked_snapshot={"head": "head", "dirty": False, "fingerprint": "clean", "ignored_inputs_sha256": None},
            gate_summary={"passed": True, "failures": [], "checks": {"repo_status": {"dirty": False, "head": "head"}}},
        )
        dirty_then_clean["review_settings_id"] = review_cache.review_settings_id(dirty_then_clean)
        self.assertTrue(self._mismatch(_run(dirty_then_clean), new_ctx, worktree="snap-a"))

    def test_effective_review_base_and_checked_sha_must_match(self):
        new_ctx = _ctx()
        new_ctx["review_settings_id"] = review_cache.review_settings_id(new_ctx)
        for overrides in (
            {"review_base_sha": "moved-base"},
            {"verification_results": {"code-reviewer": {"verdict": "pass", "review_base_sha": "moved-base", "checked_sha": "head"}}},
            {"verification_results": {"code-reviewer": {"verdict": "pass", "checked_sha": "head"}}},
            {"verification_results": {"code-reviewer": {"verdict": "pass", "review_base_sha": "base", "checked_sha": "other-head"}}},
            {"verification_preflight": {"base_sha": "moved-base", "dirty": False, "fingerprint": "clean", "ignored_inputs_sha256": None}},
        ):
            with self.subTest(overrides=overrides):
                existing_ctx = _ctx(**overrides)
                existing_ctx["review_settings_id"] = review_cache.review_settings_id(existing_ctx)
                self.assertTrue(self._mismatch(_run(existing_ctx), new_ctx))

    def test_merge_settings_id_compares_strict_log_and_catalog_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cat_a = root / "cat-a.json"
            cat_b = root / "cat-b.json"
            cat_c = root / "cat-c.json"
            payload = json.dumps({"profiles": [{"id": "codex-sol", "model": "m1"}]})
            cat_a.write_text(payload, encoding="utf-8")
            cat_b.write_text(payload, encoding="utf-8")
            cat_c.write_text(json.dumps({"profiles": [{"id": "codex-sol", "model": "m2"}]}), encoding="utf-8")

            c1 = _ctx(catalog_path=str(cat_a), merge_candidate={"base_sha": "base", "candidate_sha": "head"})
            c2 = _ctx(catalog_path=str(cat_b), merge_candidate={"base_sha": "base", "candidate_sha": "head"})
            c3 = _ctx(catalog_path=str(cat_c), merge_candidate={"base_sha": "base", "candidate_sha": "head"})
            c4 = _ctx(catalog_path=str(cat_a), strict_unittest_log=True,
                      merge_candidate={"base_sha": "base", "candidate_sha": "head"})
            self.assertFalse(review_cache.merge_settings_mismatch(c1, c2))
            self.assertTrue(review_cache.merge_settings_mismatch(c1, c3))
            self.assertTrue(review_cache.merge_settings_mismatch(c1, c4))

    def test_exit_codes_for_incomplete_and_terminal_states(self):
        self.assertEqual(cli._exit_code_for_state("DONE"), 0)
        self.assertEqual(cli._exit_code_for_state("PAUSED_QUOTA"), 10)
        self.assertEqual(cli._exit_code_for_state("PAUSED_APPROVAL"), 11)
        for state in ("BLOCKED", "FAILED", "CANCELLED"):
            with self.subTest(state=state):
                self.assertEqual(cli._exit_code_for_state(state), 1)
        for state in ("INIT", "PLAN_VALIDATED", "VERIFYING", "GATING", "FIX_LOOP"):
            with self.subTest(state=state):
                self.assertEqual(cli._exit_code_for_state(state), 0)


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

    def _write_catalog(self, name="catalog.json"):
        catalog = self.state.parent / name
        catalog.write_text(json.dumps({"profiles": [{
            "id": "codex-sol",
            "executor": "codex",
            "model": "test-model",
            "effort": "high",
            "environment": "local",
            "quota_group": "test-group",
            "availability": "available",
            "capability_tier": 2,
            "tools": ["repository", "shell"],
        }]}), encoding="utf-8")
        return catalog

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

    def test_same_run_id_different_stage_or_merge_mode_is_mismatch(self):
        candidate = self.commit("docs/review.md", "# Candidate")
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("no model for prose-only diff")):
            code, slice_run = self.runner(
                "review", "--repo", str(self.repo), "--stage", "slice",
                "--base", self.base_sha, "--run-id", "run-stage",
            )
            self.assertEqual(code, 0, slice_run)
            code, pr_collision = self.pr_review("run-stage")
            self.assertEqual(code, 2, pr_collision)
            self.assertEqual(pr_collision.get("error"), "review_run_identity_mismatch:run-stage")

            code, merge_run = self.runner(
                "review", "--repo", str(self.repo), "--stage", "merge",
                "--base", self.base_sha, "--candidate-sha", candidate,
            )
            self.assertEqual(code, 0, merge_run)
            code, merge_collision = self.pr_review(merge_run["run_id"])
            self.assertEqual(code, 2, merge_collision)
            self.assertEqual(merge_collision.get("error"), f"review_run_identity_mismatch:{merge_run['run_id']}")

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

    def test_preflight_skipped_dirty_change_then_restore_is_mismatch(self):
        # Remove policy so _verification_preflight returns None.
        self.git("rm", "-q", ".omb-runner.json")
        self.git("commit", "-q", "-m", "drop policy")
        base_no_policy = self.git("rev-parse", "HEAD")
        self.commit("docs/review.md", "# Committed candidate")
        catalog = self._write_catalog()
        readiness = self.state / "no-readiness.json"
        path = self.repo / "docs/review.md"
        requested = "# Requested draft"

        for i, checked in enumerate(("# Different draft", "# Committed candidate")):
            with self.subTest(checked=checked):
                path.write_text(requested, encoding="utf-8")
                head = self.git("rev-parse", "HEAD")
                args = (
                    "review", "--repo", str(self.repo), "--base", base_no_policy,
                    "--catalog", str(catalog), "--run-id", f"no-pf-{i}",
                )

                def change_worktree(conn, config, run, now_fn):
                    path.write_text(checked, encoding="utf-8")
                    return state_machine._handle_plan_validated(conn, config, run, now_fn)

                def fake_cli(request, config):
                    return CliResult(
                        status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                        stderr_log_path=None, error_detail=None, retry_after_sec=None,
                        structured_output={
                            "role": "code-reviewer", "verdict": "pass", "findings": [],
                            "checked_sha": head, "evidence": ["docs/review.md"],
                            "unverified_items": [], "next_action": None,
                        },
                    )

                with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                        patch.object(verifiers, "run_cli", side_effect=fake_cli), \
                        patch.dict(state_machine.HANDLERS, PLAN_VALIDATED=change_worktree):
                    code, first = self.runner(*args)
                self.assertEqual(code, 0, first)
                self.assertEqual(first["state"], "DONE")

                path.write_text(requested, encoding="utf-8")
                with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}):
                    code, collision = self.runner(*args)
                self.assertEqual(code, 2, collision)
                self.assertEqual(collision.get("error"), f"review_run_identity_mismatch:no-pf-{i}")
                path.write_text("# Committed candidate", encoding="utf-8")

    def test_effective_review_base_moved_mid_run_is_mismatch(self):
        self.git("rm", "-q", ".omb-runner.json")
        self.git("commit", "-q", "-m", "drop policy")
        orig_main = self.git("rev-parse", "HEAD")
        self.git("branch", "-f", "main", orig_main)
        self.commit("docs/one.md", "# One")
        moved_main = self.git("rev-parse", "HEAD")
        head = self.commit("src/app.py", "x = 1\n")
        catalog = self._write_catalog()
        readiness = self.state / "no-readiness.json"

        def move_main(conn, config, run, now_fn):
            self.git("branch", "-f", "main", moved_main)
            return state_machine._handle_plan_validated(conn, config, run, now_fn)

        def fake_cli(request, config):
            return CliResult(
                status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                stderr_log_path=None, error_detail=None, retry_after_sec=None,
                structured_output={
                    "role": "code-reviewer", "verdict": "pass", "findings": [],
                    "checked_sha": head, "evidence": ["src/app.py"],
                    "unverified_items": [], "next_action": None,
                },
            )

        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(verifiers, "run_cli", side_effect=fake_cli), \
                patch.dict(state_machine.HANDLERS, PLAN_VALIDATED=move_main):
            code, first = self.runner(
                "review", "--repo", str(self.repo), "--base", "main",
                "--catalog", str(catalog), "--run-id", "moved-base",
            )
        self.assertEqual(code, 0, first)
        self.assertEqual(first["state"], "DONE")
        self.assertEqual(first["verification_results"]["code-reviewer"]["review_base_sha"], moved_main)

        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}):
            code, collision = self.runner(
                "review", "--repo", str(self.repo), "--base", orig_main,
                "--catalog", str(catalog), "--run-id", "moved-base",
            )
        self.assertEqual(code, 2, collision)
        self.assertEqual(collision.get("error"), "review_run_identity_mismatch:moved-base")

    def test_reusing_active_or_cancelled_review_returns_nonzero(self):
        self.commit("docs/review.md", "# Candidate")
        with patch.object(
            state_machine, "drive",
            side_effect=lambda conn, config, run_id, **kwargs: state_machine.build_summary(conn, run_id),
        ):
            first_code, first = self.pr_review("run-active")
            dup_code, dup = self.pr_review("run-active")
        self.assertEqual(first_code, 1, first)
        self.assertEqual(dup_code, 1, dup)
        self.assertEqual(dup["state"], "INIT")

        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            row = store.load_run(conn, "run-active")
            store.commit_step(
                conn, "run-active", next_state="CANCELLED", reason="user_cancelled",
                context=row["context"], now=2000,
            )
        cancel_code, cancelled = self.pr_review("run-active")
        self.assertEqual(cancel_code, 1, cancelled)
        self.assertEqual(cancelled["state"], "CANCELLED")

    def test_verifier_inputs_change_is_mismatch(self):
        self.commit("docs/review.md", "# Candidate")
        # 1. --live-egm toggle
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("no model")):
            code, first = self.pr_review("run-egm")
            self.assertEqual(code, 0, first)
            code, collision = self.pr_review("run-egm", "--live-egm")
        self.assertEqual(code, 2, collision)
        self.assertEqual(collision.get("error"), "review_run_identity_mismatch:run-egm")

        # 2. --acceptance-plan content change at same path
        plan = self.state.parent / "acceptance.json"
        plan_payload = {
            "schema_version": 1,
            "project_id": "proj",
            "plan_id": "plan-1",
            "task_id": "task-1",
            "stage": "design",
            "target_surface": "web",
            "features": [{"id": "f1", "title": "Feature 1", "priority": "must"}],
            "cases": [{
                "id": "c1", "feature_id": "f1", "title": "Case 1",
                "steps": ["open"], "expected": "ok",
            }],
        }
        plan.write_text(json.dumps(plan_payload), encoding="utf-8")
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("no model")):
            code, first = self.pr_review("run-acc", "--acceptance-plan", str(plan))
            self.assertEqual(code, 1, first)
            plan_payload["cases"][0]["expected"] = "changed"
            plan.write_text(json.dumps(plan_payload), encoding="utf-8")
            code, collision = self.pr_review("run-acc", "--acceptance-plan", str(plan))
        self.assertEqual(code, 2, collision)
        self.assertEqual(collision.get("error"), "review_run_identity_mismatch:run-acc")

        # 3. --copy-ignored-path content change on a clean repo
        (self.repo / ".git" / "info" / "exclude").write_text(".env.test\nignored-dir/\n", encoding="utf-8")
        env_file = self.repo / ".env.test"
        env_file.write_text("TOKEN=v1\n", encoding="utf-8")
        ign_dir = self.repo / "ignored-dir"
        ign_dir.mkdir()
        (ign_dir / "data.txt").write_text("alpha\n", encoding="utf-8")
        catalog = self._write_catalog()
        readiness = self.state / "no-readiness.json"
        head = self.git("rev-parse", "HEAD")

        spec_file = self.state.parent / "spec.json"
        spec_file.write_text(json.dumps([{
            "role": "code-tester", "strategy": "code-test-isolated",
            "profile": "codex-sol", "copy_ignored_paths": [".env.test", "ignored-dir"],
            "test_commands": ["true"],
        }]), encoding="utf-8")

        def fake_code_test(conn, config, run, ctx, spec, *a, **k):
            ctx["verification_results"]["code-tester"] = {
                "role": "code-tester", "verdict": "pass", "findings": [],
                "checked_sha": head, "evidence": ["ok"], "unverified_items": [],
                "review_base_sha": self.base_sha,
            }
            return [], "done", None

        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(verifiers, "_run_code_test_isolated", side_effect=fake_code_test):
            code, first = self.pr_review("run-ign-spec", "--verify-spec", str(spec_file), "--catalog", str(catalog))
            self.assertEqual(code, 0, first)
            env_file.write_text("TOKEN=v2\n", encoding="utf-8")
            code, collision = self.pr_review("run-ign-spec", "--verify-spec", str(spec_file), "--catalog", str(catalog))
            self.assertEqual(code, 2, collision)
            self.assertEqual(collision.get("error"), "review_run_identity_mismatch:run-ign-spec")

            env_file.write_text("TOKEN=v1\n", encoding="utf-8")
            (ign_dir / "data.txt").write_text("beta\n", encoding="utf-8")
            code, dir_collision = self.pr_review("run-ign-spec", "--verify-spec", str(spec_file), "--catalog", str(catalog))
            self.assertEqual(code, 2, dir_collision)
            self.assertEqual(dir_collision.get("error"), "review_run_identity_mismatch:run-ign-spec")

    def test_external_repo_profile_change_is_mismatch(self):
        self.git("rm", "-q", ".omb-runner.json")
        self.git("commit", "-q", "-m", "drop policy")
        base_no_policy = self.git("rev-parse", "HEAD")
        head = self.commit("src/app.py", "x = 1\n")
        profiles = self.state / "repo-profiles"
        profiles.mkdir(parents=True, exist_ok=True)
        prof = profiles / "repo.json"
        prof.write_text(json.dumps({"missing_ledger": "warn"}), encoding="utf-8")
        catalog = self._write_catalog()
        readiness = self.state / "no-readiness.json"

        def fake_cli(request, config):
            return CliResult(
                status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                stderr_log_path=None, error_detail=None, retry_after_sec=None,
                structured_output={
                    "role": "code-reviewer", "verdict": "pass", "findings": [],
                    "checked_sha": head, "evidence": ["src/app.py"],
                    "unverified_items": [], "next_action": None,
                },
            )

        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(verifiers, "run_cli", side_effect=fake_cli):
            code, first = self.runner(
                "review", "--repo", str(self.repo), "--base", base_no_policy,
                "--catalog", str(catalog), "--run-id", "run-ext-prof",
            )
        self.assertEqual(code, 0, first)
        prof.write_text(json.dumps({"missing_ledger": "block"}), encoding="utf-8")
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}):
            code, collision = self.runner(
                "review", "--repo", str(self.repo), "--base", base_no_policy,
                "--catalog", str(catalog), "--run-id", "run-ext-prof",
            )
        self.assertEqual(code, 2, collision)
        self.assertEqual(collision.get("error"), "review_run_identity_mismatch:run-ext-prof")

    def test_merge_strict_unittest_log_change_is_mismatch(self):
        candidate = self.commit("docs/review.md", "# Candidate")
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("no model for prose-only diff")):
            code, first = self.runner(
                "review", "--repo", str(self.repo), "--stage", "merge",
                "--base", self.base_sha, "--candidate-sha", candidate,
            )
            self.assertEqual(code, 0, first)
            code, collision = self.runner(
                "review", "--repo", str(self.repo), "--stage", "merge",
                "--base", self.base_sha, "--candidate-sha", candidate,
                "--strict-unittest-log",
            )
        self.assertEqual(code, 2, collision)
        self.assertTrue(str(collision.get("error", "")).startswith("review_run_identity_mismatch:merge-"), collision)


if __name__ == "__main__":
    unittest.main()
