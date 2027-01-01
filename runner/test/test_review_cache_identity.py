import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import ExitStack, closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from runner_test_case import IsolatedRunnerTestCase

# Fixture runs create isolated state; host selector path overrides must not leak
# into tests that pass an explicit catalog without a --readiness override.
for _host_selector_var in (
    "OMB_DEFAULT_CATALOG",
    "OMB_DEFAULT_READINESS",
    "OMB_DEFAULT_SELECTOR_STATE",
    "OMB_MODEL_SELECTOR_ROOT",
):
    os.environ.pop(_host_selector_var, None)
del _host_selector_var

from omb_runner import cli, integrations, repo_profile, review_cache, state_machine, store, verifiers
from omb_runner.adapters import CliResult
from omb_runner.config import RunnerConfig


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
        "review_verified_acceptance_plan_sha256": None,
        "catalog_sha256": "missing",
        "review_verified_catalog_sha256": "missing",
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


def _bound_acceptance_plan(revision, expected="ok"):
    return {
        "schema_version": 1,
        "project_id": "proj",
        "plan_id": "plan-1",
        "task_id": "task-1",
        "revision": revision,
        "artifact_id": "sha256:" + "a" * 64,
        "target_surface": "files",
        "features": [{"id": "f1", "required_modes": ["automated_test"]}],
        "cases": [{
            "id": "c1",
            "task_ref": "logical:test:c1",
            "feature_id": "f1",
            "role": "tester",
            "owner": "Tester",
            "mode": "automated_test",
            "steps": ["Run tests"],
            "expected": [expected],
            "preconditions": ["Isolated repository"],
            "required": True,
        }],
    }


def _contract_sha256(plan, case):
    contract = {key: plan.get(key) for key in (
        "project_id", "plan_id", "task_id", "revision", "artifact_id", "target_surface",
    )}
    contract["case"] = {key: case.get(key) for key in (
        "id", "task_ref", "feature_id", "role", "owner", "mode", "steps", "expected", "preconditions",
    )}
    contract["case"]["required"] = case.get("required", True)
    payload = json.dumps(contract, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def _acceptance_results(plan):
    results = {key: plan[key] for key in (
        "schema_version", "project_id", "plan_id", "task_id", "revision", "artifact_id",
    )}
    results["cases"] = []
    for case in plan["cases"]:
        results["cases"].append({
            "id": case["id"],
            "owner": case["owner"],
            "status": "passed",
            "mode": case["mode"],
            "revision": plan["revision"],
            "artifact_id": plan["artifact_id"],
            "contract_sha256": _contract_sha256(plan, case),
            "assignment_ref": "assignment-1",
            "result_ref": "report-1",
            "observed": case["expected"][0],
            "observed_at": "2026-11-18T01:00:00+09:00",
            "evidence": ["fixture://evidence/1"],
        })
    return results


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

            c1 = _ctx(catalog_path=str(cat_a), catalog_sha256=review_cache.file_sha256(cat_a),
                      merge_candidate={"base_sha": "base", "candidate_sha": "head"})
            c2 = _ctx(catalog_path=str(cat_b), catalog_sha256=review_cache.file_sha256(cat_b),
                      merge_candidate={"base_sha": "base", "candidate_sha": "head"})
            c3 = _ctx(catalog_path=str(cat_c), catalog_sha256=review_cache.file_sha256(cat_c),
                      merge_candidate={"base_sha": "base", "candidate_sha": "head"})
            c4 = _ctx(catalog_path=str(cat_a), catalog_sha256=review_cache.file_sha256(cat_a),
                      strict_unittest_log=True,
                      merge_candidate={"base_sha": "base", "candidate_sha": "head"})
            self.assertFalse(review_cache.merge_settings_mismatch(c1, c2))
            self.assertTrue(review_cache.merge_settings_mismatch(c1, c3))
            self.assertTrue(review_cache.merge_settings_mismatch(c1, c4))

    def test_merge_missing_saved_settings_id_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            cat = Path(tmp) / "catalog.json"
            cat.write_text(json.dumps({"profiles": [{"id": "codex-sol", "model": "m1"}]}), encoding="utf-8")
            new_ctx = _ctx(
                catalog_path=str(cat), catalog_sha256=review_cache.file_sha256(cat),
                merge_candidate={"base_sha": "base", "candidate_sha": "head"},
            )
            existing_ctx = _ctx(
                catalog_path=str(cat),
                merge_candidate={"base_sha": "base", "candidate_sha": "head"},
            )
            existing_ctx.pop("catalog_sha256", None)
            existing_ctx.pop("merge_settings_id", None)
            self.assertTrue(review_cache.merge_settings_mismatch(existing_ctx, new_ctx))

    def test_done_preflight_candidate_mismatch_is_rejected(self):
        existing_ctx = _ctx(verification_preflight={
            "base_sha": "base", "candidate_sha": "other", "dirty": False,
            "fingerprint": "clean", "ignored_inputs_sha256": None,
        })
        existing_ctx["review_settings_id"] = review_cache.review_settings_id(existing_ctx)
        new_ctx = _ctx()
        new_ctx["review_settings_id"] = review_cache.review_settings_id(new_ctx)
        self.assertTrue(self._mismatch(_run(existing_ctx), new_ctx))

    def test_merge_completed_snapshot_requires_head_and_clean_dirty(self):
        merge = {"base_sha": "base", "candidate_sha": "head"}
        new_ctx = _ctx(review_only=True, merge_candidate=merge)
        new_ctx["merge_settings_id"] = review_cache.merge_settings_id(new_ctx)
        for snapshot in (
            {"dirty": False, "fingerprint": "clean", "ignored_inputs_sha256": None},
            {"head": "head", "dirty": True, "fingerprint": "clean", "ignored_inputs_sha256": None},
        ):
            with self.subTest(snapshot=snapshot):
                existing_ctx = _ctx(
                    review_only=True,
                    merge_candidate=merge,
                    verification_preflight=None,
                    review_checked_snapshot=snapshot,
                )
                existing_ctx["merge_settings_id"] = review_cache.merge_settings_id(existing_ctx)
                existing = _run(existing_ctx)
                self.assertTrue(review_cache.identity_mismatch(
                    existing, new_context=new_ctx, target_repo="/repo",
                    review_base_sha="base", head_sha="head", worktree=None,
                    existing_dirty=False,
                ))

    def test_merge_plan_fingerprint_binds_policy_blob_not_candidate_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            for args in (
                ("init", "-q"), ("config", "user.name", "Test"),
                ("config", "user.email", "test@example.com"),
            ):
                subprocess.run(["git", *args], cwd=repo, check=True)
            plan_rel = "acceptance/plan.json"
            (repo / plan_rel).parent.mkdir(parents=True)
            (repo / plan_rel).write_text('{"cases":[{"id":"c1"}]}', encoding="utf-8")
            subprocess.run(["git", "add", plan_rel], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "trusted plan"], cwd=repo, check=True)
            policy_commit = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=repo, check=True,
                capture_output=True, text=True,
            ).stdout.strip()
            # The candidate checkout can replace the path with a symlink outside
            # the repository; the merge fingerprint must still come from the blob.
            outside = root / "outside.json"
            outside.write_text("external-secret", encoding="utf-8")
            (repo / plan_rel).unlink()
            (repo / plan_rel).symlink_to(outside)
            ctx = {"verification_specs": [{
                "role": "dogfood-eater", "strategy": "gui-external",
                "acceptance_plan_path": plan_rel,
            }]}
            profile = {"gui_test": {"acceptance_plan_path": plan_rel}}
            identity = {"base_sha": policy_commit, "candidate_sha": policy_commit,
                        "policy_commit": policy_commit}
            with patch.object(review_cache, "file_sha256", side_effect=AssertionError("candidate read")), \
                    patch.object(review_cache.integrations, "sha256_file", side_effect=AssertionError("candidate read")):
                first = review_cache.merge_acceptance_plan_sha256(ctx, repo, profile, identity)
                outside.write_text("changed-external", encoding="utf-8")
                second = review_cache.merge_acceptance_plan_sha256(ctx, repo, profile, identity)
            self.assertIsNotNone(first)
            self.assertEqual(first, second)
            (repo / plan_rel).unlink()
            (repo / plan_rel).parent.mkdir(parents=True, exist_ok=True)
            (repo / plan_rel).write_text('{"cases":[{"id":"c2"}]}', encoding="utf-8")
            subprocess.run(["git", "add", plan_rel], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "changed trusted plan"], cwd=repo, check=True)
            newer = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=repo, check=True,
                capture_output=True, text=True,
            ).stdout.strip()
            changed = review_cache.merge_acceptance_plan_sha256(
                ctx, repo, profile, {"base_sha": newer, "candidate_sha": newer},
            )
            self.assertNotEqual(first, changed)

    def test_symlink_acceptance_plan_hashes_target_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "plan-target.json"
            link = root / "plan-link.json"
            target.write_text('{"version": 1}', encoding="utf-8")
            link.symlink_to(target)
            ctx = {"verification_specs": [{"role": "gui", "acceptance_plan_path": str(link)}]}
            first = review_cache.acceptance_plan_sha256(ctx, root, None)
            target.write_text('{"version": 2}', encoding="utf-8")
            second = review_cache.acceptance_plan_sha256(ctx, root, None)
            self.assertNotEqual(first, second)

    def test_ignored_snapshot_identifies_the_selected_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            for name in ("first", "second"):
                (repo / name).write_text("identical content")
            link = repo / ".selected-helper"
            def fingerprint():
                return state_machine.snapshot_ignored_paths(repo, [link.name])
            absent = fingerprint()
            link.symlink_to("first")
            first = fingerprint()
            link.unlink()
            link.symlink_to("second")
            second = fingerprint()
            self.assertNotIn(None, (absent, first, second))
            self.assertEqual(len({absent, first, second}), 3)

    def test_ignored_snapshot_binds_nested_symlinks_and_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            ignored = repo / "ignored-dir"
            ignored.mkdir(parents=True)
            target = repo / ".target.bin"
            target.write_text("alpha\n", encoding="utf-8")
            link = ignored / "link.bin"
            link.symlink_to("../.target.bin")
            script = ignored / "run.sh"
            script.write_text("#!/bin/sh\n", encoding="utf-8")
            os.chmod(script, 0o755)
            first = state_machine.snapshot_ignored_paths(repo, ["ignored-dir"])
            self.assertIsNotNone(first)
            target.write_text("beta\n", encoding="utf-8")
            second = state_machine.snapshot_ignored_paths(repo, ["ignored-dir"])
            self.assertNotEqual(first, second)
            os.chmod(script, 0o644)
            third = state_machine.snapshot_ignored_paths(repo, ["ignored-dir"])
            self.assertNotEqual(second, third)
            self.assertIsNotNone(third)

    def test_spec_review_base_override_is_compared_per_role(self):
        specs = [
            {"role": "code-reviewer", "strategy": "code-review-deep", "required": True},
            {"role": "code-tester", "strategy": "code-test-isolated", "required": True},
        ]
        results = {
            "code-reviewer": {"verdict": "pass", "review_base_sha": "base", "checked_sha": "head"},
            "code-tester": {"verdict": "pass", "review_base_sha": "other", "checked_sha": "head"},
        }
        existing_ctx = _ctx(verification_specs=specs, verification_results=results)
        existing_ctx["review_settings_id"] = review_cache.review_settings_id(existing_ctx)
        new_ctx = _ctx(verification_specs=specs)
        new_ctx["review_settings_id"] = review_cache.review_settings_id(new_ctx)
        self.assertTrue(self._mismatch(_run(existing_ctx), new_ctx))
        self.assertTrue(self._mismatch(
            _run(existing_ctx), new_ctx,
            expected_review_bases={"code-reviewer": "base", "code-tester": "base"},
        ))
        self.assertFalse(self._mismatch(
            _run(existing_ctx), new_ctx,
            expected_review_bases={"code-reviewer": "base", "code-tester": "other"},
        ))

    def test_actual_plan_and_catalog_hashes_must_match_request(self):
        new_ctx = _ctx(
            acceptance_plan_path="/plan.json",
            acceptance_plan_sha256="plan-a",
            catalog_path="/catalog.json",
            catalog_sha256="cat-a",
        )
        new_ctx["review_settings_id"] = review_cache.review_settings_id(new_ctx)
        for overrides in (
            {"review_verified_acceptance_plan_sha256": "plan-b"},
            {"review_verified_acceptance_plan_sha256": None},
            {"review_verified_catalog_sha256": "cat-b"},
            {"review_verified_catalog_sha256": None},
        ):
            with self.subTest(overrides=overrides):
                values = dict(
                    acceptance_plan_path="/plan.json",
                    acceptance_plan_sha256="plan-a",
                    review_verified_acceptance_plan_sha256="plan-a",
                    catalog_path="/catalog.json",
                    catalog_sha256="cat-a",
                    review_verified_catalog_sha256="cat-a",
                )
                values.update(overrides)
                existing_ctx = _ctx(**values)
                existing_ctx["review_settings_id"] = review_cache.review_settings_id(existing_ctx)
                self.assertTrue(self._mismatch(_run(existing_ctx), new_ctx))

    def test_consumed_repo_profile_must_match_request_identity(self):
        existing_ctx = _ctx(review_repo_profile_sha256="prof-a")
        existing_ctx["review_consumed_repo_profile_sha256s"] = ["prof-a"]
        existing_ctx["verification_preflight"]["review_repo_profile_sha256"] = "prof-a"
        existing_ctx["review_settings_id"] = review_cache.review_settings_id(existing_ctx)
        new_ctx = _ctx(review_repo_profile_sha256="prof-a")
        new_ctx["review_settings_id"] = review_cache.review_settings_id(new_ctx)
        self.assertFalse(self._mismatch(_run(existing_ctx), new_ctx))

        changed_request = _ctx(review_repo_profile_sha256="prof-b")
        changed_request["review_settings_id"] = review_cache.review_settings_id(changed_request)
        self.assertTrue(self._mismatch(_run(existing_ctx), changed_request))

        consumed_other = _ctx(review_repo_profile_sha256="prof-a")
        consumed_other["review_consumed_repo_profile_sha256s"] = ["prof-a", "prof-b"]
        consumed_other["verification_preflight"]["review_repo_profile_sha256"] = "prof-b"
        consumed_other["review_settings_id"] = review_cache.review_settings_id(consumed_other)
        self.assertTrue(self._mismatch(_run(consumed_other), new_ctx))

        verified_other = _ctx(review_repo_profile_sha256="prof-a")
        verified_other["review_verified_repo_profile_sha256"] = "prof-b"
        verified_other["review_settings_id"] = review_cache.review_settings_id(verified_other)
        self.assertTrue(self._mismatch(_run(verified_other), new_ctx))

        legacy_profile_evidence = _ctx(review_repo_profile_sha256="prof-a")
        legacy_profile_evidence["review_settings_id"] = review_cache.review_settings_id(
            legacy_profile_evidence,
        )
        self.assertTrue(self._mismatch(_run(legacy_profile_evidence), new_ctx))

        # Profile-less legacy audit evidence remains reusable for a profile-less request.
        legacy_none = _ctx(review_repo_profile_sha256=None)
        legacy_none["review_settings_id"] = review_cache.review_settings_id(legacy_none)
        new_none = _ctx(review_repo_profile_sha256=None)
        new_none["review_settings_id"] = review_cache.review_settings_id(new_none)
        self.assertFalse(self._mismatch(_run(legacy_none), new_none))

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

    def test_writable_verifier_invalidation_keeps_reusable_snapshot(self):
        self.git("rm", "-q", ".omb-runner.json")
        self.git("commit", "-q", "-m", "drop policy")
        base_no_policy = self.git("rev-parse", "HEAD")
        head = self.commit("docs/review.md", "# Candidate")
        catalog = self._write_catalog()
        readiness = self.state / "no-readiness.json"
        spec_file = self.state.parent / "writer-spec.json"
        spec_file.write_text(json.dumps([{
            "role": "writer", "strategy": "standard", "read_only": False,
            "profile": "codex-sol", "required": True,
        }]), encoding="utf-8")

        def fake_cli(request, config):
            return CliResult(
                status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                stderr_log_path=None, error_detail=None, retry_after_sec=None,
                structured_output={
                    "role": "writer", "verdict": "pass", "findings": [],
                    "checked_sha": head, "evidence": ["docs/review.md"],
                    "unverified_items": [], "next_action": None,
                },
            )

        args = (
            "review", "--repo", str(self.repo), "--base", base_no_policy,
            "--catalog", str(catalog),
            "--verify-spec", str(spec_file), "--test-cmd", "true",
            "--run-id", "run-writable",
        )
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(state_machine, "run_cli", side_effect=fake_cli):
            code, first = self.runner(*args)
        self.assertEqual(code, 0, first)
        self.assertEqual(first["state"], "DONE")
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            ctx = store.load_run(conn, "run-writable")["context"]
        self.assertIsNone(ctx.get("verification_preflight"))
        self.assertIsInstance(ctx.get("review_checked_snapshot"), dict)

        with patch.object(state_machine, "run_cli", side_effect=AssertionError("reuse must not run verifier")):
            code, second = self.runner(*args)
        self.assertEqual(code, 0, second)
        self.assertEqual(second["state"], "DONE")
        self.assertEqual(second["run_id"], "run-writable")

    def test_approve_acceptance_plan_replacement_is_mismatch_for_original_plan(self):
        head = self.commit("docs/review.md", "# Candidate")
        root = self.state.parent
        plan_a = root / "approve-plan-a.json"
        plan_b = root / "approve-plan-b.json"
        plan_a.write_text(json.dumps(_bound_acceptance_plan(head, "original")), encoding="utf-8")
        plan_b_payload = _bound_acceptance_plan(head, "replacement")
        plan_b.write_text(json.dumps(plan_b_payload), encoding="utf-8")
        results_b = root / "approve-results-b.json"
        results_b.write_text(json.dumps(_acceptance_results(plan_b_payload)), encoding="utf-8")
        spec_file = root / "external-gui-spec.json"
        spec_file.write_text(json.dumps([{
            "role": "gui-checker", "strategy": "gui-external", "required": True,
        }]), encoding="utf-8")

        with patch.object(verifiers, "run_cli", side_effect=AssertionError("no model needed")):
            code, paused = self.pr_review(
                "run-approve", "--verify-spec", str(spec_file), "--acceptance-plan", str(plan_a),
            )
        self.assertEqual(code, 11, paused)
        self.assertEqual(paused["state"], "PAUSED_APPROVAL")

        approve_code, approved = self.runner(
            "approve", "--run-id", "run-approve", "--acceptance-plan", str(plan_b),
            "--acceptance-results", str(results_b), "--run-now",
        )
        self.assertEqual(approve_code, 0, approved)
        self.assertEqual(approved["state"], "DONE")

        with patch.object(verifiers, "run_cli", side_effect=AssertionError("reuse must not run verifier")):
            original_code, collision = self.pr_review(
                "run-approve", "--verify-spec", str(spec_file), "--acceptance-plan", str(plan_a),
            )
            replaced_code, replaced = self.pr_review(
                "run-approve", "--verify-spec", str(spec_file), "--acceptance-plan", str(plan_b),
            )
        self.assertEqual(original_code, 2, collision)
        self.assertEqual(collision.get("error"), "review_run_identity_mismatch:run-approve")
        self.assertEqual(replaced_code, 0, replaced)
        self.assertEqual(replaced["run_id"], "run-approve")

    def test_acceptance_plan_changed_during_run_then_restored_is_mismatch(self):
        head = self.commit("docs/review.md", "# Candidate")
        plan = self.state.parent / "midrun-plan.json"
        original = json.dumps(_bound_acceptance_plan(head, "original"))
        plan.write_text(original, encoding="utf-8")

        def rewrite_plan(conn, config, run, now_fn):
            plan.write_text(json.dumps(_bound_acceptance_plan(head, "changed")), encoding="utf-8")
            return state_machine._handle_plan_validated(conn, config, run, now_fn)

        with patch.dict(state_machine.HANDLERS, PLAN_VALIDATED=rewrite_plan):
            code, first = self.pr_review("run-plan-mid", "--acceptance-plan", str(plan))
        self.assertEqual(code, 0, first)
        self.assertEqual(first["state"], "DONE")
        plan.write_text(original, encoding="utf-8")
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("no model needed")):
            code, collision = self.pr_review("run-plan-mid", "--acceptance-plan", str(plan))
        self.assertEqual(code, 2, collision)
        self.assertEqual(collision.get("error"), "review_run_identity_mismatch:run-plan-mid")

    def test_symlinked_profile_acceptance_plan_target_change_is_mismatch(self):
        head = self.commit("docs/review.md", "# Candidate")
        root = self.state.parent
        target = root / "profile-plan-target.json"
        link = root / "profile-plan-link.json"
        target.write_text('{"version": 1}', encoding="utf-8")
        link.symlink_to(target)
        profile = json.loads((self.repo / ".omb-runner.json").read_text(encoding="utf-8"))
        profile["gui_test"] = {"acceptance_plan_path": str(link)}
        self.commit(".omb-runner.json", json.dumps(profile))
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("no model needed")):
            code, first = self.pr_review("run-profile-plan")
        self.assertEqual(code, 0, first)
        self.assertEqual(first["state"], "DONE")
        target.write_text('{"version": 2}', encoding="utf-8")
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("no model needed")):
            code, collision = self.pr_review("run-profile-plan")
        self.assertEqual(code, 2, collision)
        self.assertEqual(collision.get("error"), "review_run_identity_mismatch:run-profile-plan")

    def test_ignored_copy_symlink_and_mode_changes_are_mismatch(self):
        head = self.commit("docs/review.md", "# Candidate")
        (self.repo / ".git" / "info" / "exclude").write_text(
            "ignored-dir/\n.target.bin\n", encoding="utf-8",
        )
        target = self.repo / ".target.bin"
        target.write_text("payload-v1\n", encoding="utf-8")
        ign_dir = self.repo / "ignored-dir"
        ign_dir.mkdir()
        (ign_dir / "link.bin").symlink_to("../.target.bin")
        script = ign_dir / "run.sh"
        script.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(script, 0o755)
        catalog = self._write_catalog()
        readiness = self.state / "no-readiness.json"
        spec_file = self.state.parent / "ignored-link-spec.json"
        spec_file.write_text(json.dumps([{
            "role": "code-tester", "strategy": "code-test-isolated",
            "profile": "codex-sol", "copy_ignored_paths": ["ignored-dir"],
            "test_commands": ["true"],
        }]), encoding="utf-8")

        def fake_code_test(conn, config, run, ctx, spec, *a, **k):
            ctx["verification_results"]["code-tester"] = {
                "role": "code-tester", "verdict": "pass", "findings": [],
                "checked_sha": head, "evidence": ["ok"], "unverified_items": [],
                "review_base_sha": self.base_sha,
            }
            return [], "done", None

        args = (
            "review", "--repo", str(self.repo), "--stage", "pr",
            "--base", self.base_sha, "--run-id", "run-ign-link",
            "--verify-spec", str(spec_file), "--catalog", str(catalog),
        )
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(verifiers, "_run_code_test_isolated", side_effect=fake_code_test):
            code, first = self.runner(*args)
            self.assertEqual(code, 0, first)
            target.write_text("payload-v2\n", encoding="utf-8")
            code, target_collision = self.runner(*args)
        self.assertEqual(code, 2, target_collision)
        self.assertEqual(target_collision.get("error"), "review_run_identity_mismatch:run-ign-link")

        target.write_text("payload-v1\n", encoding="utf-8")
        os.chmod(script, 0o644)
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}):
            code, mode_collision = self.runner(*args)
        self.assertEqual(code, 2, mode_collision)
        self.assertEqual(mode_collision.get("error"), "review_run_identity_mismatch:run-ign-link")

    def test_spec_review_base_override_is_reused(self):
        commit_a = self.commit("docs/a.md", "# A")
        head = self.commit("docs/b.md", "# B")
        catalog = self._write_catalog()
        readiness = self.state / "no-readiness.json"
        spec_file = self.state.parent / "base-override-spec.json"
        spec_file.write_text(json.dumps([{
            "role": "code-tester", "strategy": "code-test-isolated",
            "profile": "codex-sol", "review_base": commit_a, "test_commands": ["true"],
        }]), encoding="utf-8")
        calls = []

        def fake_code_test(conn, config, run, ctx, spec, *a, **k):
            base, _ref, _err = verifiers._resolve_effective_review_base(run, ctx, spec, None)
            calls.append(base)
            ctx["verification_results"]["code-tester"] = {
                "role": "code-tester", "verdict": "pass", "findings": [],
                "checked_sha": head, "evidence": ["ok"], "unverified_items": [],
                "review_base_sha": base,
            }
            return [], "done", None

        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(verifiers, "_run_code_test_isolated", side_effect=fake_code_test):
            code, first = self.runner(
                "review", "--repo", str(self.repo), "--stage", "pr",
                "--base", self.base_sha, "--run-id", "run-base-override",
                "--verify-spec", str(spec_file), "--catalog", str(catalog),
            )
            self.assertEqual(code, 0, first)
            self.assertEqual(first["state"], "DONE")
            self.assertEqual(first["verification_results"]["code-tester"]["review_base_sha"], commit_a)
            code, second = self.runner(
                "review", "--repo", str(self.repo), "--stage", "pr",
                "--base", self.base_sha, "--run-id", "run-base-override",
                "--verify-spec", str(spec_file), "--catalog", str(catalog),
            )
        self.assertEqual(code, 0, second)
        self.assertEqual(second["state"], "DONE")
        self.assertEqual(len(calls), 1)

    def test_merge_ignored_inputs_verified_with_different_bytes_is_mismatch(self):
        self.git("switch", "-q", "main")
        policy = {
            "branch_base_ref": "main",
            "verification_policy": {
                "version": 1,
                "merge_review_profile": "codex-sol",
                "documentation_paths": ["docs/**"],
                "stages": {
                    "slice": {},
                    "pr": {},
                    "merge": {
                        "test_commands": ["true"],
                        "verifiers": [{
                            "role": "code-tester", "strategy": "code-test-isolated",
                            "profile": "codex-sol", "test_commands": ["true"],
                            "copy_ignored_paths": [".env"],
                        }],
                    },
                },
            },
        }
        self.base_sha = self.commit(".omb-runner.json", json.dumps(policy))
        self.git("switch", "-q", "candidate")
        self.git("reset", "--hard", "-q", self.base_sha)
        (self.repo / ".git" / "info" / "exclude").write_text(".env\n", encoding="utf-8")
        env_file = self.repo / ".env"
        env_file.write_text("TOKEN=A\n", encoding="utf-8")
        candidate = self.commit("docs/review.md", "# Candidate")
        catalog = self._write_catalog()
        readiness = self.state / "no-readiness.json"

        def fake_code_test(conn, config, run, ctx, spec, *a, **k):
            ctx["verification_results"]["code-tester"] = {
                "role": "code-tester", "verdict": "pass", "findings": [],
                "checked_sha": candidate, "evidence": ["ok"], "unverified_items": [],
                "review_base_sha": self.base_sha,
            }
            return [], "done", None

        def swap_input(conn, config, run, now_fn):
            env_file.write_text("TOKEN=B\n", encoding="utf-8")
            return state_machine._handle_plan_validated(conn, config, run, now_fn)

        args = (
            "review", "--repo", str(self.repo), "--stage", "merge",
            "--base", self.base_sha, "--candidate-sha", candidate, "--catalog", str(catalog),
        )
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(verifiers, "_run_code_test_isolated", side_effect=fake_code_test), \
                patch.dict(state_machine.HANDLERS, PLAN_VALIDATED=swap_input):
            code, first = self.runner(*args)
        self.assertEqual(code, 0, first)
        self.assertEqual(first["state"], "DONE")
        env_file.write_text("TOKEN=A\n", encoding="utf-8")
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}):
            code, collision = self.runner(*args)
        self.assertEqual(code, 2, collision)
        self.assertEqual(collision.get("error"), f"review_run_identity_mismatch:{first['run_id']}")

    def test_catalog_content_change_is_mismatch_for_non_merge_review(self):
        self.commit("docs/review.md", "# Candidate")
        catalog = self._write_catalog()
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("no model needed")):
            code, first = self.pr_review("run-catalog", "--catalog", str(catalog))
        self.assertEqual(code, 0, first)
        catalog.write_text(json.dumps({"profiles": [{
            "id": "codex-sol", "executor": "codex", "model": "different-model",
            "effort": "high", "environment": "local", "quota_group": "test-group",
            "availability": "available", "capability_tier": 2, "tools": ["repository", "shell"],
        }]}), encoding="utf-8")
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("no model needed")):
            code, collision = self.pr_review("run-catalog", "--catalog", str(catalog))
        self.assertEqual(code, 2, collision)
        self.assertEqual(collision.get("error"), "review_run_identity_mismatch:run-catalog")

    def test_reused_run_summary_uses_validated_snapshot(self):
        self.commit("docs/review.md", "# Candidate")
        with patch.object(
            state_machine, "drive",
            side_effect=lambda conn, config, run_id, **kwargs: state_machine.build_summary(conn, run_id),
        ):
            first_code, first = self.pr_review("run-race")
        self.assertEqual(first_code, 1, first)
        self.assertEqual(first["state"], "INIT")

        original_identity = review_cache.identity_mismatch

        def racing_identity(existing, **kwargs):
            result = original_identity(existing, **kwargs)
            with closing(store.connect(self.state / "runner.sqlite3")) as conn:
                conn.execute("UPDATE runs SET state='DONE' WHERE run_id='run-race'")
                conn.commit()
            return result

        with patch.object(review_cache, "identity_mismatch", side_effect=racing_identity):
            code, second = self.pr_review("run-race")
        self.assertEqual(code, 1, second)
        self.assertEqual(second["state"], "INIT")
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            self.assertEqual(store.load_run(conn, "run-race")["state"], "DONE")
    def test_untracked_script_executable_bit_change_is_mismatch(self):
        self.git("rm", "-q", ".omb-runner.json")
        self.git("commit", "-q", "-m", "drop policy")
        base_no_policy = self.git("rev-parse", "HEAD")
        head = self.commit("docs/review.md", "# Candidate")
        script = self.repo / "tools" / "check.sh"
        script.parent.mkdir(parents=True)
        script.write_text("#!/bin/sh\ntrue\n", encoding="utf-8")
        os.chmod(script, 0o644)
        catalog = self._write_catalog()
        readiness = self.state / "no-readiness.json"
        spec_file = self.state.parent / "mode-spec.json"
        spec_file.write_text(json.dumps([{
            "role": "watcher", "strategy": "standard", "read_only": True,
            "profile": "codex-sol", "required": True,
        }]), encoding="utf-8")

        def fake_cli(request, config):
            self.assertEqual(request.step_name, "verify:watcher")
            return CliResult(
                status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                stderr_log_path=None, error_detail=None, retry_after_sec=None,
                structured_output={
                    "role": "watcher", "verdict": "pass", "findings": [],
                    "checked_sha": head, "evidence": ["tools/check.sh"],
                    "unverified_items": [], "next_action": None,
                },
            )

        args = (
            "review", "--repo", str(self.repo), "--base", base_no_policy,
            "--catalog", str(catalog), "--verify-spec", str(spec_file),
            "--test-cmd", "true", "--run-id", "run-mode",
        )
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(state_machine, "run_cli", side_effect=fake_cli):
            code, first = self.runner(*args)
        self.assertEqual(code, 0, first)
        self.assertEqual(first["state"], "DONE")
        os.chmod(script, 0o755)
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}):
            code, collision = self.runner(*args)
        self.assertEqual(code, 2, collision)
        self.assertEqual(collision.get("error"), "review_run_identity_mismatch:run-mode")

    def test_post_writable_read_only_verifier_input_change_blocks_gating(self):
        self.git("rm", "-q", ".omb-runner.json")
        self.git("commit", "-q", "-m", "drop policy")
        base_no_policy = self.git("rev-parse", "HEAD")
        head = self.commit("docs/review.md", "# Candidate")
        input_file = self.repo / "input.txt"
        input_file.write_text("v1\n", encoding="utf-8")
        catalog = self._write_catalog()
        readiness = self.state / "no-readiness.json"
        spec_file = self.state.parent / "writable-readonly-spec.json"
        spec_file.write_text(json.dumps([
            {"role": "writer", "strategy": "standard", "read_only": False,
             "profile": "codex-sol", "required": True},
            {"role": "reader", "strategy": "standard", "read_only": True,
             "profile": "codex-sol", "required": True, "resources": ["serial-fixture"]},
        ]), encoding="utf-8")

        def fake_cli(request, config):
            role = request.step_name.split(":", 1)[1]
            if role == "writer":
                input_file.write_text("v2\n", encoding="utf-8")
            elif role == "reader":
                input_file.write_text("v3\n", encoding="utf-8")
            return CliResult(
                status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                stderr_log_path=None, error_detail=None, retry_after_sec=None,
                structured_output={
                    "role": role, "verdict": "pass", "findings": [],
                    "checked_sha": head, "evidence": ["input.txt"],
                    "unverified_items": [], "next_action": None,
                },
            )

        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(state_machine, "run_cli", side_effect=fake_cli) as model:
            code, result = self.runner(
                "review", "--repo", str(self.repo), "--base", base_no_policy,
                "--catalog", str(catalog), "--verify-spec", str(spec_file),
                "--run-id", "run-stale-snapshot",
            )
        self.assertEqual(code, 1, result)
        self.assertEqual(result["state"], "BLOCKED")
        self.assertEqual([call.args[0].step_name for call in model.call_args_list],
                         ["verify:writer", "verify:reader"])
        self.assertIn(
            {"gate": "verification", "reason": "policy_candidate_changed"},
            result["gate_summary"]["failures"],
        )

    def test_approve_replacing_plan_reruns_completed_gui_verification(self):
        head = self.commit("docs/review.md", "# Candidate")
        root = self.state.parent
        plan_a = root / "approve-gui-plan-a.json"
        plan_b = root / "approve-gui-plan-b.json"
        plan_a.write_text(json.dumps(_bound_acceptance_plan(head, "original")), encoding="utf-8")
        plan_b_payload = _bound_acceptance_plan(head, "replacement")
        plan_b.write_text(json.dumps(plan_b_payload), encoding="utf-8")
        results_b = root / "approve-gui-results-b.json"
        results_b.write_text(json.dumps(_acceptance_results(plan_b_payload)), encoding="utf-8")
        spec_file = root / "gui-approve-spec.json"
        spec_file.write_text(json.dumps([
            {"role": "gui-checker", "strategy": "gui-background",
             "profile": "codex-sol", "required": True},
            {"role": "gui-live-checker", "strategy": "gui-live",
             "profile": "codex-sol", "required": True},
        ]), encoding="utf-8")
        calls = []

        def fake_specialized(conn, config, run, ctx, spec, **kwargs):
            role = spec["role"]
            calls.append((
                role,
                ctx.get("acceptance_plan_path"),
                ctx.get("gui_bound_acceptance_plan_path"),
                bool(ctx.get("gui_background_completed")),
                sorted((ctx.get("verification_results") or {}).keys()),
            ))
            if role == "gui-checker":
                ctx.setdefault("verification_results", {})[role] = {
                    "role": role, "verdict": "pass", "findings": [],
                    "checked_sha": run["current_sha"], "evidence": ["fixture"],
                    "unverified_items": [], "next_action": None,
                }
                ctx["gui_bound_acceptance_plan_path"] = str(root / "stale-bound-plan.json")
                ctx["gui_bound_plan_sha"] = run["current_sha"]
                ctx["gui_background_completed"] = True
                ctx["gui_background_results_path"] = "stale"
                ctx["gui_passed_cases"] = {"c1": {"status": "passed"}}
                return [], "done", None
            if not ctx.get("live_gui_authorized"):
                return [], "paused_approval", "awaiting_live_gui_authorization"
            ctx.setdefault("verification_results", {})[role] = {
                "role": role, "verdict": "pass", "findings": [],
                "checked_sha": run["current_sha"], "evidence": ["fixture"],
                "unverified_items": [], "next_action": None,
            }
            return [], "done", None

        with patch.object(verifiers, "run_specialized_verifier", side_effect=fake_specialized):
            code, paused = self.pr_review(
                "run-approve-gui", "--verify-spec", str(spec_file),
                "--acceptance-plan", str(plan_a),
            )
            self.assertEqual(code, 11, paused)
            self.assertEqual(paused["state"], "PAUSED_APPROVAL")
            self.assertEqual(len(calls), 2)
            first_count = len(calls)
            approve_code, approved = self.runner(
                "approve", "--run-id", "run-approve-gui",
                "--acceptance-plan", str(plan_b), "--acceptance-results", str(results_b),
                "--run-now",
            )
        self.assertEqual(approve_code, 0, approved)
        self.assertEqual(approved["state"], "DONE")
        rerun_calls = calls[first_count:]
        self.assertEqual([entry[0] for entry in rerun_calls], ["gui-checker", "gui-live-checker"])
        first_rerun = rerun_calls[0]
        self.assertEqual(first_rerun[1], str(plan_b.resolve()))
        self.assertIsNone(first_rerun[2])
        self.assertFalse(first_rerun[3])
        self.assertNotIn("gui-checker", first_rerun[4])
        self.assertEqual(rerun_calls[1][1], str(plan_b.resolve()))

    def test_catalog_restored_after_resolution_rejects_reuse(self):
        head = self.commit("docs/review.md", "# Candidate")
        catalog = self._write_catalog()
        original = catalog.read_text(encoding="utf-8")
        changed = json.dumps({"profiles": [{
            "id": "codex-sol", "executor": "codex", "model": "changed-model",
            "effort": "high", "environment": "local", "quota_group": "test-group",
            "availability": "available", "capability_tier": 2, "tools": ["repository", "shell"],
        }]})
        readiness = self.state.parent / "catalog-readiness.json"
        readiness.write_text("{}", encoding="utf-8")

        def fake_resolve(config, *, catalog_path, readiness_path, output_path, now=None, planning_output=None):
            content = Path(catalog_path).read_text(encoding="utf-8")
            Path(output_path).write_text(content, encoding="utf-8")
            return 0, {"status": "resolved"}, ""

        def swap_during_init(conn, config, run, now_fn):
            catalog.write_text(changed, encoding="utf-8")
            result = state_machine._handle_init(conn, config, run, now_fn)
            catalog.write_text(original, encoding="utf-8")
            return result

        args = (
            "review", "--repo", str(self.repo), "--stage", "pr",
            "--base", self.base_sha, "--run-id", "run-catalog-swap",
            "--catalog", str(catalog), "--readiness", str(readiness),
        )
        with patch.object(integrations, "resolve_catalog", side_effect=fake_resolve), \
                patch.dict(state_machine.HANDLERS, INIT=swap_during_init), \
                patch.object(verifiers, "run_cli", side_effect=AssertionError("no model")):
            code, first = self.runner(*args)
        self.assertEqual(code, 0, first)
        self.assertEqual(first["state"], "DONE")
        self.assertEqual(first["current_sha"], head)
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("reuse only")):
            code, collision = self.runner(*args)
        self.assertEqual(code, 2, collision)
        self.assertEqual(collision.get("error"), "review_run_identity_mismatch:run-catalog-swap")

    def test_general_start_allows_unrelated_catalog_change(self):
        self.commit("docs/work.md", "# Work")
        catalog = self._write_catalog()
        changed_catalog = json.loads(catalog.read_text(encoding="utf-8"))
        changed_catalog["profiles"].append({
            "id": "unrelated-profile", "executor": "codex", "model": "unrelated",
            "effort": "low", "environment": "local", "quota_group": "other",
            "availability": "available", "capability_tier": 1, "tools": ["shell"],
        })
        task = {
            "task_id": "task1", "title": "Task", "goal": "Do work",
            "depends_on": [], "acceptance": ["ok"], "verification": ["true"],
            "write_paths": [], "read_paths": [], "resources": [],
            "required_tools": ["repository", "shell"], "environment": "local",
            "role": "worker",
        }
        plan = {
            "schema_version": 1, "plan_id": "plan", "project_root": str(self.repo),
            "goal": "Do work", "tasks": [task],
        }
        plan_file = self.state.parent / "start-plan.json"
        plan_file.write_text(json.dumps(plan), encoding="utf-8")
        candidate = {
            "id": "codex-sol", "executor": "codex", "model": "test-model",
            "effort": "high", "environment": "local", "quota_group": "test-group",
        }
        selector_task_id = integrations.build_selector_input(plan, task)["task_id"]

        def validate_plan(config, plan_path, *, catalog_path):
            return 0, {"status": "valid", "selector_contract": {"tasks": [{
                "task_id": "task1", "selector_task_id": selector_task_id,
            }]}}, ""

        def recommend_model(config, **kwargs):
            return 0, {
                "status": "assigned", "selection": candidate,
                "fallbacks": [], "assessment": {},
            }, ""

        def worker(request, config):
            self.assertEqual(request.step_name, "exec")
            catalog.write_text(json.dumps(changed_catalog), encoding="utf-8")
            return CliResult(
                status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                stderr_log_path=None, error_detail=None, retry_after_sec=None,
                structured_output={
                    "status": "completed", "changed_files": [], "commit_sha": None,
                    "test_summary": "ok", "remaining_issues": [], "question": None,
                },
            )

        config = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
        with closing(store.connect(config.db_path)) as conn, \
                patch.object(state_machine, "_resolve_selector_paths", return_value=(
                    str(catalog), None, str(self.state / "selector.sqlite3"),
                )), \
                patch.object(integrations, "validate_plan", side_effect=validate_plan), \
                patch.object(integrations, "recommend_model", side_effect=recommend_model), \
                patch.object(integrations, "check_candidates", return_value=(
                    0, {"candidates": [candidate]}, "",
                )), \
                patch.object(state_machine, "run_cli", side_effect=worker):
            result = state_machine.start_run(
                conn, config, run_id="run-start-catalog", plan_path=str(plan_file),
                task_id="task1", stage="slice", authorized=True, now_fn=lambda: 2000,
            )
        self.assertEqual(result["state"], "DONE", result)
        self.assertEqual(result["gate_summary"]["failures"], [])

    def test_verifying_rejects_stale_candidate_or_catalog_evidence_like_gating(self):
        head = self.commit("docs/review.md", "# Candidate")
        catalog = self._write_catalog()
        config = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
        self.state.mkdir(parents=True, exist_ok=True)
        base_ctx = {
            "review_only": True,
            "canonical_repo_root": str(repo_profile.resolve_canonical_repo_root(self.repo)),
            "review_base_sha": self.base_sha,
            "review_head_sha": head,
            "review_worktree": None,
            "task_snapshot": {"goal": "Review", "acceptance": ["ok"], "verification": []},
            "verification_specs": [{
                "role": "code-reviewer", "strategy": "standard",
                "read_only": True, "required": True, "resources": [],
            }],
            "verification_results": {},
            "catalog_path": str(catalog),
            "catalog_sha256": review_cache.file_sha256(catalog),
            "review_verified_catalog_sha256": review_cache.file_sha256(catalog),
            "acceptance_plan_sha256": None,
            "review_verified_acceptance_plan_sha256": None,
            "review_ignored_inputs_sha256": None,
        }
        fingerprint = state_machine._policy_snapshot(str(self.repo), head)
        cases = {
            "candidate": {
                **base_ctx,
                "verification_preflight": {
                    "base_sha": self.base_sha, "candidate_sha": "0" * 40,
                    "dirty": False, "fingerprint": fingerprint,
                    "ignored_inputs_sha256": None,
                    "acceptance_plan_sha256": None,
                    "catalog_sha256": review_cache.file_sha256(catalog),
                },
            },
            "catalog": {
                **base_ctx,
                "verification_preflight": {
                    "base_sha": self.base_sha, "candidate_sha": head,
                    "dirty": False, "fingerprint": fingerprint,
                    "ignored_inputs_sha256": None,
                    "acceptance_plan_sha256": None,
                    "catalog_sha256": review_cache.file_sha256(catalog),
                },
                "review_verified_catalog_sha256": "0" * 64,
            },
        }
        with closing(store.connect(config.db_path)) as conn, \
                patch.object(verifiers, "run_cli", side_effect=AssertionError("verifier must not start")):
            for name, ctx in cases.items():
                with self.subTest(case=name):
                    run_id = f"run-stale-evidence-{name}"
                    store.create_run(
                        conn, run_id=run_id, plan_id="plan", task_id="BRANCH-REVIEW",
                        repo_root=str(self.repo), base_sha=self.base_sha,
                        context=ctx, authorized=True, max_retries=0, now=1000,
                    )
                    run = None
                    for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "VERIFYING"):
                        run = store.commit_step(
                            conn, run_id, next_state=state, reason="fixture",
                            context=ctx, current_sha=head, now=1000,
                        )
                    state_machine._handle_verifying(conn, config, run, lambda: 1000)
                    stored = store.load_run(conn, run_id)
                    self.assertEqual(stored["state"], "BLOCKED")
                    event = store.list_transition_events(conn, run_id)[-1]
                    self.assertEqual(event["reason"], "policy_candidate_changed")

    def _approval_plan_files(self, head, prefix):
        root = self.state.parent
        plan_a = root / f"{prefix}-plan-a.json"
        plan_b = root / f"{prefix}-plan-b.json"
        plan_a.write_text(json.dumps(_bound_acceptance_plan(head, "original")), encoding="utf-8")
        plan_b_payload = _bound_acceptance_plan(head, "replacement")
        plan_b.write_text(json.dumps(plan_b_payload), encoding="utf-8")
        results_b = root / f"{prefix}-results-b.json"
        results_b.write_text(json.dumps(_acceptance_results(plan_b_payload)), encoding="utf-8")
        return plan_a, plan_b, results_b

    def _approval_spec(self, prefix, roles):
        spec_file = self.state.parent / f"{prefix}-spec.json"
        specs = []
        for role in roles:
            if role == "code-tester":
                specs.append({
                    "role": role, "strategy": "code-test-isolated",
                    "profile": "codex-sol", "copy_ignored_paths": [".env"],
                    "test_commands": ["true"], "required": True,
                })
            elif role == "code-reviewer":
                specs.append({
                    "role": role, "strategy": "code-review-deep",
                    "profile": "codex-sol", "copy_ignored_paths": [".env"],
                    "required": True,
                })
            elif role == "gui-live-checker":
                specs.append({
                    "role": role, "strategy": "gui-live",
                    "profile": "codex-sol", "required": True,
                })
            else:
                specs.append({
                    "role": role, "strategy": "standard", "read_only": True,
                    "profile": "codex-sol", "required": True,
                })
        spec_file.write_text(json.dumps(specs), encoding="utf-8")
        return spec_file

    def test_approve_plan_replacement_reuses_completed_code_checks_for_unchanged_inputs(self):
        head = self.commit("docs/review.md", "# Candidate")
        (self.repo / ".git" / "info" / "exclude").write_text(".env\n", encoding="utf-8")
        env_file = self.repo / ".env"
        env_file.write_text("TOKEN=original\n", encoding="utf-8")
        plan_a, plan_b, results_b = self._approval_plan_files(head, "reuse")
        spec_file = self._approval_spec("reuse", ["code-tester", "code-reviewer", "gui-live-checker"])
        catalog = self._write_catalog()
        readiness = self.state / "no-readiness.json"
        calls = []

        def fake_specialized(conn, config, run, ctx, spec, **kwargs):
            role = spec["role"]
            calls.append(role)
            if role == "gui-live-checker" and not ctx.get("live_gui_authorized"):
                return [], "paused_approval", "awaiting_live_gui_authorization"
            ctx.setdefault("verification_results", {})[role] = {
                "role": role, "verdict": "pass", "findings": [],
                "checked_sha": run["current_sha"], "evidence": ["fixture"],
                "unverified_items": [], "review_base_sha": self.base_sha,
            }
            if role == "code-reviewer":
                ctx.setdefault("verifier_substeps", {})[role] = {
                    "finders": {
                        "finder1": {"verdict": "pass", "call": calls.count(role)},
                        "finder2": {"verdict": "pass"},
                    },
                }
            return [], "done", None

        args = (
            "review", "--repo", str(self.repo), "--stage", "pr",
            "--base", self.base_sha, "--run-id", "run-approve-reuse",
            "--verify-spec", str(spec_file), "--acceptance-plan", str(plan_a),
            "--catalog", str(catalog),
        )
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(verifiers, "run_specialized_verifier", side_effect=fake_specialized):
            code, paused = self.runner(*args)
            self.assertEqual(code, 11, paused)
            self.assertEqual(paused["state"], "PAUSED_APPROVAL")
            self.assertEqual(calls, ["code-tester", "code-reviewer", "gui-live-checker"])
            with closing(store.connect(self.state / "runner.sqlite3")) as conn:
                old_ctx = store.load_run(conn, "run-approve-reuse")["context"]
            old_results = old_ctx["verification_results"]
            old_substeps = old_ctx["verifier_substeps"]
            approve_code, approved = self.runner(
                "approve", "--run-id", "run-approve-reuse",
                "--acceptance-plan", str(plan_b), "--acceptance-results", str(results_b),
                "--run-now",
            )
        self.assertEqual(approve_code, 0, approved)
        self.assertEqual(approved["state"], "DONE")
        self.assertEqual(calls[3:], ["gui-live-checker"])
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            ctx = store.load_run(conn, "run-approve-reuse")["context"]
        self.assertEqual(ctx["verification_results"]["code-tester"], old_results["code-tester"])
        self.assertEqual(ctx["verification_results"]["code-reviewer"], old_results["code-reviewer"])
        self.assertEqual(ctx["verifier_substeps"], old_substeps)
        self.assertEqual(
            ctx["verifier_substeps"]["code-reviewer"]["finders"]["finder1"]["call"], 1,
        )
        evidence = ctx.get("verification_preflight") or ctx.get("review_checked_snapshot")
        self.assertIsInstance(evidence, dict)
        self.assertEqual(
            evidence.get("ignored_inputs_sha256"),
            state_machine.snapshot_ignored_paths(self.repo, [".env"]),
        )

    def test_approve_plan_replacement_with_changed_ignored_input_revalidates_completed_checks(self):
        head = self.commit("docs/review.md", "# Candidate")
        (self.repo / ".git" / "info" / "exclude").write_text(".env\n", encoding="utf-8")
        env_file = self.repo / ".env"
        env_file.write_text("TOKEN=original\n", encoding="utf-8")
        plan_a, plan_b, results_b = self._approval_plan_files(head, "changed")
        spec_file = self._approval_spec("changed", ["code-tester", "code-reviewer", "gui-live-checker"])
        catalog = self._write_catalog()
        readiness = self.state / "no-readiness.json"
        calls = []

        def fake_specialized(conn, config, run, ctx, spec, **kwargs):
            role = spec["role"]
            calls.append(role)
            if role == "gui-live-checker" and not ctx.get("live_gui_authorized"):
                return [], "paused_approval", "awaiting_live_gui_authorization"
            ctx.setdefault("verification_results", {})[role] = {
                "role": role, "verdict": "pass", "findings": [],
                "checked_sha": run["current_sha"], "evidence": ["fixture"],
                "unverified_items": [], "review_base_sha": self.base_sha,
            }
            if role == "code-reviewer":
                ctx.setdefault("verifier_substeps", {})[role] = {
                    "finders": {
                        "finder1": {"verdict": "pass", "call": calls.count(role)},
                        "finder2": {"verdict": "pass"},
                    },
                }
            return [], "done", None

        args = (
            "review", "--repo", str(self.repo), "--stage", "pr",
            "--base", self.base_sha, "--run-id", "run-approve-changed",
            "--verify-spec", str(spec_file), "--acceptance-plan", str(plan_a),
            "--catalog", str(catalog),
        )
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(verifiers, "run_specialized_verifier", side_effect=fake_specialized):
            code, paused = self.runner(*args)
            self.assertEqual(code, 11, paused)
            self.assertEqual(paused["state"], "PAUSED_APPROVAL")
            self.assertEqual(calls, ["code-tester", "code-reviewer", "gui-live-checker"])
            before = list(calls)
            with closing(store.connect(self.state / "runner.sqlite3")) as conn:
                old_ctx = store.load_run(conn, "run-approve-changed")["context"]
                old_attempts = store.list_step_attempts(conn, "run-approve-changed")
                old_events = store.list_transition_events(conn, "run-approve-changed")
            old_evidence = old_ctx.get("verification_preflight") or old_ctx.get("review_checked_snapshot")
            self.assertIsInstance(old_evidence, dict)
            new_ignored_fp = None
            env_file.write_text("TOKEN=changed\n", encoding="utf-8")
            new_ignored_fp = state_machine.snapshot_ignored_paths(self.repo, [".env"])
            self.assertNotEqual(old_evidence.get("ignored_inputs_sha256"), new_ignored_fp)
            approve_code, approved = self.runner(
                "approve", "--run-id", "run-approve-changed",
                "--acceptance-plan", str(plan_b), "--acceptance-results", str(results_b),
                "--run-now",
            )
        self.assertEqual(approve_code, 0, approved)
        self.assertEqual(approved["state"], "DONE")
        self.assertEqual(
            calls[len(before):], ["code-tester", "code-reviewer", "gui-live-checker"],
        )
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            stored = store.load_run(conn, "run-approve-changed")
            events = store.list_transition_events(conn, "run-approve-changed")
            attempts = store.list_step_attempts(conn, "run-approve-changed")
        self.assertEqual(events[:len(old_events)], old_events)
        self.assertEqual(attempts[:len(old_attempts)], old_attempts)
        ctx = stored["context"]
        self.assertEqual(ctx.get("acceptance_plan_path"), str(plan_b.resolve()))
        self.assertEqual(
            ctx["verifier_substeps"]["code-reviewer"]["finders"]["finder1"]["call"], 2,
        )
        evidence = ctx.get("verification_preflight") or ctx.get("review_checked_snapshot")
        self.assertIsInstance(evidence, dict)
        self.assertEqual(evidence.get("ignored_inputs_sha256"), new_ignored_fp)
        self.assertTrue(stored["context"]["gate_summary"]["passed"])
        self.assertEqual(ctx.get("review_settings_id"), review_cache.review_settings_id(ctx))
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(verifiers, "run_specialized_verifier",
                             side_effect=AssertionError("reuse must not run verifier")):
            reuse_code, reused = self.pr_review(
                "run-approve-changed", "--verify-spec", str(spec_file),
                "--acceptance-plan", str(plan_b), "--catalog", str(catalog),
                "--authorize-live-gui",
            )
        self.assertEqual(reuse_code, 0, reused)
        self.assertEqual(reused["run_id"], "run-approve-changed")
        self.assertEqual(reused["state"], "DONE")

    def test_approve_plan_replacement_dirty_untracked_change_revalidates_and_reuses(self):
        head = self.commit("docs/review.md", "# Candidate")
        draft = self.repo / "draft.txt"
        draft.write_text("draft-v1\n", encoding="utf-8")
        plan_a, plan_b, results_b = self._approval_plan_files(head, "dirty")
        spec_file = self._approval_spec("dirty", ["code-tester", "gui-live-checker"])
        catalog = self._write_catalog()
        readiness = self.state / "no-readiness.json"
        calls = []

        def fake_specialized(conn, config, run, ctx, spec, **kwargs):
            role = spec["role"]
            calls.append(role)
            if role == "gui-live-checker" and not ctx.get("live_gui_authorized"):
                return [], "paused_approval", "awaiting_live_gui_authorization"
            ctx.setdefault("verification_results", {})[role] = {
                "role": role, "verdict": "pass", "findings": [],
                "checked_sha": run["current_sha"], "evidence": ["fixture"],
                "unverified_items": [], "review_base_sha": self.base_sha,
            }
            return [], "done", None

        args = (
            "review", "--repo", str(self.repo), "--stage", "pr",
            "--base", self.base_sha, "--run-id", "run-approve-dirty",
            "--verify-spec", str(spec_file), "--acceptance-plan", str(plan_a),
            "--catalog", str(catalog),
        )
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(verifiers, "run_specialized_verifier", side_effect=fake_specialized):
            code, paused = self.runner(*args)
            self.assertEqual(code, 11, paused)
            with closing(store.connect(self.state / "runner.sqlite3")) as conn:
                old_ctx = store.load_run(conn, "run-approve-dirty")["context"]
            self.assertIsNotNone(old_ctx.get("review_worktree"))
            before = list(calls)
            draft.write_text("draft-v2\n", encoding="utf-8")
            approve_code, approved = self.runner(
                "approve", "--run-id", "run-approve-dirty",
                "--acceptance-plan", str(plan_b), "--acceptance-results", str(results_b),
                "--run-now",
            )
        self.assertEqual(approve_code, 0, approved)
        self.assertEqual(approved["state"], "DONE")
        self.assertEqual(calls[len(before):], ["code-tester", "gui-live-checker"])
        expected_worktree = state_machine._policy_snapshot(str(self.repo), head)
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            ctx = store.load_run(conn, "run-approve-dirty")["context"]
        self.assertNotEqual(old_ctx.get("review_worktree"), expected_worktree)
        self.assertEqual(ctx.get("review_worktree"), expected_worktree)
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(verifiers, "run_specialized_verifier",
                             side_effect=AssertionError("reuse must not run verifier")):
            reuse_code, reused = self.pr_review(
                "run-approve-dirty", "--verify-spec", str(spec_file),
                "--acceptance-plan", str(plan_b), "--catalog", str(catalog),
                "--authorize-live-gui",
            )
        self.assertEqual(reuse_code, 0, reused)
        self.assertEqual(reused["run_id"], "run-approve-dirty")
        self.assertEqual(reused["state"], "DONE")

    def test_approve_plan_replacement_with_changed_input_preserves_failure_record(self):
        head = self.commit("docs/review.md", "# Candidate")
        (self.repo / ".git" / "info" / "exclude").write_text(".env\n", encoding="utf-8")
        env_file = self.repo / ".env"
        env_file.write_text("TOKEN=original\n", encoding="utf-8")
        plan_a, plan_b, results_b = self._approval_plan_files(head, "failure")
        spec_file = self._approval_spec("failure", ["code-tester", "gui-live-checker"])
        catalog = self._write_catalog()
        readiness = self.state / "no-readiness.json"
        calls = []

        def fake_specialized(conn, config, run, ctx, spec, **kwargs):
            role = spec["role"]
            calls.append(role)
            if role == "gui-live-checker" and not ctx.get("live_gui_authorized"):
                return [], "paused_approval", "awaiting_live_gui_authorization"
            verdict = "fail" if role == "code-tester" else "pass"
            ctx.setdefault("verification_results", {})[role] = {
                "role": role, "verdict": verdict,
                "findings": ["BLOCKER: stale failure"] if verdict == "fail" else [],
                "checked_sha": run["current_sha"], "evidence": ["fixture"],
                "unverified_items": [], "review_base_sha": self.base_sha,
            }
            return [], "done", None

        args = (
            "review", "--repo", str(self.repo), "--stage", "pr",
            "--base", self.base_sha, "--run-id", "run-approve-failure",
            "--verify-spec", str(spec_file), "--acceptance-plan", str(plan_a),
            "--catalog", str(catalog),
        )
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(verifiers, "run_specialized_verifier", side_effect=fake_specialized):
            code, paused = self.runner(*args)
            self.assertEqual(code, 11, paused)
            before = list(calls)
            with closing(store.connect(self.state / "runner.sqlite3")) as conn:
                old_ctx = store.load_run(conn, "run-approve-failure")["context"]
            env_file.write_text("TOKEN=changed\n", encoding="utf-8")
            approve_code, blocked = self.runner(
                "approve", "--run-id", "run-approve-failure",
                "--acceptance-plan", str(plan_b), "--acceptance-results", str(results_b),
                "--run-now",
            )
        self.assertEqual(approve_code, 1, blocked)
        self.assertEqual(blocked["state"], "BLOCKED")
        self.assertEqual(calls[len(before):], ["gui-live-checker"])
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            ctx = store.load_run(conn, "run-approve-failure")["context"]
        self.assertEqual(
            ctx["verification_results"]["code-tester"],
            old_ctx["verification_results"]["code-tester"],
        )
        self.assertEqual(ctx["verification_results"]["code-tester"]["verdict"], "fail")
        self.assertIn("BLOCKER: stale failure", ctx["verification_results"]["code-tester"]["findings"])
        evidence = ctx.get("verification_preflight") or ctx.get("review_checked_snapshot")
        self.assertEqual(
            evidence.get("ignored_inputs_sha256"),
            state_machine.snapshot_ignored_paths(self.repo, [".env"]),
        )

    def test_approve_plan_replacement_with_changed_candidate_blocks_and_preserves_evidence(self):
        head = self.commit("docs/review.md", "# Candidate")
        plan_a, plan_b, results_b = self._approval_plan_files(head, "candidate")
        spec_file = self._approval_spec("candidate", ["code-tester", "gui-live-checker"])
        catalog = self._write_catalog()
        readiness = self.state / "no-readiness.json"
        calls = []

        def fake_specialized(conn, config, run, ctx, spec, **kwargs):
            role = spec["role"]
            calls.append(role)
            if role == "gui-live-checker" and not ctx.get("live_gui_authorized"):
                return [], "paused_approval", "awaiting_live_gui_authorization"
            ctx.setdefault("verification_results", {})[role] = {
                "role": role, "verdict": "pass", "findings": [],
                "checked_sha": run["current_sha"], "evidence": ["fixture"],
                "unverified_items": [], "review_base_sha": self.base_sha,
            }
            return [], "done", None

        args = (
            "review", "--repo", str(self.repo), "--stage", "pr",
            "--base", self.base_sha, "--run-id", "run-approve-candidate",
            "--verify-spec", str(spec_file), "--acceptance-plan", str(plan_a),
            "--catalog", str(catalog),
        )
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(verifiers, "run_specialized_verifier", side_effect=fake_specialized):
            code, paused = self.runner(*args)
            self.assertEqual(code, 11, paused)
            before = list(calls)
            with closing(store.connect(self.state / "runner.sqlite3")) as conn:
                old_ctx = store.load_run(conn, "run-approve-candidate")["context"]
                old_events = store.list_transition_events(conn, "run-approve-candidate")
                old_attempts = store.list_step_attempts(conn, "run-approve-candidate")
            self.commit("docs/new-candidate.md", "# Changed while waiting")
            with patch.object(state_machine, "drive",
                              side_effect=AssertionError("drive must not run")), \
                    patch.object(verifiers, "run_specialized_verifier",
                                 side_effect=AssertionError("verifier must not run")), \
                    patch.object(state_machine, "run_cli",
                                 side_effect=AssertionError("model must not run")), \
                    patch.object(state_machine.integrations, "run_verification_command",
                                 side_effect=AssertionError("tool must not run")):
                approve_code, rejected = self.runner(
                    "approve", "--run-id", "run-approve-candidate",
                    "--acceptance-plan", str(plan_b), "--acceptance-results", str(results_b),
                    "--run-now",
                )
        self.assertEqual(approve_code, 2, rejected)
        self.assertEqual(rejected.get("status"), "error")
        self.assertEqual(rejected.get("error"), "approval_input_rejected")
        self.assertEqual(calls, before)
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            stored = store.load_run(conn, "run-approve-candidate")
            self.assertEqual(stored["state"], "PAUSED_APPROVAL")
            self.assertEqual(store.list_transition_events(conn, "run-approve-candidate"), old_events)
            self.assertEqual(store.list_step_attempts(conn, "run-approve-candidate"), old_attempts)
        self.assertEqual(stored["context"], old_ctx)
        self.assertEqual(stored["context"].get("acceptance_plan_path"), str(plan_a.resolve()))

    def test_nonreview_approve_plan_replacement_changed_ignored_input_revalidates(self):
        head = self.commit("docs/review.md", "# Candidate")
        (self.repo / ".git" / "info" / "exclude").write_text(".env\n", encoding="utf-8")
        env_file = self.repo / ".env"
        env_file.write_text("TOKEN=original\n", encoding="utf-8")
        plan_a, plan_b, results_b = self._approval_plan_files(head, "nonreview")
        spec_file = self._approval_spec(
            "nonreview", ["code-reviewer", "code-tester", "gui-live-checker"],
        )
        catalog = self._write_catalog()
        readiness = self.state / "no-readiness.json"
        task = {
            "task_id": "task1", "title": "Task", "goal": "Do work",
            "depends_on": [], "acceptance": ["ok"], "verification": [],
            "write_paths": [], "read_paths": [], "resources": [],
            "required_tools": ["repository", "shell"], "environment": "local",
            "role": "worker",
        }
        plan = {
            "schema_version": 1, "plan_id": "plan", "project_root": str(self.repo),
            "goal": "Do work", "tasks": [task],
        }
        plan_file = self.state.parent / "nonreview-plan.json"
        plan_file.write_text(json.dumps(plan), encoding="utf-8")
        candidate = {
            "id": "codex-sol", "executor": "codex", "model": "test-model",
            "effort": "high", "environment": "local", "quota_group": "test-group",
        }
        selector_task_id = integrations.build_selector_input(plan, task)["task_id"]
        calls = []

        def validate_plan(config, plan_path, *, catalog_path):
            return 0, {"status": "valid", "selector_contract": {"tasks": [{
                "task_id": "task1", "selector_task_id": selector_task_id,
            }]}}, ""

        def recommend_model(config, **kwargs):
            return 0, {
                "status": "assigned", "selection": candidate,
                "fallbacks": [], "assessment": {},
            }, ""

        def worker(request, config):
            self.assertEqual(request.step_name, "exec")
            return CliResult(
                status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                stderr_log_path=None, error_detail=None, retry_after_sec=None,
                structured_output={
                    "status": "completed", "changed_files": [], "commit_sha": None,
                    "test_summary": "ok", "remaining_issues": [], "question": None,
                },
            )

        def fake_specialized(conn, config, run, ctx, spec, **kwargs):
            role = spec["role"]
            calls.append(role)
            if role == "gui-live-checker" and not ctx.get("live_gui_authorized"):
                return [], "paused_approval", "awaiting_live_gui_authorization"
            ctx.setdefault("verification_results", {})[role] = {
                "role": role, "verdict": "pass", "findings": [],
                "checked_sha": run["current_sha"], "evidence": ["fixture"],
                "unverified_items": [], "review_base_sha": head,
            }
            if role == "code-reviewer":
                ctx.setdefault("verifier_substeps", {})[role] = {
                    "finders": {
                        "finder1": {"verdict": "pass", "call": calls.count(role)},
                        "finder2": {"verdict": "pass"},
                    },
                }
            return [], "done", None

        config = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
        with closing(store.connect(config.db_path)) as conn, \
                patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(state_machine, "_resolve_selector_paths", return_value=(
                    str(catalog), None, str(self.state / "selector.sqlite3"),
                )), \
                patch.object(integrations, "validate_plan", side_effect=validate_plan), \
                patch.object(integrations, "recommend_model", side_effect=recommend_model), \
                patch.object(integrations, "check_candidates", return_value=(
                    0, {"candidates": [candidate]}, "",
                )), \
                patch.object(state_machine, "run_cli", side_effect=worker), \
                patch.object(verifiers, "run_specialized_verifier", side_effect=fake_specialized):
            started = state_machine.start_run(
                conn, config, run_id="run-nonreview-approve",
                plan_path=str(plan_file), task_id="task1",
                repo_root=str(self.repo), catalog_path=str(catalog),
                acceptance_plan_path=str(plan_a), verify_spec_path=str(spec_file),
                stage="slice", authorized=True, now_fn=lambda: 2000,
            )
            self.assertEqual(started["state"], "PAUSED_APPROVAL", started)
            self.assertEqual(calls, ["code-reviewer", "code-tester", "gui-live-checker"])
            before = list(calls)
            env_file.write_text("TOKEN=changed\n", encoding="utf-8")
            new_ignored_fp = state_machine.snapshot_ignored_paths(self.repo, [".env"])
            approved = state_machine.approve_run(
                conn, config, "run-nonreview-approve",
                acceptance_plan_path=str(plan_b),
                acceptance_results_path=str(results_b),
                run_now=True, now_fn=lambda: 2100,
            )
            self.assertEqual(approved["state"], "DONE", approved)
            self.assertEqual(
                calls[len(before):], ["code-reviewer", "code-tester", "gui-live-checker"],
            )
            ctx = store.load_run(conn, "run-nonreview-approve")["context"]
        self.assertFalse(ctx.get("review_only"))
        self.assertEqual(
            ctx["verifier_substeps"]["code-reviewer"]["finders"]["finder1"]["call"], 2,
        )
        evidence = ctx.get("verification_preflight") or ctx.get("review_checked_snapshot")
        self.assertIsInstance(evidence, dict)
        self.assertEqual(evidence.get("ignored_inputs_sha256"), new_ignored_fp)

    def test_merge_init_gui_blocked_same_request_reuses_explicit_and_default_ids(self):
        candidate = self.commit("docs/review.md", "# Candidate")
        catalog = self._write_catalog()
        readiness = self.state / "no-readiness.json"
        failure = {"gui-merge": {"reason": "missing_gui_evidence"}}
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(state_machine.merge_gui, "check", return_value=failure):
            for requested_id in (None, "run-gui-blocked"):
                seen = []
                for _ in range(3):
                    args = [
                        "review", "--repo", str(self.repo), "--stage", "merge",
                        "--base", self.base_sha, "--candidate-sha", candidate,
                        "--catalog", str(catalog),
                    ]
                    if requested_id is not None:
                        args.extend(["--run-id", requested_id])
                    code, result = self.runner(*args)
                    self.assertEqual(code, 1, result)
                    self.assertEqual(result["state"], "BLOCKED")
                    self.assertEqual(result["gate_summary"]["failures"][0]["reason"], "missing_gui_evidence")
                    seen.append(result["run_id"])
                self.assertEqual(len(set(seen)), 1, seen)
                if requested_id is not None:
                    self.assertEqual(seen[0], requested_id)
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            rows = conn.execute("SELECT run_id, context_json FROM runs").fetchall()
        self.assertEqual(len(rows), 2)
        for row in rows:
            ctx = json.loads(row["context_json"])
            self.assertNotIn("retry_of_legacy_run", ctx)
            self.assertIn("catalog_sha256", ctx)

    def test_merge_init_gui_blocked_legacy_run_gets_single_successor_and_preserves_audit(self):
        candidate = self.commit("docs/review.md", "# Candidate")
        catalog = self._write_catalog()
        readiness = self.state / "no-readiness.json"
        failure = {"gui-merge": {"reason": "missing_gui_evidence"}}
        args = [
            "review", "--repo", str(self.repo), "--stage", "merge",
            "--base", self.base_sha, "--candidate-sha", candidate,
            "--catalog", str(catalog), "--run-id", "run-gui-legacy",
        ]
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(state_machine.merge_gui, "check", return_value=failure):
            code, original = self.runner(*args)
            self.assertEqual(code, 1, original)
            with closing(store.connect(self.state / "runner.sqlite3")) as conn:
                row = store.load_run(conn, "run-gui-legacy")
                ctx = row["context"]
                ctx.pop("catalog_sha256", None)
                ctx.pop("review_verified_catalog_sha256", None)
                with store.transaction(conn):
                    conn.execute(
                        "UPDATE runs SET context_json=? WHERE run_id=?",
                        (json.dumps(ctx, ensure_ascii=False), "run-gui-legacy"),
                    )
            code, successor = self.runner(*args)
            self.assertEqual(code, 1, successor)
            self.assertNotEqual(successor["run_id"], "run-gui-legacy")
            self.assertEqual(successor["state"], "BLOCKED")
            code, repeated = self.runner(*args)
        self.assertEqual(code, 1, repeated)
        self.assertEqual(repeated["run_id"], successor["run_id"])
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            kept = store.load_run(conn, "run-gui-legacy")
            new = store.load_run(conn, successor["run_id"])
            count = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        self.assertEqual(count, 2)
        self.assertEqual(kept["state"], "BLOCKED")
        self.assertNotIn("catalog_sha256", kept["context"])
        self.assertEqual(kept["context"]["gate_summary"]["failures"][0]["reason"], "missing_gui_evidence")
        self.assertEqual(new["context"].get("retry_of_legacy_run"), "run-gui-legacy")
        self.assertIn("catalog_sha256", new["context"])

    def test_merge_init_gui_blocked_stale_or_restored_catalog_fails_closed_then_reuses(self):
        candidate = self.commit("docs/review.md", "# Candidate")
        catalog = self._write_catalog()
        original_catalog = catalog.read_text(encoding="utf-8")
        readiness = self.state / "no-readiness.json"
        failure = {"gui-merge": {"reason": "missing_gui_evidence"}}
        args = [
            "review", "--repo", str(self.repo), "--stage", "merge",
            "--base", self.base_sha, "--candidate-sha", candidate,
            "--catalog", str(catalog), "--run-id", "run-gui-stale",
        ]
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(state_machine.merge_gui, "check", return_value=failure):
            code, first = self.runner(*args)
            self.assertEqual(code, 1, first)
            catalog.write_text(json.dumps({"profiles": [{
                "id": "codex-sol", "executor": "codex", "model": "changed-model",
                "effort": "high", "environment": "local", "quota_group": "test-group",
                "availability": "available", "capability_tier": 2,
                "tools": ["repository", "shell"],
            }]}), encoding="utf-8")
            code, collision = self.runner(*args)
            self.assertEqual(code, 2, collision)
            self.assertEqual(collision.get("error"), "review_run_identity_mismatch:run-gui-stale")
            with closing(store.connect(self.state / "runner.sqlite3")) as conn:
                stored = store.load_run(conn, "run-gui-stale")
            self.assertEqual(stored["state"], "BLOCKED")
            self.assertEqual(stored["context"]["gate_summary"]["failures"][0]["reason"], "missing_gui_evidence")
            catalog.write_text(original_catalog, encoding="utf-8")
            code, reused = self.runner(*args)
            self.assertEqual(code, 1, reused)
            self.assertEqual(reused["run_id"], "run-gui-stale")
            self.assertEqual(reused["state"], "BLOCKED")
            code, goal_collision = self.runner(*args, "--goal", "A different merge goal")
            self.assertEqual(code, 2, goal_collision)
            self.assertEqual(goal_collision.get("error"), "review_run_identity_mismatch:run-gui-stale")
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            count = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        self.assertEqual(count, 1)

    def test_approve_settings_fingerprint_includes_live_gui_authorization(self):
        head = self.commit("docs/review.md", "# Candidate")
        root = self.state.parent
        plan = root / "approve-settings-plan.json"
        plan.write_text(json.dumps(_bound_acceptance_plan(head, "original")), encoding="utf-8")
        spec_file = root / "approve-settings-spec.json"
        spec_file.write_text(json.dumps([{
            "role": "gui-checker", "strategy": "gui-external", "required": True,
        }]), encoding="utf-8")
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("no model needed")):
            code, paused = self.pr_review(
                "run-approve-settings", "--verify-spec", str(spec_file),
                "--acceptance-plan", str(plan),
            )
        self.assertEqual(code, 11, paused)
        self.assertEqual(paused["state"], "PAUSED_APPROVAL")
        approve_code, approved = self.runner(
            "approve", "--run-id", "run-approve-settings", "--authorize-live-gui",
        )
        self.assertEqual(approve_code, 0, approved)
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            ctx = store.load_run(conn, "run-approve-settings")["context"]
        self.assertTrue(ctx.get("live_gui_authorized"))
        self.assertEqual(ctx.get("review_settings_id"), review_cache.review_settings_id(ctx))
        self.assertNotEqual(
            ctx.get("review_settings_id"),
            review_cache.review_settings_id({**ctx, "live_gui_authorized": False}),
        )
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("no model needed")):
            with_flag_code, with_flag = self.pr_review(
                "run-approve-settings", "--verify-spec", str(spec_file),
                "--acceptance-plan", str(plan), "--authorize-live-gui",
            )
        self.assertEqual(with_flag_code, 1, with_flag)
        self.assertEqual(with_flag["state"], "VERIFYING")
        no_flag_code, no_flag = self.pr_review(
            "run-approve-settings", "--verify-spec", str(spec_file),
            "--acceptance-plan", str(plan),
        )
        self.assertEqual(no_flag_code, 2, no_flag)
        self.assertEqual(no_flag.get("error"), "review_run_identity_mismatch:run-approve-settings")

    def test_merge_legacy_run_without_saved_catalog_identity_is_not_reused(self):
        candidate = self.commit("docs/review.md", "# Candidate")
        catalog = self._write_catalog()
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("no model for prose-only diff")):
            code, first = self.runner(
                "review", "--repo", str(self.repo), "--stage", "merge",
                "--base", self.base_sha, "--candidate-sha", candidate, "--catalog", str(catalog),
            )
        self.assertEqual(code, 0, first)
        self.assertEqual(first["state"], "DONE")
        catalog.write_text(json.dumps({"profiles": [{
            "id": "codex-sol", "executor": "codex", "model": "different-model",
            "effort": "high", "environment": "local", "quota_group": "test-group",
            "availability": "available", "capability_tier": 2, "tools": ["repository", "shell"],
        }]}), encoding="utf-8")
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            ctx = store.load_run(conn, first["run_id"])["context"]
            ctx.pop("merge_settings_id", None)
            ctx.pop("catalog_sha256", None)
            ctx.pop("review_verified_catalog_sha256", None)
            with store.transaction(conn):
                conn.execute(
                    "UPDATE runs SET context_json=? WHERE run_id=?",
                    (json.dumps(ctx, ensure_ascii=False), first["run_id"]),
                )
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("no model for prose-only diff")):
            code, reissued = self.runner(
                "review", "--repo", str(self.repo), "--stage", "merge",
                "--base", self.base_sha, "--candidate-sha", candidate, "--catalog", str(catalog),
            )
        self.assertEqual(code, 0, reissued)
        self.assertEqual(reissued["state"], "DONE")
        self.assertNotEqual(reissued["run_id"], first["run_id"])
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            original = store.load_run(conn, first["run_id"])
            successor = store.load_run(conn, reissued["run_id"])
        self.assertEqual(original["state"], "DONE")
        self.assertNotIn("catalog_sha256", original["context"])
        self.assertEqual(successor["context"].get("retry_of_legacy_run"), first["run_id"])
        # The preserved legacy audit and the new review both remain reusable by
        # their own identities; repeated review converges on the successor.
        with patch.object(verifiers, "run_cli", side_effect=AssertionError("no model for prose-only diff")):
            code, repeated = self.runner(
                "review", "--repo", str(self.repo), "--stage", "merge",
                "--base", self.base_sha, "--candidate-sha", candidate, "--catalog", str(catalog),
            )
        self.assertEqual(code, 0, repeated)
        self.assertEqual(repeated["run_id"], reissued["run_id"])

    def test_no_policy_profile_change_during_review_is_not_reused_after_restore(self):
        self.git("rm", "-q", ".omb-runner.json")
        self.git("commit", "-q", "-m", "drop policy")
        base_no_policy = self.git("rev-parse", "HEAD")
        head = self.commit("docs/review.md", "# Candidate")
        profiles = self.state / "repo-profiles"
        profiles.mkdir(parents=True, exist_ok=True)
        profile_path = profiles / "repo.json"
        rule_a = {
            "name": "check-a", "when_paths": ["docs/review.md"],
            "commands": ["true"], "scope": "gating", "enforcement": "block",
        }
        rule_b = {
            "name": "check-b", "when_paths": ["docs/review.md"],
            "commands": ["true"], "scope": "gating", "enforcement": "block",
        }
        profile_path.write_text(json.dumps({"invariant_rules": [rule_a]}), encoding="utf-8")
        catalog = self._write_catalog()
        readiness = self.state / "no-readiness.json"
        spec_file = self.state.parent / "profile-spec.json"
        spec_file.write_text(json.dumps([{
            "role": "watcher", "strategy": "standard", "read_only": True,
            "profile": "codex-sol", "required": True,
        }]), encoding="utf-8")
        args = (
            "review", "--repo", str(self.repo), "--base", base_no_policy,
            "--catalog", str(catalog), "--verify-spec", str(spec_file),
            "--run-id", "run-profile-swap",
        )

        def fake_cli(request, config):
            self.assertEqual(request.step_name, "verify:watcher")
            profile_path.write_text(json.dumps({"invariant_rules": [rule_b]}), encoding="utf-8")
            return CliResult(
                status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                stderr_log_path=None, error_detail=None, retry_after_sec=None,
                structured_output={
                    "role": "watcher", "verdict": "pass", "findings": [],
                    "checked_sha": head, "evidence": ["docs/review.md"],
                    "unverified_items": [], "next_action": None,
                },
            )

        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(state_machine, "run_cli", side_effect=fake_cli), \
                patch.object(
                    state_machine.integrations, "run_verification_command",
                    wraps=state_machine.integrations.run_verification_command,
                ) as invariant:
            code, first = self.runner(*args)
        self.assertEqual(code, 0, first)
        self.assertEqual(first["state"], "DONE")
        # Profile A runs at verification preflight and profile B is re-read at gating.
        self.assertEqual(invariant.call_count, 2)
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            ctx = store.load_run(conn, "run-profile-swap")["context"]
        self.assertEqual(
            set(ctx["review_consumed_repo_profile_sha256s"]),
            {review_cache.profile_sha256({"invariant_rules": [rule_a]}),
             review_cache.profile_sha256({"invariant_rules": [rule_b]})},
        )
        self.assertEqual(
            ctx["verification_preflight"]["review_repo_profile_sha256"],
            review_cache.profile_sha256({"invariant_rules": [rule_a]}),
        )

        profile_path.write_text(json.dumps({"invariant_rules": [rule_a]}), encoding="utf-8")
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(state_machine, "run_cli", side_effect=AssertionError("reuse only")), \
                patch.object(
                    state_machine.integrations, "run_verification_command",
                    side_effect=AssertionError("reuse must not run invariant"),
                ):
            code, collision = self.runner(*args)
        self.assertEqual(code, 2, collision)
        self.assertEqual(collision.get("error"), "review_run_identity_mismatch:run-profile-swap")

    def test_no_policy_profile_unchanged_reuses_done(self):
        self.git("rm", "-q", ".omb-runner.json")
        self.git("commit", "-q", "-m", "drop policy")
        base_no_policy = self.git("rev-parse", "HEAD")
        head = self.commit("docs/review.md", "# Candidate")
        profiles = self.state / "repo-profiles"
        profiles.mkdir(parents=True, exist_ok=True)
        profile_path = profiles / "repo.json"
        profile_path.write_text(json.dumps({"invariant_rules": [{
            "name": "check-a", "when_paths": ["docs/review.md"],
            "commands": ["true"], "scope": "gating", "enforcement": "block",
        }]}), encoding="utf-8")
        catalog = self._write_catalog()
        readiness = self.state / "no-readiness.json"
        spec_file = self.state.parent / "profile-stable-spec.json"
        spec_file.write_text(json.dumps([{
            "role": "watcher", "strategy": "standard", "read_only": True,
            "profile": "codex-sol", "required": True,
        }]), encoding="utf-8")
        args = (
            "review", "--repo", str(self.repo), "--base", base_no_policy,
            "--catalog", str(catalog), "--verify-spec", str(spec_file),
            "--run-id", "run-profile-stable",
        )

        def fake_cli(request, config):
            return CliResult(
                status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                stderr_log_path=None, error_detail=None, retry_after_sec=None,
                structured_output={
                    "role": "watcher", "verdict": "pass", "findings": [],
                    "checked_sha": head, "evidence": ["docs/review.md"],
                    "unverified_items": [], "next_action": None,
                },
            )

        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(state_machine, "run_cli", side_effect=fake_cli), \
                patch.object(
                    state_machine.integrations, "run_verification_command",
                    wraps=state_machine.integrations.run_verification_command,
                ) as invariant:
            code, first = self.runner(*args)
        self.assertEqual(code, 0, first)
        self.assertEqual(first["state"], "DONE")
        self.assertEqual(invariant.call_count, 1)
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(state_machine, "run_cli", side_effect=AssertionError("reuse only")):
            code, second = self.runner(*args)
        self.assertEqual(code, 0, second)
        self.assertEqual(second["run_id"], "run-profile-stable")
        self.assertEqual(second["state"], "DONE")

    def test_specialized_verifier_external_profile_consumption_is_bound_to_reuse(self):
        self.git("rm", "-q", ".omb-runner.json")
        self.commit("docs/context-a.md", "# Context A\nContext A invariants\n")
        self.commit("docs/context-b.md", "# Context B\nContext B invariants\n")
        base_no_policy = self.git("rev-parse", "HEAD")
        head = self.commit("docs/review.md", "# Candidate")
        profiles = self.state / "repo-profiles"
        profiles.mkdir(parents=True, exist_ok=True)
        profile_path = profiles / "repo.json"
        profile_a = {"review_context_files": ["docs/context-a.md"]}
        profile_b = {"review_context_files": ["docs/context-b.md"]}
        profile_path.write_text(json.dumps(profile_a), encoding="utf-8")
        catalog = self._write_catalog()
        readiness = self.state / "no-readiness.json"
        spec_file = self.state.parent / "verifier-profile-spec.json"
        spec_file.write_text(json.dumps([{
            "role": "code-reviewer", "strategy": "code-review-deep",
            "profile": "codex-sol", "required": True,
        }]), encoding="utf-8")
        args = (
            "review", "--repo", str(self.repo), "--base", base_no_policy,
            "--catalog", str(catalog), "--verify-spec", str(spec_file),
            "--run-id", "run-verifier-profile-swap",
        )
        prompts = []

        def fake_cli(request, config):
            prompts.append(request.prompt)
            return CliResult(
                status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                stderr_log_path=None, error_detail=None, retry_after_sec=None,
                structured_output={
                    "role": "finder", "verdict": "pass", "findings": [],
                    "checked_sha": head, "evidence": ["docs/review.md"],
                    "unverified_items": [], "next_action": None,
                },
            )

        original_prepare = verifiers.prepare_deep_review

        def swap_profile_for_verifier(conn, config, run, ctx, spec, **kwargs):
            profile_path.write_text(json.dumps(profile_b), encoding="utf-8")
            try:
                return original_prepare(conn, config, run, ctx, spec, **kwargs)
            finally:
                profile_path.write_text(json.dumps(profile_a), encoding="utf-8")

        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(verifiers, "run_cli", side_effect=fake_cli), \
                patch.object(
                    verifiers, "prepare_deep_review",
                    side_effect=swap_profile_for_verifier,
                ):
            code, first = self.runner(*args)
        self.assertEqual(code, 0, first)
        self.assertEqual(first["state"], "DONE")
        finder_prompts = [p for p in prompts if "Finder 1" in p or "Finder 2" in p]
        self.assertGreaterEqual(len(finder_prompts), 2)
        for prompt in finder_prompts:
            self.assertIn("Context B invariants", prompt)
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            ctx = store.load_run(conn, "run-verifier-profile-swap")["context"]
        self.assertIn(review_cache.profile_sha256(profile_b), ctx["review_consumed_repo_profile_sha256s"])
        self.assertIn(review_cache.profile_sha256(profile_a), ctx["review_consumed_repo_profile_sha256s"])

        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(verifiers, "run_cli", side_effect=AssertionError("reuse only")), \
                patch.object(
                    verifiers, "prepare_deep_review",
                    side_effect=AssertionError("reuse must not run verifier"),
                ):
            replay_code, collision = self.runner(*args)
        self.assertEqual(replay_code, 2, collision)
        self.assertEqual(collision.get("error"), "review_run_identity_mismatch:run-verifier-profile-swap")

    def test_nonreview_approval_allows_unrelated_catalog_addition_and_applies_plan(self):
        head = self.commit("docs/review.md", "# Candidate")
        plan_a, plan_b, results_b = self._approval_plan_files(head, "nonreview-catalog")
        spec_file = self._approval_spec("nonreview-catalog", ["code-reviewer", "gui-live-checker"])
        catalog = self._write_catalog()
        changed_catalog = json.loads(catalog.read_text(encoding="utf-8"))
        changed_catalog["profiles"].append({
            "id": "unrelated-profile", "executor": "codex", "model": "unrelated",
            "effort": "low", "environment": "local", "quota_group": "other",
            "availability": "available", "capability_tier": 1, "tools": ["shell"],
        })
        readiness = self.state / "no-readiness.json"
        task = {
            "task_id": "task1", "title": "Task", "goal": "Do work",
            "depends_on": [], "acceptance": ["ok"], "verification": [],
            "write_paths": [], "read_paths": [], "resources": [],
            "required_tools": ["repository", "shell"], "environment": "local",
            "role": "worker",
        }
        plan = {
            "schema_version": 1, "plan_id": "plan", "project_root": str(self.repo),
            "goal": "Do work", "tasks": [task],
        }
        plan_file = self.state.parent / "nonreview-catalog-plan.json"
        plan_file.write_text(json.dumps(plan), encoding="utf-8")
        candidate = {
            "id": "codex-sol", "executor": "codex", "model": "test-model",
            "effort": "high", "environment": "local", "quota_group": "test-group",
        }
        selector_task_id = integrations.build_selector_input(plan, task)["task_id"]
        calls = []

        def validate_plan(config, plan_path, *, catalog_path):
            return 0, {"status": "valid", "selector_contract": {"tasks": [{
                "task_id": "task1", "selector_task_id": selector_task_id,
            }]}}, ""

        def recommend_model(config, **kwargs):
            return 0, {
                "status": "assigned", "selection": candidate,
                "fallbacks": [], "assessment": {},
            }, ""

        def worker(request, config):
            return CliResult(
                status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                stderr_log_path=None, error_detail=None, retry_after_sec=None,
                structured_output={
                    "status": "completed", "changed_files": [], "commit_sha": None,
                    "test_summary": "ok", "remaining_issues": [], "question": None,
                },
            )

        def fake_specialized(conn, config, run, ctx, spec, **kwargs):
            role = spec["role"]
            calls.append(role)
            if role == "gui-live-checker" and not ctx.get("live_gui_authorized"):
                return [], "paused_approval", "awaiting_live_gui_authorization"
            ctx.setdefault("verification_results", {})[role] = {
                "role": role, "verdict": "pass", "findings": [],
                "checked_sha": run["current_sha"], "evidence": ["fixture"],
                "unverified_items": [], "review_base_sha": head,
            }
            if role == "code-reviewer":
                ctx.setdefault("verifier_substeps", {})[role] = {
                    "finders": {
                        "finder1": {"verdict": "pass", "call": calls.count(role)},
                        "finder2": {"verdict": "pass"},
                    },
                }
            return [], "done", None

        config = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
        with closing(store.connect(config.db_path)) as conn, \
                patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(state_machine, "_resolve_selector_paths", return_value=(
                    str(catalog), None, str(self.state / "selector.sqlite3"),
                )), \
                patch.object(integrations, "validate_plan", side_effect=validate_plan), \
                patch.object(integrations, "recommend_model", side_effect=recommend_model), \
                patch.object(integrations, "check_candidates", return_value=(
                    0, {"candidates": [candidate]}, "",
                )), \
                patch.object(state_machine, "run_cli", side_effect=worker), \
                patch.object(verifiers, "run_specialized_verifier", side_effect=fake_specialized):
            started = state_machine.start_run(
                conn, config, run_id="run-nonreview-catalog",
                plan_path=str(plan_file), task_id="task1",
                repo_root=str(self.repo), catalog_path=str(catalog),
                acceptance_plan_path=str(plan_a), verify_spec_path=str(spec_file),
                stage="slice", authorized=True, now_fn=lambda: 2000,
            )
            self.assertEqual(started["state"], "PAUSED_APPROVAL", started)
            self.assertEqual(calls, ["code-reviewer", "gui-live-checker"])
            old_ctx = store.load_run(conn, "run-nonreview-catalog")["context"]
            old_reviewer = old_ctx["verification_results"]["code-reviewer"]
            old_substeps = old_ctx["verifier_substeps"]
            before = list(calls)
            catalog.write_text(json.dumps(changed_catalog), encoding="utf-8")
            approved = state_machine.approve_run(
                conn, config, "run-nonreview-catalog",
                acceptance_plan_path=str(plan_b),
                acceptance_results_path=str(results_b),
                authorize_live_gui=True,
                run_now=True, now_fn=lambda: 2100,
            )
            self.assertEqual(approved["state"], "DONE", approved)
            self.assertEqual(calls[len(before):], ["gui-live-checker"])
            ctx = store.load_run(conn, "run-nonreview-catalog")["context"]
        self.assertEqual(ctx["acceptance_plan_path"], str(plan_b.resolve()))
        self.assertEqual(ctx["acceptance_results_path"], str(results_b.resolve()))
        self.assertEqual(ctx["verifier_substeps"], old_substeps)
        self.assertEqual(
            {k: ctx["verification_results"][k] for k in ("code-reviewer",)},
            {"code-reviewer": old_reviewer},
        )
        self.assertEqual(calls, ["code-reviewer", "gui-live-checker", "gui-live-checker"])

    def test_review_approval_catalog_change_rejects_without_run_now_and_fails_closed_with_run_now(self):
        head = self.commit("docs/review.md", "# Candidate")
        plan_a, plan_b, results_b = self._approval_plan_files(head, "review-catalog")
        spec_file = self._approval_spec("review-catalog", ["code-reviewer", "gui-live-checker"])
        catalog = self._write_catalog()
        readiness = self.state / "no-readiness.json"
        runs = []

        def fake_specialized(conn, config, run, ctx, spec, **kwargs):
            role = spec["role"]
            if role == "gui-live-checker" and not ctx.get("live_gui_authorized"):
                return [], "paused_approval", "awaiting_live_gui_authorization"
            ctx.setdefault("verification_results", {})[role] = {
                "role": role, "verdict": "pass", "findings": [],
                "checked_sha": run["current_sha"], "evidence": ["fixture"],
                "unverified_items": [], "review_base_sha": self.base_sha,
            }
            return [], "done", None

        for run_id in ("run-approve-catalog-api", "run-approve-catalog-cli"):
            with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                    patch.object(verifiers, "run_specialized_verifier", side_effect=fake_specialized):
                code, paused = self.runner(
                    "review", "--repo", str(self.repo), "--stage", "pr",
                    "--base", self.base_sha, "--run-id", run_id,
                    "--verify-spec", str(spec_file), "--acceptance-plan", str(plan_a),
                    "--catalog", str(catalog),
                )
            self.assertEqual(code, 11, paused)
            self.assertEqual(paused["state"], "PAUSED_APPROVAL")
            runs.append(run_id)

        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            old_ctxs = {rid: store.load_run(conn, rid)["context"] for rid in runs}
            old_event_counts = {
                rid: len(store.list_transition_events(conn, rid)) for rid in runs
            }
        changed = json.loads(catalog.read_text(encoding="utf-8"))
        changed["profiles"].append({
            "id": "unrelated-profile", "executor": "codex", "model": "unrelated",
            "effort": "low", "environment": "local", "quota_group": "other",
            "availability": "available", "capability_tier": 1, "tools": ["shell"],
        })
        catalog.write_text(json.dumps(changed), encoding="utf-8")

        config = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
        no_drive_patches = (
            patch.object(state_machine, "drive", side_effect=AssertionError("drive must not run")),
            patch.object(verifiers, "run_specialized_verifier", side_effect=AssertionError("verifier must not run")),
            patch.object(state_machine, "run_cli", side_effect=AssertionError("model must not run")),
            patch.object(state_machine.integrations, "run_verification_command",
                         side_effect=AssertionError("tool must not run")),
        )
        with closing(store.connect(config.db_path)) as conn:
            with no_drive_patches[0], no_drive_patches[1], no_drive_patches[2], no_drive_patches[3]:
                with self.assertRaises(state_machine.RunnerError) as caught:
                    state_machine.approve_run(
                        conn, config, "run-approve-catalog-api",
                        acceptance_plan_path=str(plan_b),
                        acceptance_results_path=str(results_b),
                        run_now=False, now_fn=lambda: 2200,
                    )
            self.assertIn("approval_input_rejected", str(caught.exception))
            with no_drive_patches[0], no_drive_patches[1], no_drive_patches[2], no_drive_patches[3]:
                cli_code, cli_result = self.runner(
                    "approve", "--run-id", "run-approve-catalog-api",
                    "--acceptance-plan", str(plan_b),
                    "--acceptance-results", str(results_b),
                )
            self.assertEqual(cli_code, 2, cli_result)
            self.assertEqual(cli_result.get("status"), "error")
            self.assertEqual(cli_result.get("error"), "approval_input_rejected")
            for run_id in runs:
                stored = store.load_run(conn, run_id)
                self.assertEqual(stored["state"], "PAUSED_APPROVAL")
                self.assertEqual(stored["context"], old_ctxs[run_id])
                self.assertEqual(
                    len(store.list_transition_events(conn, run_id)),
                    old_event_counts[run_id],
                )

            # --run-now must reject atomically before any approval transition or drive.
            with patch.object(state_machine, "drive",
                              side_effect=AssertionError("drive must not run")), \
                    patch.object(verifiers, "run_specialized_verifier",
                                 side_effect=AssertionError("verifier must not run")), \
                    patch.object(state_machine, "run_cli",
                                 side_effect=AssertionError("model must not run")), \
                    patch.object(state_machine.integrations, "run_verification_command",
                                 side_effect=AssertionError("tool must not run")):
                with self.assertRaises(state_machine.RunnerError) as run_now_caught:
                    state_machine.approve_run(
                        conn, config, "run-approve-catalog-api",
                        acceptance_plan_path=str(plan_b),
                        acceptance_results_path=str(results_b),
                        run_now=True, now_fn=lambda: 2300,
                    )
            self.assertIn("approval_input_rejected", str(run_now_caught.exception))
            for run_id in runs:
                stored = store.load_run(conn, run_id)
                self.assertEqual(stored["state"], "PAUSED_APPROVAL")
                self.assertEqual(stored["context"], old_ctxs[run_id])
                self.assertEqual(
                    len(store.list_transition_events(conn, run_id)),
                    old_event_counts[run_id],
                )

        with patch.object(state_machine, "drive",
                          side_effect=AssertionError("drive must not run")), \
                patch.object(verifiers, "run_specialized_verifier",
                             side_effect=AssertionError("verifier must not run")), \
                patch.object(state_machine, "run_cli",
                             side_effect=AssertionError("model must not run")), \
                patch.object(state_machine.integrations, "run_verification_command",
                             side_effect=AssertionError("tool must not run")):
            cli_rejected_code, cli_rejected = self.runner(
                "approve", "--run-id", "run-approve-catalog-cli",
                "--acceptance-plan", str(plan_b),
                "--acceptance-results", str(results_b), "--run-now",
            )
        self.assertEqual(cli_rejected_code, 2, cli_rejected)
        self.assertEqual(cli_rejected.get("status"), "error")
        self.assertEqual(cli_rejected.get("error"), "approval_input_rejected")
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            for run_id in runs:
                stored = store.load_run(conn, run_id)
                self.assertEqual(stored["state"], "PAUSED_APPROVAL")
                self.assertEqual(stored["context"], old_ctxs[run_id])
                self.assertEqual(
                    stored["context"].get("acceptance_plan_path"), str(plan_a.resolve()),
                )
                self.assertEqual(
                    len(store.list_transition_events(conn, run_id)),
                    old_event_counts[run_id],
                )

    def test_rejected_plan_evidence_honors_run_now_through_api_and_cli(self):
        head = self.commit("docs/review.md", "# Candidate")
        plan_a, plan_b, results_b = self._approval_plan_files(head, "rejected-evidence")
        spec_file = self._approval_spec("rejected-evidence", ["code-reviewer", "gui-live-checker"])
        catalog = self._write_catalog()
        readiness = self.state / "no-readiness.json"
        calls = []

        def fake_specialized(conn, config, run, ctx, spec, **kwargs):
            role = spec["role"]
            calls.append(role)
            if role == "gui-live-checker" and not ctx.get("live_gui_authorized"):
                return [], "paused_approval", "awaiting_live_gui_authorization"
            ctx.setdefault("verification_results", {})[role] = {
                "role": role, "verdict": "pass", "findings": [],
                "checked_sha": run["current_sha"], "evidence": ["fixture"],
                "unverified_items": [], "review_base_sha": self.base_sha,
            }
            return [], "done", None

        run_ids = ("run-reject-api", "run-reject-cli")
        for run_id in run_ids:
            with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                    patch.object(verifiers, "run_specialized_verifier", side_effect=fake_specialized):
                code, paused = self.runner(
                    "review", "--repo", str(self.repo), "--stage", "pr",
                    "--base", self.base_sha, "--run-id", run_id,
                    "--verify-spec", str(spec_file), "--acceptance-plan", str(plan_a),
                    "--catalog", str(catalog),
                )
            self.assertEqual(code, 11, paused)
            self.assertEqual(paused["state"], "PAUSED_APPROVAL")
        before_calls = list(calls)
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            old_ctxs = {rid: store.load_run(conn, rid)["context"] for rid in run_ids}
            old_counts = {rid: len(store.list_transition_events(conn, rid)) for rid in run_ids}
            old_attempts = {rid: store.list_step_attempts(conn, rid) for rid in run_ids}
        self.commit("docs/review.md", "# Changed while waiting")
        config = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
        with closing(store.connect(config.db_path)) as conn:
            with patch.object(state_machine, "drive",
                              side_effect=AssertionError("drive must not run")), \
                    patch.object(verifiers, "run_specialized_verifier",
                                 side_effect=AssertionError("verifier must not run")), \
                    patch.object(state_machine, "run_cli",
                                 side_effect=AssertionError("model must not run")), \
                    patch.object(state_machine.integrations, "run_verification_command",
                                 side_effect=AssertionError("tool must not run")):
                with self.assertRaises(state_machine.RunnerError) as caught:
                    state_machine.approve_run(
                        conn, config, "run-reject-api",
                        acceptance_plan_path=str(plan_b),
                        acceptance_results_path=str(results_b),
                        run_now=False, now_fn=lambda: 3000,
                    )
                self.assertIn("approval_input_rejected", str(caught.exception))
                cli_code, cli_result = self.runner(
                    "approve", "--run-id", "run-reject-cli",
                    "--acceptance-plan", str(plan_b),
                    "--acceptance-results", str(results_b),
                )
            self.assertEqual(cli_code, 2, cli_result)
            self.assertEqual(cli_result.get("error"), "approval_input_rejected")
            for run_id in run_ids:
                stored = store.load_run(conn, run_id)
                self.assertEqual(stored["state"], "PAUSED_APPROVAL")
                self.assertEqual(stored["context"], old_ctxs[run_id])
                self.assertEqual(
                    len(store.list_transition_events(conn, run_id)),
                    old_counts[run_id],
                )
                self.assertEqual(store.list_step_attempts(conn, run_id), old_attempts[run_id])

            with patch.object(state_machine, "drive",
                              side_effect=AssertionError("drive must not run")), \
                    patch.object(verifiers, "run_specialized_verifier",
                                 side_effect=AssertionError("verifier must not run")), \
                    patch.object(state_machine, "run_cli",
                                 side_effect=AssertionError("model must not run")), \
                    patch.object(state_machine.integrations, "run_verification_command",
                                 side_effect=AssertionError("tool must not run")):
                with self.assertRaises(state_machine.RunnerError) as run_now_caught:
                    state_machine.approve_run(
                        conn, config, "run-reject-api",
                        acceptance_plan_path=str(plan_b),
                        acceptance_results_path=str(results_b),
                        run_now=True, now_fn=lambda: 3100,
                    )
            self.assertIn("approval_input_rejected", str(run_now_caught.exception))
            for run_id in run_ids:
                stored = store.load_run(conn, run_id)
                self.assertEqual(stored["state"], "PAUSED_APPROVAL")
                self.assertEqual(stored["context"], old_ctxs[run_id])
                self.assertEqual(
                    len(store.list_transition_events(conn, run_id)),
                    old_counts[run_id],
                )
                self.assertEqual(store.list_step_attempts(conn, run_id), old_attempts[run_id])

        with patch.object(state_machine, "drive",
                          side_effect=AssertionError("drive must not run")), \
                patch.object(verifiers, "run_specialized_verifier",
                             side_effect=AssertionError("verifier must not run")), \
                patch.object(state_machine, "run_cli",
                             side_effect=AssertionError("model must not run")), \
                patch.object(state_machine.integrations, "run_verification_command",
                             side_effect=AssertionError("tool must not run")):
            cli_rejected_code, cli_rejected = self.runner(
                "approve", "--run-id", "run-reject-cli",
                "--acceptance-plan", str(plan_b),
                "--acceptance-results", str(results_b), "--run-now",
            )
        self.assertEqual(cli_rejected_code, 2, cli_rejected)
        self.assertEqual(cli_rejected.get("status"), "error")
        self.assertEqual(cli_rejected.get("error"), "approval_input_rejected")
        self.assertEqual(calls, before_calls)
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            for run_id in run_ids:
                stored = store.load_run(conn, run_id)
                self.assertEqual(stored["state"], "PAUSED_APPROVAL")
                self.assertEqual(stored["context"], old_ctxs[run_id])
                self.assertEqual(
                    stored["context"].get("acceptance_plan_path"), str(plan_a.resolve()),
                )
                self.assertEqual(
                    len(store.list_transition_events(conn, run_id)),
                    old_counts[run_id],
                )
                self.assertEqual(store.list_step_attempts(conn, run_id), old_attempts[run_id])

    def _exercise_no_policy_profile_restore_approval_rejection(self, pending_state):
        prefix = pending_state.lower()
        self.git("rm", "-q", ".omb-runner.json")
        self.git("commit", "-q", "-m", "drop policy")
        self.commit("docs/context-a.md", "# Context A\n")
        self.commit("docs/context-b.md", "# Context B\n")
        if pending_state == "GATING":
            self.commit("spec/contract.md", "# Spec original\n")
            base_no_policy = self.git("rev-parse", "HEAD")
            self.commit("docs/review.md", "# Candidate\n")
            head = self.commit("spec/contract.md", "# Spec changed\n")
        else:
            base_no_policy = self.git("rev-parse", "HEAD")
            head = self.commit("docs/review.md", "# Candidate\n")

        profiles = self.state / "repo-profiles"
        profiles.mkdir(parents=True, exist_ok=True)
        profile_path = profiles / "repo.json"
        profile_a = {"review_context_files": ["docs/context-a.md"]}
        profile_b = {"review_context_files": ["docs/context-b.md"]}
        if pending_state == "GATING":
            profile_a["protected_spec_paths"] = ["spec/**"]
            profile_b["protected_spec_paths"] = ["spec/**"]
        profile_path.write_text(json.dumps(profile_a), encoding="utf-8")
        catalog = self._write_catalog()
        readiness = self.state / "no-readiness.json"
        plan_a, plan_b, results_b = self._approval_plan_files(head, f"profile-{prefix}")
        spec_file = self.state.parent / f"profile-{prefix}-spec.json"
        specs = [{
            "role": "code-reviewer", "strategy": "code-review-deep",
            "profile": "codex-sol", "required": True,
        }]
        if pending_state == "VERIFYING":
            specs.append({
                "role": "gui-live-checker", "strategy": "gui-live",
                "profile": "codex-sol", "required": True,
            })
        spec_file.write_text(json.dumps(specs), encoding="utf-8")
        original_specialized = verifiers.run_specialized_verifier
        original_prepare = verifiers.prepare_deep_review

        def fake_cli(request, config):
            return CliResult(
                status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                stderr_log_path=None, error_detail=None, retry_after_sec=None,
                structured_output={
                    "role": "finder", "verdict": "pass", "findings": [],
                    "checked_sha": head, "evidence": ["docs/review.md"],
                    "unverified_items": [], "next_action": None,
                },
            )

        def start_run(run_id, *, swap_profile):
            calls = []

            def flow_specialized(conn, config, run, ctx, spec, **kwargs):
                role = spec["role"]
                calls.append(role)
                if role == "gui-live-checker":
                    if not ctx.get("live_gui_authorized"):
                        return [], "paused_approval", "awaiting_live_gui_authorization"
                    ctx.setdefault("verification_results", {})[role] = {
                        "role": role, "verdict": "pass", "findings": [],
                        "checked_sha": run["current_sha"], "evidence": ["fixture"],
                        "unverified_items": [], "review_base_sha": base_no_policy,
                    }
                    return [], "done", None
                return original_specialized(conn, config, run, ctx, spec, **kwargs)

            def flow_prepare(conn, config, run, ctx, spec, **kwargs):
                if swap_profile:
                    profile_path.write_text(json.dumps(profile_b), encoding="utf-8")
                    try:
                        return original_prepare(conn, config, run, ctx, spec, **kwargs)
                    finally:
                        profile_path.write_text(json.dumps(profile_a), encoding="utf-8")
                return original_prepare(conn, config, run, ctx, spec, **kwargs)

            with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                    patch.object(verifiers, "run_cli", side_effect=fake_cli), \
                    patch.object(verifiers, "prepare_deep_review", side_effect=flow_prepare), \
                    patch.object(verifiers, "run_specialized_verifier", side_effect=flow_specialized):
                code, started = self.runner(
                    "review", "--repo", str(self.repo),
                    "--base", base_no_policy, "--run-id", run_id,
                    "--verify-spec", str(spec_file), "--acceptance-plan", str(plan_a),
                    "--catalog", str(catalog),
                )
            self.assertEqual(code, 11, started)
            self.assertEqual(started["state"], "PAUSED_APPROVAL")
            expected_calls = ["code-reviewer"]
            if pending_state == "VERIFYING":
                expected_calls.append("gui-live-checker")
            self.assertEqual(calls, expected_calls)
            return started

        reject_id = f"run-profile-{prefix}-reject"
        success_id = f"run-profile-{prefix}-success"
        start_run(reject_id, swap_profile=True)
        hash_a = review_cache.profile_sha256(profile_a)
        hash_b = review_cache.profile_sha256(profile_b)
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            reject_row = store.load_run(conn, reject_id)
            old_ctx = reject_row["context"]
            old_events = store.list_transition_events(conn, reject_id)
            old_attempts = store.list_step_attempts(conn, reject_id)
        self.assertEqual(old_ctx.get("pending_approval_step"), pending_state)
        self.assertEqual(old_ctx.get("review_repo_profile_sha256"), hash_a)
        self.assertEqual(
            set(old_ctx.get("review_consumed_repo_profile_sha256s") or []),
            {hash_a, hash_b},
        )
        old_evidence = old_ctx.get("verification_preflight") or old_ctx.get("review_checked_snapshot")
        self.assertIsInstance(old_evidence, dict)
        self.assertEqual(old_evidence.get("review_repo_profile_sha256"), hash_a)
        self.assertEqual(old_ctx.get("acceptance_plan_path"), str(plan_a.resolve()))
        self.assertEqual(json.loads(profile_path.read_text(encoding="utf-8")), profile_a)
        proof_bytes = {path: path.read_bytes() for path in (plan_a, plan_b, results_b)}

        def approve_without_side_effects(extra_args):
            with ExitStack() as stack:
                stack.enter_context(patch.object(
                    state_machine, "drive", side_effect=AssertionError("drive must not run"),
                ))
                stack.enter_context(patch.object(
                    verifiers, "run_specialized_verifier",
                    side_effect=AssertionError("verifier must not run"),
                ))
                stack.enter_context(patch.object(
                    state_machine, "run_cli", side_effect=AssertionError("model must not run"),
                ))
                stack.enter_context(patch.object(
                    state_machine.integrations, "run_verification_command",
                    side_effect=AssertionError("tool must not run"),
                ))
                return self.runner(
                    "approve", "--run-id", reject_id,
                    "--acceptance-plan", str(plan_b),
                    "--acceptance-results", str(results_b), *extra_args,
                )

        for extra_args in ((), ("--run-now",)):
            with self.subTest(pending_state=pending_state, extra_args=extra_args):
                code, result = approve_without_side_effects(extra_args)
                self.assertEqual(code, 2, result)
                self.assertEqual(result.get("status"), "error")
                self.assertEqual(result.get("error"), "approval_input_rejected")
                with closing(store.connect(self.state / "runner.sqlite3")) as conn:
                    stored = store.load_run(conn, reject_id)
                    self.assertEqual(stored["state"], "PAUSED_APPROVAL")
                    self.assertEqual(stored["context"], old_ctx)
                    self.assertEqual(stored["context"].get("pending_approval_step"), pending_state)
                    self.assertEqual(
                        stored["context"].get("acceptance_plan_path"), str(plan_a.resolve()),
                    )
                    self.assertEqual(store.list_transition_events(conn, reject_id), old_events)
                    self.assertEqual(store.list_step_attempts(conn, reject_id), old_attempts)
                self.assertEqual({path: path.read_bytes() for path in proof_bytes}, proof_bytes)

        # Normal unchanged-profile replacement remains a supported success control.
        start_run(success_id, swap_profile=False)
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            success_ctx = store.load_run(conn, success_id)["context"]
            old_reviewer = success_ctx["verification_results"]["code-reviewer"]
        approve_calls = []

        def approve_specialized(conn, config, run, ctx, spec, **kwargs):
            role = spec["role"]
            approve_calls.append(role)
            if role != "gui-live-checker":
                raise AssertionError(f"unexpected verifier rerun: {role}")
            if not ctx.get("live_gui_authorized"):
                return [], "paused_approval", "awaiting_live_gui_authorization"
            ctx.setdefault("verification_results", {})[role] = {
                "role": role, "verdict": "pass", "findings": [],
                "checked_sha": run["current_sha"], "evidence": ["fixture"],
                "unverified_items": [], "review_base_sha": base_no_policy,
            }
            return [], "done", None

        approve_args = [
            "approve", "--run-id", success_id,
            "--acceptance-plan", str(plan_b),
            "--acceptance-results", str(results_b), "--run-now",
        ]
        if pending_state == "VERIFYING":
            approve_args.append("--authorize-live-gui")
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(verifiers, "run_specialized_verifier", side_effect=approve_specialized), \
                patch.object(state_machine, "run_cli",
                             side_effect=AssertionError("model must not run")), \
                patch.object(state_machine.integrations, "run_verification_command",
                             side_effect=AssertionError("tool must not run")):
            approve_code, approved = self.runner(*approve_args)
        self.assertEqual(approve_code, 0, approved)
        self.assertEqual(approved["state"], "DONE")
        self.assertEqual(
            approve_calls, ["gui-live-checker"] if pending_state == "VERIFYING" else [],
        )
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            stored = store.load_run(conn, success_id)
        self.assertEqual(stored["state"], "DONE")
        self.assertEqual(stored["context"].get("acceptance_plan_path"), str(plan_b.resolve()))
        self.assertEqual(
            stored["context"].get("acceptance_results_path"), str(results_b.resolve()),
        )
        self.assertIsNone(stored["context"].get("pending_approval_step"))
        self.assertEqual(
            stored["context"]["verification_results"]["code-reviewer"], old_reviewer,
        )

    def test_no_policy_profile_restore_rejects_approval_replacement_from_verifying(self):
        self._exercise_no_policy_profile_restore_approval_rejection("VERIFYING")

    def test_no_policy_profile_restore_rejects_approval_replacement_from_gating(self):
        self._exercise_no_policy_profile_restore_approval_rejection("GATING")

    def test_preserved_plan_and_old_non_gui_proofs_replay_with_auth_identity(self):
        head = self.commit("docs/review.md", "# Candidate")
        plan_a, _plan_b, _results_b = self._approval_plan_files(head, "preserved")
        spec_file = self._approval_spec("preserved", ["code-reviewer", "gui-live-checker"])
        catalog = self._write_catalog()
        readiness = self.state / "no-readiness.json"
        calls = []

        def fake_specialized(conn, config, run, ctx, spec, **kwargs):
            role = spec["role"]
            calls.append(role)
            if role == "gui-live-checker" and not ctx.get("live_gui_authorized"):
                return [], "paused_approval", "awaiting_live_gui_authorization"
            ctx.setdefault("verification_results", {})[role] = {
                "role": role, "verdict": "pass", "findings": [],
                "checked_sha": run["current_sha"], "evidence": ["fixture"],
                "unverified_items": [], "review_base_sha": self.base_sha,
            }
            if role == "code-reviewer":
                ctx.setdefault("verifier_substeps", {})[role] = {
                    "finders": {
                        "finder1": {"verdict": "pass", "call": calls.count(role)},
                        "finder2": {"verdict": "pass"},
                    },
                }
            return [], "done", None

        args = (
            "review", "--repo", str(self.repo), "--stage", "pr",
            "--base", self.base_sha, "--run-id", "run-plan-preserved",
            "--verify-spec", str(spec_file), "--acceptance-plan", str(plan_a),
            "--catalog", str(catalog),
        )
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(verifiers, "run_specialized_verifier", side_effect=fake_specialized):
            code, paused = self.runner(*args)
            self.assertEqual(code, 11, paused)
            self.assertEqual(paused["state"], "PAUSED_APPROVAL")
            with closing(store.connect(self.state / "runner.sqlite3")) as conn:
                old_ctx = store.load_run(conn, "run-plan-preserved")["context"]
            old_reviewer = old_ctx["verification_results"]["code-reviewer"]
            old_substeps = old_ctx["verifier_substeps"]
            with closing(store.connect(self.state / "runner.sqlite3")) as conn:
                config = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
                approved = state_machine.approve_run(
                    conn, config, "run-plan-preserved",
                    authorize_live_gui=True, run_now=True, now_fn=lambda: 3200,
                )
                self.assertEqual(approved["state"], "DONE", approved)
        self.assertEqual(calls, ["code-reviewer", "gui-live-checker", "gui-live-checker"])
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            ctx = store.load_run(conn, "run-plan-preserved")["context"]
        self.assertEqual(ctx["acceptance_plan_path"], str(plan_a.resolve()))
        self.assertEqual(ctx["verification_results"]["code-reviewer"], old_reviewer)
        self.assertEqual(ctx["verifier_substeps"], old_substeps)
        self.assertTrue(ctx["live_gui_authorized"])

        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(verifiers, "run_specialized_verifier",
                             side_effect=AssertionError("reuse must not run verifier")):
            replay_code, replayed = self.runner(*args, "--authorize-live-gui")
        self.assertEqual(replay_code, 0, replayed)
        self.assertEqual(replayed["run_id"], "run-plan-preserved")
        self.assertEqual(replayed["state"], "DONE")
        self.assertEqual(calls, ["code-reviewer", "gui-live-checker", "gui-live-checker"])
        self.assertEqual(replayed["verification_results"]["code-reviewer"], old_reviewer)
        with patch.dict(os.environ, {"OMB_DEFAULT_READINESS": str(readiness)}), \
                patch.object(verifiers, "run_specialized_verifier",
                             side_effect=AssertionError("mismatch must not run verifier")):
            mismatch_code, mismatch = self.runner(*args)
        self.assertEqual(mismatch_code, 2, mismatch)
        self.assertEqual(mismatch.get("error"), "review_run_identity_mismatch:run-plan-preserved")

if __name__ == "__main__":
    unittest.main()
